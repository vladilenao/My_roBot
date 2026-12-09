"""Серия прогонов истории, прогон только выбранных привязок и отложенная проверка (add-history-series)."""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from src.assembly.history_runs import HistoryRuns, PreflightOutcome, run_dir, series_state
from src.bot import control_views as views
from src.bot.launch_control import BadCommand, LaunchControl, parse_history, parse_series
from src.data.export_api import MarketDataExportServer
from src.data.market_store import MarketDataStore
from src.history.report import MarketDataSync
from tests.unit.assembly.test_history_runs import FakeProcess
from tests.unit.bot.test_catalog_commands import _run, env  # noqa: F401 — фикстура справочника
from tests.unit.bot.test_launch_control import CONTROL_KEY, _call, _problem
from tests.unit.clusters.test_report import _check

PERIOD = {"from": "2025-01-01 00:00", "to": "2025-07-01 00:00", "pause": 0}
WIDE = {"id": "future-br-wide", "instrument": {"type": "future", "key": "BR"}, "strategy": "macd_rsi_stoch",
        "timeframe": "1h", "management": "levels_rr"}


def _queue(env, max_runs=2):  # noqa: F811
    FakeProcess.started = []
    return HistoryRuns(env.core, env.tmp_path, max_runs=max_runs, version="7.1.0", heartbeat_timeout=30,
                       share_strategies={}, future_strategies={}, provider_factory=object,
                       prepare=lambda provider: (MarketDataSync(status="synchronized", snapshot_generation=1), 1, "ok"),
                       process_factory=FakeProcess, say=lambda text: None, catalog=env.live)


@pytest.fixture
def queue(env):  # noqa: F811
    _run(env, "POST", views.CATALOG_BINDINGS, WIDE)      # черновик BR рядом с активной future-br-macd
    env.live.refresh()
    return _queue(env)


@pytest.fixture
def server(queue, tmp_path):
    control = LaunchControl(reply_timeout=2)
    control.history = queue
    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), "export-key", port=0,
                                 control=control, control_token=CONTROL_KEY)
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    yield srv
    srv.close()


def _finish(queue, run_id, bindings=None, code=0):
    """Прогон завершился: отчёт записан, процесс вышел с ``code``."""
    process = next(item for item in FakeProcess.started if run_id in str(item.output))
    directory = run_dir(queue._data_dir, run_id)
    (directory / "report.json").write_text(json.dumps({"covered": True, "bindings": bindings}), encoding="utf-8")
    process.exit(code)


# --- разбор тел --------------------------------------------------------------------------
@pytest.mark.parametrize("body", [
    {**PERIOD, "bindings": ["future-br-wide"], "instruments": ["BR"]},
    {**PERIOD, "bindings": ["future-br-wide"], "drafts": ["future-br-wide"]},
    {**PERIOD, "bindings": []},
    {**PERIOD, "bindings": "future-br-wide"},
    {**PERIOD, "holdout": True, "instruments": ["BR"]},
    {**PERIOD, "holdout": True, "bindings": ["future-br-wide", "future-ng-macd"]},
    {**PERIOD, "holdout": "yes", "bindings": ["future-br-wide"]},
])
def test_bad_history_bodies(body):
    with pytest.raises(BadCommand):
        parse_history(body)


@pytest.mark.parametrize("body", [
    {**PERIOD, "bindings": ["a"], "holdout": True},
    {**PERIOD, "bindings": ["a"], "instruments": ["BR"]},
    {**PERIOD, "bindings": []},
    {**PERIOD, "bindings": [f"b{n}" for n in range(21)]},
    {**PERIOD, "bindings": ["a"], "title": "x" * 81},
    {**PERIOD, "bindings": [""]},
    {"to": "2025-07-01 00:00", "bindings": ["a"]},
])
def test_bad_series_bodies(body):
    with pytest.raises(BadCommand):
        parse_series(body)


def test_holdout_body():
    request = parse_history({**PERIOD, "bindings": ["future-br-wide"], "holdout": True})
    assert request.bindings == ("future-br-wide",) and request.holdout is True
    series = parse_series({**PERIOD, "bindings": ["a", "b"], "title": "  ширина стопа  "})
    assert series.bindings == ("a", "b") and series.title == "ширина стопа"


