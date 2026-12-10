"""Заявки контура «Счёт Финам» (add-finam-orders): ``LiveBroker`` на ``FinamPort`` поверх фейковой биржи.

Сценарии: вход и поля заявки, частичное исполнение, отказы, лимит без паузы транспорта, потерянный ответ и
повтор ключа, другой день по номеру, срабатывание стопа с ловушкой ``GetOrder``, перевыставление выхода и
аварийный рынок, закрытие снимает стоп, отложенная комиссия, объём входа, поток заявок, секреты.
"""

from __future__ import annotations

import logging
import sqlite3
from decimal import Decimal

import grpc
import pytest

from src.broker.port import ExecutionStatus
from src.broker_contour.broker import ExitPolicy, LiveBroker
from src.broker_contour.finam import orders
from src.broker_contour.finam.fees import FinamFees
from src.broker_contour.finam.port import FinamPort
from src.broker_contour.finam.session import MARGIN_EVERY, FinamSession
from src.broker_contour.finam.symbols import FinamSymbols
from src.broker_contour.orders import CANCELLED, FILLED, PARTIAL, OrderLedger, order_key
from src.broker_contour.port import BrokerCallError, BrokerOutage, OrderFailure, RobotAccount, TradingSession
from src.broker_contour.prices import PriceBook
from src.broker_contour.stops import ACTIVE, EXECUTED, StopLedger
from src.finam.proto.grpc.tradeapi.v1.orders import orders_service_pb2 as orders_pb2
from src.trade_management.actions import CloseTrade, EntryOrderType, OpenTrade
from tests.unit.broker_contour.fake_api import NG as NG_UID
from tests.unit.broker_contour.fake_api import NG_META, Clock
from tests.unit.broker_contour.finam.fakes import ACCOUNT_ID, NG, SBER, SECRET, FakeFinam, S, T, d
from tests.unit.broker_contour.finam.trading_fake import Exchange, catalog, trading_transport
from tests.unit.broker_contour.test_tinvest_broker import _plan

D = Decimal
TRADE = "trade-ng-1"


class Harness:
    """Брокер контура на адаптере Финама; ``restart`` — новый процесс на тех же базах и той же бирже."""

    def __init__(self, tmp_path, *, margins=None):
        self.tmp_path, self.clock = tmp_path, Clock()
        self.fake = FakeFinam(readonly=False, **({"margins": margins} if margins else {}))
        self.exchange = Exchange(self.clock)
        self.transport = trading_transport(self.fake, self.exchange)
        self.symbols = FinamSymbols(self.transport, catalog(), ACCOUNT_ID)
        self.port = FinamPort(self.transport, self.symbols, ACCOUNT_ID)
        self.outcomes: list = []
        self.journal: set[str] = set()
        self.broker = self._build()

    def _build(self) -> LiveBroker:
        ledger = OrderLedger(self.tmp_path / "broker.sqlite3")
        self.stops = StopLedger(ledger)
        self.ledger = ledger
        broker = LiveBroker(self.port, ledger, contour="finam", book=PriceBook(), fills_prefix="finam",
                            margin_every=MARGIN_EVERY,
                            margin_limits=self.port, policy=ExitPolicy(5, 15, 2, 60, stop_place_secs=30),
                            journal_has=self.journal.__contains__, clock=self.clock, stops=self.stops,
                            order_outcome=lambda accepted, reason: self.outcomes.append((accepted, reason)))
        broker.set_contracts({NG_UID: NG_META})
        broker.set_names({NG_UID: "NG-12.26"})
        return broker

    def close(self):
        self.transport.__exit__(None, None, None)

    def restart(self) -> None:
        self.broker = self._build()
        self.broker.register_trade(_plan(TRADE))
        self.broker.recover(self.clock())

    def open(self, lots: int = 2):
        self.broker.register_trade(_plan(TRADE))
        action = OpenTrade(f"{TRADE}:entry", TRADE, 0, "signal", lots, EntryOrderType.LIMIT, D("2.8457"))
        return action, self.broker.submit(action, self.clock())

    def service(self, seconds: float = 0) -> None:
        self.broker.service(self.clock.advance(seconds))

    def drain(self):
        events = self.broker.drain_addressed_events()
        self.journal.update(event.execution_id for event in events)
        return events

    def report(self, state):
        return orders.order_report(state, self.symbols.card_for(state.order.symbol))

    def fill(self, key: str, lots: int, price: str):
        """Сделка на бирже, отчёт стрима и шаг обслуживания (сделки — досверкой из Trades)."""
        self.clock.advance(3)
        self.broker.ingest(self.report(self.exchange.fill(self.exchange.number_of(key), lots, price)))
        self.service()

    def filled(self) -> str:
        action, _ = self.open()
        key = order_key(action.command_id)
        self.fill(key, 2, "2.846")
        self.drain()
        self.service()                          # цели и стоп у брокера
        return key


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.close()


