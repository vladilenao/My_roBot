"""Разведка стоп-входа песочницы: проверки П27–П31 на 1 лоте (add-broker-stop-entry-and-exits, решение 8).

Отвечает на вопросы, от которых зависит вход стоп-заявкой и лимит выхода в контуре «Песочница»:
принимает ли брокер ``STOP_LOSS`` на покупку без позиции со сроком ``GOOD_TILL_DATE``, что он делает со
стоп-заявкой, чей уровень уже пройден, истекает ли стоп-заявка в свой срок, что приходит при срабатывании
и живут ли вместе стоп-заявка и лимит на продажу на одну и ту же позицию.

Работает только со счётом песочницы (токен песочницы, ``SandboxGateway``). Подготовка (счёт, торги, стрим)
и уборка (снять заявки и стоп-заявки инструмента, закрыть позицию) — как у ``probe``.
"""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

from t_tech.invest.schemas import (
    OrderDirection,
    OrderIdType,
    OrderType,
    StopOrderDirection,
    StopOrderExpirationType,
    StopOrderStatusOption,
    StopOrderType,
)
from t_tech.invest.utils import decimal_to_quotation

from src.sandbox.actions import active_orders, active_stop_orders, new_key, price
from src.sandbox.gateway import BrokerCallError
from src.sandbox.probe import NO, SKIPPED, YES, Probe, ceil_to_step, floor_to_step
from src.sandbox.probe_stops import STOP_STATUS, _tail

LOTS = 1
EXPIRY = timedelta(minutes=3)             # срок стоп-входа П27: истечение проверяет П29
EXPIRY_GRACE = timedelta(seconds=30)
ENTRY_CHECKS = (
    ("П1", "Счёт робота в песочнице"),
    ("П3", "Инструмент и торги"),
    ("П5", "Стрим исполнений"),
    ("П27", "Стоп-вход со сроком"),
    ("П28", "Уровень уже пройден"),
    ("П30", "Срабатывание стоп-входа"),
    ("П29", "Истечение у брокера"),
    ("П31", "Лимит выхода рядом со стопом"),
    ("П15", "Песочница убрана"),
)
_ACTIVE = StopOrderStatusOption.STOP_ORDER_STATUS_ACTIVE
_EXECUTED = StopOrderStatusOption.STOP_ORDER_STATUS_EXECUTED
_EXPIRED = StopOrderStatusOption.STOP_ORDER_STATUS_EXPIRED


