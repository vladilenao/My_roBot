"""Стратегия cluster_reversal (add-cluster-reversal-strategy): ветки условий long/short, оценка, пропуск."""

import pandas as pd
import pytest

from src.strategies.contracts import SignalType
from src.strategies.registry import get_strategy, strategy_entry, strategy_needs, strategy_parameters
from tests.unit.strategies.cluster_frames import bar, bear, bull, flat, frame, long_setup, short_setup


def decide(data, **parameters):
    strategy = get_strategy("cluster_reversal", parameters=parameters)
    return strategy.decide(strategy.compute(data), timeframe="5m")


def conditions(decision):
    return {item.name: item for item in decision.evidence.conditions}


def values_of(condition):
    return {name: value.value for name, value in condition.values}


# --- long ----------------------------------------------------------------------------------------
def test_du_after_series_buys_by_stop_from_high():
    data = long_setup()
    decision = decide(data)
    assert decision.signal_type is SignalType.BUY
    assert decision.price == pytest.approx(data["high"].iloc[-1])
    assert decision.entry.order == "stop" and decision.entry.offset_ticks == 0
    close = pd.Timestamp(data["datetime"].iloc[-1]).tz_localize("UTC") + pd.Timedelta(minutes=5)
    assert decision.entry.valid_until == close + pd.Timedelta(minutes=5)
    extreme = values_of(conditions(decision)["extreme"])
    assert extreme["role"] == "after_series" and extreme["label"] == "DU2"
    assert [name for name in conditions(decision)] == ["range", "series_1", "series_2", "series_3", "extreme",
                                                       "score"]
    assert all(item.met for item in decision.evidence.conditions)


def test_entry_ttl_and_offset_come_from_parameters():
    decision = decide(long_setup(), entry_ttl_bars=3, entry_offset_ticks=2)
    assert decision.entry.offset_ticks == 2
    start = pd.Timestamp(decision.bar_time).tz_localize("UTC")
    assert decision.entry.valid_until == start + pd.Timedelta(minutes=5 * 4)


def test_sd_with_delta_on_top_is_last_bar_of_series():
    # SD1 с POC внизу, положительной дельтой вверху и Low ниже серии — последний бar серии
    extreme = bear(99.4, label="SD1", poc=0.2, poc_price=98.4, delta=120, peak=0.8, event_id="ev-x")
    decision = decide(long_setup(extreme, series=2))
    assert decision.signal_type is SignalType.BUY
    assert values_of(conditions(decision)["extreme"])["role"] == "last_of_series"
    assert [name for name in conditions(decision) if name.startswith("series_")] == ["series_1", "series_2",
                                                                                      "series_3"]


@pytest.mark.parametrize("delta, peak", [(120, 0.3), (-120, 0.8), (0, None), (None, None)])
def test_sd_without_positive_delta_on_top_does_not_buy(delta, peak):
    extreme = bar(99.0, 99.5, 98.1, 98.5, "SD2", poc=0.7, poc_price=98.5, delta=delta, peak=peak)
    assert decide(long_setup(extreme)).signal_type is SignalType.HOLD


def test_delta_threshold_parameter():
    extreme = bar(99.0, 99.5, 98.1, 98.5, "SD2", poc=0.7, poc_price=98.5, delta=50, peak=0.6)
    assert decide(long_setup(extreme), delta_top_threshold=0.5).signal_type is SignalType.BUY
    assert decide(long_setup(extreme), delta_top_threshold=0.7).signal_type is SignalType.HOLD


@pytest.mark.parametrize("label", ["SU1", "DD1", "SU3"])
def test_other_labels_are_not_long_extremes(label):
    extreme = bar(99.0, 99.5, 98.1, 99.3, label, poc=0.5, poc_price=99.0, delta=40, peak=0.9)
    assert decide(long_setup(extreme)).signal_type is SignalType.HOLD


def test_extreme_must_be_series_minimum():
    extreme = bar(99.0, 99.6, 98.9, 99.5, "DU2", poc=0.2, poc_price=99.0, delta=40, peak=0.6)
    assert decide(long_setup(extreme)).signal_type is SignalType.HOLD


@pytest.mark.parametrize("series, expected", [(1, SignalType.HOLD), (2, SignalType.BUY), (5, SignalType.BUY),
                                              (6, SignalType.HOLD)])
def test_series_length_bounds(series, expected):
    assert decide(long_setup(series=series)).signal_type is expected


def test_series_bar_with_poc_in_upper_half_breaks_series():
    data = long_setup()
    data.loc[len(data) - 3, "cluster_poc_bar_pos"] = 0.6  # второй бар серии: перед экстремумом остаётся один бар
    assert decide(data).signal_type is SignalType.HOLD
    assert decide(data, series_poc_max_pos=0.6).signal_type is SignalType.BUY


def test_broken_series_too_short():
    data = long_setup()
    data.loc[len(data) - 2, "cluster_poc_bar_pos"] = 0.6  # последний бар серии — серия до экстремума пуста
    assert decide(data).signal_type is SignalType.HOLD
    assert decide(data, series_poc_max_pos=0.6).signal_type is SignalType.BUY


