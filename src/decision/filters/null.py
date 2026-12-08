"""Профиль `raw`: Null Object — пропускает решение без изменений."""

from __future__ import annotations

from src.market_context.models import MarketContext
from src.part_about import PartAbout
from src.strategies.contracts import Decision


class NullFilter:
    """Отсутствие фильтрации: сигнал и поля тренда не трогаются."""

    ABOUT = PartAbout(title="Без фильтра", summary="Пропускает все сигналы стратегии как есть.")

    def apply(
        self,
        decision: Decision,
        ctx: MarketContext,
        instrument: str = "",
        timeframe: str = "",
    ) -> Decision:
        return decision
