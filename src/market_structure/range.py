"""Детектор проторговки (add-cluster-reversal-strategy, ``market-structure``).

Проторговка — окно баров без направленного движения и небольшой высоты относительно волатильности. Ищется
самое длинное подходящее окно, которое заканчивается на заданном баре. Только свечи брокера и готовые ряды
ATR(14) и ADX(14): модуль не знает ни стратегий, ни кластерных данных.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence


@dataclass(frozen=True)
class RangeParams:
    """Границы окна проторговки: длина, высота в ATR, доля дрейфа закрытий, порог ADX (``None`` — не проверять)."""

    min_bars: int = 4
    max_bars: int = 12
    max_height_atr: float = 2.0
    max_drift: float = 0.5
    adx_max: float | None = None

    def __post_init__(self) -> None:
        if self.min_bars < 1 or self.max_bars < self.min_bars:
            raise ValueError("длина проторговки: 1 <= min_bars <= max_bars")


@dataclass(frozen=True)
class RangeWindow:
    """Найденное окно: индексы ``start``…``end`` (включительно), высота, дрейф, ATR и ADX на ``end``."""

    start: int
    end: int
    height: float
    drift: float
    atr: float
    adx: float | None

    @property
    def bars(self) -> int:
        return self.end - self.start + 1


def _defined(value) -> bool:
    try:
        return value is not None and not math.isnan(float(value))
    except (TypeError, ValueError):
        return False


def find_range(high: Sequence[float], low: Sequence[float], close: Sequence[float], atr: Sequence[float],
               adx: Sequence[float] | None, end: int, params: RangeParams) -> RangeWindow | None:
    """Самое длинное окно проторговки, заканчивающееся на баре ``end``; ``None`` — подходящего нет.

    Окно длины ``w`` подходит, если ``max(high) − min(low) ≤ max_height_atr × ATR[end]``,
    ``|close[end] − close[start]| ≤ max_drift × высота`` и при заданном ``adx_max`` — ``ADX[end] < adx_max``.
    ATR и ADX — на последнем баре окна: то, что было известно в момент окончания проторговки.
    """
    if end < 0 or end >= len(close) or not _defined(atr[end]):
        return None
    atr_value = float(atr[end])
    adx_value: float | None = None
    if params.adx_max is not None:
        if adx is None or not _defined(adx[end]):
            return None
        adx_value = float(adx[end])
        if not adx_value < params.adx_max:
            return None
    elif adx is not None and _defined(adx[end]):
        adx_value = float(adx[end])
    limit = params.max_height_atr * atr_value
    for length in range(params.max_bars, params.min_bars - 1, -1):
        start = end - length + 1
        if start < 0:
            continue
        top = max(float(value) for value in high[start:end + 1])
        bottom = min(float(value) for value in low[start:end + 1])
        height = top - bottom
        if height > limit:
            continue
        drift = abs(float(close[end]) - float(close[start]))
        if drift > params.max_drift * height:
            continue
        return RangeWindow(start, end, height, drift, atr_value, adx_value)
    return None
