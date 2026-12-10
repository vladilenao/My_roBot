"""Адаптер Финама к портам контура на брокере (add-finam-orders).

``FinamPort`` — ``OrderPort``, ``StopPort``, ``MarketPort``, ``OrderFeed`` и ``MarginLimits`` поверх транспорта
Ф2. Своего состояния у адаптера нет: ключ Финама вычисляется из ключа журнала, строку журнала по отчёту
находит ``LiveBroker`` по номеру. Единственный кэш — ответ ``Trades`` на 2 секунды: досверка исполнений идёт
на каждом опросе (раз в секунду), а квота Финама — 200 вызовов метода в минуту.

- ``order_state``: номер есть — ``GetOrder`` (ответ с другим номером — это стоп, ``None``); нет — ``GetOrders``
  по ключу (точно только в тот же день). Сделки — из ``Trades`` по ``order_id``.
- ``poll_stops``: один ``GetOrders``; стопа с номером там нет (другой день) — ``GetOrder`` по номеру: ответ с
  другим номером на том же инструменте и стороне значит «стоп сработал, порождённая заявка — этот номер».
- ``order_stream``: ``SubscribeOrders``, отчёты без сделок; пустое сообщение и стоп-заявки — ``None``.
- ``max_lots``: оценка адаптера — ``available_cash`` ÷ ГО Финама (акция — ÷ цена × лот); проверяет брокер.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from decimal import ROUND_FLOOR, Decimal

from src.broker_contour.finam import orders
from src.broker_contour.finam.account import available_cash
from src.broker_contour.finam.symbols import FUTURE, SHARE, FinamSymbols, SymbolMismatch
from src.broker_contour.finam.values import decimal_of, money_of
from src.broker_contour.port import (AccountFee, BrokerCallError, BrokerTrade, OrderFailure, OrderReport, StopMatch,
                                     StopQuery, StopReport)
from src.finam.proto.google.type import decimal_pb2, interval_pb2
from src.finam.proto.grpc.tradeapi.v1.accounts import accounts_service_pb2 as accounts_pb2
from src.finam.proto.grpc.tradeapi.v1.marketdata import marketdata_service_pb2 as marketdata_pb2
from src.finam.proto.grpc.tradeapi.v1.orders import orders_service_pb2 as orders_pb2
from src.logging_setup import get_logger

log = get_logger(__name__)

TRADES_CACHE = timedelta(seconds=2)
TRADES_LIMIT = 1000
TRADES_LOOKBACK = timedelta(days=1)        # приём заявки неизвестен — сделки за сутки
TRADES_SLACK = timedelta(minutes=1)
COMMISSION = accounts_pb2.Transaction.TransactionCategory.COMMISSION
CENT = Decimal("0.01")


def _decimal(value: Decimal) -> decimal_pb2.Decimal:
    return decimal_pb2.Decimal(value=format(value, "f"))


def _stamp(moment: datetime):
    from google.protobuf.timestamp_pb2 import Timestamp

    result = Timestamp()
    result.FromDatetime(moment)
    return result


class FinamPort:
    """Порты торговли контура «Счёт Финам» на счёте ``account_id``."""

    def __init__(self, transport, symbols: FinamSymbols, account_id: str):
        self._transport, self._symbols, self._account = transport, symbols, account_id
        self._trades: tuple[datetime, datetime, list] | None = None     # (когда прочитаны, с какого момента, сделки)

    # --- служебное -------------------------------------------------------------
    def _call(self, method: str, request):
        try:
            return self._transport.call(method, request)
        except BrokerCallError as exc:
            raise orders.failure(exc) from None

    def _now(self) -> datetime:
        return self._transport.clock()

    def _card(self, uid: str):
        card = self._symbols.card_by_uid(uid)
        if card is None:
            raise OrderFailure("rejected", "NO_CARD", message="инструмента нет в каталоге ядра")
        return card

    def _symbol(self, card) -> str:
        try:
            symbol = self._symbols.symbol_for(card)
        except BrokerCallError as exc:
            raise orders.failure(exc) from None
        except SymbolMismatch as exc:     # шаг или лот Финама не совпали с карточкой ядра
            raise OrderFailure("rejected", "SYMBOL_MISMATCH", message=str(exc)) from None
        if symbol is None:
            raise OrderFailure("rejected", "NO_SYMBOL", message=f"{card.short_name}: инструмента нет у Финама")
        return symbol

    def _card_of(self, uid: str, symbol: str):
        """Карточка по UID запроса, а без него — по ``symbol`` Финама (стрим, чужие заявки)."""
        return (self._symbols.card_by_uid(uid) if uid else None) or self._symbols.card_for(symbol)

    # --- OrderPort -------------------------------------------------------------
    def _place(self, uid: str, side: str, lots: int, key: str, kind: int, *, price: Decimal | None = None,
               stop_price: Decimal | None = None, day_only: bool = False):
        card = self._card(uid)
        order = orders_pb2.Order(account_id=self._account, symbol=self._symbol(card),
                                 quantity=_decimal(orders.quantity(card, lots)), side=orders.SIDES[side], type=kind,
                                 client_order_id=orders.client_key(key))
        if kind != orders_pb2.ORDER_TYPE_MARKET:
            order.time_in_force = orders_pb2.TIME_IN_FORCE_DAY      # у фьючерса GTC — отказ {60}
        if price is not None:
            order.limit_price.CopyFrom(_decimal(price))
        if stop_price is not None:
            order.stop_price.CopyFrom(_decimal(stop_price))
            order.stop_condition = orders.STOP_CONDITIONS[side]
            # Стоп-вход живёт до конца дня: даты срока в ``Order`` нет, срок входа держит контур
            # (add-broker-stop-entry-and-exits); защитный стоп — «до отмены».
            order.valid_before = (orders_pb2.VALID_BEFORE_END_OF_DAY if day_only
                                  else orders_pb2.VALID_BEFORE_GOOD_TILL_CANCEL)
        return card, self._call("orders.PlaceOrder", order)

    def post_limit(self, uid: str, side: str, lots: int, price: Decimal, key: str) -> OrderReport:
        card, state = self._place(uid, side, lots, key, orders_pb2.ORDER_TYPE_LIMIT, price=price)
        return self._with_trades(state, card)

    def post_market(self, uid: str, side: str, lots: int, key: str) -> OrderReport:
        card, state = self._place(uid, side, lots, key, orders_pb2.ORDER_TYPE_MARKET)
        return self._with_trades(state, card)

    def cancel(self, broker_order_id: str) -> None:
        self._call("orders.CancelOrder", orders_pb2.CancelOrderRequest(account_id=self._account,
                                                                       order_id=broker_order_id))

    def order_state(self, uid: str, key: str | None, number: str | None) -> OrderReport | None:
        if number:
            state = self._get_order(number)
            if state is None:
                return None
            if state.order_id != number:
                log.warning("Финам: GetOrder по номеру …%s отдал другую заявку — это номер стоп-заявки", number[-4:])
                return None
        elif key:
            wanted = orders.client_key(key)
            found = [state for state in self._orders()
                     if state.order.client_order_id == wanted and state.order.type not in orders.STOP_TYPES]
            if not found:
                return None
            state = found[-1]
        else:
            return None
        return self._with_trades(state, self._card_of(uid, state.order.symbol))

    def _get_order(self, number: str):
        try:
            return self._call("orders.GetOrder", orders_pb2.GetOrderRequest(account_id=self._account,
                                                                            order_id=number))
        except OrderFailure as failure:
            if failure.kind == "not_found":
                return None
            raise

    def _orders(self) -> list:
        return list(self._call("orders.GetOrders", orders_pb2.OrdersRequest(account_id=self._account)).orders)

    # --- сделки -----------------------------------------------------------------
    def _with_trades(self, state, card) -> OrderReport:
        report = orders.order_report(state, card)
        if report.lots_executed <= 0 or not state.order_id:
            return report
        accepted = orders.when(state.accept_at) or orders.when(state.transact_at)
        since = accepted - TRADES_SLACK if accepted is not None else self._now() - TRADES_LOOKBACK
        trades = tuple(BrokerTrade(trade.trade_id, decimal_of(trade.price), orders.lots_of(card, decimal_of(trade.size)),
                                   orders.when(trade.timestamp) or self._now())
                       for trade in self.trades(since) if trade.order_id == state.order_id and trade.trade_id)
        return OrderReport(report.broker_order_id, None, report.status, report.lots_requested, report.lots_executed,
                           report.instrument_uid, trades, at=report.at)

    def trades(self, since: datetime) -> list:
        """Сделки счёта с ``since`` до сейчас (``Trades``); ответ живёт 2 секунды."""
        now = self._now()
        cached = self._trades
        if cached is not None and now - cached[0] < TRADES_CACHE and cached[1] <= since:
            return cached[2]
        request = accounts_pb2.TradesRequest(account_id=self._account, limit=TRADES_LIMIT, interval=interval_pb2.Interval(
            start_time=_stamp(since), end_time=_stamp(now + TRADES_SLACK)))
        items = list(self._call("accounts.Trades", request).trades)
        self._trades = (now, since, items)
        return items

    def account_fees(self, since: datetime) -> list[AccountFee]:
        """Дневная брокерская комиссия (add-finam-compare): ``Transactions`` ``COMMISSION`` без инструмента."""
        now = self._now()
        request = accounts_pb2.TransactionsRequest(account_id=self._account, limit=TRADES_LIMIT,
                                                   interval=interval_pb2.Interval(start_time=_stamp(since),
                                                                                  end_time=_stamp(now + TRADES_SLACK)))
        result = []
        for item in self._call("accounts.Transactions", request).transactions:
            if item.transaction_category != COMMISSION or item.symbol or not item.id:
                continue
            amount = abs(money_of(item.change)).quantize(CENT)
            if amount:
                result.append(AccountFee(f"finam:{item.id}", item.timestamp.ToDatetime(tzinfo=timezone.utc), amount,
                                         item.transaction_name or "Брокерская комиссия"))
        return result

    # --- StopPort ----------------------------------------------------------------
    def post_stop(self, uid: str, side: str, lots: int, stop_price: Decimal, key: str,
                  expires_at: datetime | None = None) -> str:
        """Стоп на сторону ``side`` (покупка — ``LAST_UP``); со сроком — стоп-вход до конца дня."""
        _, state = self._place(uid, side, lots, key, orders_pb2.ORDER_TYPE_STOP, stop_price=stop_price,
                               day_only=expires_at is not None)
        return state.order_id

    def cancel_stop(self, stop_order_id: str) -> None:
        self.cancel(stop_order_id)

    def poll_stops(self, queries: list[StopQuery], known: set[str], since: datetime,
                   until: datetime) -> list[StopMatch]:
        states = self._orders()
        stops = [state for state in states if state.order.type in orders.STOP_TYPES]
        by_id = {state.order_id: state for state in stops}
        bound = set(known)
        result = []
        for query in queries:
            if query.stop_order_id and not query.lost:
                state = by_id.get(query.stop_order_id)
                if state is not None:
                    result.append(StopMatch(self._stop(state, query.instrument_uid)))
                    continue
                report = self._stop_by_number(query)
                if report is not None or not query.search:
                    result.append(StopMatch(report))
                    continue
            if not query.search:
                result.append(StopMatch(None))
                continue
            found = self._by_key(query, stops, bound)
            if len(found) == 1:
                bound.add(found[0].order_id)
                result.append(StopMatch(self._stop(found[0], query.instrument_uid), candidates=1, searched=True))
            else:
                result.append(StopMatch(None, candidates=len(found), searched=True))
        return result

    def _stop(self, state, uid: str) -> StopReport:
        return orders.stop_report(state, self._card_of(uid, state.order.symbol))

    @staticmethod
    def _by_key(query: StopQuery, stops: list, bound: set[str]) -> list:
        """Стоп с нашим ключом (тот же день); строка «потеряна» ищет только активную лишнюю."""
        wanted = orders.client_key(query.key)
        return [state for state in stops if state.order.client_order_id == wanted and state.order_id not in bound
                and (not query.lost or orders.stop_status(state.status) == "active")]

    def _stop_by_number(self, query: StopQuery) -> StopReport | None:
        """Стопа нет в ``GetOrders`` (другой день): ``GetOrder`` по номеру и ловушка сработавшего стопа."""
        state = self._get_order(query.stop_order_id)
        if state is None:
            return None
        if state.order_id == query.stop_order_id:
            return self._stop(state, query.instrument_uid) if state.order.type in orders.STOP_TYPES else None
        card = self._card(query.instrument_uid)
        if state.order.symbol == self._symbol(card) and orders.SIDE_NAMES.get(state.order.side) == query.side:
            # Финам отдаёт по номеру сработавшего стопа порождённую им заявку (разведка Ф0, 24.11).
            return StopReport(query.stop_order_id, query.instrument_uid, query.side, query.lots, "executed",
                              exchange_order_id=state.order_id)
        log.warning("Финам: GetOrder по номеру стопа …%s отдал заявку другого инструмента или стороны",
                    query.stop_order_id[-4:])
        return None

    # --- MarketPort ----------------------------------------------------------------
    def last_price(self, uid: str) -> Decimal | None:
        response = self._call("marketdata.LastQuote", marketdata_pb2.QuoteRequest(symbol=self._symbol(self._card(uid))))
        price = decimal_of(response.quote.last) if response.quote.HasField("last") else None
        return price if price is not None and price > 0 else None

    def price_band(self, uid: str) -> tuple[Decimal, Decimal] | None:
        return None                     # коридора цены в API Финама нет: проверяет биржа

    def instrument_uid(self, ticker: str, future: bool) -> str:
        """UID карточки ядра: ключ инструмента контура — тикер или уже UID."""
        card = self._symbols.card_by_uid(ticker) or self._symbols.card_by_ticker(ticker, FUTURE if future else SHARE)
        if card is None:
            raise OrderFailure("not_found", "NO_CARD", message="инструмента нет в каталоге ядра")
        return card.uid

    def _margin(self, card) -> dict:
        try:
            return self._symbols.margin(self._symbol(card))
        except BrokerCallError as exc:
            raise orders.failure(exc) from None

    def futures_margin(self, uid: str) -> dict:
        """ГО Финама на лонг и шорт сейчас; шаг и его стоимость остаются из карточки ядра."""
        return {name: value for name, value in self._margin(self._card(uid)).items() if value}

    # --- MarginLimits: оценка адаптера ------------------------------------------------
    def max_lots(self, uid: str, side: str, price: Decimal) -> int:
        """Лоты по свободным деньгам счёта: фьючерс — ÷ ГО стороны, акция — ÷ (цена × лот), без плеча."""
        card = self._card(uid)
        try:
            cash = available_cash(self._transport, self._account)
        except BrokerCallError as exc:
            raise orders.failure(exc) from None
        if cash is None:
            raise OrderFailure("unknown", "NO_CASH", message="у счёта нет available_cash")
        if card.kind == FUTURE:
            go = self._margin(card).get("go_buy" if side == "BUY" else "go_sell")
            if not go or go <= 0:
                raise OrderFailure("unknown", "NO_MARGIN", message="ГО Финама не прочитано")
            per_lot = go
        else:
            per_lot = price * card.lot
            if per_lot <= 0:
                raise OrderFailure("unknown", "NO_PRICE")
        return max(0, int((cash / per_lot).to_integral_value(ROUND_FLOOR)))

    # --- OrderFeed ---------------------------------------------------------------------
    def order_stream(self) -> Iterator[OrderReport | None]:
        method = "orders.SubscribeOrders"
        call = self._transport.open_stream(method, orders_pb2.SubscribeOrdersRequest(account_id=self._account))
        try:
            for message in call:
                if not message.orders:
                    yield None              # подтверждение подписки — пустое сообщение
                    continue
                for state in message.orders:
                    if state.order.type in orders.STOP_TYPES:
                        yield None          # стопы сверяет опрос; порождённая заявка придёт отдельно
                    else:
                        yield orders.order_report(state, self._symbols.card_for(state.order.symbol))
        except BrokerCallError:
            raise
        except Exception as exc:  # noqa: BLE001 — обрыв стрима: код gRPC без объекта исключения
            raise self._transport.error(method, exc) from None
        finally:
            if hasattr(call, "cancel"):
                call.cancel()