# --- перевод без сети ----------------------------------------------------------

def test_client_key_short_and_deterministic():
    key = order_key("trade-ng-1:entry")
    assert orders.client_key(key) == orders.client_key(key) and orders.client_key(key).startswith("rb")
    assert len(orders.client_key(key)) == 20 and orders.client_key(order_key("other")) != orders.client_key(key)


@pytest.mark.parametrize("error, kind, reason", [
    (BrokerCallError("orders.PlaceOrder", "INVALID_ARGUMENT", "{34}Invalid value for field: Price"),
     "rejected", "broker:34"),
    (BrokerCallError("orders.PlaceOrder", "INVALID_ARGUMENT", "[145]No enough coverage. You need 9897.72 RUR"),
     "rejected", "broker:145"),
    (BrokerCallError("orders.PlaceOrder", "INVALID_ARGUMENT", "{60}Unsupported parameter 'Good Till Cancel'"),
     "rejected", "broker:60"),
    (BrokerCallError("orders.PlaceOrder", "ALREADY_EXISTS", "Order with client id x already exists"),
     "duplicate", "broker:ALREADY_EXISTS"),
    (BrokerCallError("orders.GetOrder", "NOT_FOUND", "order not found"), "not_found", "broker:NOT_FOUND"),
    (BrokerCallError("orders.PlaceOrder", "RESOURCE_EXHAUSTED", "Too Many Requests"), "rate_limited", None),
    (BrokerCallError("orders.PlaceOrder", "UNAVAILABLE", ""), "unknown", None),
    (BrokerCallError("orders.PlaceOrder", "RpcError", ""), "unknown", None),
    (BrokerOutage("orders.PlaceOrder", "UNAVAILABLE", ""), "unknown", None),
])
def test_failures(error, kind, reason):
    failure = orders.failure(error)
    assert failure.kind == kind
    if reason is not None:
        assert failure.reason == reason


def test_status_table_shared_with_snapshot():
    from src.broker_contour.finam import account

    assert account.FINAL_STATUSES is orders.FINAL_STATUSES
    assert orders.order_status(S.ORDER_STATUS_PENDING_CANCEL) == "new"
    assert orders.order_status(S.ORDER_STATUS_DONE_FOR_DAY) == "cancelled"
    assert orders.stop_status(S.ORDER_STATUS_WATCHING) == "active"
    assert orders.stop_status(S.ORDER_STATUS_FORWARDING) == "unknown"
    assert orders.stop_status(S.ORDER_STATUS_EXECUTED) == "executed"


# --- вход ------------------------------------------------------------------------

def test_entry_order_fields(h):
    _, answer = h.open()
    assert answer.status is ExecutionStatus.ACK and answer.reason == "accepted"
    [order] = h.exchange.placed()
    assert (order.symbol, order.type, order.time_in_force, order.side) == (
        NG, T.ORDER_TYPE_LIMIT, orders_pb2.TIME_IN_FORCE_DAY, orders.SIDES["BUY"])
    assert (D(order.quantity.value), D(order.limit_price.value)) == (2, D("2.845"))
    assert order.client_order_id == orders.client_key(order_key(f"{TRADE}:entry"))


def test_partial_fill(h):
    action, _ = h.open()
    key = order_key(action.command_id)
    h.fill(key, 1, "2.845")
    events = h.drain()
    assert [(e.status, e.filled_quantity, e.price) for e in events] == [(ExecutionStatus.PARTIAL, 1, D("2.845"))]
    assert events[0].execution_id.startswith("finam:T")
    assert h.ledger.get(key).state == PARTIAL and h.broker.trade_state(TRADE).position == 1


