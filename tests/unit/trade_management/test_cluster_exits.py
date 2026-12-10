"""Профиль выхода ``cluster_exits`` (add-cluster-exits-profile, КБ7): план, кластерный выход, выход по RSI, трасса."""

import json
from decimal import Decimal

import pandas as pd
import pytest

from src.catalog.validation import CatalogError, check_profile
from src.strategies.contracts import Decision, SignalType
from src.strategies.indicators.rsi.indicator import RsiIndicator
from src.trade_management.actions import CloseTrade, ExitOrderType
from src.trade_management.models import ProfileSnapshot, TradePhase, TradeState
from src.trade_management.profiles.base import ManagementContext, PlanningContext, ProfileResult
from src.trade_management.profiles.cluster_exits import PARAMETERS, ClusterExitsProfile
from src.trade_management.profiles.registry import exit_refusal, get_profile_definition

D = Decimal
DEFAULTS = PARAMETERS.normalize({})
REFERENCES = {"extreme_high": 101.0, "extreme_low": 100.0, "extreme_time": "2026-01-01T09:55:00+00:00",
              "cluster_event_id": "cb-extreme"}


def _planning(side=SignalType.BUY, *, price=102.0, references=REFERENCES, parameters=None, step="0.5",
              available_at="2026-01-01T10:00:00+00:00"):
    return PlanningContext(
        trade_id="trade-1", assignment_id="si-cluster", instrument_id="SiH7",
        signal=Decision(side, price, event_id="signal-1", available_at=pd.Timestamp(available_at),
                        idea_references=references),
        profile=ProfileSnapshot("cluster_exits", "1", {**DEFAULTS, **(parameters or {})}),
        market={"price_step": step},
    )


def _plan(side=SignalType.BUY, **kwargs):
    price = 102.0 if side is SignalType.BUY else 98.0
    return ClusterExitsProfile().plan(_planning(side, price=price, **kwargs))


def _market(**values):
    base = {"bar_id": "2026-01-01 10:05:00", "high": D("103.5"), "low": D("101.5"), "close": D("103"),
            "cluster_state": "preliminary", "cluster_label": "DU2", "cluster_super": False, "cluster_quality": "ok",
            "cluster_revision": "preliminary", "cluster_event_id": "cb-42", "cluster_open_time": "2026-01-01T10:05:00",
            "rsi_previous": D("55"), "rsi_current": D("60")}
    return {**base, **values}


def _manage(plan, market, quantity=2):
    state = TradeState("trade-1", TradePhase.OPEN, 3, quantity, plan.reference_entry if quantity else None,
                       confirmed_stop=plan.stop_price)
    return ClusterExitsProfile().manage(ManagementContext(plan, state, market))


# --- план ---------------------------------------------------------------------------------------------
def test_long_stop_behind_extreme_low_without_targets():
    plan = _plan()
    assert (plan.reference_entry, plan.stop_price, plan.targets) == (D("102.0"), D("99.0"), ())


def test_short_stop_behind_extreme_high():
    plan = _plan(SignalType.SELL)
    assert (plan.reference_entry, plan.stop_price) == (D("98.0"), D("102.0"))


def test_stop_offset_rounds_away_from_entry():
    plan = ClusterExitsProfile().plan(_planning(references={**REFERENCES, "extreme_low": 100.3},
                                                parameters={"stop_offset_ticks": 1}))
    assert plan.stop_price == D("99.5")     # 100.3 − 0.5 = 99.8 → вниз на сетку 0.5


@pytest.mark.parametrize("references, available_at, reason", [
    ({}, "2026-01-01T10:00:00+00:00", "missing-cluster-extreme"),
    ({"extreme_high": 101.0}, "2026-01-01T10:00:00+00:00", "missing-cluster-extreme"),
    ({**REFERENCES, "extreme_low": "x"}, "2026-01-01T10:00:00+00:00", "missing-cluster-extreme"),
    (REFERENCES, "2026-01-01T09:50:00+00:00", "cluster-extreme-unavailable"),
])
def test_plan_rejected_without_usable_extreme(references, available_at, reason):
    result = ClusterExitsProfile().plan(_planning(references=references, available_at=available_at))
    assert isinstance(result, ProfileResult) and result.state == {"reason": reason}


