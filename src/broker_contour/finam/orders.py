"""Заявки Финама без сети (add-finam-orders, решения 1, 2, 4, 5): ключ, статусы, лоты, отказы.

Чистый перевод между портом контура и сообщениями Finam Trade API — здесь нет вызовов и состояния.

- **Ключ.** ``client_order_id`` Финама — не длиннее 20 символов, поэтому он вычисляется из ключа журнала
  (UUID5 от ``command_id``): ``rb`` + 18 символов base32 от SHA-256. Тот же ключ журнала — тот же ключ Финама
  в любом процессе; хранить соответствие не нужно.
- **Статусы.** Одна таблица на заявки и стоп-заявки; ей же пользуется снимок счёта (``account.py``).
- **Лоты.** У фьючерса количество Финама — контракты (лот карточки 1), у акции — штуки: лоты × лот карточки.
- **Отказы.** ``INVALID_ARGUMENT`` с кодом Финама в скобках в начале текста (``{34}``, ``[145]``, ``{60}``).
"""

from __future__ import annotations

import base64
import hashlib
import re
from datetime import datetime, timezone
from decimal import Decimal

from src.broker_contour.finam.values import decimal_of
from src.broker_contour.port import BrokerCallError, BrokerOutage, OrderFailure, OrderReport, StopReport
from src.finam.proto.grpc.tradeapi.v1 import side_pb2
from src.finam.proto.grpc.tradeapi.v1.orders import orders_service_pb2 as orders_pb2

S = orders_pb2.OrderStatus
T = orders_pb2.OrderType
KEY_PREFIX = "rb"                       # заявки робота; у разведки Ф0 — «fp»
KEY_LENGTH = 20                         # предел client_order_id у Финама

SIDES = {"BUY": side_pb2.SIDE_BUY, "SELL": side_pb2.SIDE_SELL}
SIDE_NAMES = {value: name for name, value in SIDES.items()}
# Стоп на стороне выхода: продажа (длинная сделка) — цена упала до стопа, покупка — выросла.
STOP_CONDITIONS = {"SELL": orders_pb2.STOP_CONDITION_LAST_DOWN, "BUY": orders_pb2.STOP_CONDITION_LAST_UP}
STOP_TYPES = frozenset({T.ORDER_TYPE_STOP, T.ORDER_TYPE_STOP_LIMIT})

# --- статусы: одна таблица -----------------------------------------------------
FILLED = frozenset({S.ORDER_STATUS_FILLED, S.ORDER_STATUS_EXECUTED, S.ORDER_STATUS_SL_EXECUTED,
                    S.ORDER_STATUS_TP_EXECUTED})
CANCELLED = frozenset({S.ORDER_STATUS_CANCELED, S.ORDER_STATUS_REPLACED, S.ORDER_STATUS_DISABLED})
EXPIRED = frozenset({S.ORDER_STATUS_EXPIRED, S.ORDER_STATUS_DONE_FOR_DAY})
REJECTED = frozenset({S.ORDER_STATUS_REJECTED, S.ORDER_STATUS_FAILED, S.ORDER_STATUS_DENIED_BY_BROKER,
                      S.ORDER_STATUS_REJECTED_BY_EXCHANGE})
# Заявка завершена: в снимке счёта она уже не «активная».
FINAL_STATUSES = FILLED | CANCELLED | EXPIRED | REJECTED | {S.ORDER_STATUS_UNSPECIFIED}
STOP_FORWARDING = frozenset({S.ORDER_STATUS_FORWARDING, S.ORDER_STATUS_SL_FORWARDING,
                             S.ORDER_STATUS_TP_FORWARDING})


def order_status(status: int) -> str:
    """Статус заявки порта: new · partial · fill · cancelled · rejected · unknown."""
    if status == S.ORDER_STATUS_UNSPECIFIED:
        return "unknown"
    if status == S.ORDER_STATUS_PARTIALLY_FILLED:
        return "partial"
    if status in FILLED:
        return "fill"
    if status in CANCELLED or status in EXPIRED:
        return "cancelled"
    if status in REJECTED:
        return "rejected"
    return "new"                        # NEW, PENDING_NEW, WAIT, PENDING_CANCEL … — заявка жива