def test_stop_and_targets_after_fill(h):
    h.filled()
    [stop] = h.exchange.placed(T.ORDER_TYPE_STOP)
    assert (stop.stop_condition, stop.valid_before, stop.time_in_force) == (
        orders_pb2.STOP_CONDITION_LAST_DOWN, orders_pb2.VALID_BEFORE_GOOD_TILL_CANCEL, orders_pb2.TIME_IN_FORCE_DAY)
    assert (D(stop.quantity.value), D(stop.stop_price.value), stop.side) == (2, D("2.813"), orders.SIDES["SELL"])
    targets = [request for request in h.exchange.placed(T.ORDER_TYPE_LIMIT) if request.side == orders.SIDES["SELL"]]
    assert [(D(t.quantity.value), D(t.limit_price.value), t.time_in_force) for t in targets] == [
        (1, D("2.912"), orders_pb2.TIME_IN_FORCE_DAY), (1, D("2.978"), orders_pb2.TIME_IN_FORCE_DAY)]
    assert [row.state for row in h.stops.rows(trade_id=TRADE)] == [ACTIVE]


@pytest.mark.parametrize("text, reason", [("[145]No enough coverage. You need 9897.72 RUR", "broker:145"),
                                          ("{34}Invalid value for field: Price", "broker:34"),
                                          ("{60}Unsupported parameter", "broker:60")])
def test_entry_rejected(h, text, reason):
    h.exchange.rejects.append((grpc.StatusCode.INVALID_ARGUMENT, text))
    _, answer = h.open()
    assert answer.status is ExecutionStatus.REJECT and answer.reason == reason
    assert h.outcomes == [(False, reason)]                  # счётчик отказов брокера


def test_rate_limit_on_place_has_no_transport_pause(h):
    h.exchange.rate_limited = 1
    _, answer = h.open()
    assert answer.status is ExecutionStatus.REJECT and answer.reason == "rate-limited"
    assert h.fake.slept == [] and len(h.exchange.placed()) == 1


def test_duplicate_key_is_refused_by_broker(h):
    key = order_key(f"{TRADE}:entry")
    h.port.post_limit(NG_UID, "BUY", 1, D("2.845"), key)
    with pytest.raises(OrderFailure) as caught:
        h.port.post_limit(NG_UID, "BUY", 1, D("2.845"), key)
    assert caught.value.kind == "duplicate" and len(h.exchange.get_orders(None).orders) == 1


def test_lost_answer_found_by_key_same_day(h):
    h.exchange.lose_answer.append("order")
    action, answer = h.open()
    assert answer.reason == "broker-unknown"
    h.service()
    row = h.ledger.get(order_key(action.command_id))
    assert row.broker_order_id == h.exchange.order[0] and len(h.exchange.placed()) == 1


# --- другой день -------------------------------------------------------------------

def test_restart_next_day_by_number(h):
    h.filled()
    placed = len(h.exchange.placed())
    h.exchange.next_day()                                   # завершённые ушли, у стопа пропал ключ
    h.clock.advance(18 * 3600)
    h.restart()
    h.service()
    assert len(h.exchange.placed()) == placed               # стоп и цели не задвоились
    assert [row.state for row in h.stops.rows(trade_id=TRADE)] == [ACTIVE]


def test_stop_triggered_while_down_found_by_trap(h):
    """Стоп сработал, пока процесса не было; на другой день его нет в GetOrders, GetOrder отдаёт порождённую."""
    h.filled()
    stop = h.exchange.active_stops()[0].order_id
    h.clock.advance(3)
    h.exchange.trigger(stop, "2.810")
    h.exchange.next_day()
    h.restart()
    h.service()
    events = h.drain()
    assert [(e.reason, e.filled_quantity, e.price) for e in events] == [("protective", 2, D("2.810"))]
    assert h.stops.rows(trade_id=TRADE)[-1].state == EXECUTED
    assert h.broker.trade_state(TRADE).position == 0


def test_stop_trap_other_instrument_is_not_trigger(h):
    h.filled()
    stop = h.exchange.active_stops()[0].order_id
    other = h.exchange.place(orders_pb2.Order(account_id=ACCOUNT_ID, symbol=SBER, quantity=d(10),
                                              side=orders.SIDES["SELL"], type=T.ORDER_TYPE_LIMIT,
                                              client_order_id="manual"))
    h.exchange.triggered[stop] = other.order_id
    h.exchange.hidden.add(stop)
    h.service(61)
    assert h.stops.rows(trade_id=TRADE)[-1].state == ACTIVE


# --- выходы ----------------------------------------------------------------------

