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
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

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


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Таблицы справочника в открытой базе ядра; повторный вызов ничего не меняет."""
    conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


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


def _snapshot(conn) -> BindingCatalog:
    """Снимок торговли: активные инструменты и их привязки ``active`` в порядке справочника."""
    state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
    if state is None:
        raise CatalogMissing("core.sqlite3: справочника инструментов и привязок нет — его импортирует ядро "
                             "при старте робота")
    bindings: dict[tuple[str, str], list[Assignment]] = {}
    for row in conn.execute(_BINDINGS).fetchall():
        if row["status"] == ACTIVE:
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

    # --- чтение ---------------------------------------------------------------
    def state(self) -> CatalogState | None:
        with self._connect() as conn:
            return _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())

    def snapshot(self) -> BindingCatalog:
        """Снимок торговли без проверки; нет справочника — ``CatalogMissing``."""
        with self._connect() as conn, _reading(conn):
            return _snapshot(conn)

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
