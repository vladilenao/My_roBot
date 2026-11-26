"""Дневная брокерская комиссия «Счёта Финам» — расход счёта (add-finam-compare, решение 3).

``Transactions`` ``COMMISSION`` без инструмента → ``broker.sqlite3`` контура; повтор не задваивает,
комиссии с инструментом — это комиссии сделок (``Trades.commission``) и сюда не идут.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import timedelta
from decimal import Decimal

import grpc
import pytest

from src.broker_contour.finam.account_fees import FinamAccountFees
from src.broker_contour.port import AccountFeeSource, RobotAccount
from src.broker_contour.prices import PriceBook
from src.broker_contour.store import BrokerStore, read_account_fees
from src.finam.proto.grpc.tradeapi.v1.accounts import accounts_service_pb2 as accounts_pb2
from tests.unit.broker_contour.finam.fakes import ACCOUNT_ID, NG, FakeRpcError, money, stamp
from tests.unit.broker_contour.finam.test_finam_orders import Harness

D = Decimal
COMMISSION = accounts_pb2.Transaction.TransactionCategory.COMMISSION
DEPOSIT = accounts_pb2.Transaction.TransactionCategory.DEPOSIT


@pytest.fixture
def h(tmp_path):
    harness = Harness(tmp_path)
    yield harness
    harness.close()


def _tx(number, when, change, *, category=COMMISSION, symbol="", name="Брокерская комиссия"):
    return accounts_pb2.Transaction(id=number, timestamp=stamp(when), change=money(change), symbol=symbol,
                                    transaction_category=category, transaction_name=name)


def _clearing(h, days_ago=0):
    """Клиринг: комиссия сделки с инструментом и дневная брокерская без инструмента, пополнение."""
    when = h.clock() - timedelta(days=days_ago, hours=1)
    h.exchange.transactions += [_tx(f"fee-trade-{days_ago}", when, "-3.79", symbol=NG),
                                _tx(f"fee-day-{days_ago}", when, "-0.90"),
                                _tx(f"deposit-{days_ago}", when, "30000", category=DEPOSIT, name="Пополнение")]


def _rows(path):
    with sqlite3.connect(path) as conn:
        return conn.execute("SELECT fee_id, amount, name FROM account_fees ORDER BY at").fetchall()


def test_port_reads_only_daily_commission(h):
    _clearing(h)
    [fee] = h.port.account_fees(h.clock() - timedelta(days=7))
    assert (fee.fee_id, fee.amount, fee.name) == ("finam:fee-day-0", D("0.90"), "Брокерская комиссия")
    assert fee.at.tzinfo is not None


def test_daily_fee_recorded_once(h, tmp_path):
    store = BrokerStore(tmp_path / "broker.sqlite3")
    source = FinamAccountFees(h.port, store)
    assert isinstance(source, AccountFeeSource)
    _clearing(h)
    assert source.run(h.clock()) == 1                         # первый проход — сразу
    assert source.run(h.clock.advance(60)) == 0               # не чаще раза в 30 минут
    calls = [name for name, _ in h.exchange.calls if name == "Transactions"]
    assert len(calls) == 1
    assert source.run(h.clock.advance(1800)) == 0             # та же операция — без второй строки
    restarted = FinamAccountFees(h.port, BrokerStore(tmp_path / "broker.sqlite3"))
    assert restarted.run(h.clock()) == 0                      # рестарт читает те же 7 дней
    assert _rows(tmp_path / "broker.sqlite3") == [("finam:fee-day-0", "0.90", "Брокерская комиссия")]


def test_week_of_downtime_is_caught_up(h, tmp_path):
    for days in (8, 3, 0):
        _clearing(h, days)
    source = FinamAccountFees(h.port, BrokerStore(tmp_path / "broker.sqlite3"))
    assert source.run(h.clock()) == 2                         # горизонт 7 дней
    total = read_account_fees(tmp_path / "broker.sqlite3", None, h.clock() + timedelta(seconds=1))
    assert (total.amount, total.count) == (D("1.80"), 2)


def test_broker_failure_records_nothing(h, tmp_path, caplog):
    _clearing(h)
    h.fake.failures["Transactions"] = [FakeRpcError(grpc.StatusCode.UNAVAILABLE, f"down for {ACCOUNT_ID}")] * 5
    source = FinamAccountFees(h.port, BrokerStore(tmp_path / "broker.sqlite3"))
    with caplog.at_level(logging.INFO):
        assert source.run(h.clock()) == 0
    assert _rows(tmp_path / "broker.sqlite3") == []
    assert "Дневная комиссия Финама не прочитана" in caplog.text
    assert ACCOUNT_ID not in caplog.text and "fake-finam-jwt" not in caplog.text
    h.fake.failures.clear()
    assert source.run(h.clock.advance(1800)) == 1             # следующая попытка — через 30 минут


def test_session_link_has_account_fees(h, tmp_path):
    from src.broker_contour.finam.session import FinamSession

    session = FinamSession(h.transport, h.symbols, ACCOUNT_ID, orders=True)
    link = session.trading(RobotAccount(ACCOUNT_ID, opened=False, access_level="full_access"), PriceBook())
    assert isinstance(link.account_fees(BrokerStore(tmp_path / "broker.sqlite3")), FinamAccountFees)


def test_tinvest_link_has_no_account_fees():
    from src.broker_contour.port import TradingLink

    assert TradingLink(api=None, margin_limits=None, fills_prefix="tinvest",
                       margin_every=timedelta(minutes=5)).account_fees is None


def test_contour_pass_survives_source_failure(caplog):
    """Проход контура рядом со сверкой: сбой источника — в лог типом, без исключения наружу."""
    from src.broker_contour.process import BrokerContour

    class Broken:
        def run(self, now):
            raise RuntimeError(f"secret {ACCOUNT_ID}")

    calls = []

    class Counting:
        def run(self, now):
            calls.append(now)
            return 0

    contour = BrokerContour.__new__(BrokerContour)
    contour._clock = lambda: "now"
    contour._holder = {"account_fees": Broken()}
    with caplog.at_level(logging.WARNING):
        contour._sync_account_fees()
    assert "Расходы счёта не прочитаны (RuntimeError)" in caplog.text and ACCOUNT_ID not in caplog.text
    contour._holder = {"account_fees": Counting()}
    contour._sync_account_fees()
    contour._holder = {"account_fees": None}
    contour._sync_account_fees()
    assert calls == ["now"]
