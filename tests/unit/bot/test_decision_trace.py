"""«Расчёты и решения» сигнала и сделки, сигналы привязки (add-decision-trace-api)."""

from __future__ import annotations

import json
import re
from decimal import Decimal
from pathlib import Path

import pandas as pd
import pytest

from src.bot import control_views as views
from src.bot.catalog_view import CatalogViewError
from src.bot.decision_trace import _MSK as MSK, parse_signal_id, read_trace, signal_ref, step_kind, step_rule
from src.bot.trades_view import TradesError, trade_ref
from src.logging_setup import register_secrets
from src.strategies.contracts import Decision, SignalType
from src.strategies.evidence import SignalCondition, SignalEvidence, signal_trace, values
from src.trade_journal.storage import Storage
from src.trade_management.audit import CalculationTraceRepository, MeasuredValue, Rounding, TraceLinks, TraceOutcome, \
    calculation_trace
from src.trade_management.actions import OpenTrade
from src.trade_management.models import ProfileSnapshot, TradePlan
from tests.unit.bot.test_catalog_api import _get, view  # noqa: F401 — фикстура
from tests.unit.bot.test_contour_trades_api import BR, _Journal, _at
from tests.unit.bot.test_launch_control import CONTROL_KEY, EXPORT_KEY, _call, _problem
from tests.unit.clusters.test_report import _check

FAKE_SECRET = "fake-token-for-trace-tests-0000"
BINDING = "future-br-macd"
TRADE = "future-br-macd:BRZ6:4h:2026-11-02T16:00:00:BUY"
FILTERED = "future-br-macd:BRZ6:4h:2026-11-03T12:00:00:SELL"
RISK = "future-br-macd:BRZ6:4h:2026-11-03T16:00:00:BUY"
CLUSTER = "future-br-macd:BRZ6:4h:2026-11-04T08:00:00:BUY"
EXPIRING = "future-br-macd:BRZ6:4h:2026-11-04T12:00:00:SELL"
OLD = "future-br-macd:BRZ6:4h:2026-10-20T12:00:00:SELL"
UNKNOWN = "future-br-macd:BRZ6:4h:2026-10-21T12:00:00:BUY"
EVIDENCE = SignalEvidence(
    rule="Покупка: за 5 свечей сработали все три индикатора", window=5,
    conditions=(SignalCondition("macd_signal", "MACD пересёк сигнальную линию", True, "2026-11-02T08:00:00Z",
                                values(sum=(1.0, "signal-sum"))),
                SignalCondition("rsi_signal", "RSI пересёк 50", True, "2026-11-02T12:00:00Z",
                                values(sum=(1.0, "signal-sum")))),
    values=values(price=(64.38, "price"), rsi=(55.0, "index")))


def _decision(signal_id: str) -> Decision:
    side = SignalType(signal_id.rsplit(":", 1)[1])
    # Живой контур пишет в signal_id закрытие бара по UTC; bar_time решения — то же закрытие.
    bar_close = pd.Timestamp(":".join(signal_id.split(":")[-4:-1]))
    return Decision(side, 64.38, bar_time=bar_close, event_id=signal_id,
                    timeframe="4h", strategy_name="macd_rsi_stoch", evidence=EVIDENCE)


def _trace(algorithm, signal_id, *, reason, outcome=TraceOutcome.ACCEPTED, trade_id=None, inputs=None,
           formula="rule", rounding=None):
    return calculation_trace(
        algorithm, inputs=inputs or {"signal": MeasuredValue(signal_id.rsplit(":", 1)[1], "signal")},
        result=MeasuredValue(outcome is TraceOutcome.ACCEPTED, "allowed"), reason=reason, formula=formula,
        links=TraceLinks(assignment_id=BINDING, signal_id=signal_id, trade_id=trade_id), outcome=outcome,
        rounding=rounding)


def _admission(signal_id, reason, *, trade_id=None):
    rejected = reason not in ("admitted", "in-position")
    return _trace("signal.admission", signal_id, reason=reason, trade_id=trade_id,
                  outcome=TraceOutcome.REJECTED if rejected else TraceOutcome.ACCEPTED)


