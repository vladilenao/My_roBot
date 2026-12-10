"""Рыночное и лимитное закрытие (add-cluster-exits-profile, КБ7): команда, симулятор, менеджер, полный цикл."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

import pandas as pd
import pytest

from src.broker.journal_broker import JournalBroker
from src.broker.port import ExecutionStatus
from src.portfolio import ContractMeta, PositionManager
from src.strategies.contracts import Decision, SignalType
from src.trade_journal.storage import Storage
from src.trade_management.actions import (
    CloseTrade, EntryOrderType, ExitOrderType, MoveStop, OpenTrade, action_from_payload, action_payload,
)
from src.trade_management.manager import CONTOUR_CLOSE_ALL, TradeManager
from src.trade_management.models import CURRENT_ALGORITHM, CostSnapshot, ProfileSnapshot, TradePlan
from src.trade_management.profiles.base import PlanningContext
from src.trade_management.profiles.cluster_exits import PARAMETERS, ClusterExitsProfile
from src.trade_management.profiles.rules import prioritize_management_actions
from src.trade_management.models import TradePhase, TradeState

D = Decimal
NOW = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
META = ContractMeta("SiH7", 1, 100, 100, 100)
INSTRUMENT = SimpleNamespace(ticker="SiH7", short_name="Si")
DEFAULTS = PARAMETERS.normalize({})


def _plan(side="BUY"):
    direction = 1 if side == "BUY" else -1
    return TradePlan(
        "trade", "si-cluster", "SiH7", side, "signal", D(100), D(100 - direction * 4), (),
        ProfileSnapshot("cluster_exits", "1", {"type": "cluster_exits", **DEFAULTS}), NOW, timeframe="5m",
        algorithm_version=CURRENT_ALGORITHM, cost_snapshot=CostSnapshot(D(0), D(0)),
        entry_order_type=EntryOrderType.STOP, entry_expires_at=NOW + timedelta(minutes=10),
    )


def _entry(quantity=2):
    return OpenTrade("entry", "trade", 0, "entry", quantity, EntryOrderType.STOP, trigger_price=D(100))


def _limit(price, command="rsi", revision=1, reason="rsi-overbought-exit"):
    return CloseTrade(command, "trade", revision, reason, order_type=ExitOrderType.LIMIT, limit_price=D(price))


def _market(command="cluster", revision=1):
    return CloseTrade(command, "trade", revision, "cluster-label-exit", order_type=ExitOrderType.MARKET)


def _broker():
    broker = JournalBroker(None, PositionManager(initial_deposit=100000, max_risk_pct=2), [], clock=lambda: NOW)
    broker.set_contracts({"SiH7": META})
    return broker


def _bar(broker, values, minutes):
    """Бар симулятора — (open, low, high, close)."""
    broker.track_bar(NOW + timedelta(minutes=minutes), {"SiH7": values}, {"SiH7": META})
    return broker.drain_addressed_events()


def _fills(events):
    return [event for event in events if event.status in (ExecutionStatus.FILL, ExecutionStatus.PARTIAL)]


def _opened(side="BUY"):
    broker = _broker()
    broker.register_trade(_plan(side))
    broker.submit(_entry(), NOW)
    bar = (100.2, 99.8, 100.6, 100.4) if side == "BUY" else (99.8, 99.4, 100.2, 99.6)
    assert len(_fills(_bar(broker, bar, 1))) == 1
    return broker


# --- команда ------------------------------------------------------------------------------------------
def test_close_trade_validation():
    with pytest.raises(ValueError, match="limit_price"):
        CloseTrade("c", "trade", 0, "x", order_type=ExitOrderType.LIMIT)
    with pytest.raises(ValueError, match="limit_price"):
        CloseTrade("c", "trade", 0, "x", order_type=ExitOrderType.MARKET, limit_price=D(1))
    with pytest.raises(ValueError, match="limit_price"):
        CloseTrade("c", "trade", 0, "x", limit_price=D(1))
    assert CloseTrade("c", "trade", 0, "x", order_type="limit", limit_price=D(1)).is_limit


def test_close_payloads_round_trip_and_old_payload_unchanged():
    for action in (_limit("105.5"), _market()):
        assert action_from_payload(action_payload(action)) == action
    assert action_payload(_limit("105.5"))["limit_price"] == "105.5"
    old = CloseTrade("c", "trade", 0, "intraday-session-end")
    assert set(action_payload(old)) == {"command_id", "trade_id", "state_revision", "reason", "type"}
    assert action_from_payload({"type": "CloseTrade", "command_id": "c", "trade_id": "t", "state_revision": 0,
                                "reason": "x"}).order_type is None


def test_limit_close_does_not_displace_other_actions():
    state = TradeState("trade", TradePhase.OPEN, 1, 2, D(100))
    stop = MoveStop("m", "trade", 1, "x", D(97))
    assert prioritize_management_actions(state, (stop, _limit("105"))) == (stop, _limit("105"))
    assert prioritize_management_actions(state, (stop, _limit("105"), _market())) == (_market(),)


# --- симулятор ------------------------------------------------------------------------------------------
def test_market_close_fills_at_next_open():
    broker = _opened()
    assert broker.submit(_market(), NOW + timedelta(minutes=1)).status is ExecutionStatus.ACK
    (fill,) = _fills(_bar(broker, (101.2, 100.9, 101.5, 101.0), 2))
    assert fill.price == D("101.2") and fill.reference_kind == "market-exit"


def test_limit_close_waits_then_fills_at_limit():
    broker = _opened()
    ack = broker.submit(_limit("103"), NOW + timedelta(minutes=1))
    assert (ack.status, ack.reason) == (ExecutionStatus.ACK, "limit-waiting")
    assert _fills(_bar(broker, (101, 100.5, 102.9, 102), 2)) == []
    (fill,) = _fills(_bar(broker, (102.5, 102.1, 103, 102.8), 3))      # касание включается
    assert (fill.price, fill.filled_quantity, fill.reason) == (D(103), 2, "rsi-overbought-exit")
    assert (fill.reference_price, fill.reference_kind) == (D(103), "limit-exit")
    assert "trade" not in broker.manager.positions


def test_short_limit_close_on_low():
    broker = _opened("SELL")
    broker.submit(_limit("97", reason="rsi-oversold-exit"), NOW + timedelta(minutes=1))
    assert _fills(_bar(broker, (99, 97.1, 99.5, 97.5), 2)) == []
    (fill,) = _fills(_bar(broker, (97.5, 96.5, 97.8, 96.8), 3))
    assert fill.price == D(97)


def test_stop_wins_over_limit_in_the_same_bar():
    broker = _opened()
    broker.submit(_limit("103"), NOW + timedelta(minutes=1))
    events = _bar(broker, (100, 95.5, 103.5, 101), 2)
    # стоп пересчитан от средней 100.2 с прежним расстоянием 4 (общее правило) — 96.2
    assert [(event.reason, event.price) for event in _fills(events)] == [("protective", D("96.2"))]
    assert [(event.command_id, event.status, event.reason) for event in events
            if event.status is ExecutionStatus.CANCEL] == [("rsi", ExecutionStatus.CANCEL, "trade-closed")]
    assert _bar(broker, (104, 103, 105, 104), 3) == []


def test_market_close_cancels_resting_limit():
    broker = _opened()
    broker.submit(_limit("103"), NOW + timedelta(minutes=1))
    broker.submit(_market(revision=1), NOW + timedelta(minutes=2))
    events = _bar(broker, (103.2, 103, 103.6, 103.4), 3)
    assert [(event.command_id, event.price) for event in _fills(events)] == [("cluster", D("103.2"))]
    assert [event.reason for event in events if event.status is ExecutionStatus.CANCEL] == ["trade-closed"]


def test_new_limit_replaces_old_one():
    broker = _opened()
    broker.submit(_limit("103", command="rsi-1"), NOW + timedelta(minutes=1))
    broker.submit(_limit("104.5", command="rsi-2"), NOW + timedelta(minutes=2))
    events = broker.drain_addressed_events()
    assert [(event.command_id, event.reason) for event in events if event.status is ExecutionStatus.CANCEL] == [
        ("rsi-1", "exit-limit-replaced")]
    assert _fills(_bar(broker, (102, 101.5, 104, 103), 3)) == []
    (fill,) = _fills(_bar(broker, (104, 103.5, 104.5, 104.2), 4))
    assert (fill.command_id, fill.price) == ("rsi-2", D("104.5"))


# --- менеджер -----------------------------------------------------------------------------------------
@pytest.fixture
def storage(tmp_path):
    with Storage(tmp_path / "trades.sqlite3") as opened:
        yield opened


def _consume(manager, events):
    for event in events:
        manager.consume(event)


def _manager(storage, broker, now=NOW):
    clock = SimpleNamespace(value=now)
    manager = TradeManager(storage, broker, initial_balance=D(100000), clock=lambda: clock.value)
    return manager, clock


def _open_trade(storage):
    broker = _broker()
    manager, clock = _manager(storage, broker)
    assert manager.submit_plan(_plan(), _entry(), price_step=D(1), step_cost=D(100))
    manager.dispatch(NOW)
    _consume(manager, _bar(broker, (100.2, 99.8, 100.6, 100.4), 1))
    assert storage.load_trade("trade").state.quantity == 2
    return manager, broker, clock


def test_resting_limit_is_not_a_close_in_progress(storage):
    manager, broker, clock = _open_trade(storage)
    revision = storage.load_trade("trade").state.state_revision
    clock.value = NOW + timedelta(minutes=5)
    assert manager.submit_action(_limit("103", revision=revision))
    manager.dispatch(clock.value)
    row = storage.connection.execute("SELECT requested_price, status FROM orders WHERE command_id='rsi'").fetchone()
    assert row == ("103", "ACK")
    assert not manager._open_order("trade", "CLOSE")
    (close,) = manager.stop_contour(CONTOUR_CLOSE_ALL)          # остановка контура ставит своё закрытие
    assert isinstance(close, CloseTrade) and not close.is_limit
    assert manager._open_order("trade", "CLOSE")


def test_limit_close_survives_restart(storage, tmp_path):
    manager, broker, clock = _open_trade(storage)
    revision = storage.load_trade("trade").state.state_revision
    clock.value = NOW + timedelta(minutes=5)
    manager.submit_action(_limit("103", revision=revision))
    manager.dispatch(clock.value)
    _consume(manager, broker.drain_addressed_events())
    restarted = _broker()
    again, _ = _manager(storage, restarted, NOW + timedelta(minutes=6))
    again.restore()
    assert _fills(_bar(restarted, (101, 100.5, 102, 101.5), 6)) == []
    events = _bar(restarted, (102, 101.5, 103.2, 103), 7)
    (fill,) = _fills(events)
    assert (fill.command_id, fill.price) == ("rsi", D(103))
    _consume(again, events)
    assert storage.load_trade("trade", include_terminal=True).state.phase is TradePhase.CLOSED


# --- полный цикл ----------------------------------------------------------------------------------------
class _Inputs:
    """Крючок кадра сопровождения: колонки кластерного бара последней свечи (как ``ClusterBarInputs``)."""

    def __init__(self, label=None):
        self.label = label
        self.calls = []

    def enrich_frame(self, instrument, timeframe, frame, as_of):
        self.calls.append((timeframe, as_of))
        frame = frame.copy()
        frame["cluster_state"] = pd.Series(["missing"] * len(frame), index=frame.index, dtype=object)
        for column in ("cluster_label", "cluster_super", "cluster_quality", "cluster_revision", "cluster_event_id"):
            frame[column] = pd.Series([None] * len(frame), index=frame.index, dtype=object)
        if self.label is not None:
            last = frame.index[-1]
            frame.loc[last, ["cluster_state", "cluster_label", "cluster_super", "cluster_quality",
                             "cluster_revision", "cluster_event_id"]] = [
                "preliminary", self.label, False, "ok", "preliminary", "cb-99"]
        return frame


def _frame(closes, end):
    index = pd.date_range(end=pd.Timestamp(end) - pd.Timedelta(minutes=5), periods=len(closes), freq="5min")
    return pd.DataFrame({"datetime": index, "open": closes, "high": [c + 0.5 for c in closes],
                         "low": [c - 0.5 for c in closes], "close": closes})


def _cycle(storage, label, closes):
    """Стоп-вход ``cluster_reversal`` по плану профиля → сопровождение закрытого 5m-бара."""
    broker = _broker()
    manager, clock = _manager(storage, broker)
    inputs = _Inputs(label)
    manager.configure_management_inputs(inputs)
    decision = Decision(SignalType.BUY, 100.0, event_id="signal", available_at=pd.Timestamp(NOW),
                        idea_references={"extreme_low": 97.0, "extreme_high": 99.0,
                                         "extreme_time": "2026-01-01T09:50:00+00:00"})
    params = {"type": "cluster_exits", **DEFAULTS}
    plan = ClusterExitsProfile().plan(PlanningContext("trade", "si-cluster", "SiH7", decision,
                                                      ProfileSnapshot("cluster_exits", "1", params),
                                                      {"price_step": "1", "algorithm_version": CURRENT_ALGORITHM}))
    from dataclasses import replace
    plan = replace(plan, timeframe="5m", entry_expires_at=NOW + timedelta(minutes=10))
    assert plan.stop_price == D(95)
    assert manager.submit_plan(plan, _entry(), price_step=D(1), step_cost=D(100))
    manager.dispatch(NOW)
    _consume(manager, _bar(broker, (99.8, 99.5, 100.6, 100.4), 1))
    clock.value = NOW + timedelta(minutes=5)
    actions = manager.manage(INSTRUMENT, [], _frame(closes, clock.value), None, timeframe="5m", now=clock.value)
    manager.dispatch(clock.value)
    _consume(manager, broker.drain_addressed_events())
    return manager, broker, clock, inputs, actions


FLAT = [100.0, 100.5] * 10


def test_full_cycle_cluster_label_exit(storage):
    manager, broker, clock, inputs, actions = _cycle(storage, "SU1", FLAT)
    (action,) = actions
    assert action.reason == "cluster-label-exit" and action.order_type is ExitOrderType.MARKET
    assert inputs.calls == [("5m", clock.value)]
    events = _bar(broker, (100.7, 100.3, 101, 100.8), 6)
    (fill,) = _fills(events)
    assert fill.price == D("100.7")
    _consume(manager, events)
    trade = storage.load_trade("trade", include_terminal=True)
    assert trade.state.phase is TradePhase.CLOSED
    reason, = storage.connection.execute(
        "SELECT reason FROM calculations WHERE algorithm='profile.cluster_exits.manage'").fetchone()
    assert reason == "cluster-label-exit"
    state = storage.connection.execute("SELECT profile_state_json FROM trades WHERE trade_id='trade'").fetchone()[0]
    assert '"exit_cluster_event_id": "cb-99"' in state


def test_full_cycle_rsi_limit_exit(storage):
    closes = FLAT[:-2] + [100.0, 105.0]     # боковик, затем рывок: RSI(14) 49.5 → 71.5, пересёк 70 насквозь
    manager, broker, clock, inputs, actions = _cycle(storage, None, closes)
    (action,) = actions
    assert action.reason == "rsi-overbought-exit" and action.limit_price == D("105.5")
    assert _fills(_bar(broker, (104, 103.5, 105, 104.5), 6)) == []
    events = _bar(broker, (105, 104.8, 105.6, 105.4), 7)
    (fill,) = _fills(events)
    assert fill.price == D("105.5")
    _consume(manager, events)
    assert storage.load_trade("trade", include_terminal=True).state.phase is TradePhase.CLOSED
    reason, = storage.connection.execute(
        "SELECT reason FROM calculations WHERE algorithm='profile.cluster_exits.manage'").fetchone()
    assert reason == "rsi-cross-exit"


def test_full_cycle_stop_exit(storage):
    manager, broker, clock, inputs, actions = _cycle(storage, "SU2", FLAT)
    assert actions == ()
    events = _bar(broker, (99, 94.5, 99.2, 95), 6)
    assert [(event.reason, event.price) for event in _fills(events)] == [("protective", D(95))]
    _consume(manager, events)
    assert storage.load_trade("trade", include_terminal=True).state.phase is TradePhase.CLOSED


def test_management_needs_only_for_cluster_profile(storage):
    manager, broker, clock, inputs, actions = _cycle(storage, None, FLAT)
    assert manager.management_needs("SiH7", "5m") == {"cluster_bars"}
    assert manager.management_needs("SiH7", "15m") == frozenset()
    assert manager.management_needs("BRF7", "5m") == frozenset()
