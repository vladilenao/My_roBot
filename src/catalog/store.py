"""Справочник инструментов и привязок в ``core.sqlite3`` (add-binding-catalog-store, design.md решения 1–4).

Таблицы создаёт ``CoreStateStore`` при открытии базы ядра (``ensure_schema``). Пишет только ядро
(``CatalogStore``): импорт из конфигурации — одной транзакцией, один раз. Процессы контуров и прогонов
читают справочник только на чтение (``StoredCatalogSource(readonly=True)``).

Основа привязки — инструмент, стратегия, ТФ — неизменна; настройки меняются ревизией (К2). Строки не
удаляются: уход — статус ``archived``, ``id`` привязки не переиспользуется.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import closing, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from src.catalog.model import FUTURE, SHARE, BindingCatalog, CatalogInstrument, binding_payload
from src.catalog.validation import CatalogError, validate_catalog
from src.strategies.contracts import Assignment

# Статусы инструмента и привязки; черновик — только у привязки (К3).
DRAFT, ACTIVE, ARCHIVED = "draft", "active", "archived"
INSTRUMENT_STATUSES = (ACTIVE, ARCHIVED)
BINDING_STATUSES = (DRAFT, ACTIVE, ARCHIVED)
INSTRUMENT_TYPES = (SHARE, FUTURE)
# Журнал изменений: действия, сущности, источники.
IMPORT, CREATE, UPDATE, STATUS = "import", "create", "update", "status"
SOURCE_CONFIG, SOURCE_API = "config", "api"
CATALOG_ENTITY = "catalog"

SCHEMA = """
CREATE TABLE IF NOT EXISTS catalog_state (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    revision INTEGER NOT NULL CHECK(revision >= 1),
    imported_at TEXT NOT NULL,
    import_source TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS catalog_instruments (
    instrument_type TEXT NOT NULL CHECK(instrument_type IN ('share', 'future')),
    instrument_key TEXT NOT NULL,
    timeframe TEXT,
    status TEXT NOT NULL CHECK(status IN ('active', 'archived')),
    position INTEGER NOT NULL,
    catalog_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (instrument_type, instrument_key)
);
CREATE TABLE IF NOT EXISTS catalog_bindings (
    binding_id TEXT PRIMARY KEY,
    instrument_type TEXT NOT NULL,
    instrument_key TEXT NOT NULL,
    strategy TEXT NOT NULL,
    timeframe TEXT NOT NULL,
    management TEXT NOT NULL,
    filter_profile TEXT NOT NULL,
    priority INTEGER NOT NULL,
    clusters TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('draft', 'active', 'archived')),
    position INTEGER NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    catalog_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (instrument_type, instrument_key) REFERENCES catalog_instruments(instrument_type, instrument_key)
);
CREATE INDEX IF NOT EXISTS catalog_bindings_instrument ON catalog_bindings(instrument_type, instrument_key, position);
CREATE TABLE IF NOT EXISTS catalog_changes (
    change_id INTEGER PRIMARY KEY AUTOINCREMENT,
    catalog_revision INTEGER NOT NULL,
    changed_at TEXT NOT NULL,
    action TEXT NOT NULL CHECK(action IN ('import', 'create', 'update', 'status')),
    entity TEXT NOT NULL CHECK(entity IN ('catalog', 'instrument', 'binding')),
    entity_id TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    source TEXT NOT NULL CHECK(source IN ('config', 'api')),
    message TEXT
);
CREATE INDEX IF NOT EXISTS catalog_changes_entity ON catalog_changes(entity, entity_id, change_id);
"""


class CatalogMissing(CatalogError):
    """Справочника в базе ядра нет: импорт ещё не выполнен."""


class CatalogConflict(CatalogError):
    """``If-Match`` команды не совпал с ревизией справочника: ничего не записано (add-binding-catalog-edit)."""

    def __init__(self, expected: int, current: int) -> None:
        super().__init__(f"Ожидалась ревизия справочника {expected}, текущая {current}.")
        self.expected, self.current = expected, current


# Коды отказа команды справочника (add-binding-catalog-edit, design.md решение 1).
NOT_FOUND, CATALOG_INVALID, CATALOG_EXISTS, CATALOG_CONFLICT, CONFIRM_REQUIRED = (
    "NOT_FOUND", "CATALOG_INVALID", "CATALOG_EXISTS", "CATALOG_CONFLICT", "CONFIRM_REQUIRED")


class CatalogRefused(CatalogError):
    """Команда справочника отклонена правилом: код ответа API и причина для пользователя."""

    def __init__(self, code: str, detail: str) -> None:
        super().__init__(detail)
        self.code, self.detail = code, detail


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Таблицы справочника в открытой базе ядра; повторный вызов ничего не меняет."""
    conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --- тексты журнала правок (add-binding-catalog-edit) -----------------------------
