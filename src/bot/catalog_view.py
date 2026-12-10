"""Ресурс API ``/api/v1/catalog`` (add-binding-catalog-store, design.md решение 7): справочник только для чтения.

Сводка, инструменты, привязки и журнал изменений — из таблиц справочника ``core.sqlite3``. У привязки —
«где торгуется»: участие в составе каждого контура робота (эмуляция — по инструменту участника, контуры
на брокере — по ``id`` привязки) и её незакрытые сделки в журнале контура (``ContourTrades.binding_trades``).

``ETag`` — ревизия справочника. ``_actions`` — команды справочника, которые сервер примет сейчас, ``_disabled`` —
запрещённые с причиной (add-binding-catalog-edit, design.md решение 6): правила — ``binding_rules`` и
``instrument_rules``, их же вызывают команды (``src.bot.catalog_commands``).
"""

from __future__ import annotations

from dataclasses import replace
from http import HTTPStatus
from typing import Callable, Mapping, Sequence
from urllib.parse import quote, unquote, urlencode

from src.bot import control_views as views
from src.broker_contour.bindings import emulation_traded
from src.catalog.model import FILTER, MANAGEMENT
from src.catalog.store import (ACTIVE, ARCHIVED, BINDING_STATUSES, DRAFT, INSTRUMENT_STATUSES, INSTRUMENT_TYPES,
                               PROFILE_STATUSES, PROFILE_TITLES, StoredBinding, StoredInstrument, StoredProfile,
                               instrument_ref, profile_archive_refusal, profile_ref)
from src.catalog.validation import PROFILE_KINDS

EMULATION = "emulation"
REMOVED = "removed"
# Названия контуров в причинах отказа; контуры вида «счёт» дописывает сборка по описаниям.
CONTOUR_TITLES = {EMULATION: "Эмуляция", "sandbox": "Песочница"}
CHANGES_LIMIT_DEFAULT = 100
CHANGES_LIMIT_MAX = 1000
CARD_CHANGES = 20
JOURNAL_OK, JOURNAL_MISSING, JOURNAL_UNAVAILABLE = "ok", "missing", "unavailable"


class CatalogViewError(Exception):
    """Отказ ресурса справочника: код HTTP, код ошибки, причина."""

    def __init__(self, status: HTTPStatus, code: str, detail: str, extra: dict | None = None):
        super().__init__(detail)
        self.status, self.code, self.detail, self.extra = status, code, detail, extra


