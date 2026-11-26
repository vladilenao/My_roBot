"""Сравнение «Счёта Финам» (add-finam-compare): четыре стороны, деньги брокеров на лот, расход счёта, эталон «Счёта»."""

from __future__ import annotations

import json
from pathlib import Path

from tests.unit.bot.test_contour_comparison import BR, NG, SI, Triple, _at, _signal

GOLDEN = Path(__file__).with_name("account_comparison_golden.json")


def _golden_scenario(tmp_path: Path) -> dict:
    """Журналы «Счёта», песочницы и эмуляции: пары во всех, отказ, сделка только в одном, открытая сторона."""
    triple = Triple(tmp_path)
    one = _signal(SI, "SIZ6", 7)
    triple["emulation"].open(one, SI, "SIZ6", "BUY", 2, "92410", _at(7, 15))
    triple["sandbox"].open(one, SI, "SIZ6", "BUY", 1, "92411", _at(7, 15, 10))
    triple["account"].open(one, SI, "SIZ6", "BUY", 1, "92413", _at(7, 15, 20))
    triple["emulation"].stop(one, 2, "92300", _at(9, 0))
    triple["sandbox"].stop(one, 1, "92302", _at(8, 59, 30))
    triple["account"].stop(one, 1, "92301", _at(8, 59, 40))
    two = _signal(NG, "NGX6", 8, side="SELL", tf="15m")
    triple["emulation"].open(two, NG, "NGX6", "SELL", 1, "3.555", _at(8, 1), step="0.001", cost="1")
    triple["account"].open(two, NG, "NGX6", "SELL", 1, "3.554", _at(8, 2), step="0.001", cost="1")
    triple["account"].close(two, 1, "3.540", _at(10, 0), "raw-opposite-signal")
    triple.reject_signal("sandbox", two, "contour-stopping")
    three = _signal(BR, "BRZ6", 9, tf="4h")
    triple["sandbox"].open(three, BR, "BRZ6", "BUY", 1, "64.38", _at(9, 5), step="0.01", cost="8")
    triple.reject_signal("account", three, "risk-budget")
    triple.members = {SI, NG, BR}
    return triple.account_report({"period": ["day"]})


def test_account_comparison_matches_golden(tmp_path):
    """Отчёт «Счёта» после add-finam-compare тот же, что до него (эталон снят на коде Ф3)."""
    assert _golden_scenario(tmp_path) == json.loads(GOLDEN.read_text(encoding="utf-8"))


# --- «Счёт Финам» против «Счёта», песочницы и эмуляции ----------------------------------------

from datetime import datetime, timezone  # noqa: E402
from decimal import Decimal  # noqa: E402

from src.bot import control_views as views  # noqa: E402
from src.bot.comparison_view import AccountComparison  # noqa: E402
from src.bot.trades_view import ContourTrades  # noqa: E402
from src.broker import ExecutionEvent, ExecutionStatus  # noqa: E402
from src.broker.port import FeeSource  # noqa: E402
from src.broker_contour.port import AccountFee  # noqa: E402
from src.broker_contour.store import BrokerStore  # noqa: E402
from src.trade_management.actions import OpenTrade  # noqa: E402
from src.trade_management.models import ProfileSnapshot, TradePlan  # noqa: E402
from tests.unit.bot.test_contour_comparison import NOW  # noqa: E402
from tests.unit.bot.test_contour_trades_api import CATALOG, _Journal  # noqa: E402
from tests.unit.clusters.test_report import _check  # noqa: E402

D = Decimal
BR_STEP, BR_COST = "0.01", "7.65"