# --- прогон только выбранных привязок ---------------------------------------------------
def test_run_trades_only_chosen_binding(queue, env):  # noqa: F811
    status, payload = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-wide"]}))
    assert status == 202
    _check(payload, {"$ref": "#/components/schemas/HistoryRun"})
    assert payload["request"] == {**PERIOD, "pause": 0.0, "instruments": ["BR"], "bindings": ["future-br-wide"]}
    assert [item["id"] for item in payload["bindings"]] == ["future-br-wide"]
    assert payload["drafts"] == ["future-br-wide"] and payload["series"] is None and payload["holdout"] is None
    stored = env.core.history_run("history-" + payload["id"])
    snapshot = [binding["id"] for item in stored.catalog["instruments"] for binding in item["bindings"]]
    assert snapshot == ["future-br-wide"]             # активной future-br-macd в снимке нет


def test_active_binding_alone_has_no_drafts(queue):
    status, payload = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-macd", "future-ng-macd"]}))
    assert status == 202 and payload["drafts"] == [] and payload["request"]["instruments"] == ["NG", "BR"]
    assert [item["id"] for item in payload["bindings"]] == ["future-ng-macd", "future-br-macd"]


def test_chosen_bindings_are_refused_with_reasons(queue):
    status, payload = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-macd", "future-br-wide",
                                                                          "nope"]}))
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    reasons = {item["binding"]: item["reason"] for item in payload["rejections"]}
    assert reasons["nope"] == "Привязки нет в справочнике."
    assert "варианты одного инструмента — разными прогонами" in reasons["future-br-wide"]
    assert "future-br-macd" not in reasons


def test_archived_binding_is_refused(queue, env):  # noqa: F811
    _run(env, "POST", views.CATALOG_BINDINGS + "/future-br-wide/archive")
    status, payload = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-wide"]}))
    assert status == 422 and payload["rejections"] == [
        {"binding": "future-br-wide", "reason": "Привязка в архиве справочника."}]


def test_preflight_checks_only_chosen_binding_and_marks_holdout(queue):
    seen = []

    def checker(request, provider, catalog=None):
        seen.append((request.instruments, sorted(catalog.index())))
        return PreflightOutcome(datetime(2025, 1, 1), datetime(2025, 7, 1))

    queue._checker = checker
    status, payload = queue.preflight(parse_history({**PERIOD, "bindings": ["future-br-wide"], "holdout": True}))
    assert status == 200 and seen == [(("BR",), ["future-br-wide"])]
    _check(payload, {"$ref": "#/components/schemas/HistoryPreflight"})
    assert payload["holdout"]["clean"] is True and payload["request"]["holdout"] is True
    assert queue.runs() == []
    status, plain = queue.preflight(parse_history({**PERIOD, "bindings": ["future-br-wide"]}))
    assert plain["holdout"] is None


# --- отложенная проверка ------------------------------------------------------------------
def test_holdout_is_clean_then_burned(queue):
    tuning = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-macd"]}))[1]
    first = queue.submit(parse_history({"from": "2026-01-01 00:00", "to": "2026-07-01 00:00", "pause": 0,
                                        "bindings": ["future-br-wide"], "holdout": True}))[1]
    assert first["holdout"]["clean"] is True and first["holdout"]["touched_by"] == []
    _check(first, {"$ref": "#/components/schemas/HistoryRun"})
    touched = queue.submit(parse_history({"from": "2025-06-01 00:00", "to": "2025-08-01 00:00", "pause": 0,
                                          "bindings": ["future-br-wide"], "holdout": True}))[1]
    assert touched["holdout"]["clean"] is False
    assert [item["run"] for item in touched["holdout"]["touched_by"]] == [tuning["id"]]
    # Первая проверка сама трогает свой период: вторая на нём — не чистая.
    second = queue.submit(parse_history({"from": "2026-03-01 00:00", "to": "2026-04-01 00:00", "pause": 0,
                                         "bindings": ["future-br-macd"], "holdout": True}))[1]
    assert second["holdout"]["clean"] is False
    assert [item["run"] for item in second["holdout"]["touched_by"]] == [first["id"]]
    # Отменённая попытка не трогает.
    queue.stop(first["id"])
    third = queue.submit(parse_history({"from": "2026-03-15 00:00", "to": "2026-05-01 00:00", "pause": 0,
                                        "bindings": ["future-br-macd"], "holdout": True}))[1]
    assert [item["run"] for item in third["holdout"]["touched_by"]] == [second["id"]]


