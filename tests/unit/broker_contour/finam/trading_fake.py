"""Фейковая биржа Финама для заявок контура «Счёт Финам» (add-finam-orders): заглушки gRPC без сети.

Поведение — по фактам разведки Ф0: номер заявки настоящий сразу (19 цифр, у стопа 8), повтор ключа после
приёма — ``ALREADY_EXISTS``, на другой день ``GetOrders`` отдаёт только активные заявки, а у стопа ключ пустой;
``GetOrder`` по номеру сработавшего стопа отдаёт порождённую им заявку; сделки — только в ``Trades``,
комиссия у сделки — только после клиринга; отказы — ``INVALID_ARGUMENT`` с кодом Финама в скобках.
"""

from __future__ import annotations

import queue
from dataclasses import dataclass, field
from decimal import Decimal

import grpc

from src.broker_contour.finam.orders import client_key
from src.finam.proto.grpc.tradeapi.v1 import trade_pb2
from src.finam.proto.grpc.tradeapi.v1.accounts import accounts_service_pb2 as accounts_pb2
from src.finam.proto.grpc.tradeapi.v1.marketdata import marketdata_service_pb2 as marketdata_pb2
from src.finam.proto.grpc.tradeapi.v1.orders import orders_service_pb2 as orders_pb2
from tests.unit.broker_contour.finam.fakes import (ACCOUNT_ID, NG, NG_CARD, SECRET, FakeCatalog, FakeFinam,
                                                   FakeRpcError, S, SBER_CARD, SI_CARD, T, _Service, d, money, stamp,
                                                   stubs)

D = Decimal


