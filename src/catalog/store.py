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

from src.catalog.model import (FILTER, FUTURE, MANAGEMENT, SHARE, STRATEGY, BindingCatalog, CatalogInstrument,
                               CatalogProfile, binding_payload)
from src.catalog.validation import PROFILE_KINDS, CatalogError, validate_catalog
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
    strategy_profile TEXT,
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
    entity TEXT NOT NULL CHECK(entity IN ('catalog', 'instrument', 'binding', 'management', 'filter', 'strategy')),
    entity_id TEXT NOT NULL,
    before_json TEXT,
    after_json TEXT,
    source TEXT NOT NULL CHECK(source IN ('config', 'api')),
    message TEXT
);
CREATE INDEX IF NOT EXISTS catalog_changes_entity ON catalog_changes(entity, entity_id, change_id);
CREATE TABLE IF NOT EXISTS catalog_profiles (
    profile_kind TEXT NOT NULL CHECK(profile_kind IN ('management', 'filter', 'strategy')),
    name TEXT NOT NULL,
    profile_type TEXT NOT NULL,
    parameters_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active', 'archived')),
    position INTEGER NOT NULL,
    revision INTEGER NOT NULL CHECK(revision >= 1),
    catalog_revision INTEGER NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (profile_kind, name)
);
"""
# Журнал К1–К3 не знает сущностей профилей: CHECK в SQLite не меняется на месте (add-binding-catalog-profiles).
_CHANGES_COLUMNS = ("change_id, catalog_revision, changed_at, action, entity, entity_id, before_json, after_json, "
                    "source, message")
_PROFILE_COLUMNS = ("profile_kind, name, profile_type, parameters_json, status, position, revision, catalog_revision, "
                    "created_at, updated_at")
# Колонка привязки, которой она ссылается на профиль своего вида (add-cluster-reversal-strategy: и ``strategy``).
PROFILE_COLUMNS = {MANAGEMENT: "management", FILTER: "filter_profile", STRATEGY: "strategy_profile"}
PROFILE_STATUSES = ("active", "archived")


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


IMPORT_REJECTED = "IMPORT_REJECTED"


class LoadRefused(CatalogRefused):
    """Применение загрузки отклонено (add-binding-catalog-export): отказы записей или нет подтверждения; ``plan`` —
    тот же план, что у проверки; ничего не записано."""

    def __init__(self, code: str, plan, revision: int) -> None:
        if code == IMPORT_REJECTED:
            first = plan.rejected[0]
            more = f" и ещё {len(plan.rejected) - 1}" if len(plan.rejected) > 1 else ""
            detail = (f"Загрузка не применена: отказов {len(plan.rejected)} — {first.ref}: {first.reason}{more}. "
                      "Справочник не изменён.")
        else:
            detail = "Загрузка меняет привязки реального счёта: повторите с confirm: true."
        super().__init__(code, detail)
        self.plan, self.revision = plan, revision


@dataclass(frozen=True)
class LoadResult:
    """Итог загрузки: план, ревизия справочника после (при проверке — текущая), записан ли план."""

    plan: Any
    revision: int
    applied: bool


def _rebuild(conn, table: str, columns: str, index: str | None) -> None:
    """Таблица с CHECK прежней версии — заново по ``SCHEMA``, строки как есть (CHECK в SQLite на месте не меняется)."""
    if index is not None:
        conn.execute(f"DROP INDEX IF EXISTS {index}")
    conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old")
    create = SCHEMA[SCHEMA.index(f"CREATE TABLE IF NOT EXISTS {table}"):]
    conn.execute(create[:create.index(");") + 2])
    conn.execute(f"INSERT INTO {table}({columns}) SELECT {columns} FROM {table}_old")
    conn.execute(f"DROP TABLE {table}_old")


def ensure_schema(conn: sqlite3.Connection) -> None:
    """Таблицы справочника в открытой базе ядра; повторный вызов ничего не меняет.

    Базы прежних версий перестраиваются одной транзакцией, строки как есть: журнал К1–К3 — новые сущности
    ``management``/``filter``; журнал и профили до КБ6 — вид ``strategy``; привязки — колонка ``strategy_profile``.
    """
    def table_sql(name: str) -> str | None:
        found = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone()
        return None if found is None else found[0]

    changes, profiles, bindings = table_sql("catalog_changes"), table_sql("catalog_profiles"), \
        table_sql("catalog_bindings")
    stale_changes = changes is not None and "'strategy'" not in changes
    stale_profiles = profiles is not None and "'strategy'" not in profiles
    stale_bindings = bindings is not None and "strategy_profile" not in bindings
    if stale_changes or stale_profiles or stale_bindings:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if stale_changes:
                _rebuild(conn, "catalog_changes", _CHANGES_COLUMNS, "catalog_changes_entity")
            if stale_profiles:
                _rebuild(conn, "catalog_profiles", _PROFILE_COLUMNS, None)
            if stale_bindings:
                conn.execute("ALTER TABLE catalog_bindings ADD COLUMN strategy_profile TEXT")
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
    conn.executescript(SCHEMA)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


# --- тексты журнала правок (add-binding-catalog-edit) -----------------------------
SETTING_TITLES = {"management": "управление", "filter_profile": "фильтр", "priority": "приоритет",
                  "clusters": "кластеры", "strategy_profile": "параметры стратегии"}
STATUS_MESSAGES = {DRAFT: "Привязка снята в черновик", ACTIVE: "Привязка активна", ARCHIVED: "Привязка в архиве"}


def setting_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """«фильтр basic_levels → raw» по полям настроек; принимает и ``StoredBinding``-поля, и JSON журнала."""
    keys = {"management": "management", "filter_profile": "filter", "priority": "priority", "clusters": "clusters",
            "strategy_profile": "strategy_profile"}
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
    strategy_profile: str | None = None

    def assignment(self) -> Assignment:
        return Assignment(self.binding_id, self.strategy, self.management, self.filter_profile, self.priority,
                          timeframe=self.timeframe, clusters=self.clusters, strategy_profile=self.strategy_profile)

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
                "timeframe": self.timeframe, "strategy_profile": self.strategy_profile}


@dataclass(frozen=True)
class StoredProfile:
    """Профиль справочника в базе (add-binding-catalog-profiles): вид, имя, тип, параметры, статус, ревизия."""

    kind: str
    name: str
    profile_type: str
    parameters: dict
    status: str
    position: int
    revision: int
    catalog_revision: int
    created_at: str
    updated_at: str

    @property
    def ref(self) -> str:
        return profile_ref(self.kind, self.name)

    def profile(self) -> CatalogProfile:
        return CatalogProfile(self.kind, self.name, self.profile_type, dict(self.parameters), self.revision)

    def journal(self) -> dict:
        return {"kind": self.kind, "name": self.name, "type": self.profile_type, "parameters": dict(self.parameters),
                "status": self.status, "revision": self.revision}


def profile_ref(kind: str, name: str) -> str:
    """Ключ профиля в API и сверке: ``management:levels_rr``, ``filter:triple_screen``."""
    return f"{kind}:{name}"


def parameter_changes(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[str]:
    """«target_R [1.0, 2.0] → [1.0, 3.0]» по параметрам профиля; убранный ключ — «→ по умолчанию»."""
    lines = []
    for key in [*before, *(key for key in after if key not in before)]:
        if key == "type" or before.get(key) == after.get(key):
            continue
        old = before.get(key, "по умолчанию") if key in before else "по умолчанию"
        new = after[key] if key in after else "по умолчанию"
        lines.append(f"{key} {old} → {new}")
    return lines


PROFILE_TITLES = {MANAGEMENT: "профиль управления", FILTER: "фильтр", STRATEGY: "профиль стратегии"}


def binding_profile_refs(row) -> list[tuple[str, str]]:
    """Профили привязки ``(вид, имя)``: управление, фильтр и профиль стратегии, если он указан."""
    refs = [(MANAGEMENT, row.management), (FILTER, row.filter_profile)]
    if getattr(row, "strategy_profile", None) is not None:
        refs.append((STRATEGY, row.strategy_profile))
    return refs


@dataclass(frozen=True)
class ImportOutcome:
    """Итог импорта: ``imported`` — справочник записан сейчас; иначе он уже был. ``profiles`` — профили, записанные
    сейчас (add-binding-catalog-profiles): на новой базе — вместе со справочником, на базе К1–К3 — отдельной ревизией."""

    imported: bool
    revision: int
    instruments: int
    bindings: int
    profiles: int = 0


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
                         int(row["catalog_revision"]), row["created_at"], row["updated_at"],
                         row["strategy_profile"] if "strategy_profile" in row.keys() else None)


def _profile(row) -> StoredProfile:
    return StoredProfile(row["profile_kind"], row["name"], row["profile_type"], json.loads(row["parameters_json"]),
                         row["status"], int(row["position"]), int(row["revision"]), int(row["catalog_revision"]),
                         row["created_at"], row["updated_at"])


_PROFILES = ("SELECT * FROM catalog_profiles ORDER BY CASE profile_kind WHEN 'management' THEN 0 "
             "WHEN 'filter' THEN 1 ELSE 2 END, position, name")


def _profile_rows(conn) -> list[StoredProfile] | None:
    """Профили базы; таблицы нет (база К3 только на чтение) — ``None``."""
    try:
        return [_profile(row) for row in conn.execute(_PROFILES).fetchall()]
    except sqlite3.OperationalError as exc:
        if "no such table" in str(exc):
            return None
        raise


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
    # Профилей в базе нет (таблицы нет или импорт ещё впереди) — снимок без профилей: проверка его отклонит.
    profiles = tuple(item.profile() for item in (_profile_rows(conn) or ()) if item.status == ACTIVE)
    return BindingCatalog(instruments, state.revision, profiles)


@contextmanager
def _reading(conn):
    """Несколько запросов одной транзакцией чтения: снимок не рвётся записью ядра посередине."""
    conn.execute("BEGIN")
    try:
        yield conn
    finally:
        conn.execute("COMMIT")


def _put_profile(conn, row: StoredProfile) -> None:
    conn.execute("""INSERT INTO catalog_profiles(profile_kind,name,profile_type,parameters_json,status,position,revision,
        catalog_revision,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(profile_kind,name) DO UPDATE SET parameters_json=excluded.parameters_json,
        status=excluded.status, revision=excluded.revision, catalog_revision=excluded.catalog_revision,
        updated_at=excluded.updated_at""",
                 (row.kind, row.name, row.profile_type, json.dumps(row.parameters, ensure_ascii=False), row.status,
                  row.position, row.revision, row.catalog_revision, row.created_at, row.updated_at))


def profile_users(conn, kind: str, name: str) -> list[tuple[str, str]]:
    """Неархивные привязки, которые ссылаются на профиль: ``(id, статус)`` в порядке справочника."""
    column = PROFILE_COLUMNS[kind]
    rows = conn.execute(f"SELECT b.binding_id, b.status FROM catalog_bindings b JOIN catalog_instruments i "
                        f"ON i.instrument_type = b.instrument_type AND i.instrument_key = b.instrument_key "
                        f"WHERE b.{column} = ? AND b.status != ? ORDER BY i.position, b.position, b.binding_id",
                        (name, ARCHIVED)).fetchall()
    return [(row[0], row[1]) for row in rows]


def profile_bindings(conn, kind: str, name: str) -> list["StoredBinding"]:
    """Неархивные привязки на профиле строками справочника — тем же соединением (транзакция записи)."""
    found = []
    for binding_id, _ in profile_users(conn, kind, name):
        row = conn.execute("SELECT * FROM catalog_bindings WHERE binding_id=?", (binding_id,)).fetchone()
        if row is not None:
            found.append(_binding(row))
    return found


def profile_archive_refusal(kind: str, name: str, users: Sequence[str]) -> str:
    shown = ", ".join(users[:5]) + (" …" if len(users) > 5 else "")
    return (f"На {PROFILE_TITLES[kind]} {name} ссылаются привязки ({len(users)}): {shown}. Сначала переключите их "
            "на другой профиль или архивируйте.")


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
                    counts = self._counts(conn)
                    types = {(row[0], row[1]) for row in conn.execute(
                        "SELECT DISTINCT profile_kind, profile_type FROM catalog_profiles")}
                    # Стартовые профили новых типов (КБ6 — профили стратегий, КБ7 — cluster_exits): тип не встречается
                    # ни у одного профиля базы, в том числе архивного, — импорт один раз отдельной ревизией.
                    fresh = tuple(item for item in catalog.profiles if (item.kind, item.profile_type) not in types)
                    if counts[2] and fresh:
                        revision, now = state.revision + 1, _now()
                        start = {row[0]: row[1] + 1 for row in conn.execute(
                            "SELECT profile_kind, MAX(position) FROM catalog_profiles GROUP BY profile_kind")}
                        profiles = self._import_profiles(conn, BindingCatalog(profiles=fresh), revision, now,
                                                         start=start)
                        conn.execute("UPDATE catalog_state SET revision=?, updated_at=? WHERE id=1", (revision, now))
                        only_strategies = all(item.kind == STRATEGY for item in fresh)
                        self._log(conn, revision, IMPORT, CATALOG_ENTITY, CATALOG_ENTITY, None,
                                  {"source": source, "profiles": profiles}, SOURCE_CONFIG, now,
                                  f"Импорт профилей стратегий из {source}" if only_strategies
                                  else f"Импорт новых профилей из {source}")
                        conn.commit()
                        return ImportOutcome(False, revision, counts[0], counts[1], profiles)
                    if counts[2] or not catalog.profiles:
                        conn.rollback()
                        return ImportOutcome(False, state.revision, counts[0], counts[1])
                    # База К1–К3: профилей нет — импорт профилей отдельной ревизией (add-binding-catalog-profiles).
                    revision, now = state.revision + 1, _now()
                    profiles = self._import_profiles(conn, catalog, revision, now)
                    conn.execute("UPDATE catalog_state SET revision=?, updated_at=? WHERE id=1", (revision, now))
                    self._log(conn, revision, IMPORT, CATALOG_ENTITY, CATALOG_ENTITY, None,
                              {"source": source, "profiles": profiles}, SOURCE_CONFIG, now,
                              f"Импорт профилей из конфигурации {source}")
                    conn.commit()
                    return ImportOutcome(False, revision, counts[0], counts[1], profiles)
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
                                            now, now, binding.strategy_profile)
                        self._put_binding(conn, row)
                        self._log(conn, revision, CREATE, "binding", row.binding_id, None, row.payload(),
                                  SOURCE_CONFIG, now)
                        bindings += 1
                profiles = self._import_profiles(conn, catalog, revision, now)
                conn.execute("""INSERT INTO catalog_state(id,revision,imported_at,import_source,updated_at)
                    VALUES(1,?,?,?,?)""", (revision, now, source, now))
                self._log(conn, revision, IMPORT, CATALOG_ENTITY, CATALOG_ENTITY, None,
                          {"source": source, "instruments": len(catalog.instruments), "bindings": bindings,
                           "profiles": profiles}, SOURCE_CONFIG, now, f"Импорт из конфигурации {source}")
                conn.commit()
            except BaseException:
                conn.rollback()
                raise
        return ImportOutcome(True, revision, len(catalog.instruments), bindings, profiles)

    def _import_profiles(self, conn, catalog: BindingCatalog, revision: int, now: str,
                         start: dict[str, int] | None = None) -> int:
        """Профили снимка конфигурации — ``active``, ревизия профиля ``1``, журнал ``create`` с источником ``config``.

        ``start`` — первая свободная позиция вида (дозапись профилей новых типов в конец своего вида)."""
        positions: dict[str, int] = {kind: value - 1 for kind, value in (start or {}).items()}
        first = dict(positions)
        for item in catalog.profiles:
            position = positions[item.kind] = positions.get(item.kind, -1) + 1
            row = StoredProfile(item.kind, item.name, item.profile_type, dict(item.parameters), ACTIVE, position, 1,
                                revision, now, now)
            _put_profile(conn, row)
            self._log(conn, revision, CREATE, item.kind, item.name, None, row.journal(), SOURCE_CONFIG, now)
        return sum(positions.get(kind, -1) - first.get(kind, -1) for kind in PROFILE_KINDS)

    @staticmethod
    def _put_binding(conn, row: StoredBinding) -> None:
        conn.execute("""INSERT INTO catalog_bindings(binding_id,instrument_type,instrument_key,strategy,timeframe,
            management,filter_profile,priority,clusters,status,position,revision,catalog_revision,created_at,
            updated_at,strategy_profile) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                     (row.binding_id, row.instrument_type, row.instrument_key, row.strategy, row.timeframe,
                      row.management, row.filter_profile, row.priority, row.clusters, row.status, row.position,
                      row.revision, row.catalog_revision, row.created_at, row.updated_at, row.strategy_profile))

    @staticmethod
    def _log(conn, revision, action, entity, entity_id, before, after, source, at, message=None) -> None:
        conn.execute("""INSERT INTO catalog_changes(catalog_revision,changed_at,action,entity,entity_id,before_json,
            after_json,source,message) VALUES(?,?,?,?,?,?,?,?,?)""",
                     (revision, at, action, entity, entity_id,
                      None if before is None else json.dumps(before, ensure_ascii=False),
                      None if after is None else json.dumps(after, ensure_ascii=False), source, message))

    @staticmethod
    def _counts(conn) -> tuple[int, int, int]:
        instruments = conn.execute("SELECT COUNT(*) FROM catalog_instruments").fetchone()[0]
        bindings = conn.execute("SELECT COUNT(*) FROM catalog_bindings").fetchone()[0]
        profiles = conn.execute("SELECT COUNT(*) FROM catalog_profiles").fetchone()[0]
        return int(instruments), int(bindings), int(profiles)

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
                       expected: int | None = None, message: str | None = None,
                       strategy_profile: str | None = None, activate: Validate | None = None) -> CatalogWrite:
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
                                tx.now, tx.now, strategy_profile)
            tx.check_profiles(row)          # «в архиве» понятнее, чем «неизвестный профиль» проверки снимка
            validate(row.assignment())
            if status == ACTIVE and activate is not None:
                activate(row.assignment(), instrument_type, key)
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
                tx.check_profiles(updated)
                validate(updated.assignment())
                if guard is not None:
                    guard(tx.conn, row, "edit")
                tx.put_binding(updated)
                tx.log(UPDATE, "binding", binding_id, row.journal(), updated.journal(),
                       settings_message(row, updated))
                row = updated
        return CatalogWrite(row, tx.revision, tx.logged)

    def set_binding_status(self, binding_id: str, status: str, *, validate: Validate | None = None,
                           guard: Guard | None = None, expected: int | None = None,
                           activate: Validate | None = None) -> CatalogWrite:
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
                    tx.check_profiles(row)
                    if validate is not None:
                        validate(row.assignment())
                    if activate is not None:
                        activate(row.assignment(), row.instrument_type, row.instrument_key)
                elif guard is not None:
                    guard(tx.conn, row, "archive" if status == ARCHIVED else "deactivate")
                return_row = replace(row, status=status, revision=row.revision + 1, catalog_revision=tx.revision,
                                     updated_at=tx.now)
                tx.put_binding(return_row)
                tx.log(STATUS, "binding", binding_id, row.journal(), return_row.journal(),
                       STATUS_MESSAGES[status])
        return CatalogWrite(return_row, tx.revision, tx.logged)

    # --- профили (add-binding-catalog-profiles, design.md решения 6–8) -----------------------
    def create_profile(self, kind: str, name: str, profile_type: str, parameters: Mapping[str, Any], *,
                       validate: ProfileValidate, expected: int | None = None, message: str | None = None
                       ) -> CatalogWrite:
        """Новый профиль ``active`` последним в своём виде; имя занято (и в архиве) — ``CATALOG_EXISTS``."""
        with self._write(expected) as tx:
            if tx.conn.execute("SELECT 1 FROM catalog_profiles WHERE profile_kind=? AND name=?",
                               (kind, name)).fetchone() is not None:
                raise CatalogRefused(CATALOG_EXISTS, f"Имя {name!r} занято: {PROFILE_TITLES[kind]} с ним уже есть "
                                                     "в справочнике (имя не переиспользуется, даже в архиве).")
            last = tx.conn.execute("SELECT MAX(position) FROM catalog_profiles WHERE profile_kind=?",
                                   (kind,)).fetchone()[0]
            row = StoredProfile(kind, name, profile_type, dict(parameters), ACTIVE,
                                (last if last is not None else -1) + 1, 1, tx.revision, tx.now, tx.now)
            row = replace(row, parameters=validate(row, []))
            _put_profile(tx.conn, row)
            tx.log(CREATE, kind, name, None, row.journal(), message or f"Создан {PROFILE_TITLES[kind]} {name}")
        return CatalogWrite(row, tx.revision, True)

    def update_profile(self, kind: str, name: str, parameters: Mapping[str, Any], *, validate: ProfileValidate,
                       guard: Guard | None = None, expected: int | None = None) -> CatalogWrite:
        """Новые параметры профиля ``active`` — ревизией профиля; тип неизменен. ``validate(профиль, привязки)``
        проверяет профиль и каждую неархивную привязку, которая на него ссылается."""
        with self._write(expected) as tx:
            row = tx.profile(kind, name)
            if row.status == ARCHIVED:
                raise CatalogRefused(CATALOG_CONFLICT, f"{PROFILE_TITLES[kind].capitalize()} {name} в архиве: правка "
                                                       "невозможна — верните его или скопируйте как новый.")
            updated = replace(row, parameters=dict(parameters))
            users = tx.users(kind, name)
            updated = replace(updated, parameters=validate(updated, users))
            if updated.parameters != row.parameters:
                updated = replace(updated, revision=row.revision + 1, catalog_revision=tx.revision,
                                  updated_at=tx.now)
                if guard is not None:
                    guard(tx.conn, row, "edit")
                _put_profile(tx.conn, updated)
                tx.log(UPDATE, kind, name, row.journal(), updated.journal(),
                       f"Ревизия {row.revision} → {updated.revision}: "
                       + "; ".join(parameter_changes(row.parameters, updated.parameters)))
                row = updated
        return CatalogWrite(row, tx.revision, tx.logged)

    def set_profile_status(self, kind: str, name: str, status: str, *, expected: int | None = None
                           ) -> CatalogWrite:
        """Архив — без неархивных привязок на профиле (проверка в транзакции); возврат — из архива в ``active``."""
        if status not in PROFILE_STATUSES:
            raise CatalogRefused(CATALOG_INVALID, f"Статус профиля {status!r}: active или archived.")
        with self._write(expected) as tx:
            row = tx.profile(kind, name)
            if status == ARCHIVED and row.status != ARCHIVED:
                users = [row.binding_id for row in tx.users(kind, name)]
                if users:
                    raise CatalogRefused(CATALOG_CONFLICT, profile_archive_refusal(kind, name, users))
            if row.status != status:
                updated = replace(row, status=status, revision=row.revision + 1, catalog_revision=tx.revision,
                                  updated_at=tx.now)
                _put_profile(tx.conn, updated)
                title = PROFILE_TITLES[kind].capitalize()
                tx.log(STATUS, kind, name, row.journal(), updated.journal(),
                       f"{title} в архиве" if status == ARCHIVED else f"{title} возвращён из архива")
                row = updated
        return CatalogWrite(row, tx.revision, tx.logged)

    # --- загрузка файла (add-binding-catalog-export, design.md решения 2–3) -------------------
    def load_document(self, document, *, rules, expected: int | None = None, apply: bool = False,
                      confirm: bool = False) -> "LoadResult":
        """План загрузки «как в файле» в транзакции записи; ``apply`` — записать его, если отказов нет и
        подтверждение дано. Проверка (``apply=False``) ничего не пишет. Отказы при применении — ``LoadRefused``."""
        from src.catalog.load import plan_load

        refusal = None
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            try:
                state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
                if state is None:
                    raise CatalogMissing("Справочника ещё нет: его импортирует ядро при старте робота.")
                if expected is not None and expected != state.revision:
                    raise CatalogConflict(expected, state.revision)
                revision, now = state.revision + 1, _now()
                plan = plan_load(conn, document, rules=rules, now=now, revision=revision)
                if apply and plan.rejected:
                    refusal = LoadRefused(IMPORT_REJECTED, plan, state.revision)
                elif apply and plan.confirm and not confirm and plan.changes:
                    refusal = LoadRefused(CONFIRM_REQUIRED, plan, state.revision)
                if refusal is not None or not apply or not plan.changes:
                    conn.rollback()
                    result = LoadResult(plan, state.revision, False)
                else:
                    self._write_plan(conn, plan, document, revision, now)
                    conn.execute("UPDATE catalog_state SET revision=?, updated_at=? WHERE id=1", (revision, now))
                    conn.commit()
                    result = LoadResult(plan, revision, True)
            except BaseException:
                conn.rollback()
                raise
        if refusal is not None:
            raise refusal
        return result

    def _write_plan(self, conn, plan, document, revision: int, now: str) -> None:
        """Строки плана, порядок новых записей, журнал: запись на сущность и ``import`` справочника."""
        from src.catalog.load import BINDING, INSTRUMENT

        def log(change) -> None:
            self._log(conn, revision, change.log, change.entity, change.ref, change.before, change.after, SOURCE_API,
                      now, f"{change.message} (загрузка из файла)")

        # Профили: новые — последними в своём виде, в порядке файла.
        for kind in PROFILE_KINDS:
            last = conn.execute("SELECT MAX(position) FROM catalog_profiles WHERE profile_kind=?",
                                (kind,)).fetchone()[0]
            position = -1 if last is None else int(last)
            for change in plan.changes:
                if change.entity != kind:
                    continue
                row = change.row
                if row.position < 0:
                    position += 1
                    row = replace(row, position=position)
                _put_profile(conn, row)
                log(change)
        # Инструменты: акции, затем фьючерсы; новые — в конце своего типа, порядок существующих прежний.
        existing = [_instrument(row) for row in conn.execute(_INSTRUMENTS).fetchall()]
        new = [change for change in plan.changes if change.entity == INSTRUMENT and change.row.position < 0]
        ordered = [(item.instrument_type, item.key) for kind in INSTRUMENT_TYPES for item in
                   [*(row for row in existing if row.instrument_type == kind),
                    *(change.row for change in new if change.row.instrument_type == kind)]]
        positions = {key: number for number, key in enumerate(ordered)}
        writer = CatalogWriter(conn, revision, now)
        for change in plan.changes:
            if change.entity == INSTRUMENT:
                row = change.row
                writer.put_instrument(replace(row, position=positions[(row.instrument_type, row.key)]))
                log(change)
        for item in existing:
            if positions[(item.instrument_type, item.key)] != item.position:
                conn.execute("UPDATE catalog_instruments SET position=? WHERE instrument_type=? AND instrument_key=?",
                             (positions[(item.instrument_type, item.key)], item.instrument_type, item.key))
        # Привязки: новые — последними у своего инструмента, в порядке файла.
        last: dict[tuple[str, str], int] = {}
        for change in plan.changes:
            if change.entity != BINDING:
                continue
            row = change.row
            if row.position < 0:
                key = (row.instrument_type, row.instrument_key)
                if key not in last:
                    found = conn.execute("SELECT MAX(position) FROM catalog_bindings WHERE instrument_type=? AND "
                                         "instrument_key=?", key).fetchone()[0]
                    last[key] = -1 if found is None else int(found)
                last[key] += 1
                row = replace(row, position=last[key])
            writer.put_binding(row)
            log(change)
        summary = plan.summary()
        self._log(conn, revision, IMPORT, CATALOG_ENTITY, CATALOG_ENTITY, None,
                  {"source": "file", "document": document.info(), "summary": summary}, SOURCE_API, now,
                  f"Загрузка справочника из файла: добавлено {summary['added']}, изменено {summary['changed']}, "
                  f"в архив {summary['archived']}, из архива {summary['restored']}")

    def profiles(self) -> list[StoredProfile]:
        """Все профили любого статуса в порядке справочника (управление, затем фильтры)."""
        with self._connect() as conn:
            return _profile_rows(conn) or []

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

    def chosen(self, ids: Sequence[str]) -> tuple[BindingCatalog | None, list[tuple[str, str]], tuple[str, ...]]:
        """Снимок прогона только выбранных привязок (add-history-series, решение 1): ``(снимок или None, отказы
        (id, причина), черновики среди выбранных)``.

        Привязка — ``active`` или ``draft``, её инструмент не в архиве, одна на инструмент; остальные привязки этих
        инструментов в снимок не попадают. Профили — все активные. Нет справочника — ``CatalogMissing``.
        """
        refused: list[tuple[str, str]] = []
        picked: dict[tuple[str, str], StoredBinding] = {}
        with self._connect() as conn, _reading(conn):
            state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
            if state is None:
                raise CatalogMissing("Справочника ещё нет: его импортирует ядро при старте робота.")
            instruments = {(item.instrument_type, item.key): item
                           for item in map(_instrument, conn.execute(_INSTRUMENTS).fetchall())}
            for binding_id in ids:
                row = conn.execute("SELECT * FROM catalog_bindings WHERE binding_id=?", (binding_id,)).fetchone()
                if row is None:
                    refused.append((binding_id, "Привязки нет в справочнике."))
                    continue
                binding = _binding(row)
                where = (binding.instrument_type, binding.instrument_key)
                instrument = instruments.get(where)
                if binding.status == ARCHIVED:
                    refused.append((binding_id, "Привязка в архиве справочника."))
                elif instrument is None or instrument.status == ARCHIVED:
                    refused.append((binding_id, f"Инструмент {binding.instrument_key} в архиве справочника."))
                elif where in picked:
                    refused.append((binding_id, f"На инструменте {binding.instrument_key} в прогоне уже есть привязка "
                                                f"{picked[where].binding_id}: варианты одного инструмента — разными "
                                                "прогонами (серия)."))
                else:
                    picked[where] = binding
            profiles = tuple(item.profile() for item in (_profile_rows(conn) or ()) if item.status == ACTIVE)
        if refused:
            return None, refused, ()
        chosen = tuple(
            CatalogInstrument(item.key, item.instrument_type, item.timeframe,
                              (picked[(item.instrument_type, item.key)].assignment(),))
            for item in instruments.values() if (item.instrument_type, item.key) in picked)
        drafts = tuple(binding.binding_id for binding in picked.values() if binding.status == DRAFT)
        return BindingCatalog(chosen, state.revision, profiles), [], drafts

    def snapshot(self, drafts=()) -> BindingCatalog:
        """Снимок торговли без проверки; ``drafts`` — черновики наравне с активными; нет справочника —
        ``CatalogMissing``."""
        with self._connect() as conn, _reading(conn):
            return _snapshot(conn, frozenset(drafts))

    def export(self, *, robot_version: str) -> dict:
        """Файл выгрузки справочника целиком одной транзакцией чтения (add-binding-catalog-export)."""
        from src.catalog.document import export_document

        with self._connect() as conn, _reading(conn):
            state = _state(conn.execute("SELECT * FROM catalog_state WHERE id=1").fetchone())
            if state is None:
                raise CatalogMissing("Справочника ещё нет: его импортирует ядро при старте робота.")
            instruments = [_instrument(row) for row in conn.execute(_INSTRUMENTS).fetchall()]
            bindings = [_binding(row) for row in conn.execute(_BINDINGS).fetchall()]
            profiles = _profile_rows(conn) or []
        return export_document(state, instruments, bindings, profiles, robot_version=robot_version)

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
SETTINGS = ("management", "filter_profile", "priority", "clusters", "strategy_profile")
# Проверка привязки и проверка состава контуров внутри транзакции записи (design.md решения 2–3).
Validate = Callable[[Assignment], None]
Guard = Callable[[Any, Any, str], None]
# Проверка профиля (add-binding-catalog-profiles): профиль и неархивные привязки на нём → нормализованные параметры.
ProfileValidate = Callable[["StoredProfile", list], dict]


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

    def profile(self, kind: str, name: str) -> StoredProfile:
        row = self.conn.execute("SELECT * FROM catalog_profiles WHERE profile_kind=? AND name=?",
                                (kind, name)).fetchone()
        if row is None:
            raise CatalogRefused(NOT_FOUND, f"{PROFILE_TITLES.get(kind, kind).capitalize()} {name!r} нет в "
                                            "справочнике.")
        return _profile(row)

    def users(self, kind: str, name: str) -> list[StoredBinding]:
        """Неархивные привязки на профиле — строками справочника (для проверки правки)."""
        return profile_bindings(self.conn, kind, name)

    def check_profiles(self, row: "StoredBinding") -> None:
        """Профили привязки есть в справочнике и ``active`` — в той же транзакции; профилей в базе нет — без
        проверки (база до импорта профилей)."""
        if self.conn.execute("SELECT 1 FROM catalog_profiles LIMIT 1").fetchone() is None:
            return
        for kind, name in binding_profile_refs(row):
            found = self.conn.execute("SELECT status FROM catalog_profiles WHERE profile_kind=? AND name=?",
                                      (kind, name)).fetchone()
            title = PROFILE_TITLES[kind].capitalize()
            if found is None:
                raise CatalogRefused(CATALOG_INVALID, f"{title} {name!r} нет в справочнике.")
            if found["status"] != ACTIVE:
                raise CatalogRefused(CATALOG_INVALID, f"{title} {name} в архиве: выберите активный или верните его.")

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
            updated_at,strategy_profile) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(binding_id) DO UPDATE SET management=excluded.management,
            filter_profile=excluded.filter_profile, priority=excluded.priority, clusters=excluded.clusters,
            status=excluded.status, revision=excluded.revision, catalog_revision=excluded.catalog_revision,
            updated_at=excluded.updated_at, strategy_profile=excluded.strategy_profile""",
                          (row.binding_id, row.instrument_type, row.instrument_key, row.strategy, row.timeframe,
                           row.management, row.filter_profile, row.priority, row.clusters, row.status, row.position,
                           row.revision, row.catalog_revision, row.created_at, row.updated_at, row.strategy_profile))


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
    """Записи журнала о привязках и профилях с ревизиями справочника ``(after, upto]`` — старые первыми, только
    чтение."""
    with _readonly(Path(path)) as conn:
        rows = conn.execute("""SELECT * FROM catalog_changes WHERE entity IN ('binding', 'management', 'filter',
            'strategy')
            AND catalog_revision > ? AND catalog_revision <= ? ORDER BY change_id""", (after, upto)).fetchall()
    return [_change(row) for row in rows]


class StoredCatalogSource:
    """``CatalogSource`` из ``core.sqlite3`` (design.md решение 4): снимок с проверкой по его же профилям.

    ``readonly`` — процесс контура или прогона: база только на чтение. Ошибка проверки — ``CatalogError``
    с текстом про ``core.sqlite3`` и привязку. ``profiles``/``triple_screen_multiplier`` — подменить профили
    снимка в проверке (тесты).
    """

    def __init__(self, path: Path | str, *, timeframes: Sequence[str],
                 profiles: Mapping[str, Mapping[str, Any]] | None = None,
                 triple_screen_multiplier: int | None = None, readonly: bool = False) -> None:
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
