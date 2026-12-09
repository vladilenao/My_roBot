"""Перенос и копирование привязки между «Счётом» и «Счётом Финам» (add-finam-compare, решение 5).

Отдельной команды нет: копировать — ``POST …/bindings`` контура назначения; перенести — то же, затем
``POST …/bindings/remove`` источника с ``no_entries``. Отказ первого шага не меняет ни один состав.
"""

from __future__ import annotations

from src.assembly.core_state import CoreStateStore, Member
from src.bot.account_control import AccountControl
from tests.unit.bot.test_live_shared_binding import BINDING, NAMES
from tests.unit.bot.test_sandbox_api import FUTURES, SHARES, FakeSupervisor


def _contours(tmp_path, *, sandbox=(BINDING,), finam_orders=True):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    store.record_launch("sandbox", "sandbox", [], source="api", members=[Member(key, {
        "id": key, "instrument": "NG", "strategy": "macd_rsi_stoch", "timeframe": "15m"}) for key in sandbox])

    def make(kind, orders):
        supervisor = FakeSupervisor(tmp_path / "contours" / kind)
        supervisor.kind = kind
        return AccountControl(kind=kind, core_state=store, supervisor=supervisor, share_strategies=SHARES,
                              future_strategies=FUTURES, orders_enabled=orders, base=f"/api/v1/{kind}",
                              title=NAMES[kind])
    return store, make("account", True), make("finam", finam_orders)


def _members(store, kind):
    desired = store.desired(kind)
    return {} if desired is None else {m.key: (m.active, m.remove_mode) for m in desired.members}


def _add(control):
    return control.change_account_bindings((BINDING,), remove=False, mode="no_entries", confirm=False, expected=None)


def _remove(control):
    return control.change_account_bindings((BINDING,), remove=True, mode="no_entries", confirm=False, expected=None)


def test_copy_keeps_binding_in_both(tmp_path):
    store, account, finam = _contours(tmp_path)
    assert _add(account)[0] == 202
    assert _add(finam)[0] == 202                             # копировать: «Счёт» не тронут
    assert _members(store, "account") == {BINDING: (True, None)}
    assert _members(store, "finam") == {BINDING: (True, None)}


def test_move_leaves_source_without_entries(tmp_path):
    store, account, finam = _contours(tmp_path)
    assert _add(account)[0] == 202
    assert _add(finam)[0] == 202                             # перенести, шаг 1
    assert _remove(account)[0] == 202                        # шаг 2: новых входов нет, открытая сделка доводится
    assert _members(store, "account") == {BINDING: (False, "no_entries")}
    assert _members(store, "finam") == {BINDING: (True, None)}


def test_move_back_from_finam(tmp_path):
    store, account, finam = _contours(tmp_path)
    assert _add(finam)[0] == 202
    assert _add(account)[0] == 202 and _remove(finam)[0] == 202
    assert _members(store, "account")[BINDING] == (True, None)
    assert _members(store, "finam")[BINDING] == (False, "no_entries")


def test_outside_sandbox_copied(tmp_path):
    """Состав песочницы не нужен (add-launch-guard, решение 1): снятая из песочницы привязка копируется."""
    store, account, finam = _contours(tmp_path)
    assert _add(account)[0] == 202
    store.record_bindings("sandbox", "sandbox", remove=[BINDING])            # привязку сняли из песочницы
    assert _add(finam)[0] == 202
    assert _members(store, "account") == {BINDING: (True, None)} and _members(store, "finam") == {BINDING: (True, None)}


def test_refused_first_step_changes_nothing(tmp_path):
    store, account, finam = _contours(tmp_path)
    assert _add(account)[0] == 202
    status, payload = finam.change_account_bindings(("future-ng-unknown",), remove=False, mode="no_entries",
                                                    confirm=False, expected=None)
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    assert _members(store, "account") == {BINDING: (True, None)} and _members(store, "finam") == {}


def test_target_read_only_changes_nothing(tmp_path):
    store, account, finam = _contours(tmp_path, finam_orders=False)
    assert _add(account)[0] == 202
    status, payload = _add(finam)
    assert status == 409 and payload["code"] == "ACCOUNT_READ_ONLY"
    assert _members(store, "account") == {BINDING: (True, None)} and _members(store, "finam") == {}


def test_finam_comparison_link_by_description(tmp_path, monkeypatch):
    """Ссылка на сравнение — по описанию finam (сравнение «да») и только с заявками."""
    import run
    import src.config as config
    from src.broker_contour.contours import FINAM_CONTOUR

    # Заявки Финама — по умолчанию default.toml, а не по локальному robot.toml владельца.
    monkeypatch.setitem(config._CONFIG, "contours_finam_orders", False)

    store = CoreStateStore(tmp_path / "core.sqlite3")
    supervisor = FakeSupervisor(tmp_path / "contours" / "finam")
    supervisor.contour_id = supervisor.kind = "finam"
    finam = run._account_control(FINAM_CONTOUR, supervisor, store)
    assert finam.orders_enabled is False and "comparison" not in finam._links()
    on = AccountControl(kind="finam", core_state=store, supervisor=supervisor, share_strategies=SHARES,
                        future_strategies=FUTURES, orders_enabled=True, base="/api/v1/finam", title="Счёт Финам",
                        comparison=FINAM_CONTOUR.comparison)
    assert on._links()["comparison"] == {"href": "/api/v1/finam/comparison"}
