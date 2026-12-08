"""Ресурс /api/v1/catalog (add-binding-catalog-store): справочник только для чтения, «где торгуется»."""

from __future__ import annotations

import sqlite3

import pytest

from src.assembly.core_state import CoreStateStore, Member
from src.bot import control_views as views
from src.bot.catalog_view import CatalogView, CatalogViewError
from src.bot.launch_control import LaunchControl
from src.bot.trades_view import ContourTrades, TradesError
from src.catalog import BindingCatalog
from tests.unit.catalog.support import STARTER
from src.catalog.store import CatalogStore
from src.data.export_api import MarketDataExportServer
from src.data.market_store import MarketDataStore
from src.strategies.contracts import Assignment
from tests.unit.bot.test_contour_trades_api import CATALOG as TRADE_CARDS, _build
from tests.unit.bot.test_launch_control import CONTROL_KEY, EXPORT_KEY, _call, _problem
from tests.unit.clusters.test_report import _check


def _a(binding_id, strategy, timeframe, **kwargs):
    return Assignment(binding_id, strategy, kwargs.pop("management", "levels_rr"), timeframe=timeframe, **kwargs)


CATALOG = BindingCatalog.from_mappings(
    {"SBER": [_a("share-sber-flat", "flat_triangle", "1h", priority=5)]},
    {"NG": [_a("future-ng-macd", "macd_rsi_stoch", "15m", filter_profile="triple_screen", clusters="shadow")],
     "BR": [_a("future-br-macd", "macd_rsi_stoch", "4h")],
     "Si": [_a("future-si-levels", "levels", "1h", filter_profile="raw")]},
    timeframes={("share", "SBER"): "1h"}, profiles=STARTER.profiles)
NG_MEMBER = Member("uid-ng", {"ticker": "NGZ6", "short_name": "NG-12.26", "instrument_type": "future"},
                   {"name": "NG-12.26"})


def _contours(tmp_path):
    """Эмуляция с журналом (BR открыта, NG ждёт входа), песочница и «Счёт» без журналов."""
    emulation = tmp_path / "contours" / "emulation" / "trades.sqlite3"
    emulation.parent.mkdir(parents=True)
    _build(emulation)
    trading = {"emulation": ContourTrades(base=views.EMULATION, journal=lambda: emulation, catalog=TRADE_CARDS),
               "sandbox": ContourTrades(base=views.SANDBOX, journal=lambda: tmp_path / "none" / "trades.sqlite3",
                                        catalog=TRADE_CARDS),
               "account": ContourTrades(base=views.ACCOUNT, journal=lambda: None, catalog=TRADE_CARDS)}
    return trading


@pytest.fixture
def view(tmp_path):
    path = tmp_path / "core.sqlite3"
    core = CoreStateStore(path)
    CatalogStore(path).import_catalog(CATALOG, source="robot.toml")
    core.record_launch("emulation", "emulation", [NG_MEMBER.instrument], source="api", command="{}",
                       members=[NG_MEMBER])
    core.record_bindings("sandbox", "sandbox", add=[Member("future-br-macd", {"id": "future-br-macd"}),
                                                    Member("share-sber-flat", {"id": "share-sber-flat"})])
    core.record_bindings("sandbox", "sandbox", remove=["share-sber-flat"])

    def members(contour):
        desired = core.desired(contour)
        return () if desired is None else desired.members

    divergence = {"revision": 1, "edited": False,
                  "legacy_config": {"sections": ["[strategies.share.*]"], "migrated": False,
                                    "message": "Секции [strategies.share.*] в robot.toml игнорируются"}}
    return CatalogView(store=CatalogStore(path), trading=_contours(tmp_path), members=members,
                       divergence=lambda: divergence)


def _get(view, path, **query):
    return view.get(path, {key: [value] for key, value in query.items()})