class EntryStopProbe(Probe):
    CHECKS = ENTRY_CHECKS
    TITLE = "Разведка стоп-входа песочницы"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._dated_id = ""
        self._dated_until = None
        self._entry_id = ""
        self._exchange_id = ""

    def _params_line(self) -> str:
        return (f"Параметры: инструмент {self.settings.instrument}, --stop-ticks {self.settings.stop_ticks}, "
                f"--stop-wait {self.settings.stop_wait_min:g}, лотов {LOTS}.")

    # --- ход разведки ----------------------------------------------------
    def _run(self) -> None:
        codes = [code for code, _ in ENTRY_CHECKS if code != "П15"]
        if not self._step("П1", self._check_account):
            self.exit_code = 1
            self._skip(codes[1:], "нет счёта робота")
            return
        if not self._step("П3", self._check_instrument):
            if self.exit_code == 0:
                self.exit_code = 1
            self._skip(codes[2:], "торги не идут" if self.results["П3"].outcome == NO
                       else "инструмент не определён")
            return
        self._step("П5", self._start_stream)
        if not self._step("П27", self._dated_entry):
            self._skip(["П29"], "стоп-входа со сроком нет")
        self._step("П28", self._passed_level)
        triggered = self._step("П30", self._wait_entry)
        if self._dated_id:
            self._step("П29", self._check_expiry)
        if triggered or self._instrument_lots() > 0:
            self._step("П31", self._limit_beside_stop)
        else:
            self._skip(["П31"], "позиции нет: стоп-вход не сработал")

    # --- запросы ---------------------------------------------------------
    def _post_stop(self, direction, level: Decimal, *, until=None):
        expiry = {"expiration_type": StopOrderExpirationType.STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_CANCEL}
        if until is not None:
            expiry = {"expiration_type": StopOrderExpirationType.STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_DATE,
                      "expire_date": until}
        self._placed = True
        return self.gateway.call(
            "stop_orders.post_stop_order", instrument_id=self.instrument.uid, quantity=LOTS,
            stop_price=decimal_to_quotation(level), direction=direction, account_id=self.account.account_id,
            stop_order_type=StopOrderType.STOP_ORDER_TYPE_STOP_LOSS, order_id=new_key(), **expiry)

    def _stop(self, stop_id: str):
        response = self.gateway.call("stop_orders.get_stop_orders", account_id=self.account.account_id,
                                     status=StopOrderStatusOption.STOP_ORDER_STATUS_ALL,
                                     from_=self.started_at - timedelta(minutes=1),
                                     to=self.timing.clock() + timedelta(minutes=5))
        return next((stop for stop in response.stop_orders if stop.stop_order_id == stop_id), None)

    @staticmethod
    def _status(stop) -> str:
        return "не найдена" if stop is None else STOP_STATUS.get(stop.status, stop.status.name)

    def _step_size(self) -> Decimal:
        return self.instrument.price_step

    # --- П27: стоп-вход со сроком -------------------------------------------
    def _dated_entry(self) -> bool:
        last = self._last_price()
        level = ceil_to_step(last + self.settings.stop_ticks * self._step_size(), self._step_size())
        self._dated_until = self.timing.clock() + EXPIRY
        response = self._post_stop(StopOrderDirection.STOP_ORDER_DIRECTION_BUY, level, until=self._dated_until)
        self._dated_id = response.stop_order_id
        stop = self._stop(self._dated_id)
        head = f"покупка {price(level)} при последней {price(last)}, стоп-заявка {_tail(self._dated_id)}"
        if stop is None or stop.status != _ACTIVE:
            self._set("П27", NO, f"{head}; в GetStopOrders: {self._status(stop)}")
            return stop is not None
        expires = getattr(stop, "expiration_time", None)
        shown = f"срок в ответе {expires:%H:%M:%S} UTC" if expires else "срока в ответе нет"
        self._set("П27", YES, f"{head}; активна, {shown} (запрошен {self._dated_until:%H:%M:%S} UTC)")
        return True

    # --- П28: уровень уже пройден ---------------------------------------------
    def _passed_level(self) -> bool:
        last = self._last_price()
        level = floor_to_step(last - self.settings.stop_ticks * self._step_size(), self._step_size())
        head = f"покупка {price(level)} ниже последней {price(last)}"
        try:
            response = self._post_stop(StopOrderDirection.STOP_ORDER_DIRECTION_BUY, level,
                                       until=self.timing.clock() + EXPIRY)
        except BrokerCallError as exc:
            self._set("П28", YES, f"{head}: отказ брокера {exc}")
            return True
        self.timing.sleep(self.timing.poll_secs)
        stop = self._stop(response.stop_order_id)
        what = {_ACTIVE: "стоп-заявка принята и ждёт", _EXECUTED: "стоп-заявка исполнена сразу"}.get(
            getattr(stop, "status", None), f"стоп-заявка: {self._status(stop)}")
        if stop is not None and stop.status == _ACTIVE:
            self.gateway.call("stop_orders.cancel_stop_order", account_id=self.account.account_id,
                              stop_order_id=stop.stop_order_id)
            what += " (снята)"
        self._set("П28", YES, f"{head}: {what} через {self.timing.poll_secs:g} с")
        return True

    # --- П30: срабатывание стоп-входа ------------------------------------------
    def _wait_entry(self) -> bool:
        last = self._last_price()
        level = ceil_to_step(last + self._step_size(), self._step_size())
        until = self.timing.clock() + timedelta(minutes=self.settings.stop_wait_min + 1)
        self._entry_id = self._post_stop(StopOrderDirection.STOP_ORDER_DIRECTION_BUY, level,
                                         until=until).stop_order_id
        deadline = self.timing.clock() + timedelta(minutes=self.settings.stop_wait_min)
        highest = last
        while True:
            stop = self._stop(self._entry_id)
            if stop is not None and stop.status == _EXECUTED:
                return self._entered(stop, level)
            current = self._last_price()
            highest = max(highest, current)
            if self.timing.clock() >= deadline:
                self._set("П30", SKIPPED, f"цена до {price(level)} не дошла за {self.settings.stop_wait_min:g} мин, "
                                          f"максимум {price(highest)}")
                return False
            self.timing.sleep(self.timing.poll_secs)

    def _entered(self, stop, level: Decimal) -> bool:
        self._exchange_id = stop.exchange_order_id or ""
        parts = [f"стоп-заявка на покупку {price(level)} исполнена, exchange_order_id {_tail(self._exchange_id)}"]
        if self._stream.thread is not None:
            event = self._wait_event(lambda item: bool(self._exchange_id) and item.order_id == self._exchange_id
                                     and item.lots_executed > 0)
            parts.append("стрим принёс отчёт порождённой заявки" if event is not None
                         else f"в стриме отчёта нет за {self.timing.event_wait_secs:g} с")
        else:
            parts.append("стрим не подключён")
        found = False
        if self._exchange_id:
            try:
                state = self.gateway.call("orders.get_order_state", account_id=self.account.account_id,
                                          order_id=self._exchange_id,
                                          order_id_type=OrderIdType.ORDER_ID_TYPE_EXCHANGE)
                found = state.lots_executed > 0
                parts.append(f"GetOrderState по номеру биржи: исполнено {state.lots_executed} из {state.lots_requested}")
            except BrokerCallError as exc:
                parts.append(f"GetOrderState по номеру биржи: {exc}")
        held = self._instrument_lots()
        parts.append(f"позиция {held} лот(а)")
        self._set("П30", YES if found and held >= LOTS else NO, "; ".join(parts))
        return held > 0

    # --- П29: истечение у брокера ------------------------------------------------
    def _check_expiry(self) -> bool:
        deadline = self._dated_until + EXPIRY_GRACE
        while True:
            stop = self._stop(self._dated_id)
            status = getattr(stop, "status", None)
            if status == _EXPIRED:
                self._set("П29", YES, f"стоп-заявка {_tail(self._dated_id)} истекла (срок "
                                      f"{self._dated_until:%H:%M:%S} UTC)")
                return True
            if status is not None and status != _ACTIVE:
                self._set("П29", NO, f"стоп-заявка {_tail(self._dated_id)} до срока: {self._status(stop)}")
                return False
            if self.timing.clock() >= deadline:
                self._set("П29", NO, f"через {EXPIRY_GRACE.seconds} с после срока стоп-заявка "
                                     f"{_tail(self._dated_id)}: {self._status(stop)}")
                return False
            self.timing.sleep(self.timing.poll_secs)

    # --- П31: лимит выхода рядом со стопом ------------------------------------------
    def _limit_beside_stop(self) -> bool:
        for stop in active_stop_orders(self.gateway, self.account):      # оставшиеся стоп-входы не мешают проверке
            if stop.instrument_uid == self.instrument.uid:
                self.gateway.call("stop_orders.cancel_stop_order", account_id=self.account.account_id,
                                  stop_order_id=stop.stop_order_id)
        last = self._last_price()
        step = self._step_size()
        stop_level = floor_to_step(last - self.settings.stop_ticks * step, step)
        limit_level = ceil_to_step(last + self.settings.stop_ticks * step, step)
        stop_id = self._post_stop(StopOrderDirection.STOP_ORDER_DIRECTION_SELL, stop_level).stop_order_id
        try:
            limit = self.gateway.call(
                "orders.post_order", instrument_id=self.instrument.uid, quantity=LOTS,
                price=decimal_to_quotation(limit_level), direction=OrderDirection.ORDER_DIRECTION_SELL,
                account_id=self.account.account_id, order_type=OrderType.ORDER_TYPE_LIMIT, order_id=new_key())
        except BrokerCallError as exc:
            self._set("П31", NO, f"стоп-заявка на продажу {price(stop_level)} поставлена; лимит {price(limit_level)} "
                                 f"отклонён: {exc}")
            return False
        stop_alive = any(stop.stop_order_id == stop_id for stop in active_stop_orders(self.gateway, self.account))
        limit_alive = any(order.order_id == limit.order_id for order in active_orders(self.gateway, self.account))
        detail = (f"позиция {self._instrument_lots()}; стоп-заявка на продажу {price(stop_level)} "
                  f"{'активна' if stop_alive else 'не активна'}, лимит на продажу {price(limit_level)} "
                  f"{'активен' if limit_alive else 'не активен'}")
        self._set("П31", YES if stop_alive and limit_alive else NO, detail)
        return stop_alive and limit_alive
