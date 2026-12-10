"""Оценка комиссии Финама по прошлым комиссиям инструмента (fix-finam-fee-estimate).

Цены и комиссии — сделки «Счёта Финам» 26.11–01.12.2026.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, Decimal
from types import SimpleNamespace

import pytest

from src.broker.port import ExecutionEvent, ExecutionStatus, FeeAdjustment, FeeSource
from src.broker_contour.finam.fee_estimate import FinamFeeEstimate
from src.broker_contour.finam.session import FinamSession
from src.broker_contour.port import RobotAccount, TradingLink
from src.broker_contour.prices import PriceBook
from src.instruments import Instrument
from src.portfolio.models import ContractMeta
from src.strategies.contracts import Assignment, Decision, SignalType
from src.trade_journal.reducer import ExecutionReducer
from src.trade_journal.storage import Storage
from src.trade_management import pipeline
from src.trade_management.actions import CloseTrade, OpenTrade
from src.trade_management.audit import MeasuredValue, calculation_trace
from src.trade_management.manager import TradeManager
from src.trade_management.models import CostSnapshot, ProfileSnapshot, TradePlan
from tests.unit.broker_contour.finam.fakes import ACCOUNT_ID
from tests.unit.broker_contour.finam.test_finam_orders import h  # noqa: F401 — фикстура биржи

D = Decimal
UTC = timezone.utc
NOW = datetime(2026, 11, 30, 5, 0, tzinfo=UTC)
SI = Instrument("Si-12.26", "SiZ6", "future", "Si-12.26")
SI_NEXT = Instrument("Si-3.27", "SiH7", "future", "Si-3.27")
BR = Instrument("BR-12.26", "BRZ6", "future", "BR-12.26")
NG = Instrument("NG-12.26", "NGZ6", "future", "NG-12.26")


class _Broker:
    def submit(self, action, now):  # pragma: no cover — доставка здесь не нужна
        raise AssertionError


class Journal:
    """Журнал контура штатными редьюсером и поправкой комиссии после клиринга."""

    def __init__(self, path):
        self.storage = Storage(path, initial_deposit="30000")
        self.reducer = ExecutionReducer(self.storage)
        self.manager = TradeManager(self.storage, _Broker(), initial_balance=D("30000"))
        self.count = 0

    def entry(self, ticker, lots, price, when, *, step, cost, broker_fee=None, prefix="finam"):
        self.count += 1
        trade_id, command = f"trade-{self.count}", f"cmd-{self.count}"
        plan = TradePlan(trade_id, f"binding-{self.count}", ticker, "BUY", f"signal-{self.count}", D(price), D(price) * D("0.9"),
                         (), ProfileSnapshot("levels_rr", "1", {"buffer": D("1")}), when, "5m")
        self.manager.submit_plan(plan, OpenTrade(command, trade_id, 0, "entry", lots),
                                 price_step=D(step), step_cost=D(cost))
        execution = f"{prefix}:{self.count}"
        self.reducer.apply(ExecutionEvent(
            execution_id=execution, order_id=None, command_id=command, trade_id=trade_id,
            status=ExecutionStatus.FILL, filled_quantity=lots, price=D(price), fee=D("24.88"),
            timestamp=when, reason="entry", fee_source=FeeSource.CONFIGURED))
        if broker_fee is not None:
            self.reducer.apply_fee_adjustment(FeeAdjustment(f"finamfee:{self.count}", execution, D(broker_fee),
                                                            when + timedelta(hours=12)))
        revision = self.storage.connection.execute(
            "SELECT state_revision FROM trades WHERE trade_id=?", (trade_id,)).fetchone()[0]
        self.manager.submit_action(CloseTrade(f"{command}:close", trade_id, revision, "raw-opposite-signal"))
        self.reducer.apply(ExecutionEvent(
            execution_id=f"{execution}:close", order_id=None, command_id=f"{command}:close", trade_id=trade_id,
            status=ExecutionStatus.FILL, filled_quantity=lots, price=D(price), fee=D("24.88"),
            timestamp=when, reason="raw-opposite-signal", fee_source=FeeSource.CONFIGURED))

    def si(self, price="82745", fee="7.62", when=NOW - timedelta(days=3), lots=2):
        self.entry("SiZ6", lots, price, when, step="1", cost="1", broker_fee=fee)

    def br(self):
        self.entry("BRZ6", 1, "94.8", NOW - timedelta(days=4), step="0.01", cost="8.2313", broker_fee="10.16")

    def rate(self, instrument, now=NOW):
        return FinamFeeEstimate(lambda: self.storage.connection)(instrument, now)


@pytest.fixture
def journal(tmp_path):
    item = Journal(tmp_path / "trades.sqlite3")
    yield item
    item.storage.close()


def test_rate_of_own_instrument(journal):
    journal.si()
    journal.br()
    si, br = journal.rate(SI), journal.rate(BR)
    assert (round(si.pct, 5), round(br.pct, 5)) == (D("0.00460"), D("0.01302"))
    assert si.source == br.source == "broker-history"
    assert datetime.fromisoformat(si.at) == NOW - timedelta(days=3)
    assert journal.rate(NG) is None


@pytest.mark.parametrize("price,fee,step,cost", [("82745", "3.81", "1", "1"), ("94.8", "10.16", "0.01", "8.2313")])
def test_same_price_gives_back_the_same_fee(journal, price, fee, step, cost):
    """Округление оценки вверх не добавляет лишнюю копейку к той же комиссии."""
    journal.entry("SiZ6", 1, price, NOW - timedelta(days=1), step=step, cost=cost, broker_fee=fee)
    value = D(price) * D(cost) / D(step) * journal.rate(SI).pct / 100
    assert value.quantize(D("0.01"), rounding=ROUND_CEILING) == D(fee)


def test_latest_confirmed_execution_wins(journal):
    journal.si()
    journal.si("83246", "7.66", NOW - timedelta(days=1))
    journal.si("83300", None, NOW - timedelta(hours=1))              # ждёт клиринга — оценка не источник
    assert datetime.fromisoformat(journal.rate(SI).at) == NOW - timedelta(days=1)


def test_zero_and_old_fees_are_not_a_source(journal):
    journal.si(when=NOW - timedelta(days=30, seconds=1))
    journal.si(fee="0", when=NOW - timedelta(days=1))
    assert journal.rate(SI) is None
    assert journal.rate(SI, NOW - timedelta(seconds=1)) is not None   # ровно 30 дней — ещё годится


def test_next_contract_takes_the_family_rate(journal):
    journal.si()
    assert journal.rate(SI_NEXT).pct == journal.rate(SI).pct


def test_share_needs_the_same_ticker(journal):
    journal.entry("SBER", 10, "300", NOW - timedelta(days=1), step="0.01", cost="0.01", broker_fee="1.20")
    assert journal.rate(Instrument("Сбер", "SBER", "share", "Сбер")).pct == D("0.04")
    assert journal.rate(Instrument("Газпром", "GAZP", "share", "Газпром")) is None


def test_other_execution_numbers_are_ignored(journal):
    journal.entry("SiZ6", 2, "82745", NOW - timedelta(days=1), step="1", cost="1", broker_fee="41.00", prefix="other")
    assert journal.rate(SI) is None


def test_journal_failure_falls_back_with_type_only(caplog):
    def broken():
        raise sqlite3.OperationalError("secret path")

    with caplog.at_level(logging.WARNING):
        assert FinamFeeEstimate(broken)(SI, NOW) is None
    assert "OperationalError" in caplog.text and "secret path" not in caplog.text


# --- допуск ------------------------------------------------------------------------------

class _Profile:
    """Вход Si по 82 579 со стопом 30 пунктов; комиссия плана — из рыночного вида."""

    def plan_with_trace(self, context):
        plan = TradePlan(context.trade_id, context.assignment_id, context.instrument_id, "SELL", "signal", D("82579"),
                         D("82609"), (), ProfileSnapshot("ma_cloud", "1", {}), NOW, algorithm_version="economics-v2",
                         cost_snapshot=CostSnapshot.from_market(context.market), entry_order_type="limit")
        self.plan = plan
        return plan, calculation_trace("test.plan", inputs={"entry": MeasuredValue(1, "price")},
                                       result=MeasuredValue("plan", "plan"), reason="planned", formula="test")


def _admit(journal, monkeypatch, rate):
    profile = _Profile()
    monkeypatch.setitem(pipeline.PROFILE_CLASSES, "ma_cloud", lambda: profile)
    meta = ContractMeta("SiZ6", 1, 1, 1000, 1000)
    manager = TradeManager(journal.storage, SimpleNamespace(contract_for=lambda _: meta), initial_balance=D("30000"),
                           commission_pct="0.015", slippage="1", portfolio_pct=3, commission_rate=rate,
                           clock=lambda: NOW)
    binding = Assignment(id="future-si-ma-raw", strategy="ma_cloud", management="ma_cloud", filter_profile="raw",
                         timeframe="5m")
    admission = manager._plan_entry(binding, Decision(SignalType.SELL, 82579, event_id="signal"), SI, None, None, meta, "5m")
    traces = [item for item in journal.storage.connection.execute(
        "SELECT reason, input_json FROM calculations WHERE algorithm='portfolio.commission-estimate'")]
    return profile.plan, [item.code for item in admission.rejections], traces


def test_history_rate_admits_tight_stop(journal, monkeypatch):
    journal.si()
    plan, rejections, [trace] = _admit(journal, monkeypatch, FinamFeeEstimate(lambda: journal.storage.connection))
    assert plan.cost_snapshot.commission == D("3.81") and rejections == []
    assert trace[0] == "broker-history" and "2026-11-27" in trace[1]


def test_without_history_commission_pct_stays(journal, monkeypatch):
    plan, rejections, [trace] = _admit(journal, monkeypatch, FinamFeeEstimate(lambda: journal.storage.connection))
    assert plan.cost_snapshot.commission == D("12.39") and rejections == ["risk-cost-ratio"]
    assert trace[0] == "commission_pct"


def test_contours_without_rate_have_no_extra_trace(journal, monkeypatch):
    journal.si()
    plan, _, traces = _admit(journal, monkeypatch, None)
    assert plan.cost_snapshot.commission == D("12.39") and traces == []


# --- сборка ------------------------------------------------------------------------------

def test_only_finam_link_has_commission_rate(h, journal):  # noqa: F811
    session = FinamSession(h.transport, h.symbols, ACCOUNT_ID, orders=True)
    link = session.trading(RobotAccount(ACCOUNT_ID, opened=False, access_level="full_access"), PriceBook())
    journal.si()
    assert link.commission_rate(lambda: journal.storage.connection)(SI, NOW).source == "broker-history"
    assert TradingLink(api=None, margin_limits=None, fills_prefix="tinvest",
                       margin_every=timedelta(minutes=5)).commission_rate is None
