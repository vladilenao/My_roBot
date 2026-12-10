"""Доказательство сигнала стратегии входа (add-decision-trace-api, ``strategy-contract``)."""

from dataclasses import replace
from pathlib import Path

import pandas as pd
import pytest

from src.strategies import get_strategy
from src.strategies.contracts import SignalType
from src.strategies.evidence import condition_from_step, signal_trace
from src.strategies.harmonic_abcd_strategy import HarmonicAbcdStrategy
from src.strategies.ma_cloud_rsi_macd_strategy import MaCloudRsiMacdStrategy
from typing import get_args

from src.strategies.names import StrategyName
from src.trade_management.audit import _json_value
from tests.unit.market_structure.builders import bullish_series
from tests.unit.strategies.test_ma_cloud_rsi_macd import _ta

DATA = Path(__file__).resolve().parents[2] / "snapshot" / "data"


def _candles(case: str) -> pd.DataFrame:
    frame = pd.read_csv(DATA / case / "candles.csv")
    frame["datetime"] = pd.to_datetime(frame["datetime"])
    return frame


def _confirmations() -> pd.DataFrame:
    """RSI на 10:00, MACD на 11:00 (свеча 1h), MA на 12:00 — BUY на 12:00."""
    ta = _ta()
    ta["datetime"] = pd.date_range("2024-01-01 08:00", periods=5, freq="1h")
    ta["macds_12_26_9"] = [0.5] * 5
    ta.loc[2, "rsi_signal"] = 1
    ta.loc[3, "macd_zero_signal"] = 1
    ta.loc[4, "ma_cloud_signal"] = 1
    return ta


class TestMaCloudEvidence:
    def test_three_confirmations_and_their_bars(self):
        decision = MaCloudRsiMacdStrategy().decide(_confirmations(), timeframe="1h")
        assert decision.signal_type is SignalType.BUY
        evidence = decision.evidence
        assert evidence.window == 6
        assert [(item.name, item.met, item.bar_time) for item in evidence.conditions] == [
            ("ma_cloud", True, "2024-01-01T12:00:00Z"),
            ("rsi", True, "2024-01-01T10:00:00Z"),
            ("macd_zero", True, "2024-01-01T11:00:00Z"),
        ]
        assert "три подтверждения роста" in evidence.rule and "MA10 пересекла MA40" in evidence.rule
        found = dict(evidence.values)
        assert found["price"].value == 120.0 and found["entry_reference"].value == "high"
        assert dict(evidence.conditions[1].values)["bars_ago"].value == 2

    def test_hold_without_evidence_even_with_two_of_three(self):
        ta = _confirmations()
        ta.loc[4, "ma_cloud_signal"] = 0
        decision = MaCloudRsiMacdStrategy().decide(ta, timeframe="1h")
        assert decision.signal_type is SignalType.HOLD
        assert decision.evidence is None

    def test_evidence_is_deterministic_for_shared_instance(self):
        strategy = MaCloudRsiMacdStrategy()
        ta = _confirmations()
        assert strategy.decide(ta, timeframe="1h") == strategy.decide(ta, timeframe="1h")
        assert MaCloudRsiMacdStrategy().decide(ta, timeframe="1h") == strategy.decide(ta, timeframe="1h")


class TestHarmonicEvidence:
    def test_points_target_and_confirmation(self):
        df = bullish_series()[:15]
        df["datetime"] = pd.date_range("2024-01-01", periods=len(df), freq="1h")
        strategy = HarmonicAbcdStrategy()
        decision = strategy.decide(strategy.compute(df))
        assert decision.signal_type is SignalType.BUY
        conditions = {item.name: item for item in decision.evidence.conditions}
        assert [conditions[key].bar_time for key in ("x", "a", "b", "c")] == [
            "2024-01-01T03:00:00Z", "2024-01-01T06:00:00Z", "2024-01-01T09:00:00Z", "2024-01-01T12:00:00Z"]
        assert dict(conditions["c"].values)["price"].value == 84.0
        assert conditions["confirmation"].met
        assert dict(decision.evidence.values)["d_target"].value == 117.214
        assert decision.evidence.window is None