# --- сделки по привязкам ------------------------------------------------------------
def test_binding_trades_counts_open_and_pending(tmp_path):
    path = tmp_path / "trades.sqlite3"
    _build(path)
    trading = ContourTrades(base=views.EMULATION, journal=lambda: path, catalog=TRADE_CARDS)
    assert trading.binding_trades() == {"future-br-macd": {"open": 1, "pending": 0},
                                        "future-ng-macd": {"open": 0, "pending": 1}}
    missing = ContourTrades(base=views.EMULATION, journal=lambda: tmp_path / "no.sqlite3", catalog=TRADE_CARDS)
    assert missing.binding_trades() is None


def test_binding_trades_broken_journal(tmp_path):
    path = tmp_path / "trades.sqlite3"
    path.write_bytes(b"not a database at all" * 100)
    with pytest.raises(TradesError) as caught:
        ContourTrades(base=views.EMULATION, journal=lambda: path, catalog=TRADE_CARDS).binding_trades()
    assert caught.value.code == "JOURNAL_UNAVAILABLE"


# --- ресурсы ------------------------------------------------------------------------
def test_summary(view):
    payload, revision = _get(view, views.CATALOG)
    assert revision == 1
    _check(payload, {"$ref": "#/components/schemas/CatalogSummary"})
    assert payload["instruments"] == {"active": 4, "archived": 0}
    assert payload["bindings"] == {"draft": 0, "active": 4, "archived": 0}
    assert payload["import_source"] == "robot.toml" and payload["_actions"] == []
    assert payload["legacy_config"]["sections"] == ["[strategies.share.*]"]
    assert set(payload["_links"]) == {"self", "instruments", "bindings", "profiles", "changes", "export", "import",
                                      "parts", "home"}


def test_instruments_and_filters(view):
    payload, _ = _get(view, views.CATALOG_INSTRUMENTS)
    _check(payload, {"$ref": "#/components/schemas/CatalogInstrumentList"})
    assert [(item["type"], item["key"], item["timeframe"]) for item in payload["items"]] == [
        ("share", "SBER", "1h"), ("future", "NG", None), ("future", "BR", None), ("future", "Si", None)]
    assert payload["items"][0]["counts"] == {"draft": 0, "active": 1, "archived": 0}
    assert payload["items"][0]["_links"]["self"] == {"href": "/api/v1/catalog/instruments/share/SBER"}
    assert [item["key"] for item in _get(view, views.CATALOG_INSTRUMENTS, type="future")[0]["items"]] == [
        "NG", "BR", "Si"]
    assert _get(view, views.CATALOG_INSTRUMENTS, status="archived")[0]["items"] == []


def test_instrument_card(view):
    payload, _ = _get(view, views.CATALOG_INSTRUMENTS + "/future/Si")
    _check(payload, {"$ref": "#/components/schemas/CatalogInstrumentCard"})
    assert [item["id"] for item in payload["bindings"]] == ["future-si-levels"]
    with pytest.raises(CatalogViewError) as caught:
        _get(view, views.CATALOG_INSTRUMENTS + "/share/Si")
    assert caught.value.code == "NOT_FOUND"


def test_bindings_where_traded(view):
    payload, _ = _get(view, views.CATALOG_BINDINGS)
    _check(payload, {"$ref": "#/components/schemas/CatalogBindingList"})
    rows = {item["id"]: item for item in payload["items"]}
    assert list(rows) == ["share-sber-flat", "future-ng-macd", "future-br-macd", "future-si-levels"]
    # NG — участник эмуляции, сделка ждёт входа; BR — в составе песочницы, открыта в журнале эмуляции.
    assert (rows["future-ng-macd"]["trades_in"], rows["future-ng-macd"]["open_trades"]) == (["emulation"], 1)
    assert (rows["future-br-macd"]["trades_in"], rows["future-br-macd"]["open_trades"]) == (["sandbox"], 1)
    assert (rows["share-sber-flat"]["trades_in"], rows["share-sber-flat"]["open_trades"]) == ([], 0)
    ng = rows["future-ng-macd"]
    assert (ng["filter"], ng["clusters"], ng["status"], ng["revision"], ng["catalog_revision"]) == (
        "triple_screen", "shadow", "active", 1, 1)
    assert ng["instrument"] == {"type": "future", "key": "NG"} and ng["_actions"] == []


