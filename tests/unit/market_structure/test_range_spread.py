"""Детектор проторговки и класс спреда (add-cluster-reversal-strategy, ``market-structure``)."""

import math

import pytest

from src.market_structure.range import RangeParams, find_range
from src.market_structure.spread import SpreadClass, classify, spread_classes, spread_medians

NAN = math.nan


def _flat(n, base=100.0, half=0.5):
    return [base + half] * n, [base - half] * n, [base] * n


def test_longest_window_is_returned():
    high, low, close = _flat(20)
    atr = [1.0] * 20
    window = find_range(high, low, close, atr, None, 15, RangeParams(min_bars=4, max_bars=12))
    assert (window.start, window.end, window.bars) == (4, 15, 12)
    assert window.height == pytest.approx(1.0)
    assert window.drift == 0


def test_longest_fitting_window_skips_longer_ones():
    high, low, close = _flat(20)
    # бар 6 — выброс: окна длиной 10–12 (start <= 6) слишком высокие, 9 и короче — нет
    high[6] = 110.0
    window = find_range(high, low, close, [1.0] * 20, None, 15, RangeParams(min_bars=4, max_bars=12))
    assert window.bars == 9 and window.start == 7


def test_height_limit_in_atr():
    high, low, close = _flat(10, half=1.5)  # высота 3
    params = RangeParams(min_bars=4, max_bars=6, max_height_atr=2.0)
    assert find_range(high, low, close, [1.0] * 10, None, 9, params) is None
    assert find_range(high, low, close, [1.5] * 10, None, 9, params) is not None


def test_directional_drift_rejects_window():
    n = 8
    close = [100.0 + 0.9 * i for i in range(n)]
    high = [value + 0.5 for value in close]
    low = [value - 0.5 for value in close]
    params = RangeParams(min_bars=4, max_bars=8, max_height_atr=20.0, max_drift=0.5)
    assert find_range(high, low, close, [1.0] * n, None, n - 1, params) is None
    loose = RangeParams(min_bars=4, max_bars=8, max_height_atr=20.0, max_drift=1.0)
    assert find_range(high, low, close, [1.0] * n, None, n - 1, loose) is not None


def test_adx_threshold():
    high, low, close = _flat(10)
    adx = [31.0] * 10
    assert find_range(high, low, close, [1.0] * 10, adx, 9, RangeParams(adx_max=25.0)) is None
    assert find_range(high, low, close, [1.0] * 10, [20.0] * 10, 9, RangeParams(adx_max=25.0)).adx == 20.0
    window = find_range(high, low, close, [1.0] * 10, adx, 9, RangeParams(adx_max=None))
    assert window is not None and window.adx == 31.0


def test_undefined_indicators_and_edges():
    high, low, close = _flat(10)
    assert find_range(high, low, close, [NAN] * 10, None, 9, RangeParams()) is None
    assert find_range(high, low, close, [1.0] * 10, [NAN] * 10, 9, RangeParams(adx_max=25.0)) is None
    # окно не выходит за начало ряда: на баре 2 нет четырёх баров
    assert find_range(high, low, close, [1.0] * 10, None, 2, RangeParams(min_bars=4)) is None
    assert find_range(high, low, close, [1.0] * 10, None, 3, RangeParams(min_bars=4)).bars == 4


def test_zero_height_window_fits():
    flat = [100.0] * 6
    assert find_range(flat, flat, flat, [1.0] * 6, None, 5, RangeParams(min_bars=4, max_bars=6)).height == 0


def test_invalid_range_params():
    with pytest.raises(ValueError):
        RangeParams(min_bars=6, max_bars=4)


def test_spread_classes_against_median():
    high = [10.0] * 50 + [6.0, 14.0, 10.0]
    low = [0.0] * 53
    classes = spread_classes(high, low, 50, 0.7, 1.3)
    assert classes[:50] == [None] * 50
    assert classes[50:] == [SpreadClass.NARROW, SpreadClass.WIDE, SpreadClass.MEDIUM]


def test_bar_is_not_in_its_own_median():
    high = [1.0, 1.0, 1.0, 100.0]
    medians = spread_medians(high, [0.0] * 4, 3)
    assert medians == [None, None, None, 1.0]


def test_short_history_and_zero_median_are_unknown():
    assert spread_classes([1.0] * 30, [0.0] * 30, 50, 0.7, 1.3) == [None] * 30
    assert classify(1.0, 0.0, 0.7, 1.3) is None
    assert classify(1.0, None, 0.7, 1.3) is None