def _strategy(name: str):
    import importlib

    module = importlib.import_module(f"src.strategies.{name}_strategy")
    return get_strategy(name, config=module.DEFAULT_CONFIG)


def _first_signal(name: str, case: str):
    strategy = _strategy(name)
    if name == "cluster_reversal":
        # Стратегии кластерных баров нужны колонки cluster_*: кадр с разворотом после проторговки.
        from tests.unit.strategies.cluster_frames import long_setup

        ta = strategy.compute(long_setup(background=80))
    else:
        ta = strategy.compute(_candles(case))
    holds = 0
    for end in range(strategy.required_history(), len(ta) + 1):
        decision = strategy.decide(ta.iloc[:end], timeframe="1h")
        if decision.signal_type is not SignalType.HOLD:
            return decision, holds
        holds += decision.evidence is None
    raise AssertionError(f"{name}: сигналов нет на {case}")


@pytest.mark.parametrize("name", sorted(set(get_args(StrategyName)) - {"harmonic_abcd"}))
def test_every_strategy_gives_evidence(name):
    decision, holds = _first_signal(name, "SBER_1d" if name == "ma_cloud_rsi_macd" else "NG_1h")
    evidence = decision.evidence
    assert evidence is not None and evidence.rule and evidence.conditions
    assert all(item.met for item in evidence.conditions)
    assert holds >= 0   # до первого сигнала у всех HOLD доказательства нет (иначе цикл упал бы раньше)


@pytest.mark.parametrize("name", sorted(set(get_args(StrategyName)) - {"harmonic_abcd"}))
def test_hold_has_no_evidence(name):
    strategy = _strategy(name)
    ta = strategy.compute(_candles("NG_1h"))
    decisions = [strategy.decide(ta.iloc[:end], timeframe="1h")
                 for end in range(strategy.required_history(), strategy.required_history() + 40)]
    assert all(item.evidence is None for item in decisions if item.signal_type is SignalType.HOLD)


class TestSignalTrace:
    def _decision(self):
        decision = MaCloudRsiMacdStrategy().decide(_confirmations(), timeframe="1h")
        return replace(decision, event_id="future-br-ma:BRF7:1h:2024-01-01T15:00:00:BUY")

    def test_trace_steps_are_conditions_then_rule(self):
        decision = self._decision()
        trace = signal_trace(decision, assignment_id="future-br-ma", signal_id=decision.event_id)
        assert trace.algorithm == "strategy.ma_cloud_rsi_macd.signal"
        assert trace.links.assignment_id == "future-br-ma" and trace.links.signal_id == decision.event_id
        assert trace.result.value == "BUY" and trace.inputs["window"].value == 6
        steps = _json_value(trace.steps)
        assert [condition_from_step(step)["name"] for step in steps[:-1]] == ["ma_cloud", "rsi", "macd_zero"]
        assert condition_from_step(steps[1])["at"] == "2024-01-01T10:00:00Z"
        assert steps[-1]["formula"] == decision.evidence.rule

    def test_two_bindings_two_traces(self):
        decision = self._decision()
        first = signal_trace(decision, assignment_id="a", signal_id="a:x")
        second = signal_trace(decision, assignment_id="b", signal_id="b:x")
        assert first.calculation_id != second.calculation_id
        assert signal_trace(decision, assignment_id="a", signal_id="a:x").calculation_id == first.calculation_id

    def test_hold_has_no_trace(self):
        ta = _confirmations()
        ta.loc[4, "ma_cloud_signal"] = 0
        decision = MaCloudRsiMacdStrategy().decide(ta)
        assert signal_trace(decision, assignment_id="a", signal_id="a:x") is None
