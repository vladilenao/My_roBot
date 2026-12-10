"""Проверки справочника — один модуль для команд API, загрузки файла выгрузки, стартового набора,
переноса старых секций ``robot.toml`` и загрузки снимка из базы (refactor-binding-catalog, К0–К5).

Тексты ошибок старых секций — прежние тексты ``ConfigError`` (перенесены дословно из ``config_loader``).
Ошибка — ``CatalogError``.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from src.clusters.settings import check_mode
from src.decision.filters import FILTER_TYPES as _FILTER_CLASSES
from src.decision.filters import filter_refusal
from src.strategies.contracts import DEFAULT_FILTER_PROFILE, Assignment
from src.trade_management.profiles.cluster_exits import PARAMETERS as _CLUSTER_EXITS_PARAMETERS

# Таблица тикера в [strategies.*]: явные инлайн-привязки с устойчивым ID.
STRATEGY_TABLE_KEYS = {"strategies", "timeframe"}
STRATEGY_ENTRY_KEYS = {"id", "name", "management", "filter", "tf", "priority", "clusters"}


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
    multiplier: int | Mapping[str, int],
    ladder: Sequence[str],
    path: Path | str,
) -> None:
    """Проверка иерархии ТФ привязок с профилем `triple_screen` (дефолты Элдера).

    Для каждой привязки ``filter = "triple_screen"`` вычисляется ``tf_hierarchy``;
    при выходе шага множителя за пределы лестницы ``TIMEFRAMES`` — ``CatalogError``
    с указанием привязки. ``multiplier`` — число (фильтр ``triple_screen`` конфигурации) или
    имя фильтра типа ``triple_screen`` → множитель (фильтры справочника, add-binding-catalog-profiles).
    """
    multipliers = multiplier if isinstance(multiplier, Mapping) else {"triple_screen": multiplier}
    for ticker, items in bindings.items():
        for item in items:
            step = multipliers.get(getattr(item, "filter_profile", None))
            if step is None:
                continue
            # Правило «фильтр ↔ ТФ» — одна функция с API конструктора (add-strategy-parts-api).
            reason = filter_refusal("triple_screen", {"multiplier": step}, item.timeframe, ladder)
            if reason:
                raise CatalogError(f"{path}: привязка {getattr(item, 'id', None) or ticker!r}: {reason}")


def _check_binding_fields(binding, *, profiles: Mapping[str, Mapping[str, Any]] | None, timeframes: Sequence[str],
                          path: Path | str, filters: Mapping[str, Any] | None = None,
                          strategy_profiles: Mapping[str, str] | None = None,
                          cluster_timeframes: Sequence[str] | None = None) -> None:
    """Правила привязки, общие для загрузки снимка и команд API: ТФ, кластеры, профиль управления, профиль
    стратегии и правила стратегии кластерных баров (add-cluster-reversal-strategy)."""
    if binding.timeframe not in timeframes:
        raise CatalogError(f"{path}: привязка {binding.id!r}: недопустимый таймфрейм {binding.timeframe!r}; "
                           f"допустимые: {', '.join(sorted(timeframes))}")
    try:
        check_mode(binding.clusters)
    except ValueError as exc:
        raise CatalogError(f"{path}: привязка {binding.id!r}: {exc}") from None
    reason = strategy_binding_refusal(binding, strategy_profiles=strategy_profiles,
                                      cluster_timeframes=cluster_timeframes)
    if reason:
        raise CatalogError(f"{path}: привязка {binding.id!r}: {reason}")
    if profiles is not None:
        if binding.management not in profiles:
            raise CatalogError(f"{path}: привязка {binding.id!r} ссылается на неизвестный management "
                               f"{binding.management!r}")
        # Правило «выход ↔ стратегия» — одна функция с API конструктора (add-strategy-parts-api).
        reason = _exit_refusal(profiles[binding.management].get("type"), binding.strategy)
        if reason:
            raise CatalogError(f"{path}: привязка {binding.id!r}: {reason}")
    if filters is not None and binding.filter_profile not in filters:
        raise CatalogError(f"{path}: привязка {binding.id!r}: неизвестный фильтр {binding.filter_profile!r}; "
                           f"доступны: {', '.join(sorted(filters))}")


CLUSTERS_IN_STRATEGY = "кластеры уже учтены стратегией — фильтр clusters-v1 выключается"


def _strategy_schema(strategy: Any):
    """Схема параметров известной стратегии; неизвестная — ``(False, None)``."""
    from src.strategies.registry import strategy_names as registered
    from src.strategies.registry import strategy_parameters

    if str(strategy) not in registered():
        return False, None
    return True, strategy_parameters(str(strategy))


def default_cluster_timeframes() -> tuple[str, ...]:
    from src.config import CLUSTER_BARS_SETTINGS

    return tuple(CLUSTER_BARS_SETTINGS.timeframes)


def strategy_binding_refusal(binding, *, strategy_profiles: Mapping[str, str] | None = None,
                             cluster_timeframes: Sequence[str] | None = None) -> str | None:
    """Причина отказа привязки по её стратегии (add-cluster-reversal-strategy): профиль параметров, ТФ кластерных
    баров и кластерный фильтр. ``strategy_profiles`` — активные профили вида ``strategy``: имя → тип; ``None`` —
    наличие профиля не проверяется (его проверяет хранилище в транзакции)."""
    known, schema = _strategy_schema(binding.strategy)
    if not known:
        return None
    name = getattr(binding, "strategy_profile", None)
    if schema is None and name is not None:
        return f"у стратегии {binding.strategy} нет параметров — профиль стратегии не указывается"
    if schema is not None:
        if name is None:
            return f"стратегии {binding.strategy} нужен профиль параметров (strategy_profile)"
        if strategy_profiles is not None:
            if name not in strategy_profiles:
                return f"профиля стратегии {name!r} нет среди активных"
            if strategy_profiles[name] != str(binding.strategy):
                return (f"профиль стратегии {name} — для {strategy_profiles[name]}, а привязка на "
                        f"{binding.strategy}")
    from src.strategies.registry import strategy_needs

    if "cluster_bars" in strategy_needs(str(binding.strategy)):
        allowed = tuple(default_cluster_timeframes() if cluster_timeframes is None else cluster_timeframes)
        if binding.timeframe not in allowed:
            return f"ClusterSource не строит кластерные бары {binding.timeframe} (строит: {', '.join(allowed)})"
        if binding.clusters != "off":
            return CLUSTERS_IN_STRATEGY
    return None


def _exit_refusal(profile_type: Any, strategy: Any) -> str | None:
    """Причина несовместимости типа профиля управления со стратегией; неизвестное — забота других проверок."""
    from src.part_about import capability_titles
    from src.strategies.registry import strategy_names as registered
    from src.trade_management.profiles.registry import exit_refusal, get_profile_definition, profile_names

    if profile_type not in profile_names():
        return None
    if str(strategy) in registered():
        return exit_refusal(profile_type, str(strategy))
    definition = get_profile_definition(profile_type)
    if not definition.required_strategy_capabilities:
        return None
    return (f"Выходу «{definition.about.title}» нужны {capability_titles(definition.required_strategy_capabilities)}, "
            f"а стратегия {str(strategy)!r} неизвестна.")


def validate_catalog(catalog, *, timeframes: Sequence[str], path: Path | str,
                     profiles: Mapping[str, Mapping[str, Any]] | None = None,
                     triple_screen_multiplier: int | Mapping[str, int] | None = None) -> None:
    """Проверка снимка справочника из базы (add-binding-catalog-store, design.md решение 4).

    Те же правила, что у конфигурации: ``id`` уникален, ``management`` — из профилей, ``pattern_targets`` —
    только с паттернами, ТФ — из словаря, режим кластеров, иерархия ``triple_screen``. Профили и фильтры —
    активные профили самого снимка (add-binding-catalog-profiles): привязка не переживает архив своего профиля.
    ``profiles``/``triple_screen_multiplier`` — подменить профили снимка (тесты).
    """
    profiles = catalog.management_profiles() if profiles is None else profiles
    filters = catalog.filter_profiles() if triple_screen_multiplier is None else None
    strategy_profiles = {name: item[0] for name, item in catalog.strategy_profiles().items()}
    multiplier = catalog.multipliers() if triple_screen_multiplier is None else triple_screen_multiplier
    seen: set[str] = set()
    for item in catalog.instruments:
        if item.timeframe is not None:
            checked_timeframe(item.timeframe, f"timeframe инструмента {item.key!r}", timeframes)
        for binding in item.bindings:
            if binding.id in seen:
                raise CatalogError(f"{path}: повторяющийся id привязки {binding.id!r}")
            seen.add(binding.id)
            _check_binding_fields(binding, profiles=profiles, timeframes=timeframes, path=path, filters=filters,
                                  strategy_profiles=strategy_profiles)
    validate_triple_screen_hierarchy({item.key: item.bindings for item in catalog.instruments},
                                     multiplier, timeframes, path)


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
                     triple_screen_multiplier: int | Mapping[str, int], strategies: frozenset[str] | None = None,
                     filters=None, path: Path | str = "справочник",
                     strategy_profiles: Mapping[str, str] | None = None) -> None:
    """Привязка целиком после команды API: те же правила, что у импорта и загрузки снимка, плюс известные
    стратегия и фильтр (их бот проверил бы только на старте контура). ``filters`` — имена фильтров справочника;
    ``None`` — реестр фильтров."""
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
    _check_binding_fields(binding, profiles=profiles, timeframes=timeframes, path=path,
                          strategy_profiles=strategy_profiles)
    validate_triple_screen_hierarchy({binding.id: [binding]}, triple_screen_multiplier, timeframes, path)


# --- профили управления и фильтры (add-binding-catalog-profiles, design.md решения 1, 5) ----------
# Перенесено из ``config_loader`` (бывшие ``_validate_profile_parameters``, ``_validate_shares``,
# ``_validate_stop_geometry``): одни правила для конфигурации, импорта и команд API.
MANAGEMENT, FILTER, STRATEGY = "management", "filter", "strategy"
PROFILE_KINDS = (MANAGEMENT, FILTER, STRATEGY)
STOP_GEOMETRY_KEYS = frozenset({"min_stop_atr", "min_stop_ticks", "stop_beyond_bar", "max_stop_atr"})
MANAGEMENT_KEYS = {
    "levels_rr": {"type", "buffer_ticks", "target_R", "shares", "max_adds", "add_fraction", "min_be_r"}
    | STOP_GEOMETRY_KEYS,
    "atr_trend": {"type", "atr_period", "initial_k", "trail_k", "target_R", "shares", "max_adds", "add_fraction",
                  "advance_R"} | STOP_GEOMETRY_KEYS,
    "ma_cloud": {"type", "ma_fast_period", "ma_slow_period", "buffer_ticks", "max_adds", "add_fraction"}
    | STOP_GEOMETRY_KEYS,
    "pattern_targets": {"type", "buffer_ticks", "fractions_to_D", "shares", "max_adds", "add_fraction", "min_be_r"}
    | STOP_GEOMETRY_KEYS,
    # Профиль со схемой параметров (add-cluster-exits-profile): ключи и проверки — схема класса профиля.
    "cluster_exits": {"type"} | set(_CLUSTER_EXITS_PARAMETERS.names()),
}
MANAGEMENT_TYPES = tuple(MANAGEMENT_KEYS)
# Типы фильтра — из реестра типов ``src.decision.filters`` (add-strategy-parts-api).
FILTER_TYPES = tuple(_FILTER_CLASSES)
PROFILE_TYPES = {MANAGEMENT: MANAGEMENT_TYPES, FILTER: FILTER_TYPES}
PROFILE_NAME = BINDING_ID


def _finite(value: Any, key: str, path: Path | str, *, positive: bool = False, non_negative: bool = False) -> None:
    from math import isfinite

    if isinstance(value, bool) or not isinstance(value, (int, float)) or not isfinite(value):
        raise CatalogError(f"{path}: {key} должен быть конечным числом")
    if positive and value <= 0:
        raise CatalogError(f"{path}: {key} должен быть > 0")
    if non_negative and value < 0:
        raise CatalogError(f"{path}: {key} должен быть >= 0")


def _shares(value: Any, key: str, path: Path | str, count: int | None = None) -> None:
    from decimal import Decimal

    if not isinstance(value, list) or not value or (count is not None and len(value) != count):
        raise CatalogError(f"{path}: {key} должен быть непустым списком корректной длины")
    for share in value:
        _finite(share, key, path, positive=True)
        if share > 1:
            raise CatalogError(f"{path}: {key} должен содержать доли в (0, 1]")
    if sum((Decimal(str(item)) for item in value), Decimal(0)) > 1:
        raise CatalogError(f"{path}: {key} не должен давать сумму больше 1")


def check_profile_name(name: Any, kind: str = MANAGEMENT) -> str:
    """Имя профиля: как ``id`` привязки — строчные латинские буквы, цифры, ``-``, ``_``, ``.``; 2–64 знака."""
    title = {MANAGEMENT: "профиля управления", FILTER: "фильтра", STRATEGY: "профиля стратегии"}.get(kind, "профиля")
    if not isinstance(name, str) or not PROFILE_NAME.fullmatch(name):
        raise CatalogError(f"Имя {title} {name!r}: строчные латинские буквы, цифры, «-», «_», «.»; 2–64 знака, "
                           "первый — буква или цифра")
    return name


def check_management_profile(name: str, profile_type: str, value: dict[str, Any], path: Path | str) -> dict:
    """Параметры профиля управления типа ``profile_type``; нормализует (``min_be_r`` по умолчанию) и возвращает.

    В конфигурации имя профиля равно типу; в справочнике имя свободное (``levels_rr_wide`` типа ``levels_rr``).
    """
    from decimal import Decimal

    allowed = MANAGEMENT_KEYS.get(profile_type)
    if allowed is None:
        raise CatalogError(f"{path}: неизвестный профиль управления {profile_type!r}")
    where = f"[trade_management.profiles.{name}]"
    unknown = set(value) - allowed
    if unknown:
        raise CatalogError(f"{path}: {where} незнакомые ключи {sorted(unknown)}")
    if value.get("type") != profile_type:
        raise CatalogError(f"{path}: {where} ключ 'type' должен быть {profile_type!r}")
    schema = _management_schema(profile_type)
    if schema is not None:
        try:
            normalized = schema.normalize({key: item for key, item in value.items() if key != "type"})
        except ValueError as exc:
            raise CatalogError(f"{path}: {where} {exc}") from None
        return {"type": profile_type, **normalized}
    for key in ("buffer_ticks", "max_adds", "atr_period", "ma_fast_period", "ma_slow_period"):
        if key in value and (isinstance(value[key], bool) or not isinstance(value[key], int)
                             or value[key] < (1 if key.endswith("period") else 0)):
            raise CatalogError(f"{path}: {where} {key} должен быть корректным целым числом")
    for key in ("initial_k", "trail_k", "tp1_R", "add_fraction", "advance_R", "tp1_share"):
        if key in value:
            _finite(value[key], f"{where} {key}", path, positive=True)
            if (key.endswith("share") or key == "add_fraction") and value[key] > 1:
                raise CatalogError(f"{path}: {where} {key} должен быть в (0, 1]")
    if profile_type in {"levels_rr", "pattern_targets"}:
        value.setdefault("min_be_r", 1.5)
        _finite(value["min_be_r"], f"{where} min_be_r", path, non_negative=True)
    if profile_type in {"levels_rr", "atr_trend"}:
        targets = value.get("target_R")
        if not isinstance(targets, list) or not targets:
            raise CatalogError(f"{path}: {where} target_R должен быть непустым списком")
        for target in targets:
            _finite(target, f"{where} target_R", path, positive=True)
        if any(right <= left for left, right in zip(targets, targets[1:])):
            raise CatalogError(f"{path}: {where} target_R должен возрастать")
        _shares(value.get("shares"), f"{where} shares", path, len(targets))
        if profile_type == "atr_trend" and sum((Decimal(str(x)) for x in value["shares"]), Decimal(0)) >= 1:
            raise CatalogError(f"{path}: {where} shares должна оставлять остаток под трейлинг (сумма < 1)")
    if profile_type == "pattern_targets":
        fractions = value.get("fractions_to_D")
        if not isinstance(fractions, list) or len(fractions) != 2:
            raise CatalogError(f"{path}: {where} fractions_to_D должен содержать две доли")
        for fraction in fractions:
            _finite(fraction, f"{where} fractions_to_D", path, positive=True)
            if fraction > 1:
                raise CatalogError(f"{path}: {where} fractions_to_D должен быть в (0, 1]")
        if fractions[0] >= fractions[1]:
            raise CatalogError(f"{path}: {where} fractions_to_D должен возрастать")
        _shares(value.get("shares"), f"{where} shares", path, 2)
    if profile_type == "atr_trend" and "atr_period" not in value:
        raise CatalogError(f"{path}: {where} atr_period задаёт необходимый прогрев")
    if profile_type == "ma_cloud":
        fast, slow = value.get("ma_fast_period"), value.get("ma_slow_period")
        if fast is None or slow is None or fast >= slow:
            raise CatalogError(f"{path}: {where} требует ma_fast_period < ma_slow_period для прогрева")
    _stop_geometry(where, value, path)
    return value


def _management_schema(profile_type: str):
    """Схема параметров типа профиля управления или ``None`` (прежние типы проверяются правилами выше)."""
    from src.trade_management.profiles.registry import get_profile_definition

    return get_profile_definition(profile_type).parameters


def _stop_geometry(where: str, value: dict[str, Any], path: Path | str) -> None:
    """Общие границы стоп-геометрии: неотрицательные числа, целые тики, согласованный потолок."""
    for key in ("min_stop_atr", "stop_beyond_bar", "max_stop_atr"):
        if key in value:
            _finite(value[key], f"{where} {key}", path, non_negative=True)
    if "min_stop_ticks" in value:
        ticks = value["min_stop_ticks"]
        if isinstance(ticks, bool) or not isinstance(ticks, int) or ticks < 0:
            raise CatalogError(f"{path}: {where} min_stop_ticks должен быть целым числом >= 0")
    min_stop_atr, max_stop_atr = value.get("min_stop_atr"), value.get("max_stop_atr")
    if max_stop_atr is not None and min_stop_atr is not None and max_stop_atr < min_stop_atr:
        raise CatalogError(f"{path}: {where} max_stop_atr ({max_stop_atr}) не может быть меньше "
                           f"min_stop_atr ({min_stop_atr})")


def check_filter_profile(name: str, profile_type: str, value: Mapping[str, Any], path: Path | str = "справочник"
                         ) -> dict:
    """Параметры фильтра: ``raw``/``basic_levels`` — без параметров; ``triple_screen`` — ``TripleScreenParams``
    (все поля, включая дефолты)."""
    from dataclasses import asdict

    from src.decision.filters.triple_screen import TripleScreenParams

    if profile_type not in FILTER_TYPES:
        raise CatalogError(f"{path}: фильтр {name!r}: неизвестный тип {profile_type!r}; доступны: "
                           f"{', '.join(FILTER_TYPES)}")
    if profile_type != "triple_screen":
        if value:
            raise CatalogError(f"{path}: фильтр {name!r} типа {profile_type} без параметров, получены "
                               f"{sorted(value)}")
        return {}
    non_int = sorted(key for key, item in value.items() if isinstance(item, bool) or not isinstance(item, int))
    if non_int:
        raise CatalogError(f"{path}: фильтр {name!r}: ключи {non_int} должны быть целыми числами")
    try:
        return asdict(TripleScreenParams.from_config(dict(value)))
    except ValueError as exc:
        raise CatalogError(f"{path}: фильтр {name!r}: {exc}") from None


def check_profile(kind: str, name: str, profile_type: str, parameters: Mapping[str, Any],
                  path: Path | str = "справочник") -> dict:
    """Профиль справочника целиком: вид, имя, тип, параметры; возвращает нормализованные параметры."""
    if kind not in PROFILE_KINDS:
        raise CatalogError(f"вид профиля {kind!r}: допустимые — {', '.join(PROFILE_KINDS)}")
    check_profile_name(name, kind)
    if not isinstance(parameters, Mapping):
        raise CatalogError("parameters — объект")
    if kind == MANAGEMENT:
        if profile_type not in MANAGEMENT_TYPES:
            raise CatalogError(f"{path}: профиль {name!r}: неизвестный тип управления {profile_type!r}; доступны: "
                               f"{', '.join(MANAGEMENT_TYPES)}")
        return check_management_profile(name, profile_type, {**dict(parameters), "type": profile_type}, path)
    if kind == STRATEGY:
        return check_strategy_profile(name, profile_type, parameters, path)
    return check_filter_profile(name, profile_type, parameters, path)


def strategy_profile_types() -> tuple[str, ...]:
    """Стратегии со схемой параметров — допустимые типы профиля вида ``strategy``."""
    from src.strategies.registry import strategy_names as registered
    from src.strategies.registry import strategy_parameters

    return tuple(name for name in registered() if strategy_parameters(name) is not None)


def check_strategy_profile(name: str, profile_type: str, value: Mapping[str, Any], path: Path | str = "справочник"
                           ) -> dict:
    """Параметры профиля стратегии по схеме стратегии (add-cluster-reversal-strategy): полный набор значений."""
    from src.strategies.registry import strategy_parameters

    types = strategy_profile_types()
    if profile_type not in types:
        raise CatalogError(f"{path}: профиль стратегии {name!r}: тип {profile_type!r} — не стратегия с параметрами; "
                           f"доступны: {', '.join(types) or 'нет'}")
    try:
        return strategy_parameters(profile_type).normalize(dict(value))
    except ValueError as exc:
        raise CatalogError(f"{path}: профиль стратегии {name!r}: {exc}") from None