def test_close_cancels_stop_requotes_and_goes_market(h):
    h.filled()
    stop = h.exchange.active_stops()[0].order_id
    close = CloseTrade(f"{TRADE}:close", TRADE, 1, "close_all")
    assert h.broker.submit(close, h.clock()).status is ExecutionStatus.ACK
    for _ in range(12):
        h.service(11)
    cancelled = {request.order_id for method, request in h.exchange.calls if method == "CancelOrder"}
    assert stop in cancelled                                 # закрытие снимает стоп у брокера
    exits = [request for request in h.exchange.placed() if request.side == orders.SIDES["SELL"]
             and request.type != T.ORDER_TYPE_STOP and D(request.quantity.value) == 2]
    limits = [request for request in exits if request.type == T.ORDER_TYPE_LIMIT]
    markets = [request for request in exits if request.type == T.ORDER_TYPE_MARKET]
    assert len(limits) == 3 and len(markets) == 1             # попытки 0–2 лимитом, затем аварийный рынок
    assert markets[0].time_in_force == orders_pb2.TIME_IN_FORCE_UNSPECIFIED
    number = h.exchange.number_of(markets[0].client_order_id)
    h.fill(markets[0].client_order_id, 2, "2.830")
    events = h.drain()
    assert [(e.filled_quantity, e.price) for e in events] == [(2, D("2.830"))]
    assert h.ledger.by_broker_id(number).state == FILLED and h.broker.trade_state(TRADE).position == 0


def test_target_cancelled_by_broker_end_of_day(h):
    h.filled()
    target = next(request for request in h.exchange.placed(T.ORDER_TYPE_LIMIT)
                  if request.side == orders.SIDES["SELL"])
    number = h.exchange.number_of(target.client_order_id)
    state = h.exchange.states[number]
    state.status = S.ORDER_STATUS_DONE_FOR_DAY
    h.broker.ingest(h.report(state))
    assert h.ledger.by_broker_id(number).state == CANCELLED
    h.service(61)
    assert len([r for r in h.exchange.placed(T.ORDER_TYPE_LIMIT) if r.client_order_id == target.client_order_id]) == 1
    again = [r for r in h.exchange.placed(T.ORDER_TYPE_LIMIT) if r.side == orders.SIDES["SELL"]
             and D(r.limit_price.value) == D(target.limit_price.value)]
    assert len(again) == 2                                   # цель поставлена заново новым ключом


# --- объём и ГО -----------------------------------------------------------------------

def test_max_lots_by_available_cash_and_finam_margin(tmp_path):
    harness = Harness(tmp_path, margins=[("8951", "8951")])
    try:
        harness.exchange.available = D("21000")
        assert harness.port.max_lots(NG_UID, "BUY", D("2.85")) == 2
        assert harness.port.max_lots("uid-sber", "BUY", D("300")) == 7     # 21 000 ÷ (300 × 10)
        assert harness.broker.entry_lots_limit(NG_UID, "BUY", D("2.85")) == 2
        harness.exchange.available = None
        with pytest.raises(OrderFailure):
            harness.port.max_lots(NG_UID, "BUY", D("2.85"))
        assert harness.broker.entry_lots_limit(NG_UID, "BUY", D("2.85")) is None     # сбой — вход не запрещён
    finally:
        harness.close()


def test_futures_margin_is_finam_go_only(h):
    assert h.port.futures_margin(NG_UID) == {"go_buy": D("9889.08"), "go_sell": D("9889.08")}
    assert h.port.price_band(NG_UID) is None and h.port.last_price(NG_UID) == D("2.850")


# --- комиссии --------------------------------------------------------------------------

def _fills(tmp_path, execution_ids, at):
    connection = sqlite3.connect(tmp_path / "trades.sqlite3")
    connection.execute("CREATE TABLE fills (execution_id TEXT, executed_at TEXT, fee_source TEXT)")
    connection.executemany("INSERT INTO fills VALUES (?, ?, NULL)", [(item, at.isoformat()) for item in execution_ids])
    connection.commit()
    return connection


def test_commission_after_clearing(h, tmp_path):
    h.filled()
    [execution] = [e.execution_id for e in h.ledger.executions(order_key(f"{TRADE}:entry"))]
    connection = _fills(tmp_path, [execution], h.clock())
    fees = FinamFees(h.port, lambda: connection, h.ledger)
    assert fees.run(h.clock.advance(60)) == []                # до клиринга — оценка
    h.exchange.clearing("3.79")
    assert fees.run(h.clock.advance(60)) == []                # не чаще раза в 30 минут
    [adjustment] = fees.run(h.clock.advance(1800))
    assert (adjustment.execution_id, adjustment.new_fee) == (execution, D("3.79"))


