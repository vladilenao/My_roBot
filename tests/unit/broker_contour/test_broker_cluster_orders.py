"""КБ7б (add-broker-stop-entry-and-exits): стоп-вход, рыночный выход сразу и лимит выхода у брокера контура.

Брокер — заглушка ``FakeApi`` за адаптером Т-Инвест; ни одной заявки в сеть.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

from src.broker.port import ExecutionStatus
from src.broker_contour.broker import ExitPolicy
from src.broker_contour.orders import CANCELLED, TRIGGERED, OrderLedger, order_key
from src.broker_contour.port import OrderFailure
from src.broker_contour.stops import StopLedger
from src.events.types import EventType
from src.trade_management.actions import CancelEntry, CloseTrade, EntryOrderType, ExitOrderType, OpenTrade
from tests.unit.broker_contour.fake_api import NG, NG_META, NOW, Clock, FakeApi, live_broker
from tests.unit.broker_contour.test_tinvest_broker import _plan

D = Decimal
TRIGGER = D("2.860")
EXPIRES = NOW + timedelta(minutes=20)
TRADE = "trade-ng-1"


def _stop_plan(trade_id=TRADE):
    """План стоп-входа: ориентир — цена срабатывания (КБ6), стоп — на 0.033 ниже, целей нет (как у cluster_exits)."""
    return replace(_plan(trade_id), reference_entry=TRIGGER, stop_price=TRIGGER - D("0.033"), targets=(),
                   entry_order_type=EntryOrderType.STOP, entry_expires_at=EXPIRES)


class Harness:
    def __init__(self, tmp_path, *, journal=None, api=None, clock=None, features=None):
        self.api, self.clock, self.published = api or FakeApi(), clock or Clock(), []
        self.journal = set() if journal is None else journal
        self.outcomes: list[tuple[bool, str]] = []
        self.ledger = OrderLedger(tmp_path / "broker.sqlite3")
        self.stops = StopLedger(self.ledger)
        extra = {} if features is None else {"features": features}
        self.broker = live_broker(self.api, self.ledger, contour="sandbox",
                                  policy=ExitPolicy(5, 15, 2, 60, stop_place_secs=30),
                                  publish=self.published.append, journal_has=self.journal.__contains__,
                                  clock=self.clock, stops=self.stops,
                                  order_outcome=lambda ok, reason: self.outcomes.append((ok, reason)), **extra)
        self.broker.set_contracts({NG: NG_META})
        self.broker.set_names({NG: "NG-12.26"})

    def drain(self):
        events = self.broker.drain_addressed_events()
        self.journal.update(event.execution_id for event in events)
        return events

    def service(self, seconds: float = 0):
        self.broker.service(self.clock.advance(seconds))

    def stop_entry(self, lots=2, trade_id=TRADE):
        self.broker.register_trade(_stop_plan(trade_id))
        action = OpenTrade(f"{trade_id}:entry", trade_id, 0, "signal", lots, EntryOrderType.STOP,
                           trigger_price=TRIGGER)
        return action, self.broker.submit(action, self.clock())

    def filled(self, lots=2, price="2.846"):
        """Открытая сделка без целей лимитным входом, стоп у брокера поставлен."""
        plan = replace(_plan(TRADE), targets=())
        self.broker.register_trade(plan)
        action = OpenTrade(f"{TRADE}:entry", TRADE, 0, "signal", lots, EntryOrderType.LIMIT, D("2.8457"))
        self.broker.submit(action, self.clock())
        self.broker.ingest(self.api.fill(order_key(action.command_id), lots, price))
        self.drain()
        self.service()
        return action

    def post_stops(self):
        return [call for call in self.api.calls if call[0] == "post_stop"]

    def kinds(self):
        return [event.get("kind") for event in self.published if event.type is EventType.BROKER_ORDER]

    def exit_limit_rows(self):
        return self.ledger.orders(trade_id=TRADE, kinds=("exit_limit",))


# --- стоп-вход --------------------------------------------------------------------------------------------
def test_stop_entry_posts_broker_stop_with_expiry(tmp_path):
    h = Harness(tmp_path)
    action, answer = h.stop_entry()
    assert (answer.status, answer.reason) == (ExecutionStatus.ACK, "accepted")
    key = order_key(action.command_id)
    assert h.post_stops() == [("post_stop", key, "BUY", 2, TRIGGER)]
    assert h.api.stop_expiry[key] == EXPIRES
    row = h.ledger.get(key)
    assert (row.kind, row.order_type, row.state, row.price) == ("entry", "stop", "accepted", TRIGGER)
    assert [r.key for r in h.broker.entry_stops()] == [key]
    assert h.outcomes == [(True, "")]
    assert h.api.posts() == []                                  # обычной заявки нет
    assert "sent" in h.kinds()
    again = h.broker.submit(action, h.clock())                  # повторная доставка той же команды
    assert again.status is ExecutionStatus.ACK and len(h.post_stops()) == 1


def test_stop_entry_trigger_from_stream_opens_trade_and_places_protective_stop(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    stop_id = h.api.stop_keys[order_key(action.command_id)]
    report = h.api.trigger(stop_id, "2.861")                    # порождённая рыночная заявка без нашего ключа
    assert h.broker.ingest(report) is False                     # чужая — ждёт опроса стоп-заявок
    h.service(3)
    assert h.ledger.get(order_key(action.command_id)).state == TRIGGERED
    events = h.drain()
    assert [(e.status, e.filled_quantity, e.price, e.reason, e.reference_price, e.command_id) for e in events] == [
        (ExecutionStatus.FILL, 2, D("2.861"), "stop-fill", TRIGGER, action.command_id)]
    assert h.broker.trade_state(TRADE).position == 2
    assert "entry_stop_triggered" in h.kinds()
    h.service(1)
    assert [(r.side, r.lots) for r in h.api.active_stops()] == [("SELL", 2)]     # защитный стоп
    assert h.broker.entry_stops() == []


def test_stop_entry_trigger_without_stream_found_by_exchange_number(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    h.api.trigger(h.api.stop_keys[order_key(action.command_id)], "2.862")
    h.service(61)                                               # плановый опрос: сработала
    h.service(1)                                                # сделки — GetOrderState по номеру биржи
    events = h.drain()
    assert [(e.filled_quantity, e.price, e.reason) for e in events] == [(2, D("2.862"), "stop-fill")]
    assert any(call[0] == "exchange-state" for call in h.api.calls)
    assert h.broker.trade_state(TRADE).position == 2


def test_stop_entry_level_already_passed_goes_market(tmp_path):
    h = Harness(tmp_path)
    h.api.prices[NG] = D("2.870")
    action, answer = h.stop_entry()
    assert answer.status is ExecutionStatus.ACK and h.post_stops() == []
    assert [(c[1], c[3], c[4]) for c in h.api.posts()] == [("market", "BUY", 2)]
    assert "entry_level_passed" in h.kinds()
    h.broker.ingest(h.api.fill(order_key(action.command_id), 2, "2.871"))
    events = h.drain()
    assert [(e.reason, e.reference_price, e.price) for e in events] == [("stop-fill", TRIGGER, D("2.871"))]


def test_stop_entry_out_of_band_rejected_without_call(tmp_path):
    h = Harness(tmp_path)
    h.api.band = (D("2.5"), D("2.855"))
    _, answer = h.stop_entry()
    assert (answer.status, answer.reason) == (ExecutionStatus.REJECT, "price-out-of-band")
    assert h.post_stops() == []


def test_cancel_entry_removes_broker_stop(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    cancel = CancelEntry("cancel-1", TRADE, 1, "entry-timeout")
    assert h.broker.submit(cancel, h.clock()).status is ExecutionStatus.ACK
    assert ("cancel_stop", h.api.stop_keys[order_key(action.command_id)]) in h.api.calls
    events = h.drain()
    assert sorted((e.command_id, e.status, e.reason) for e in events) == [
        ("cancel-1", ExecutionStatus.CANCEL, "entry-timeout"),
        (action.command_id, ExecutionStatus.CANCEL, "entry-timeout")]
    assert h.api.active_stops() == []


def test_fill_before_cancel_is_entry(tmp_path):
    """Стоп-вход сработал, снятие опоздало: сделки проводятся входом, сделка продолжается."""
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    stop_id = h.api.stop_keys[order_key(action.command_id)]
    report = h.api.trigger(stop_id, "2.861")
    h.broker.submit(CancelEntry("cancel-1", TRADE, 1, "entry-timeout"), h.clock())   # снятие: «не найдена»
    h.broker.ingest(report)
    h.service(3)
    events = h.drain()
    assert [(e.status, e.filled_quantity) for e in events if e.command_id == action.command_id] == [
        (ExecutionStatus.FILL, 2)]
    assert h.broker.trade_state(TRADE).position == 2


def test_broker_expiry_cancels_entry(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    stop_id = h.api.stop_keys[order_key(action.command_id)]
    h.api.stops[stop_id] = replace(h.api.stops[stop_id], status="expired")
    h.service(61)
    events = h.drain()
    assert [(e.command_id, e.status, e.reason) for e in events] == [
        (action.command_id, ExecutionStatus.CANCEL, "entry-timeout")]
    assert "entry_stop_expired" in h.kinds()


def test_lost_answer_is_not_reposted_and_found_by_search(tmp_path):
    h = Harness(tmp_path)
    h.api.stop_failures.append("accepted-lost")
    action, answer = h.stop_entry()
    assert (answer.status, answer.reason) == (ExecutionStatus.ACK, "broker-unknown")
    assert h.broker.in_flight_instruments() == {NG}
    h.service(3)
    row = h.ledger.get(order_key(action.command_id))
    assert row.state == "accepted" and row.broker_order_id == h.api.stop_keys[row.key]
    assert len(h.post_stops()) == 1


def test_lost_answer_not_found_for_ten_minutes_is_undelivered(tmp_path):
    h = Harness(tmp_path)
    h.api.stop_failures.append("accepted-lost-hidden")
    action, _ = h.stop_entry()
    h.service(3)
    h.service(5 * 60)
    assert h.drain() == [] and h.ledger.get(order_key(action.command_id)).state == "unknown"
    h.service(5 * 60)
    events = h.drain()
    assert [(e.command_id, e.status, e.reason) for e in events] == [
        (action.command_id, ExecutionStatus.CANCEL, "entry-undelivered")]
    assert len(h.post_stops()) == 1                              # тем же ключом не повторялась


def test_broker_reject_counts_as_entry_reject(tmp_path):
    h = Harness(tmp_path)
    h.api.stop_failures.append(OrderFailure("rejected", "INVALID_ARGUMENT", "30042"))
    _, answer = h.stop_entry()
    assert (answer.status, answer.reason) == (ExecutionStatus.REJECT, "broker:30042")
    assert h.outcomes == [(False, "broker:30042")]


def test_restart_does_not_repost_live_stop_entry(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    h.ledger.close()
    h2 = Harness(tmp_path, journal=h.journal, api=h.api, clock=h.clock)
    h2.broker.register_trade(_stop_plan())
    h2.broker.recover(h2.clock())
    again = h2.broker.submit(action, h2.clock())                # outbox доставляет команду снова
    assert again.status is ExecutionStatus.ACK and len(h2.post_stops()) == 1
    assert h2.ledger.get(order_key(action.command_id)).state == "accepted"


def test_stop_entry_triggered_while_down_is_entered_before_first_tick(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    h.api.trigger(h.api.stop_keys[order_key(action.command_id)], "2.861")
    h.ledger.close()
    h2 = Harness(tmp_path, journal=h.journal, api=h.api, clock=h.clock)
    h2.broker.register_trade(_stop_plan())
    h2.broker.recover(h2.clock())
    events = h2.drain()
    assert [(e.command_id, e.filled_quantity, e.reason) for e in events] == [(action.command_id, 2, "stop-fill")]


def test_features_missing_reject_without_call(tmp_path):
    h = Harness(tmp_path, features=frozenset())
    _, answer = h.stop_entry()
    assert (answer.status, answer.reason) == (ExecutionStatus.REJECT, "stop-entry-unsupported")
    assert h.post_stops() == [] and h.api.posts() == []
    h2 = Harness(tmp_path / "second", features=frozenset())
    h2.filled()
    limit = CloseTrade("rsi", TRADE, 1, "rsi-overbought-exit", order_type=ExitOrderType.LIMIT, limit_price=D("2.9"))
    answer = h2.broker.submit(limit, h2.clock())
    assert (answer.status, answer.reason) == (ExecutionStatus.REJECT, "limit-exit-unsupported")
    assert [(r.side, r.lots) for r in h2.api.active_stops()] == [("SELL", 2)]


# --- рыночный выход сразу ----------------------------------------------------------------------------------
def test_market_close_removes_stop_then_posts_market(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    stop_id = h.api.active_stops()[0].stop_order_id
    market = CloseTrade("cluster", TRADE, 1, "cluster-label-exit", order_type=ExitOrderType.MARKET)
    assert h.broker.submit(market, h.clock()).reason == "exit-accepted"
    assert h.api.posts("market") == []                           # стоп ещё стоит
    h.service(1)
    cancel_at = h.api.calls.index(("cancel_stop", stop_id))
    market_posts = [i for i, c in enumerate(h.api.calls) if c[0] == "post" and c[1] == "market"]
    assert len(market_posts) == 1 and market_posts[0] > cancel_at
    assert [(c[3], c[4]) for c in h.api.posts("market")] == [("SELL", 2)]
    assert len(h.api.posts("limit")) == 1                        # только лимит входа: перевыставлений нет
    h.broker.ingest(h.api.fill(h.api.posts("market")[0][2], 2, "2.880"))
    events = h.drain()
    assert [(e.status, e.reason, e.reference_kind) for e in events] == [
        (ExecutionStatus.FILL, "cluster-label-exit", "market-exit")]
    assert "emergency_market" not in h.kinds() and "requoted" not in h.kinds()


def test_market_close_remainder_after_partial_goes_new_key(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(CloseTrade("cluster", TRADE, 1, "cluster-label-exit", order_type=ExitOrderType.MARKET),
                    h.clock())
    h.service(1)
    first = h.api.posts("market")[0][2]
    h.broker.ingest(h.api.fill(first, 1, "2.880"))
    h.broker.ingest(h.api.cancelled(first))                     # остаток снят биржей
    h.drain()
    h.service(1)
    posts = h.api.posts("market")
    assert len(posts) == 2 and posts[1][2] != first and posts[1][4] == 1


def test_market_close_closed_market_waits_without_alarm(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.api.failures.append(OrderFailure("market_closed", "FAILED_PRECONDITION", "30079"))
    h.broker.submit(CloseTrade("cluster", TRADE, 1, "cluster-label-exit", order_type=ExitOrderType.MARKET),
                    h.clock())
    h.service(1)
    assert "exit_rejected" not in h.kinds()
    h.service(60)
    assert len(h.api.posts("market")) == 1                       # без расписания — не раньше чем через 5 минут
    h.service(5 * 60)
    assert len(h.api.posts("market")) == 2


# --- лимит выхода ------------------------------------------------------------------------------------------
def _limit(command="rsi-1", price="2.900", reason="rsi-overbought-exit"):
    return CloseTrade(command, TRADE, 1, reason, order_type=ExitOrderType.LIMIT, limit_price=D(price))


def test_exit_limit_beside_full_stop(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    answer = h.broker.submit(_limit(), h.clock())
    assert (answer.status, answer.reason) == (ExecutionStatus.ACK, "limit-waiting")
    rows = h.exit_limit_rows()
    assert [(r.side, r.lots, r.price, r.order_type) for r in rows] == [("SELL", 2, D("2.900"), "limit")]
    assert [(r.side, r.lots) for r in h.api.active_stops()] == [("SELL", 2)]
    h.service(30)
    assert len(h.exit_limit_rows()) == 1                         # не перевыставляется по времени


def test_exit_limit_partial_fill_keeps_rest_and_resizes_stop(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    key = h.exit_limit_rows()[0].key
    h.broker.ingest(h.api.fill(key, 1, "2.900"))
    events = h.drain()
    assert [(e.status, e.filled_quantity, e.reason, e.reference_price, e.reference_kind) for e in events] == [
        (ExecutionStatus.PARTIAL, 1, "rsi-overbought-exit", D("2.900"), "limit-exit")]
    h.service(1)
    h.service(1)
    assert [(r.side, r.lots) for r in h.api.active_stops()] == [("SELL", 1)]
    assert len(h.exit_limit_rows()) == 1                         # остаток заявки ждёт
    h.broker.ingest(h.api.fill(key, 1, "2.900"))
    events = h.drain()
    assert [(e.status, e.filled_quantity) for e in events] == [(ExecutionStatus.FILL, 1)]
    h.service(1)
    assert h.drain() == []                                       # без CANCEL trade-closed: лимит исполнился сам


def test_new_crossing_replaces_limit_after_cancel_confirmed(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    old = h.exit_limit_rows()[0]
    h.broker.submit(_limit("rsi-2", "2.950"), h.clock())
    assert ("cancel", old.broker_order_id) in h.api.calls
    assert len(h.exit_limit_rows()) == 1                         # новая — только после подтверждения снятия
    h.broker.ingest(h.api.cancelled(old.key))
    h.service(1)
    rows = h.exit_limit_rows()
    assert [(r.command_id, r.price, r.live) for r in rows] == [("rsi-1", D("2.900"), False), ("rsi-2", D("2.950"), True)]
    events = h.drain()
    assert [(e.command_id, e.status, e.reason) for e in events] == [
        ("rsi-1", ExecutionStatus.CANCEL, "exit-limit-replaced")]


def test_stop_trigger_cancels_limit_and_closes_without_reversal(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    limit_row = h.exit_limit_rows()[0]
    stop_id = h.api.active_stops()[0].stop_order_id
    report = h.api.trigger(stop_id, "2.812")
    h.broker.ingest(report)
    h.service(3)
    assert ("cancel", limit_row.broker_order_id) in h.api.calls
    h.broker.ingest(h.api.cancelled(limit_row.key))
    h.service(1)
    events = h.drain()
    assert h.broker.trade_state(TRADE).position == 0
    h.service(1)                                                 # сделка закрыта — лимит команды снимается итогом
    events += h.drain()
    assert ("rsi-1", ExecutionStatus.CANCEL, "trade-closed") in [(e.command_id, e.status, e.reason) for e in events]
    sells = sum(e.filled_quantity for e in events if e.status in (ExecutionStatus.FILL, ExecutionStatus.PARTIAL))
    assert sells == 2
    h.service(1)
    assert len(h.exit_limit_rows()) == 1 and h.api.posts("market") == []


def test_market_close_cancels_limit_first(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    limit_row = h.exit_limit_rows()[0]
    h.broker.submit(CloseTrade("cluster", TRADE, 1, "cluster-label-exit", order_type=ExitOrderType.MARKET),
                    h.clock())
    h.service(1)
    assert h.api.posts("market") == []                           # лимит ещё не снят — сумма выходов > остатка
    h.broker.ingest(h.api.cancelled(limit_row.key))
    h.service(1)
    assert [(c[3], c[4]) for c in h.api.posts("market")] == [("SELL", 2)]
    h.broker.ingest(h.api.fill(h.api.posts("market")[0][2], 2, "2.870"))
    events = h.drain()
    h.service(1)
    events += h.drain()
    assert ("rsi-1", ExecutionStatus.CANCEL, "trade-closed") in [(e.command_id, e.status, e.reason) for e in events]


def test_limit_removed_by_broker_at_day_end_is_reposted(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    first = h.exit_limit_rows()[0]
    h.broker.ingest(h.api.cancelled(first.key))                 # конец дня: брокер снял без исполнения
    h.service(1)
    rows = h.exit_limit_rows()
    assert len(rows) == 2 and rows[1].live and rows[1].key != first.key and rows[1].lots == 2
    assert h.drain() == []                                       # команда лимита жива: CANCEL нет


def test_limit_restored_after_restart_without_second_order(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    action = _limit()
    h.broker.submit(action, h.clock())
    h.ledger.close()
    h2 = Harness(tmp_path, journal=h.journal, api=h.api, clock=h.clock)
    plan = replace(_plan(TRADE), targets=())
    state = SimpleNamespace(quantity=2, average_price=D("2.846"), target_prices={}, confirmed_stop=D("2.813"))
    h2.broker.register_trade(plan)
    h2.broker.resume_trade(SimpleNamespace(plan=plan, state=state, entry_quantity=2, target_filled={},
                                           pending_increases=(),
                                           pending_exits=(SimpleNamespace(action=action, submitted_at=NOW),)))
    h2.broker.recover(h2.clock())
    h2.service(1)
    assert len(h2.exit_limit_rows()) == 1 and h2.broker.trade_state(TRADE).exit_limit.command_id == "rsi-1"
    assert h2.broker._jobs == {}                                # задания выхода из лимита нет


def test_exit_limit_and_entry_stop_in_reconcile_journal(tmp_path):
    """Стоп-вход считается стоп-заявкой, лимит выхода — заявкой (сверка, решение 6)."""
    h = Harness(tmp_path)
    h.filled()
    h.broker.submit(_limit(), h.clock())
    h.stop_entry(trade_id="trade-ng-2")
    orders = [row for row in h.broker.live_orders()
              if row.broker_order_id and row.state in ("accepted", "partial") and row.order_type != "stop"]
    assert [row.kind for row in orders] == ["exit_limit"]
    assert len(h.broker.active_stops()) + len(h.broker.entry_stops()) == 2
    assert len(h.api.active_stops()) == 2


def test_cancelled_stop_entry_row_state(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.stop_entry()
    h.broker.submit(CancelEntry("cancel-1", TRADE, 1, "session-end"), h.clock())
    assert h.ledger.get(order_key(action.command_id)).state == CANCELLED


# --- полный цикл через журнал сделок и TradeManager ---------------------------------------------------------
def test_full_cycle_through_trade_journal(tmp_path):
    """Стоп-вход → лимит RSI (частично) → рыночный выход: журнал сделок принимает все итоги брокера контура."""
    from src.trade_journal.storage import ReservationCandidate, Storage
    from src.trade_management.manager import TradeManager

    with Storage(tmp_path / "trades.sqlite3") as storage:
        api, clock = FakeApi(), Clock()
        ledger = OrderLedger(tmp_path / "broker.sqlite3")

        def journal_has(execution_id):
            return storage.connection.execute(
                "SELECT 1 FROM fills WHERE execution_id=? UNION SELECT 1 FROM events WHERE event_id=?",
                (execution_id, execution_id)).fetchone() is not None

        broker = live_broker(api, ledger, contour="sandbox", policy=ExitPolicy(5, 15, 2, 60, stop_place_secs=30),
                             journal_has=journal_has, clock=clock, stops=StopLedger(ledger))
        broker.set_contracts({NG: NG_META})
        manager = TradeManager(storage, broker, initial_balance=D(1_000_000), clock=clock)
        plan = _stop_plan()
        entry = OpenTrade(f"{TRADE}:entry", TRADE, 0, "signal", 2, EntryOrderType.STOP, trigger_price=TRIGGER)
        assert manager.submit_plan(plan, entry)
        storage.reserve_candidates((ReservationCandidate(
            reservation_id=f"reservation-{TRADE}", trade_id=TRADE, order_id=entry.command_id, priority=0,
            assignment_id=plan.assignment_id, instrument_id=NG, signal_id=plan.signal_id,
            risk_amount=D(1000), margin_amount=D(0)),), risk_budget=D(100_000), margin_budget=D(100_000))
        manager.dispatch(clock())

        def step(seconds=3):
            broker.service(clock.advance(seconds))
            manager.consume_queued_broker_events()

        def position():
            return storage.connection.execute("SELECT quantity FROM positions WHERE trade_id=?", (TRADE,)).fetchone()[0]

        def revision():
            return storage.load_trade(TRADE).state.state_revision

        broker.ingest(api.trigger(api.stop_keys[order_key(entry.command_id)], "2.861"))
        step()
        assert position() == 2
        assert storage.connection.execute("SELECT status FROM orders WHERE command_id=?",
                                          (entry.command_id,)).fetchone()[0] == "FILLED"
        step(1)                                                      # защитная стоп-заявка и обслуживание

        limit = CloseTrade("rsi-1", TRADE, revision(), "rsi-overbought-exit", order_type=ExitOrderType.LIMIT,
                           limit_price=D("2.900"))
        assert manager.submit_action(limit)
        manager.dispatch(clock())
        limit_key = ledger.orders(trade_id=TRADE, kinds=("exit_limit",))[0].key
        broker.ingest(api.fill(limit_key, 1, "2.900"))
        step()
        assert position() == 1

        market = CloseTrade("cluster-1", TRADE, revision(), "cluster-label-exit", order_type=ExitOrderType.MARKET)
        assert manager.submit_action(market)
        manager.dispatch(clock())
        broker.ingest(api.cancelled(limit_key))
        step(1)
        step(1)
        [market_post] = api.posts("market")
        broker.ingest(api.fill(market_post[2], 1, "2.880"))
        step()
        step()
        assert position() == 0
        statuses = dict(storage.connection.execute(
            "SELECT command_id, status FROM orders WHERE command_id IN ('rsi-1', 'cluster-1')").fetchall())
        assert statuses == {"cluster-1": "FILLED", "rsi-1": "CANCEL"}   # лимит снят «trade-closed» после частичного исполнения
        assert storage.connection.execute("SELECT SUM(quantity) FROM fills WHERE trade_id=?", (TRADE,)).fetchone()[0] == 4