SETTING_TITLES = {"management": "управление", "filter_profile": "фильтр", "priority": "приоритет",
                  "clusters": "кластеры"}
STATUS_MESSAGES = {DRAFT: "Привязка снята в черновик", ACTIVE: "Привязка активна", ARCHIVED: "Привязка в архиве"}


def setting_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """«фильтр basic_levels → raw» по полям настроек; принимает и ``StoredBinding``-поля, и JSON журнала."""
    keys = {"management": "management", "filter_profile": "filter", "priority": "priority", "clusters": "clusters"}
    lines = []
    for field, key in keys.items():
        old, new = before.get(key, before.get(field)), after.get(key, after.get(field))
        if old != new:
            lines.append(f"{SETTING_TITLES[field]} {old} → {new}")
    return lines


def settings_message(row: "StoredBinding", updated: "StoredBinding") -> str:
    changes = setting_changes({field: getattr(row, field) for field in SETTINGS},
                              {field: getattr(updated, field) for field in SETTINGS})
    return f"Ревизия {row.revision} → {updated.revision}: " + "; ".join(changes)


def instrument_archive_refusal(bindings: Sequence[str]) -> str:
    shown = ", ".join(bindings[:5]) + (" …" if len(bindings) > 5 else "")
    return f"У инструмента есть привязки не в архиве ({len(bindings)}): {shown}. Сначала архивируйте их."


def instrument_ref(instrument_type: str, key: str) -> str:
    """Ключ инструмента в журнале изменений: ``share:SBER``, ``future:NG``."""
    return f"{instrument_type}:{key}"


@dataclass(frozen=True)
class CatalogState:
    revision: int
    imported_at: str
    import_source: str
    updated_at: str


@dataclass(frozen=True)
class StoredInstrument:
    instrument_type: str
    key: str
    timeframe: str | None
    status: str
    position: int
    catalog_revision: int
    created_at: str
    updated_at: str

    @property
    def ref(self) -> str:
        return instrument_ref(self.instrument_type, self.key)

    def payload(self) -> dict:
        return {"type": self.instrument_type, "key": self.key, "timeframe": self.timeframe, "status": self.status}


@dataclass(frozen=True)
class StoredBinding:
    binding_id: str
    instrument_type: str
    instrument_key: str
    strategy: str
    timeframe: str
    management: str
    filter_profile: str
    priority: int
    clusters: str
    status: str
    position: int
    revision: int
    catalog_revision: int
    created_at: str
    updated_at: str

    def assignment(self) -> Assignment:
        return Assignment(self.binding_id, self.strategy, self.management, self.filter_profile, self.priority,
                          timeframe=self.timeframe, clusters=self.clusters)

    def payload(self) -> dict:
        """Состояние привязки в журнале изменений: инструмент, все поля, статус."""
        return {**binding_payload(self.assignment()), "instrument": {"type": self.instrument_type,
                                                                     "key": self.instrument_key},
                "status": self.status}

    def journal(self) -> dict:
        """Состояние привязки в журнале правок API: ещё и ревизия привязки (add-binding-catalog-edit)."""
        return {**self.payload(), "revision": self.revision}

    @property
    def card(self) -> dict:
        """Карточка привязки в форме ``binding_cards``: инструмент, тип, стратегия, управление, фильтр, ТФ."""
        return {"id": self.binding_id, "instrument": self.instrument_key, "instrument_type": self.instrument_type,
                "strategy": self.strategy, "management": self.management, "filter": self.filter_profile,
                "timeframe": self.timeframe}


@dataclass(frozen=True)
class ImportOutcome:
    """Итог импорта: ``imported`` — справочник записан сейчас; иначе он уже был."""

    imported: bool
    revision: int
    instruments: int
    bindings: int


def _state(row) -> CatalogState | None:
    return None if row is None else CatalogState(int(row["revision"]), row["imported_at"], row["import_source"],
                                                 row["updated_at"])


def _instrument(row) -> StoredInstrument:
    return StoredInstrument(row["instrument_type"], row["instrument_key"], row["timeframe"], row["status"],
                            int(row["position"]), int(row["catalog_revision"]), row["created_at"], row["updated_at"])


def _binding(row) -> StoredBinding:
    return StoredBinding(row["binding_id"], row["instrument_type"], row["instrument_key"], row["strategy"],
                         row["timeframe"], row["management"], row["filter_profile"], int(row["priority"]),
                         row["clusters"], row["status"], int(row["position"]), int(row["revision"]),
                         int(row["catalog_revision"]), row["created_at"], row["updated_at"])