class _Live(_Journal):
    """Журнал контура на брокере: исполнения с опорной ценой — журнал считает проскальзывание."""

    def enter(self, trade_id, assignment, ticker, side, lots, price, when, *, ref=None, fee="1.00",
              source=FeeSource.BROKER, step=BR_STEP, cost=BR_COST):
        stop = D(price) * (D("1.1") if side == "SELL" else D("0.9"))
        plan = TradePlan(trade_id, assignment, ticker, side, f"signal-{trade_id}", D(price), stop, (),
                         ProfileSnapshot("levels_rr", "1", {"buffer": D("1")}), when, "1m")
        command = self._command()
        self.manager.submit_plan(plan, OpenTrade(command, trade_id, 0, "entry", lots),
                                 price_step=D(step), step_cost=D(cost))
        self._ref(command, trade_id, lots, price, when, "limit-fill", ref or price, "signal", side, fee, source)

    def stopped(self, trade_id, lots, price, when, *, ref, exit_side, fee="1.00", source=FeeSource.BROKER):
        self._ref(f"{trade_id}:pv:stop:{when:%H%M}", trade_id, lots, price, when, "protective", ref, "stop",
                  exit_side, fee, source)

    def _ref(self, command, trade_id, lots, price, when, reason, ref, kind, side, fee, source):
        self.reducer.apply(ExecutionEvent(
            execution_id=f"exec-{command}", order_id=None, command_id=command, trade_id=trade_id,
            status=ExecutionStatus.FILL, filled_quantity=lots, price=D(price), fee=D(fee), timestamp=when,
            reason=reason, fee_source=source, reference_price=D(ref), reference_kind=kind, order_side=side,
            slippage_source="broker"))


class Quad:
    """Журналы «Счёта Финам», «Счёта», песочницы и эмуляции; ``broker.sqlite3`` Финама — расходы счёта."""

    def __init__(self, tmp_path):
        self.paths = {}
        self.journals = {}
        for name in ("finam", "account", "sandbox", "emulation"):
            (tmp_path / name).mkdir()
            self.paths[name] = tmp_path / name / "trades.sqlite3"
            self.journals[name] = _Live(self.paths[name])
        self.broker_db = tmp_path / "finam" / "broker.sqlite3"
        self.store = BrokerStore(self.broker_db)
        self.members = {BR, SI}

    def __getitem__(self, name):
        return self.journals[name]

    def trades(self, name):
        broker = {"broker_db": lambda: self.broker_db, "account_fees": True} if name == "finam" else {}
        return ContourTrades(base=f"/api/v1/{name}", journal=lambda: self.paths[name], catalog=CATALOG,
                             clock=lambda: NOW, **broker)

    def report(self, query=None):
        for name, journal in self.journals.items():
            if self.paths[name].exists():
                journal.storage.connection.commit()
        finam = self.trades("finam")
        comparison = AccountComparison(
            account=finam, sandbox=self.trades("sandbox"), emulation=self.trades("emulation"),
            members=lambda: set(self.members), catalog=CATALOG, clock=lambda: NOW, own="finam", base=views.FINAM,
            peers={"account": self.trades("account")}, brokers="account", account_fees=finam.account_fees)
        return comparison.report(query or {})


def _finam_schema(payload):
    _check(payload, {"$ref": "#/components/schemas/FinamComparison"})


def _br_short(quad, *, finam_exit="95.14", account_exit="95.15", finam_source=FeeSource.BROKER):
    signal = _signal(BR, "BRZ6", 9, side="SELL", tf="4h")
    for name in ("finam", "account", "sandbox", "emulation"):
        quad[name].enter(signal, BR, "BRZ6", "SELL", 1, "94.80", _at(9, 5),
                         source=finam_source if name == "finam" else FeeSource.BROKER,
                         fee="15.20" if name == "finam" else "39.02")
    quad["finam"].stopped(signal, 1, finam_exit, _at(9, 19), ref="95.15", exit_side="BUY",
                          fee="15.20", source=finam_source)
    quad["account"].stopped(signal, 1, account_exit, _at(9, 19, 30), ref="95.15", exit_side="BUY", fee="39.02")
    quad["sandbox"].stopped(signal, 1, "95.15", _at(9, 19, 20), ref="95.15", exit_side="BUY", fee="39.02")
    quad["emulation"].stopped(signal, 1, "95.15", _at(9, 20), ref="95.15", exit_side="BUY", fee="39.02")
    return signal


