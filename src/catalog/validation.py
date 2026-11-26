"""Проверки привязок справочника — один модуль для загрузки конфигурации и будущего API правки
(refactor-binding-catalog, design.md решение 3).

Тексты ошибок перенесены дословно из ``config_loader``/``config``. Модуль не знает ``ConfigError``
(иначе цикл импорта с ``config_loader``): он бросает ``CatalogError``, а слой конфигурации
переводит её в ``ConfigError`` с тем же текстом.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.clusters.settings import check_mode
from src.decision.filters.triple_screen import tf_hierarchy
from src.strategies.contracts import DEFAULT_FILTER_PROFILE, Assignment

# Таблица тикера в [strategies.*]: явные инлайн-привязки с устойчивым ID.
STRATEGY_TABLE_KEYS = {"strategies", "timeframe"}
STRATEGY_ENTRY_KEYS = {"id", "name", "management", "filter", "tf", "priority", "clusters"}
# Стратегии, совместимые с профилем управления pattern_targets.
PATTERN_STRATEGIES = {"harmonic_abcd"}
# Ключи конфигурации с таблицами привязок по типам инструментов.
BINDING_SOURCES = ("share_strategies", "future_strategies")


class CatalogError(ValueError):
    """Недопустимая привязка или инструмент справочника; текст — для пользователя."""


def validate_entry(item: Any, ticker: str, path: Path | str) -> None:
    """Проверка одной явной привязки стратегии."""
    if isinstance(item, str):
        raise CatalogError(f"{path}: привязка стратегии для {ticker!r} должна быть инлайн-таблицей с id и management")
    if not isinstance(item, dict):
        raise CatalogError(
            f"{path}: элемент strategies для {ticker!r} должен быть инлайн-таблицей, получено {type(item).__name__}"
        )
    unknown = set(item) - STRATEGY_ENTRY_KEYS
    if unknown:
        raise CatalogError(
            f"{path}: привязка стратегии для {ticker!r}: незнакомые ключи "
            f"{sorted(unknown)}; допустимые: {sorted(STRATEGY_ENTRY_KEYS)}"
        )
    for required in ("id", "name", "management"):
        if not isinstance(item.get(required), str) or not item[required]:
            raise CatalogError(
                f"{path}: привязка стратегии для {ticker!r} требует непустой строковый ключ {required!r}"
            )
    if "priority" in item and (not isinstance(item["priority"], int) or isinstance(item["priority"], bool)):
        raise CatalogError(
            f"{path}: привязка стратегии для {ticker!r}: ключ 'priority' должен быть целым числом"
        )
    if "filter" in item and not isinstance(item["filter"], str):
        raise CatalogError(
            f"{path}: привязка стратегии для {ticker!r}: ключ 'filter' "
            f"должен быть строкой"
        )
    if "tf" in item and not isinstance(item["tf"], str):
        raise CatalogError(
            f"{path}: привязка стратегии для {ticker!r}: ключ 'tf' "
            f"должен быть строкой"
        )
    if "clusters" in item:
        try:
            check_mode(item["clusters"])
        except ValueError as exc:
            raise CatalogError(f"{path}: привязка {item['id']!r}: {exc}") from None


def validate_tables(value: dict, key: str, path: Path | str) -> dict[str, dict]:
    """Проверка словаря привязок и нормализация таблиц тикеров.

    Возвращает ``{тикер: {"strategies": [...], "timeframe": str | None}}``.
    Допустимость значений таймфрейма проверяет ``expand_tables`` по словарю
    TIMEFRAMES — здесь только форма.
    """
    unwrapped: dict[str, dict] = {}
    for ticker, table in value.items():
        if not isinstance(table, dict):
            raise CatalogError(
                f"{path}: [{key}] привязка для {ticker!r} должна быть таблицей "
                f"с ключом 'strategies'; плоский список более не поддерживается"
            )
        unknown = set(table) - STRATEGY_TABLE_KEYS
        if unknown:
            raise CatalogError(
                f"{path}: [{key}.{ticker}] незнакомые ключи {sorted(unknown)}; "
                f"допустимые: {sorted(STRATEGY_TABLE_KEYS)}"
            )
        strategies = table.get("strategies")
        if strategies is None:
            raise CatalogError(
                f"{path}: [{key}.{ticker}] отсутствует обязательный ключ 'strategies'"
            )
        if not isinstance(strategies, list):
            raise CatalogError(
                f"{path}: [{key}.{ticker}] strategies должен быть массивом"
            )
        timeframe = table.get("timeframe")
        if timeframe is not None and not isinstance(timeframe, str):
            raise CatalogError(
                f"{path}: [{key}.{ticker}] timeframe должен быть строкой"
            )
        for item in strategies:
            validate_entry(item, ticker, path)
        unwrapped[ticker] = {"strategies": strategies, "timeframe": timeframe}
    return unwrapped


def validate_ids_and_management(config: Mapping[str, Any], path: Path | str) -> None:
    """Глобальная уникальность ``id``; ``management`` — из известных профилей; ``pattern_targets`` —
    только со стратегиями паттернов. Проверка сводной конфигурации (все файлы слиты)."""
    assignment_ids: set[str] = set()
    assignments: list[dict[str, Any]] = []
    for source in BINDING_SOURCES:
        for table in config.get(source, {}).values():
            if not isinstance(table, dict) or not isinstance(table.get("strategies"), list):
                continue
            for assignment in table["strategies"]:
                if not isinstance(assignment, dict):
                    continue
                assignment_id = assignment["id"]
                if assignment_id in assignment_ids:
                    raise CatalogError(f"{path}: повторяющийся id привязки {assignment_id!r}")
                assignment_ids.add(assignment_id)
                assignments.append(assignment)

    profiles = config.get("trade_management_profiles")
    if profiles is not None:
        for assignment in assignments:
            management = assignment["management"]
            if management not in profiles:
                raise CatalogError(f"{path}: привязка {assignment['id']!r} ссылается на неизвестный management {management!r}")
            if profiles[management]["type"] == "pattern_targets" and assignment["name"] not in PATTERN_STRATEGIES:
                raise CatalogError(f"{path}: привязка {assignment['id']!r}: pattern_targets несовместим со стратегией {assignment['name']!r}")


def checked_timeframe(value: str, where: str, timeframes: Sequence[str]) -> str:
    """Таймфрейм привязки/тикера обязан быть из словаря TIMEFRAMES."""
    if value not in timeframes:
        raise CatalogError(
            f"robot.toml: недопустимый таймфрейм {value!r} ({where}); "
            f"допустимые: {', '.join(sorted(timeframes))}"
        )
    return value


def expand_tables(raw: Mapping[str, dict], default_timeframe: str,
                  timeframes: Sequence[str]) -> dict[str, list[Assignment]]:
    """Раскрытие явной записи привязок в ``Assignment``.

    Каскад таймфрейма: `tf` инлайн-записи → `timeframe` таблицы тикера →
    глобальный TIMEFRAME раздела робота.
    """
    result: dict[str, list[Assignment]] = {}
    assignment_ids: set[str] = set()
    for ticker, table in raw.items():
        ticker_tf = table.get("timeframe")
        if ticker_tf is not None:
            checked_timeframe(ticker_tf, f"timeframe тикера {ticker!r}", timeframes)
        assignments: list[Assignment] = []
        for item in table["strategies"]:
            if isinstance(item, str):
                raise CatalogError(f"robot.toml: привязка для {ticker!r} должна содержать id и management")
            assignment_id = item.get("id")
            management = item.get("management")
            if not isinstance(assignment_id, str) or not assignment_id:
                raise CatalogError(f"robot.toml: у привязки {item.get('name')!r} для {ticker!r} отсутствует непустой id")
            if assignment_id in assignment_ids:
                raise CatalogError(f"robot.toml: повторяющийся id привязки {assignment_id!r}")
            if not isinstance(management, str) or not management:
                raise CatalogError(f"robot.toml: у привязки {assignment_id!r} отсутствует management")
            assignment_ids.add(assignment_id)
            tf = item.get("tf") or ticker_tf or default_timeframe
            checked_timeframe(tf, f"tf привязки {item['name']!r} для {ticker!r}", timeframes)
            assignments.append(
                Assignment(
                    id=assignment_id,
                    strategy=item["name"],
                    management=management,
                    filter_profile=item.get("filter", DEFAULT_FILTER_PROFILE),
                    priority=item.get("priority", 0),
                    timeframe=tf,
                    clusters=item.get("clusters", "off"),
                )
            )
        result[ticker] = assignments
    return result


def validate_global_ids(*sources: Mapping[str, Sequence[Assignment]]) -> None:
    """``id`` привязки уникален среди всех типов инструментов."""
    assignment_ids = [
        assignment.id
        for source in sources
        for assignments in source.values()
        for assignment in assignments
    ]
    if len(assignment_ids) != len(set(assignment_ids)):
        raise CatalogError("robot.toml: id привязки должен быть глобально уникальным")


def validate_triple_screen_hierarchy(
    bindings: Mapping[str, Sequence[Any]],
    multiplier: int,
    ladder: Sequence[str],
    path: Path | str,
) -> None:
    """Проверка иерархии ТФ привязок с профилем `triple_screen` (дефолты Элдера).

    Для каждой привязки ``filter = "triple_screen"`` вычисляется ``tf_hierarchy``;
    при выходе шага множителя за пределы лестницы ``TIMEFRAMES`` — ``CatalogError``
    с указанием привязки.
    """
    for ticker, items in bindings.items():
        for item in items:
            if getattr(item, "filter_profile", None) != "triple_screen":
                continue
            try:
                tf_hierarchy(item.timeframe, multiplier, ladder)
            except ValueError as exc:
                raise CatalogError(
                    f"{path}: привязка {ticker!r} (стратегия {item.strategy}, "
                    f"таймфрейм {item.timeframe!r}) несовместима с профилем "
                    f"triple_screen: {exc}"
                ) from exc


def _check_binding_fields(binding, *, profiles: Mapping[str, Mapping[str, Any]] | None, timeframes: Sequence[str],
                          path: Path | str) -> None:
    """Правила привязки, общие для загрузки снимка и команд API: ТФ, кластеры, профиль управления."""
    if binding.timeframe not in timeframes:
        raise CatalogError(f"{path}: привязка {binding.id!r}: недопустимый таймфрейм {binding.timeframe!r}; "
                           f"допустимые: {', '.join(sorted(timeframes))}")
    try:
        check_mode(binding.clusters)
    except ValueError as exc:
        raise CatalogError(f"{path}: привязка {binding.id!r}: {exc}") from None
    if profiles is not None:
        if binding.management not in profiles:
            raise CatalogError(f"{path}: привязка {binding.id!r} ссылается на неизвестный management "
                               f"{binding.management!r}")
        if profiles[binding.management].get("type") == "pattern_targets" \
                and binding.strategy not in PATTERN_STRATEGIES:
            raise CatalogError(f"{path}: привязка {binding.id!r}: pattern_targets несовместим со стратегией "
                               f"{binding.strategy!r}")


def validate_catalog(catalog, *, profiles: Mapping[str, Mapping[str, Any]] | None, timeframes: Sequence[str],
                     triple_screen_multiplier: int, path: Path | str) -> None:
    """Проверка снимка справочника из базы (add-binding-catalog-store, design.md решение 4).

    Те же правила, что у конфигурации: ``id`` уникален, ``management`` — из известных профилей,
    ``pattern_targets`` — только с паттернами, ТФ — из словаря, режим кластеров, иерархия ``triple_screen``.
    Профили управления пока живут в ``robot.toml`` (К4): привязка не должна пережить пропажу своего профиля.
    """
    seen: set[str] = set()
    for item in catalog.instruments:
        if item.timeframe is not None:
            checked_timeframe(item.timeframe, f"timeframe инструмента {item.key!r}", timeframes)
        for binding in item.bindings:
            if binding.id in seen:
                raise CatalogError(f"{path}: повторяющийся id привязки {binding.id!r}")
            seen.add(binding.id)
            _check_binding_fields(binding, profiles=profiles, timeframes=timeframes, path=path)
    validate_triple_screen_hierarchy({item.key: item.bindings for item in catalog.instruments},
                                     triple_screen_multiplier, timeframes, path)


# --- правка справочника через API (add-binding-catalog-edit, design.md решение 3) -----
BINDING_ID = re.compile(r"[a-z0-9][a-z0-9_.-]{1,63}")
SHARE_KEY = re.compile(r"[A-Z0-9]{1,12}")
INSTRUMENT_KINDS = ("share", "future")


def check_binding_id(binding_id: Any) -> str:
    """``id`` привязки: строчные латинские буквы, цифры, ``-``, ``_``, ``.``; 2–64 знака."""
    if not isinstance(binding_id, str) or not BINDING_ID.fullmatch(binding_id):
        raise CatalogError(f"id привязки {binding_id!r}: строчные латинские буквы, цифры, «-», «_», «.»; "
                           "2–64 знака, первый — буква или цифра")
    return binding_id


def check_instrument(kind: Any, key: Any) -> str:
    """Тип и ключ инструмента; возвращает ключ в виде справочника (семейство — каноническим кодом)."""
    if kind not in INSTRUMENT_KINDS:
        raise CatalogError(f"тип инструмента {kind!r}: допустимые — share, future")
    if not isinstance(key, str) or not key.strip():
        raise CatalogError("ключ инструмента — непустая строка: тикер акции или код семейства фьючерса")
    key = key.strip()
    if kind == "share":
        if not SHARE_KEY.fullmatch(key.upper()):
            raise CatalogError(f"тикер акции {key!r}: латинские буквы и цифры, до 12 знаков")
        return key.upper()
    from src.instruments.futures import FAMILIES, family_key

    try:
        return family_key(key)
    except ValueError:
        raise CatalogError(f"семейство фьючерса {key!r} неизвестно; известные: {', '.join(sorted(FAMILIES))}") \
            from None


def strategy_names() -> frozenset[str]:
    """Стратегии реестра — те же, что принимает бот (``validate_assignments``)."""
    from src.strategies.registry import strategy_names as registered

    return frozenset(registered())


def filter_names() -> frozenset[str]:
    """Профили фильтра сигналов из реестра ``PROFILES``."""
    from src.decision.filters import profile_names

    return frozenset(profile_names())


def validate_binding(binding, *, profiles: Mapping[str, Mapping[str, Any]] | None, timeframes: Sequence[str],
                     triple_screen_multiplier: int, strategies: frozenset[str] | None = None,
                     filters: frozenset[str] | None = None, path: Path | str = "справочник") -> None:
    """Привязка целиком после команды API: те же правила, что у импорта и загрузки снимка, плюс известные
    стратегия и фильтр (их бот проверил бы только на старте контура)."""
    check_binding_id(binding.id)
    strategies = strategy_names() if strategies is None else strategies
    filters = filter_names() if filters is None else filters
    if str(binding.strategy) not in strategies:
        raise CatalogError(f"{path}: привязка {binding.id!r}: неизвестная стратегия {str(binding.strategy)!r}; "
                           f"доступны: {', '.join(sorted(strategies))}")
    if binding.filter_profile not in filters:
        raise CatalogError(f"{path}: привязка {binding.id!r}: неизвестный фильтр {binding.filter_profile!r}; "
                           f"доступны: {', '.join(sorted(filters))}")
    if not isinstance(binding.priority, int) or isinstance(binding.priority, bool):
        raise CatalogError(f"{path}: привязка {binding.id!r}: приоритет — целое число")
    _check_binding_fields(binding, profiles=profiles, timeframes=timeframes, path=path)
    validate_triple_screen_hierarchy({binding.id: [binding]}, triple_screen_multiplier, timeframes, path)
