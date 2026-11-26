"""Дневная брокерская комиссия «Счёта Финам» — расход счёта (add-finam-compare, решение 3).

Финам списывает её на клиринге одной операцией ``Transactions`` категории ``COMMISSION`` без инструмента
и без сделки (разведка Ф0, «е»). По сделкам она не делится: ``FinamAccountFees`` раз в 30 минут читает
операции за 7 дней и пишет их в ``broker.sqlite3`` контура (``BrokerStore.record_account_fees``); ключ —
номер операции, повтор не задваивает. Операции ``COMMISSION`` с инструментом — комиссии сделок, их даёт
``Trades.commission`` (``FinamFees``).
"""

from __future__ import annotations

from datetime import datetime, timedelta

from src.broker_contour.port import OrderFailure
from src.logging_setup import get_logger

log = get_logger(__name__)

EVERY = timedelta(minutes=30)
HORIZON = timedelta(days=7)


class FinamAccountFees:
    """Расходы счёта Финама без сделки в ``broker.sqlite3`` контура."""

    def __init__(self, port, store):
        self._port, self._store = port, store
        self._last: datetime | None = None

    def run(self, now: datetime) -> int:
        """Первый проход — сразу, дальше не чаще раза в 30 минут; сбой брокера — без записи до следующего."""
        if self._last is not None and now - self._last < EVERY:
            return 0
        self._last = now
        try:
            fees = self._port.account_fees(now - HORIZON)
        except OrderFailure as exc:
            log.warning("Дневная комиссия Финама не прочитана (%s)", exc.code or exc.kind)
            return 0
        added = self._store.record_account_fees(fees)
        if added:
            log.info("Дневная комиссия Финама: записано операций %d", added)
        return added