def record_signals(path: Path) -> None:
    """Сигналы ``future-br-macd``: сделка, отсеянный фильтром, риск, кластеры, отказ без трассы, два старых."""
    storage = Storage(path, initial_deposit="100000")
    traces = CalculationTraceRepository(storage)
    if storage.connection.execute("SELECT 1 FROM trades WHERE trade_id=?", (TRADE,)).fetchone() is None:
        journal = _Journal.__new__(_Journal)
        journal.storage, journal._commands = storage, 0
        from src.trade_journal.reducer import ExecutionReducer
        from src.trade_management.manager import TradeManager
        from tests.unit.bot.test_contour_trades_api import _Broker

        from tests.unit.bot.test_contour_trades_api import NAMES

        storage.set_names(NAMES)
        journal.reducer = ExecutionReducer(storage)
        journal.manager = TradeManager(storage, _Broker(), initial_balance=Decimal("100000"))
        plan = TradePlan(TRADE, BINDING, "BRX6", "BUY", TRADE, Decimal("64.38"), Decimal("63.38"), (),
                         ProfileSnapshot("levels_rr", "1", {"buffer": Decimal("1")}), _at(13, day=2), "4h")
        journal.manager.submit_plan(plan, OpenTrade("cmd-trace", TRADE, 0, "entry", 1),
                                    price_step=Decimal("0.01"), step_cost=Decimal("8"))
        journal._fill("cmd-trace", TRADE, 1, "64.38", _at(13, day=2), "entry")
    # Сделка: сигнал → фильтр (тикер в значении и формуле) → план → размер (округление) → итог; управление.
    traces.record(signal_trace(_decision(TRADE), assignment_id=BINDING, signal_id=TRADE))
    traces.record(_trace("filter.basic_levels", TRADE, reason="entry-allowed",
                         inputs={"instrument": MeasuredValue("BRZ6", "instrument-id"),
                                 "trend": MeasuredValue("up", "trend-direction")},
                         formula="BUY blocked on DOWN for BRZ6"))
    traces.record(_trace("profile.levels_rr.plan", TRADE, reason="planned", trade_id=TRADE))
    traces.record(_trace("portfolio.position_sizing", TRADE, reason="risk-and-exposure-within-limits", trade_id=TRADE,
                         rounding=Rounding("floor to contracts", MeasuredValue("1.7", "contracts"),
                                           MeasuredValue("1", "contracts"))))
    traces.record(_admission(TRADE, "admitted", trade_id=TRADE))
    traces.record(_trace("profile.levels_rr.manage", TRADE, reason="no-action", trade_id=TRADE))
    # Отсеял фильтр — в формуле поддельный секрет.
    traces.record(signal_trace(_decision(FILTERED), assignment_id=BINDING, signal_id=FILTERED))
    traces.record(_trace("filter.basic_levels", FILTERED, reason="trend-opposes-entry", outcome=TraceOutcome.REJECTED,
                         formula=f"SELL blocked on UP {FAKE_SECRET}"))
    traces.record(_admission(FILTERED, "filter-rejected"))
    for signal_id, code in ((RISK, "risk-budget"), (CLUSTER, "cluster-climax"), (EXPIRING, "contract-expiring")):
        traces.record(signal_trace(_decision(signal_id), assignment_id=BINDING, signal_id=signal_id))
        traces.record(_admission(signal_id, code))
    # До 2.25.0: только трассы шагов.
    traces.record(_trace("session.intraday", OLD, reason="intraday-session-closed", outcome=TraceOutcome.REJECTED))
    traces.record(_trace("filter.raw", UNKNOWN, reason="filter-allowed"))
    storage.close()


@pytest.fixture
def journal(tmp_path):
    register_secrets([FAKE_SECRET])
    path = tmp_path / "trades.sqlite3"
    record_signals(path)
    return path


def _read(path, what, ref):
    return read_trace(path, base=views.EMULATION, stage="emulation", run=None,
                      strategies=lambda binding: "macd_rsi_stoch", what=what, ref=ref)