def test_binding_filters(view):
    def ids(**query):
        return [item["id"] for item in _get(view, views.CATALOG_BINDINGS, **query)[0]["items"]]

    assert ids(type="share") == ["share-sber-flat"]
    assert ids(instrument="si") == ["future-si-levels"]
    assert ids(strategy="macd_rsi_stoch") == ["future-ng-macd", "future-br-macd"]
    assert ids(status="draft") == []
    for query in ({"status": "bogus"}, {"type": "bond"}, {"colour": "red"}, {"instrument": " "}):
        with pytest.raises(CatalogViewError) as caught:
            _get(view, views.CATALOG_BINDINGS, **query)
        assert caught.value.code == "INVALID_REQUEST"


def test_binding_card_contours_and_changes(view):
    payload, _ = _get(view, views.CATALOG_BINDINGS + "/share-sber-flat")
    _check(payload, {"$ref": "#/components/schemas/CatalogBindingCard"})
    assert payload["contours"] == [
        {"contour": "emulation", "member": None, "open": 0, "pending": 0, "journal": "ok"},
        {"contour": "sandbox", "member": "removed", "open": 0, "pending": 0, "journal": "missing"},
        {"contour": "account", "member": None, "open": 0, "pending": 0, "journal": "missing"}]
    assert [(item["action"], item["source"], item["revision"]) for item in payload["changes"]] == [
        ("create", "config", 1)]
    br, _ = _get(view, views.CATALOG_BINDINGS + "/future-br-macd")
    assert br["contours"][0] == {"contour": "emulation", "member": None, "open": 1, "pending": 0, "journal": "ok"}
    assert br["contours"][1]["member"] == "active"
    with pytest.raises(CatalogViewError) as caught:
        _get(view, views.CATALOG_BINDINGS + "/no-such")
    assert caught.value.code == "NOT_FOUND"


def test_unreadable_journal_is_marked(view, tmp_path):
    broken = tmp_path / "broken.sqlite3"
    broken.write_bytes(b"garbage" * 200)
    view._trading["account"] = ContourTrades(base=views.ACCOUNT, journal=lambda: broken, catalog=TRADE_CARDS)
    payload, _ = _get(view, views.CATALOG_BINDINGS + "/future-br-macd")
    assert payload["contours"][2] == {"contour": "account", "member": None, "open": None, "pending": None,
                                      "journal": "unavailable"}
    assert payload["open_trades"] == 1


def test_changes_paging(view):
    payload, _ = _get(view, views.CATALOG_CHANGES, limit="3")
    _check(payload, {"$ref": "#/components/schemas/CatalogChangeList"})
    assert [item["action"] for item in payload["items"]] == ["import", "create", "create"]
    earlier = payload["_links"]["earlier"]["href"]
    assert earlier == f"/api/v1/catalog/changes?limit=3&before={payload['items'][-1]['id']}"
    rest, _ = _get(view, views.CATALOG_CHANGES, before=str(payload["items"][-1]["id"]))
    assert len(rest["items"]) == 1 + 4 + 4 + 7 - 3 and "earlier" not in rest["_links"]   # + 7 профилей конфигурации
    assert [item["entity_id"] for item in _get(view, views.CATALOG_CHANGES, instrument="future:NG")[0]["items"]] == [
        "future:NG"]
    for query in ({"limit": "0"}, {"limit": "1001"}, {"before": "x"}, {"binding": "a", "instrument": "b"}):
        with pytest.raises(CatalogViewError):
            _get(view, views.CATALOG_CHANGES, **query)


def test_catalog_not_ready(tmp_path):
    view = CatalogView(store=CatalogStore(tmp_path / "core.sqlite3"), trading={}, members=lambda contour: ())
    with pytest.raises(CatalogViewError) as caught:
        _get(view, views.CATALOG)
    assert caught.value.code == "CATALOG_NOT_READY" and caught.value.status == 503


