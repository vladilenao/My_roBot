"""Справочник на ходу (add-binding-catalog-edit, design.md решение 8).

Робот: ``LiveCatalog`` — поставщик текущего снимка; пересобирает его после каждой команды справочника.
Потребители слоя API получают не словари, а карточки текущей ревизии (``LiveCards`` — ``Mapping``).

Контур: ``CatalogFollower`` на границе тика замечает новую ревизию в ``core.sqlite3`` (только чтение),
загружает снимок с проверкой и отдаёт ``CatalogUpdate``; применяет его управление контуром
(``ContourControl`` эмуляции, ``BrokerControl`` контура на брокере) через ``replace_assignments``.
Открытые сделки снимок не трогает: их ведёт профиль из плана.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from src.catalog.model import BindingCatalog
from src.catalog.store import ARCHIVED, DRAFT, read_changes, read_revision
from src.catalog.validation import CatalogError
from src.logging_setup import get_logger

log = get_logger(__name__)

# Контур смотрит ревизию справочника не чаще раза в столько секунд: граница тика бывает и раз в секунду.
FOLLOW_EVERY_SECS = 5.0


class LiveCatalog:
    """Текущий снимок справочника процесса робота: ``current()``, карточки, черновики для истории.

    ``load`` — снимок активных привязок с проверкой (``StoredCatalogSource.load``); ``store`` — ``CatalogStore``.
    """

    def __init__(self, store, load: Callable[[], BindingCatalog], *, initial: BindingCatalog | None = None,
                 validate: Callable[[BindingCatalog], BindingCatalog] | None = None) -> None:
        self._store = store
        self._load = load
        self._validate = validate
        self._lock = threading.Lock()
        self._catalog = initial if initial is not None else load()
        self._rows: tuple[int, dict] | None = None
        self._cards: tuple[int, dict] | None = None
        self._listeners: list[Callable[[BindingCatalog], None]] = []

    def current(self) -> BindingCatalog:
        return self._catalog

    @property
    def revision(self) -> int:
        return self._catalog.revision

    def on_change(self, listener: Callable[[BindingCatalog], None]) -> None:
        self._listeners.append(listener)

    def refresh(self) -> BindingCatalog:
        """После команды справочника: новый снимок; не прошёл проверку — прежний и ошибка в лог."""
        with self._lock:
            try:
                catalog = self._load()
            except CatalogError as exc:
                log.error("Справочник привязок не перечитан, торгует ревизия %s: %s", self._catalog.revision, exc)
                return self._catalog
            changed = catalog.revision != self._catalog.revision
            self._catalog = catalog
        if changed:
            for listener in self._listeners:
                listener(catalog)
        return catalog

    # --- карточки -------------------------------------------------------------
    def cards(self) -> dict[str, dict]:
        """Активные привязки текущей ревизии: ``id`` → карточка (как ``BindingCatalog.cards``)."""
        catalog = self._catalog
        cached = self._cards
        if cached is None or cached[0] != catalog.revision:
            cached = self._cards = (catalog.revision, catalog.cards())
        return cached[1]

    def rows(self) -> dict:
        """Все привязки справочника любого статуса: ``id`` → ``StoredBinding`` (кэш по ревизии)."""
        revision = self._catalog.revision
        cached = self._rows
        if cached is None or cached[0] != revision:
            _, _, bindings = self._store.contents()
            cached = self._rows = (revision, {item.binding_id: item for item in bindings})
        return cached[1]

    def all_cards(self) -> dict[str, dict]:
        """Карточки привязок любого статуса: сделки архивной привязки называют её стратегию."""
        return {binding_id: row.card for binding_id, row in self.rows().items()}

    def reason(self, binding_id: str) -> str | None:
        """Почему привязки нет среди активных: черновик, архив или нет в справочнике."""
        row = self.rows().get(binding_id)
        if row is None:
            return "Привязки нет в справочнике."
        if row.status == DRAFT:
            return "Привязка — черновик: в состав контура входят только активные."
        if row.status == ARCHIVED:
            return "Привязка в архиве справочника."
        return None

    def with_drafts(self, ids) -> tuple[BindingCatalog, list[tuple[str, str]]]:
        """Снимок для прогона истории: активные и названные черновики; отказы ``(id, причина)``."""
        ids = list(dict.fromkeys(ids))
        if not ids:
            return self._catalog, []
        _, refused = self._store.drafts(ids)
        if refused:
            return self._catalog, refused
        catalog = self._store.snapshot(drafts=ids)
        if self._validate is not None:
            catalog = self._validate(catalog)
        return catalog, []


    def only(self, ids) -> tuple[BindingCatalog | None, list[tuple[str, str]], tuple[str, ...]]:
        """Снимок прогона только этих привязок (add-history-series): ``(снимок, отказы, черновики)``."""
        catalog, refused, drafts = self._store.chosen(list(dict.fromkeys(ids)))
        if refused:
            return None, refused, ()
        if self._validate is not None:
            catalog = self._validate(catalog)
        return catalog, [], drafts


class LiveCards(Mapping):
    """Карточки привязок текущей ревизии справочника как ``Mapping``: ``id`` → карточка.

    ``everything`` — привязки любого статуса (имена в ресурсах торговли), иначе только активные (состав).
    """

    def __init__(self, live: LiveCatalog, *, everything: bool = False) -> None:
        self._live = live
        self._everything = everything

    def _cards(self) -> dict:
        return self._live.all_cards() if self._everything else self._live.cards()

    def __getitem__(self, key):
        return self._cards()[key]

    def __iter__(self):
        return iter(self._cards())

    def __len__(self) -> int:
        return len(self._cards())

    def reason(self, binding_id: str) -> str | None:
        return self._live.reason(binding_id)

    def management_type(self, name: str) -> str:
        """Тип профиля управления по имени справочника (add-cluster-exits-profile); нет профиля — имя."""
        return str((self._live.current().management_profiles().get(name) or {}).get("type") or name)

    def status(self, binding_id: str) -> str | None:
        """Статус привязки в справочнике (add-binding-catalog-emulation): доводимые сделки черновика."""
        row = self._live.rows().get(binding_id)
        return None if row is None else row.status


# --- сторона контура ---------------------------------------------------------------
@dataclass(frozen=True)
class CatalogUpdate:
    """Новая ревизия справочника для контура: прежний и новый снимок, изменённые привязки, записи журнала."""

    before: BindingCatalog
    catalog: BindingCatalog
    changed: frozenset[str]
    added: frozenset[str]
    removed: frozenset[str]
    changes: tuple[dict, ...] = field(default=())
    # Привязки, у которых изменился только профиль управления или фильтр (add-binding-catalog-profiles); они же в
    # ``changed``.
    profiled: frozenset[str] = frozenset()

    def changes_of(self, binding_id: str) -> list[dict]:
        return [item for item in self.changes if item.get("entity") == "binding" and item.get("entity_id") == binding_id]

    def profile_changes_of(self, binding_id: str) -> list[dict]:
        """Записи журнала о профилях привязки: профиль управления или фильтр, который был у неё и до, и после
        ревизии. Переключение на другой (в том числе только что созданный) профиль — строка настроек привязки,
        а не перечень параметров нового профиля."""
        before, after = self.before.binding(binding_id), self.catalog.binding(binding_id)
        if before is None or after is None:
            return []
        refs = {(kind, name) for kind, name, old in (("management", after.management, before.management),
                                                     ("filter", after.filter_profile, before.filter_profile),
                                                     ("strategy", after.strategy_profile, before.strategy_profile))
                if name == old and name is not None}
        return [item for item in self.changes if (item.get("entity"), item.get("entity_id")) in refs]


def profiled_bindings(before: BindingCatalog, after: BindingCatalog) -> frozenset[str]:
    """Привязки обоих снимков с тем же ``id`` и настройками, у которых изменился профиль управления, фильтр или
    профиль стратегии (тип, параметры или ревизия профиля; add-binding-catalog-profiles,
    add-cluster-reversal-strategy)."""
    old, new = before.index(), after.index()
    touched = set()
    for key in old.keys() & new.keys():
        binding_before, binding_after = old[key][2], new[key][2]
        strategy_before = before.profile("strategy", binding_before.strategy_profile or "")
        strategy_after = after.profile("strategy", binding_after.strategy_profile or "")
        if old[key] == new[key] and (before.binding_profiles(binding_before) != after.binding_profiles(binding_after)
                                     or strategy_before != strategy_after):
            touched.add(key)
    return frozenset(touched)


def diff_catalogs(before: BindingCatalog, after: BindingCatalog) -> tuple[frozenset, frozenset, frozenset]:
    """``(изменённые, новые, пропавшие)`` ``id`` привязок между снимками; изменённые — и с изменённым профилем."""
    old, new = before.index(), after.index()
    changed = frozenset(key for key in old.keys() & new.keys() if old[key] != new[key])
    return changed | profiled_bindings(before, after), frozenset(new.keys() - old.keys()), \
        frozenset(old.keys() - new.keys())


class CatalogFollower:
    """Ревизия справочника на границе тика контура: только чтение ``core.sqlite3``, не чаще ``every_secs``.

    ``load`` — снимок активных привязок с проверкой; ошибка проверки — контур остаётся на прежнем снимке,
    одна ошибка в лог на ревизию. База не читается — прежний снимок без шума.
    """

    def __init__(self, path: Path | str, *, catalog: BindingCatalog, load: Callable[[], BindingCatalog],
                 contour_id: str = "", every_secs: float = FOLLOW_EVERY_SECS,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._path = Path(path)
        self._catalog = catalog
        self._load = load
        self._contour_id = contour_id
        self._every = every_secs
        self._clock = clock
        self._checked: float | None = None
        self._failed: int | None = None

    @property
    def catalog(self) -> BindingCatalog:
        return self._catalog

    @property
    def revision(self) -> int:
        return self._catalog.revision

    def poll(self) -> CatalogUpdate | None:
        now = self._clock()
        if self._checked is not None and now - self._checked < self._every:
            return None
        self._checked = now
        try:
            revision = read_revision(self._path)
        except sqlite3.Error:
            return None
        if revision is None or revision == self._catalog.revision or revision == self._failed:
            return None
        try:
            catalog = self._load()
        except CatalogError as exc:
            self._failed = revision
            log.error("Контур %s: справочник ревизии %s не применён, торгует ревизия %s: %s", self._contour_id,
                      revision, self._catalog.revision, exc)
            return None
        except sqlite3.Error as exc:
            log.warning("Контур %s: справочник не прочитан (%s), торгует ревизия %s", self._contour_id,
                        type(exc).__name__, self._catalog.revision)
            return None
        before = self._catalog
        try:
            changes = tuple(read_changes(self._path, before.revision, catalog.revision))
        except sqlite3.Error:
            changes = ()
        changed, added, removed = diff_catalogs(before, catalog)
        profiled = profiled_bindings(before, catalog)
        self._catalog = catalog
        self._failed = None
        log.info("Контур %s: справочник ревизии %s → %s применён (изменено привязок %s, из них профилем %s, новых %s, "
                 "ушло %s)", self._contour_id, before.revision, catalog.revision, len(changed), len(profiled),
                 len(added), len(removed))
        return CatalogUpdate(before, catalog, changed, added, removed, changes, profiled)


def replace_assignments(strategies: tuple[dict, dict], catalog: BindingCatalog, *, everything: bool,
                        keep=(), touched=()) -> set[str]:
    """Новая ревизия в словарях стратегий бота (на месте: бот держит те же объекты).

    ``everything`` — эмуляция: словари = все активные привязки снимка и ``keep`` — ``(вид, ключ, привязка)``,
    чьи сделки эмуляция доводит (add-binding-catalog-emulation). Иначе — контур на брокере: в словарях
    только привязки состава, каждая заменяется объектом новой ревизии того же ``id``; привязки, которой нет
    в новой ревизии, остаётся прежней. Возвращает ``id``, чьи привязки изменились, появились или ушли, и
    ``touched`` — привязки словарей, у которых изменился профиль (add-binding-catalog-profiles).
    """
    share, future = strategies
    before = {item.id: item for items in (*share.values(), *future.values()) for item in items}
    if everything:
        for target, source in ((share, catalog.share), (future, catalog.future)):
            target.clear()
            target.update({key: list(items) for key, items in source.items()})
        for kind, key, assignment in keep:
            target = share if kind == "share" else future
            items = target.setdefault(key, [])
            if all(item.id != assignment.id for item in items):
                items.append(assignment)
    else:
        index = catalog.index()
        for target in (share, future):
            for items in target.values():
                items[:] = [index[item.id][2] if item.id in index else item for item in items]
    after = {item.id: item for items in (*share.values(), *future.values()) for item in items}
    return {key for key in before.keys() | after.keys() if before.get(key) != after.get(key)} | \
        (set(touched) & after.keys())


def journal_lines(update: CatalogUpdate, binding_id: str) -> tuple[int | None, int | None, list[str]]:
    """Ревизия привязки «было → стало» и изменённые поля из журнала справочника между ревизиями."""
    from src.catalog.store import setting_changes

    rows = update.changes_of(binding_id)
    lines: list[str] = []
    first = last = {}
    if rows:
        first, last = rows[0].get("before") or {}, rows[-1].get("after") or {}
        lines = setting_changes(first, last)
        if first.get("status") != last.get("status"):
            lines.append(f"статус {first.get('status')} → {last.get('status')}")
    lines += profile_lines(update.profile_changes_of(binding_id))
    if not rows:
        return None, None, lines
    return first.get("revision"), last.get("revision"), lines


def profile_lines(rows: list[dict]) -> list[str]:
    """«профиль управления levels_rr версия 1 → 2: target_R [1.0, 2.0] → [1.0, 3.0]» по записям журнала профилей."""
    from src.catalog.store import PROFILE_TITLES, parameter_changes

    grouped: dict[tuple[str, str], list[dict]] = {}
    for row in rows:
        grouped.setdefault((row.get("entity"), row.get("entity_id")), []).append(row)
    lines = []
    for (kind, name), items in grouped.items():
        first, last = items[0].get("before") or {}, items[-1].get("after") or {}
        changes = parameter_changes(first.get("parameters") or {}, last.get("parameters") or {})
        if first.get("status") != last.get("status") and first:
            changes.append(f"статус {first.get('status')} → {last.get('status')}")
        version = f" версия {first.get('revision')} → {last.get('revision')}" if first else ""
        lines.append(f"{PROFILE_TITLES.get(kind, kind)} {name}{version}: " + ("; ".join(changes) or "изменён"))
    return lines


__all__ = ["CatalogFollower", "CatalogUpdate", "LiveCards", "LiveCatalog", "diff_catalogs",
           "journal_lines", "replace_assignments"]