def test_one_signal_on_two_brokers(tmp_path):
    quad = Quad(tmp_path)
    _br_short(quad)
    report = quad.report()
    _finam_schema(report)
    [item] = report["items"]
    assert all(item[name] for name in ("finam", "account", "sandbox", "emulation")) and item["missing"] == {}
    pair = item["finam_vs_account"]
    assert {d["code"]: d["value"] for d in pair["diffs"]} == {"exit_price": "-1"}
    money = pair["brokers"]
    assert money["fees_final"] is True
    assert money["exit_slippage"] == {"finam": "-7.65", "account": "0.00", "diff": "-7.65"}
    assert money["entry_slippage"] == {"finam": "0.00", "account": "0.00", "diff": "0.00"}
    assert money["fees"] == {"finam": "30.40", "account": "78.04", "diff": "-47.64"}
    assert D(money["net"]["diff"]) == D("47.64") + D("7.65")       # дешевле комиссия и выход на шаг лучше
    assert "brokers" not in item["finam_vs_sandbox"] and "brokers" not in item["finam_vs_emulation"]
    summary = report["summary"]
    assert summary["trades"] == {"finam": 1, "account": 1, "sandbox": 1, "emulation": 1}
    assert summary["finam_vs_account"]["pairs"] == 1 and summary["finam_vs_emulation"]["pairs"] == 1
    assert summary["brokers"]["pairs"] == 1 and summary["brokers"]["fees_estimated"] == 0
    assert summary["brokers"]["exit_slippage"]["diff"] == "-7.65"
    assert report["_links"]["self"]["href"] == "/api/v1/finam/comparison"


def test_finam_fee_estimate_before_clearing(tmp_path):
    quad = Quad(tmp_path)
    _br_short(quad, finam_source=FeeSource.CONFIGURED)
    report = quad.report()
    [item] = report["items"]
    assert item["finam_vs_account"]["brokers"]["fees_final"] is False
    assert report["summary"]["brokers"]["fees_estimated"] == 1


def test_account_without_binding_is_not_seen(tmp_path):
    quad = Quad(tmp_path)
    signal = _signal(SI, "SIZ6", 7)
    quad["finam"].enter(signal, SI, "SIZ6", "BUY", 1, "92413", _at(7, 15), step="1", cost="1")
    quad["sandbox"].enter(signal, SI, "SIZ6", "BUY", 1, "92411", _at(7, 15), step="1", cost="1")
    report = quad.report()
    _finam_schema(report)
    [item] = report["items"]
    assert item["account"] is None and item["finam_vs_account"] is None
    assert item["missing"]["account"]["code"] == "not-seen"
    assert item["missing"]["emulation"]["code"] == "not-seen"
    assert {d["code"]: d["value"] for d in item["finam_vs_sandbox"]["diffs"]} == {"entry_price": "2"}
    assert report["summary"]["brokers"]["pairs"] == 0


def test_daily_account_fee_line(tmp_path):
    quad = Quad(tmp_path)
    _br_short(quad)
    quad.store.record_account_fees([AccountFee("finam:tx-1", datetime(2026, 11, 8, 20, 59, 59, tzinfo=timezone.utc),
                                               D("0.90"), "Брокерская комиссия"),
                                    AccountFee("finam:tx-0", datetime(2026, 11, 1, 20, 59, 59, tzinfo=timezone.utc),
                                               D("0.90"), "Брокерская комиссия")])
    day = quad.report({"period": ["day"]})["summary"]["account_fees"]
    assert (day["amount"], day["count"], day["last_at"]) == ("0.90", 1, "2026-11-08T20:59:59Z")
    assert quad.report({"period": ["all"]})["summary"]["account_fees"]["amount"] == "1.80"


def test_no_finam_journal_is_empty(tmp_path):
    quad = Quad(tmp_path)
    quad.journals["finam"].storage.close()
    quad.paths["finam"].unlink()
    report = quad.report({"period": ["week"]})
    assert report["items"] == []
    assert report["summary"]["trades"] == {"finam": 0, "account": 0, "sandbox": 0, "emulation": 0}
    assert report["summary"]["brokers"]["pairs"] == 0


# --- итоги контура: расход счёта ----------------------------------------------------------------

def test_performance_has_account_fees_only_at_finam(tmp_path):
    quad = Quad(tmp_path)
    _br_short(quad)
    for journal in quad.journals.values():
        journal.storage.connection.commit()
    quad.store.record_account_fees([AccountFee("finam:tx-1", datetime(2026, 11, 8, 20, 59, 59, tzinfo=timezone.utc),
                                               D("0.90"), "Брокерская комиссия")])
    finam = quad.trades("finam").performance({"period": ["day"]})
    net = D(finam["realized"]["net"])
    assert finam["account_fees"] == {"amount": "0.90", "count": 1, "last_at": "2026-11-08T20:59:59Z",
                                     "source": "broker"}
    assert D(finam["net_after_account_fees"]) == net - D("0.90")
    _check(finam, {"$ref": "#/components/schemas/Performance"})
    account = quad.trades("account").performance({"period": ["day"]})
    assert "account_fees" not in account and "net_after_account_fees" not in account


