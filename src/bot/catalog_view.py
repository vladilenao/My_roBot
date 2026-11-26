"""Ресурс API ``/api/v1/catalog`` (add-binding-catalog-store, design.md решение 7): справочник только для чтения.

Сводка, инструменты, привязки и журнал изменений — из таблиц справочника ``core.sqlite3``. У привязки —
«где торгуется»: участие в составе каждого контура робота (эмуляция — по инструменту участника, контуры
на брокере — по ``id`` привязки) и её незакрытые сделки в журнале контура (``ContourTrades.binding_trades``).

``ETag`` — ревизия справочника. ``_actions`` пустые: правка через API — этап К2.
"""

from __future__ import annotations

from dataclasses import replace
from http import HTTPStatus
from typing import Callable, Mapping
from urllib.parse import quote, unquote, urlencode

from src.bot import control_views as views
from src.broker_contour.bindings import emulation_traded
from src.catalog.store import (ACTIVE, ARCHIVED, BINDING_STATUSES, DRAFT, INSTRUMENT_STATUSES, INSTRUMENT_TYPES,
                               StoredBinding, StoredInstrument, instrument_ref)

EMULATION = "emulation"
CHANGES_LIMIT_DEFAULT = 100
CHANGES_LIMIT_MAX = 1000
CARD_CHANGES = 20
JOURNAL_OK, JOURNAL_MISSING, JOURNAL_UNAVAILABLE = "ok", "missing", "unavailable"


class CatalogViewError(Exception):
    """Отказ ресурса справочника: код HTTP, код ошибки, причина."""

    def __init__(self, status: HTTPStatus, code: str, detail: str):
        super().__init__(detail)
        self.status, self.code, self.detail = status, code, detail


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


def _href(path: str, **query: str | None) -> str:
    pairs = [(key, value) for key, value in query.items() if value is not None]
    return path + (f"?{urlencode(pairs)}" if pairs else "")


