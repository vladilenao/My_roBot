"""Одна привязка торгует в нескольких живых контурах (add-finam-orders, решение 8): у «Счёта» и «Счёта Финам»
свои счёт и бюджет риска; состав песочницы для этого не нужен (add-launch-guard, решение 1)."""

from __future__ import annotations

from src.assembly.core_state import CoreStateStore, Member
from src.bot.account_control import AccountControl
from tests.unit.bot.test_sandbox_api import FUTURES, SHARES, FakeSupervisor

BINDING = "future-ng-macd"
NAMES = {"account": "Счёт", "finam": "Счёт Финам"}


def _pair(tmp_path, *, sandbox=(BINDING,)):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    store.record_launch("sandbox", "sandbox", [], source="api", members=[Member(key, {
        "id": key, "instrument": "NG", "strategy": "macd_rsi_stoch", "timeframe": "15m"}) for key in sandbox])

    def make(kind):
        supervisor = FakeSupervisor(tmp_path / "contours" / kind)
        supervisor.kind = kind
        return AccountControl(kind=kind, core_state=store, supervisor=supervisor, share_strategies=SHARES,
                              future_strategies=FUTURES, orders_enabled=True,
                              base=f"/api/v1/{kind}", title=NAMES[kind])
    return make("account"), make("finam")


def _add(control):
    return control.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False, expected=None)


def test_orders_field_visible_when_stopped(tmp_path):
    account, finam = _pair(tmp_path)
    assert account.view()["orders"] is True and finam.view()["orders"] is True


def test_same_binding_in_both_live_contours(tmp_path):
    account, finam = _pair(tmp_path)
    assert _add(account)[0] == 202
    assert _add(finam)[0] == 202


def test_start_with_binding_of_other_live_contour(tmp_path):
    account, finam = _pair(tmp_path)
    assert finam.put_account_target("on", (BINDING,), False, None)[0] == 202
    assert account.put_account_target("on", (BINDING,), False, None)[0] == 202
    assert account._supervisor.launched


def test_binding_outside_sandbox_accepted(tmp_path):
    _, finam = _pair(tmp_path, sandbox=("future-ng-other",))
    status, payload = _add(finam)
    assert status == 202 and [member["id"] for member in payload["members"]] == [BINDING]
