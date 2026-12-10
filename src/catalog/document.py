"""Файл справочника (add-binding-catalog-export, design.md решения 1, 4): выгрузка, стартовый набор, перенос.

Формат ``my-robot.binding-catalog`` версии 1 — справочник целиком: профили, инструменты и их привязки со
статусами и номерами ревизий. Журнала изменений, состава контуров и секретов в файле нет. Номера ревизий и
времена — справочные: загрузка их не переносит (``src.catalog.load``).

Разбор проверяет форму строго (незнакомые ключи, дубли, типы — отказ файла целиком с путём к полю); правила
содержимого — функции ``src.catalog.validation``: у загрузки — отказ записи в плане, у первого импорта — отказ
старта.
"""

from __future__ import annotations

import json
import os
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.catalog.model import (FILTER, FUTURE, MANAGEMENT, SHARE, STRATEGY, BindingCatalog, CatalogInstrument,
                               CatalogProfile)
from src.catalog.validation import CatalogError, check_profile, validate_catalog
from src.strategies.contracts import Assignment

FORMAT = "my-robot.binding-catalog"
SCHEMA_VERSION = 2
# Версия 1 — до профилей стратегий (add-cluster-reversal-strategy); читается: привязке стратегии с параметрами
# подставляется профиль с именем стратегии.
READABLE_VERSIONS = (1, 2)
# Стартовый набор новой установки — рядом с ``default.toml`` (в сборке — ``sys._MEIPASS``).
STARTER_FILENAME = "default-catalog.json"

DRAFT, ACTIVE, ARCHIVED = "draft", "active", "archived"
INSTRUMENT_STATUSES = (ACTIVE, ARCHIVED)
BINDING_STATUSES = (DRAFT, ACTIVE, ARCHIVED)
PROFILE_STATUSES = (ACTIVE, ARCHIVED)
INSTRUMENT_TYPES = (SHARE, FUTURE)
PROFILE_KINDS = (MANAGEMENT, FILTER, STRATEGY)

_TOP_KEYS = {"format", "schema_version", "revision", "exported_at", "robot_version", "profiles", "instruments"}
_PROFILE_KEYS = {"kind", "name", "type", "parameters", "status", "revision"}
_INSTRUMENT_KEYS = {"type", "key", "timeframe", "status", "bindings"}
_BINDING_KEYS = {"id", "strategy", "timeframe", "management", "filter", "priority", "clusters", "status", "revision",
                 "strategy_profile"}


@dataclass(frozen=True)
class DocProfile:
    kind: str
    name: str
    profile_type: str
    parameters: Mapping[str, Any] = field(hash=False)
    status: str = ACTIVE
    revision: int = 1

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.name}"


@dataclass(frozen=True)
class DocBinding:
    binding_id: str
    strategy: str
    timeframe: str
    management: str
    filter_profile: str
    priority: int
    clusters: str
    status: str = ACTIVE
    revision: int = 1
    strategy_profile: str | None = None

    def assignment(self) -> Assignment:
        return Assignment(self.binding_id, self.strategy, self.management, self.filter_profile, self.priority,
                          timeframe=self.timeframe, clusters=self.clusters, strategy_profile=self.strategy_profile)


@dataclass(frozen=True)
class DocInstrument:
    instrument_type: str
    key: str
    timeframe: str | None
    status: str = ACTIVE
    bindings: tuple[DocBinding, ...] = ()

    @property
    def ref(self) -> str:
        return f"{self.instrument_type}:{self.key}"


@dataclass(frozen=True)
class CatalogDocument:
    """Разобранный файл справочника: профили и инструменты в порядке файла, справочные поля файла."""

    profiles: tuple[DocProfile, ...]
    instruments: tuple[DocInstrument, ...]
    revision: int | None = None
    exported_at: str | None = None
    robot_version: str | None = None
    schema_version: int = SCHEMA_VERSION

    def bindings(self) -> tuple[tuple[DocInstrument, DocBinding], ...]:
        return tuple((item, binding) for item in self.instruments for binding in item.bindings)

    def info(self) -> dict:
        """Справочные поля файла для ответа загрузки и журнала."""
        return {"schema_version": self.schema_version, "revision": self.revision, "exported_at": self.exported_at,
                "robot_version": self.robot_version}