def test_binding_runs_carry_series_and_holdout(queue):
    run = queue.submit(parse_history({**PERIOD, "bindings": ["future-br-wide"], "holdout": True}))[1]
    queue._fill()
    _finish(queue, run["id"], bindings=run["bindings"])
    [found] = queue.binding_runs(["future-br-wide"]).runs
    assert found.holdout is True and found.series is None


# --- серия ------------------------------------------------------------------------------------
def test_series_queues_one_run_per_variant(queue, env):  # noqa: F811
    status, series = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "future-br-wide",
                                                                              "future-ng-macd"], "title": "BR"}))
    assert status == 202 and series["id"].startswith("series-") and series["state"] == "active"
    _check(series, {"$ref": "#/components/schemas/HistorySeries"})
    assert series["counts"] == {"total": 3, "queued": 3} and series["title"] == "BR"
    assert [item["binding"]["id"] for item in series["runs"]] == ["future-br-macd", "future-br-wide", "future-ng-macd"]
    assert [item["queue_position"] for item in series["runs"]] == [1, 2, 3]
    assert series["request"] == {**PERIOD, "pause": 0.0, "bindings": ["future-br-macd", "future-br-wide",
                                                                      "future-ng-macd"]}
    run = queue.run(series["runs"][1]["id"])
    assert run["series"] == series["id"] and run["_links"]["series"]["href"] == views.series_href(series["id"])
    assert [item["id"] for item in run["bindings"]] == ["future-br-wide"] and run["drafts"] == ["future-br-wide"]
    queue._fill()                                     # предел 2: два идут, третий ждёт
    states = [item["state"] for item in queue.series(series["id"])["runs"]]
    assert states == ["running", "running", "queued"]


def test_series_is_all_or_nothing(queue, env):  # noqa: F811
    status, payload = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "nope",
                                                                               "future-br-macd"]}))
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    assert payload["rejections"] == [{"binding": "nope", "reason": "Привязки нет в справочнике."},
                                     {"binding": "future-br-macd", "reason": "Вариант повторяется в серии."}]
    assert queue.runs() == [] and queue.series_list() == []


def test_failed_variant_does_not_stop_the_others_and_series_is_partial(queue):
    series = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "future-br-wide",
                                                                      "future-ng-macd"]}))[1]
    first, second, third = (item["id"] for item in series["runs"])
    queue._fill()
    _finish(queue, second, code=1)                    # второй упал — освободил место третьему
    queue._fill()                                     # поток очереди запускает следующий
    states = {item["id"]: item["state"] for item in queue.series(series["id"])["runs"]}
    assert states == {first: "running", second: "failed", third: "running"}
    _finish(queue, first)
    _finish(queue, third)
    payload = queue.series(series["id"])
    assert payload["state"] == "partial" and payload["counts"] == {"total": 3, "finished": 2, "failed": 1}
    assert payload["_actions"] == [] and "stats" in payload["runs"][0]["_links"]


def test_stop_series_cancels_queued_and_stops_running(queue):
    series = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "future-br-wide",
                                                                      "future-ng-macd"]}))[1]
    queue._fill()
    status, payload = queue.stop_series(series["id"])
    assert status == 202
    assert [item["state"] for item in payload["runs"]] == ["stopping", "stopping", "cancelled"]
    assert payload["runs"][2]["reason"] == "серия остановлена"
    for process in list(FakeProcess.started):
        process.exit(0)
    assert queue.series(series["id"])["state"] == "failed"
    assert queue.stop_series(series["id"])[0] == 409
    assert queue.stop_series("series-20260101-000000")[0] == 404


@pytest.mark.parametrize("states, expected", [
    (["queued", "finished"], "active"), (["finished", "finished"], "finished"),
    (["finished", "cancelled"], "partial"), (["failed", "interrupted"], "failed"), ([], "failed")])
def test_series_state(states, expected):
    assert series_state(states) == expected


