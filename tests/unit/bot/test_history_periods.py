"""Тронутые периоды инструмента и отметка отложенной проверки (add-history-series, design.md решения 3–5)."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from src.history import periods

UTC = timezone.utc
NOW = datetime(2026, 12, 9, 12, tzinfo=UTC)


def _run(run_id, start, end, *, state="finished", bindings=(("future-br-macd", "BR"),), instruments=("BR",),
         series=None, holdout=None, accepted=None):
    rows = None if bindings is None else [{"id": item, "instrument": where, "strategy": "macd_rsi_stoch",
                                           "timeframe": "1h"} for item, where in bindings]
    return SimpleNamespace(run_id="history-" + run_id, state=state, bindings=rows, series=series, holdout=holdout,
                           request={"from": start, "to": end, "instruments": list(instruments)},
                           accepted_at=accepted or f"2026-12-0{len(run_id) % 9 + 1}T00:00:00Z", active=False)


def _none(run):
    return None


def test_only_touching_states_count():
    runs = [_run("a", "2025-01-01 00:00", "2025-07-01 00:00", state=state, accepted=f"2026-11-0{n}T00:00:00Z")
            for n, state in enumerate(("queued", "running", "stopping", "finished", "stopped", "failed",
                                       "cancelled", "interrupted"), start=1)]
    runs = [SimpleNamespace(**{**vars(run), "run_id": f"history-r{n}"}) for n, run in enumerate(runs)]
    found = periods.attempts(runs, "BR", _none)
    assert sorted(item.state for item in found) == ["finished", "queued", "running", "stopped", "stopping"]


def test_contract_counts_for_family_and_other_instruments_do_not():
    runs = [_run("a", "2025-01-01 00:00", "2025-02-01 00:00", bindings=(("future-br-macd", "BR-3.25"),
                                                                        ("future-ng-macd", "NG")))]
    [attempt] = periods.attempts(runs, "br", _none)
    assert attempt.binding == {"id": "future-br-macd", "strategy": "macd_rsi_stoch", "timeframe": "1h"}
    assert periods.attempts(runs, "Si", _none) == []


def test_run_without_bindings_uses_report_then_request_tokens():
    old = _run("old", "2026-06-01 00:00", "2026-06-05 00:00", bindings=None, instruments=("BR",))
    everything = _run("all", "2026-06-01 00:00", "2026-06-05 00:00", bindings=None, instruments=("ALL",))
    reported = _run("rep", "2026-06-01 00:00", "2026-06-05 00:00", bindings=None, instruments=("ALL",))

    def report(run):
        return [{"id": "future-br-flat", "instrument": "BR", "strategy": "flat_triangle", "timeframe": "4h"}] \
            if run.run_id == "history-rep" else None

    found = {item.run: item.binding for item in periods.attempts([old, everything, reported], "BR", report)}
    assert found == {"old": None, "rep": {"id": "future-br-flat", "strategy": "flat_triangle", "timeframe": "4h"}}


def test_touched_spans_merge_overlapping_and_adjacent_and_gaps_are_open():
    runs = [_run("a", "2025-01-01 00:00", "2025-03-01 00:00", accepted="2026-11-01T00:00:00Z"),
            _run("b", "2025-03-01 00:00", "2025-04-01 00:00", accepted="2026-11-02T00:00:00Z",
                 bindings=(("future-br-macd", "BR"), ("future-br-flat", "BR"))),
            _run("c", "2025-06-01 00:00", "2025-07-01 00:00", accepted="2026-11-03T00:00:00Z")]
    body = periods.periods(runs, "BR", _none)
    assert [item["run"] for item in body["attempts"]] == ["c", "b", "b", "a"]
    assert body["touched"] == [
        {"from": "2025-01-01T00:00:00Z", "to": "2025-04-01T00:00:00Z", "runs": 2, "attempts": 3},
        {"from": "2025-06-01T00:00:00Z", "to": "2025-07-01T00:00:00Z", "runs": 1, "attempts": 1}]
    assert body["untouched"] == [{"from": None, "to": "2025-01-01T00:00:00Z"},
                                 {"from": "2025-04-01T00:00:00Z", "to": "2025-06-01T00:00:00Z"},
                                 {"from": "2025-07-01T00:00:00Z", "to": None}]
    assert body["check"] is None
    assert periods.periods([], "BR", _none)["untouched"] == [{"from": None, "to": None}]


def test_check_counts_overlaps_and_same_period_by_moscow_days():
    runs = [_run("a", "2026-05-20 00:00", "2026-05-29 00:00", accepted="2026-11-01T00:00:00Z"),
            _run("b", "2026-05-20 07:00", "2026-05-29 16:00", accepted="2026-11-02T00:00:00Z"),
            _run("c", "2026-05-25 00:00", "2026-06-10 00:00", accepted="2026-11-03T00:00:00Z"),
            _run("d", "2026-07-01 00:00", "2026-08-01 00:00", accepted="2026-11-04T00:00:00Z")]
    start, end = datetime(2026, 5, 20, tzinfo=UTC), datetime(2026, 5, 29, tzinfo=UTC)
    check = periods.periods(runs, "BR", _none, start, end)["check"]
    assert check == {"from": "2026-05-20T00:00:00Z", "to": "2026-05-29T00:00:00Z", "runs": 3, "attempts": 3,
                     "same_period": 2, "clean": False}
    clean = periods.check(periods.attempts(runs, "BR", _none), datetime(2025, 1, 1, tzinfo=UTC),
                          datetime(2026, 1, 1, tzinfo=UTC))
    assert clean["clean"] is True and clean["attempts"] == 0


def test_holdout_mark_lists_touching_runs_newest_first_and_excludes_itself():
    runs = [_run("a", "2026-01-01 00:00", "2026-10-01 00:00", accepted="2026-11-01T00:00:00Z",
                 bindings=(("future-br-macd", "BR"), ("future-br-flat", "BR"))),
            _run("b", "2026-03-01 00:00", "2026-04-01 00:00", accepted="2026-11-02T00:00:00Z",
                 holdout={"clean": True}),
            _run("self", "2026-01-01 00:00", "2026-07-01 00:00", state="queued", accepted="2026-11-03T00:00:00Z")]
    found = periods.attempts(runs, "BR", _none, exclude="self")
    mark = periods.holdout_mark(found, datetime(2026, 1, 1, tzinfo=UTC), datetime(2026, 7, 1, tzinfo=UTC), NOW)
    assert mark == {"clean": False, "checked_at": "2026-12-09T12:00:00Z", "touched_count": 2, "touched_by": [
        {"run": "b", "from": "2026-03-01T00:00:00Z", "to": "2026-04-01T00:00:00Z", "state": "finished",
         "bindings": ["future-br-macd"]},
        {"run": "a", "from": "2026-01-01T00:00:00Z", "to": "2026-10-01T00:00:00Z", "state": "finished",
         "bindings": ["future-br-macd", "future-br-flat"]}]}
    assert [item.holdout for item in found] == [True, False, False]
    clean = periods.holdout_mark(found, datetime(2025, 1, 1, tzinfo=UTC), datetime(2026, 1, 1, tzinfo=UTC), NOW)
    assert clean["clean"] is True and clean["touched_by"] == [] and clean["touched_count"] == 0


def test_holdout_mark_keeps_at_most_twenty_runs():
    runs = [_run(f"r{n:02d}", "2025-01-01 00:00", "2025-02-01 00:00", accepted=f"2026-11-01T00:{n:02d}:00Z")
            for n in range(25)]
    mark = periods.holdout_mark(periods.attempts(runs, "BR", _none), datetime(2025, 1, 1, tzinfo=UTC),
                                datetime(2025, 2, 1, tzinfo=UTC), NOW)
    assert mark["touched_count"] == 25 and len(mark["touched_by"]) == 20 and mark["touched_by"][0]["run"] == "r24"