# --- выгрузка -------------------------------------------------------------------
def _parameters(kind: str, parameters: Mapping[str, Any]) -> dict:
    return {key: value for key, value in parameters.items() if key != "type"}


def export_document(state, instruments: Sequence, bindings: Sequence, profiles: Sequence, *, robot_version: str,
                    exported_at: str | None = None) -> dict:
    """Файл выгрузки из строк справочника (``CatalogStore.contents``/``profiles`` одной транзакцией чтения)."""
    own: dict[tuple[str, str], list] = {}
    for row in bindings:
        own.setdefault((row.instrument_type, row.instrument_key), []).append(row)
    ordered = sorted(profiles, key=lambda row: (PROFILE_KINDS.index(row.kind), row.position, row.name))
    return {
        "format": FORMAT,
        "schema_version": SCHEMA_VERSION,
        "revision": state.revision,
        "exported_at": exported_at or datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "robot_version": robot_version,
        "profiles": [{"kind": row.kind, "name": row.name, "type": row.profile_type,
                      "parameters": _parameters(row.kind, row.parameters), "status": row.status,
                      "revision": row.revision} for row in ordered],
        "instruments": [{"type": item.instrument_type, "key": item.key, "timeframe": item.timeframe,
                         "status": item.status,
                         "bindings": [{"id": row.binding_id, "strategy": row.strategy, "timeframe": row.timeframe,
                                       "management": row.management, "filter": row.filter_profile,
                                       "priority": row.priority, "clusters": row.clusters,
                                       "strategy_profile": row.strategy_profile, "status": row.status,
                                       "revision": row.revision}
                                      for row in own.get((item.instrument_type, item.key), ())]}
                        for item in instruments],
    }


def document_payload(document: CatalogDocument) -> dict:
    """Разобранный документ обратно в форму файла (стартовый набор, перенос, тесты)."""
    return {
        "format": FORMAT, "schema_version": document.schema_version, "revision": document.revision,
        "exported_at": document.exported_at, "robot_version": document.robot_version,
        "profiles": [{"kind": item.kind, "name": item.name, "type": item.profile_type,
                      "parameters": _parameters(item.kind, item.parameters), "status": item.status,
                      "revision": item.revision} for item in document.profiles],
        "instruments": [{"type": item.instrument_type, "key": item.key, "timeframe": item.timeframe,
                         "status": item.status,
                         "bindings": [{"id": row.binding_id, "strategy": row.strategy, "timeframe": row.timeframe,
                                       "management": row.management, "filter": row.filter_profile,
                                       "priority": row.priority, "clusters": row.clusters,
                                       "strategy_profile": row.strategy_profile, "status": row.status,
                                       "revision": row.revision} for row in item.bindings]}
                        for item in document.instruments],
    }


# --- разбор ---------------------------------------------------------------------
def default_strategy_profile(strategy: str) -> str | None:
    """Профиль стратегии привязки без поля ``strategy_profile``: имя стратегии, если у неё есть параметры."""
    from src.strategies.registry import strategy_names, strategy_parameters

    if strategy in strategy_names() and strategy_parameters(strategy) is not None:
        return strategy
    return None


def _fail(where: str, text: str) -> CatalogError:
    return CatalogError(f"Файл справочника: {where} — {text}")


def _object(value, where: str, allowed: set[str], required: set[str]) -> dict:
    if not isinstance(value, dict):
        raise _fail(where, "ожидается объект")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise _fail(where, f"незнакомые ключи {unknown}; допустимые: {sorted(allowed)}")
    missing = sorted(required - set(value))
    if missing:
        raise _fail(where, f"нет ключей {missing}")
    return value


def _text(value, where: str, *, optional: bool = False) -> str | None:
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _fail(where, "непустая строка")
    return value


def _integer(value, where: str, *, minimum: int | None = None, optional: bool = False) -> int | None:
    if value is None and optional:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or (minimum is not None and value < minimum):
        raise _fail(where, "целое число" + (f" от {minimum}" if minimum is not None else ""))
    return value


def _choice(value, where: str, allowed: Sequence[str]) -> str:
    if value not in allowed:
        raise _fail(where, f"одно из: {', '.join(allowed)}; получено {value!r}")
    return value