class CatalogView:
    """Справочник для API: таблицы справочника, состав контуров, журналы сделок контуров.

    ``trading`` — номер контура → ресурс торговли (``ContourTrades``); ``members`` — номер контура →
    участники его желаемого состава; ``divergence`` — сверка с конфигурацией при старте робота.
    """

    def __init__(self, *, store, trading: Mapping, members: Callable[[str], tuple],
                 divergence: Callable[[], dict | None] = lambda: None) -> None:
        self._store = store
        self._trading = trading
        self._members = members
        self._divergence = divergence

    # --- вход ------------------------------------------------------------------
    def get(self, path: str, query: Mapping[str, list[str]]) -> tuple[dict, int]:
        """Ответ на ``GET`` пути справочника и ревизия для ``ETag``."""
        state, instruments, bindings = self._store.contents()
        if state is None:
            raise CatalogViewError(HTTPStatus.SERVICE_UNAVAILABLE, "CATALOG_NOT_READY",
                                   "Справочника ещё нет: его импортирует ядро при старте робота.")
        tail = path[len(views.CATALOG):].strip("/")
        parts = [unquote(part) for part in tail.split("/")] if tail else []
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
        if parts == ["changes"]:
            return self.changes(query), state.revision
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
            "config": {"diverged": bool(divergence.get("config_diverged")),
                       "differences": list(divergence.get("config_differences") or [])},
            "_links": views.links(self=views.CATALOG, instruments=views.CATALOG_INSTRUMENTS,
                                  bindings=views.CATALOG_BINDINGS, changes=views.CATALOG_CHANGES, home=views.HOME),
            "_actions": [],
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
        where = self._where(own)
        return {**self._instrument_view(found, bindings),
                "bindings": [self._binding_view(item, where[item.binding_id]) for item in own]}

    def bindings(self, query, instruments, bindings) -> dict:
        _known(query, ("type", "instrument", "status", "strategy"))
        kind = _one(query, "type", INSTRUMENT_TYPES)
        instrument = _one(query, "instrument")
        status = _one(query, "status", BINDING_STATUSES)
        strategy = _one(query, "strategy")
        chosen = [item for item in bindings
                  if (kind is None or item.instrument_type == kind)
                  and (instrument is None or item.instrument_key.upper() == instrument.upper())
                  and (status is None or item.status == status)
                  and (strategy is None or item.strategy == strategy)]
        where = self._where(chosen)
        return {"items": [self._binding_view(item, where[item.binding_id]) for item in chosen],
                "_links": views.links(self=_href(views.CATALOG_BINDINGS, type=kind, instrument=instrument,
                                                 status=status, strategy=strategy), catalog=views.CATALOG)}

    def binding(self, query, binding_id: str, instruments, bindings) -> dict:
        _known(query, ())
        found = next((item for item in bindings if item.binding_id == binding_id), None)
        if found is None:
            raise _missing(f"Привязки {binding_id!r} нет в справочнике.")
        where = self._where([found])[binding_id]
        return {**self._binding_view(found, where),
                "contours": [{"contour": contour, **info} for contour, info in where.items()],
                "changes": self._store.changes(entity="binding", entity_id=binding_id, limit=CARD_CHANGES)}

    def changes(self, query) -> dict:
        _known(query, ("binding", "instrument", "limit", "before"))
        binding = _one(query, "binding")
        instrument = _one(query, "instrument")
        if binding is not None and instrument is not None:
            raise _bad("binding и instrument вместе не задаются.")
        limit = _integer(query, "limit", 1, CHANGES_LIMIT_MAX) or CHANGES_LIMIT_DEFAULT
        before = _integer(query, "before", 1)
        entity, entity_id = ("binding", binding) if binding is not None else \
            ("instrument", instrument) if instrument is not None else (None, None)
        items = self._store.changes(entity=entity, entity_id=entity_id, before=before, limit=limit)
        links = {"self": _href(views.CATALOG_CHANGES, binding=binding, instrument=instrument, limit=str(limit),
                               before=None if before is None else str(before)), "catalog": views.CATALOG}
        if len(items) == limit:
            links["earlier"] = _href(views.CATALOG_CHANGES, binding=binding, instrument=instrument, limit=str(limit),
                                     before=str(items[-1]["id"]))
        return {"items": items, "_links": views.links(**links)}

    # --- части ответа ----------------------------------------------------------
    def _instrument_view(self, item: StoredInstrument, bindings) -> dict:
        own = [binding for binding in bindings
               if (binding.instrument_type, binding.instrument_key) == (item.instrument_type, item.key)]
        return {"type": item.instrument_type, "key": item.key, "timeframe": item.timeframe, "status": item.status,
                "catalog_revision": item.catalog_revision, "created_at": item.created_at,
                "updated_at": item.updated_at, "counts": _counts(own),
                "_links": views.links(self=instrument_href(item.instrument_type, item.key),
                                      bindings=_href(views.CATALOG_BINDINGS, type=item.instrument_type,
                                                     instrument=item.key),
                                      changes=_href(views.CATALOG_CHANGES,
                                                    instrument=instrument_ref(item.instrument_type, item.key))),
                "_actions": []}

    @staticmethod
    def _binding_view(item: StoredBinding, where: dict[str, dict]) -> dict:
        return {"id": item.binding_id, "instrument": {"type": item.instrument_type, "key": item.instrument_key},
                "strategy": item.strategy, "timeframe": item.timeframe, "filter": item.filter_profile,
                "management": item.management, "priority": item.priority, "clusters": item.clusters,
                "status": item.status, "revision": item.revision, "catalog_revision": item.catalog_revision,
                "created_at": item.created_at, "updated_at": item.updated_at,
                "trades_in": [contour for contour, info in where.items() if info["member"] == ACTIVE],
                "open_trades": sum((info["open"] or 0) + (info["pending"] or 0) for info in where.values()),
                "_links": views.links(self=binding_href(item.binding_id),
                                      instrument=instrument_href(item.instrument_type, item.instrument_key),
                                      changes=_href(views.CATALOG_CHANGES, binding=item.binding_id)),
                "_actions": []}

    def _where(self, bindings: list[StoredBinding]) -> dict[str, dict[str, dict]]:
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
                    "member": _membership(item, members, contour),
                    "open": None if journal == JOURNAL_UNAVAILABLE else counts.get("open", 0),
                    "pending": None if journal == JOURNAL_UNAVAILABLE else counts.get("pending", 0),
                    "journal": journal}
        return result


def _counts(bindings) -> dict[str, int]:
    return {status: sum(item.status == status for item in bindings) for status in (DRAFT, ACTIVE, ARCHIVED)}


def _membership(item: StoredBinding, members: tuple, contour: str) -> str | None:
    """Участие привязки в составе контура: ``active``, ``removed`` (снята, доводит сделки) или ``None``."""
    if contour == EMULATION:
        # Эмуляция торгует инструментами: привязка в составе, если её инструмент — участник.
        card = {"instrument_type": item.instrument_type, "instrument": item.instrument_key}
        if emulation_traded(card, [member for member in members if member.active]):
            return ACTIVE
        removed = [replace(member, active=True) for member in members if not member.active]
        return "removed" if emulation_traded(card, removed) else None
    member = next((member for member in members if member.key == item.binding_id), None)
    if member is None:
        return None
    return ACTIVE if member.active else "removed"