# --- сессия и поток ----------------------------------------------------------------------

def test_session_trading_link(h):
    session = FinamSession(h.transport, h.symbols, ACCOUNT_ID, orders=True)
    assert isinstance(session, TradingSession)
    account = RobotAccount(ACCOUNT_ID, opened=False, access_level="full_access")
    link = session.trading(account, PriceBook())
    assert link.fills_prefix == "finam" and link.margin_limits is link.api
    assert isinstance(link.fee_source(lambda: None, h.ledger), FinamFees)
    assert session.capital(account) == D("30000")
    assert session.short_name(NG_UID, {}) == "NG-12.26"


def test_order_stream(h):
    stream = h.port.order_stream()
    assert next(stream) is None                               # подтверждение подписки
    h.open()
    report = next(stream)
    assert (report.broker_order_id, report.key, report.status, report.lots_requested) == (
        h.exchange.order[0], None, "new", 2)
    h.exchange.place(orders_pb2.Order(account_id=ACCOUNT_ID, symbol=NG, quantity=d(1), side=orders.SIDES["SELL"],
                                      type=T.ORDER_TYPE_STOP, client_order_id="manual"))
    assert next(stream) is None                               # стопы сверяет опрос
    h.exchange.place(orders_pb2.Order(account_id=ACCOUNT_ID, symbol=NG, quantity=d(1), side=orders.SIDES["BUY"],
                                      type=T.ORDER_TYPE_LIMIT, client_order_id="manual-2"))
    assert h.broker.ingest(next(stream)) is False             # ручная заявка владельца — чужая
    stream.close()


# --- секреты -------------------------------------------------------------------------------

def test_secrets_not_in_logs_and_failures(h, caplog):
    caplog.set_level(logging.DEBUG)
    h.exchange.rejects.append((grpc.StatusCode.INVALID_ARGUMENT, f"[145]No enough coverage on {ACCOUNT_ID}"))
    _, answer = h.open()
    h.service()
    text = caplog.text + answer.reason + " ".join(str(row) for row in h.ledger.orders())
    for secret in (SECRET, ACCOUNT_ID, *h.fake.issued):
        assert secret not in text
    assert answer.reason == "broker:145"


# --- стоп-вход у Финама (add-broker-stop-entry-and-exits) ---------------------------------

def test_stop_entry_at_finam_is_day_stop_and_triggers_entry(h):
    from dataclasses import replace
    from datetime import timedelta

    from src.broker_contour.orders import TRIGGERED
    from tests.unit.broker_contour.fake_api import NOW

    plan = replace(_plan(TRADE), targets=(), entry_order_type=EntryOrderType.STOP,
                   entry_expires_at=NOW + timedelta(minutes=20))
    h.broker.register_trade(plan)
    action = OpenTrade(f"{TRADE}:entry", TRADE, 0, "signal", 2, EntryOrderType.STOP, trigger_price=D("2.860"))
    answer = h.broker.submit(action, h.clock())
    assert answer.status is ExecutionStatus.ACK
    [stop] = h.exchange.placed(T.ORDER_TYPE_STOP)
    assert (stop.stop_condition, stop.valid_before, stop.side) == (
        orders_pb2.STOP_CONDITION_LAST_UP, orders_pb2.VALID_BEFORE_END_OF_DAY, orders.SIDES["BUY"])
    assert (D(stop.quantity.value), D(stop.stop_price.value)) == (2, D("2.860"))
    assert stop.client_order_id == orders.client_key(order_key(action.command_id))
    number = h.exchange.number_of(order_key(action.command_id))
    h.clock.advance(3)
    h.broker.ingest(h.report(h.exchange.trigger(number, "2.861")))   # порождённая — чужая до опроса
    h.service()
    h.service(3)
    assert h.ledger.get(order_key(action.command_id)).state == TRIGGERED
    events = h.drain()
    assert [(e.status, e.filled_quantity, e.price, e.reason) for e in events] == [
        (ExecutionStatus.FILL, 2, D("2.861"), "stop-fill")]


def test_protective_stop_at_finam_stays_good_till_cancel(h):
    h.filled()
    [stop] = h.exchange.placed(T.ORDER_TYPE_STOP)
    assert stop.valid_before == orders_pb2.VALID_BEFORE_GOOD_TILL_CANCEL
