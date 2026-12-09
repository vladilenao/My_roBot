"""Статистика привязки и стратегии по ступеням (add-binding-stats-api): ступени, главный прогон, причины, API."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from http import HTTPStatus

import pytest

from src.assembly.history_runs import BindingRuns, RunOutcomes, run_dir
from src.bot import control_views as views
from src.bot.binding_stats import BindingStats
from src.bot.catalog_view import CatalogViewError
from src.bot.trades_view import JournalOutcomes, TradesError, read_outcomes, trade_ref
from src.trade_journal.stats import TradeOutcome, trade_stats
from tests.unit.bot.test_catalog_api import _get, catalog_server, view  # noqa: F401 — фикстуры
from tests.unit.bot.test_contour_trades_api import SI, SI_SHORT, TICKERS, _build, _trading
from tests.unit.bot.test_launch_control import CONTROL_KEY, EXPORT_KEY, HISTORY, _call, _problem
from tests.unit.bot.test_run_binding_stats import NG_BINDING, _finish, server  # noqa: F401 — фикстура
from tests.unit.clusters.test_report import _check

UTC = timezone.utc
BINDING = "future-br-macd"
CARD = {"strategy": "macd_rsi_stoch"}


def _t(ref: str, r: str | None, day: int, *, side: str = "long", code: str = "stop-hit") -> TradeOutcome:
    """Закрытая сделка 11.2026: вход в 10:00, выход в 12:00 дня ``day``; риск 1000 ₽, комиссия 10 ₽."""
    value = None if r is None else Decimal(r)
    gross = (value or Decimal("0")) * 1000
    return TradeOutcome(ref=ref, instrument="BR", side=side, opened_at=datetime(2026, 11, day, 10, tzinfo=UTC),
                        closed_at=datetime(2026, 11, day, 12, tzinfo=UTC), result_r=value, mae_r=None, mfe_r=None,
                        risk=Decimal("1000"), gross=gross, fees=Decimal("10"), net=gross - 10,
                        exit_kind="stop", exit_code=code, exit_label="Стоп")


def _run(run_id, trades=None, *, bindings=(BINDING,), unavailable=False, opened=None, start=1, end=28):
    """Завершённый прогон: ``trades`` — привязка → сделки; ``None`` — журнала нет."""
    outcomes = None if trades is None or unavailable else JournalOutcomes(closed=dict(trades), open=opened or {})
    return RunOutcomes(run_id=run_id, state="finished", start=datetime(2026, 11, start, tzinfo=UTC),
                       end=datetime(2026, 11, end, tzinfo=UTC), finished_at="2026-11-28T00:00:00Z",
                       bindings={key: {"id": key, "instrument": "BR", "strategy": "macd_rsi_stoch", "timeframe": "5m",
                                       "filter": "raw", "management": "levels_rr"} for key in bindings},
                       outcomes=outcomes, unavailable=unavailable)


class _History:
    def __init__(self, runs=(), active=()):
        self.runs, self.active = list(runs), set(active)

    def binding_runs(self, ids):
        return BindingRuns(runs=[run for run in self.runs if set(run.bindings) & set(ids)], active=self.active & set(ids))


class _Contour:
    def __init__(self, base, closed=None, *, broken=False):
        self.base, self._closed, self._broken = base, closed, broken

    def outcomes(self, ids):
        if self._broken:
            raise TradesError(HTTPStatus.SERVICE_UNAVAILABLE, "JOURNAL_UNAVAILABLE", "Журнал не читается.")
        if self._closed is None:
            return None
        return JournalOutcomes(closed={key: value for key, value in self._closed.items() if key in ids}, open={})


TITLES = {"emulation": "Эмуляция", "sandbox": "Песочница", "account": "Счёт", "finam": "Счёт Финам"}


def _contours(**overrides):
    trading = {"emulation": _Contour(views.EMULATION, {BINDING: [_t("e1", "1", 3), _t("e2", "-1", 4)]}),
               "sandbox": _Contour(views.SANDBOX, {BINDING: [_t("s1", "0.5", 3)]}),
               "account": _Contour(views.ACCOUNT, {BINDING: [_t("a1", "2", 5)]}),
               "finam": _Contour(views.FINAM, {BINDING: [_t("f1", "-0.5", 6)]})}
    return {**trading, **overrides}


WHERE = {key: {"member": "active", "open": 0, "pending": 0, "journal": "ok"} for key in TITLES}


def _stats(history=None, trading=None, where=WHERE, **query):
    resource = BindingStats(trading=trading or _contours(), titles=TITLES, history=history or _History())
    return resource.binding(BINDING, CARD, where, {key: [value] for key, value in query.items()})


def _stage(payload, name):
    return next(stage for stage in payload["stages"] if stage["stage"] == name)


# --- ступени привязки -----------------------------------------------------------------
class TestStages:
    def test_five_stages_in_order_with_own_curves(self):
        history = _History([_run("20261101-000000", {BINDING: [_t("h1", "2", 2), _t("h2", "-1", 3)]})])
        payload = _stats(history)
        assert [stage["stage"] for stage in payload["stages"]] == ["history", "emulation", "sandbox", "account",
                                                                   "finam"]
        assert [stage["title"] for stage in payload["stages"]] == ["История", *TITLES.values()]
        assert all(stage["status"] == "ok" and stage["reason"] is None for stage in payload["stages"])
        for stage in payload["stages"]:
            assert stage["curve"][0] == {"n": 0, "closed_at": None, "r": "0.00"}
            assert stage["curve"][-1]["r"] == stage["stats"]["total_r"]
        assert [point["r"] for point in _stage(payload, "emulation")["curve"]] == ["0.00", "1.00", "0.00"]
        assert "closed_trades" not in _stage(payload, "emulation")["stats"]
        assert (payload["min_trades"], payload["currency"], payload["window"]) == (30, "RUB",
                                                                                   {"from": None, "to": None})

    def test_contour_stage_fields_and_links(self):
        where = {**WHERE, "account": {"member": "removed", "open": 1, "pending": 1, "journal": "ok"}}
        account = _stage(_stats(where=where), "account")
        assert (account["member"], account["open_trades"], account["run"]) == ("removed", 2, None)
        assert account["period"] == {"from": "2026-11-05T10:00:00Z", "to": "2026-11-05T12:00:00Z"}
        assert account["_links"] == {"trades": {"href": "/api/v1/account/trades"},
                                     "performance": {"href": "/api/v1/account/performance"}}

    def test_history_numbers_are_p1_numbers(self):
        trades = [_t("h1", "2", 2), _t("h2", None, 3), _t("h3", "-1", 4, side="short")]
        history = _History([_run("20261101-000000", {BINDING: trades}, opened={BINDING: 1})])
        stage = _stage(_stats(history), "history")
        assert stage["stats"] == trade_stats(trades).summary()
        assert (stage["run"], stage["open_trades"], stage["member"]) == ("20261101-000000", 1, None)
        assert stage["period"] == {"from": "2026-11-01T00:00:00Z", "to": "2026-11-28T00:00:00Z"}
        assert stage["_links"]["stats"]["href"] == f"/api/v1/history/20261101-000000/stats/{BINDING}"


class TestMainRun:
    def test_most_trades_with_r_wins_and_tie_goes_to_newer(self):
        two = [_t("a", "1", 2), _t("b", "1", 3)]
        history = _History([
            _run("20261123-090711", {BINDING: two}),       # новее, столько же сделок с R
            _run("20261122-185948", {BINDING: two}),
            _run("20261121-000000", {BINDING: [_t("c", "1", 2), _t("d", None, 3), _t("e", None, 4)]}),
        ])
        payload = _stats(history)
        assert _stage(payload, "history")["run"] == "20261123-090711"
        assert _stage(payload, "history")["stats"]["trades"] == 2      # один прогон, не сумма
        assert [(run["id"], run["main"], run["selected"]) for run in payload["runs"]] == [
            ("20261123-090711", True, True), ("20261122-185948", False, False), ("20261121-000000", False, False)]
        assert payload["runs"][2]["brief"]["trades"] == 3 and payload["runs"][2]["brief"]["trades_with_r"] == 1

    def test_run_parameter_shows_chosen_run(self):
        history = _History([_run("20261208-085523", {BINDING: [_t("a", "1", 2)]}),
                            _run("20261123-090711", {BINDING: [_t("b", "1", 2), _t("c", "1", 3)]})])
        payload = _stats(history, run="20261208-085523")
        assert _stage(payload, "history")["run"] == "20261208-085523"
        assert {run["id"]: (run["main"], run["selected"]) for run in payload["runs"]} == {
            "20261208-085523": (False, True), "20261123-090711": (True, False)}
        assert payload["_links"]["self"]["href"].endswith("/stats?run=20261208-085523")
        with pytest.raises(CatalogViewError) as caught:
            _stats(history, run="20991231-000000")
        assert caught.value.code == "NOT_FOUND"

    def test_unreadable_run_is_not_main(self):
        history = _History([_run("20261201-000000", {BINDING: []}, unavailable=True),
                            _run("20261101-000000", {BINDING: [_t("a", "1", 2)]})])
        payload = _stats(history)
        assert _stage(payload, "history")["run"] == "20261101-000000"
        assert payload["runs"][0]["brief"] is None and payload["runs"][0]["main"] is False

    def test_holdout_is_not_main_while_tuning_runs_exist(self):
        """add-history-series: отложенная проверка с бóльшим числом сделок главной не становится."""
        from dataclasses import replace

        holdout = replace(_run("20261209-072232", {BINDING: [_t("a", "1", 2), _t("b", "1", 3), _t("c", "1", 4)]}),
                          holdout=True)
        history = _History([holdout, _run("20261208-085523", {BINDING: [_t("d", "1", 2)]})])
        payload = _stats(history)
        assert _stage(payload, "history")["run"] == "20261208-085523"
        assert {run["id"]: (run["main"], run["holdout"]) for run in payload["runs"]} == {
            "20261209-072232": (False, True), "20261208-085523": (True, False)}
        # Только отложенные проверки — главная среди них, ступень не пустая.
        assert _stage(_stats(_History([holdout])), "history")["run"] == "20261209-072232"
        # Показать проверку можно явно.
        assert _stage(_stats(history, run="20261209-072232"), "history")["run"] == "20261209-072232"

    def test_all_runs_unreadable(self):
        stage = _stage(_stats(_History([_run("20261201-000000", {}, unavailable=True)])), "history")
        assert (stage["status"], stage["reason"]["code"], stage["stats"], stage["curve"]) == (
            "unavailable", "JOURNAL_UNAVAILABLE", None, None)

    def test_chosen_unreadable_run(self):
        history = _History([_run("20261201-000000", {}, unavailable=True), _run("20261101-000000", {BINDING: []})])
        stage = _stage(_stats(history, run="20261201-000000"), "history")
        assert (stage["status"], stage["run"]) == ("unavailable", "20261201-000000")


class TestEmptyStages:
    @pytest.mark.parametrize(("history", "code"), [
        (_History(), "NO_RUNS"),
        (_History(active=[BINDING]), "RUN_ACTIVE"),
        (_History([_run("20261101-000000", {})]), "NO_TRADES"),
        (_History([_run("20261101-000000", None)]), "NO_TRADES"),   # журнала нет
    ])
    def test_history_reasons(self, history, code):
        stage = _stage(_stats(history), "history")
        assert (stage["status"], stage["reason"]["code"]) == ("empty", code)
        assert stage["reason"]["text"] and stage["stats"]["trades"] == 0 and stage["stats"]["mean_r"] is None
        assert stage["curve"] == [{"n": 0, "closed_at": None, "r": "0.00"}]

    def test_contour_reasons(self):
        trading = _contours(emulation=_Contour(views.EMULATION, None), sandbox=_Contour(views.SANDBOX, {}),
                            account=_Contour(views.ACCOUNT, {}), finam=_Contour(views.FINAM, broken=True))
        where = {**WHERE, "sandbox": {"member": None, "open": 0, "pending": 0, "journal": "ok"},
                 "account": {"member": "active", "open": 1, "pending": 0, "journal": "ok"},
                 "finam": {"member": "active", "open": None, "pending": None, "journal": "unavailable"}}
        payload = _stats(trading=trading, where=where)
        reasons = {stage["stage"]: (stage["status"], stage["reason"]["code"]) for stage in payload["stages"]}
        assert reasons == {"history": ("empty", "NO_RUNS"), "emulation": ("empty", "NO_JOURNAL"),
                           "sandbox": ("empty", "NOT_IN_CONTOUR"), "account": ("empty", "NO_TRADES"),
                           "finam": ("unavailable", "JOURNAL_UNAVAILABLE")}
        assert _stage(payload, "account")["open_trades"] == 1
        finam = _stage(payload, "finam")
        assert (finam["stats"], finam["curve"], finam["open_trades"]) == (None, None, None)
        assert _stage(payload, "account")["reason"]["text"] == "Закрытых сделок нет."

    def test_removed_binding_keeps_old_trades(self):
        where = {**WHERE, "account": {"member": None, "open": 0, "pending": 0, "journal": "ok"}}
        assert _stage(_stats(where=where), "account")["status"] == "ok"


class TestWindow:
    def test_period_filters_every_stage_and_main_run(self):
        history = _History([
            _run("20261201-000000", {BINDING: [_t("a", "1", 2), _t("b", "1", 3), _t("c", "1", 4)]}),
            _run("20261101-000000", {BINDING: [_t("d", "1", 5), _t("e", "1", 6)]}),
        ])
        payload = _stats(history, **{"from": "2026-11-05T00:00:00Z", "to": "2026-11-06T00:00:00+00:00"})
        assert payload["window"] == {"from": "2026-11-05T00:00:00Z", "to": "2026-11-06T00:00:00Z"}
        history_stage = _stage(payload, "history")
        assert (history_stage["run"], history_stage["stats"]["trades"]) == ("20261101-000000", 1)
        assert history_stage["period"] == {"from": "2026-11-05T00:00:00Z", "to": "2026-11-06T00:00:00Z"}
        assert _stage(payload, "account")["stats"]["trades"] == 1
        for name in ("emulation", "sandbox", "finam"):
            assert _stage(payload, name)["reason"]["code"] == "NO_TRADES_IN_PERIOD"
        assert [run["brief"]["trades"] for run in payload["runs"]] == [0, 1]

    def test_history_out_of_period(self):
        history = _History([_run("20261101-000000", {BINDING: [_t("a", "1", 2)]})])
        stage = _stage(_stats(history, **{"from": "2026-11-20T00:00:00Z"}), "history")
        assert (stage["status"], stage["reason"]["code"], stage["run"]) == ("empty", "NO_TRADES_IN_PERIOD",
                                                                            "20261101-000000")

    def test_chosen_run_without_trades_is_not_out_of_period(self):
        """Заданный прогон без сделок привязки — «нет сделок», а не «вне периода», даже если у других есть."""
        history = _History([_run("20261208-085523", {BINDING: []}),
                            _run("20261123-090711", {BINDING: [_t("a", "1", 2)]})])
        assert _stage(_stats(history, run="20261208-085523"), "history")["reason"]["code"] == "NO_TRADES"
        stage = _stage(_stats(history, run="20261123-090711", **{"from": "2026-12-01T00:00:00Z"}), "history")
        assert (stage["reason"]["code"], stage["period"]) == ("NO_TRADES_IN_PERIOD", None)   # прогон целиком раньше

    @pytest.mark.parametrize("query", [{"from": "вчера"}, {"to": "2026-11-01T00:00:00"}, {"bogus": "1"},
                                       {"from": "2026-11-02T00:00:00Z", "to": "2026-11-01T00:00:00Z"},
                                       {"run": " "}])
    def test_bad_query(self, query):
        with pytest.raises(CatalogViewError) as caught:
            _stats(**query)
        assert (caught.value.status, caught.value.code) == (HTTPStatus.BAD_REQUEST, "INVALID_REQUEST")


# --- стратегия ------------------------------------------------------------------------
class _Item:
    def __init__(self, binding_id, status="active"):
        self.binding_id, self.status = binding_id, status
        self.instrument_type, self.instrument_key = "future", "BR"
        self.timeframe, self.filter_profile, self.management = "5m", "raw", "levels_rr"


ENTRY = {"name": "macd_rsi_stoch", "title": "MACD", "style": "trend"}


def _strategy(items, history=None, trading=None, where=None, **query):
    resource = BindingStats(trading=trading or _contours(), titles=TITLES, history=history or _History())
    where = where or {item.binding_id: WHERE for item in items}
    return resource.strategy(ENTRY, items, where, {key: [value] for key, value in query.items()})


class TestStrategy:
    def test_trades_of_bindings_together(self):
        other = "future-br-macd-p1atr"
        trading = _contours(emulation=_Contour(views.EMULATION, {BINDING: [_t("e1", "1", 3)],
                                                                 other: [_t("e2", "-1", 2), _t("e3", "2", 4)]}))
        history = _History([_run("20261201-000000", {BINDING: [_t("a", "1", 2)], other: [_t("b", "1", 2)]},
                                 bindings=(BINDING, other)),
                            _run("20261101-000000", {BINDING: [_t("c", "1", 2), _t("d", "1", 3)]})])
        payload = _strategy([_Item(BINDING), _Item(other, "draft")], history, trading)
        emulation = _stage(payload, "emulation")
        assert (emulation["stats"]["trades"], emulation["bindings"]) == (3, 2)
        assert [point["r"] for point in emulation["curve"]] == ["0.00", "-1.00", "0.00", "2.00"]   # по закрытию
        history_stage = _stage(payload, "history")
        # Главный прогон каждой привязки: у основы — 20261101 (2 сделки), у черновика — 20261201 (1).
        assert (history_stage["stats"]["trades"], history_stage["bindings"], history_stage["run"]) == (3, 2, None)
        assert history_stage["period"] == {"from": "2026-11-01T00:00:00Z", "to": "2026-11-28T00:00:00Z"}
        rows = {row["id"]: row for row in payload["bindings"]}
        assert rows[other]["status"] == "draft"
        assert [(stage["stage"], stage["run"], stage["brief"]["trades"]) for stage in rows[BINDING]["stages"]][:2] == [
            ("history", "20261101-000000", 2), ("emulation", None, 1)]
        assert rows[BINDING]["_links"]["stats"]["href"] == f"/api/v1/catalog/bindings/{BINDING}/stats"
        assert payload["strategy"] == ENTRY
        assert payload["_links"]["bindings"]["href"] == "/api/v1/catalog/bindings?strategy=macd_rsi_stoch"

    def test_pooled_reasons(self):
        trading = _contours(sandbox=_Contour(views.SANDBOX, {}), finam=_Contour(views.FINAM, broken=True))
        where = {BINDING: {**WHERE, "sandbox": {"member": None, "open": 0, "pending": 0, "journal": "ok"}}}
        payload = _strategy([_Item(BINDING)], _History(active=[BINDING]), trading, where)
        assert _stage(payload, "history")["reason"]["code"] == "RUN_ACTIVE"
        assert _stage(payload, "sandbox")["reason"]["code"] == "NOT_IN_CONTOUR"
        assert _stage(payload, "finam")["status"] == "unavailable"
        assert payload["bindings"][0]["stages"][4] == {"stage": "finam", "status": "unavailable", "run": None,
                                                       "brief": None}

    def test_without_bindings(self):
        payload = _strategy([])
        assert {(stage["status"], stage["reason"]["code"], stage["bindings"]) for stage in payload["stages"]} == {
            ("empty", "NO_BINDINGS", 0)}
        assert payload["bindings"] == []


# --- журналы ----------------------------------------------------------------------------
def test_contour_outcomes_only_requested_bindings(tmp_path):
    path = tmp_path / "trades.sqlite3"
    _build(path)
    outcomes = _trading(path).outcomes(["future-si-levels"])
    assert list(outcomes.closed) == ["future-si-levels"] and outcomes.open == {}
    assert [item.ref for item in outcomes.closed["future-si-levels"]] == [trade_ref(SI), trade_ref(SI_SHORT)]
    assert outcomes.closed == {"future-si-levels": read_outcomes(path).closed["future-si-levels"]}
    assert _trading(tmp_path / "none.sqlite3").outcomes(["future-si-levels"]) is None


def test_journal_assignments(tmp_path):
    from src.bot.trades_view import journal_assignments

    path = tmp_path / "trades.sqlite3"
    _build(path)
    assert journal_assignments(path) == {"future-br-old", "future-si-levels", "future-ng-macd", "future-br-macd"}
    assert journal_assignments(tmp_path / "none.sqlite3") == set() and journal_assignments(None) == set()
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"not a database" * 100)
    with pytest.raises(TradesError) as caught:
        journal_assignments(broken)
    assert caught.value.code == "JOURNAL_UNAVAILABLE" and str(broken) not in caught.value.detail


class TestHistoryRuns:
    def test_runs_of_binding(self, server):  # noqa: F811
        srv, _, queue = server
        first = _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        second = _finish(queue, srv, journal=None, bindings=[NG_BINDING])
        found = queue.binding_runs(["future-ng-macd"])
        assert [run.run_id for run in found.runs] == [second, first] and found.active == set()
        newest, oldest = found.runs
        assert newest.outcomes is None and oldest.bindings == {"future-ng-macd": NG_BINDING}
        assert [item.ref for item in oldest.outcomes.closed["future-ng-macd"]]
        assert oldest.start is None   # в отчёте теста нет диапазона
        # Привязка только в журнале (нет в связках) — прогон найден по указателю журнала, связка — None.
        found = queue.binding_runs(["future-si-levels"])
        assert [run.run_id for run in found.runs] == [first] and found.runs[0].bindings == {"future-si-levels": None}
        assert queue.binding_runs(["share-sber-flat"]).runs == []

    def test_active_runs_and_unreadable_journal(self, server):  # noqa: F811
        srv, _, queue = server
        run_id = _finish(queue, srv, bindings=[NG_BINDING])
        directory = run_dir(queue._data_dir, run_id)
        (directory / "trades.sqlite3").write_bytes(b"not a database" * 100)
        report = json.loads((directory / "report.json").read_text(encoding="utf-8"))
        report["range"] = {"start": "2026-05-20 10:00", "end": "2026-05-29 19:00"}
        (directory / "report.json").write_text(json.dumps(report), encoding="utf-8")
        _call(srv, "POST", "/api/v1/history", CONTROL_KEY, HISTORY)   # в очереди, связки — NG
        found = queue.binding_runs(["future-ng-macd"])
        assert found.active == {"future-ng-macd"}
        [run] = found.runs
        assert run.unavailable and run.outcomes is None
        assert (run.start, run.end) == (datetime(2026, 5, 20, 10, tzinfo=UTC), datetime(2026, 5, 29, 19, tzinfo=UTC))

    def test_journal_index_read_once(self, server, monkeypatch):  # noqa: F811
        import src.bot.trades_view as trades_view

        srv, _, queue = server
        _finish(queue, srv, journal=True, bindings=[NG_BINDING])
        calls = []
        original = trades_view.read_outcomes
        monkeypatch.setattr(trades_view, "read_outcomes", lambda path, *rest: calls.append(path) or original(path))
        queue._outcomes.clear()
        for _ in range(3):
            assert queue.binding_runs(["future-si-levels"]).runs
        assert len(calls) == 1


# --- API ----------------------------------------------------------------------------------
@pytest.fixture
def stats_view(view):  # noqa: F811
    """Справочник теста ``catalog_api`` (журнал эмуляции, песочница и «Счёт» без журналов) с прогоном истории."""
    view._history = _History([_run("20261101-000000", {"future-si-levels": [_t("h1", "1", 2), _t("h2", "-1", 3)]},
                                   bindings=("future-si-levels",))])
    return view


def test_binding_stats_resource(stats_view):
    payload, revision = _get(stats_view, views.CATALOG_BINDINGS + "/future-si-levels/stats")
    assert revision == 1
    _check(payload, {"$ref": "#/components/schemas/BindingStats"})
    assert payload["binding"]["id"] == "future-si-levels" and payload["binding"]["_links"]["stats"] == {
        "href": "/api/v1/catalog/bindings/future-si-levels/stats"}
    assert [stage["stage"] for stage in payload["stages"]] == ["history", "emulation", "sandbox", "account"]
    emulation = _stage(payload, "emulation")
    # Те же сделки, что в ``…/trades`` эмуляции: две сделки Si.
    assert (emulation["status"], emulation["stats"]["trades"]) == ("ok", 2)
    assert _stage(payload, "sandbox")["reason"]["code"] == "NO_JOURNAL"
    assert _stage(payload, "history")["stats"]["trades"] == 2
    assert payload["_links"]["strategy"]["href"] == "/api/v1/catalog/strategies/levels/stats"
    text = json.dumps(payload, ensure_ascii=False)
    assert not any(ticker in text for ticker in TICKERS) and "sqlite3" not in text


def test_binding_stats_not_found(stats_view):
    with pytest.raises(CatalogViewError) as caught:
        _get(stats_view, views.CATALOG_BINDINGS + "/no-such/stats")
    assert caught.value.code == "NOT_FOUND"


def test_strategy_stats_resource(stats_view):
    payload, _ = _get(stats_view, views.CATALOG_STRATEGIES + "/macd_rsi_stoch/stats")
    _check(payload, {"$ref": "#/components/schemas/StrategyStats"})
    assert [row["id"] for row in payload["bindings"]] == ["future-ng-macd", "future-br-macd"]
    emulation = _stage(payload, "emulation")
    assert (emulation["stats"]["trades"], emulation["bindings"]) == (1, 1)   # закрыта только NG, BR открыта
    assert emulation["open_trades"] == 2                                   # BR с позицией + NG без позиции
    with pytest.raises(CatalogViewError) as caught:
        _get(stats_view, views.CATALOG_STRATEGIES + "/no_such/stats")
    assert caught.value.code == "NOT_FOUND"


def test_parts_link_to_strategy_stats(stats_view):
    parts, _ = _get(stats_view, views.CATALOG_PARTS)
    _check(parts, {"$ref": "#/components/schemas/CatalogParts"})
    links = {item["name"]: item["_links"]["stats"]["href"] for item in parts["strategies"]}
    assert links["macd_rsi_stoch"] == "/api/v1/catalog/strategies/macd_rsi_stoch/stats"


def test_http(stats_view, tmp_path):
    from src.bot.launch_control import LaunchControl
    from src.data.export_api import MarketDataExportServer
    from src.data.market_store import MarketDataStore

    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), EXPORT_KEY, port=0,
                                 control=LaunchControl(reply_timeout=2), control_token=CONTROL_KEY)
    srv.catalog = stats_view
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    try:
        path = views.CATALOG_BINDINGS + "/future-si-levels/stats"
        status, payload, headers = _call(srv, "GET", path + "?from=2026-11-01T00:00:00Z", CONTROL_KEY)
        assert status == 200 and headers["ETag"] == '"1"'
        _check(payload, {"$ref": "#/components/schemas/BindingStats"})
        status, payload, _ = _call(srv, "GET", views.CATALOG_STRATEGIES + "/macd_rsi_stoch/stats", CONTROL_KEY)
        assert status == 200
        _check(payload, {"$ref": "#/components/schemas/StrategyStats"})
        status, payload, headers = _call(srv, "GET", path + "?bogus=1", CONTROL_KEY)
        _problem(status, payload, headers, "INVALID_REQUEST")
        status, payload, headers = _call(srv, "GET", path + "?run=20991231-000000", CONTROL_KEY)
        _problem(status, payload, headers, "NOT_FOUND")
        assert _call(srv, "GET", path, EXPORT_KEY)[0] == 401
    finally:
        srv.close()


def test_openapi_version():
    from tests.unit.clusters.test_report import SPEC

    assert SPEC["info"]["version"] >= "2.24.0"
    assert {"getBindingStats", "getStrategyStats"} <= {
        operation["operationId"] for item in SPEC["paths"].values() for operation in item.values()
        if isinstance(operation, dict) and "operationId" in operation}
