"""Вход стоп-заявкой (add-cluster-reversal-strategy): команда, план, менеджер, симулятор, брокер контура."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pandas as pd
import pytest

from src.broker.journal_broker import JournalBroker
from src.broker.port import ExecutionStatus
from src.portfolio import ContractMeta, PositionManager
from src.strategies.contracts import Decision, EntryCondition, SignalType
from src.trade_journal.storage import Storage
from src.trade_management.actions import EntryOrderType, OpenTrade, action_from_payload, action_payload
from src.trade_management.manager import TradeManager, _entry_overdue, _plan_payload, stop_entry_signal
from src.trade_management.models import CURRENT_ALGORITHM, CostSnapshot, ProfileSnapshot, TargetPlan, TradePlan

D = Decimal
NOW = datetime(2026, 1, 1, 10, tzinfo=timezone.utc)
EXPIRES = NOW + timedelta(minutes=5)
META = ContractMeta("instrument", 1, 100, 100, 100)


def _plan(side="BUY", expires=EXPIRES):
    direction = 1 if side == "BUY" else -1
    return TradePlan(
        "trade", "assignment", "instrument", side, "signal", D(100), D(100 - direction * 4),
        (TargetPlan("tp-1", D(100 + direction * 4), D("0.5")),
         TargetPlan("tp-2", D(100 + direction * 8), D("0.5"))),
        ProfileSnapshot("levels_rr", "1", {}), NOW, timeframe="5m",
        algorithm_version=CURRENT_ALGORITHM, cost_snapshot=CostSnapshot(D(0), D(0)),
        entry_order_type=EntryOrderType.STOP, entry_expires_at=expires,
    )


def _action(quantity=2):
    return OpenTrade("entry", "trade", 0, "entry", quantity, EntryOrderType.STOP, trigger_price=D(100))


def _broker():
    broker = JournalBroker(None, PositionManager(initial_deposit=100000, max_risk_pct=2), [], clock=lambda: NOW)
    broker.set_contracts({"instrument": META})
    return broker


def _bar(broker, values, minutes=1):
    """Бар симулятора — (open, low, high, close)."""
    broker.track_bar(NOW + timedelta(minutes=minutes), {"instrument": values}, {"instrument": META})
    return broker.drain_addressed_events()


def _fills(events):
    return [event for event in events if event.status in (ExecutionStatus.FILL, ExecutionStatus.PARTIAL)]


# --- команда и план ---------------------------------------------------------------------------------
def test_stop_action_needs_trigger_and_no_limit():
    with pytest.raises(ValueError, match="trigger_price"):
        OpenTrade("entry", "trade", 0, "entry", 1, EntryOrderType.STOP)
    with pytest.raises(ValueError, match="limit_price"):
        OpenTrade("entry", "trade", 0, "entry", 1, EntryOrderType.STOP, D(100), D(100))
    with pytest.raises(ValueError, match="trigger_price"):
        OpenTrade("entry", "trade", 0, "entry", 1, EntryOrderType.LIMIT, D(100), D(100))


def test_stop_action_round_trips_through_outbox_payload():
    payload = action_payload(_action())
    assert payload["order_type"] == "stop" and payload["trigger_price"] == "100"
    assert action_from_payload(payload) == _action()


def test_old_action_payloads_are_unchanged():
    limit = OpenTrade("entry", "trade", 0, "entry", 1, EntryOrderType.LIMIT, D(100))
    assert "trigger_price" not in action_payload(limit)
    market = OpenTrade("entry", "trade", 0, "entry", 1)
    assert set(action_payload(market)) == {"command_id", "trade_id", "state_revision", "reason", "quantity", "type"}


def test_stop_plan_needs_expiry_and_keeps_it_in_payload():
    with pytest.raises(ValueError, match="entry_expires_at"):
        _plan(expires=None)
    assert _plan_payload(_plan())["entry_expires_at"] == EXPIRES.isoformat()
    limit = replace(_plan(), entry_order_type=EntryOrderType.LIMIT, entry_expires_at=None)
    assert "entry_expires_at" not in _plan_payload(limit)


def test_entry_overdue_uses_stop_expiry():
    plan = _plan()
    assert not _entry_overdue(plan, NOW, EXPIRES - timedelta(seconds=1))
    assert _entry_overdue(plan, NOW, EXPIRES)
    assert _entry_overdue(_plan_payload(plan) | {"timeframe": "5m"}, NOW, EXPIRES)
    limit = replace(plan, entry_order_type=EntryOrderType.LIMIT, entry_expires_at=None)
    assert not _entry_overdue(limit, NOW, NOW + timedelta(minutes=30))   # 5m — час


@pytest.mark.parametrize("side, price, ticks, expected", [
    (SignalType.BUY, 101.5, 2, 102.0), (SignalType.BUY, 101.6, 0, 101.75), (SignalType.SELL, 99.6, 1, 99.25),
    (SignalType.SELL, 99.5, 0, 99.5)])
def test_trigger_price_from_reference_and_offset(side, price, ticks, expected):
    entry = EntryCondition("stop", ticks, pd.Timestamp(EXPIRES))
    decision = Decision(side, price, entry=entry)
    assert stop_entry_signal(decision, D("0.25")).price == expected


# --- симулятор ----------------------------------------------------------------------------------------
def test_breakout_inside_bar_fills_at_trigger():
    broker = _broker()
    broker.register_trade(_plan())
    ack = broker.submit(_action(), NOW)
    assert ack.status is ExecutionStatus.ACK
    fills = _fills(_bar(broker, (99.6, 99.2, 100.3, 100.1)))
    assert len(fills) == 1 and fills[0].price == 100


def test_gap_through_trigger_fills_at_open():
    broker = _broker()
    broker.register_trade(_plan())
    broker.submit(_action(), NOW)
    fills = _fills(_bar(broker, (100.4, 100.2, 101, 100.8)))
    assert len(fills) == 1 and fills[0].price == D("100.4")


def test_unreached_stop_waits_and_fills_once():
    broker = _broker()
    broker.register_trade(_plan())
    broker.submit(_action(), NOW)
    assert _fills(_bar(broker, (99.5, 99.2, 99.9, 99.8))) == []
    assert len(_fills(_bar(broker, (99.8, 99.6, 100, 99.9), minutes=2))) == 1   # касание включается
    assert _fills(_bar(broker, (100.5, 100.2, 101, 100.9), minutes=3)) == []
    assert broker.manager.positions["trade"].qty == 2


def test_stop_expires_without_breakout():
    broker = _broker()
    broker.register_trade(_plan())
    broker.submit(_action(), NOW)
    for minute in range(1, 5):
        assert _fills(_bar(broker, (99.5, 99.2, 99.9, 99.8), minutes=minute)) == []
    events = _bar(broker, (99.5, 99.2, 100.5, 99.8), minutes=5)
    assert _fills(events) == []
    assert [(event.status, event.reason) for event in events] == [(ExecutionStatus.CANCEL, "entry-timeout")]


def test_sell_stop_mirrors():
    plan = _plan("SELL")
    broker = _broker()
    broker.register_trade(plan)
    broker.submit(_action(), NOW)
    assert _fills(_bar(broker, (100.4, 100.1, 100.8, 100.3))) == []
    fills = _fills(_bar(broker, (100.2, 99.7, 100.4, 99.9), minutes=2))
    assert len(fills) == 1 and fills[0].price == 100


def test_protective_stop_on_the_fill_bar_wins_over_targets():
    broker = _broker()
    broker.register_trade(_plan())
    broker.submit(_action(), NOW)
    # пробой 100 внутри бара, тот же бар достиг цели 104 и стопа 96: цели не доказаны, стоп — консервативно
    events = _bar(broker, (99.6, 95.5, 104.5, 100))
    assert [(event.reason, event.price) for event in _fills(events)] == [("entry", D(100)), ("protective", D(96))]


def test_manager_submits_stop_entry_with_trigger(tmp_path):
    broker = _broker()
    with Storage(tmp_path / "trades.sqlite3") as storage:
        manager = TradeManager(storage, broker, initial_balance=D(100000))
        manager.submit_plan(_plan(), _action(), price_step=D(1), step_cost=D(100))
        manager.dispatch(NOW)
        recovered = storage.load_trade("trade")
        assert recovered.plan.entry_order_type is EntryOrderType.STOP
        assert recovered.plan.entry_expires_at == EXPIRES
        for event in _bar(broker, (99.6, 99.2, 100.3, 100.1)):
            manager.consume(event)
        assert storage.load_trade("trade").state.quantity == 2


def test_stop_entry_composition_follows_contour_features():
    """КБ7б: стоп-вход принимают контуры с умением ``stop_entry`` (Т-Инвест), «Счёт Финам» — отказ с названием."""
    from src.broker_contour.bindings import stop_entry_refusal, unknown_bindings

    catalog = {"si-cluster": {"id": "si-cluster", "strategy": "cluster_reversal"},
               "si-ma": {"id": "si-ma", "strategy": "ma_cloud_rsi_macd"}}
    assert unknown_bindings(["si-cluster", "si-ma"], catalog, "sandbox") == []
    assert unknown_bindings(["si-cluster", "si-ma"], catalog, "account") == []
    assert unknown_bindings(["si-cluster", "si-ma"], catalog, "finam") == [
        ("si-cluster", stop_entry_refusal("Счёт Финам"))]
    assert stop_entry_refusal("Счёт Финам") == "Вход стоп-заявкой на контуре «Счёт Финам» пока не поддерживается."


def test_cluster_exits_composition_follows_contour_features():
    """КБ7б: профиль ``cluster_exits`` (лимит выхода) — только на контуре с умением ``limit_exit``."""
    from src.broker_contour.bindings import limit_exit_refusal, unknown_bindings

    class Cards(dict):
        def management_type(self, name):
            return {"cluster_soft": "cluster_exits"}.get(name, name)

    catalog = Cards({"si-ma": {"id": "si-ma", "strategy": "ma_cloud_rsi_macd", "management": "cluster_soft"},
                     "si-levels": {"id": "si-levels", "strategy": "ma_cloud_rsi_macd", "management": "levels_rr"}})
    assert unknown_bindings(["si-ma", "si-levels"], catalog, "sandbox") == []
    assert unknown_bindings(["si-ma", "si-levels"], catalog, "finam") == [("si-ma", limit_exit_refusal("Счёт Финам"))]
    plain = {"si-x": {"id": "si-x", "strategy": "ma_cloud_rsi_macd", "management": "cluster_exits"}}
    assert unknown_bindings(["si-x"], plain, "finam") == [("si-x", limit_exit_refusal("Счёт Финам"))]
    assert unknown_bindings(["si-x"], plain, "account") == []