def _clean(payload):
    text = json.dumps(payload, ensure_ascii=False)
    assert "BRZ6" not in text and FAKE_SECRET not in text and "sqlite3" not in text
    assert not re.search(r"future-br-macd:BR", text), "внутренний signal_id/trade_id в ответе"
    return text


class TestSignalTrace:
    def test_trade_signal_steps(self, journal):
        payload = _read(journal, "signal", signal_ref(TRADE))
        _check(payload, {"$ref": "#/components/schemas/SignalTrace"})
        assert [step["kind"] for step in payload["steps"]] == ["signal", "filter", "plan", "size"]
        signal = payload["steps"][0]
        assert signal["title"] == "Сигнал стратегии «MACD + RSI + Стохастик»"
        assert signal["rule"] == EVIDENCE.rule
        assert [(item["name"], item["met"], item["at"]) for item in signal["conditions"]] == [
            ("macd_signal", True, "2026-11-02T08:00:00Z"), ("rsi_signal", True, "2026-11-02T12:00:00Z")]
        assert payload["steps"][1]["title"] == "Фильтр «По тренду»" and payload["steps"][1]["rule"]
        assert payload["steps"][3]["rounding"][0]["rounded"]["value"] == "1"
        assert payload["steps"][2]["rounding"] == []
        assert payload["outcome"] == {"code": "trade", "title": "Сделка",
                                      "reason": {"code": "admitted", "text": "вход принят"},
                                      "trade": {"id": trade_ref(TRADE), "state": "open", "result_r": None}}
        assert payload["recorded"] == "full"
        assert payload["signal"]["at"] == "2026-11-02T16:00:00Z" and payload["signal"]["price"] == "64.38"
        assert payload["signal"]["instrument"] == "BR-12.26"
        assert payload["_links"]["trade"]["href"] == f"/api/v1/emulation/trades/{trade_ref(TRADE)}/trace"
        assert payload["_links"]["signals"]["href"] == "/api/v1/catalog/bindings/future-br-macd/signals?stage=emulation"
        text = _clean(payload)
        assert "BR-12.26" in text

    def test_trade_trace_adds_management(self, journal):
        payload = _read(journal, "trade", trade_ref(TRADE))
        _check(payload, {"$ref": "#/components/schemas/SignalTrace"})
        assert [step["kind"] for step in payload["steps"]] == ["signal", "filter", "plan", "size", "management"]
        assert payload["steps"][-1]["title"].startswith("Управление сделкой «")
        assert payload["_links"]["self"]["href"] == f"/api/v1/emulation/trades/{trade_ref(TRADE)}/trace"
        _clean(payload)

    def test_filtered_signal_and_secret(self, journal):
        payload = _read(journal, "signal", signal_ref(FILTERED))
        assert payload["outcome"]["code"] == "filter"
        assert payload["outcome"]["reason"] == {"code": "filter-rejected", "text": "сигнал отклонён фильтром привязки"}
        assert payload["steps"][-1]["status"] == "rejected"
        assert "[скрыто]" in payload["steps"][-1]["formula"][0]["formula"]
        _clean(payload)

    @pytest.mark.parametrize("signal_id, code, reason", [
        (RISK, "risk", "risk-budget"), (CLUSTER, "clusters", "cluster-climax"),
        (EXPIRING, "other", "contract-expiring"), (OLD, "other", "intraday-session-closed"),
        (UNKNOWN, "other", "unknown")])
    def test_fates(self, journal, signal_id, code, reason):
        payload = _read(journal, "signal", signal_ref(signal_id))
        assert (payload["outcome"]["code"], payload["outcome"]["reason"]["code"]) == (code, reason)
        assert payload["recorded"] == ("partial" if signal_id in (OLD, UNKNOWN) else "full")
        if signal_id == OLD:
            assert payload["signal"]["price"] is None and payload["steps"][0]["kind"] == "admission"
            assert payload["outcome"]["reason"]["text"] == "внутридневной вход вне разрешённой торговой сессии"

    def test_unknown_refs_and_missing_journal(self, journal, tmp_path):
        for what, ref in (("signal", "s_0000000000000000"), ("trade", "t_0000000000000000"), ("signal", "bogus")):
            with pytest.raises(TradesError) as caught:
                _read(journal, what, ref)
            assert caught.value.code == "NOT_FOUND"
        with pytest.raises(TradesError) as caught:
            _read(tmp_path / "none.sqlite3", "signal", signal_ref(TRADE))
        assert caught.value.code == "NOT_FOUND"
        broken = tmp_path / "broken.sqlite3"
        broken.write_bytes(b"not a database at all" * 100)
        with pytest.raises(TradesError) as caught:
            _read(broken, "signal", signal_ref(TRADE))
        assert caught.value.code == "JOURNAL_UNAVAILABLE"