def test_default_geometry_keeps_structural_stop():
    # пол общей геометрии по умолчанию раздвинул бы стоп: ATR 4 × 1.5 = 6 > 3
    context = _planning()
    context = PlanningContext(**{**context.__dict__, "market": {"price_step": "0.5", "atr": "4", "bar_range": "1"}})
    assert ClusterExitsProfile().plan(context).stop_price == D("99.0")


def test_plan_trace_carries_extreme():
    _, trace = ClusterExitsProfile().plan_with_trace(_planning())
    assert trace.inputs["extreme_low"].value == 100.0
    assert trace.inputs["extreme_cluster_event_id"].value == "cb-extreme"
    assert trace.inputs["stop_offset_ticks"].value == 2


# --- кластерный выход ----------------------------------------------------------------------------------
@pytest.mark.parametrize("side, label", [(SignalType.BUY, "SU1"), (SignalType.BUY, "DD1"),
                                         (SignalType.SELL, "SD1"), (SignalType.SELL, "DU1")])
def test_each_exit_label_closes_by_market(side, label):
    result = _manage(_plan(side), _market(cluster_label=label))
    (action,) = result.actions
    assert isinstance(action, CloseTrade) and action.order_type is ExitOrderType.MARKET
    assert action.reason == "cluster-label-exit" and action.command_id == "trade-1:cluster-exit:2026-01-01 10:05:00"
    assert result.state["exit_cluster_label"] == label and result.state["exit_cluster_event_id"] == "cb-42"


@pytest.mark.parametrize("side, label", [(SignalType.BUY, "SD1"), (SignalType.BUY, "DU1"), (SignalType.BUY, "SU2"),
                                         (SignalType.SELL, "SU1"), (SignalType.SELL, "DD1")])
def test_label_of_the_other_side_does_not_exit(side, label):
    assert _manage(_plan(side), _market(cluster_label=label)).actions == ()


def test_require_super():
    plan = _plan(SignalType.SELL, parameters={"exit_require_super": True})
    assert _manage(plan, _market(cluster_label="DU1", cluster_super=False)).actions == ()
    assert len(_manage(plan, _market(cluster_label="DU1", cluster_super=True)).actions) == 1


@pytest.mark.parametrize("values", [{"cluster_quality": "degraded"}, {"cluster_label": "NONE"},
                                    {"cluster_state": "missing", "cluster_label": None}, {"cluster_label": None}])
def test_unusable_bar_gives_no_cluster_exit(values):
    assert _manage(_plan(), _market(**{"cluster_label": "SU1", **values})).actions == ()


def test_custom_and_empty_label_lists():
    custom = _plan(parameters={"exit_labels_long": ["SU2"]})
    assert len(_manage(custom, _market(cluster_label="SU2")).actions) == 1
    assert _manage(custom, _market(cluster_label="SU1")).actions == ()
    empty = _plan(parameters={"exit_labels_long": []})
    assert _manage(empty, _market(cluster_label="SU1")).actions == ()


def test_final_revision_also_counts():
    assert len(_manage(_plan(), _market(cluster_label="SU1", cluster_state="final")).actions) == 1


# --- выход по RSI ----------------------------------------------------------------------------------------
def test_rsi_cross_up_sets_limit_at_bar_high():
    result = _manage(_plan(), _market(rsi_previous=D("68.0"), rsi_current=D("71.5")))
    (action,) = result.actions
    assert action.order_type is ExitOrderType.LIMIT and action.limit_price == D("103.5")
    assert action.reason == "rsi-overbought-exit" and action.command_id == "trade-1:rsi-exit:2026-01-01 10:05:00"
    assert result.state["exit_limit_price"] == D("103.5")