def _change(row) -> dict:
    return {"id": int(row["change_id"]), "revision": int(row["catalog_revision"]), "at": row["changed_at"],
            "action": row["action"], "entity": row["entity"], "entity_id": row["entity_id"],
            "before": None if row["before_json"] is None else json.loads(row["before_json"]),
            "after": None if row["after_json"] is None else json.loads(row["after_json"]),
            "source": row["source"], "message": row["message"]}


_INSTRUMENTS = "SELECT * FROM catalog_instruments ORDER BY position, instrument_type, instrument_key"
_BINDINGS = """SELECT b.* FROM catalog_bindings b JOIN catalog_instruments i
    ON i.instrument_type = b.instrument_type AND i.instrument_key = b.instrument_key
    ORDER BY i.position, b.position, b.binding_id"""


def _snapshot(conn, drafts: frozenset[str] = frozenset()) -> BindingCatalog:
    """Снимок торговли: активные инструменты и их привязки ``active`` в порядке справочника; ``drafts`` —
    черновики, которые торгуют наравне с активными (прогон истории, add-binding-catalog-edit)."""
    state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
    if state is None:
        raise CatalogMissing("core.sqlite3: справочника инструментов и привязок нет — его импортирует ядро "
                             "при старте робота")
    bindings: dict[tuple[str, str], list[Assignment]] = {}
    for row in conn.execute(_BINDINGS).fetchall():
        if row["status"] == ACTIVE or (row["status"] == DRAFT and row["binding_id"] in drafts):
            bindings.setdefault((row["instrument_type"], row["instrument_key"]), []).append(_binding(row).assignment())
    instruments = tuple(
        CatalogInstrument(item.key, item.instrument_type, item.timeframe,
                          tuple(bindings.get((item.instrument_type, item.key), ())))
        for item in map(_instrument, conn.execute(_INSTRUMENTS).fetchall()) if item.status == ACTIVE)
    return BindingCatalog(instruments, state.revision)