def test_parse_signal_id_zone():
    """Контуры пишут закрытие бара в signal_id по UTC, прогон истории — по МСК (найдено на проверке 4.2)."""
    signal_id = "future-br-macd:c8968ffd-db1c-4a35-9f6f-7013a2b7c35a:5m:2026-09-11T16:10:00:SELL"
    key = parse_signal_id(signal_id)
    assert (key.assignment_id, key.timeframe, key.side) == ("future-br-macd", "5m", "SELL")
    assert key.at.isoformat() == "2026-09-11T16:10:00+00:00"
    assert parse_signal_id(signal_id, MSK).at.isoformat() == "2026-09-11T13:10:00+00:00"


def test_old_signal_time_by_journal_zone(journal):
    """Сигнал до 2.25.0 (без трассы стратегии): время из signal_id — UTC у контура, МСК у истории."""
    payload = _read(journal, "signal", signal_ref(OLD))
    assert payload["signal"]["at"] == "2026-10-20T12:00:00Z"
    history = read_trace(journal, base="/api/v1/history/20261101-000000", stage="history", run="20261101-000000",
                         strategies=None, what="signal", ref=signal_ref(OLD))
    assert history["signal"]["at"] == "2026-10-20T09:00:00Z"
    # У нового сигнала время — закрытие свечи из трассы стратегии, не из signal_id.
    assert read_trace(journal, base="/api/v1/history/20261101-000000", stage="history", run="20261101-000000",
                      strategies=None, what="signal", ref=signal_ref(TRADE))["signal"]["at"] == "2026-11-02T16:00:00Z"


def test_every_algorithm_of_the_robot_has_a_rule():
    """У каждого алгоритма трасс сигнала и сделки, который пишет робот, есть правило словами."""
    source = Path(__file__).resolve().parents[3] / "src"
    found = set()
    for path in source.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        found |= set(re.findall(r'calculation_trace\(\s*"([a-z_.-]+)"', text))
    found |= {"filter.raw", "filter.cluster", "session.intraday", "profile.levels_rr.plan", "profile.ma_cloud.manage"}
    # Не про сигнал и не про сделку: бюджет портфеля, клиринг, индикаторы, связь с ядром и защита контура.
    exempt = {"portfolio.current-budget", "clearing.apply_fill", "indicator.atr_wilder", "indicator.ma_cloud",
              "contour.core_link", "contour.guard", "signal.admission"}
    missing = sorted(name for name in found - exempt if step_rule(name) is None)
    assert missing == []
    assert step_kind("strategy.flat_triangle.signal") == "signal"


# --- сигналы привязки ---------------------------------------------------------------
@pytest.fixture
def signals_view(view):  # noqa: F811
    """Справочник теста ``catalog_api``: в журнал эмуляции дописаны сигналы ``future-br-macd``."""
    register_secrets([FAKE_SECRET])
    record_signals(view._trading["emulation"].journal_path())
    return view


def _signals(catalog, **query):
    return _get(catalog, views.CATALOG_BINDINGS + f"/{BINDING}/signals", **query)[0]


