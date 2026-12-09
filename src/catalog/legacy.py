"""Старые секции привязок и профилей в ``robot.toml`` (add-binding-catalog-export, design.md решение 5).

С К5 конфигурация не задаёт инструменты, привязки, профили управления и фильтры. Загрузчик конфигурации,
встретив ``[strategies]`` или ``[trade_management]``, только запоминает их (``legacy_sections``). Здесь —
минимальный разбор для однократного переноса при пустом справочнике (ПРОМ 9.0.0) по правилам 9.0.0 поверх
стартового набора:

- ``[strategies.share]`` и ``[strategies.future]`` заменяют привязки своего типа целиком; каскад ТФ —
  ``tf`` записи → ``timeframe`` таблицы → глобальный ``TIMEFRAME``;
- ``[trade_management.profiles.<тип>]`` сливается по ключам с профилем набора (старая пара ``tp1_R``/``tp1_share``
  у ``atr_trend`` — одноэлементная лестница);
- ``[strategies.filter.triple_screen]`` заменяет параметры фильтра ``triple_screen`` (недостающие — дефолты кода).

Проверки — ``src.catalog.validation`` с прежними текстами ошибок конфигурации.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.catalog.document import ACTIVE, CatalogDocument, DocBinding, DocInstrument, DocProfile
from src.catalog.model import FILTER, FUTURE, MANAGEMENT, SHARE
from src.catalog.validation import (MANAGEMENT_KEYS, CatalogError, check_filter_profile, check_management_profile,
                                    expand_tables, validate_global_ids, validate_tables)

# Секции, которые загрузчик конфигурации больше не читает: секция TOML → подсекция → как её назвать владелице.
LEGACY_ROOTS = ("strategies", "trade_management")
_TITLES = {("strategies", "share"): "[strategies.share.*]", ("strategies", "future"): "[strategies.future.*]",
           ("strategies", "filter"): "[strategies.filter.*]",
           ("trade_management", "profiles"): "[trade_management.profiles.*]"}


@dataclass(frozen=True)
class LegacyConfig:
    """Файл конфигурации со старыми секциями и их имена в порядке файла."""

    path: Path
    sections: tuple[str, ...]


def legacy_sections(data: Mapping[str, Any]) -> list[str]:
    """Имена старых секций в разобранном TOML: ``[strategies.share.*]``, ``[trade_management.profiles.*]``…"""
    found: list[str] = []
    for root in LEGACY_ROOTS:
        section = data.get(root)
        if section is None:
            continue
        if not isinstance(section, dict) or not section:
            found.append(f"[{root}]")
            continue
        for name in section:
            title = _TITLES.get((root, name), f"[{root}.{name}]")
            if title not in found:
                found.append(title)
    return found


def migration_message(sections: Sequence[str], *, migrated: bool, where: str = "robot.toml") -> str:
    shown = ", ".join(sections)
    if migrated:
        return (f"Старые секции {shown} перенесены в справочник привязок; удалите их из {where}: привязки и профили "
                "теперь правятся через API и UI, выгрузка — GET /api/v1/catalog/export.")
    return (f"Секции {shown} в {where} игнорируются: торгует справочник привязок в core.sqlite3. Удалите их; "
            "привязки и профили правятся через API и UI, перенос между роботами — выгрузкой справочника.")


def _atr_pair(name: str, supplied: dict, path: Path) -> dict:
    """``atr_trend`` 9.0.0: старая пара ``tp1_R``/``tp1_share`` → одноэлементная лестница (тексты прежние)."""
    if name != "atr_trend":
        return supplied
    old_keys = set(supplied) & {"tp1_R", "tp1_share"}
    new_keys = set(supplied) & {"target_R", "shares"}
    if old_keys and new_keys:
        raise CatalogError(f"{path}: [trade_management.profiles.{name}] конфликт target_R/shares и tp1_R/tp1_share")
    if old_keys:
        if len(old_keys) != 2:
            raise CatalogError(f"{path}: [trade_management.profiles.{name}] задайте полную пару tp1_R и tp1_share")
        supplied = dict(supplied)
        supplied["target_R"] = [supplied.pop("tp1_R")]
        supplied["shares"] = [supplied.pop("tp1_share")]
    return supplied


def _profiles(data: Mapping[str, Any], starter: CatalogDocument, path: Path) -> tuple[DocProfile, ...]:
    management = data.get("trade_management") or {}
    if not isinstance(management, dict):
        raise CatalogError(f"{path}: секция [trade_management] должна быть таблицей")
    unknown = sorted(set(management) - {"profiles"})
    if unknown:
        raise CatalogError(f"{path}: [trade_management] незнакомый ключ {unknown[0]!r}; допустимые: profiles")
    supplied = management.get("profiles") or {}
    if not isinstance(supplied, dict):
        raise CatalogError(f"{path}: [trade_management.profiles] должна быть таблицей")
    strategies = data.get("strategies") or {}
    signal_filter = strategies.get("filter") if isinstance(strategies, dict) else None
    if signal_filter is not None:
        if not isinstance(signal_filter, dict):
            raise CatalogError(f"{path}: [strategies.filter] должна быть таблицей с секцией triple_screen")
        extra = set(signal_filter) - {"triple_screen"}
        if extra:
            raise CatalogError(f"{path}: [strategies.filter] незнакомые секции {sorted(extra)}; "
                               f"допустимые: ['triple_screen']")
    result: list[DocProfile] = []
    known = {item.name for item in starter.profiles if item.kind == MANAGEMENT}
    for name in supplied:
        if name not in MANAGEMENT_KEYS:
            raise CatalogError(f"{path}: неизвестный профиль управления {name!r}")
        if not isinstance(supplied[name], dict):
            raise CatalogError(f"{path}: [trade_management.profiles.{name}] должна быть таблицей")
    for item in starter.profiles:
        parameters = dict(item.parameters)
        if item.kind == MANAGEMENT and item.name in supplied:
            merged = {**parameters, "type": item.profile_type, **_atr_pair(item.name, dict(supplied[item.name]), path)}
            if item.name == "atr_trend":
                merged.setdefault("target_R", [1.0, 2.0])
                merged.setdefault("shares", [0.25, 0.25])
            parameters = check_management_profile(item.name, item.profile_type, merged, path)
        elif item.kind == FILTER and item.profile_type == "triple_screen" and signal_filter \
                and signal_filter.get("triple_screen") is not None:
            raw = signal_filter["triple_screen"]
            if not isinstance(raw, dict):
                raise CatalogError(f"{path}: [strategies.filter.triple_screen] должна быть таблицей")
            try:
                parameters = check_filter_profile(item.name, item.profile_type, raw, path)
            except CatalogError as exc:
                raise CatalogError(str(exc).replace(f"фильтр {item.name!r}", "[strategies.filter.triple_screen]")) \
                    from None
        result.append(replace(item, parameters={key: value for key, value in parameters.items() if key != "type"},
                              status=ACTIVE, revision=1))
    # Профиль управления, которого нет в наборе, но есть в robot.toml (имя = тип) — тоже переносится.
    for name, values in supplied.items():
        if name not in known:
            merged = {"type": name, **_atr_pair(name, dict(values), path)}
            parameters = check_management_profile(name, name, merged, path)
            result.insert(sum(item.kind == MANAGEMENT for item in result),
                          DocProfile(MANAGEMENT, name, name, {key: value for key, value in parameters.items()
                                                               if key != "type"}))
    return tuple(result)


def _instruments(data: Mapping[str, Any], starter: CatalogDocument, path: Path, default_timeframe: str,
                 timeframes: Sequence[str]) -> tuple[DocInstrument, ...]:
    strategies = data.get("strategies") or {}
    if not isinstance(strategies, dict):
        raise CatalogError(f"{path}: секция [strategies] должна быть таблицей")
    unknown = sorted(set(strategies) - {"share", "future", "filter"})
    if unknown:
        raise CatalogError(f"{path}: [strategies] незнакомый ключ {unknown[0]!r}; допустимые: filter, future, share")
    result: list[DocInstrument] = []
    expanded: dict[str, dict] = {}
    for kind in (SHARE, FUTURE):
        if kind not in strategies:
            result += [item for item in starter.instruments if item.instrument_type == kind]
            continue
        tables = strategies[kind]
        if not isinstance(tables, dict):
            raise CatalogError(f"{path}: [{kind}_strategies] ожидается таблица, получено {type(tables).__name__}")
        tables = validate_tables(tables, f"{kind}_strategies", path)
        expanded[kind] = expand_tables(tables, default_timeframe, timeframes)
        for key, table in tables.items():
            result.append(DocInstrument(kind, key, table.get("timeframe"), ACTIVE, tuple(
                DocBinding(item.id, str(item.strategy), item.timeframe, item.management, item.filter_profile,
                           int(item.priority), item.clusters) for item in expanded[kind][key])))
    validate_global_ids(*({item.key: [binding.assignment() for binding in item.bindings]
                           for item in result if item.instrument_type == kind} for kind in (SHARE, FUTURE)))
    return tuple(result)


def read_legacy(path: Path | str) -> dict:
    """Файл конфигурации целиком для разбора старых секций; ошибка синтаксиса — ``CatalogError``."""
    path = Path(path)
    try:
        with open(path, "rb") as source:
            return tomllib.load(source)
    except tomllib.TOMLDecodeError as exc:
        raise CatalogError(f"{path}: ошибка синтаксиса TOML: {exc}") from None


def legacy_document(path: Path | str, *, starter: CatalogDocument, default_timeframe: str,
                    timeframes: Sequence[str]) -> CatalogDocument:
    """Документ первого старта из старых секций ``robot.toml`` поверх стартового набора (правила 9.0.0)."""
    path = Path(path)
    data = read_legacy(path)
    instruments = _instruments(data, starter, path, default_timeframe, timeframes)
    profiles = _profiles(data, starter, path)
    return CatalogDocument(profiles, instruments)
