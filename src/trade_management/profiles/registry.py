"""Known trade-management profiles, their descriptions and strategy requirements.

Реестр строится из классов профилей (add-strategy-parts-api): имя, описание для людей (``ABOUT``) и требования
к стратегии (``REQUIRED_STRATEGY_CAPABILITIES``) берутся из класса, второй ручной записи нет.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Iterable, Mapping

from src.part_about import PartAbout, capability_titles, check_about
from src.trade_management.profiles.atr_trend import AtrTrendProfile
from src.trade_management.profiles.cluster_exits import ClusterExitsProfile
from src.trade_management.profiles.levels_rr import LevelsRrProfile
from src.trade_management.profiles.ma_cloud import MaCloudProfile
from src.trade_management.profiles.pattern_targets import PatternTargetsProfile


@dataclass(frozen=True)
class ProfileDefinition:
    """A profile name, its description and the strategy capabilities it requires."""

    name: str
    required_strategy_capabilities: frozenset[str] = frozenset()
    about: PartAbout | None = None
    # Потребности кадра сопровождения и схема параметров (add-cluster-exits-profile); без схемы — ``None``.
    needs: frozenset[str] = frozenset()
    parameters: object | None = None


def _definition(cls) -> ProfileDefinition:
    check_about(cls.NAME, getattr(cls, "ABOUT", None), PartAbout)
    return ProfileDefinition(cls.NAME, frozenset(cls.REQUIRED_STRATEGY_CAPABILITIES), cls.ABOUT,
                             frozenset(getattr(cls, "NEEDS", ())), getattr(cls, "PARAMETERS", None))


_PROFILES: Mapping[str, ProfileDefinition] = MappingProxyType(
    {cls.NAME: _definition(cls)
     for cls in (LevelsRrProfile, AtrTrendProfile, MaCloudProfile, PatternTargetsProfile, ClusterExitsProfile)}
)


def profile_names() -> tuple[str, ...]:
    """Return the stable, sorted set of profile names accepted by configuration."""
    return tuple(sorted(_PROFILES))


def get_profile_definition(name: str) -> ProfileDefinition:
    """Return a known profile declaration or fail before any trading work."""
    try:
        return _PROFILES[name]
    except KeyError as exc:
        raise ValueError(
            f"Unknown trade-management profile {name!r}. "
            f"Available: {', '.join(profile_names())}"
        ) from exc


def exit_refusal(profile_name: str, strategy: str) -> str | None:
    """Правило «выход ↔ стратегия»: ``None`` или причина одной фразой (add-strategy-parts-api).

    Возможности стратегии — из её ``ABOUT.capabilities`` (реестр стратегий).
    """
    from src.strategies.registry import strategy_about

    definition = get_profile_definition(profile_name)
    about = strategy_about(strategy)
    missing = definition.required_strategy_capabilities - frozenset(about.capabilities)
    if not missing:
        return None
    return (f"Выходу «{definition.about.title}» нужны {capability_titles(missing)}, "
            f"а стратегия «{about.title}» их не даёт.")


def validate_strategy_compatibility(
    profile_name: str, strategy_capabilities: Iterable[str]
) -> ProfileDefinition:
    """Validate that a strategy can supply all data required by a profile."""
    definition = get_profile_definition(profile_name)
    available = frozenset(strategy_capabilities)
    missing = definition.required_strategy_capabilities - available
    if missing:
        raise ValueError(
            f"Profile {profile_name!r} requires strategy capabilities: "
            f"{', '.join(sorted(missing))}"
        )
    return definition