def test_binding_signals_on_emulation(signals_view):
    payload = _signals(signals_view, stage="emulation")
    _check(payload, {"$ref": "#/components/schemas/BindingSignals"})
    assert payload["status"] == "ok" and payload["run"] is None
    assert payload["counts"] == {"total": 7, "trade": 1, "filter": 1, "clusters": 1, "risk": 1, "other": 3}
    assert [item["at"] for item in payload["items"]] == sorted((item["at"] for item in payload["items"]), reverse=True)
    first = payload["items"][0]
    assert first["id"] == signal_ref(EXPIRING) and first["outcome"]["code"] == "other"
    assert first["_links"]["trace"]["href"] == f"/api/v1/emulation/signals/{signal_ref(EXPIRING)}"
    assert {item["recorded"] for item in payload["items"]} == {"full", "partial"}
    _clean(payload)


def test_binding_signals_filter_window_and_pages(signals_view):
    only = _signals(signals_view, stage="emulation", outcome="filter")
    assert [item["id"] for item in only["items"]] == [signal_ref(FILTERED)] and only["counts"]["total"] == 7
    page = _signals(signals_view, stage="emulation", limit="2")
    assert len(page["items"]) == 2 and "earlier" in page["_links"]
    earlier = page["_links"]["earlier"]["href"]
    assert "to=2026-11-04T08%3A00%3A00Z" in earlier or "to=2026-11-04T08:00:00Z" in earlier
    window = _signals(signals_view, stage="emulation", **{"from": "2026-11-01T00:00:00Z"})
    assert window["counts"]["total"] == 5
    empty = _signals(signals_view, stage="emulation", **{"from": "2026-12-01T00:00:00Z"})
    assert (empty["status"], empty["reason"]["code"]) == ("empty", "NO_SIGNALS_IN_PERIOD")


def test_binding_signals_empty_stages(signals_view):
    sandbox = _signals(signals_view, stage="sandbox")
    assert (sandbox["status"], sandbox["reason"]["code"]) == ("empty", "NO_JOURNAL")
    history = _signals(signals_view)
    assert (history["stage"], history["status"], history["reason"]["code"]) == ("history", "empty", "NO_RUNS")
    _check(history, {"$ref": "#/components/schemas/BindingSignals"})
    ng = _get(signals_view, views.CATALOG_BINDINGS + "/future-si-levels/signals", stage="emulation")[0]
    assert ng["reason"]["code"] == "NOT_IN_CONTOUR"


@pytest.mark.parametrize("query, code", [
    ({"stage": "mars"}, "INVALID_REQUEST"), ({"stage": "emulation", "run": "20261123-090711"}, "INVALID_REQUEST"),
    ({"limit": "0"}, "INVALID_REQUEST"), ({"limit": "501"}, "INVALID_REQUEST"), ({"outcome": "maybe"}, "INVALID_REQUEST"),
    ({"bogus": "1"}, "INVALID_REQUEST"), ({"run": "20991231-000000"}, "NOT_FOUND")])
def test_binding_signals_bad_query(signals_view, query, code):
    with pytest.raises(CatalogViewError) as caught:
        _signals(signals_view, **query)
    assert caught.value.code == code


def test_binding_links_to_signals(signals_view):
    card, _ = _get(signals_view, views.CATALOG_BINDINGS + f"/{BINDING}")
    assert card["_links"]["signals"]["href"] == f"/api/v1/catalog/bindings/{BINDING}/signals"
    with pytest.raises(CatalogViewError) as caught:
        _get(signals_view, views.CATALOG_BINDINGS + "/no-such/signals")
    assert caught.value.code == "NOT_FOUND"