def test_narrow_series_bar_breaks_series_unless_spread_is_off():
    data = long_setup()
    last = len(data) - 2
    # спред 0.5 при медиане 0.9 — узкий
    data.loc[last, ["open", "high", "low", "close"]] = [99.7, 99.75, 99.25, 99.3]
    assert decide(data).signal_type is SignalType.HOLD
    assert decide(data, spread_applies_to="none").signal_type is SignalType.BUY


def test_spread_of_extreme_checked_only_on_request():
    extreme = bar(99.0, 99.1, 98.6, 99.05, "DU2", poc=0.2, poc_price=98.8, delta=40, peak=0.6)
    assert decide(long_setup(extreme)).signal_type is SignalType.BUY
    assert decide(long_setup(extreme), spread_applies_to="series_and_extremum").signal_type is SignalType.HOLD


def test_no_range_no_signal():
    rows = []
    price = 120.0
    for _ in range(60):
        rows.append(bar(price, price + 0.3, price - 1.0, price - 0.9))
        price -= 1.0
    data = long_setup()
    trend = frame(rows + data.drop(columns="datetime").iloc[60:].to_dict("records"))
    shift = price + 0.9 - trend["high"].iloc[60:].max() - 0.5
    for column in ("open", "high", "low", "close", "cluster_poc_price"):
        trend.loc[60:, column] = trend.loc[60:, column] + shift
    assert decide(trend).signal_type is SignalType.HOLD


def test_adx_limit_parameter():
    assert decide(long_setup(), range_adx_max=100.0).signal_type is SignalType.BUY
    assert decide(long_setup(), range_adx_max=1.0).signal_type is SignalType.HOLD


@pytest.mark.parametrize("state, quality, label", [("final", "gap", "SD3"), ("final", "ok", "NONE"),
                                                   ("missing", None, None)])
def test_unusable_bar_breaks_series(state, quality, label):
    data = long_setup()
    row = len(data) - 2
    if state == "missing":
        data = data.astype({c: object for c in data.columns if c.startswith("cluster_")})
        data.loc[row, [c for c in data.columns if c.startswith("cluster_")]] = None
        data.loc[row, "cluster_state"] = "missing"
    else:
        data.loc[row, ["cluster_quality", "cluster_label"]] = [quality, label]
    assert decide(data).signal_type is SignalType.HOLD


def test_unusable_extreme():
    data = long_setup()
    data.loc[len(data) - 1, "cluster_quality"] = "degraded"
    decision = decide(data)
    assert decision.signal_type is SignalType.HOLD and decision.skip is None


def test_preliminary_bars_are_usable_and_recorded():
    data = long_setup()
    data.loc[len(data) - 2:, "cluster_state"] = "preliminary"
    data.loc[len(data) - 2:, "cluster_revision"] = "preliminary"
    decision = decide(data)
    found = conditions(decision)
    assert values_of(found["series_1"])["revision"] == "final"
    assert values_of(found["series_3"])["revision"] == "preliminary"
    assert values_of(found["series_3"])["cluster_event_id"] == "ev-s3"
    assert values_of(found["extreme"])["revision"] == "preliminary"
    assert decision.idea_references["cluster_event_id"] == "ev-x"


# --- оценка ----------------------------------------------------------------------------------------
def test_score_and_threshold():
    data = long_setup()  # POC убывает, все SD, экстремум не супер → 2
    decision = decide(data)
    score = values_of(conditions(decision)["score"])
    assert (score["score"], score["poc_falling"], score["all_stop"], score["super_extreme"]) == (2, True, True, False)
    assert decide(data, min_score=2).signal_type is SignalType.BUY
    assert decide(data, min_score=3).signal_type is SignalType.HOLD
    data.loc[len(data) - 1, "cluster_super"] = True
    assert decide(data, min_score=3).idea_references["score"] == 3


def test_score_items_can_fail():
    data = long_setup()
    data.loc[len(data) - 3, "cluster_poc_price"] = 200.0  # POC не убывает
    data.loc[len(data) - 2, ["cluster_label", "cluster_kind"]] = ["DD3", "D"]
    score = values_of(conditions(decide(data))["score"])
    assert (score["score"], score["poc_falling"], score["all_stop"]) == (0, False, False)


# --- пропуск без бара ------------------------------------------------------------------------------
def test_missing_extreme_bar_with_formed_series_is_a_skip():
    extreme = bar(99.0, 99.5, 98.1, 99.3, state="missing")
    decision = decide(long_setup(extreme))
    assert decision.signal_type is SignalType.HOLD and decision.evidence is None
    assert decision.skip.reason == "cluster_bar_missing"
    found = {item.name: item for item in decision.skip.evidence.conditions}
    assert list(found) == ["range", "series_1", "series_2", "series_3", "extreme"]
    assert found["extreme"].met is False


def test_missing_bar_without_series_is_not_a_skip():
    data = frame(flat(60) + [bar(100, 100.5, 99.5, 100.1, state="missing")])
    decision = decide(data)
    assert decision.signal_type is SignalType.HOLD and decision.skip is None


