"""Команды справочника /api/v1/catalog (add-binding-catalog-edit): ревизии, правила, `_actions`, подтверждение."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.assembly.core_state import CoreStateStore, Member, members_in
from src.assembly.history_runs import HistoryRuns
from src.bot import control_views as views
from src.bot.catalog_commands import CatalogCommands, CoreNotReady, InstrumentRejected
from src.bot.catalog_view import CatalogView, CatalogViewError
from src.bot.launch_control import LaunchControl
from src.bot.sandbox_control import SandboxControl
from src.catalog.live import LiveCards, LiveCatalog
from src.catalog.store import CatalogStore, read_snapshot
from src.config import TIMEFRAMES
from src.data.export_api import MarketDataExportServer
from src.data.market_store import MarketDataStore
from src.history.report import MarketDataSync
from tests.unit.assembly.test_history_runs import FakeProcess, _request
from tests.unit.bot.test_catalog_api import CATALOG, NG_MEMBER, _contours
from tests.unit.bot.test_launch_control import CONTROL_KEY, _call, _problem
from tests.unit.bot.test_sandbox_api import FakeSupervisor
from tests.unit.clusters.test_report import _check

PROFILES = {"levels_rr": {"type": "levels_rr"}, "atr_trend": {"type": "atr_trend"},
            "pattern_targets": {"type": "pattern_targets"}}
STRATEGIES = frozenset({"macd_rsi_stoch", "flat_triangle", "levels", "harmonic_abcd"})
FILTERS = frozenset({"raw", "basic_levels", "triple_screen"})
SBER_FLAT = views.CATALOG_BINDINGS + "/share-sber-flat"


def _broker(kind, key):
    if key == "NOPE":
        raise InstrumentRejected("Брокер не подтвердил акцию NOPE: нет такого тикера или по ней не идут свечи.")
    if key == "LATE":
        raise CoreNotReady("Ядро не готово.")
    return {"name": key}


@pytest.fixture
def env(tmp_path):
    """Справочник ревизии 1: SBER и NG в составе эмуляции, BR в песочнице, SBER снят с песочницы;
    в журнале эмуляции открыта сделка BR и ждёт входа NG."""
    path = tmp_path / "core.sqlite3"
    core = CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(CATALOG, source="robot.toml")
    core.record_launch("emulation", "emulation", [NG_MEMBER.instrument], source="api", command="{}",
                       members=[NG_MEMBER])
    core.record_bindings("sandbox", "sandbox", add=[Member("future-br-macd", {"id": "future-br-macd"}),
                                                    Member("share-sber-flat", {"id": "share-sber-flat"})])
    core.record_bindings("sandbox", "sandbox", remove=["share-sber-flat"])

    def members(contour):
        desired = core.desired(contour)
        return () if desired is None else desired.members

    view = CatalogView(store=store, trading=_contours(tmp_path), members=members,
                       titles={"account": "Счёт"}, confirm={"account": "Счёт"})
    live = LiveCatalog(store, lambda: store.snapshot())
    notices = []
    commands = CatalogCommands(store=store, live=live, view=view, profiles=PROFILES, timeframes=tuple(TIMEFRAMES),
                               triple_screen_multiplier=5, default_timeframe="1h", members_in=members_in,
                               check_instrument=_broker, strategies=STRATEGIES, filters=FILTERS,
                               notices=lambda assignment: list(notices))
    return SimpleNamespace(core=core, store=store, view=view, live=live, commands=commands, path=path,
                           notices=notices, tmp_path=tmp_path)


def _run(env, method, path, body=None, expected=None):
    return env.commands.handle(method, path, body, expected)


def _refused(env, method, path, body=None, expected=None) -> CatalogViewError:
    with pytest.raises(CatalogViewError) as caught:
        _run(env, method, path, body, expected)
    return caught.value


def _names(items):
    return [item["name"] for item in items]


# --- привязки -------------------------------------------------------------------------
def test_create_draft_and_activate(env):
    status, payload, headers = _run(env, "POST", views.CATALOG_BINDINGS,
                                    {"instrument": {"type": "share", "key": "sber"}, "strategy": "macd_rsi_stoch",
                                     "management": "levels_rr", "filter": "raw", "priority": 4}, expected=1)
    assert status == 201 and headers["ETag"] == '"2"'
    assert headers["Location"] == "/api/v1/catalog/bindings/share-sber-macd_rsi_stoch-1h"
    _check(payload, {"$ref": "#/components/schemas/CatalogBindingCard"})
    # ТФ — инструмента (1h), фильтр и приоритет — из тела, статус — черновик.
    assert (payload["timeframe"], payload["filter"], payload["priority"], payload["status"]) == (
        "1h", "raw", 4, "draft")
    assert _names(payload["_actions"]) == ["edit", "copy", "activate", "archive"]
    assert payload["changes"][0]["source"] == "api" and payload["notices"] == []
    # Черновик не торгует: в снимке робота его нет.
    assert env.live.revision == 2 and "share-sber-macd_rsi_stoch-1h" not in env.live.current().index()

    env.notices.append("ТФ 1h ядро начнёт собирать после перезапуска робота")
    status, payload, headers = _run(env, "POST", payload["_actions"][2]["href"], {"status": "active"}, expected=2)
    assert status == 200 and payload["status"] == "active" and payload["revision"] == 2
    assert payload["notices"] == ["ТФ 1h ядро начнёт собирать после перезапуска робота"]
    assert "share-sber-macd_rsi_stoch-1h" in env.live.current().index()
    assert "share-sber-macd_rsi_stoch-1h" in LiveCards(env.live)


def test_create_rejections(env):
    assert _refused(env, "POST", views.CATALOG_BINDINGS, {"instrument": {"type": "share", "key": "SBER"},
                                                          "strategy": "flat_triangle"}).code == "INVALID_REQUEST"
    error = _refused(env, "POST", views.CATALOG_BINDINGS, {"instrument": {"type": "share", "key": "SBER"},
                                                           "strategy": "flat_triangle", "management": "no_such"})
    assert (error.status, error.code) == (422, "CATALOG_INVALID") and "no_such" in error.detail
    error = _refused(env, "POST", views.CATALOG_BINDINGS, {"id": "share-sber-flat",
                                                           "instrument": {"type": "share", "key": "SBER"},
                                                           "strategy": "flat_triangle", "management": "levels_rr"})
    assert (error.status, error.code) == (409, "CATALOG_EXISTS")
    error = _refused(env, "POST", views.CATALOG_BINDINGS, {"instrument": {"type": "share", "key": "GAZP"},
                                                           "strategy": "flat_triangle", "management": "levels_rr"})
    assert (error.status, error.code) == (404, "NOT_FOUND")
    error = _refused(env, "POST", views.CATALOG_BINDINGS, {"instrument": {"type": "share", "key": "SBER"},
                                                           "strategy": "flat_triangle", "management": "levels_rr"},
                     expected=9)
    assert (error.status, error.code) == (412, "REVISION_CHANGED")
    assert env.store.state().revision == 1


def test_update_settings_new_revision_and_base_is_immutable(env):
    status, payload, headers = _run(env, "PATCH", SBER_FLAT, {"filter": "raw", "management": "atr_trend"}, 1)
    assert status == 200 and headers["ETag"] == '"2"'
    assert (payload["filter"], payload["management"], payload["revision"]) == ("raw", "atr_trend", 2)
    change = payload["changes"][0]
    assert change["action"] == "update" and change["before"]["revision"] == 1 and change["after"]["revision"] == 2
    assert read_snapshot(env.path).binding("share-sber-flat").management == "atr_trend"
    # Ничего не меняющая правка — без новой ревизии.
    status, payload, headers = _run(env, "PATCH", SBER_FLAT, {"filter": "raw"})
    assert headers["ETag"] == '"2"' and payload["revision"] == 2
    error = _refused(env, "PATCH", SBER_FLAT, {"timeframe": "4h"})
    assert error.code == "CATALOG_INVALID" and "скопируйте" in error.detail
    assert _refused(env, "PATCH", SBER_FLAT, {}).code == "INVALID_REQUEST"
    error = _refused(env, "PATCH", views.CATALOG_BINDINGS + "/future-ng-macd", {"management": "pattern_targets"})
    assert error.code == "CATALOG_INVALID" and "Выходу «Цели фигуры» нужны" in error.detail


def test_copy_as_new_changes_base(env):
    status, payload, headers = _run(env, "POST", SBER_FLAT + "/copy", {"timeframe": "4h", "id": "share-sber-flat-4h"})
    assert status == 201 and headers["Location"].endswith("/share-sber-flat-4h")
    assert (payload["strategy"], payload["timeframe"], payload["priority"], payload["status"]) == (
        "flat_triangle", "4h", 5, "draft")
    assert payload["changes"][0]["message"] == "Копия привязки share-sber-flat"
    original, _ = env.view.get(SBER_FLAT, {})
    assert original["timeframe"] == "1h" and original["revision"] == 1


def test_confirm_required_for_account_member(env):
    env.core.record_bindings("account", "account", add=[Member("future-si-levels", {"id": "future-si-levels"})])
    path = views.CATALOG_BINDINGS + "/future-si-levels"
    card, _ = env.view.get(path, {})
    edit = next(item for item in card["_actions"] if item["name"] == "edit")
    assert edit["body"]["confirm"] is True and "«Счёт»" in edit["confirm"]
    error = _refused(env, "PATCH", path, {"priority": 3})
    assert (error.status, error.code) == (409, "CONFIRM_REQUIRED") and "confirm: true" in error.detail
    assert env.store.state().revision == 1
    status, payload, _ = _run(env, "PATCH", path, {"priority": 3, "confirm": True})
    assert status == 200 and payload["priority"] == 3
    # Песочница подтверждения не требует.
    status, _, _ = _run(env, "PATCH", views.CATALOG_BINDINGS + "/future-br-macd", {"priority": 1})
    assert status == 200


def test_archive_rules(env):
    # NG — в составе эмуляции по инструменту; BR — в песочнице и открыта в журнале эмуляции.
    # Эмуляция состав не держит (add-binding-catalog-emulation): снять и архивировать NG можно.
    # NG ждёт входа в эмуляции: черновик можно (вход снимет эмуляция), архив — нет.
    card, _ = env.view.get(views.CATALOG_BINDINGS + "/future-ng-macd", {})
    assert card["trades_in"] == ["emulation"]
    assert _names(card["_actions"]) == ["edit", "copy", "deactivate"]
    assert [item["name"] for item in card["_disabled"]] == ["archive"]
    env.core.record_bindings("sandbox", "sandbox", remove=["future-br-macd"])
    # Сделку эмуляции черновик не держит — её доведёт эмуляция; архив держит.
    card, _ = env.view.get(views.CATALOG_BINDINGS + "/future-br-macd", {})
    assert _names(card["_actions"]) == ["edit", "copy", "deactivate"]
    assert [(item["name"], item["reason"]) for item in card["_disabled"]] == [
        ("archive", "У привязки незакрытые сделки: Эмуляция — 1.")]
    error = _refused(env, "POST", views.CATALOG_BINDINGS + "/future-br-macd/archive", {})
    assert error.detail == "У привязки незакрытые сделки: Эмуляция — 1."
    status, payload, _ = _run(env, "POST", views.CATALOG_BINDINGS + "/future-br-macd/status", {"status": "draft"})
    assert status == 200 and payload["status"] == "draft"
    status, payload, _ = _run(env, "POST", views.CATALOG_BINDINGS + "/future-ng-macd/status", {"status": "draft"})
    assert status == 200 and payload["status"] == "draft"
    # share-sber-flat снята с песочницы, сделок нет — архив проходит.
    status, payload, _ = _run(env, "POST", SBER_FLAT + "/archive", None, expected=3)
    assert status == 200 and payload["status"] == "archived"
    assert _names(payload["_actions"]) == ["copy"] and payload["_disabled"] == []
    assert _refused(env, "PATCH", SBER_FLAT, {"priority": 1}).code == "CATALOG_CONFLICT"
    assert _refused(env, "POST", SBER_FLAT + "/status", {"status": "active"}).code == "CATALOG_CONFLICT"
    assert "share-sber-flat" not in env.live.current().index()
    assert LiveCards(env.live).reason("share-sber-flat") == "Привязка в архиве справочника."
    assert LiveCards(env.live, everything=True)["share-sber-flat"]["strategy"] == "flat_triangle"


def test_archive_refused_inside_transaction(env, monkeypatch):
    """Состав проверяется ещё раз в транзакции записи: привязку добавили после проверки журналов."""
    original = env.commands._refuse_in_use

    def late_member(binding_id, action):
        original(binding_id, action)
        env.core.record_bindings("sandbox", "sandbox", add=[Member(binding_id, {"id": binding_id})])

    monkeypatch.setattr(env.commands, "_refuse_in_use", late_member)
    error = _refused(env, "POST", SBER_FLAT + "/archive", {})
    assert error.code == "CATALOG_CONFLICT" and "Песочница" in error.detail
    assert env.store.state().revision == 1


def test_unreadable_journal_blocks_archive(env, tmp_path):
    from src.bot.trades_view import ContourTrades
    from tests.unit.bot.test_contour_trades_api import CATALOG as TRADE_CARDS

    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"garbage" * 200)
    env.view._trading["account"] = ContourTrades(base=views.ACCOUNT, journal=lambda: broken, catalog=TRADE_CARDS)
    error = _refused(env, "POST", SBER_FLAT + "/archive", {})
    assert "Журнал контура не читается (Счёт)" in error.detail


# --- инструменты ----------------------------------------------------------------------
def test_instruments(env):
    status, payload, headers = _run(env, "POST", views.CATALOG_INSTRUMENTS, {"type": "share", "key": "gazp"})
    assert status == 201 and headers["Location"] == "/api/v1/catalog/instruments/share/GAZP"
    _check(payload, {"$ref": "#/components/schemas/CatalogInstrumentCard"})
    assert payload["broker"] == {"name": "GAZP"} and payload["status"] == "active"
    assert _names(payload["_actions"]) == ["add-binding", "set-timeframe", "archive"]
    error = _refused(env, "POST", views.CATALOG_INSTRUMENTS, {"type": "share", "key": "NOPE"})
    assert (error.status, error.code) == (422, "INSTRUMENT_REJECTED")
    assert _refused(env, "POST", views.CATALOG_INSTRUMENTS, {"type": "share", "key": "LATE"}).status == 503
    assert _refused(env, "POST", views.CATALOG_INSTRUMENTS, {"type": "future", "key": "ZZ"}).code == "CATALOG_INVALID"
    assert _refused(env, "POST", views.CATALOG_INSTRUMENTS, {"type": "share", "key": "GAZP"}).code == "CATALOG_EXISTS"

    status, payload, _ = _run(env, "PATCH", views.CATALOG_INSTRUMENTS + "/share/GAZP", {"timeframe": "4h"})
    assert payload["timeframe"] == "4h"
    assert _refused(env, "PATCH", views.CATALOG_INSTRUMENTS + "/share/GAZP", {"timeframe": "2h"}).code == \
        "CATALOG_INVALID"
    card, _ = env.view.get(views.CATALOG_INSTRUMENTS + "/share/SBER", {})
    assert [item["name"] for item in card["_disabled"]] == ["archive"]
    status, payload, _ = _run(env, "POST", views.CATALOG_INSTRUMENTS + "/share/GAZP/archive", {})
    assert payload["status"] == "archived" and _names(payload["_actions"]) == ["restore"]
    assert _names(payload["_disabled"]) == ["add-binding"]
    status, payload, _ = _run(env, "POST", views.CATALOG_INSTRUMENTS + "/share/GAZP/restore", None)
    assert payload["status"] == "active"
    assert env.store.state().revision == 5


def test_summary_actions_and_edited(env):
    summary, _ = env.view.get(views.CATALOG, {})
    assert summary["edited"] is False and _names(summary["_actions"]) == ["add-instrument", "add-binding",
                                                                         "add-profile", "export", "import"]
    _run(env, "PATCH", SBER_FLAT, {"priority": 2})
    summary, revision = env.view.get(views.CATALOG, {})
    assert summary["edited"] is True and revision == 2
    _check(summary, {"$ref": "#/components/schemas/CatalogSummary"})


def test_unknown_routes(env):
    for method, path in (("POST", views.CATALOG), ("PUT", views.CATALOG_BINDINGS), ("POST", SBER_FLAT + "/bogus"),
                         ("PATCH", views.CATALOG_CHANGES)):
        assert _refused(env, method, path, {}).code == "NOT_FOUND"


# --- состав песочницы ------------------------------------------------------------------
def test_draft_is_refused_by_sandbox_with_reason(env):
    _run(env, "POST", views.CATALOG_BINDINGS, {"id": "share-sber-new", "instrument": {"type": "share", "key": "SBER"},
                                              "strategy": "flat_triangle", "management": "levels_rr"})
    control = SandboxControl(kind="sandbox", core_state=env.core, supervisor=FakeSupervisor(env.tmp_path / "sb"),
                             catalog=LiveCards(env.live))
    status, payload = control.change_bindings(("share-sber-new",), remove=False, mode="no_entries", expected=None)
    assert status == 422 and payload["rejections"] == [
        {"binding": "share-sber-new", "reason": "Привязка — черновик: в состав контура входят только активные."}]


# --- история с черновиком --------------------------------------------------------------
def _queue(env):
    FakeProcess.started = []
    return HistoryRuns(env.core, env.tmp_path, max_runs=2, version="7.1.0", heartbeat_timeout=30,
                       share_strategies={}, future_strategies={}, provider_factory=object,
                       prepare=lambda provider: (MarketDataSync(status="synchronized", snapshot_generation=1), 1, "ok"),
                       process_factory=FakeProcess, say=lambda text: None, catalog=env.live)


def test_history_run_with_draft(env):
    from dataclasses import replace

    _run(env, "POST", views.CATALOG_BINDINGS, {"id": "share-sber-new", "instrument": {"type": "share", "key": "SBER"},
                                              "strategy": "macd_rsi_stoch", "management": "levels_rr"})
    queue = _queue(env)
    status, payload = queue.submit(replace(_request("SBER"), drafts=("share-sber-new",)))
    assert status == 202 and payload["drafts"] == ["share-sber-new"] and payload["catalog_revision"] == 2
    assert [item["id"] for item in payload["bindings"]] == ["share-sber-flat", "share-sber-new"]
    _check(payload, {"$ref": "#/components/schemas/HistoryRun"})
    status, payload = queue.submit(replace(_request("SBER"), drafts=("share-sber-flat", "nope")))
    assert status == 422 and payload["code"] == "BINDINGS_REJECTED"
    assert [item["binding"] for item in payload["rejections"]] == ["share-sber-flat", "nope"]
    # Без черновиков — текущая ревизия справочника, черновика в связках нет.
    status, payload = queue.submit(_request("SBER"))
    assert [item["id"] for item in payload["bindings"]] == ["share-sber-flat"] and payload["drafts"] == []


def test_history_preflight_gets_draft_snapshot(env):
    from dataclasses import replace

    _run(env, "POST", views.CATALOG_BINDINGS, {"id": "share-sber-new", "instrument": {"type": "share", "key": "SBER"},
                                              "strategy": "macd_rsi_stoch", "management": "levels_rr"})
    seen = []

    def checker(request, provider, catalog=None):
        seen.append(None if catalog is None else sorted(catalog.index()))
        raise RuntimeError("стоп после проверки снимка")

    queue = _queue(env)
    queue._checker = checker
    status, _ = queue.preflight(replace(_request("SBER"), drafts=("share-sber-new",)))
    assert status == 500 and "share-sber-new" in seen[0]


# --- HTTP ------------------------------------------------------------------------------
@pytest.fixture
def server(env, tmp_path):
    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), "export-key", port=0,
                                 control=LaunchControl(reply_timeout=2), control_token=CONTROL_KEY)
    srv.catalog = env.view
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    yield srv
    srv.close()


def test_http_commands(server):
    status, payload, headers = _call(server, "PATCH", SBER_FLAT, CONTROL_KEY, body={"priority": 9}, if_match='"1"')
    assert status == 200 and headers["ETag"] == '"2"' and payload["priority"] == 9
    status, payload, headers = _call(server, "PATCH", SBER_FLAT, CONTROL_KEY, body={"priority": 8}, if_match='"1"')
    _problem(412, payload, headers, "REVISION_CHANGED")
    status, payload, headers = _call(server, "POST", views.CATALOG_BINDINGS, CONTROL_KEY,
                                     body={"instrument": {"type": "share", "key": "SBER"}, "strategy": "flat_triangle",
                                           "management": "levels_rr", "timeframe": "4h"})
    assert status == 201 and headers["Location"] == "/api/v1/catalog/bindings/share-sber-flat_triangle-4h"
    status, payload, headers = _call(server, "POST", views.CATALOG_BINDINGS + "/future-ng-macd/archive", CONTROL_KEY,
                                     body={})
    _problem(409, payload, headers, "CATALOG_CONFLICT")
    status, payload, headers = _call(server, "POST", views.CATALOG_BINDINGS, CONTROL_KEY, body=b"{bad")
    _problem(400, payload, headers, "INVALID_REQUEST")
    status, payload, headers = _call(server, "PATCH", views.EMULATION_TARGET, CONTROL_KEY, body={})
    _problem(404, payload, headers, "NOT_FOUND")


def test_draft_on_emulated_instrument_is_not_an_emulation_member(env):
    """Эмуляция торгует только активными привязками: черновик на её инструменте не «в составе» и архивируется."""
    _run(env, "POST", views.CATALOG_BINDINGS, {"id": "future-ng-new", "instrument": {"type": "future", "key": "NG"},
                                              "strategy": "flat_triangle", "management": "levels_rr"})
    card, _ = env.view.get(views.CATALOG_BINDINGS + "/future-ng-new", {})
    assert card["trades_in"] == [] and card["contours"][0]["member"] is None
    assert _names(card["_actions"]) == ["edit", "copy", "activate", "archive"] and card["_disabled"] == []
    status, payload, _ = _run(env, "POST", views.CATALOG_BINDINGS + "/future-ng-new/archive", {})
    assert status == 200 and payload["status"] == "archived"
