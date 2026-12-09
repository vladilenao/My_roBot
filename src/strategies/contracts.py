from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING, Protocol

import pandas as pd

from src.part_about import StrategyAbout
from src.strategies.names import StrategyName

if TYPE_CHECKING:
    from src.strategies.evidence import SignalEvidence

DEFAULT_FILTER_PROFILE = "basic_levels"


@dataclass(frozen=True)
class Assignment:
    """Глобально идентифицируемая привязка входной стратегии к профилю управления."""

    id: str
    strategy: StrategyName
    management: str
    filter_profile: str = DEFAULT_FILTER_PROFILE
    priority: int = 0
    timeframe: str = field(kw_only=True)
    # Кластерный фильтр входа: off / shadow / enforce (src.clusters.settings).
    clusters: str = field(default="off", kw_only=True)


class SignalType(Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


@dataclass(frozen=True)
class Decision:
    """Неизменяемое входное событие стратегии, не план и не торговая команда."""

    signal_type: SignalType
    price: float
    bar_time: pd.Timestamp | None = None
    event_id: str | None = None
    available_at: pd.Timestamp | None = None
    timeframe: str | None = None
    strategy_name: str | None = None
    indicator_values: dict[str, float] | None = None
    idea_references: dict[str, float | str] | None = None
    # Доказательство сигнала (add-decision-trace-api): правило, окно, условия и их свечи; у HOLD — None.
    evidence: SignalEvidence | None = None


class Strategy(Protocol):
    NAME: str
    STRATEGY_WINDOW: int
    # Описание для людей (add-strategy-parts-api); register() без него отказывает.
    ABOUT: StrategyAbout

    def compute(self, df: pd.DataFrame) -> pd.DataFrame: ...

    def decide(self, ta: pd.DataFrame, timeframe: str | None = None) -> Decision: ...

    def required_history(self) -> int: ...