def stop_status(status: int) -> str:
    """Статус стоп-заявки порта: active · executed · cancelled · expired · unknown."""
    if status == S.ORDER_STATUS_UNSPECIFIED or status in STOP_FORWARDING or status == S.ORDER_STATUS_PARTIALLY_FILLED:
        return "unknown"                # FORWARDING: сработал, заявка ещё уходит на биржу — ждём опроса
    if status in FILLED:
        return "executed"
    if status in EXPIRED:
        return "expired"
    if status in CANCELLED or status in REJECTED:
        return "cancelled"
    return "active"                     # WATCHING, NEW …


# --- ключ ---------------------------------------------------------------------
def client_key(key: str) -> str:
    """Ключ Финама (≤ 20 символов) из ключа журнала."""
    digest = base64.b32encode(hashlib.sha256(key.encode()).digest()).decode().lower()
    return (KEY_PREFIX + digest)[:KEY_LENGTH]


# --- лоты ---------------------------------------------------------------------
def quantity(card, lots: int) -> Decimal:
    """Количество Финама: контракты у фьючерса, штуки у акции."""
    return Decimal(lots) * (1 if card.kind == "future" else card.lot)


def lots_of(card, value: Decimal | None) -> int:
    """Лоты из количества Финама; без карточки — как прислал брокер."""
    if value is None:
        return 0
    lot = 1 if card is None or card.kind == "future" else card.lot
    return int(value / lot)


def when(stamp) -> datetime | None:
    """``Timestamp`` Финама; пустой — ``None``."""
    if stamp is None or (not stamp.seconds and not stamp.nanos):
        return None
    return stamp.ToDatetime(tzinfo=timezone.utc)


def order_report(state, card) -> OrderReport:
    """``OrderState`` → отчёт порта без сделок и без ключа: строку журнала ``LiveBroker`` находит по номеру."""
    requested = decimal_of(state.initial_quantity) if state.HasField("initial_quantity") else None
    if requested is None:
        requested = decimal_of(state.order.quantity) if state.order.HasField("quantity") else None
    executed = decimal_of(state.executed_quantity) if state.HasField("executed_quantity") else None
    return OrderReport(state.order_id, None, order_status(state.status), lots_of(card, requested),
                       lots_of(card, executed), "" if card is None else card.uid,
                       at=when(state.transact_at) or when(state.accept_at))


def stop_report(state, card) -> StopReport:
    order = state.order
    return StopReport(state.order_id, "" if card is None else card.uid, SIDE_NAMES.get(order.side, ""),
                      lots_of(card, decimal_of(order.quantity)), stop_status(state.status),
                      exchange_order_id=state.triggered_order_id or "", created_at=when(state.accept_at))


# --- отказы -------------------------------------------------------------------
TRANSPORT_CODES = frozenset({"UNAVAILABLE", "DEADLINE_EXCEEDED", "INTERNAL", "UNKNOWN", "CANCELLED", "ABORTED",
                             "UNAUTHENTICATED"})
_FINAM_CODE = re.compile(r"^\s*[{\[](\d+)[}\]]")


def finam_code(details: str) -> str:
    """Код Финама из начала текста: ``{34}`` → ``34``, ``[145]`` → ``145``; нет — пусто."""
    match = _FINAM_CODE.match(details or "")
    return match.group(1) if match else ""


def failure(error: BrokerCallError) -> OrderFailure:
    """Ошибка вызова заявки → вид ``OrderFailure``; причина журнала — ``broker:<код Финама>``."""
    code = error.code
    if isinstance(error, BrokerOutage) or code in TRANSPORT_CODES or not code.isupper():
        kind = "unknown"                # брокер мог принять заявку — её ищут по ключу
    elif code == "ALREADY_EXISTS":
        kind = "duplicate"
    elif code == "NOT_FOUND":
        kind = "not_found"
    elif code == "RESOURCE_EXHAUSTED":
        kind = "rate_limited"
    else:
        kind = "rejected"
    return OrderFailure(kind, code, finam_code(error.details), error.details)