def test_frame_without_cluster_columns_holds():
    data = long_setup()[["datetime", "open", "high", "low", "close", "volume"]]
    decision = decide(data)
    assert decision.signal_type is SignalType.HOLD and decision.skip is None


# --- short -----------------------------------------------------------------------------------------
def test_dd_after_bullish_series_sells_by_stop_from_low():
    data = short_setup()
    decision = decide(data)
    assert decision.signal_type is SignalType.SELL
    assert decision.price == pytest.approx(data["low"].iloc[-1])
    assert values_of(conditions(decision)["score"])["poc_rising"] is True
    assert decision.idea_references["series_high"] == pytest.approx(data["high"].iloc[-4:-1].max())


def test_su_with_negative_delta_at_bottom_sells():
    extreme = bar(100.6, 101.9, 100.4, 101.2, "SU1", poc=0.8, poc_price=101.8, delta=-80, peak=0.2)
    assert decide(short_setup(extreme)).signal_type is SignalType.SELL


@pytest.mark.parametrize("delta, peak", [(80, 0.2), (-80, 0.7)])
def test_su_without_negative_delta_at_bottom_holds(delta, peak):
    extreme = bar(100.6, 101.9, 100.4, 101.2, "SU1", poc=0.8, poc_price=101.8, delta=delta, peak=peak)
    assert decide(short_setup(extreme)).signal_type is SignalType.HOLD


def test_du_is_not_short_extreme_and_high_must_be_series_maximum():
    du = bar(100.6, 101.9, 100.4, 101.2, "DU1", poc=0.1, poc_price=100.5, delta=80, peak=0.9)
    assert decide(short_setup(du)).signal_type is SignalType.HOLD
    low_high = bar(100.9, 101.0, 100.4, 100.5, "DD2", poc=0.8, poc_price=100.9, delta=-40, peak=0.4)
    assert decide(short_setup(low_high)).signal_type is SignalType.HOLD


def test_short_series_bar_needs_poc_in_upper_half():
    data = short_setup()
    data.loc[len(data) - 2, "cluster_poc_bar_pos"] = 0.4
    assert decide(data).signal_type is SignalType.HOLD


# --- контракт ----------------------------------------------------------------------------------------
def test_references_for_exit_profile():
    data = long_setup()
    references = decide(data).idea_references
    assert references["extreme_low"] == pytest.approx(data["low"].iloc[-1])
    assert references["extreme_high"] == pytest.approx(data["high"].iloc[-1])
    assert references["series_low"] == pytest.approx(data["low"].iloc[-4:-1].min())
    assert references["entry_level"] == references["extreme_high"]
    assert set(references) >= {"extreme_time", "valid_until", "score", "cluster_event_id"}


def test_decision_is_deterministic():
    data = long_setup()
    assert decide(data) == decide(data)


def test_signal_only_on_extreme_bar():
    strategy = get_strategy("cluster_reversal")
    ta = strategy.compute(long_setup())
    assert ta["cr_signal"].tolist().count(1) == 1 and ta["cr_signal"].iloc[-1] == 1
    assert strategy.decide(ta.iloc[:-1], timeframe="5m").signal_type is SignalType.HOLD


def test_about_and_parameters():
    assert strategy_needs("cluster_reversal") == frozenset({"cluster_bars"})
    assert strategy_entry("cluster_reversal") == "stop"
    assert strategy_entry("ma_cloud_rsi_macd") == "limit"
    schema = strategy_parameters("cluster_reversal")
    assert len(schema.specs) == 17
    assert schema.defaults()["min_score"] == 0 and schema.defaults()["range_adx_max"] is None


@pytest.mark.parametrize("values, message", [
    ({"range_max_drift": 1.5}, "range_max_drift"),
    ({"series_min_bars": 4, "series_max_bars": 3}, "series_max_bars"),
    ({"spread_narrow_ratio": 1.5, "spread_wide_ratio": 1.2}, "spread_wide_ratio"),
    ({"spread_applies_to": "all"}, "spread_applies_to"),
    ({"min_score": 1.5}, "min_score"),
    ({"range_adx_max": 0}, "range_adx_max"),
    ({"unknown": 1}, "незнакомые"),
    ({"entry_ttl_bars": True}, "entry_ttl_bars"),
])
def test_parameter_checks(values, message):
    with pytest.raises(ValueError, match=message):
        strategy_parameters("cluster_reversal").normalize(values)


def test_parameters_are_completed_with_defaults():
    full = strategy_parameters("cluster_reversal").normalize({"min_score": 2, "range_adx_max": 25})
    assert full["min_score"] == 2 and full["range_adx_max"] == 25.0 and full["entry_ttl_bars"] == 1


def test_strategy_without_schema_rejects_parameters():
    from src.strategies.ma_cloud_rsi_macd_strategy import DEFAULT_CONFIG

    with pytest.raises(ValueError):
        get_strategy("ma_cloud_rsi_macd", DEFAULT_CONFIG, {"x": 1})


def test_short_setup_builder_uses_bullish_bars():
    assert bull(100.0)["cluster_direction"] == "U"
