"""Класс спреда бара (add-cluster-reversal-strategy, ``market-structure``).

Спред — ``High − Low`` свечи. Он сравнивается с медианой спреда ``lookback`` баров перед ним того же ряда
(инструмент и ТФ): медиана устойчива к редким огромным барам и сама подстраивается под инструмент.
"""

from __future__ import annotations

from enum import Enum
from typing import Sequence

import numpy as np


class SpreadClass(str, Enum):
    NARROW = "narrow"
    MEDIUM = "medium"
    WIDE = "wide"


def spread_medians(high: Sequence[float], low: Sequence[float], lookback: int) -> list[float | None]:
    """Медиана спреда ``lookback`` баров перед каждым баром (сам бар не входит); мало истории — ``None``."""
    if lookback < 1:
        raise ValueError("lookback должен быть >= 1")
    spreads = np.asarray(high, dtype=float) - np.asarray(low, dtype=float)
    result: list[float | None] = []
    for index in range(len(spreads)):
        if index < lookback:
            result.append(None)
            continue
        window = spreads[index - lookback:index]
        result.append(None if np.isnan(window).any() else float(np.median(window)))
    return result


def classify(spread: float, median: float | None, narrow: float, wide: float) -> SpreadClass | None:
    """Класс одного спреда против медианы; медиана неизвестна или 0 — ``None``."""
    if median is None or median <= 0 or spread != spread:
        return None
    if spread < narrow * median:
        return SpreadClass.NARROW
    if spread > wide * median:
        return SpreadClass.WIDE
    return SpreadClass.MEDIUM


def spread_classes(high: Sequence[float], low: Sequence[float], lookback: int, narrow: float,
                   wide: float) -> list[SpreadClass | None]:
    """Класс спреда каждого бара ряда."""
    medians = spread_medians(high, low, lookback)
    return [classify(float(h) - float(lo), median, narrow, wide)
            for h, lo, median in zip(high, low, medians, strict=True)]
