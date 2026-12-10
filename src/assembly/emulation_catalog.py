"""Состав эмуляции из справочника привязок (add-binding-catalog-emulation, design.md решения 1–5).

Эмуляция торгует всеми активными привязками справочника: каждый инструмент справочника с привязкой ``active``
и без исключения — один участник состава (акция — тикер, фьючерс — текущий контракт семейства). Участники
по-прежнему инструменты (``contour_members`` с ключом инструмента), но ведёт их ядро:

- ``plan_composition`` — чистый план сверки: кого добавить, какой контракт перевести, кого снять;
- ``EmulationComposer`` — сверка в главном потоке надзора эмуляции (после запуска, при новой ревизии
  справочника и раз в час), исключения и возврат инструментов командами API, неразрешённые инструменты.

Разрешение инструмента (``resolve``) даёт сборка: акция — тикер, подтверждённый брокером; фьючерс — ближайший
контракт семейства с запасом ``contract_expiry_block_days``; карточку контракта получает ядро.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable, Mapping

from src.assembly.core_state import ACCEPTED, IGNORED, NO_ENTRIES, Member
from src.instruments.futures import assignment_family, family_for, family_key
from src.logging_setup import get_logger

log = get_logger(__name__)

CatalogRef = tuple[str, str]  # (вид, ключ справочника): ("share", "SBER"), ("future", "NG")
CONTOUR_ID = "emulation"
SYNC_EVERY_SECS = 3600.0
# Строки журнала команд эмуляции (contour_commands.action).
ACTION_CATALOG, ACTION_EXCLUDE, ACTION_INCLUDE = "catalog", "exclude", "include"
NO_BINDINGS = "У инструмента нет активных привязок в справочнике: сначала активируйте привязку."
UNKNOWN = "Инструмента нет ни в составе эмуляции, ни в справочнике."
NOT_RESOLVED = "Инструмент не определён."


def _utc_naive(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo is not None else value


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _family(value: str | None) -> str | None:
    try:
        return family_key(value) if value else None
    except ValueError:
        return None


class CatalogIndex:
    """Инструменты снимка справочника: ``(вид, ключ)`` и поиск по тикеру, семейству, контракту."""

    def __init__(self, catalog) -> None:
        self.catalog = catalog
        self.refs: list[CatalogRef] = [(item.instrument_type, item.key) for item in catalog.instruments]
        self._with_bindings = {(item.instrument_type, item.key) for item in catalog.instruments if item.bindings}
        self._shares = {key.upper(): (kind, key) for kind, key in self.refs if kind == "share"}
        self._families: dict[str, CatalogRef] = {}
        for kind, key in self.refs:
            family = _family(key) if kind == "future" else None
            if family is not None:
                self._families.setdefault(family, (kind, key))

    def has_bindings(self, ref: CatalogRef | None) -> bool:
        return ref is not None and ref in self._with_bindings

    def share(self, ticker: str) -> CatalogRef:
        return self._shares.get(ticker.upper(), ("share", ticker.upper()))

    def future(self, family: str) -> CatalogRef:
        return self._families.get(family, ("future", family))

    def of_instrument(self, instrument: Mapping) -> CatalogRef | None:
        """Инструмент справочника участника: акция — по тикеру, фьючерс — по семейству карточки."""
        ticker = str(instrument.get("ticker") or instrument.get("name") or "")
        if not ticker:
            return None
        if instrument.get("instrument_type") == "share":
            return self.share(ticker)
        family = _family(assignment_family(ticker, instrument.get("short_name") or instrument.get("name"),
                                           instrument.get("family")))
        return None if family is None else self.future(family)

    def of_name(self, name: str) -> CatalogRef | None:
        """Имя команды → инструмент справочника: тикер акции, код семейства, контракт семейства."""
        token = name.strip().upper()
        if not token:
            return None
        if token in self._shares:
            return self._shares[token]
        family = _family(token)
        if family is None and ("-" in token or any(char.isdigit() for char in token)):
            try:
                family = family_for(token, token)
            except ValueError:
                family = None
        if family is not None:
            return self.future(family)
        return None


def _same(left: CatalogRef | None, right: CatalogRef | None) -> bool:
    return left is not None and right is not None and left[0] == right[0] and left[1].upper() == right[1].upper()


def _excluded(ref: CatalogRef | None, exclusions) -> bool:
    return any(_same(ref, item.ref) for item in exclusions)


def wanted(index: CatalogIndex, exclusions) -> list[CatalogRef]:
    """Инструменты, которыми эмуляция должна торговать: с активной привязкой и без исключения, в порядке справочника."""
    return [ref for ref in index.refs if index.has_bindings(ref) and not _excluded(ref, exclusions)]


def contract_expiry(member: Member) -> datetime | None:
    """Ближайшая дата экспирации из карточки контракта участника (naive UTC) или ``None``."""
    dates = []
    for item in (member.contract or {}).values():
        raw = item.get("expiration_date") if isinstance(item, Mapping) else None
        if not raw:
            continue
        try:
            dates.append(_utc_naive(datetime.fromisoformat(str(raw).replace("Z", "+00:00"))))
        except ValueError:
            continue
    return min(dates) if dates else None


def expiring(member: Member, now: datetime, block_days: int) -> bool:
    """До экспирации контракта участника не больше ``block_days`` суток — пора переводить."""
    expiry = contract_expiry(member)
    return expiry is not None and expiry - _utc_naive(now) <= timedelta(days=block_days)


@dataclass(frozen=True)
class CompositionPlan:
    """План сверки: ``add`` — инструменты справочника без участника, ``rollover`` — (ключ участника, инструмент)
    к переводу на следующий контракт, ``remove`` — ключи участников без активных привязок."""

    add: tuple[CatalogRef, ...] = ()
    rollover: tuple[tuple[str, CatalogRef], ...] = ()
    remove: tuple[str, ...] = ()

    @property
    def resolve(self) -> list[CatalogRef]:
        return list(dict.fromkeys([*self.add, *(ref for _, ref in self.rollover)]))

    @property
    def empty(self) -> bool:
        return not (self.add or self.rollover or self.remove)


def plan_composition(index: CatalogIndex, members, exclusions, *, now: datetime, block_days: int) -> CompositionPlan:
    """Состав против справочника. Исключённого участника снимает команда исключения; если он почему-то активен —
    его снимает сверка (у него нет «желаемого» инструмента)."""
    targets = wanted(index, exclusions)
    covered: list[CatalogRef] = []
    rollover, remove = [], []
    for member in members:
        if not member.active:
            continue
        ref = index.of_instrument(member.instrument)
        target = next((item for item in targets if _same(item, ref)), None)
        if target is None:
            remove.append(member.key)
            continue
        covered.append(target)
        if member.instrument.get("instrument_type") == "future" and expiring(member, now, block_days):
            rollover.append((member.key, target))
    add = tuple(ref for ref in targets if not any(_same(ref, item) for item in covered))
    return CompositionPlan(add, tuple(rollover), tuple(remove))


@dataclass(frozen=True)
class Resolved:
    """Разрешённый инструмент справочника: нормализованный инструмент и участник с карточкой контракта."""

    instrument: object
    member: Member


@dataclass(frozen=True)
class CommandOutcome:
    """Итог команды исключения или возврата: ``status`` HTTP и тело ответа ядра."""

    status: int
    payload: dict


class EmulationComposer:
    """Сверка состава эмуляции со справочником и команды исключений; только главный поток ядра.

    ``catalog`` — текущий снимок справочника робота; ``resolve(refs)`` → ``{ref: Resolved | причина}``;
    ``on_added(instruments)`` — ядро ведёт сопровождение и паттерны новых инструментов.
    """

    def __init__(self, *, core_state, catalog: Callable[[], object], resolve: Callable[[list[CatalogRef]], Mapping],
                 block_days: int, on_added: Callable[[list], None] = lambda instruments: None,
                 contour_id: str = CONTOUR_ID, every_secs: float = SYNC_EVERY_SECS,
                 clock: Callable[[], float] = time.monotonic, now: Callable[[], datetime] = _now) -> None:
        self._core_state = core_state
        self._catalog = catalog
        self._resolve = resolve
        self._block_days = block_days
        self.on_added = on_added
        self._contour_id = contour_id
        self._every = every_secs
        self._clock = clock
        self._now = now
        self._revision: int | None = None
        self._checked: float | None = None
        self._lock = threading.Lock()
        self._unresolved: dict[CatalogRef, str] = {}

    # --- для API --------------------------------------------------------------------------
    def unresolved(self) -> dict[CatalogRef, str]:
        """Неразрешённые инструменты справочника и причины (читает поток HTTP)."""
        with self._lock:
            return dict(self._unresolved)

    def note_unresolved(self, refused: Mapping[CatalogRef, str], resolved: Iterable[CatalogRef] = ()) -> None:
        with self._lock:
            for ref in resolved:
                self._unresolved.pop(ref, None)
            self._unresolved.update(refused)

    def exclusions(self) -> tuple:
        return self._core_state.exclusions(self._contour_id)

    def reset(self) -> None:
        """Новый процесс контура: первая же сверка идёт без ожидания ревизии и часа."""
        self._revision = None
        self._checked = None

    # --- сверка -----------------------------------------------------------------------------
    def due(self) -> bool:
        catalog = self._catalog()
        if self._checked is None or catalog.revision != self._revision:
            return True
        return self._clock() - self._checked >= self._every

    def sync(self, *, force: bool = False):
        """Сверка состава; итог ``record_membership`` или ``None`` (не время, не работает, нечего менять)."""
        if not force and not self.due():
            return None
        desired = self._core_state.desired(self._contour_id)
        if desired is None or not desired.running:
            return None
        catalog = self._catalog()
        self._revision, self._checked = catalog.revision, self._clock()
        index = CatalogIndex(catalog)
        exclusions = self._core_state.exclusions(self._contour_id)
        plan = plan_composition(index, desired.members, exclusions, now=self._now(), block_days=self._block_days)
        targets = wanted(index, exclusions)
        with self._lock:
            # Инструмент вне «желаемого» (снят в черновик, исключён) больше не ждёт разрешения.
            self._unresolved = {ref: reason for ref, reason in self._unresolved.items()
                                if any(_same(ref, item) for item in targets)}
        if plan.empty:
            return None
        results = self._resolved(plan.resolve)
        added: list[Member] = []
        instruments: list = []
        remove = list(plan.remove)
        refused: dict[CatalogRef, str] = {}
        rolled: list[str] = []

        def take(found: Resolved) -> None:
            if all(item.key != found.member.key for item in added):
                added.append(found.member)
                instruments.append(found.instrument)

        for ref in plan.add:
            found = results.get(ref)
            if isinstance(found, Resolved):
                take(found)
            else:
                refused[ref] = found or NOT_RESOLVED
        for key, ref in plan.rollover:
            found = results.get(ref)
            if isinstance(found, Resolved):
                if found.member.key != key:
                    take(found)
                    remove.append(key)
                    rolled.append(f"{key} → {found.member.name}")
            else:
                refused[ref] = found or NOT_RESOLVED
        keys = {item.key for item in added}
        remove = [key for key in dict.fromkeys(remove) if key not in keys]
        self.note_unresolved(refused, resolved=[ref for ref in plan.resolve if ref not in refused])
        if not added and not remove:
            return None
        payload = {"catalog_revision": catalog.revision, "add": [item.name for item in added],
                   "remove": remove, "rollover": rolled}
        outcome = self._core_state.record_membership(self._contour_id, add=added, remove=remove, mode=NO_ENTRIES,
                                                     payload=payload, action=ACTION_CATALOG)
        if outcome.outcome == ACCEPTED:
            log.info("Состав эмуляции по справочнику (ревизия %s): добавлено %s, снято %s%s — поколение %s",
                     catalog.revision, ", ".join(item.name for item in added) or "—", ", ".join(remove) or "—",
                     f", переход {'; '.join(rolled)}" if rolled else "", outcome.generation)
            if instruments:
                self.on_added(instruments)
        elif outcome.outcome != IGNORED:
            log.warning("Сверка состава эмуляции не записана: %s", outcome.reason)
        return outcome

    def _resolved(self, refs: list[CatalogRef]) -> dict:
        if not refs:
            return {}
        try:
            return dict(self._resolve(refs))
        except Exception as exc:  # noqa: BLE001 — сбой брокера не роняет надзор: повтор на следующей сверке
            log.warning("Инструменты справочника не разрешены: %s", type(exc).__name__)
            return {ref: f"Проверка у брокера не выполнена ({type(exc).__name__})." for ref in refs}

    # --- команды исключения и возврата -------------------------------------------------------
    def exclude(self, names, mode: str, expected: int | None = None) -> CommandOutcome:
        """``…/instruments/remove``: активный участник — снятие и исключение его инструмента; снятый — смена режима."""
        desired = self._core_state.desired(self._contour_id)
        members = () if desired is None else desired.members
        index = CatalogIndex(self._catalog())
        exclusions = self._core_state.exclusions(self._contour_id)
        remove, exclude, rejections = [], [], []
        for name in names:
            by_name = [member for member in members if member.name.upper() == name.strip().upper()]
            ref = index.of_instrument(by_name[0].instrument) if by_name else index.of_name(name)
            if by_name:
                chosen = by_name
            else:
                chosen = [member for member in members if member.active and _same(index.of_instrument(
                    member.instrument), ref)]
            if not chosen and not (index.has_bindings(ref) or _excluded(ref, exclusions)):
                rejections.append((name, UNKNOWN if ref is None or not any(_same(ref, item) for item in index.refs)
                                   else NO_BINDINGS))
                continue
            for member in chosen:
                if member.key not in remove:
                    remove.append(member.key)
            if ref is not None and (any(member.active for member in chosen) or not chosen
                                    or _excluded(ref, exclusions)):
                if not any(_same(ref, item) for item in exclude):
                    exclude.append(ref)
        if rejections:
            return self._rejected(ACTION_EXCLUDE, {"remove": list(names), "mode": mode}, rejections)
        payload = {"remove": list(names), "mode": mode, "exclude": [f"{kind}/{key}" for kind, key in exclude]}
        outcome = self._core_state.record_membership(self._contour_id, remove=remove, exclude=exclude, mode=mode,
                                                     payload=payload, expected=expected, action=ACTION_EXCLUDE)
        return self._answer(outcome, payload)

    def include(self, names, expected: int | None = None) -> CommandOutcome:
        """``…/instruments``: исключение снимается, участник добавляется разрешением ядра; отказ строгий."""
        desired = self._core_state.desired(self._contour_id)
        members = () if desired is None else desired.members
        catalog = self._catalog()
        index = CatalogIndex(catalog)
        exclusions = self._core_state.exclusions(self._contour_id)
        refs: dict[CatalogRef, str] = {}
        rejections = []
        for name in names:
            by_name = next((member for member in members if member.name.upper() == name.strip().upper()), None)
            ref = index.of_instrument(by_name.instrument) if by_name is not None else index.of_name(name)
            if ref is None or not any(_same(ref, item) for item in index.refs):
                rejections.append((name, UNKNOWN))
            elif not index.has_bindings(ref):
                rejections.append((name, NO_BINDINGS))
            elif not any(_same(ref, item) for item in refs):
                refs[ref] = name
        if rejections:
            return self._rejected(ACTION_INCLUDE, {"add": list(names)}, rejections)
        need = [ref for ref in refs if not any(member.active and _same(index.of_instrument(member.instrument), ref)
                                               for member in members)]
        results = self._resolved(need)
        added, instruments = [], []
        for ref in need:
            found = results.get(ref)
            if isinstance(found, Resolved):
                added.append(found.member)
                instruments.append(found.instrument)
            else:
                rejections.append((refs[ref], found or NOT_RESOLVED))
        if rejections:
            return self._rejected(ACTION_INCLUDE, {"add": list(names)}, rejections)
        include = [item.ref for item in exclusions if any(_same(item.ref, ref) for ref in refs)]
        payload = {"add": list(names), "include": [f"{kind}/{key}" for kind, key in include]}
        outcome = self._core_state.record_membership(self._contour_id, add=added, include=include, payload=payload,
                                                     expected=expected, action=ACTION_INCLUDE)
        if outcome.outcome == ACCEPTED:
            self.note_unresolved({}, resolved=need)
            if instruments:
                self.on_added(instruments)
        return self._answer(outcome, payload)

    def _rejected(self, action: str, payload: dict, rejections) -> CommandOutcome:
        self._core_state.record_command(self._contour_id, action, payload, "rejected",
                                        "; ".join(f"{token}: {reason}" for token, reason in rejections))
        return CommandOutcome(422, {"code": "INSTRUMENTS_REJECTED", "message": "Состав не изменён.",
                                    "rejections": [{"token": token, "reason": reason}
                                                   for token, reason in rejections]})

    def _answer(self, outcome, payload: dict) -> CommandOutcome:
        if outcome.outcome in (ACCEPTED, IGNORED):
            log.info("Состав эмуляции: %s — поколение %d", payload, outcome.generation)
            return CommandOutcome(202 if outcome.outcome == ACCEPTED else 200, {"revision": outcome.generation})
        code = "STOPPING" if "останавливается" in outcome.reason else \
            "NOT_RUNNING" if "не работает" in outcome.reason else "MODE_CONFLICT"
        return CommandOutcome(409, {"code": code, "message": f"Состав не изменён: {outcome.reason}."})


def filtered_strategies(catalog, exclusions) -> tuple[dict, dict]:
    """Словари привязок запуска «все с привязками» без исключённых инструментов (design.md решение 5)."""
    share = {key: list(items) for key, items in catalog.share.items()
             if items and not _excluded(("share", key), exclusions)}
    future = {key: list(items) for key, items in catalog.future.items()
              if items and not _excluded(("future", key), exclusions)}
    return share, future


__all__ = ["ACTION_CATALOG", "ACTION_EXCLUDE", "ACTION_INCLUDE", "CatalogIndex", "CatalogRef", "CommandOutcome",
           "CompositionPlan", "EmulationComposer", "Resolved", "contract_expiry", "expiring", "filtered_strategies",
           "plan_composition", "wanted"]