@dataclass
class Exchange:
    """Заявки, сделки и деньги счёта у Финама; ``clock`` — время брокера."""

    clock: object
    states: dict = field(default_factory=dict)           # номер → OrderState
    order: list = field(default_factory=list)            # номера по порядку постановки
    hidden: set = field(default_factory=set)             # завершённые прошлых дней: GetOrders их не отдаёт
    triggered: dict = field(default_factory=dict)        # номер стопа → номер порождённой заявки
    trades: list = field(default_factory=list)           # AccountTrade
    transactions: list = field(default_factory=list)     # Transaction (add-finam-compare: дневная комиссия)
    calls: list = field(default_factory=list)            # (метод, запрос)
    lose_answer: list = field(default_factory=list)      # «order» / «stop»: принять и потерять ответ
    rejects: list = field(default_factory=list)          # (код gRPC, текст) — отказ следующей постановки
    rate_limited: int = 0                                # сколько следующих постановок получат RESOURCE_EXHAUSTED
    cash: Decimal = D("30000")
    available: Decimal | None = D("30000")
    last: dict = field(default_factory=lambda: {NG: D("2.850")})
    stream: "queue.Queue" = field(default_factory=queue.Queue)
    _seq: int = 0
    _stop_seq: int = 0
    _trade_seq: int = 0

    # --- постановка ---------------------------------------------------------
    def _keys_today(self) -> dict:
        return {state.order.client_order_id: number for number, state in self.states.items()
                if number not in self.hidden and state.order.client_order_id}

    def place(self, order):
        self.calls.append(("PlaceOrder", order))
        if self.rate_limited:
            self.rate_limited -= 1
            raise FakeRpcError(grpc.StatusCode.RESOURCE_EXHAUSTED, "Too Many Requests")
        if self.rejects:
            code, text = self.rejects.pop(0)
            raise FakeRpcError(code, text)
        if order.client_order_id in self._keys_today():
            raise FakeRpcError(grpc.StatusCode.ALREADY_EXISTS,
                               f"Order with client id {order.client_order_id} already exists")
        stop = order.type == T.ORDER_TYPE_STOP
        if stop:
            self._stop_seq += 1
            number = f"{10000000 + self._stop_seq}"
        else:
            self._seq += 1
            number = f"{self._seq:019d}"
        state = orders_pb2.OrderState(order_id=number, status=S.ORDER_STATUS_WATCHING if stop else S.ORDER_STATUS_NEW,
                                      accept_at=stamp(self.clock()))
        state.order.CopyFrom(order)
        if not stop:
            state.initial_quantity.CopyFrom(order.quantity)
            state.executed_quantity.CopyFrom(d(0))
            state.remaining_quantity.CopyFrom(order.quantity)
        self.states[number] = state
        self.order.append(number)
        self.stream.put(self._copy(state))
        if self.lose_answer and self.lose_answer[0] == ("stop" if stop else "order"):
            self.lose_answer.pop(0)
            raise FakeRpcError(grpc.StatusCode.UNAVAILABLE, "upstream connect error")
        return self._copy(state)

    @staticmethod
    def _copy(state):
        result = orders_pb2.OrderState()
        result.CopyFrom(state)
        return result

    def cancel(self, request):
        self.calls.append(("CancelOrder", request))
        state = self.states.get(request.order_id)
        if state is None:
            raise FakeRpcError(grpc.StatusCode.NOT_FOUND, "order not found")
        state.status = S.ORDER_STATUS_CANCELED
        state.withdraw_at.CopyFrom(stamp(self.clock()))
        self.stream.put(self._copy(state))
        return self._copy(state)

    # --- чтение -------------------------------------------------------------
    def get_orders(self, request):
        self.calls.append(("GetOrders", request))
        return orders_pb2.OrdersResponse(orders=[self._copy(self.states[number]) for number in self.order
                                                 if number not in self.hidden])

    def get_order(self, request):
        self.calls.append(("GetOrder", request))
        number = self.triggered.get(request.order_id, request.order_id)   # ловушка сработавшего стопа (Ф0, 24.11)
        state = self.states.get(number)
        if state is None:
            raise FakeRpcError(grpc.StatusCode.NOT_FOUND, "order not found")
        return self._copy(state)

    def get_trades(self, request):
        self.calls.append(("Trades", request))
        start = request.interval.start_time.ToDatetime().timestamp()
        end = request.interval.end_time.ToDatetime().timestamp()
        return accounts_pb2.TradesResponse(trades=[trade for trade in self.trades
                                                   if start <= trade.timestamp.ToDatetime().timestamp() <= end])

    def get_transactions(self, request):
        self.calls.append(("Transactions", request))
        start = request.interval.start_time.ToDatetime().timestamp()
        end = request.interval.end_time.ToDatetime().timestamp()
        return accounts_pb2.TransactionsResponse(transactions=[
            item for item in self.transactions if start <= item.timestamp.ToDatetime().timestamp() <= end])

    def account(self, request):
        self.calls.append(("GetAccount", request))
        response = accounts_pb2.GetAccountResponse(account_id=ACCOUNT_ID, type="UNION", status="ACCOUNT_ACTIVE")
        response.cash.append(money(self.cash))
        if self.available is not None:
            response.portfolio_mc.available_cash.CopyFrom(d(self.available))
        return response

    def quote(self, request):
        self.calls.append(("LastQuote", request))
        response = marketdata_pb2.QuoteResponse(symbol=request.symbol)
        if request.symbol in self.last:
            response.quote.last.CopyFrom(d(self.last[request.symbol]))
        return response

    # --- события биржи --------------------------------------------------------
    def number_of(self, key: str) -> str:
        """Номер заявки по ключу журнала или ключу Финама (последняя заявка с этим ключом)."""
        wanted = key if key.startswith("rb") and len(key) == 20 else client_key(key)
        return [number for number in self.order if self.states[number].order.client_order_id == wanted][-1]

    def fill(self, number: str, lots: int, price, *, commission=None):
        """Сделка по заявке: состояние, сделка в ``Trades``; отдаёт новое состояние (как в стриме)."""
        state = self.states[number]
        executed = D(state.executed_quantity.value or "0") + lots
        total = D(state.initial_quantity.value)
        state.executed_quantity.CopyFrom(d(executed))
        state.remaining_quantity.CopyFrom(d(total - executed))
        state.status = S.ORDER_STATUS_FILLED if executed >= total else S.ORDER_STATUS_PARTIALLY_FILLED
        state.transact_at.CopyFrom(stamp(self.clock()))
        self._trade_seq += 1
        trade = trade_pb2.AccountTrade(trade_id=f"T{self._trade_seq:09d}", symbol=state.order.symbol,
                                       price=d(price), size=d(lots), side=state.order.side,
                                       timestamp=stamp(self.clock()), order_id=number, account_id=ACCOUNT_ID)
        if commission is not None:
            trade.commission.value.CopyFrom(d(commission))
        self.trades.append(trade)
        self.stream.put(self._copy(state))
        return self._copy(state)

    def trigger(self, stop_number: str, price):
        """Стоп сработал: стоп «исполнен», порождённая MARKET с ключом стопа исполнена; отдаёт её состояние."""
        stop = self.states[stop_number]
        self._seq += 1
        number = f"{self._seq:019d}"
        stop.status = S.ORDER_STATUS_EXECUTED
        stop.triggered_order_id = number
        stop.withdraw_at.CopyFrom(stamp(self.clock()))
        market = orders_pb2.OrderState(order_id=number, status=S.ORDER_STATUS_NEW, accept_at=stamp(self.clock()))
        market.order.CopyFrom(orders_pb2.Order(account_id=ACCOUNT_ID, symbol=stop.order.symbol,
                                               quantity=stop.order.quantity, side=stop.order.side,
                                               type=T.ORDER_TYPE_MARKET, client_order_id=stop.order.client_order_id))
        market.initial_quantity.CopyFrom(stop.order.quantity)
        market.executed_quantity.CopyFrom(d(0))
        self.states[number] = market
        self.order.append(number)
        self.triggered[stop_number] = number
        self.stream.put(self._copy(stop))
        return self.fill(number, int(D(stop.order.quantity.value)), price)

    def next_day(self) -> None:
        """Клиринг и новый день: завершённые заявки уходят из ``GetOrders``, у стопов пропадает ключ."""
        for number, state in self.states.items():
            if state.status not in (S.ORDER_STATUS_NEW, S.ORDER_STATUS_WATCHING,
                                    S.ORDER_STATUS_PARTIALLY_FILLED):
                self.hidden.add(number)
            if state.order.type == T.ORDER_TYPE_STOP:
                state.order.client_order_id = ""

    def clearing(self, commission) -> None:
        """Клиринг: у всех сделок появилась комиссия."""
        for trade in self.trades:
            trade.commission.value.CopyFrom(d(commission))
            trade.commission.currency = "RUB"

    # --- взгляд теста ----------------------------------------------------------
    def placed(self, kind: int | None = None) -> list:
        return [request for method, request in self.calls if method == "PlaceOrder"
                and (kind is None or request.type == kind)]

    def active_stops(self) -> list:
        return [state for number, state in self.states.items() if state.order.type == T.ORDER_TYPE_STOP
                and state.status == S.ORDER_STATUS_WATCHING]


