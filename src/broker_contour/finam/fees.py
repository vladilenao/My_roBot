"""Настоящие комиссии сделок Финама (add-finam-orders, решение 7).

Исполнение проводится с оценкой по последней настоящей комиссии инструмента (``fee_estimate``), без неё —
``[contours.finam] commission_pct``. Финам заполняет ``Trades.commission``
только после клиринга (разведка Ф0, 25.11), поэтому ``FinamFees`` раз в 30 минут читает сделки счёта за
период ждущих исполнений ``finam:<номер сделки>`` и выпускает ``FeeAdjustment`` — журнал правит комиссию
через ``cost_adjustments``, как у Т-Инвест. Дневная брокерская комиссия счёта (``Transactions``
``COMMISSION``) — расход счёта, а не сделки: по сделкам она не делится.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal

from src.broker.port import FeeAdjustment
from src.broker_contour.finam.values import decimal_of
from src.broker_contour.port import OrderFailure
from src.logging_setup import get_logger

log = get_logger(__name__)

FILLS_PREFIX = "finam"                      # номера исполнений контура у Финама (LiveBroker, fills_prefix)
EXECUTION_PREFIX = f"{FILLS_PREFIX}:"
EVERY = timedelta(minutes=30)
HORIZON = timedelta(days=7)
LOOKBACK = timedelta(hours=1)
_CENT = Decimal("0.01")

_PENDING = (
    "SELECT execution_id, executed_at FROM fills "
    "WHERE COALESCE(fee_source, '') <> 'broker' AND execution_id LIKE ? AND executed_at >= ? "
    "ORDER BY executed_at, execution_id"
)


def _when(text: str) -> datetime:
    value = datetime.fromisoformat(text)
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


class FinamFees:
    """Комиссии ``Trades.commission`` для исполнений журнала сделок контура ``finam``."""

    def __init__(self, port, connection: Callable[[], sqlite3.Connection]):
        self._port, self._connection = port, connection
        self._last: datetime | None = None
        self._stale_warned = False

    def run(self, now: datetime) -> list[FeeAdjustment]:
        """Поправки комиссий не чаще раза в 30 минут; сбой брокера — без поправок до следующего прохода."""
        if self._last is not None and now - self._last < EVERY:
            return []
        self._last = now
        try:
            rows = self._connection().execute(_PENDING, (EXECUTION_PREFIX + "%", (now - HORIZON).isoformat())).fetchall()
        except sqlite3.Error as exc:
            log.warning("Комиссии Финама: журнал сделок не прочитан (%s)", type(exc).__name__)
            return []
        if not rows:
            return []
        pending = {row[0].removeprefix(EXECUTION_PREFIX): row[0] for row in rows}
        since = min(_when(row[1]) for row in rows) - LOOKBACK
        try:
            trades = self._port.trades(since)
        except OrderFailure as exc:
            log.warning("Комиссии Финама не прочитаны (%s)", exc.code or exc.kind)
            return []
        result = []
        for trade in trades:
            execution_id = pending.get(trade.trade_id)
            if execution_id is None or not trade.HasField("commission"):
                continue
            fee = decimal_of(trade.commission.value)
            if fee is None:
                continue
            result.append(FeeAdjustment(adjustment_id=f"finamfee:{trade.trade_id}", execution_id=execution_id,
                                        new_fee=abs(fee).quantize(_CENT, rounding=ROUND_HALF_UP), timestamp=now))
        if len(result) < len(pending):
            self._warn_waiting(len(pending) - len(result))
        return result

    def _warn_waiting(self, count: int) -> None:
        if not self._stale_warned:
            self._stale_warned = True
            log.info("Комиссии Финама: %d исполнений ждут клиринга, пока с оценкой", count)