def test_draft_and_archived_are_listed(view, tmp_path):
    with sqlite3.connect(tmp_path / "core.sqlite3") as conn:
        conn.execute("UPDATE catalog_bindings SET status='draft' WHERE binding_id='future-si-levels'")
        conn.execute("UPDATE catalog_bindings SET status='archived' WHERE binding_id='share-sber-flat'")
    summary, _ = _get(view, views.CATALOG)
    assert summary["bindings"] == {"draft": 1, "active": 2, "archived": 1}
    assert [item["id"] for item in _get(view, views.CATALOG_BINDINGS, status="draft")[0]["items"]] == [
        "future-si-levels"]


# --- HTTP ----------------------------------------------------------------------------
@pytest.fixture
def catalog_server(view, tmp_path):
    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), EXPORT_KEY, port=0,
                                 control=LaunchControl(reply_timeout=2), control_token=CONTROL_KEY)
    srv.catalog = view
    srv.core_state = lambda: {"state": "ready", "catalog": {"revision": 1, "edited": False, "legacy_config": None}}
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    yield srv
    srv.close()


def test_http_routes_etag_and_schemas(catalog_server):
    routes = {views.CATALOG: "CatalogSummary", views.CATALOG_INSTRUMENTS: "CatalogInstrumentList",
              views.CATALOG_INSTRUMENTS + "/future/NG": "CatalogInstrumentCard",
              views.CATALOG_BINDINGS + "?status=active": "CatalogBindingList",
              views.CATALOG_BINDINGS + "/future-ng-macd": "CatalogBindingCard",
              views.CATALOG_CHANGES + "?binding=future-ng-macd": "CatalogChangeList"}
    for path, schema in routes.items():
        status, payload, headers = _call(catalog_server, "GET", path, CONTROL_KEY)
        assert status == 200 and headers["ETag"] == '"1"', path
        _check(payload, {"$ref": f"#/components/schemas/{schema}"}, path)


def test_http_errors_and_access(catalog_server):
    status, payload, headers = _call(catalog_server, "GET", views.CATALOG_BINDINGS + "/no-such", CONTROL_KEY)
    _problem(404, payload, headers, "NOT_FOUND")
    status, payload, headers = _call(catalog_server, "GET", views.CATALOG_BINDINGS + "?status=x", CONTROL_KEY)
    _problem(400, payload, headers, "INVALID_REQUEST")
    status, payload, headers = _call(catalog_server, "GET", views.CATALOG, EXPORT_KEY)
    _problem(401, payload, headers, "UNAUTHORIZED")
    # Правки через API нет до К2.
    for method in ("POST", "PUT"):
        status, payload, headers = _call(catalog_server, method, views.CATALOG_BINDINGS, CONTROL_KEY, body={})
        _problem(404, payload, headers, "NOT_FOUND")


def test_http_home_link_and_core(catalog_server):
    status, payload, _ = _call(catalog_server, "GET", views.HOME, CONTROL_KEY)
    assert status == 200 and payload["_links"]["catalog"] == {"href": "/api/v1/catalog"}
    status, payload, _ = _call(catalog_server, "GET", views.CORE, CONTROL_KEY)
    assert payload["catalog"] == {"revision": 1, "edited": False, "legacy_config": None}
    _check(payload["catalog"], {"$ref": "#/components/schemas/CoreCatalog"})


def test_http_without_catalog(tmp_path):
    srv = MarketDataExportServer(MarketDataStore(tmp_path / "market.sqlite3"), EXPORT_KEY, port=0,
                                 control=LaunchControl(reply_timeout=2), control_token=CONTROL_KEY)
    try:
        srv.start()
    except PermissionError:
        pytest.skip("Песочница не разрешает открыть loopback-сокет")
    try:
        status, payload, headers = _call(srv, "GET", views.CATALOG, CONTROL_KEY)
        _problem(404, payload, headers, "NOT_FOUND")
        assert "catalog" not in _call(srv, "GET", views.HOME, CONTROL_KEY)[1]["_links"]
    finally:
        srv.close()