def test_http(signals_view, tmp_path):
    from src.bot.launch_control import LaunchControl
    from src.data.export_api import MarketDataExportServer
    from src.data.market_store import MarketDataStore

    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), EXPORT_KEY, port=0,
                                 control=LaunchControl(reply_timeout=2), control_token=CONTROL_KEY)
    srv.catalog = signals_view
    srv.trading = {views.EMULATION: signals_view._trading["emulation"]}
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    try:
        status, payload, _ = _call(srv, "GET", views.CATALOG_BINDINGS + f"/{BINDING}/signals?stage=emulation",
                                   CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/BindingSignals"})
        status, trace, _ = _call(srv, "GET", payload["items"][-1]["_links"]["trace"]["href"], CONTROL_KEY)
        assert status == 200
        _check(trace, {"$ref": "#/components/schemas/SignalTrace"})
        status, trades, _ = _call(srv, "GET", views.EMULATION + "/trades", CONTROL_KEY)
        assert status == 200
        status, positions, _ = _call(srv, "GET", views.EMULATION + "/positions", CONTROL_KEY)
        hrefs = [item["_links"]["trace"]["href"] for item in positions["items"]]
        assert f"/api/v1/emulation/trades/{trade_ref(TRADE)}/trace" in hrefs
        for href in hrefs:
            status, trace, _ = _call(srv, "GET", href, CONTROL_KEY)
            assert status == 200, href
            _check(trace, {"$ref": "#/components/schemas/SignalTrace"})
            _clean(trace)
        status, problem, headers = _call(srv, "GET", views.EMULATION + "/signals/s_0000000000000000", CONTROL_KEY)
        _problem(status, problem, headers, "NOT_FOUND")
        status, problem, headers = _call(srv, "GET", views.CATALOG_BINDINGS + f"/{BINDING}/signals?stage=mars",
                                         CONTROL_KEY)
        _problem(status, problem, headers, "INVALID_REQUEST")
        assert _call(srv, "GET", views.EMULATION + f"/signals/{signal_ref(TRADE)}", EXPORT_KEY)[0] == 401
    finally:
        srv.close()


def test_openapi_operations():
    from tests.unit.clusters.test_report import SPEC

    assert SPEC["info"]["version"] == "2.28.0"   # 2.25.0 — add-decision-trace-api, 2.26.0 — add-history-series, 2.27.0 — add-launch-guard, 2.28.0 — add-cluster-reversal-strategy
    operations = {operation["operationId"] for item in SPEC["paths"].values() for operation in item.values()
                  if isinstance(operation, dict) and "operationId" in operation}
    assert {"getBindingSignals", "getHistorySignalTrace", "getHistoryTradeTrace", "getEmulationSignalTrace",
            "getFinamTradeTrace"} <= operations


def test_old_trade_card_signal_id_resolves(view):  # noqa: F811
    """Сделка журнала без трасс (до 2.25.0): расчёты пусты, судьба — сделка."""
    path = view._trading["emulation"].journal_path()
    payload = _read(path, "trade", trade_ref(BR))
    assert payload["outcome"]["code"] == "trade" and payload["recorded"] == "partial"
    _check(payload, {"$ref": "#/components/schemas/SignalTrace"})


def test_history_run_traces(tmp_path):
    """Расчёты сигнала и сделки прогона истории: ``…/history/{run}/signals/{s}``, ``…/trades/{t}/trace``."""
    from src.assembly.history_runs import run_dir
    from tests.unit.bot.test_run_binding_stats import NG_BINDING, _finish
    from tests.unit.bot.test_run_binding_stats import server as history_server

    fixture = history_server.__wrapped__(tmp_path)
    srv, _, queue = next(fixture)
    try:
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        record_signals(run_dir(queue._data_dir, run_id) / "trades.sqlite3")
        base = f"/api/v1/history/{run_id}"
        status, payload, _ = _call(srv, "GET", f"{base}/signals/{signal_ref(TRADE)}", CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/SignalTrace"})
        assert payload["_links"]["signals"]["href"].endswith(f"signals?stage=history&run={run_id}")
        status, payload, _ = _call(srv, "GET", f"{base}/trades/{trade_ref(TRADE)}/trace", CONTROL_KEY)
        assert status == 200 and payload["steps"][-1]["kind"] == "management"
        status, problem, headers = _call(srv, "GET", f"{base}/signals/s_0000000000000000", CONTROL_KEY)
        _problem(status, problem, headers, "NOT_FOUND")
        status, problem, headers = _call(srv, "GET", "/api/v1/history/20991231-000000/signals/s_0", CONTROL_KEY)
        _problem(status, problem, headers, "NOT_FOUND")
    finally:
        fixture.close()
