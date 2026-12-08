"""Статистика завершённого прогона истории по связкам (add-run-binding-stats): журнал, HistoryRuns, API."""

import json
import sqlite3

import pytest

from src.assembly.history_runs import RUN_PREFIX, run_dir
from src.bot.trades_view import TradesError, read_outcomes, trade_ref
from tests.unit.bot.test_contour_trades_api import BR, NG, OLD, SI, SI_SHORT, TICKERS, _build, _trading
from tests.unit.bot.test_launch_control import CONTROL_KEY, EXPORT_KEY, HISTORY, _call, _controlled, _problem
from tests.unit.clusters.test_report import _check

NG_BINDING = {"id": "future-ng-macd", "instrument": "NG", "strategy": "macd", "timeframe": "1h",
              "filter": "triple_screen", "management": "levels_rr"}


@pytest.fixture
def server(tmp_path):
    """Сервер с очередью прогонов истории, как ``server`` в ``test_launch_control``."""
    from src.assembly.history_runs import HistoryRuns
    from src.data.export_api import MarketDataExportServer
    from src.history.report import MarketDataSync
    from tests.unit.assembly.test_history_runs import FUTURES, SHARES, FakeProcess

    FakeProcess.started = []
    control, store = _controlled(tmp_path)
    queue = HistoryRuns(store, tmp_path, max_runs=1, version="7.1.0", heartbeat_timeout=30,
                        share_strategies=SHARES, future_strategies=FUTURES, provider_factory=object,
                        prepare=lambda provider: (MarketDataSync(), None, "импорт не подтверждён"),
                        process_factory=FakeProcess, say=lambda line: None)
    control.history = queue
    srv = MarketDataExportServer(None, EXPORT_KEY, port=0, control=control, control_token=CONTROL_KEY)
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    yield srv, control, queue
    srv.close()


@pytest.fixture
def journal_path(tmp_path):
    path = tmp_path / "journal" / "trades.sqlite3"
    path.parent.mkdir()
    _build(path)
    return path


class TestReadOutcomes:
    def test_matches_contour_trades(self, journal_path):
        """R, вид и подпись выхода, деньги — те же, что у ``…/trades`` контура."""
        outcomes = read_outcomes(journal_path)
        cards = {item["id"]: item for item in _trading(journal_path).trades({})[0]["items"]}
        flat = [item for items in outcomes.closed.values() for item in items]
        assert {item.ref for item in flat} == set(cards) == {trade_ref(key) for key in (OLD, SI, NG, SI_SHORT)}
        for item in flat:
            card = cards[item.ref]
            assert (str(item.result_r) if item.result_r is not None else None) == card["result_r"]
            assert (item.exit_kind, item.exit_code, item.exit_label) == (
                card["exit"]["kind"], card["exit"]["code"], card["exit"]["label"])
            assert (format(item.net, ".2f"), format(item.fees, ".2f")) == (card["net"], card["fees"])
            assert (item.side, item.instrument) == (card["side"], card["instrument"])

    def test_grouped_by_binding_and_open_counted(self, journal_path):
        outcomes = read_outcomes(journal_path)
        assert {key: len(items) for key, items in outcomes.closed.items()} == {
            "future-br-old": 1, "future-si-levels": 2, "future-ng-macd": 1}
        # Открытая позиция BR — в open; вход без исполнения NG — не позиция.
        assert outcomes.open == {"future-br-macd": 1}
        assert trade_ref(BR) not in {item.ref for items in outcomes.closed.values() for item in items}

    def test_no_journal(self, tmp_path):
        assert read_outcomes(tmp_path / "none.sqlite3") is None
        assert read_outcomes(None) is None

    def test_broken_journal(self, tmp_path):
        path = tmp_path / "trades.sqlite3"
        path.write_bytes(b"not a database" * 100)
        with pytest.raises(TradesError) as caught:
            read_outcomes(path)
        assert caught.value.code == "JOURNAL_UNAVAILABLE" and str(path) not in caught.value.detail


