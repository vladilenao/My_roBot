"""Нулевая комиссия пассивной лимитной заявки Финама (fix-finam-zero-fee).

Факты «Счёта Финам» 30.11.2026: вход Si стоял в стакане 8 и 31 с, исполнился по своей цене — комиссии у сделки
нет и после клиринга, брокер ничего не списал. Вход BR 26.11 исполнился по своей цене за 0,16 с — комиссия 10,16 ₽.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta
from decimal import Decimal

import pytest

from src.broker_contour.finam.fees import FinamFees
from src.broker_contour.orders import order_key
from src.broker_contour.port import AccountFee
from src.broker_contour.store import BrokerStore
from src.trade_management.actions import EntryOrderType, OpenTrade
from tests.unit.broker_contour.finam.test_finam_orders import TRADE, Harness
from tests.unit.broker_contour.test_tinvest_broker import _plan

D = Decimal


class Maker(Harness):
    """Вход исполнен через ``wait`` секунд по цене заявки со сдвигом ``shift``; в журнале сделок — оценка."""

    def entry(self, *, wait=8.0, shift="0", lots=(2,)):
        self.broker.register_trade(_plan(TRADE))
        self.broker.submit(OpenTrade(f"{TRADE}:entry", TRADE, 0, "signal", sum(lots), EntryOrderType.LIMIT,
                                     D("2.8457")), self.clock())
        key = self.key = order_key(f"{TRADE}:entry")
        self.clock.advance(wait)
        for part in lots:
            price = self.ledger.get(key).price + D(shift)
            self.broker.ingest(self.report(self.exchange.fill(self.exchange.number_of(key), part, str(price))))
        self.service()
        self.executions = self.ledger.executions(key)
        assert len(self.executions) == len(lots)
        self.journal_db = sqlite3.connect(self.tmp_path / "trades.sqlite3")
        self.journal_db.execute("CREATE TABLE fills (execution_id TEXT, executed_at TEXT, fee_source TEXT)")
        self.journal_db.executemany("INSERT INTO fills VALUES (?, ?, 'configured')",
                                    [(item.execution_id, item.at.isoformat()) for item in self.executions])
        self.fees = FinamFees(self.port, lambda: self.journal_db, self.ledger)
        return self

    def daily_fee(self, after_hours=12):
        BrokerStore(self.tmp_path / "broker.sqlite3").record_account_fees(
            [AccountFee("finam:1", self.executions[0].at + timedelta(hours=after_hours), D("0.90"), "комиссия")])
        return self

    def run(self, hours):
        return self.fees.run(self.executions[0].at + timedelta(hours=hours))


@pytest.fixture
def m(tmp_path):
    maker = Maker(tmp_path)
    yield maker
    maker.close()


@pytest.mark.parametrize("empty", [False, True], ids=["поля нет", "значение пустое"])
def test_maker_gets_zero(m, empty, caplog):
    m.entry().daily_fee()
    if empty:
        m.exchange.trades[0].commission.SetInParent()
    with caplog.at_level(logging.INFO):
        [adjustment] = m.run(37)
    assert (adjustment.execution_id, adjustment.new_fee) == (m.executions[0].execution_id, D(0))
    assert "1 исполнений пассивных лимитных заявок — комиссия 0" in caplog.text


def test_maker_fills_of_one_order(m):
    m.entry(lots=(1, 1)).daily_fee()
    assert [item.new_fee for item in m.run(37)] == [D(0), D(0)]


def test_broker_commission_wins(m):
    m.entry().daily_fee()
    m.exchange.clearing("7.62")
    assert [item.new_fee for item in m.run(37)] == [D("7.62")]


def test_waits_for_clearing(m):
    m.entry().daily_fee()
    assert m.run(35) == []
    assert len(m.run(36)) == 1


def test_no_daily_fee_no_zero(m):
    m.entry()
    assert m.run(48) == []


def test_daily_fee_before_trade_does_not_count(m):
    m.entry().daily_fee(after_hours=-12)
    assert m.run(48) == []


def test_fee_of_marketable_limit_at_own_price_waits(m):
    """BR 26.11: цена заявки, но 0,16 с — встречная, комиссию брокер ещё пришлёт."""
    m.entry(wait=0.16).daily_fee()
    assert m.run(48) == []


def test_better_price_is_not_maker(m):
    m.entry(shift="-0.001").daily_fee()
    assert m.run(48) == []


@pytest.mark.parametrize("values", [{"sends": 2}, {"order_type": "market"}], ids=["повтор ключа", "рыночная"])
def test_other_orders_are_not_maker(m, values):
    m.entry().daily_fee()
    m.ledger.update(m.key, **values)
    assert m.run(48) == []


def test_unknown_execution_and_missing_trade(m):
    m.entry().daily_fee()
    m.exchange.trades.clear()                                     # сделки нет в ответе брокера — не ноль
    assert m.run(37) == []
    m.journal_db.execute("UPDATE fills SET execution_id='finam:X'")
    assert m.run(38) == []


def test_stale_warning_once(m, caplog):
    m.entry(wait=0.16)
    with caplog.at_level(logging.WARNING):
        m.run(24 * 7 + 1)
        m.run(24 * 7 + 2)
    assert caplog.text.count("Комиссии Финама не найдены у 1 исполнений старше 7 дней") == 1
