"""Запуск на счёте с правилом отключения (add-launch-guard): команды, хранение у участника, ответы API, процесс."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from src.assembly.core_state import CoreStateStore
from src.bot import control_views as views
from src.bot.account_control import NO_DRIFT, AccountControl, parse_account_bindings, parse_account_target
from src.bot.binding_stats import BindingStats
from src.bot.launch_control import BadCommand
from src.bot.trades_view import JournalOutcomes
from src.broker_contour.drift import DriftWatch
from src.broker_contour.store import BrokerStore
from tests.unit.bot.test_binding_stats import TITLES, WHERE, _Contour, _contours, _History, _run, _t
from tests.unit.bot.test_sandbox_api import FUTURES, SHARES, FakeSupervisor
from tests.unit.clusters.test_report import _check

UTC = timezone.utc
NG = "future-ng-macd"
MAIN = [_t(f"h{i}", r, 1 + i) for i, r in enumerate(["1", "-1", "0.5", "2", "-1", "0.4"])]
SHORT = [_t("x1", "1", 2), _t("x2", "-1", 3)]
NOW = datetime(2026, 11, 2, tzinfo=UTC)


def _finam(tmp_path, closed=None, runs=None, now=NOW):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    supervisor = FakeSupervisor(tmp_path / "contours" / "finam")
    supervisor.kind = "finam"
    history = _History(runs if runs is not None else [_run("20261110-090000", {NG: MAIN}, bindings=(NG,)),
                                                      _run("20261120-090000", {NG: SHORT}, bindings=(NG,))])
    control = AccountControl(kind="finam", core_state=store, supervisor=supervisor, share_strategies=SHARES,
                             future_strategies=FUTURES, orders_enabled=True, base=views.FINAM, title="Счёт Финам",
                             trades=_Contour(views.FINAM, closed if closed is not None else {}),
                             drift_base=BindingStats(trading={}, titles={}, history=history).drift_baseline,
                             clock=lambda: now)
    return control, store


def _add(control, drift=NO_DRIFT, ids=(NG,)):
    return control.change_account_bindings(ids, remove=False, mode="no_entries", confirm=False, expected=None,
                                           drift=drift)


def _rule(store, key=NG):
    return {member.key: member.drift for member in store.desired("finam").members}[key]


# --- разбор тел -----------------------------------------------------------------
def test_parse_drift_fields():
    assert parse_account_bindings({"bindings": [NG]}, remove=False)[3] is NO_DRIFT
    assert parse_account_bindings({"bindings": [NG], "drift": None}, remove=False)[3] is None
    assert parse_account_bindings({"bindings": [NG], "drift": {}}, remove=False)[3] == {"min_trades": 30, "run": None}
    assert parse_account_target({"mode": "on", "bindings": [NG], "drift": {"min_trades": 40}})[3] == \
        {"min_trades": 40, "run": None}


@pytest.mark.parametrize("body", [
    {"bindings": [NG], "drift": {"min_trades": 5}},
    {"bindings": [NG], "drift": {"min_trades": 501}},
    {"bindings": [NG], "drift": {"min_trades": True}},
    {"bindings": [NG], "drift": {"min_trades": 30, "max_dd": 1.5}},
    {"bindings": [NG], "drift": "30"},
    {"bindings": [NG], "drift": {"run": ""}},
])
def test_parse_drift_bad(body):
    with pytest.raises(BadCommand):
        parse_account_bindings(body, remove=False)


def test_parse_target_drift_needs_bindings():
    with pytest.raises(BadCommand):
        parse_account_target({"mode": "on", "drift": {}})
    with pytest.raises(BadCommand):
        parse_account_target({"mode": "no_entries", "drift": {}})
    with pytest.raises(BadCommand):
        parse_account_bindings({"bindings": [NG], "mode": "no_entries", "drift": {}}, remove=True)


# --- запись правила -----------------------------------------------------------------
def test_default_rule_on_add(tmp_path):
    control, store = _finam(tmp_path)
    status, payload = _add(control)
    assert status == 202
    rule = _rule(store)
    assert rule["min_trades"] == 30 and rule["since"] == "2026-11-02T00:00:00Z"
    assert rule["baseline"]["run"] == "20261110-090000" and rule["baseline"]["trades_with_r"] == 6   # главный прогон
    member = payload["members"][0]
    assert member["drift"]["state"] == "collecting" and member["drift"]["baseline"] == rule["baseline"]
    _check(payload, {"$ref": "#/components/schemas/BindingsView"})


def test_own_threshold_and_run(tmp_path):
    control, store = _finam(tmp_path)
    assert _add(control, {"min_trades": 40, "run": "20261120-090000"})[0] == 202
    rule = _rule(store)
    assert rule["min_trades"] == 40 and rule["baseline"]["run"] == "20261120-090000"


def test_no_rule(tmp_path):
    control, store = _finam(tmp_path)
    status, payload = _add(control, None)
    assert status == 202 and _rule(store) is None and payload["members"][0]["drift"] is None


def test_foreign_run_rejected(tmp_path):
    control, store = _finam(tmp_path)
    status, payload = _add(control, {"min_trades": 30, "run": "20261122-185948"})
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    assert payload["rejections"][0]["binding"] == NG and "20261122-185948" in payload["rejections"][0]["reason"]
    assert store.desired("finam") is None or not store.desired("finam").members


def test_no_history_gives_no_baseline(tmp_path):
    control, store = _finam(tmp_path, runs=[])
    assert _add(control)[0] == 202
    assert _rule(store)["baseline"] is None
    assert control.bindings()["members"][0]["drift"]["state"] == "no_baseline"


def test_replace_rule_keeps_revision(tmp_path):
    control, store = _finam(tmp_path)
    _add(control)
    revision = store.desired("finam").generation
    later, _ = _finam(tmp_path, now=datetime(2026, 12, 1, tzinfo=UTC))
    status, payload = _add(later, {"min_trades": 40, "run": None})
    assert status == 200 and payload["revision"] == revision
    assert _rule(store)["min_trades"] == 40 and _rule(store)["since"] == "2026-12-01T00:00:00Z"
    # Без поля drift повтор ничего не меняет.
    assert _add(later)[0] == 200 and _rule(store)["min_trades"] == 40


def test_baseline_fixed_at_launch(tmp_path):
    control, store = _finam(tmp_path)
    _add(control)
    bigger = [_t(f"n{i}", "-0.2", 1 + i) for i in range(20)]
    control._drift_base = BindingStats(trading={}, titles={}, history=_History(
        [_run("20261110-090000", {NG: MAIN}, bindings=(NG,)), _run("20261201-090000", {NG: bigger}, bindings=(NG,))]
    )).drift_baseline
    assert control.bindings()["members"][0]["drift"]["baseline"]["run"] == "20261110-090000"


def test_launch_keeps_rules_of_staying_members(tmp_path):
    control, store = _finam(tmp_path)
    assert control.put_account_target("on", (NG,), False, None, drift={"min_trades": 50, "run": None})[0] == 202
    assert _rule(store)["min_trades"] == 50
    # Повторный запуск прежним составом (``PUT …/target`` без ``bindings``) пишет участников заново — правило остаётся.
    store.record_launch("finam", "finam", [], members=list(store.desired("finam").members))
    assert _rule(store)["min_trades"] == 50
    store.record_launch("finam", "finam", [], members=list(store.desired("finam").members),
                        drift={NG: None}, replace_drift=True)
    assert _rule(store) is None


def test_readd_after_removal_gets_new_rule(tmp_path):
    control, store = _finam(tmp_path)
    _add(control, {"min_trades": 50, "run": None})
    control.change_account_bindings((NG,), remove=True, mode="no_entries", confirm=False, expected=None)
    assert _add(control)[0] == 202 and _rule(store)["min_trades"] == 30


# --- срабатывание в ответах -----------------------------------------------------------
LOSSES = {NG: [_t(f"f{i}", "-1", 3 + i) for i in range(10)]}


def test_triggered_in_bindings_and_summary(tmp_path):
    control, store = _finam(tmp_path, closed=LOSSES)
    _add(control, {"min_trades": 10, "run": None})
    drift = control.bindings()["members"][0]["drift"]
    assert drift["state"] == "triggered" and drift["live"]["trades_with_r"] == 10
    _check(drift, {"$ref": "#/components/schemas/Drift"})
    summary = control.summary()
    assert summary["drift_triggered"] == [{"binding": NG, "triggered_at": drift["triggered_at"]}]
    control.change_account_bindings((NG,), remove=True, mode="no_entries", confirm=False, expected=None)
    assert control.summary()["drift_triggered"] == []                       # снятая привязка — не на «Обзоре»


def test_unreadable_journal(tmp_path):
    control, _ = _finam(tmp_path)
    _add(control)
    control._trades = _Contour(views.FINAM, broken=True)
    assert control.bindings()["members"][0]["drift"]["state"] is None
    assert control.summary()["drift_triggered"] == []


def test_stage_drift_in_binding_stats():
    rule = {"min_trades": 10, "since": "2026-11-01T00:00:00Z", "baseline": {
        "run": "r", "from": None, "to": None, "trades_with_r": 6, "mean_r": "0.32", "mean_r_low": "-0.20",
        "mean_r_high": "0.84"}}
    stats = BindingStats(trading=_contours(), titles=TITLES, history=_History([_run("20261110-090000")]),
                         drift=lambda contour: {"finam": {"future-br-macd": rule}, "account": {}}.get(contour))
    payload = stats.binding("future-br-macd", {"strategy": "macd_rsi_stoch"}, WHERE, {})
    by_stage = {stage["stage"]: stage for stage in payload["stages"]}
    assert by_stage["finam"]["drift"]["state"] == "collecting"
    assert by_stage["account"]["drift"] is None
    assert all("drift" not in by_stage[key] for key in ("history", "emulation", "sandbox"))


# --- процесс контура ------------------------------------------------------------------
class _Notes:
    def __init__(self):
        self.sent = []

    def __call__(self, binding, *, text, triggered_at):
        self.sent.append((binding, text, triggered_at))


def _watch(tmp_path, notes, monkeypatch, closed):
    monkeypatch.setattr("src.bot.trades_view.read_outcomes",
                        lambda path, ids: JournalOutcomes(closed={k: v for k, v in closed.items() if k in ids}, open={}))
    return DriftWatch(core_db=tmp_path / "core.sqlite3", contour_id="finam", journal=tmp_path / "trades.sqlite3",
                      store=BrokerStore(tmp_path / "broker.sqlite3"), title="Счёт Финам", notify=notes,
                      clock=lambda: NOW)


def test_process_notifies_once(tmp_path, monkeypatch):
    control, _ = _finam(tmp_path)
    _add(control, {"min_trades": 10, "run": None})
    notes = _Notes()
    assert _watch(tmp_path, notes, monkeypatch, LOSSES).check() == [NG]
    assert _watch(tmp_path, notes, monkeypatch, LOSSES).check() == []        # перезапуск процесса — без повтора
    binding, text, at = notes.sent[0]
    assert len(notes.sent) == 1 and binding == NG and "«Счёте Финам»" in text and at is not None
    later, _ = _finam(tmp_path, now=datetime(2026, 11, 2, 1, tzinfo=UTC))
    _add(later, {"min_trades": 10, "run": None})                              # новое правило — новое сообщение
    assert _watch(tmp_path, notes, monkeypatch, LOSSES).check() == [NG] and len(notes.sent) == 2


def test_process_quiet_without_trigger(tmp_path, monkeypatch):
    control, _ = _finam(tmp_path)
    _add(control)
    notes = _Notes()
    assert _watch(tmp_path, notes, monkeypatch, LOSSES).check() == [] and notes.sent == []


def test_telegram_text():
    from src.events.event import Event
    from src.notifier.telegram_templates import render_broker_account

    event = Event.broker_account("drift", contour="finam", account="…1234", event_id="e1", binding=NG,
                                 text="Правило отключения сработало на 30-й сделке.", triggered_at="2026-11-05T12:00:00Z")
    text = render_broker_account(event)
    assert "Правило отключения" in text and NG in text and "ничего не выключает" in text