def test_performance_without_broker_db(tmp_path):
    quad = Quad(tmp_path)
    quad.broker_db.unlink()
    finam = quad.trades("finam").performance({"period": ["day"]})
    assert finam["account_fees"]["amount"] == "0.00" and finam["account_fees"]["count"] == 0


# --- сборка и маршрут ---------------------------------------------------------------------------

import pytest  # noqa: E402

from src.assembly.core_state import CoreStateStore  # noqa: E402
from src.bot.launch_control import LaunchControl  # noqa: E402
from src.data.export_api import MarketDataExportServer  # noqa: E402
from tests.unit.bot.test_contour_trades_api import _Store  # noqa: E402
from tests.unit.bot.test_launch_control import CONTROL_KEY, EXPORT_KEY, _call, _problem  # noqa: E402


def _trading(quad):
    return {f"/api/v1/{name}": quad.trades(name) for name in ("emulation", "sandbox", "account", "finam")}


@pytest.mark.parametrize("finam_orders, account_orders", [(True, True), (True, False), (False, True)])
def test_comparisons_assembled_by_descriptions(tmp_path, monkeypatch, finam_orders, account_orders):
    import run
    import src.config as config

    quad = Quad(tmp_path)
    monkeypatch.setattr(config, "CONTOUR_ACCOUNT_ORDERS", account_orders)
    monkeypatch.setattr(config, "contour_setting",
                        lambda contour, key, default=None: {"finam": finam_orders, "account": account_orders}[contour]
                        if key == "orders" else default)
    found = run._live_comparisons(_trading(quad), CoreStateStore(tmp_path / "core.sqlite3"))
    expected = {path for path, on in (("/api/v1/account/comparison", account_orders),
                                      ("/api/v1/finam/comparison", finam_orders)) if on}
    assert set(found) == expected
    if finam_orders:
        finam = found["/api/v1/finam/comparison"]
        assert finam.sides == ("finam", "account", "sandbox", "emulation")
    if account_orders:
        assert found["/api/v1/account/comparison"].sides == ("account", "sandbox", "emulation")


def test_finam_trades_get_account_fees_by_description(tmp_path):
    import run

    assert run._has_account_fees("finam") and not run._has_account_fees("account")
    assert not run._has_account_fees("sandbox")


class TestFinamHttp:
    @pytest.fixture
    def server(self, tmp_path):
        quad = Quad(tmp_path)
        _br_short(quad)
        for journal in quad.journals.values():
            journal.storage.connection.commit()
        srv = MarketDataExportServer(_Store(), EXPORT_KEY, port=0, control=LaunchControl(reply_timeout=2),
                                     control_token=CONTROL_KEY)
        finam = quad.trades("finam")
        srv.comparisons["/api/v1/finam/comparison"] = AccountComparison(
            account=finam, sandbox=quad.trades("sandbox"), emulation=quad.trades("emulation"),
            members=lambda: {BR}, catalog=CATALOG, clock=lambda: NOW, own="finam", base=views.FINAM,
            peers={"account": quad.trades("account")}, brokers="account", account_fees=finam.account_fees)
        try:
            srv.start()
        except PermissionError:
            pytest.skip("Песочница не разрешает открыть loopback-сокет")
        yield srv
        srv.close()

    def test_route_matches_schema(self, server):
        status, payload, _ = _call(server, "GET", "/api/v1/finam/comparison?period=week", CONTROL_KEY)
        assert status == 200, payload
        _finam_schema(payload)
        assert payload["_links"]["self"]["href"] == "/api/v1/finam/comparison?period=week"

    def test_bad_request_is_problem(self, server):
        _problem(400, *_call(server, "GET", "/api/v1/finam/comparison?limit=0", CONTROL_KEY)[1:], "INVALID_REQUEST")

    def test_account_comparison_absent_is_404(self, server):
        assert server.account_comparison is None
        status = _call(server, "GET", "/api/v1/account/comparison", CONTROL_KEY)[0]
        assert status == 404
