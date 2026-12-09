"""Площадки контрактного набора порта: адаптер брокера поверх своего фейка (refactor-broker-port, решение 8).

Площадка отдаёт порт, книгу цен и данные брокера для ``LiveBroker`` и управляет фейком брокера: исполнить
заявку, снять, сработать стоп-заявку, потерять ответ. Сценарии набора знают только этот интерфейс.
Площадка Финама (add-finam-orders) — настоящий ``FinamPort`` на транспорте Ф2 поверх фейковых заглушек gRPC.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from src.broker_contour.prices import PriceBook
from src.broker_contour.tinvest.fees import FILLS_PREFIX
from src.broker_contour.tinvest.port import TInvestPort
from src.broker_contour.tinvest.session import MARGIN_EVERY
from src.broker_contour.finam.fees import FILLS_PREFIX as FINAM_FILLS
from src.broker_contour.finam.orders import SIDE_NAMES, order_report
from src.broker_contour.finam.port import FinamPort
from src.broker_contour.finam.session import MARGIN_EVERY as FINAM_MARGIN_EVERY
from src.broker_contour.finam.symbols import FinamSymbols
from src.finam.proto.grpc.tradeapi.v1.orders import orders_service_pb2 as orders_pb2
from tests.unit.broker_contour.fake_api import Clock, FakeApi
from tests.unit.broker_contour.finam.fakes import ACCOUNT_ID, FakeFinam, T
from tests.unit.broker_contour.finam.trading_fake import Exchange, catalog, trading_transport


class TInvestVenue:
    """Адаптер Т-Инвест поверх фейкового ``TInvestApi``."""

    name = "tinvest"
    fills_prefix = FILLS_PREFIX
    margin_every = MARGIN_EVERY

    def __init__(self):
        self.api = FakeApi()
        self.book = PriceBook()
        self.port = TInvestPort(self.api, self.book)

    # --- что видит брокер ---------------------------------------------------------
    def posts(self, kind: str | None = None) -> list[tuple]:
        return self.api.posts(kind)

    def stop_posts(self) -> int:
        return sum(1 for call in self.api.calls if call[0] == "post_stop")

    def active_stops(self) -> list[tuple[str, int, Decimal]]:
        return [(report.side, report.lots, report.stop_price) for report in self.api.active_stops()]

    def cancelled_orders(self) -> set[str]:
        return {call[1] for call in self.api.calls if call[0] == "cancel"}

    def broker_order_id(self, key: str) -> str:
        return self.api.orders[key].broker_order_id

    # --- события брокера -----------------------------------------------------------
    def fill(self, key: str, lots: int, price: str):
        """Сделка биржи по заявке — отчёт стрима, как его отдаёт порт."""
        return self.port.order_report(self.api.fill(key, lots, price))

    def cancelled(self, key: str):
        return self.port.order_report(self.api.cancelled(key))

    def trigger(self, price: str):
        """Единственная активная стоп-заявка сработала; отчёт стрима по порождённой заявке."""
        stop_id = self.api.active_stops()[0].stop_order_id
        return stop_id, self.port.order_report(self.api.trigger(stop_id, price))

    def lose_next_order_answer(self) -> None:
        self.api.failures.append("accepted-lost")

    def lose_next_stop_answer(self) -> None:
        self.api.stop_failures.append("accepted-lost")


class FinamVenue:
    """Адаптер Финама поверх фейковой биржи на заглушках gRPC."""

    name = "finam"
    fills_prefix = FINAM_FILLS
    margin_every = FINAM_MARGIN_EVERY

    def __init__(self):
        self.exchange = Exchange(Clock())
        self.transport = trading_transport(FakeFinam(readonly=False), self.exchange)
        self.symbols = FinamSymbols(self.transport, catalog(), ACCOUNT_ID)
        self.book = PriceBook()
        self.port = FinamPort(self.transport, self.symbols, ACCOUNT_ID)

    def close(self) -> None:
        self.transport.__exit__(None, None, None)

    def _report(self, state):
        return order_report(state, self.symbols.card_for(state.order.symbol))

    # --- что видит брокер ---------------------------------------------------------
    def posts(self, kind: str | None = None) -> list[tuple]:
        kinds = {"limit": T.ORDER_TYPE_LIMIT, "market": T.ORDER_TYPE_MARKET}
        return [("post", "limit" if request.type == T.ORDER_TYPE_LIMIT else "market", request.client_order_id,
                 SIDE_NAMES[request.side], int(Decimal(request.quantity.value)),
                 Decimal(request.limit_price.value) if request.HasField("limit_price") else None)
                for request in self.exchange.placed(kinds.get(kind)) if request.type != T.ORDER_TYPE_STOP]

    def stop_posts(self) -> int:
        return len(self.exchange.placed(T.ORDER_TYPE_STOP))

    def active_stops(self) -> list[tuple[str, int, Decimal]]:
        return [(SIDE_NAMES[state.order.side], int(Decimal(state.order.quantity.value)),
                 Decimal(state.order.stop_price.value)) for state in self.exchange.active_stops()]

    def cancelled_orders(self) -> set[str]:
        return {request.order_id for method, request in self.exchange.calls if method == "CancelOrder"}

    def broker_order_id(self, key: str) -> str:
        return self.exchange.number_of(key)

    # --- события брокера -----------------------------------------------------------
    def fill(self, key: str, lots: int, price: str):
        self.exchange.clock.advance(5)        # время биржи идёт: кэш Trades адаптера живёт 2 с
        return self._report(self.exchange.fill(self.exchange.number_of(key), lots, price))

    def cancelled(self, key: str):
        number = self.exchange.number_of(key)
        return self._report(self.exchange.cancel(orders_pb2.CancelOrderRequest(order_id=number)))

    def trigger(self, price: str):
        stop_id = self.exchange.active_stops()[0].order_id
        self.exchange.clock.advance(5)
        return stop_id, self._report(self.exchange.trigger(stop_id, price))

    def lose_next_order_answer(self) -> None:
        self.exchange.lose_answer.append("order")

    def lose_next_stop_answer(self) -> None:
        self.exchange.lose_answer.append("stop")


@pytest.fixture(params=[TInvestVenue, FinamVenue], ids=lambda venue: venue.name)
def venue(request):
    made = request.param()
    if hasattr(made, "close"):
        request.addfinalizer(made.close)
    return made