def test_rsi_touching_the_level_counts_as_cross():
    assert len(_manage(_plan(), _market(rsi_previous=D("69.9"), rsi_current=D("70"))).actions) == 1


@pytest.mark.parametrize("previous, current", [("71", "73"), ("60", "69.9"), ("70", "75"), (None, "71")])
def test_no_cross_no_rsi_exit(previous, current):
    market = _market(rsi_previous=None if previous is None else D(previous), rsi_current=D(current))
    assert _manage(_plan(), market).actions == ()


def test_short_rsi_cross_down_sets_limit_at_bar_low():
    (action,) = _manage(_plan(SignalType.SELL), _market(rsi_previous=D("31"), rsi_current=D("29.5"),
                                                         low=D("95.5"))).actions
    assert action.limit_price == D("95.5") and action.reason == "rsi-oversold-exit"


def test_short_ignores_overbought_cross():
    assert _manage(_plan(SignalType.SELL), _market(rsi_previous=D("68"), rsi_current=D("72"))).actions == ()


def test_market_rsi_exit_option():
    plan = _plan(parameters={"rsi_exit_order": "market_after_close"})
    (action,) = _manage(plan, _market(rsi_previous=D("68"), rsi_current=D("71"))).actions
    assert action.order_type is ExitOrderType.MARKET and action.limit_price is None


def test_cluster_exit_wins_over_rsi_on_the_same_bar():
    (action,) = _manage(_plan(), _market(cluster_label="DD1", rsi_previous=D("68"), rsi_current=D("71"))).actions
    assert action.reason == "cluster-label-exit" and action.order_type is ExitOrderType.MARKET


def test_missing_cluster_bar_keeps_rsi_exit():
    market = _market(cluster_state="missing", cluster_label=None, rsi_previous=D("68"), rsi_current=D("71.5"))
    (action,) = _manage(_plan(), market).actions
    assert action.order_type is ExitOrderType.LIMIT


def test_no_position_no_action():
    assert _manage(_plan(), _market(cluster_label="SU1"), quantity=0).actions == ()


# --- трасса ---------------------------------------------------------------------------------------------
@pytest.mark.parametrize("market, reason", [
    (_market(cluster_label="SU1"), "cluster-label-exit"),
    (_market(rsi_previous=D("68"), rsi_current=D("71")), "rsi-cross-exit"),
    (_market(cluster_state="missing", cluster_label=None), "cluster-bar-missing"),
    (_market(), "no-exit"),
])
def test_manage_trace_reason_and_inputs(market, reason):
    plan = _plan()
    state = TradeState("trade-1", TradePhase.OPEN, 3, 2, D("102"), confirmed_stop=plan.stop_price)
    _, trace = ClusterExitsProfile().manage_with_trace(ManagementContext(plan, state, market))
    assert trace.algorithm == "profile.cluster_exits.manage" and trace.reason == reason
    assert trace.inputs["cluster_event_id"].value == market["cluster_event_id"]
    assert trace.inputs["rsi_previous"].value == market["rsi_previous"]
    assert trace.inputs["exit_labels"].value == ["SU1", "DD1"]


# --- входы кадра ------------------------------------------------------------------------------------------
def _frame(closes, **last):
    index = pd.date_range("2026-01-01 09:00", periods=len(closes), freq="5min", tz="UTC")
    frame = pd.DataFrame({"datetime": index, "open": closes, "high": [c + 1 for c in closes],
                          "low": [c - 1 for c in closes], "close": closes})
    for column in ("cluster_state", "cluster_label", "cluster_super", "cluster_quality", "cluster_revision",
                   "cluster_event_id"):
        frame[column] = pd.Series([None] * len(frame), dtype=object)
    for column, value in last.items():
        frame.at[frame.index[-1], column] = value
    return frame