def parse_document(payload: Any) -> CatalogDocument:
    """Файл справочника → ``CatalogDocument``. Ошибка формы — ``CatalogError`` с путём к полю.

    Значения (стратегии, профили, ТФ, ключи инструментов) здесь только по типам: их проверяют правила
    справочника при загрузке, чтобы владелица видела все отказы записей сразу.
    """
    top = _object(payload, "файл", _TOP_KEYS, {"format", "schema_version", "profiles", "instruments"})
    if top["format"] != FORMAT:
        raise _fail("format", f"ожидается {FORMAT!r}, получено {top['format']!r}")
    version = top["schema_version"]
    if isinstance(version, bool) or not isinstance(version, int):
        raise _fail("schema_version", "целое число")
    if version not in READABLE_VERSIONS:
        raise CatalogError(f"Файл справочника формата версии {version} не поддерживается: эта версия робота "
                           f"читает версии {', '.join(map(str, READABLE_VERSIONS))}")
    revision = _integer(top.get("revision"), "revision", minimum=0, optional=True)
    exported_at = _text(top.get("exported_at"), "exported_at", optional=True)
    robot_version = _text(top.get("robot_version"), "robot_version", optional=True)
    if not isinstance(top["profiles"], list):
        raise _fail("profiles", "ожидается список")
    if not isinstance(top["instruments"], list):
        raise _fail("instruments", "ожидается список")
    profiles, seen_profiles = [], set()
    for index, raw in enumerate(top["profiles"]):
        where = f"profiles[{index}]"
        item = _object(raw, where, _PROFILE_KEYS, {"kind", "name", "type", "status"})
        kind = _choice(item["kind"], f"{where}.kind", PROFILE_KINDS)
        name = _text(item["name"], f"{where}.name")
        if (kind, name) in seen_profiles:
            raise _fail(f"{where}.name", f"профиль {kind}:{name} повторяется")
        seen_profiles.add((kind, name))
        parameters = item.get("parameters", {})
        if not isinstance(parameters, dict):
            raise _fail(f"{where}.parameters", "ожидается объект")
        if "type" in parameters:
            raise _fail(f"{where}.parameters", "тип профиля — в поле type, не в parameters")
        profiles.append(DocProfile(kind, name, _text(item["type"], f"{where}.type"), dict(parameters),
                                   _choice(item["status"], f"{where}.status", PROFILE_STATUSES),
                                   _integer(item.get("revision", 1), f"{where}.revision", minimum=1)))
    instruments, seen_instruments, seen_ids = [], set(), set()
    for index, raw in enumerate(top["instruments"]):
        where = f"instruments[{index}]"
        item = _object(raw, where, _INSTRUMENT_KEYS, {"type", "key", "status", "bindings"})
        kind = _choice(item["type"], f"{where}.type", INSTRUMENT_TYPES)
        key = _text(item["key"], f"{where}.key")
        if (kind, key) in seen_instruments:
            raise _fail(f"{where}.key", f"инструмент {kind}:{key} повторяется")
        seen_instruments.add((kind, key))
        timeframe = _text(item.get("timeframe"), f"{where}.timeframe", optional=True)
        if not isinstance(item["bindings"], list):
            raise _fail(f"{where}.bindings", "ожидается список")
        bindings = []
        for number, entry in enumerate(item["bindings"]):
            spot = f"{where}.bindings[{number}]"
            row = _object(entry, spot, _BINDING_KEYS, {"id", "strategy", "timeframe", "management", "filter",
                                                        "status"})
            binding_id = _text(row["id"], f"{spot}.id")
            if binding_id in seen_ids:
                raise _fail(f"{spot}.id", f"id привязки {binding_id!r} повторяется")
            seen_ids.add(binding_id)
            strategy = _text(row["strategy"], f"{spot}.strategy")
            strategy_profile = (_text(row["strategy_profile"], f"{spot}.strategy_profile", optional=True)
                                if "strategy_profile" in row else default_strategy_profile(strategy))
            bindings.append(DocBinding(binding_id, strategy,
                                       _text(row["timeframe"], f"{spot}.timeframe"),
                                       _text(row["management"], f"{spot}.management"),
                                       _text(row["filter"], f"{spot}.filter"),
                                       _integer(row.get("priority", 0), f"{spot}.priority"),
                                       _text(row.get("clusters", "off"), f"{spot}.clusters"),
                                       _choice(row["status"], f"{spot}.status", BINDING_STATUSES),
                                       _integer(row.get("revision", 1), f"{spot}.revision", minimum=1),
                                       strategy_profile))
        instruments.append(DocInstrument(kind, key, timeframe, _choice(item["status"], f"{where}.status",
                                                                       INSTRUMENT_STATUSES), tuple(bindings)))
    return CatalogDocument(tuple(profiles), tuple(instruments), revision, exported_at, robot_version, version)


