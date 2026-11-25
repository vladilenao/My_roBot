"""Одна привязка — один живой контур (add-finam-orders, решение 8): «Счёт» и «Счёт Финам» на общем ядре."""

from __future__ import annotations

import threading

from src.assembly.core_state import CoreStateStore, Member
from src.bot.account_control import AccountControl
from tests.unit.bot.test_sandbox_api import FUTURES, SHARES, FakeSupervisor

BINDING = "future-ng-macd"
NAMES = {"account": "Счёт", "finam": "Счёт Финам"}


def _pair(tmp_path, *, lock=None):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    store.record_launch("sandbox", "sandbox", [], source="api", members=[Member(BINDING, {
        "id": BINDING, "instrument": "NG", "strategy": "macd_rsi_stoch", "timeframe": "15m"})])
    lock = lock or threading.Lock()

    def active(kind):
        desired = store.desired(kind)
        return set() if desired is None else {m.key for m in desired.members if m.active}

    def make(kind):
        supervisor = FakeSupervisor(tmp_path / "contours" / kind)
        supervisor.kind = kind
        other = "finam" if kind == "account" else "account"
        return AccountControl(kind=kind, core_state=store, supervisor=supervisor, share_strategies=SHARES,
                              future_strategies=FUTURES, orders_enabled=True, sandbox_members=lambda: active("sandbox"),
                              base=f"/api/v1/{kind}", title=NAMES[kind],
                              other_live=lambda: {key: (other, NAMES[other]) for key in active(other)},
                              composition_lock=lock)
    return make("account"), make("finam")


def _reason(payload):
    return [item["reason"] for item in payload["rejections"]]


def test_orders_field_visible_when_stopped(tmp_path):
    account, finam = _pair(tmp_path)
    assert account.view()["orders"] is True and finam.view()["orders"] is True


def test_binding_on_account_refused_on_finam(tmp_path):
    account, finam = _pair(tmp_path)
    status, _ = account.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False,
                                                expected=None)
    assert status == 202
    status, payload = finam.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False,
                                                    expected=None)
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    assert _reason(payload) == ["Привязка уже торгует в контуре «Счёт»: одна привязка — один живой контур."]


def test_catalog_marks_other_live_contour(tmp_path):
    """Каталог состава отмечает, что привязка уже торгует в другом живом контуре: UI её не предлагает."""
    account, finam = _pair(tmp_path)
    account.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False, expected=None)
    card = next(item for item in finam.bindings()["available"] if item["id"] == BINDING)
    assert "account" in card["trades_in"]


def test_binding_on_finam_refused_on_account_start(tmp_path):
    account, finam = _pair(tmp_path)
    assert finam.put_account_target("on", (BINDING,), False, None)[0] == 202
    status, payload = account.put_account_target("on", (BINDING,), False, None)
    assert status == 422 and "«Счёт Финам»" in _reason(payload)[0]
    assert not account._supervisor.launched


def test_removed_binding_can_move(tmp_path):
    account, finam = _pair(tmp_path)
    account.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False, expected=None)
    assert account.change_account_bindings((BINDING,), remove=True, mode="no_entries", confirm=False,
                                           expected=None)[0] == 202
    assert finam.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False,
                                         expected=None)[0] == 202


def test_concurrent_commands_give_one_owner(tmp_path):
    """Проверка и запись — под общим замком: из двух одновременных команд проходит одна."""
    account, finam = _pair(tmp_path)
    barrier = threading.Barrier(2)
    results = {}

    def add(name, control):
        barrier.wait()
        results[name] = control.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False,
                                                        expected=None)[0]

    threads = [threading.Thread(target=add, args=item) for item in (("account", account), ("finam", finam))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(5)
    assert sorted(results.values()) == [202, 422]