def _finish(queue, srv, journal=None, bindings=..., report=True):
    """Прогон NG принят, запущен и вышел с кодом 0; в папке — отчёт и журнал."""
    from tests.unit.assembly.test_history_runs import FakeProcess

    run_id = _call(srv, "POST", "/api/v1/history", CONTROL_KEY, HISTORY)[1]["id"]
    queue._fill()
    directory = run_dir(queue._data_dir, run_id)
    if report:
        payload = {"covered": True, "stop_reason": "ok", "journal": "/elsewhere/old/trades.sqlite3",
                   "result": {"trades": 4, "net_pnl": "0", "fees": "0", "balance": "100000", "open_positions": []}}
        if bindings is not ...:
            payload["bindings"] = bindings
        (directory / "report.json").write_text(json.dumps(payload), encoding="utf-8")
    if journal is not None:
        _build(directory / "trades.sqlite3")
    FakeProcess.started[-1].exit(0)
    return run_id


class TestHistoryStatsApi:
    def test_summary_matches_contract(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        status, payload, _ = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/HistoryRunStats"})
        assert (payload["run"], payload["min_trades"], payload["currency"]) == (run_id, 30, "RUB")
        # Связки отчёта по порядку, затем привязки журнала без связки — по алфавиту.
        assert [item["id"] for item in payload["items"]] == [
            "future-ng-macd", "future-br-macd", "future-br-old", "future-si-levels"]
        ng, br, old, si = payload["items"]
        assert ng["binding"] == NG_BINDING and br["binding"] is None
        assert (ng["trades"], ng["open_at_end"], ng["low_sample"]) == (1, 0, True)
        assert (br["trades"], br["open_at_end"], br["mean_r"]) == (0, 1, None)
        assert (si["trades"], old["trades"]) == (2, 1)
        assert si["_links"]["self"]["href"] == f"/api/v1/history/{run_id}/stats/future-si-levels"
        assert "curve" not in si and "closed_trades" not in si
        assert payload["_links"]["report"]["href"] == f"/api/v1/history/{run_id}/report"
        text = json.dumps(payload, ensure_ascii=False)
        assert not any(ticker in text for ticker in TICKERS) and "sqlite3" not in text

    def test_detail_matches_contract(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        status, payload, _ = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/future-si-levels", CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/HistoryBindingStatsDetail"})
        assert payload["id"] == "future-si-levels" and payload["trades"] == 2
        assert [item["id"] for item in payload["closed_trades"]] == [trade_ref(SI), trade_ref(SI_SHORT)]
        assert len(payload["curve"]) == 1 + payload["trades_with_r"]
        assert payload["curve"][-1]["r"] == payload["total_r"]
        assert payload["_links"]["collection"]["href"] == f"/api/v1/history/{run_id}/stats"
        assert {payload["sides"]["long"]["trades"], payload["sides"]["short"]["trades"]} == {1}

    def test_binding_without_trades(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=None, bindings=[NG_BINDING])
        status, payload, _ = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)
        assert status == 200
        [item] = payload["items"]
        assert (item["id"], item["trades"], item["open_at_end"], item["mean_r"]) == ("future-ng-macd", 0, 0, None)
        status, detail, _ = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/future-ng-macd", CONTROL_KEY)
        assert status == 200 and detail["closed_trades"] == [] and len(detail["curve"]) == 1
        _check(detail, {"$ref": "#/components/schemas/HistoryBindingStatsDetail"})

    def test_report_binding_gets_priority_from_run(self, server):
        """В ``report.json`` нет ``priority`` и ``clusters`` — берутся из связки постановки с тем же ``id``."""
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        queue._store.update_history_run(RUN_PREFIX + run_id, bindings_json=json.dumps(
            [{**NG_BINDING, "instrument": "старое имя", "priority": 20, "clusters": "shadow"}]))
        status, payload, _ = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/HistoryRunStats"})
        # Поля отчёта главнее: процесс торговал по ним.
        assert payload["items"][0]["binding"] == {**NG_BINDING, "priority": 20, "clusters": "shadow"}
        detail = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/future-ng-macd", CONTROL_KEY)[1]
        assert detail["binding"]["priority"] == 20

    def test_old_report_uses_run_bindings(self, server):
        """Отчёт без ``bindings`` (прежняя версия) — связки постановки прогона."""
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True)
        payload = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)[1]
        assert payload["items"][0]["id"] == "future-ng-macd" and payload["items"][0]["binding"]["strategy"] == "macd"

    def test_not_ready_while_running(self, server):
        srv, _, queue = server
        run_id = _call(srv, "POST", "/api/v1/history", CONTROL_KEY, HISTORY)[1]["id"]
        queue._fill()
        status, payload, headers = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)
        _problem(status, payload, headers, "REPORT_NOT_READY")
        run = _call(srv, "GET", f"/api/v1/history/{run_id}", CONTROL_KEY)[1]
        assert "stats" not in run["_links"] and "report" not in run["_links"]

    def test_not_ready_without_report(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, report=False)
        status, payload, headers = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/future-ng-macd", CONTROL_KEY)
        _problem(status, payload, headers, "REPORT_NOT_READY")

    def test_not_found(self, server):
        srv, _, queue = server
        status, payload, headers = _call(srv, "GET", "/api/v1/history/20991231-000000/stats", CONTROL_KEY)
        _problem(status, payload, headers, "NOT_FOUND")
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        status, payload, headers = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/share-sber-macd", CONTROL_KEY)
        _problem(status, payload, headers, "NOT_FOUND")
        assert "share-sber-macd" in payload["detail"]
        # id не по правилу привязки — маршрута нет.
        status, payload, headers = _call(srv, "GET", f"/api/v1/history/{run_id}/stats/Bad%20Id", CONTROL_KEY)
        _problem(status, payload, headers, "NOT_FOUND")

    def test_journal_unavailable(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, bindings=[NG_BINDING])
        (run_dir(queue._data_dir, run_id) / "trades.sqlite3").write_bytes(b"not a database" * 100)
        status, payload, headers = _call(srv, "GET", f"/api/v1/history/{run_id}/stats", CONTROL_KEY)
        _problem(status, payload, headers, "JOURNAL_UNAVAILABLE")
        assert status == 503 and "trades.sqlite3" not in payload["detail"]

    def test_control_key_required(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        assert _call(srv, "GET", f"/api/v1/history/{run_id}/stats", EXPORT_KEY)[0] == 401

    def test_links_from_run_and_report(self, server):
        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        href = f"/api/v1/history/{run_id}/stats"
        run = _call(srv, "GET", f"/api/v1/history/{run_id}", CONTROL_KEY)[1]
        report = _call(srv, "GET", f"/api/v1/history/{run_id}/report", CONTROL_KEY)[1]
        assert run["_links"]["stats"]["href"] == href and report["_links"]["stats"]["href"] == href
        _check(run, {"$ref": "#/components/schemas/HistoryRun"})
        _check(report, {"$ref": "#/components/schemas/HistoryReport"})


class TestStatsCache:
    def test_journal_read_once_until_it_changes(self, server, monkeypatch):
        import src.bot.trades_view as trades_view

        srv, _, queue = server
        run_id = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        calls = []
        original = trades_view.read_outcomes
        monkeypatch.setattr(trades_view, "read_outcomes", lambda path: calls.append(path) or original(path))
        for _ in range(3):
            assert queue.stats(run_id)[0] == 200
        assert len(calls) == 1
        path = run_dir(queue._data_dir, run_id) / "trades.sqlite3"
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE touch (x)")
        connection.close()
        assert queue.stats(run_id)[0] == 200 and len(calls) == 2

    def test_cache_keeps_last_runs(self, server):
        from src.assembly import history_runs

        srv, _, queue = server
        queue.max_runs = 20
        ids = [_finish(queue, srv, journal=True, bindings=[NG_BINDING]) for _ in range(history_runs.STATS_CACHE_RUNS + 2)]
        for run_id in ids:
            assert queue.stats(run_id)[0] == 200
        assert list(queue._outcomes) == ids[-history_runs.STATS_CACHE_RUNS:]
        assert RUN_PREFIX not in "".join(queue._outcomes)

    def test_cache_hit_refreshes_order(self, server):
        from src.assembly import history_runs

        srv, _, queue = server
        queue.max_runs = 20
        ids = [_finish(queue, srv, journal=True, bindings=[NG_BINDING]) for _ in range(history_runs.STATS_CACHE_RUNS)]
        for run_id in ids:
            queue.stats(run_id)
        queue.stats(ids[0])
        assert list(queue._outcomes)[-1] == ids[0]
