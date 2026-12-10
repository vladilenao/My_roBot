"""Крючок кластерных баров для стратегии cluster_reversal (add-cluster-reversal-strategy): срок ожидания из
параметров привязки, счётчики свечей без бара, отчёт прогона, настройка ТФ."""

from datetime import timedelta

import pytest

from src.clusters.bars_view import ClusterBarInputs
from src.clusters.settings import ClusterBarsSettings
from src.history.report import _cluster_bar_lines
from tests.unit.clusters.bars_helpers import T0, bar_dict, record
from tests.unit.clusters.test_bars_view import CLOSE, SBER, _binding, _frame, _needs, _store_view


def test_wait_comes_from_strategy_parameters(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path), wait_secs=20, needs=_needs)
    inputs.bind_parameters(lambda binding: {"cluster_bar_wait_secs": 8})
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=2)) == CLOSE + timedelta(seconds=8)
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=8)) is None


def test_zero_wait_in_parameters_does_not_wait(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path), wait_secs=20, needs=_needs)
    inputs.bind_parameters(lambda binding: {"cluster_bar_wait_secs": 0})
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=1)) is None


def test_without_parameter_wait_comes_from_settings(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path), wait_secs=20, needs=_needs)
    inputs.bind_parameters(lambda binding: None)
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=2)) == CLOSE + timedelta(seconds=20)


def test_missing_bars_on_signal_candle_are_counted_once(tmp_path, caplog):
    view = _store_view(tmp_path, [record(), record(bar_dict(open_time=T0 + timedelta(minutes=5)))])
    inputs = ClusterBarInputs(view, wait_secs=20, needs=_needs)
    binding = _binding()
    horizon = T0 + timedelta(hours=1)
    inputs.enrich(SBER, binding, _frame(bars=2), horizon)          # последняя свеча с баром
    inputs.enrich(SBER, binding, _frame(bars=3), horizon)          # без бара
    inputs.enrich(SBER, binding, _frame(bars=3), horizon)          # та же свеча — не считается второй раз
    inputs.enrich(SBER, binding, _frame(bars=4), horizon)          # снова без бара — та же серия
    assert inputs.missing == {binding.id: 2}
    assert caplog.text.count("Кластерного бара нет") == 1 and "SBER" in caplog.text
    inputs.note_candidate(binding)
    assert inputs.missing_candidates == {binding.id: 1}


def test_report_lines_show_misses():
    lines = _cluster_bar_lines({"classifier_version": "bars-v1", "pairs": [],
                                "bindings": [{"binding": "future-si-cluster", "missing_decisions": 24,
                                              "missing_candidates": 2},
                                             {"binding": "quiet", "missing_decisions": 0, "missing_candidates": 0}]})
    assert lines == ["Кластерные бары: bars-v1",
                     "  future-si-cluster: свечей без кластерного бара 24, из них при сложившейся серии 2"]


def test_settings_timeframes():
    assert ClusterBarsSettings().timeframes == ("5m", "15m", "1h")
    assert ClusterBarsSettings.from_config({"timeframes": ["5m"]}).timeframes == ("5m",)
    for bad in ([], ["5m", "4h"], ["5m", "5m"]):
        with pytest.raises(ValueError, match="timeframes"):
            ClusterBarsSettings.from_config({"timeframes": bad})