def test_market_inputs_from_last_bar_and_rsi():
    closes = [100 + (i % 3) for i in range(20)]
    frame = _frame(closes, cluster_state="final", cluster_label="SU1", cluster_super=True, cluster_quality="ok",
                   cluster_event_id="cb-7")
    values = ClusterExitsProfile.market_inputs(frame, {"rsi_period": 14, "type": "cluster_exits"})
    rsi = RsiIndicator(period=14).compute(frame)["rsi"]
    assert values["cluster_state"] == "final" and values["cluster_label"] == "SU1" and values["cluster_super"] is True
    assert values["cluster_event_id"] == "cb-7" and values["cluster_open_time"].startswith("2026-01-01T10:35")
    assert values["rsi_previous"] == D(str(rsi.iloc[-2])) and values["rsi_current"] == D(str(rsi.iloc[-1]))


def test_market_inputs_without_cluster_columns_or_history():
    frame = _frame([100.0, 101.0, 102.0])[["datetime", "open", "high", "low", "close"]]
    values = ClusterExitsProfile.market_inputs(frame, {})
    assert values["cluster_state"] == "missing" and values["cluster_label"] is None
    assert values["rsi_previous"] is None and values["rsi_current"] is None


# --- описание, совместимость и справочник -------------------------------------------------------------------
def test_definition_needs_and_capabilities():
    definition = get_profile_definition("cluster_exits")
    assert definition.about.title == "Кластерный выход"
    assert definition.required_strategy_capabilities == {"cluster_extreme"}
    assert definition.needs == {"cluster_bars"} and definition.parameters is PARAMETERS
    assert exit_refusal("cluster_exits", "cluster_reversal") is None
    assert "ориентиры бара-экстремума" in exit_refusal("cluster_exits", "macd_rsi_stoch")


def test_catalog_profile_is_full_with_defaults():
    stored = check_profile("management", "cluster_exits_soft", "cluster_exits", {"exit_require_super": True})
    assert stored == {"type": "cluster_exits", **DEFAULTS, "exit_require_super": True}
    assert len(DEFAULTS) == 13 and DEFAULTS["exit_labels_long"] == ["SU1", "DD1"]
    assert DEFAULTS["stop_offset_ticks"] == 2 and DEFAULTS["rsi_exit_order"] == "limit_at_bar_extreme"


@pytest.mark.parametrize("parameters, text", [
    ({"exit_labels_long": ["SU4"]}, "неизвестные метки SU4"),
    ({"exit_labels_short": ["SD1", "SD1"]}, "не должны повторяться"),
    ({"exit_require_super": 1}, "true или false"),
    ({"rsi_overbought": 50}, "rsi_overbought"),
    ({"rsi_oversold": 50}, "rsi_oversold: меньше 50"),
    ({"rsi_exit_order": "close"}, "rsi_exit_order"),
    ({"buffer_ticks": 1}, "незнакомые ключи"),
])
def test_catalog_rejects_bad_parameters(parameters, text):
    with pytest.raises(CatalogError, match=text):
        check_profile("management", "cluster_exits_bad", "cluster_exits", parameters)


def test_parameter_schema_payload_for_api():
    payload = {item["name"]: item for item in PARAMETERS.payload()}
    assert payload["exit_labels_long"]["type"] == "labels" and payload["exit_labels_long"]["default"] == ["SU1", "DD1"]
    assert len(payload["exit_labels_long"]["choices"]) == 12
    assert payload["exit_require_super"]["type"] == "boolean"
    json.dumps(PARAMETERS.payload())


def test_management_warmup_counts_rsi():
    from src.history.warmup import management_requirement

    assert management_requirement({**DEFAULTS, "rsi_period": 30}) == 32
    assert management_requirement(DEFAULTS) == 16
    assert management_requirement({"atr_period": 14}) == 15            # прежние профили — как раньше