class _Stream:
    """``SubscribeOrders``: пустое сообщение подписки, затем состояния из очереди биржи."""

    def __init__(self, exchange: Exchange):
        self._exchange, self._first, self.cancelled = exchange, True, False

    def cancel(self):
        self.cancelled = True

    def __iter__(self):
        return self

    def __next__(self):
        if self._first:
            self._first = False
            return orders_pb2.SubscribeOrdersResponse()
        while not self.cancelled:
            try:
                item = self._exchange.stream.get(timeout=0.01)
            except queue.Empty:
                continue
            if isinstance(item, BaseException):
                raise item
            return orders_pb2.SubscribeOrdersResponse(orders=[item])
        raise StopIteration


def trading_stubs(fake: FakeFinam, exchange: Exchange):
    """Заглушки транспорта: чтение — как фейк Ф2, заявки, сделки, котировки и стрим — у биржи."""
    base = stubs(fake)

    def factory(channel):
        services = base(channel)
        services["orders"] = _Service(fake, {
            "PlaceOrder": exchange.place, "CancelOrder": exchange.cancel, "GetOrders": exchange.get_orders,
            "GetOrder": exchange.get_order, "SubscribeOrders": lambda request: _Stream(exchange)})
        services["accounts"] = _Service(fake, {"GetAccount": exchange.account, "Trades": exchange.get_trades,
                                                "Transactions": exchange.get_transactions})
        services["marketdata"] = _Service(fake, {"LastQuote": exchange.quote})
        return services
    return factory


def trading_transport(fake: FakeFinam, exchange: Exchange):
    """Открытый транспорт адаптера на фейке и бирже; закрыть — ``__exit__``."""
    from src.broker_contour.finam.transport import FinamTransport

    fake.slept = []
    fake.clock = exchange.clock
    link = FinamTransport(SECRET, account_id=ACCOUNT_ID,
                          channel_factory=lambda target: None, stub_factory=trading_stubs(fake, exchange),
                          clock=exchange.clock, sleep=fake.slept.append, monotonic=lambda: 0.0,
                          renewal_backoff=(0.01,))
    return link.__enter__()


def catalog() -> FakeCatalog:
    return FakeCatalog(SI_CARD, NG_CARD, SBER_CARD)