# --- первый импорт --------------------------------------------------------------
def document_catalog(document: CatalogDocument, *, timeframes: Sequence[str], where: str) -> BindingCatalog:
    """Документ первого старта (стартовый набор, перенос) → снимок для ``CatalogStore.import_catalog``.

    Первый импорт пишет всё ``active``: в документе первого старта других статусов быть не должно. Профили —
    нормализованные ``check_profile``; снимок проходит ``validate_catalog``. Ошибка — ``CatalogError`` с ``where``.
    """
    if any(item.status != ACTIVE for item in document.profiles) or any(
            item.status != ACTIVE or any(binding.status != ACTIVE for binding in item.bindings)
            for item in document.instruments):
        raise CatalogError(f"{where}: в наборе первого старта все записи — active")
    from src.catalog.validation import check_instrument, checked_timeframe

    profiles = []
    for item in document.profiles:
        try:
            parameters = check_profile(item.kind, item.name, item.profile_type, item.parameters, where)
        except CatalogError as exc:
            raise CatalogError(f"{where}: {exc}" if not str(exc).startswith(f"{where}:") else str(exc)) from None
        profiles.append(CatalogProfile(item.kind, item.name, item.profile_type, parameters))
    instruments = []
    for item in document.instruments:
        try:
            key = check_instrument(item.instrument_type, item.key)
        except CatalogError as exc:
            raise CatalogError(f"{where}: {exc}") from None
        if key != item.key:
            raise CatalogError(f"{where}: инструмент {item.ref} — ключ справочника {key!r}")
        if item.timeframe is not None:
            checked_timeframe(item.timeframe, f"{where}: timeframe инструмента {item.key!r}", timeframes)
        instruments.append(CatalogInstrument(item.key, item.instrument_type, item.timeframe,
                                             tuple(binding.assignment() for binding in item.bindings)))
    catalog = BindingCatalog(tuple(instruments), 0, tuple(profiles))
    validate_catalog(catalog, timeframes=timeframes, path=where)
    return catalog


def bundled_dir() -> Path:
    """Папка вшитых файлов: в сборке — ``sys._MEIPASS``, в разработке — корень проекта."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", os.getcwd()))
    return Path(__file__).resolve().parents[2]


def starter_path() -> Path:
    return bundled_dir() / STARTER_FILENAME


def read_document(path: Path | str) -> CatalogDocument:
    """Файл справочника с диска; нет файла или не JSON — ``CatalogError`` с именем файла."""
    path = Path(path)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise CatalogError(f"{path.name}: файла нет — стартовый набор справочника не вшит в сборку") from None
    except (ValueError, UnicodeDecodeError) as exc:
        raise CatalogError(f"{path.name}: не JSON ({type(exc).__name__})") from None
    try:
        return parse_document(payload)
    except CatalogError as exc:
        raise CatalogError(f"{path.name}: {exc}") from None


_STARTER: dict[Path, CatalogDocument] = {}


def starter_document() -> CatalogDocument:
    """Стартовый набор новой установки (``default-catalog.json``)."""
    path = starter_path()
    if path not in _STARTER:
        _STARTER[path] = read_document(path)
    return _STARTER[path]


def starter_catalog(timeframes: Sequence[str] | None = None) -> BindingCatalog:
    """Снимок стартового набора с проверкой: ``_catalog()`` без поставленного снимка и тесты."""
    if timeframes is None:
        from src.config import TIMEFRAMES

        timeframes = tuple(TIMEFRAMES)
    return document_catalog(starter_document(), timeframes=timeframes, where=STARTER_FILENAME)
