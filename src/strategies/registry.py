from __future__ import annotations

import importlib
import pkgutil
from typing import TypeVar

from src.strategies.contracts import Assignment, Strategy
from src.strategies.base_strategy import StrategyConfig
from src.logging_setup import get_logger
from src.part_about import StrategyAbout, check_about

log = get_logger(__name__)

T = TypeVar("T", bound=Strategy)

_registry: dict[str, type[Strategy]] = {}
_packages_loaded = False


def register(cls: type[T]) -> type[T]:
    name = getattr(cls, "NAME", None)
    if not name:
        raise ValueError("У класса стратегии должен быть атрибут NAME")
    if name in _registry:
        raise ValueError(f"Стратегия '{name}' уже зарегистрирована")
    # Описание для людей обязательно (add-strategy-parts-api): без него робот не стартует.
    check_about(name, getattr(cls, "ABOUT", None), StrategyAbout)
    _registry[name] = cls  # type: ignore[assignment]
    return cls


def _discover_strategies() -> None:
    global _packages_loaded
    if _packages_loaded:
        return

    package = importlib.import_module("src.strategies")
    for importer, modname, ispkg in pkgutil.iter_modules(package.__path__):
        if modname.startswith("_") or modname in (
            "registry",
            "contracts",
            "base_strategy",
            "signals",
            "names",
            "parameters",
        ):
            continue
        importlib.import_module(f"src.strategies.{modname}")

    _packages_loaded = True


def get_strategy(name: str, config: StrategyConfig | None = None, parameters=None) -> Strategy:
    """Экземпляр стратегии; у стратегии со схемой параметров — с проверенными параметрами (по умолчанию —
    значения схемы), у стратегии без схемы ``parameters`` должны быть пусты (add-cluster-reversal-strategy)."""
    cls = _known(name)
    schema = getattr(cls, "PARAMETERS", None)
    if schema is None:
        if parameters:
            raise ValueError(f"У стратегии '{name}' нет параметров")
        return cls(config=config)
    return cls(config=config, parameters=schema.normalize(parameters))  # type: ignore[call-arg]


def strategy_parameters(name: str):
    """Схема параметров стратегии (``StrategyParameters``) или ``None`` — параметров нет."""
    return getattr(_known(name), "PARAMETERS", None)


def strategy_entry(name: str) -> str:
    """Способ входа стратегии из её ``ABOUT.entry``: ``limit`` или ``stop``."""
    return strategy_about(name).entry


def all_strategies() -> list[Strategy]:
    _discover_strategies()
    return [cls() for cls in _registry.values()]


def strategy_names() -> list[str]:
    _discover_strategies()
    return sorted(_registry)


def strategy_about(name: str) -> StrategyAbout:
    """Описание стратегии для людей (атрибут ``ABOUT`` её класса)."""
    return _known(name).ABOUT  # type: ignore[attr-defined]


def strategy_capabilities(name: str) -> frozenset[str]:
    """Возможности стратегии — только из её ``ABOUT.capabilities``."""
    return frozenset(strategy_about(name).capabilities)


def strategy_needs(name: str) -> frozenset[str]:
    """Потребности стратегии в данных сверх свечей — из её ``ABOUT.needs`` (add-cluster-bars-feed)."""
    return frozenset(strategy_about(name).needs)


def default_config(name: str) -> StrategyConfig | None:
    """Конфигурация стратегии по умолчанию — ``DEFAULT_CONFIG`` модуля её класса (индикаторы и окно)."""
    module = importlib.import_module(_known(name).__module__)
    config = getattr(module, "DEFAULT_CONFIG", None)
    return config if isinstance(config, StrategyConfig) else None


def strategy_window(name: str) -> int | None:
    """Окно подтверждения в свечах: ``ABOUT.window``, иначе ``strategy_window`` конфигурации; нет окна — ``None``."""
    window = strategy_about(name).window
    if window is None:
        config = default_config(name)
        window = config.strategy_window if config is not None else None
    return window or None


def _known(name: str) -> type[Strategy]:
    _discover_strategies()
    if name not in _registry:
        available = ", ".join(sorted(_registry)) or "нет зарегистрированных"
        raise ValueError(f"Неизвестная стратегия '{name}'. Доступны: {available}")
    return _registry[name]


def validate_assignments(
    assignments: dict[str, list[Assignment]], source: str | None = None
) -> None:
    _discover_strategies()
    unknown = sorted(
        {item.strategy for items in assignments.values() for item in items}
        - set(_registry)
    )
    if unknown:
        where = f" в словаре '{source}'" if source else ""
        raise ValueError(
            f"Неизвестные стратегии{where}: {', '.join(unknown)}. "
            f"Доступны: {', '.join(sorted(_registry))}"
        )
    # Ленивый импорт: пакет стратегий не тянет decision при загрузке модуля.
    from src.decision.filters import profile_names

    unknown_profiles = sorted(
        {item.filter_profile for items in assignments.values() for item in items}
        - set(profile_names())
    )
    if unknown_profiles:
        where = f" в словаре '{source}'" if source else ""
        raise ValueError(
            f"Неизвестные профили фильтрации{where}: {', '.join(unknown_profiles)}. "
            f"Доступны: {', '.join(profile_names())}"
        )