# --- HTTP -----------------------------------------------------------------------------------------
def test_series_over_http(server):
    body = {**PERIOD, "bindings": ["future-br-macd", "future-br-wide"], "title": "ширина"}
    status, series, headers = _call(server, "POST", "/api/v1/history/series", CONTROL_KEY, body)
    assert status == 202 and headers["Location"] == f"/api/v1/history/series/{series['id']}"
    status, listing, _ = _call(server, "GET", "/api/v1/history/series?limit=5", CONTROL_KEY)
    assert status == 200 and [item["id"] for item in listing["items"]] == [series["id"]]
    _check(listing, {"$ref": "#/components/schemas/HistorySeriesList"})
    status, one, _ = _call(server, "GET", f"/api/v1/history/series/{series['id']}", CONTROL_KEY)
    assert status == 200 and one["id"] == series["id"]
    [action] = one["_actions"]
    status, stopped, _ = _call(server, action["method"], action["href"], CONTROL_KEY)
    assert status == 202 and {item["state"] for item in stopped["runs"]} == {"cancelled"}
    status, problem, headers = _call(server, "POST", action["href"], CONTROL_KEY)
    _problem(status, problem, headers, "NOT_RUNNING")
    assert _call(server, "GET", "/api/v1/history/series/series-20260101-000000", CONTROL_KEY)[0] == 404
    assert _call(server, "GET", "/api/v1/history/series", "export-key")[0] == 401


@pytest.mark.parametrize("body, code", [
    ({**PERIOD, "bindings": ["future-br-macd"], "holdout": True}, "INVALID_REQUEST"),
    ({**PERIOD, "bindings": ["nope"]}, "BINDINGS_REJECTED")])
def test_series_refusals_over_http(server, body, code):
    status, payload, headers = _call(server, "POST", "/api/v1/history/series", CONTROL_KEY, body)
    _problem(status, payload, headers, code)


def test_holdout_run_over_http(server):
    body = {**PERIOD, "bindings": ["future-br-wide"], "holdout": True}
    status, run, _ = _call(server, "POST", "/api/v1/history", CONTROL_KEY, body)
    assert status == 202 and run["holdout"]["clean"] is True and run["request"]["holdout"] is True
    status, problem, headers = _call(server, "POST", "/api/v1/history", CONTROL_KEY,
                                     {**body, "bindings": ["future-br-wide", "future-ng-macd"]})
    _problem(status, problem, headers, "INVALID_REQUEST")


def test_periods_over_http(server):
    _call(server, "POST", "/api/v1/history", CONTROL_KEY, {**PERIOD, "bindings": ["future-br-wide"]})
    status, body, _ = _call(server, "GET", "/api/v1/history/periods?instrument=br&from=2025-03-01%2000:00"
                                           "&to=2025-04-01T00:00:00%2B03:00", CONTROL_KEY)
    assert status == 200 and body["instrument"] == "BR"
    _check(body, {"$ref": "#/components/schemas/HistoryPeriods"})
    assert body["touched"] == [{"from": "2025-01-01T00:00:00Z", "to": "2025-07-01T00:00:00Z", "runs": 1,
                                "attempts": 1}]
    assert body["check"]["clean"] is False and body["check"]["attempts"] == 1
    status, empty, _ = _call(server, "GET", "/api/v1/history/periods?instrument=GAZP", CONTROL_KEY)
    assert empty["attempts"] == [] and empty["untouched"] == [{"from": None, "to": None}] and empty["check"] is None


@pytest.mark.parametrize("query", ["", "?instrument=", "?instrument=BR&from=2025-01-01%2000:00",
                                   "?instrument=BR&from=2025-02-01%2000:00&to=2025-01-01%2000:00",
                                   "?instrument=BR&from=x&to=y", "?instrument=BR&limit=3",
                                   "?instrument=BR&from=2025-01-01T00:00&to=2025-02-01T00:00"])
def test_periods_bad_query(server, query):
    status, payload, headers = _call(server, "GET", "/api/v1/history/periods" + query, CONTROL_KEY)
    _problem(status, payload, headers, "INVALID_REQUEST")


def test_robot_restart_cancels_queued_runs_of_series(queue):
    series = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "future-ng-macd"]}))[1]
    queue.recover()
    payload = queue.series(series["id"])
    assert payload["state"] == "failed" and {item["reason"] for item in payload["runs"]} == {"робот перезапущен"}


def test_run_that_left_the_queue_between_reads_has_no_position(queue, env):  # noqa: F811
    """Прогон серии запущен между чтением очереди и чтением серии: не ``queued`` без места, а ``starting``."""
    series = queue.submit_series(parse_series({**PERIOD, "bindings": ["future-br-macd", "future-ng-macd"]}))[1]
    first = "history-" + series["runs"][0]["id"]
    original = env.core.series_runs

    def started_meanwhile(series_id):
        env.core.update_history_run(first, state="starting")
        return original(series_id)

    env.core.series_runs = started_meanwhile
    runs = queue.series(series["id"])["runs"]
    assert [(item["state"], item["queue_position"]) for item in runs] == [("starting", None), ("queued", 2)]
