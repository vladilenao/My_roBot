"""Оценка комиссии сделки Финама до клиринга (fix-finam-fee-estimate).

Комиссия сделки Финама — биржевой сбор: за день одинаковый за лот и свой у инструмента (Si 0,0046 % стоимости
контракта, BR 0,0130 %), поэтому один ``commission_pct`` на всех не подходит. Ставка берётся из последней
настоящей комиссии того же инструмента в журнале контура; истории нет — действует ``commission_pct``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import ROUND_DOWN, Decimal, InvalidOperation

from src.broker.port import CommissionRate
from src.broker_contour.finam.fees import EXECUTION_PREFIX
from src.instruments.futures import assignment_family
from src.instruments.model import instrument_key
from src.logging_setup import get_logger

log = get_logger(__name__)

HORIZON = timedelta(days=30)
# Вниз, чтобы по той же цене округление оценки вверх не добавило лишнюю копейку.
_RATE_STEP = Decimal("1e-10")

_CONFIRMED = (
    "SELECT t.instrument_id, f.quantity, f.price, f.fee, t.price_step, t.step_cost, f.executed_at "
    "FROM fills f JOIN trades t ON t.trade_id = f.trade_id "
    "WHERE f.fee_source = 'broker' AND f.execution_id LIKE ? AND f.executed_at >= ? "
    "ORDER BY f.executed_at DESC, f.rowid DESC"
)


class FinamFeeEstimate:
    """Ставка комиссии инструмента по журналу сделок контура ``finam``."""

    def __init__(self, connection: Callable[[], sqlite3.Connection]):
        self._connection = connection

    def __call__(self, instrument, now: datetime) -> CommissionRate | None:
        """Ставка последнего исполнения с комиссией брокера не старше 30 дней; нет такого — ``None``."""
        since = (now.astimezone(timezone.utc) - HORIZON).isoformat()
        try:
            rows = self._connection().execute(_CONFIRMED, (EXECUTION_PREFIX + "%", since)).fetchall()
        except sqlite3.Error as exc:
            log.warning("Оценка комиссии Финама: журнал сделок не прочитан (%s)", type(exc).__name__)
            return None
        key = instrument_key(instrument)
        family = assignment_family(instrument.ticker, getattr(instrument, "short_name", None),
                                   getattr(instrument, "family", None))
        for instrument_id, quantity, price, fee, step, cost, at in rows:
            if instrument_id != key and (family is None or assignment_family(instrument_id) != family):
                continue
            pct = _rate(quantity, price, fee, step, cost)
            if pct is not None:
                return CommissionRate(pct, "broker-history", at)
        return None


def _rate(quantity, price, fee, step, cost) -> Decimal | None:
    """Комиссия за лот в процентах стоимости контракта; неполные или нулевые данные — ``None``."""
    try:
        lots, price, fee, step, cost = (Decimal(str(value)) for value in (quantity, price, fee, step, cost))
    except InvalidOperation:
        return None
    if not all(value.is_finite() and value > 0 for value in (lots, price, fee, step, cost)):
        return None
    return (fee / lots / (price * cost / step) * 100).quantize(_RATE_STEP, rounding=ROUND_DOWN)