@contextmanager
def _reading(conn):
    """Несколько запросов одной транзакцией чтения: снимок не рвётся записью ядра посередине."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.execute("COMMIT")


class CatalogStore:
    """Справочник в базе ядра: импорт и чтение. Пишет только ядро."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._lock = threading.Lock()
        with self._connect() as conn:
            ensure_schema(conn)

    @contextmanager
    def _connect(self):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            yield conn
        finally:
            conn.close()

    # --- импорт ---------------------------------------------------------------
    def import_catalog(self, catalog: BindingCatalog, *, source: str) -> ImportOutcome:
        """Первый импорт снимка конфигурации (design.md решение 2); справочник уже есть — ничего не меняет.

        Все инструменты и привязки — ``active``, ревизия справочника — ``1``; журнал — ``import`` справочника
        и ``create`` на каждую запись. Сбой — откат целиком.
        """
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
                if state is not None:
                    conn.rollback()
                    counts = self._counts(conn)
                    return ImportOutcome(False, state.revision, counts[0], counts[1])
                revision, now, bindings = 1, _now(), 0
                for position, item in enumerate(catalog.instruments):
                    stored = StoredInstrument(item.instrument_type, item.key, item.timeframe, ACTIVE, position,
                                              revision, now, now)
                    conn.execute("""INSERT INTO catalog_instruments(instrument_type,instrument_key,timeframe,status,
                        position,catalog_revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)""",
                                 (stored.instrument_type, stored.key, stored.timeframe, stored.status,
                                  stored.position, revision, now, now))
                    self._log(conn, revision, CREATE, "instrument", stored.ref, None, stored.payload(),
                              SOURCE_CONFIG, now)
                    for order, binding in enumerate(item.bindings):
                        row = StoredBinding(binding.id, item.instrument_type, item.key, str(binding.strategy),
                                            binding.timeframe, binding.management, binding.filter_profile,
                                            int(binding.priority), binding.clusters, ACTIVE, order, 1, revision,
                                            now, now)
                        self._put_binding(conn, row)
                        self._log(conn, revision, CREATE, "binding", row.binding_id, None, row.payload(),
                                  SOURCE_CONFIG, now)
                        bindings += 1
                conn.execute("""INSERT INTO catalog_state(id,revision,imported_at,import_source,updated_at)
                    VALUES(1,?,?,?,?)""", (revision, now, source, now))
                self._log(conn, revision, IMPORT, CATALOG_ENTITY, CATALOG_ENTITY, None,
                          {"source": source, "instruments": len(catalog.instruments), "bindings": bindings},
                          SOURCE_CONFIG, now, f"Импорт из конфигурации {source}")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return ImportOutcome(True, revision, len(catalog.instruments), bindings)

    @staticmethod
    def _put_binding(conn, row: StoredBinding) -> None:
        conn.execute("""INSERT INTO catalog_bindings(binding_id,instrument_type,instrument_key,strategy,timeframe,
            management,filter_profile,priority,clusters,status,position,revision,catalog_revision,created_at,
            updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (row.binding_id, row.instrument_type, row.instrument_key, row.strategy, row.timeframe,
                      row.management, row.filter_profile, row.priority, row.clusters, row.status, row.position,
                      row.revision, row.catalog_revision, row.created_at, row.updated_at))

    @staticmethod
    def _log(conn, revision, action, entity, entity_id, before, after, source, at, message=None) -> None:
        conn.execute("""INSERT INTO catalog_changes(catalog_revision,changed_at,action,entity,entity_id,before_json,
            after_json,source,message) VALUES(?,?,?,?,?,?,?,?,?)""",
                     (revision, at, action, entity, entity_id,
                      None if before is None else json.dumps(before, ensure_ascii=False),
                      None if after is None else json.dumps(after, ensure_ascii=False), source, message))

    @staticmethod
    def _counts(conn) -> tuple[int, int]:
        instruments = conn.execute("SELECT COUNT(*) FROM catalog_instruments").fetchone()[0]
        bindings = conn.execute("SELECT COUNT(*) FROM catalog_bindings").fetchone()[0]
        return int(instruments), int(bindings)

    # --- правка через API (add-binding-catalog-edit, design.md решения 1–5) ----------------
    @contextmanager
    def _write(self, expected: int | None):
        """``BEGIN IMMEDIATE``, сверка ``If-Match``; при записи в журнал — ревизия справочника +1, иначе откат."""
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
                if state is None:
                    raise CatalogMissing("Справочника ещё нет: его импортирует ядро при старте робота.")
                if expected is not None and expected != state.revision:
                    raise CatalogConflict(expected, state.revision)
                writer = CatalogWriter(conn, state.revision + 1, _now())
                yield writer
                if writer.logged:
                    conn.execute("UPDATE catalog_state SET revision=?, updated_at=? WHERE id=1",
                                 (writer.revision, writer.now))
                    conn.commit()
                else:
                    writer.revision = state.revision
                    conn.rollback()
            except BaseException:
                conn.rollback()
                raise

    def add_instrument(self, kind: str, key: str, timeframe: str | None, *, expected: int | None = None
                       ) -> CatalogWrite:
        """Новый инструмент ``active`` в конце своего типа; ключ занят (и в архиве) — ``CATALOG_EXISTS``."""
        with self._write(expected) as tx:
            found = tx.conn.execute("SELECT status FROM catalog_instruments WHERE instrument_type=? AND "
                                    "instrument_key=?", (kind, key)).fetchone()
            if found is not None:
                hint = " — он в архиве, верните его" if found["status"] == ARCHIVED else ""
                raise CatalogRefused(CATALOG_EXISTS, f"Инструмент {kind}/{key} уже есть в справочнике{hint}.")
            # Порядок справочника: акции, затем фьючерсы; новый — последним в своём типе (акция сдвигает фьючерсы).
            kinds = (SHARE,) if kind == SHARE else (SHARE, FUTURE)
            last = tx.conn.execute(f"SELECT MAX(position) FROM catalog_instruments WHERE instrument_type IN "
                                   f"({','.join('?' * len(kinds))})", kinds).fetchone()[0]
            position = (last if last is not None else -1) + 1
            if kind == SHARE:
                tx.conn.execute("UPDATE catalog_instruments SET position = position + 1 "
                                "WHERE instrument_type = ? AND position >= ?", (FUTURE, position))
            item = StoredInstrument(kind, key, timeframe, ACTIVE, position, tx.revision, tx.now, tx.now)
            tx.put_instrument(item)
            tx.log(CREATE, "instrument", item.ref, None, item.payload(), f"Добавлен инструмент {item.ref}")
        return CatalogWrite(item, tx.revision, True)

    def set_instrument_timeframe(self, kind: str, key: str, timeframe: str | None, *,
                                 expected: int | None = None) -> CatalogWrite:
        """ТФ по умолчанию инструмента ``active`` — для новых привязок; ТФ существующих не меняется."""
        with self._write(expected) as tx:
            item = tx.instrument(kind, key)
            if item.status != ACTIVE:
                raise CatalogRefused(CATALOG_CONFLICT, f"Инструмент {item.ref} в архиве: сначала верните его.")
            if item.timeframe != timeframe:
                updated = replace(item, timeframe=timeframe, catalog_revision=tx.revision, updated_at=tx.now)
                tx.put_instrument(updated)
                tx.log(UPDATE, "instrument", item.ref, item.payload(), updated.payload(),
                       f"ТФ по умолчанию {item.timeframe or '—'} → {timeframe or '—'}")
                item = updated
        return CatalogWrite(item, tx.revision, tx.logged)

    def set_instrument_status(self, kind: str, key: str, status: str, *, expected: int | None = None
                              ) -> CatalogWrite:
        """Архив инструмента — без привязок ``draft``/``active``; возврат — из архива в ``active``."""
        if status not in INSTRUMENT_STATUSES:
            raise CatalogRefused(CATALOG_INVALID, f"Статус инструмента {status!r}: active или archived.")
        with self._write(expected) as tx:
            item = tx.instrument(kind, key)
            if status == ARCHIVED and item.status != ARCHIVED:
                live = [row[0] for row in tx.conn.execute(
                    "SELECT binding_id FROM catalog_bindings WHERE instrument_type=? AND instrument_key=? "
                    "AND status != ? ORDER BY position", (kind, key, ARCHIVED)).fetchall()]
                if live:
                    raise CatalogRefused(CATALOG_CONFLICT, instrument_archive_refusal(live))
            if item.status != status:
                updated = replace(item, status=status, catalog_revision=tx.revision, updated_at=tx.now)
                tx.put_instrument(updated)
                tx.log(STATUS, "instrument", item.ref, item.payload(), updated.payload(),
                       "Инструмент в архиве" if status == ARCHIVED else "Инструмент возвращён из архива")
                item = updated
        return CatalogWrite(item, tx.revision, tx.logged)

    def create_binding(self, *, instrument_type: str, key: str, strategy: str, timeframe: str | None,
                       management: str, filter_profile: str, priority: int, clusters: str, status: str,
                       binding_id: str | None, default_timeframe: str, validate: Validate,
                       expected: int | None = None, message: str | None = None) -> CatalogWrite:
        """Новая привязка ``draft``/``active`` на инструменте ``active``: ТФ — заданный, иначе инструмента, иначе
        общий; ``id`` — заданный (уникален навсегда), иначе от сервера. ``validate`` — проверка привязки целиком."""
        if status not in (DRAFT, ACTIVE):
            raise CatalogRefused(CATALOG_INVALID, f"Новая привязка — draft или active, не {status!r}.")
        with self._write(expected) as tx:
            instrument = tx.instrument(instrument_type, key)
            if instrument.status != ACTIVE:
                raise CatalogRefused(CATALOG_CONFLICT, f"Инструмент {instrument.ref} в архиве: сначала верните его.")
            timeframe = timeframe or instrument.timeframe or default_timeframe
            if binding_id is None:
                binding_id = _auto_id(tx.conn, instrument_type, key, strategy, timeframe)
            elif tx.conn.execute("SELECT status FROM catalog_bindings WHERE binding_id=?",
                                 (binding_id,)).fetchone() is not None:
                raise CatalogRefused(CATALOG_EXISTS, f"id привязки {binding_id!r} занят: id не переиспользуется, "
                                                     "даже у привязки в архиве.")
            last = tx.conn.execute("SELECT MAX(position) FROM catalog_bindings WHERE instrument_type=? AND "
                                   "instrument_key=?", (instrument_type, key)).fetchone()[0]
            row = StoredBinding(binding_id, instrument_type, key, strategy, timeframe, management, filter_profile,
                                priority, clusters, status, (last if last is not None else -1) + 1, 1, tx.revision,
                                tx.now, tx.now)
            validate(row.assignment())
            tx.put_binding(row)
            tx.log(CREATE, "binding", binding_id, None, row.journal(), message or "Привязка создана")
        return CatalogWrite(row, tx.revision, True)

    def update_binding(self, binding_id: str, changes: Mapping[str, Any], *, validate: Validate,
                       guard: Guard | None = None, expected: int | None = None) -> CatalogWrite:
        """Настройки привязки (не архивной) — новой ревизией привязки; основа не меняется."""
        unknown = set(changes) - set(SETTINGS)
        if unknown:
            raise CatalogRefused(CATALOG_INVALID, f"Меняются только настройки: {', '.join(sorted(unknown))} — нет.")
        with self._write(expected) as tx:
            row = tx.binding(binding_id)
            if row.status == ARCHIVED:
                raise CatalogRefused(CATALOG_CONFLICT, f"Привязка {binding_id!r} в архиве: правка невозможна, "
                                                       "скопируйте её как новую.")
            updated = replace(row, **changes)
            if updated != row:
                updated = replace(updated, revision=row.revision + 1, catalog_revision=tx.revision,
                                  updated_at=tx.now)
                validate(updated.assignment())
                if guard is not None:
                    guard(tx.conn, row, "edit")
                tx.put_binding(updated)
                tx.log(UPDATE, "binding", binding_id, row.journal(), updated.journal(),
                       settings_message(row, updated))
                row = updated
        return CatalogWrite(row, tx.revision, tx.logged)

    def set_binding_status(self, binding_id: str, status: str, *, validate: Validate | None = None,
                           guard: Guard | None = None, expected: int | None = None) -> CatalogWrite:
        """``draft`` ↔ ``active`` и архив; из архива не возвращается. ``guard`` — состав контуров в транзакции."""
        if status not in BINDING_STATUSES:
            raise CatalogRefused(CATALOG_INVALID, f"Статус привязки {status!r}: draft, active или archived.")
        with self._write(expected) as tx:
            row = tx.binding(binding_id)
            if row.status == status:
                return_row = row
            elif row.status == ARCHIVED:
                raise CatalogRefused(CATALOG_CONFLICT, f"Привязка {binding_id!r} в архиве и не возвращается: "
                                                       "скопируйте её как новую.")
            else:
                if status == ACTIVE:
                    instrument = tx.instrument(row.instrument_type, row.instrument_key)
                    if instrument.status != ACTIVE:
                        raise CatalogRefused(CATALOG_CONFLICT, f"Инструмент {instrument.ref} в архиве.")
                    if validate is not None:
                        validate(row.assignment())
                elif guard is not None:
                    guard(tx.conn, row, "archive" if status == ARCHIVED else "deactivate")
                return_row = replace(row, status=status, revision=row.revision + 1, catalog_revision=tx.revision,
                                     updated_at=tx.now)
                tx.put_binding(return_row)
                tx.log(STATUS, "binding", binding_id, row.journal(), return_row.journal(),
                       STATUS_MESSAGES[status])
        return CatalogWrite(return_row, tx.revision, tx.logged)

    def drafts(self, ids: Sequence[str]) -> tuple[list[StoredBinding], list[tuple[str, str]]]:
        """Черновики для прогона истории: найденные ``draft`` и отказы ``(id, причина)``."""
        found, refused = [], []
        with self._connect() as conn:
            for binding_id in ids:
                row = conn.execute("SELECT * FROM catalog_bindings WHERE binding_id=?", (binding_id,)).fetchone()
                if row is None:
                    refused.append((binding_id, "Привязки нет в справочнике."))
                elif row["status"] != DRAFT:
                    refused.append((binding_id, f"Привязка не черновик: статус {row['status']}."))
                else:
                    found.append(_binding(row))
        return found, refused

    def edited(self) -> bool:
        """Справочник правился через API (есть записи журнала с источником ``api``)."""
        with self._connect() as conn:
            return conn.execute("SELECT 1 FROM catalog_changes WHERE source=? LIMIT 1",
                                (SOURCE_API,)).fetchone() is not None

    # --- чтение ---------------------------------------------------------------
    def state(self) -> CatalogState | None:
        with self._connect() as conn:
            return _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())

    def snapshot(self, drafts=()) -> BindingCatalog:
        """Снимок торговли без проверки; ``drafts`` — черновики наравне с активными; нет справочника —
        ``CatalogMissing``."""
        with self._connect() as conn, _reading(conn):
            return _snapshot(conn, frozenset(drafts))

    def contents(self) -> tuple[CatalogState | None, list[StoredInstrument], list[StoredBinding]]:
        """Состояние, все инструменты и все привязки (любых статусов) одной транзакцией — для API."""
        with self._connect() as conn, _reading(conn):
            state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
            instruments = [_instrument(row) for row in conn.execute(_INSTRUMENTS).fetchall()]
            bindings = [_binding(row) for row in conn.execute(_BINDINGS).fetchall()]
        return state, instruments, bindings

    def changes(self, *, entity: str | None = None, entity_id: str | None = None, before: int | None = None,
                limit: int = 100) -> list[dict]:
        """Журнал изменений, новые первыми; ``before`` — номер записи, с которой листать дальше."""
        sql, args = "SELECT * FROM catalog_changes WHERE 1=1", []
        if entity is not None:
            sql, args = sql + " AND entity=?", [*args, entity]
        if entity_id is not None:
            sql, args = sql + " AND entity_id=?", [*args, entity_id]
        if before is not None:
            sql, args = sql + " AND change_id<?", [*args, before]
        with self._connect() as conn:
            rows = conn.execute(sql + " ORDER BY change_id DESC LIMIT ?", (*args, limit)).fetchall()
        return [_change(row) for row in rows]


@dataclass(frozen=True)
class CatalogWrite:
    """Итог команды справочника: запись после команды, ревизия справочника, было ли изменение."""

    item: Any
    revision: int
    changed: bool


# Настройки привязки — меняются ревизией; основа (инструмент, стратегия, ТФ) — нет.
SETTINGS = ("management", "filter_profile", "priority", "clusters")
# Проверка привязки и проверка состава контуров внутри транзакции записи (design.md решения 2–3).
Validate = Callable[[Assignment], None]
Guard = Callable[[Any, "StoredBinding", str], None]


def _auto_id(conn, instrument_type: str, key: str, strategy: str, timeframe: str) -> str:
    """``<тип>-<ключ>-<стратегия>-<ТФ>`` в нижнем регистре; занятое (и архивное) — с суффиксом ``-2``, ``-3``…"""
    base = f"{instrument_type}-{key}-{strategy}-{timeframe}".lower()
    candidate, number = base, 1
    while conn.execute("SELECT 1 FROM catalog_bindings WHERE binding_id=?", (candidate,)).fetchone() is not None:
        number += 1
        candidate = f"{base}-{number}"
    return candidate


class CatalogWriter:
    """Команды справочника (add-binding-catalog-edit): одна транзакция — ``If-Match``, строки, ревизия, журнал.

    Вызывается из ``CatalogStore``; держит открытое соединение транзакции ``BEGIN IMMEDIATE``.
    """

    def __init__(self, conn, revision: int, now: str) -> None:
        self.conn, self.revision, self.now = conn, revision, now
        self.logged = False

    def log(self, action, entity, entity_id, before, after, message) -> None:
        CatalogStore._log(self.conn, self.revision, action, entity, entity_id, before, after, SOURCE_API, self.now,
                          message)
        self.logged = True

    def instrument(self, kind: str, key: str) -> StoredInstrument:
        row = self.conn.execute("SELECT * FROM catalog_instruments WHERE instrument_type=? AND instrument_key=?",
                                (kind, key)).fetchone()
        if row is None:
            raise CatalogRefused(NOT_FOUND, f"Инструмента {kind}/{key} нет в справочнике.")
        return _instrument(row)

    def binding(self, binding_id: str) -> StoredBinding:
        row = self.conn.execute("SELECT * FROM catalog_bindings WHERE binding_id=?", (binding_id,)).fetchone()
        if row is None:
            raise CatalogRefused(NOT_FOUND, f"Привязки {binding_id!r} нет в справочнике.")
        return _binding(row)

    def put_instrument(self, item: StoredInstrument) -> None:
        self.conn.execute("""INSERT INTO catalog_instruments(instrument_type,instrument_key,timeframe,status,position,
            catalog_revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(instrument_type,instrument_key) DO UPDATE SET timeframe=excluded.timeframe,
            status=excluded.status, catalog_revision=excluded.catalog_revision, updated_at=excluded.updated_at""",
                          (item.instrument_type, item.key, item.timeframe, item.status, item.position,
                           item.catalog_revision, item.created_at, item.updated_at))

    def put_binding(self, row: StoredBinding) -> None:
        self.conn.execute("""INSERT INTO catalog_bindings(binding_id,instrument_type,instrument_key,strategy,timeframe,
            management,filter_profile,priority,clusters,status,position,revision,catalog_revision,created_at,
            updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(binding_id) DO UPDATE SET management=excluded.management,
            filter_profile=excluded.filter_profile, priority=excluded.priority, clusters=excluded.clusters,
            status=excluded.status, revision=excluded.revision, catalog_revision=excluded.catalog_revision,
            updated_at=excluded.updated_at""",
                          (row.binding_id, row.instrument_type, row.instrument_key, row.strategy, row.timeframe,
                           row.management, row.filter_profile, row.priority, row.clusters, row.status, row.position,
                           row.revision, row.catalog_revision, row.created_at, row.updated_at))


def read_snapshot(path: Path | str) -> BindingCatalog:
    """Сторона процесса контура или прогона: снимок торговли только на чтение; нет базы — ``CatalogMissing``."""
    path = Path(path)
    if not path.exists():
        raise CatalogMissing(f"{path.name}: базы ядра нет — справочник импортирует ядро при старте робота")
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=10, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 10000")
        try:
            with _reading(conn):
                return _snapshot(conn)
        except sqlite3.OperationalError as exc:
            if "no such table" in str(exc):
                raise CatalogMissing(f"{path.name}: справочника инструментов и привязок нет — база ядра прежней "
                                     "версии") from None
            raise


@contextmanager
def _readonly(path: Path):
    with closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5, isolation_level=None)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout = 5000")
        yield conn


def read_bindings(path: Path | str, ids) -> dict[str, StoredBinding]:
    """Сторона контура (add-binding-catalog-emulation): привязки любого статуса по ``id`` только на чтение —
    доведение сделок привязки, ушедшей из активных, после перезапуска процесса. Нет базы или таблицы — ``{}``."""
    ids = [str(item) for item in ids]
    path = Path(path)
    if not ids or not path.exists():
        return {}
    marks = ",".join("?" * len(ids))
    with _readonly(path) as conn:
        try:
            rows = conn.execute(f"SELECT * FROM catalog_bindings WHERE binding_id IN ({marks})", ids).fetchall()
        except sqlite3.OperationalError:
            return {}
    return {row["binding_id"]: _binding(row) for row in rows}


def read_revision(path: Path | str) -> int | None:
    """Сторона контура (add-binding-catalog-edit): ревизия справочника только на чтение; нет — ``None``."""
    path = Path(path)
    if not path.exists():
        return None
    with _readonly(path) as conn:
        try:
            row = conn.execute("SELECT revision FROM catalog_state WHERE id=1").fetchone()
        except sqlite3.OperationalError:
            return None
    return None if row is None else int(row[0])


def read_changes(path: Path | str, after: int, upto: int) -> list[dict]:
    """Записи журнала о привязках с ревизиями справочника ``(after, upto]`` — старые первыми, только чтение."""
    with _readonly(Path(path)) as conn:
        rows = conn.execute("""SELECT * FROM catalog_changes WHERE entity='binding' AND catalog_revision > ?
            AND catalog_revision <= ? ORDER BY change_id""", (after, upto)).fetchall()
    return [_change(row) for row in rows]


class StoredCatalogSource:
    """``CatalogSource`` из ``core.sqlite3`` (design.md решение 4): снимок с проверкой против конфигурации.

    ``readonly`` — процесс контура или прогона: база только на чтение. Ошибка проверки — ``CatalogError``
    с текстом про ``core.sqlite3`` и привязку.
    """

    def __init__(self, path: Path | str, *, profiles: Mapping[str, Mapping[str, Any]] | None,
                 timeframes: Sequence[str], triple_screen_multiplier: int, readonly: bool = False) -> None:
        self.path = Path(path)
        self._profiles = profiles
        self._timeframes = tuple(timeframes)
        self._multiplier = triple_screen_multiplier
        self._readonly = readonly

    def load(self) -> BindingCatalog:
        catalog = read_snapshot(self.path) if self._readonly else CatalogStore(self.path).snapshot()
        validate_catalog(catalog, profiles=self._profiles, timeframes=self._timeframes,
                         triple_screen_multiplier=self._multiplier, path=self.path.name)
        return catalog


# --- расхождение с конфигурацией (design.md решение 3) --------------------------
ADDED, REMOVED, CHANGED = "added", "removed", "changed"


def compare_catalogs(config: BindingCatalog, stored: BindingCatalog) -> list[dict]:
    """Различия снимка конфигурации со справочником, без учёта порядка.

    ``added`` — есть в конфигурации, нет в справочнике; ``removed`` — наоборот; ``changed`` — поля или
    инструмент разные. Инструменты сравниваются по типу, ключу и ТФ по умолчанию.
    """
    differences: list[dict] = []
    ours = {(item.instrument_type, item.key): item.timeframe for item in config.instruments}
    theirs = {(item.instrument_type, item.key): item.timeframe for item in stored.instruments}
    for key in [*ours, *(key for key in theirs if key not in ours)]:
        change = ADDED if key not in theirs else REMOVED if key not in ours else \
            CHANGED if ours[key] != theirs[key] else None
        if change is not None:
            differences.append({"instrument": instrument_ref(*key), "change": change})
    ours_b, theirs_b = config.index(), stored.index()
    for binding_id in [*ours_b, *(item for item in theirs_b if item not in ours_b)]:
        change = ADDED if binding_id not in theirs_b else REMOVED if binding_id not in ours_b else \
            CHANGED if ours_b[binding_id] != theirs_b[binding_id] else None
        if change is not None:
            differences.append({"binding": binding_id, "change": change})
    return differences