def _bad(detail: str) -> CatalogViewError:
    return CatalogViewError(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", detail)


def _missing(detail: str) -> CatalogViewError:
    return CatalogViewError(HTTPStatus.NOT_FOUND, "NOT_FOUND", detail)


def _one(query: Mapping[str, list[str]], key: str, allowed=None) -> str | None:
    values = query.get(key)
    if values is None:
        return None
    if len(values) != 1 or not values[0].strip():
        raise _bad(f"{key} — одно непустое значение.")
    value = values[0].strip()
    if allowed is not None and value not in allowed:
        raise _bad(f"{key} — одно из: {', '.join(allowed)}.")
    return value


def _integer(query: Mapping[str, list[str]], key: str, low: int, high: int | None = None) -> int | None:
    value = _one(query, key)
    if value is None:
        return None
    if not value.isdigit() or int(value) < low or (high is not None and int(value) > high):
        raise _bad(f"{key} — целое число от {low}" + (f" до {high}." if high is not None else "."))
    return int(value)


def _known(query: Mapping[str, list[str]], allowed: tuple[str, ...]) -> None:
    unknown = sorted(set(query) - set(allowed))
    if unknown:
        raise _bad(f"Неизвестные параметры: {', '.join(unknown)}; допустимые: {', '.join(allowed) or 'нет'}.")


def instrument_href(instrument_type: str, key: str) -> str:
    return f"{views.CATALOG_INSTRUMENTS}/{instrument_type}/{quote(key, safe='')}"


def binding_href(binding_id: str) -> str:
    return f"{views.CATALOG_BINDINGS}/{quote(binding_id, safe='')}"


def profile_href(kind: str, name: str) -> str:
    return f"{views.CATALOG_PROFILES}/{kind}/{quote(name, safe='')}"


def _href(path: str, **query: str | None) -> str:
    pairs = [(key, value) for key, value in query.items() if value is not None]
    return path + (f"?{urlencode(pairs)}" if pairs else "")


# --- правила команд (add-binding-catalog-edit, design.md решения 5–7) -------------------
def _action(name: str, title: str, method: str, href: str, body: dict | None = None, confirm: str | None = None
            ) -> dict:
    action = {"name": name, "title": title, "method": method, "href": href}
    if body is not None:
        action["body"] = body
    if confirm is not None:
        action["confirm"] = confirm
    return action


def _disabled(name: str, title: str, reason: str) -> dict:
    return {"name": name, "title": title, "reason": reason}


DEACTIVATE, ARCHIVE = "deactivate", "archive"
# Контуры, чей состав задаёт справочник (add-binding-catalog-emulation, design.md решение 7): участие в составе
# переходы статусов не держит, а снятую в черновик привязку контур доводит сам.
CATALOG_DRIVEN = (EMULATION,)


def in_use_reason(where: Mapping[str, dict], titles: Mapping[str, str], action: str = ARCHIVE) -> str | None:
    """Почему привязку нельзя снять в черновик (``deactivate``) или в архив (``archive``): состав контура на брокере,
    незакрытые сделки, нечитаемый журнал. Эмуляция состав не держит; её сделки и журнал не держат черновик."""
    ignored = CATALOG_DRIVEN if action == DEACTIVATE else ()
    members = [titles.get(contour, contour) for contour, info in where.items()
               if info.get("member") == ACTIVE and contour not in CATALOG_DRIVEN]
    if members:
        return f"Привязка в составе контура: {', '.join(members)}. Сначала уберите её из состава."
    broken = [titles.get(contour, contour) for contour, info in where.items()
              if info.get("journal") == JOURNAL_UNAVAILABLE and contour not in ignored]
    if broken:
        return f"Журнал контура не читается ({', '.join(broken)}): нельзя проверить, что сделок нет."
    trades = [f"{titles.get(contour, contour)} — {(info.get('open') or 0) + (info.get('pending') or 0)}"
              for contour, info in where.items()
              if (info.get("open") or 0) + (info.get("pending") or 0) and contour not in ignored]
    if trades:
        return f"У привязки незакрытые сделки: {', '.join(trades)}."
    return None


def confirm_text(where: Mapping[str, dict], confirm: Mapping[str, str]) -> str | None:
    """Привязка торгует на реальном счёте — текст подтверждения правки; иначе ``None``."""
    contours = [title for contour, title in confirm.items() if (where.get(contour) or {}).get("member") == ACTIVE]
    if not contours:
        return None
    names = ", ".join(f"«{title}»" for title in contours)
    return (f"Привязка торгует в {names}: новые настройки подействуют на новые входы реального счёта, "
            "открытые сделки — по своему плану. Повторите с confirm: true.")


SETTINGS_BODY = {"management": "", "filter": "", "priority": 0, "clusters": ""}


def profile_confirm_text(kind: str, name: str, trading: Mapping[str, list[str]], confirm: Mapping[str, str]
                         ) -> str | None:
    """Профиль ведёт привязки в составе контура вида «счёт» — текст подтверждения правки; иначе ``None``
    (add-binding-catalog-profiles, design.md решение 8). ``trading`` — контур → привязки профиля в его составе."""
    parts = []
    for contour, title in confirm.items():
        ids = trading.get(contour) or []
        if ids:
            shown = ", ".join(ids[:5]) + (" …" if len(ids) > 5 else "")
            parts.append(f"«{title}»: {shown}")
    if not parts:
        return None
    return (f"{PROFILE_TITLES[kind].capitalize()} {name} ведёт привязки {'; '.join(parts)}: новые параметры "
            "подействуют на новые входы реального счёта, открытые сделки — по своему плану. Повторите с confirm: true.")


def profile_trading(users: list[StoredBinding], where: Mapping[str, Mapping[str, dict]]) -> dict[str, list[str]]:
    """Контур → привязки профиля, которые сейчас в его составе (``member = active``)."""
    trading: dict[str, list[str]] = {}
    for item in users:
        for contour, info in where.get(item.binding_id, {}).items():
            if info.get("member") == ACTIVE:
                trading.setdefault(contour, []).append(item.binding_id)
    return trading


def profile_rules(item: StoredProfile, users: list[StoredBinding], trading: Mapping[str, list[str]], *,
                  confirm: Mapping[str, str]) -> tuple[list[dict], list[dict]]:
    """Команды профиля: ``(_actions, _disabled)``; ``users`` — неархивные привязки на профиле."""
    href = profile_href(item.kind, item.name)
    copy = _action("copy", "Скопировать как новый", "POST", href + "/copy", {"name": "", "parameters": {}})
    if item.status == ARCHIVED:
        return [_action("restore", "Вернуть из архива", "POST", href + "/restore", {}), copy], []
    text = profile_confirm_text(item.kind, item.name, trading, confirm)
    edit = _action("edit", "Изменить параметры", "PATCH", href,
                   {"parameters": {}, **({"confirm": True} if text else {})}, text)
    actions = [edit, copy]
    if users:
        return actions, [_disabled("archive", "В архив",
                                   profile_archive_refusal(item.kind, item.name, [row.binding_id for row in users]))]
    return actions + [_action("archive", "В архив", "POST", href + "/archive", {})], []


def binding_rules(item: StoredBinding, where: Mapping[str, dict], *, instrument_active: bool,
                  titles: Mapping[str, str], confirm: Mapping[str, str]) -> tuple[list[dict], list[dict]]:
    """Команды привязки: ``(_actions, _disabled)``. Статус → набор команд; «можно ли» — по составу и сделкам."""
    href = binding_href(item.binding_id)
    actions, disabled = [], []
    copy = _action("copy", "Скопировать как новую", "POST", href + "/copy", {"status": DRAFT})
    if item.status != ARCHIVED:
        text = confirm_text(where, confirm)
        body = {**SETTINGS_BODY, **({"confirm": True} if text else {})}
        actions.append(_action("edit", "Изменить настройки", "PATCH", href, body, text))
    if instrument_active:
        actions.append(copy)
    else:
        disabled.append(_disabled("copy", copy["title"], "Инструмент в архиве: сначала верните его."))
    if item.status == DRAFT:
        if instrument_active:
            actions.append(_action("activate", "Сделать активной", "POST", href + "/status", {"status": ACTIVE}))
        else:
            disabled.append(_disabled("activate", "Сделать активной", "Инструмент в архиве: сначала верните его."))
    if item.status != ARCHIVED:
        changes = ([(DEACTIVATE, "Снять в черновик", "/status", {"status": DRAFT})] if item.status == ACTIVE
                   else []) + [(ARCHIVE, "В архив", "/archive", {})]
        for name, title, tail, body in changes:
            reason = in_use_reason(where, titles, name)
            if reason is None:
                actions.append(_action(name, title, "POST", href + tail, body))
            else:
                disabled.append(_disabled(name, title, reason))
    return actions, disabled


def instrument_rules(item: StoredInstrument, bindings) -> tuple[list[dict], list[dict]]:
    """Команды инструмента: ``(_actions, _disabled)``."""
    href = instrument_href(item.instrument_type, item.key)
    if item.status == ARCHIVED:
        return ([_action("restore", "Вернуть из архива", "POST", href + "/restore", {})],
                [_disabled("add-binding", "Добавить привязку", "Инструмент в архиве: сначала верните его.")])
    actions = [_action("add-binding", "Добавить привязку", "POST", views.CATALOG_BINDINGS,
                       {"instrument": {"type": item.instrument_type, "key": item.key}, "strategy": "",
                        "management": "", "status": DRAFT}),
               _action("set-timeframe", "ТФ по умолчанию", "PATCH", href, {"timeframe": item.timeframe})]
    live = [binding.binding_id for binding in bindings if binding.status != ARCHIVED
            and (binding.instrument_type, binding.instrument_key) == (item.instrument_type, item.key)]
    if live:
        from src.catalog.store import instrument_archive_refusal

        return actions, [_disabled("archive", "В архив", instrument_archive_refusal(live))]
    return actions + [_action("archive", "В архив", "POST", href + "/archive", {})], []


def summary_actions() -> list[dict]:
    return [_action("add-instrument", "Добавить инструмент", "POST", views.CATALOG_INSTRUMENTS,
                    {"type": "share", "key": ""}),
            _action("add-binding", "Добавить привязку", "POST", views.CATALOG_BINDINGS,
                    {"instrument": {"type": "share", "key": ""}, "strategy": "", "management": "", "status": DRAFT}),
            _action("add-profile", "Добавить профиль", "POST", views.CATALOG_PROFILES,
                    {"kind": MANAGEMENT, "name": "", "type": "", "parameters": {}}),
            # Выгрузка и загрузка (add-binding-catalog-export): проверка по умолчанию, применение — с If-Match.
            _action("export", "Выгрузить", "GET", views.CATALOG_EXPORT),
            _action("import", "Загрузить", "POST", views.CATALOG_IMPORT, {"catalog": {}, "dry_run": True})]


class CatalogView:
    """Справочник для API: таблицы справочника, состав контуров, журналы сделок контуров.

    ``trading`` — номер контура → ресурс торговли (``ContourTrades``); ``members`` — номер контура →
    участники его желаемого состава; ``divergence`` — сводка справочника старта робота (``legacy_config``).
    """

    def __init__(self, *, store, trading: Mapping, members: Callable[[str], tuple],
                 divergence: Callable[[], dict | None] = lambda: None, titles: Mapping[str, str] | None = None,
                 confirm: Mapping[str, str] | None = None, timeframes: Sequence[str] | None = None,
                 history=None) -> None:
        self._store = store
        # Очередь прогонов истории (``HistoryRuns``) — ступень «История» статистики (add-binding-stats-api).
        self._history = history
        # Лестница ТФ робота для вариантов конструктора (add-strategy-parts-api); по умолчанию — ``TIMEFRAMES``.
        self._timeframes = tuple(timeframes) if timeframes is not None else None
        self._trading = trading
        self._members = members
        self._divergence = divergence
        # Названия контуров в причинах; ``confirm`` — контуры вида «счёт»: номер → название (правка с подтверждением).
        self.titles = {**CONTOUR_TITLES, **(titles or {})}
        self.confirm = dict(confirm or {})
        # Команды справочника (src.bot.catalog_commands.CatalogCommands) или None — только чтение.
        self.commands = None

    # --- вход ------------------------------------------------------------------
    def get(self, path: str, query: Mapping[str, list[str]]) -> tuple[dict, int]:
        """Ответ на ``GET`` пути справочника и ревизия для ``ETag``."""
        state, instruments, bindings = self._store.contents()
        if state is None:
            raise CatalogViewError(HTTPStatus.SERVICE_UNAVAILABLE, "CATALOG_NOT_READY",
                                   "Справочника ещё нет: его импортирует ядро при старте робота.")
        parts = path_parts(path)
        if not parts:
            return self.summary(query, state, instruments, bindings), state.revision
        if parts == ["instruments"]:
            return self.instruments(query, instruments, bindings), state.revision
        if parts[0] == "instruments" and len(parts) == 3:
            return self.instrument(query, parts[1], parts[2], instruments, bindings), state.revision
        if parts == ["bindings"]:
            return self.bindings(query, instruments, bindings), state.revision
        if parts[0] == "bindings" and len(parts) == 2:
            return self.binding(query, parts[1], instruments, bindings), state.revision
        if parts[0] == "bindings" and len(parts) == 3 and parts[2] == "stats":
            return self.binding_stats(query, parts[1], instruments, bindings), state.revision
        if parts[0] == "bindings" and len(parts) == 3 and parts[2] == "signals":
            return self.binding_signals(query, parts[1], instruments, bindings), state.revision
        if parts[0] == "strategies" and len(parts) == 3 and parts[2] == "stats":
            return self.strategy_stats(query, parts[1], bindings), state.revision
        if parts == ["changes"]:
            return self.changes(query), state.revision
        if parts == ["export"]:
            from src import __version__

            _known(query, ())
            exported = self._store.export(robot_version=__version__)
            return exported, exported["revision"]
        if parts == ["profiles"]:
            return self.profiles(query, bindings), state.revision
        if parts == ["parts"]:
            return self.parts(query), state.revision
        if parts == ["parts", "options"]:
            return self.part_options(query, bindings), state.revision
        if parts[0] == "profiles" and len(parts) == 3:
            return self.profile(query, parts[1], parts[2], bindings), state.revision
        raise _missing("Эндпоинт не найден.")

    # --- ресурсы ---------------------------------------------------------------
    def summary(self, query, state, instruments, bindings) -> dict:
        _known(query, ())
        divergence = self._divergence() or {}
        return {
            "revision": state.revision, "imported_at": state.imported_at, "import_source": state.import_source,
            "updated_at": state.updated_at,
            "instruments": {status: sum(item.status == status for item in instruments)
                            for status in INSTRUMENT_STATUSES},
            "bindings": _counts(bindings),
            "profiles": _profile_counts(self._store.profiles()),
            "edited": self._store.edited(),
            # Старые секции привязок и профилей в robot.toml (add-binding-catalog-export): что удалить.
            "legacy_config": divergence.get("legacy_config"),
            "_links": views.links(self=views.CATALOG, instruments=views.CATALOG_INSTRUMENTS,
                                  bindings=views.CATALOG_BINDINGS, profiles=views.CATALOG_PROFILES,
                                  changes=views.CATALOG_CHANGES, export=views.CATALOG_EXPORT,
                                  parts=views.CATALOG_PARTS, home=views.HOME, **{"import": views.CATALOG_IMPORT}),
            "_actions": summary_actions() if self.commands is not None else [],
            "_disabled": [],
        }

    def instruments(self, query, instruments, bindings) -> dict:
        _known(query, ("type", "status"))
        kind = _one(query, "type", INSTRUMENT_TYPES)
        status = _one(query, "status", INSTRUMENT_STATUSES)
        items = [self._instrument_view(item, bindings) for item in instruments
                 if (kind is None or item.instrument_type == kind) and (status is None or item.status == status)]
        return {"items": items,
                "_links": views.links(self=_href(views.CATALOG_INSTRUMENTS, type=kind, status=status),
                                      catalog=views.CATALOG)}

    def instrument(self, query, kind: str, key: str, instruments, bindings) -> dict:
        _known(query, ())
        found = next((item for item in instruments if item.instrument_type == kind and item.key == key), None)
        if found is None:
            raise _missing(f"Инструмента {kind}/{key} нет в справочнике.")
        own = [item for item in bindings if (item.instrument_type, item.instrument_key) == (kind, key)]
        where = self.where(own)
        return {**self._instrument_view(found, bindings),
                "bindings": [self._binding_view(item, where[item.binding_id], _active(instruments)) for item in own]}

    def bindings(self, query, instruments, bindings) -> dict:
        _known(query, ("type", "instrument", "status", "strategy", "management", "filter"))
        kind = _one(query, "type", INSTRUMENT_TYPES)
        instrument = _one(query, "instrument")
        status = _one(query, "status", BINDING_STATUSES)
        strategy = _one(query, "strategy")
        management = _one(query, "management")
        signal_filter = _one(query, "filter")
        chosen = [item for item in bindings
                  if (kind is None or item.instrument_type == kind)
                  and (instrument is None or item.instrument_key.upper() == instrument.upper())
                  and (status is None or item.status == status)
                  and (strategy is None or item.strategy == strategy)
                  and (management is None or item.management == management)
                  and (signal_filter is None or item.filter_profile == signal_filter)]
        where = self.where(chosen)
        active = _active(instruments)
        return {"items": [self._binding_view(item, where[item.binding_id], active) for item in chosen],
                "_links": views.links(self=_href(views.CATALOG_BINDINGS, type=kind, instrument=instrument,
                                                 status=status, strategy=strategy, management=management,
                                                 filter=signal_filter), catalog=views.CATALOG)}

    def binding(self, query, binding_id: str, instruments, bindings) -> dict:
        _known(query, ())
        found = next((item for item in bindings if item.binding_id == binding_id), None)
        if found is None:
            raise _missing(f"Привязки {binding_id!r} нет в справочнике.")
        where = self.where([found])[binding_id]
        return {**self._binding_view(found, where, _active(instruments)),
                "contours": [{"contour": contour, **info} for contour, info in where.items()],
                "changes": self._store.changes(entity="binding", entity_id=binding_id, limit=CARD_CHANGES)}

    def binding_stats(self, query, binding_id: str, instruments, bindings) -> dict:
        """Статистика привязки по ступеням (add-binding-stats-api): паспорт привязки."""
        found = next((item for item in bindings if item.binding_id == binding_id), None)
        if found is None:
            raise _missing(f"Привязки {binding_id!r} нет в справочнике.")
        where = self.where([found])[binding_id]
        card = self._binding_view(found, where, _active(instruments))
        return self.stats.binding(binding_id, card, where, query)

    def binding_signals(self, query, binding_id: str, instruments, bindings) -> dict:
        """Сигналы привязки на ступени и их судьба (add-decision-trace-api): «Расчёты и решения» паспорта."""
        from src.bot.binding_signals import binding_signals

        found = next((item for item in bindings if item.binding_id == binding_id), None)
        if found is None:
            raise _missing(f"Привязки {binding_id!r} нет в справочнике.")
        where = self.where([found])[binding_id]
        return binding_signals(binding_id=binding_id, card={"strategy": found.strategy, "timeframe": found.timeframe},
                               where=where, trading=self._trading, titles=self.titles,
                               history=self._history, query=query)

    def strategy_stats(self, query, name: str, bindings) -> dict:
        """Сводка стратегии по ступеням для витрины (add-binding-stats-api): сделки всех её привязок вместе."""
        from src.catalog.parts import strategy_entry
        from src.strategies.registry import strategy_names

        if name not in strategy_names():
            raise _missing(f"Стратегии {name!r} нет в роботе.")
        own = [item for item in bindings if item.strategy == name]
        entry = strategy_entry(name)
        return self.stats.strategy({key: entry[key] for key in ("name", "title", "style")}, own, self.where(own),
                                   query)

    @property
    def stats(self):
        from src.bot.binding_stats import BindingStats

        return BindingStats(trading=self._trading, titles=self.titles, history=self._history, drift=self.drift_rules)

    def drift_rules(self, contour: str) -> dict[str, dict | None] | None:
        """Правила отключения участников контура вида «счёт» (add-launch-guard); у других контуров — ``None``."""
        if contour not in self.confirm:
            return None
        return {member.key: member.drift for member in self._members(contour)}

    def changes(self, query) -> dict:
        _known(query, ("binding", "instrument", "profile", "limit", "before"))
        binding = _one(query, "binding")
        instrument = _one(query, "instrument")
        profile = _one(query, "profile")
        if sum(item is not None for item in (binding, instrument, profile)) > 1:
            raise _bad("binding, instrument и profile вместе не задаются.")
        limit = _integer(query, "limit", 1, CHANGES_LIMIT_MAX) or CHANGES_LIMIT_DEFAULT
        before = _integer(query, "before", 1)
        entity, entity_id = ("binding", binding) if binding is not None else \
            ("instrument", instrument) if instrument is not None else (None, None)
        if profile is not None:
            kind, _, name = profile.partition(":")
            if kind not in PROFILE_KINDS or not name:
                raise _bad("profile — вид и имя: management:levels_rr или filter:triple_screen.")
            entity, entity_id = kind, name
        items = self._store.changes(entity=entity, entity_id=entity_id, before=before, limit=limit)
        links = {"self": _href(views.CATALOG_CHANGES, binding=binding, instrument=instrument, profile=profile,
                               limit=str(limit), before=None if before is None else str(before)),
                 "catalog": views.CATALOG}
        if len(items) == limit:
            links["earlier"] = _href(views.CATALOG_CHANGES, binding=binding, instrument=instrument, profile=profile,
                                     limit=str(limit), before=str(items[-1]["id"]))
        return {"items": items, "_links": views.links(**links)}

    # --- профили (add-binding-catalog-profiles, design.md решение 12) -------------
    def profiles(self, query, bindings) -> dict:
        _known(query, ("kind", "type", "status"))
        kind = _one(query, "kind", PROFILE_KINDS)
        profile_type = _one(query, "type")
        status = _one(query, "status", PROFILE_STATUSES)
        chosen = [item for item in self._store.profiles()
                  if (kind is None or item.kind == kind) and (profile_type is None or item.profile_type == profile_type)
                  and (status is None or item.status == status)]
        where = self.where([item for item in bindings if item.status != ARCHIVED]) if chosen else {}
        return {"items": [self._profile_view(item, bindings, where) for item in chosen],
                "_links": views.links(self=_href(views.CATALOG_PROFILES, kind=kind, type=profile_type, status=status),
                                      catalog=views.CATALOG)}

    def profile(self, query, kind: str, name: str, bindings) -> dict:
        _known(query, ())
        found = next((item for item in self._store.profiles() if (item.kind, item.name) == (kind, name)), None)
        if found is None:
            raise _missing(f"{PROFILE_TITLES.get(kind, 'профиль').capitalize()} {name!r} нет в справочнике.")
        own = _profile_bindings(found, bindings)
        where = self.where([item for item in own if item.status != ARCHIVED])
        return {**self._profile_view(found, bindings, where),
                "bindings": [{"id": item.binding_id, "status": item.status,
                              "instrument": {"type": item.instrument_type, "key": item.instrument_key},
                              "strategy": item.strategy, "timeframe": item.timeframe,
                              "trades_in": [contour for contour, info in where.get(item.binding_id, {}).items()
                                            if info["member"] == ACTIVE],
                              "_links": views.links(self=binding_href(item.binding_id))} for item in own],
                "changes": self._store.changes(entity=kind, entity_id=name, limit=CARD_CHANGES)}

    def _profile_view(self, item: StoredProfile, bindings, where: Mapping[str, dict]) -> dict:
        own = _profile_bindings(item, bindings)
        users = [row for row in own if row.status != ARCHIVED]
        trading = profile_trading(users, where)
        actions, disabled = profile_rules(item, users, trading, confirm=self.confirm) \
            if self.commands is not None else ([], [])
        href = profile_href(item.kind, item.name)
        return {"kind": item.kind, "name": item.name, "type": item.profile_type,
                "parameters": {key: value for key, value in item.parameters.items() if key != "type"},
                "status": item.status, "revision": item.revision, "catalog_revision": item.catalog_revision,
                "created_at": item.created_at, "updated_at": item.updated_at, "counts": _counts(own),
                "trades_in": sorted(trading),
                "_links": views.links(self=href, bindings=_href(views.CATALOG_BINDINGS, **{
                    "management" if item.kind == MANAGEMENT else "filter": item.name}),
                    changes=_href(views.CATALOG_CHANGES, profile=profile_ref(item.kind, item.name))),
                "_actions": actions, "_disabled": disabled}

    # --- составные части (add-strategy-parts-api) ------------------------------
    def timeframes(self) -> tuple[str, ...]:
        if self._timeframes is None:
            from src.config import TIMEFRAMES

            self._timeframes = tuple(TIMEFRAMES)
        return self._timeframes

    def parts(self, query) -> dict:
        from src.catalog.parts import parts_reference

        _known(query, ())
        from src.bot.binding_stats import strategy_href

        reference = parts_reference()
        for entry in reference["strategies"]:
            entry["_links"] = views.links(stats=strategy_href(entry["name"]))
        return {**reference, "_links": views.links(self=views.CATALOG_PARTS,
                                                           options=views.CATALOG_PART_OPTIONS, catalog=views.CATALOG)}

    def part_options(self, query, bindings) -> dict:
        """Варианты шагов конструктора: доступность — теми же правилами, что отказ команд справочника."""
        from src.catalog.parts import Choice, part_options
        from src.clusters.settings import MODES
        from src.strategies.registry import strategy_names

        keys = ("strategy", "timeframe", "instrument", "filter", "management", "clusters")
        _known(query, keys)
        profiles = self._store.profiles()
        active = [item for item in profiles if item.status == ACTIVE]
        timeframes = self.timeframes()
        strategy = _one(query, "strategy", tuple(strategy_names()))
        timeframe = _one(query, "timeframe", timeframes)
        signal_filter = _one(query, "filter", tuple(item.name for item in active if item.kind == FILTER))
        management = _one(query, "management", tuple(item.name for item in active if item.kind == MANAGEMENT))
        clusters = _one(query, "clusters", MODES)
        instrument = _instrument_query(_one(query, "instrument"))
        choice = Choice(strategy=strategy, timeframe=timeframe, instrument=instrument, filter=signal_filter,
                        management=management, clusters=clusters)
        result = part_options(choice, profiles=profiles, bindings=bindings, timeframes=timeframes)
        result["duplicates"] = [{"id": item.binding_id, "status": item.status,
                                 "_links": views.links(self=binding_href(item.binding_id))}
                                for item in result["duplicates"]]
        chosen = {key: getattr(choice, key) for key in keys}
        chosen["instrument"] = None if instrument is None else {"type": instrument[0], "key": instrument[1]}
        return {"choice": chosen, **result,
                "_links": views.links(self=_href(views.CATALOG_PART_OPTIONS, **{
                    key: query[key][0] for key in keys if key in query}), parts=views.CATALOG_PARTS,
                    catalog=views.CATALOG)}

    # --- части ответа ----------------------------------------------------------
    def _instrument_view(self, item: StoredInstrument, bindings) -> dict:
        own = [binding for binding in bindings
               if (binding.instrument_type, binding.instrument_key) == (item.instrument_type, item.key)]
        actions, disabled = instrument_rules(item, own) if self.commands is not None else ([], [])
        return {"type": item.instrument_type, "key": item.key, "timeframe": item.timeframe, "status": item.status,
                "catalog_revision": item.catalog_revision, "created_at": item.created_at,
                "updated_at": item.updated_at, "counts": _counts(own),
                "_links": views.links(self=instrument_href(item.instrument_type, item.key),
                                      bindings=_href(views.CATALOG_BINDINGS, type=item.instrument_type,
                                                     instrument=item.key),
                                      changes=_href(views.CATALOG_CHANGES,
                                                    instrument=instrument_ref(item.instrument_type, item.key))),
                "_actions": actions, "_disabled": disabled}

    def binding_rules(self, item: StoredBinding, where: dict[str, dict], active: set) -> tuple[list[dict], list[dict]]:
        return binding_rules(item, where, instrument_active=(item.instrument_type, item.instrument_key) in active,
                             titles=self.titles, confirm=self.confirm)

    def _binding_view(self, item: StoredBinding, where: dict[str, dict], active: set) -> dict:
        actions, disabled = self.binding_rules(item, where, active) if self.commands is not None else ([], [])
        return {"id": item.binding_id, "instrument": {"type": item.instrument_type, "key": item.instrument_key},
                "strategy": item.strategy, "timeframe": item.timeframe, "filter": item.filter_profile,
                "management": item.management, "priority": item.priority, "clusters": item.clusters,
                "strategy_profile": item.strategy_profile,
                "status": item.status, "revision": item.revision, "catalog_revision": item.catalog_revision,
                "created_at": item.created_at, "updated_at": item.updated_at,
                "trades_in": [contour for contour, info in where.items() if info["member"] == ACTIVE],
                "open_trades": sum((info["open"] or 0) + (info["pending"] or 0) for info in where.values()),
                "_links": views.links(self=binding_href(item.binding_id),
                                      instrument=instrument_href(item.instrument_type, item.instrument_key),
                                      management=profile_href(MANAGEMENT, item.management),
                                      filter=profile_href(FILTER, item.filter_profile),
                                      **({} if item.strategy_profile is None else {
                                          "strategy_profile": profile_href("strategy", item.strategy_profile)}),
                                      changes=_href(views.CATALOG_CHANGES, binding=item.binding_id),
                                      stats=binding_href(item.binding_id) + "/stats",
                                      signals=binding_href(item.binding_id) + "/signals"),
                "_actions": actions, "_disabled": disabled}

    def where(self, bindings: list[StoredBinding]) -> dict[str, dict[str, dict]]:
        """«Где торгуется»: ``id`` → контур → участие в составе, сделки с позицией и без, состояние журнала."""
        from src.bot.trades_view import TradesError

        result: dict[str, dict[str, dict]] = {item.binding_id: {} for item in bindings}
        if not bindings:
            return result
        for contour, trading in self._trading.items():
            try:
                trades = trading.binding_trades()
                journal = JOURNAL_OK if trades is not None else JOURNAL_MISSING
            except TradesError:
                trades, journal = None, JOURNAL_UNAVAILABLE
            members = tuple(self._members(contour))
            for item in bindings:
                counts = (trades or {}).get(item.binding_id, {})
                result[item.binding_id][contour] = {
                    "member": membership(item, members, contour),
                    "open": None if journal == JOURNAL_UNAVAILABLE else counts.get("open", 0),
                    "pending": None if journal == JOURNAL_UNAVAILABLE else counts.get("pending", 0),
                    "journal": journal}
        return result


def _instrument_query(value: str | None) -> tuple[str, str] | None:
    """``share:SBER`` / ``future:si`` → тип и ключ в виде справочника."""
    if value is None:
        return None
    from src.catalog.validation import CatalogError, check_instrument

    kind, _, key = value.partition(":")
    try:
        return kind, check_instrument(kind, key)
    except CatalogError as exc:
        raise _bad(f"instrument — тип и ключ: share:SBER или future:SI; {exc}") from None


def _active(instruments) -> set[tuple[str, str]]:
    return {(item.instrument_type, item.key) for item in instruments if item.status == ACTIVE}


def path_parts(path: str) -> list[str]:
    """Части пути после ``/api/v1/catalog``: ``["bindings", "share-sber-flat", "archive"]``."""
    tail = path[len(views.CATALOG):].strip("/")
    return [unquote(part) for part in tail.split("/")] if tail else []


def _profile_bindings(item: StoredProfile, bindings) -> list[StoredBinding]:
    """Привязки любого статуса, которые ссылаются на профиль."""
    if item.kind == MANAGEMENT:
        return [row for row in bindings if row.management == item.name]
    return [row for row in bindings if row.filter_profile == item.name]


def _profile_counts(profiles) -> dict[str, dict[str, int]]:
    return {kind: {status: sum(item.kind == kind and item.status == status for item in profiles)
                   for status in PROFILE_STATUSES} for kind in PROFILE_KINDS}


def _counts(bindings) -> dict[str, int]:
    return {status: sum(item.status == status for item in bindings) for status in (DRAFT, ACTIVE, ARCHIVED)}


def membership(item: StoredBinding, members: tuple, contour: str) -> str | None:
    """Участие привязки в составе контура: ``active``, ``removed`` (снята, доводит сделки) или ``None``."""
    if contour == EMULATION:
        # Эмуляция торгует инструментами и только активными привязками снимка: черновик и архив её
        # участниками не бывают, даже если их инструмент в составе (add-binding-catalog-edit).
        if item.status != ACTIVE:
            return None
        # Привязка в составе, если её инструмент — участник.
        card = {"instrument_type": item.instrument_type, "instrument": item.instrument_key}
        if emulation_traded(card, [member for member in members if member.active]):
            return ACTIVE
        removed = [replace(member, active=True) for member in members if not member.active]
        return REMOVED if emulation_traded(card, removed) else None
    member = next((member for member in members if member.key == item.binding_id), None)
    if member is None:
        return None
    return ACTIVE if member.active else REMOVED

