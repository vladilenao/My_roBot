"""Справочник составных частей привязки и варианты конструктора (add-strategy-parts-api).

Описания — из ``ABOUT`` самих частей (стратегий входа, фильтров, профилей выхода) и ``CLUSTER_MODES_ABOUT``;
индикаторы — из конфигурации стратегии по умолчанию. Доступность вариантов — те же функции правил, что у
проверки справочника: ``exit_refusal`` (выход ↔ стратегия) и ``filter_refusal`` (фильтр ↔ ТФ). Модуль без HTTP:
ответ собирает ``src.bot.catalog_view``.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Sequence

from src.clusters.settings import CLUSTER_MODES_ABOUT, MODES
from src.decision.filters import FILTER_TYPES, filter_about, filter_defaults, filter_refusal
from src.part_about import STRATEGY_CAPABILITIES, STRATEGY_NEEDS, STYLES


def _capabilities(names: Iterable[str]) -> list[dict]:
    chosen = set(names)
    return [{"name": name, "title": title} for name, title in STRATEGY_CAPABILITIES.items() if name in chosen]


def _choice(available_reason: str | None) -> dict:
    return {"available": available_reason is None, "reason": available_reason}


def strategy_entry(name: str) -> dict:
    """Стратегия входа для витрины: описание, индикаторы, окно, возможности и выходы с доступностью."""
    from src.strategies.registry import default_config, strategy_about, strategy_parameters, strategy_window
    from src.trade_management.profiles.registry import exit_refusal, profile_names

    about = strategy_about(name)
    config = default_config(name)
    indicators = [] if config is None else [
        {"key": item.chart.key, "title": item.chart.title, "params": dict(item.chart.params)}
        for item in config.indicators]
    return {"name": name, "title": about.title, "style": about.style, "summary": about.summary,
            "details": about.details, "window": strategy_window(name), "indicators": indicators,
            "capabilities": _capabilities(about.capabilities),
            "entry": about.entry,
            "needs": [{"name": need, "title": title} for need, title in STRATEGY_NEEDS.items() if need in about.needs],
            "parameters": [] if strategy_parameters(name) is None else strategy_parameters(name).payload(),
            "exits": [{"type": exit_type, **_choice(exit_refusal(exit_type, name))} for exit_type in profile_names()]}


def exit_entry(exit_type: str) -> dict:
    from src.trade_management.profiles.registry import get_profile_definition

    definition = get_profile_definition(exit_type)
    return {"type": exit_type, "title": definition.about.title, "summary": definition.about.summary,
            "requires": _capabilities(definition.required_strategy_capabilities),
            # Потребности и схема параметров профиля выхода (add-cluster-exits-profile, API 2.29.0).
            "needs": [{"name": need, "title": title} for need, title in STRATEGY_NEEDS.items()
                      if need in definition.needs],
            "parameters": [] if definition.parameters is None else definition.parameters.payload()}


def parts_reference() -> dict:
    """Справочник частей для витрины и справки: меняется только с версией робота."""
    from src.strategies.registry import strategy_names
    from src.trade_management.profiles.registry import profile_names

    return {
        "styles": [{"name": name, "title": title} for name, title in STYLES.items()],
        "strategies": [strategy_entry(name) for name in strategy_names()],
        "filters": [{"type": kind, "title": filter_about(kind).title, "summary": filter_about(kind).summary,
                     "requires": filter_about(kind).requires, "defaults": filter_defaults(kind)}
                    for kind in FILTER_TYPES],
        "clusters": [{"mode": mode, "title": CLUSTER_MODES_ABOUT[mode].title,
                      "summary": CLUSTER_MODES_ABOUT[mode].summary} for mode in MODES],
        "exits": [exit_entry(exit_type) for exit_type in profile_names()],
    }


@dataclass(frozen=True)
class Choice:
    """Выбор конструктора: заданные шаги; ``None`` — шаг ещё не выбран."""

    strategy: str | None = None
    timeframe: str | None = None
    instrument: tuple[str, str] | None = None
    filter: str | None = None
    management: str | None = None
    clusters: str | None = None

    def complete(self) -> bool:
        return all(getattr(self, key) is not None
                   for key in ("strategy", "timeframe", "instrument", "filter", "management", "clusters"))


def part_options(choice: Choice, *, profiles: Sequence, bindings: Sequence, timeframes: Sequence[str]) -> dict:
    """Варианты шагов конструктора с доступностью по правилам робота.

    ``profiles`` — профили справочника (``StoredProfile``), ``bindings`` — привязки (``StoredBinding``). Значения
    ``choice`` уже проверены (известны). ``duplicates`` — привязки (``StoredBinding``) с тем же составом.
    """
    from src.catalog.validation import CLUSTERS_IN_STRATEGY, FILTER, MANAGEMENT, STRATEGY
    from src.strategies.registry import strategy_needs
    from src.trade_management.profiles.registry import exit_refusal, get_profile_definition

    active = [item for item in profiles if item.status == "active"]
    filters = [item for item in active if item.kind == FILTER]
    managements = [item for item in active if item.kind == MANAGEMENT]
    strategy_profiles = [item for item in active if item.kind == STRATEGY]
    cluster_strategy = choice.strategy is not None and "cluster_bars" in strategy_needs(choice.strategy)

    def cluster_reason(mode: str) -> str | None:
        return CLUSTERS_IN_STRATEGY if cluster_strategy and mode != "off" else None

    def strategy_profile_reason(item) -> str | None:
        if choice.strategy is None or item.profile_type == choice.strategy:
            return None
        return f"Профиль для стратегии {item.profile_type}."
    chosen_filter = next((item for item in filters if item.name == choice.filter), None)

    def tf_reason(timeframe: str) -> str | None:
        if chosen_filter is None:
            return None
        return filter_refusal(chosen_filter.profile_type, chosen_filter.parameters, timeframe, timeframes)

    def filter_reason(item) -> str | None:
        if choice.timeframe is None:
            return None
        return filter_refusal(item.profile_type, item.parameters, choice.timeframe, timeframes)

    def exit_reason(item) -> str | None:
        return None if choice.strategy is None else exit_refusal(item.profile_type, choice.strategy)

    duplicates = []
    if choice.complete():
        kind, key = choice.instrument
        duplicates = [item for item in bindings
                      if item.status != "archived" and (item.instrument_type, item.instrument_key) == (kind, key)
                      and (item.strategy, item.timeframe, item.filter_profile, item.management, item.clusters)
                      == (choice.strategy, choice.timeframe, choice.filter, choice.management, choice.clusters)]
    return {
        "timeframes": [{"timeframe": timeframe, **_choice(tf_reason(timeframe))} for timeframe in timeframes],
        "filters": [{"name": item.name, "type": item.profile_type, "title": filter_about(item.profile_type).title,
                     **_choice(filter_reason(item))} for item in filters],
        "clusters": [{"mode": mode, "title": CLUSTER_MODES_ABOUT[mode].title, **_choice(cluster_reason(mode))}
                     for mode in MODES],
        "strategy_profiles": [{"name": item.name, "type": item.profile_type, **_choice(strategy_profile_reason(item))}
                              for item in strategy_profiles],
        "management": [{"name": item.name, "type": item.profile_type,
                        "title": get_profile_definition(item.profile_type).about.title,
                        **_choice(exit_reason(item))} for item in managements],
        "duplicates": duplicates,
    }
