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
    # Профиль параметров стратегии (add-cluster-reversal-strategy): имя профиля вида ``strategy`` справочника;
    # ``None`` — у стратегии нет схемы параметров.
    strategy_profile: str | None = field(default=None, kw_only=True)


class SignalType(Enum):
    BUY = "BUY"
    SELL = "SELL"
    HOLD = "HOLD"


ENTRY_STOP = "stop"


@dataclass(frozen=True)
class EntryCondition:
    """Условие входа события (add-cluster-reversal-strategy): стоп-заявка от ориентира ``Decision.price``.

    ``offset_ticks`` — сдвиг в сторону входа в шагах цены (цену заявки считает менеджер: стратегия шага не знает),
    ``valid_until`` — срок заявки, UTC.
    """

    order: str
    offset_ticks: int
    valid_until: pd.Timestamp

    def __post_init__(self) -> None:
        if self.order != ENTRY_STOP:
            raise ValueError(f"неизвестный способ входа {self.order!r}")
        if isinstance(self.offset_ticks, bool) or not isinstance(self.offset_ticks, int) or self.offset_ticks < 0:
            raise ValueError("offset_ticks — целое >= 0")


@dataclass(frozen=True)
class SignalSkip:
    """Пропуск сигнала на HOLD: сигнал был возможен, но не состоялся без внешних данных (``cluster_bar_missing``)."""

    reason: str
    evidence: SignalEvidence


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
    # Условие входа (стоп-заявка со сроком); ``None`` — вход по цене события, как раньше.
    entry: EntryCondition | None = None
    # Пропуск на HOLD (add-cluster-reversal-strategy): причина и доказательство сложившейся части.
    skip: SignalSkip | None = None


class Strategy(Protocol):
    NAME: str
    STRATEGY_WINDOW: int
    # Описание для людей (add-strategy-parts-api); register() без него отказывает.
    ABOUT: StrategyAbout

    def compute(self, df: pd.DataFrame) -> pd.DataFrame: ...

    def decide(self, ta: pd.DataFrame, timeframe: str | None = None) -> Decision: ...

    def required_history(self) -> int: ...
