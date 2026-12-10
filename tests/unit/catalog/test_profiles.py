"""Профили управления и фильтры в справочнике (add-binding-catalog-profiles): проверки, хранилище, команды API,
подхват ревизии контурами, тип профиля в сопровождении."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from types import SimpleNamespace

import pytest

from src.assembly.contour import _Roster
from src.assembly.core_state import CoreStateStore, Member, members_in
from src.bot import control_views as views
from src.bot.catalog_commands import CatalogCommands
from src.bot.catalog_view import CatalogView, CatalogViewError
from src.catalog import BindingCatalog, CatalogError
from src.catalog.live import CatalogFollower, LiveCatalog, journal_lines, profiled_bindings, replace_assignments
from src.catalog.model import FILTER, MANAGEMENT, CatalogProfile, catalog_from_payload, catalog_payload
from src.catalog.store import CatalogRefused, CatalogStore, read_snapshot
from src.catalog.validation import check_profile, validate_catalog
from src.config import TIMEFRAMES
from tests.unit.catalog.support import MANAGEMENT_PROFILES as TRADE_MANAGEMENT_PROFILES
from tests.unit.catalog.support import STARTER as BINDING_CATALOG
from tests.unit.catalog.support import TRIPLE_SCREEN as TRIPLE_SCREEN_PARAMS
from src.decision import filters
from src.decision.filters.triple_screen import TripleScreenParams
from src.history.warmup import binding_requirements
from src.strategies.contracts import Assignment
from src.trade_management.models import ProfileSnapshot
from src.trade_management.pipeline import build_profile_snapshot
from tests.unit.bot.test_catalog_api import CATALOG, _contours
from tests.unit.clusters.test_report import _check

MACD = Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", "triple_screen", timeframe="15m")
FLAT = Assignment("future-ng-flat", "flat_triangle", "atr_trend", timeframe="1h")
SMALL = BindingCatalog.from_mappings({}, {"NG": [MACD, FLAT]}, profiles=BINDING_CATALOG.profiles)
PROFILE = views.CATALOG_PROFILES + "/management/levels_rr"


def _store(tmp_path, catalog=SMALL) -> CatalogStore:
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(catalog, source="robot.toml")
    return store


def _validate(kind):
    return lambda row, users: check_profile(kind, row.name, row.profile_type, row.parameters)


# --- профили конфигурации и снимок ------------------------------------------------------
def test_starter_profiles_equal_the_running_parameters():
    """Профили стартового набора — ровно то, чем робот торговал до К4 (прежние вшитые дефолты)."""
    assert BINDING_CATALOG.management_profiles() == TRADE_MANAGEMENT_PROFILES
    assert BINDING_CATALOG.triple_screens() == {"triple_screen": TRIPLE_SCREEN_PARAMS}
    assert BINDING_CATALOG.filter_profiles()["basic_levels"] == ("basic_levels", {})
    assert BINDING_CATALOG.profile_versions() == {name: 1 for name in TRADE_MANAGEMENT_PROFILES}
    assert BindingCatalog().profiles == () and BindingCatalog().management_profiles() == {}


def test_payload_keeps_profiles_and_old_payload_has_none():
    catalog = BindingCatalog(SMALL.instruments, 5, (CatalogProfile(MANAGEMENT, "levels_rr", "levels_rr",
                                                                   {"type": "levels_rr", "target_R": [1.0]}, 3),))
    again = catalog_from_payload(catalog_payload(catalog))
    assert again == catalog and again.profile_versions() == {"levels_rr": 3}
    old = catalog_payload(catalog)
    old.pop("profiles")
    assert catalog_from_payload(old).profiles == ()     # профили прогона до К4 — из базы (run._history_catalog)


# --- проверки ---------------------------------------------------------------------------
def test_named_profile_of_known_type():
    params = check_profile(MANAGEMENT, "levels_rr_wide", "levels_rr", {"target_R": [1.5, 3.0], "shares": [0.5, 0.5]})
    assert params["type"] == "levels_rr" and params["min_be_r"] == 1.5
    with pytest.raises(CatalogError, match="target_R должен возрастать"):
        check_profile(MANAGEMENT, "levels_rr_wide", "levels_rr", {"target_R": [3.0, 1.5], "shares": [0.5, 0.5]})
    with pytest.raises(CatalogError, match="незнакомые ключи"):
        check_profile(MANAGEMENT, "x_wide", "ma_cloud", {"ma_fast_period": 5, "ma_slow_period": 9, "window": 3})
    with pytest.raises(CatalogError, match="неизвестный тип"):
        check_profile(MANAGEMENT, "x_wide", "trailing", {})
    with pytest.raises(CatalogError, match="Имя профиля"):
        check_profile(MANAGEMENT, "Levels RR", "levels_rr", {})


def test_filter_profiles():
    assert check_profile(FILTER, "triple_screen_m4", "triple_screen", {"multiplier": 4})["multiplier"] == 4
    assert check_profile(FILTER, "triple_screen_m4", "triple_screen", {})["macd_fast"] == 12
    assert check_profile(FILTER, "trend", "basic_levels", {}) == {}
    with pytest.raises(CatalogError, match="без параметров"):
        check_profile(FILTER, "trend", "basic_levels", {"multiplier": 4})
    with pytest.raises(CatalogError, match="множитель ТФ"):
        check_profile(FILTER, "triple_screen_m1", "triple_screen", {"multiplier": 1})


def test_catalog_validation_uses_its_own_profiles():
    named = Assignment("future-ng-wide", "flat_triangle", "levels_rr_wide", "screen_m8", timeframe="1d")
    profiles = (*BINDING_CATALOG.profile_list(),
                CatalogProfile(MANAGEMENT, "levels_rr_wide", "levels_rr", {"type": "levels_rr"}),
                CatalogProfile(FILTER, "screen_m8", "triple_screen", {"multiplier": 8}))
    catalog = BindingCatalog.from_mappings({}, {"NG": [named]}, profiles=profiles)
    # 1d × 8 выводит старший ТФ за лестницу — привязка несовместима с фильтром своего множителя.
    with pytest.raises(CatalogError, match="«Старшие ТФ» с множителем 8 .* рабочего 1d"):
        validate_catalog(catalog, timeframes=tuple(TIMEFRAMES), path="core.sqlite3")
    validate_catalog(BindingCatalog.from_mappings({}, {"NG": [replace(named, timeframe="5m")]}, profiles=profiles),
                     timeframes=tuple(TIMEFRAMES), path="core.sqlite3")
    with pytest.raises(CatalogError, match="неизвестный фильтр"):
        validate_catalog(BindingCatalog.from_mappings({}, {"NG": [replace(named, filter_profile="gone")]},
                                                      profiles=profiles), timeframes=tuple(TIMEFRAMES), path="x")


def test_requirements_follow_the_binding_filter_params():
    from src.strategies.registry import get_strategy
    from src.assembly.contour import _strategy_map

    strategy = get_strategy("macd_rsi_stoch", _strategy_map()["macd_rsi_stoch"])
    binding = replace(MACD, filter_profile="screen_m3")
    screens = {"screen_m3": TripleScreenParams(multiplier=3)}
    assert set(binding_requirements(binding, strategy, TRADE_MANAGEMENT_PROFILES, screens, tuple(TIMEFRAMES))) == {
        "15m", "1h", "4h"}
    assert set(binding_requirements(MACD, strategy, TRADE_MANAGEMENT_PROFILES, TRIPLE_SCREEN_PARAMS,
                                    tuple(TIMEFRAMES))) == {"15m", "4h", "1d"}


# --- хранилище ---------------------------------------------------------------------------
def test_import_into_k3_database_rebuilds_journal(tmp_path):
    store = _store(tmp_path)
    path = store.path
    with sqlite3.connect(path) as conn:          # база К3: без профилей, журнал без их сущностей
        conn.execute("DROP TABLE catalog_profiles")
        conn.execute("DELETE FROM catalog_changes WHERE entity IN ('management', 'filter', 'strategy')")
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE name='catalog_changes'").fetchone()[0]
        conn.execute("DROP INDEX catalog_changes_entity")
        conn.execute("ALTER TABLE catalog_changes RENAME TO old")
        conn.execute(sql.replace(", 'management', 'filter', 'strategy'", ""))
        conn.execute("INSERT INTO catalog_changes SELECT * FROM old")
        conn.execute("DROP TABLE old")
    assert read_snapshot(path).profiles == ()
    rows = len(CatalogStore(path).changes(limit=1000))
    CoreStateStore(path)                         # перестройка журнала при открытии
    outcome = CatalogStore(path).import_catalog(SMALL, source="robot.toml")
    assert (outcome.imported, outcome.revision, outcome.profiles) == (False, 2, 9)
    changes = CatalogStore(path).changes(limit=1000)
    assert len(changes) == rows + 1 + 9 and changes[0]["message"] == "Импорт профилей из конфигурации robot.toml"
    snapshot = read_snapshot(path)
    assert snapshot.revision == 2 and snapshot.management_profiles() == TRADE_MANAGEMENT_PROFILES
    assert snapshot.profiles == BINDING_CATALOG.profiles
    assert CatalogStore(path).import_catalog(SMALL, source="robot.toml").profiles == 0


def test_profile_commands_revisions_and_journal(tmp_path):
    store = _store(tmp_path)
    validate = _validate(MANAGEMENT)
    write = store.create_profile(MANAGEMENT, "levels_rr_wide", "levels_rr",
                                 {"target_R": [1.5, 3.0], "shares": [0.5, 0.5]}, validate=validate, expected=1)
    assert write.revision == 2 and write.item.revision == 1 and write.item.parameters["type"] == "levels_rr"
    with pytest.raises(CatalogRefused) as caught:
        store.create_profile(MANAGEMENT, "levels_rr_wide", "levels_rr", {}, validate=validate)
    assert caught.value.code == "CATALOG_EXISTS"
    write = store.update_profile(MANAGEMENT, "levels_rr_wide", {**write.item.parameters, "target_R": [2.0, 4.0]},
                                 validate=validate)
    assert (write.revision, write.item.revision, write.changed) == (3, 2, True)
    assert store.changes(entity=MANAGEMENT, entity_id="levels_rr_wide")[0]["message"] == \
        "Ревизия 1 → 2: target_R [1.5, 3.0] → [2.0, 4.0]"
    same = store.update_profile(MANAGEMENT, "levels_rr_wide", dict(write.item.parameters), validate=validate)
    assert not same.changed and same.revision == 3
    # Привязка на новом профиле; архив профиля с привязкой — отказ, без неё — можно.
    store.create_binding(instrument_type="future", key="NG", strategy="levels", timeframe="1h",
                         management="levels_rr_wide", filter_profile="raw", priority=0, clusters="off",
                         status="draft", binding_id="future-ng-wide", default_timeframe="1h",
                         validate=lambda assignment: None)
    with pytest.raises(CatalogRefused, match="future-ng-wide") as caught:
        store.set_profile_status(MANAGEMENT, "levels_rr_wide", "archived")
    assert caught.value.code == "CATALOG_CONFLICT"
    store.set_binding_status("future-ng-wide", "archived")
    archived = store.set_profile_status(MANAGEMENT, "levels_rr_wide", "archived")
    assert archived.item.status == "archived" and archived.item.revision == 3
    assert read_snapshot(store.path).profile(MANAGEMENT, "levels_rr_wide") is None
    with pytest.raises(CatalogRefused, match="в архиве"):
        store.update_profile(MANAGEMENT, "levels_rr_wide", {}, validate=validate)
    # Архивный профиль нельзя указать в привязке.
    with pytest.raises(CatalogRefused, match="в архиве") as caught:
        store.update_binding("future-ng-flat", {"management": "levels_rr_wide"}, validate=lambda assignment: None)
    assert caught.value.code == "CATALOG_INVALID"
    assert store.set_profile_status(MANAGEMENT, "levels_rr_wide", "active").item.status == "active"


# --- API ---------------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path):
    path = tmp_path / "core.sqlite3"
    core = CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(CATALOG, source="robot.toml")

    def members(contour):
        desired = core.desired(contour)
        return () if desired is None else desired.members

    view = CatalogView(store=store, trading=_contours(tmp_path), members=members, titles={"account": "Счёт"},
                       confirm={"account": "Счёт"})
    live = LiveCatalog(store, lambda: store.snapshot())
    commands = CatalogCommands(store=store, live=live, view=view, timeframes=tuple(TIMEFRAMES),
                               default_timeframe="1h", members_in=members_in,
                               strategies=frozenset({"macd_rsi_stoch", "flat_triangle", "levels", "harmonic_abcd"}))
    return SimpleNamespace(core=core, store=store, view=view, live=live, commands=commands)


def _run(env, method, path, body=None, expected=None):
    return env.commands.handle(method, path, body, expected)


def _refused(env, method, path, body=None, expected=None) -> CatalogViewError:
    with pytest.raises(CatalogViewError) as caught:
        _run(env, method, path, body, expected)
    return caught.value


def test_profiles_resource(env):
    payload, revision = env.view.get(views.CATALOG_PROFILES, {})
    _check(payload, {"$ref": "#/components/schemas/CatalogProfileList"})
    assert [(item["kind"], item["name"]) for item in payload["items"]] == [
        ("management", "levels_rr"), ("management", "atr_trend"), ("management", "ma_cloud"),
        ("management", "pattern_targets"), ("management", "cluster_exits"), ("filter", "raw"), ("filter", "basic_levels"), ("filter", "triple_screen"),
        ("strategy", "cluster_reversal")]
    levels = payload["items"][0]
    assert levels["counts"] == {"draft": 0, "active": 4, "archived": 0} and "type" not in levels["parameters"]
    assert [item["name"] for item in levels["_actions"]] == ["edit", "copy"]
    assert "ссылаются привязки (4)" in levels["_disabled"][0]["reason"]
    raw = next(item for item in payload["items"] if item["name"] == "raw")
    assert raw["counts"]["active"] == 1 and raw["parameters"] == {}
    card, _ = env.view.get(PROFILE, {})
    _check(card, {"$ref": "#/components/schemas/CatalogProfileCard"})
    assert [item["id"] for item in card["bindings"]] == ["share-sber-flat", "future-ng-macd", "future-br-macd",
                                                         "future-si-levels"]
    assert card["changes"][0]["entity"] == "management" and card["changes"][0]["source"] == "config"
    summary, _ = env.view.get(views.CATALOG, {})
    assert summary["profiles"] == {"management": {"active": 5, "archived": 0}, "filter": {"active": 3, "archived": 0},
                                  "strategy": {"active": 1, "archived": 0}}
    binding, _ = env.view.get(views.CATALOG_BINDINGS + "/future-ng-macd", {})
    assert binding["_links"]["filter"] == {"href": views.CATALOG_PROFILES + "/filter/triple_screen"}
    filtered, _ = env.view.get(views.CATALOG_BINDINGS, {"filter": ["raw"]})
    assert [item["id"] for item in filtered["items"]] == ["future-si-levels"]
    changes, _ = env.view.get(views.CATALOG_CHANGES, {"profile": ["filter:raw"]})
    assert [item["entity_id"] for item in changes["items"]] == ["raw"]
    with pytest.raises(CatalogViewError):
        env.view.get(views.CATALOG_CHANGES, {"profile": ["levels_rr"]})


def test_copy_switch_binding_and_archive(env):
    status, payload, headers = _run(env, "POST", PROFILE + "/copy",
                                    {"name": "levels_rr_wide", "parameters": {"target_R": [1.5, 3.0]}}, expected=1)
    assert status == 201 and headers["Location"] == views.CATALOG_PROFILES + "/management/levels_rr_wide"
    assert headers["ETag"] == '"2"' and payload["parameters"]["target_R"] == [1.5, 3.0]
    assert payload["parameters"]["buffer_ticks"] == 1 and payload["changes"][0]["message"] == "Копия профиля levels_rr"
    _check(payload, {"$ref": "#/components/schemas/CatalogProfileCard"})
    assert [item["name"] for item in payload["_actions"]] == ["edit", "copy", "archive"]
    assert env.live.current().profile(MANAGEMENT, "levels_rr_wide").parameters["target_R"] == [1.5, 3.0]
    # Привязка переключается на новый профиль; архив профиля с привязкой — 409, без неё — 200.
    _run(env, "PATCH", views.CATALOG_BINDINGS + "/future-br-macd", {"management": "levels_rr_wide"})
    error = _refused(env, "POST", views.CATALOG_PROFILES + "/management/levels_rr_wide/archive", {})
    assert (error.status, error.code) == (409, "CATALOG_CONFLICT") and "future-br-macd" in error.detail
    _run(env, "PATCH", views.CATALOG_BINDINGS + "/future-br-macd", {"management": "levels_rr"})
    status, payload, _ = _run(env, "POST", views.CATALOG_PROFILES + "/management/levels_rr_wide/archive", {})
    assert payload["status"] == "archived" and [item["name"] for item in payload["_actions"]] == ["restore", "copy"]
    error = _refused(env, "PATCH", views.CATALOG_BINDINGS + "/future-br-macd", {"management": "levels_rr_wide"})
    assert (error.status, error.code) == (422, "CATALOG_INVALID") and "в архиве" in error.detail


def test_patch_merges_parameters_and_base_is_immutable(env):
    status, payload, _ = _run(env, "PATCH", PROFILE, {"parameters": {"target_R": [1.0, 3.0], "max_adds": None}},
                              expected=1)
    assert status == 200 and payload["revision"] == 2 and payload["parameters"]["target_R"] == [1.0, 3.0]
    assert "max_adds" not in payload["parameters"] and payload["parameters"]["buffer_ticks"] == 1
    assert env.live.current().profile_versions()["levels_rr"] == 2
    assert _refused(env, "PATCH", PROFILE, {"parameters": {"type": "atr_trend"}}).code == "CATALOG_INVALID"
    assert _refused(env, "PATCH", PROFILE, {"type": "atr_trend", "parameters": {}}).code == "CATALOG_INVALID"
    error = _refused(env, "PATCH", PROFILE, {"parameters": {"target_R": [3.0, 1.0]}})
    assert (error.status, error.code) == (422, "CATALOG_INVALID") and "возрастать" in error.detail
    assert _refused(env, "PATCH", PROFILE, {"parameters": {"max_adds": 1}}, expected=1).code == "REVISION_CHANGED"
    assert _refused(env, "PATCH", views.CATALOG_PROFILES + "/management/nope", {"parameters": {}}).code == "NOT_FOUND"
    assert _refused(env, "PATCH", views.CATALOG_PROFILES + "/bogus/levels_rr", {"parameters": {}}).code == "NOT_FOUND"


def test_filter_edit_checks_bindings_of_the_filter(env):
    # 15m × 50 → старший ТФ за лестницей: привязка NG с triple_screen его не выдержит.
    error = _refused(env, "PATCH", views.CATALOG_PROFILES + "/filter/triple_screen",
                     {"parameters": {"multiplier": 50}})
    assert (error.status, error.code) == (422, "CATALOG_INVALID") and "future-ng-macd" in error.detail
    status, payload, _ = _run(env, "PATCH", views.CATALOG_PROFILES + "/filter/triple_screen",
                              {"parameters": {"multiplier": 3}})
    assert payload["parameters"]["multiplier"] == 3 and env.live.current().multipliers()["triple_screen"] == 3
    status, payload, _ = _run(env, "POST", views.CATALOG_PROFILES,
                              {"kind": "filter", "name": "trend_only", "type": "basic_levels"})
    assert status == 201 and payload["type"] == "basic_levels"
    _run(env, "PATCH", views.CATALOG_BINDINGS + "/future-si-levels", {"filter": "trend_only"})
    assert env.live.current().binding("future-si-levels").filter_profile == "trend_only"
    assert _refused(env, "POST", views.CATALOG_PROFILES, {"kind": "filter", "name": "x1", "type": "kalman"}).code \
        == "CATALOG_INVALID"


def test_confirm_required_for_profile_of_account_binding(env):
    env.core.record_bindings("account", "account", add=[Member("future-si-levels", {"id": "future-si-levels"})])
    card, _ = env.view.get(PROFILE, {})
    edit = next(item for item in card["_actions"] if item["name"] == "edit")
    assert edit["body"]["confirm"] is True and "«Счёт»: future-si-levels" in edit["confirm"]
    assert "account" in card["trades_in"]
    error = _refused(env, "PATCH", PROFILE, {"parameters": {"max_adds": 1}})
    assert (error.status, error.code) == (409, "CONFIRM_REQUIRED") and "future-si-levels" in error.detail
    assert env.store.state().revision == 1
    status, payload, _ = _run(env, "PATCH", PROFILE, {"parameters": {"max_adds": 1}, "confirm": True})
    assert status == 200 and payload["revision"] == 2
    # Копия и фильтр без привязок «счёта» — без подтверждения.
    assert _run(env, "POST", PROFILE + "/copy", {"name": "levels_rr_2"})[0] == 201


# --- подхват ревизии ---------------------------------------------------------------------
def test_follower_marks_bindings_of_changed_profile(tmp_path):
    store = _store(tmp_path)
    follower = CatalogFollower(store.path, catalog=read_snapshot(store.path), load=lambda: read_snapshot(store.path),
                               contour_id="account", every_secs=0)
    params = {**TRADE_MANAGEMENT_PROFILES["levels_rr"], "target_R": [1.0, 3.0]}
    store.update_profile(MANAGEMENT, "levels_rr", params, validate=_validate(MANAGEMENT))
    update = follower.poll()
    assert update.profiled == {"future-ng-macd"} and update.changed == {"future-ng-macd"}
    assert journal_lines(update, "future-ng-macd") == (None, None, [
        "профиль управления levels_rr версия 1 → 2: target_R [1.0, 2.0] → [1.0, 3.0]"])
    assert journal_lines(update, "future-ng-flat") == (None, None, [])
    # Словари бота: объекты привязок те же, но привязка с новым профилем — изменённая.
    strategies = ({}, {"NG": [MACD, FLAT]})
    assert replace_assignments(strategies, update.catalog, everything=False, touched=update.profiled) == {
        "future-ng-macd"}
    assert profiled_bindings(update.catalog, update.catalog) == frozenset()


class FakeManager:
    def __init__(self):
        self.profiles = None

    def set_profiles(self, profiles, versions=None):
        self.profiles = (profiles, versions)


def test_roster_reprofile_updates_manager_bot_and_filters():
    from tests.unit.catalog.test_live import NG_INSTRUMENT, FakeBot
    from src.bot.trading_bot import TradingBot

    bot = FakeBot([NG_INSTRUMENT], {}, {"NG": [MACD]})
    bot.set_profiles = lambda catalog: TradingBot.set_profiles(bot, catalog)
    manager = FakeManager()
    roster = _Roster(bot, runtime=SimpleNamespace(trade_manager=manager), cache=None)
    built = []
    filters.install(BINDING_CATALOG.filter_profiles(), triple_screen=lambda params: built.append(params) or "screen")
    profiles = (*BINDING_CATALOG.profile_list(), CatalogProfile(FILTER, "screen_m3", "triple_screen",
                                                                {**vars(TripleScreenParams()), "multiplier": 3}),
                CatalogProfile(MANAGEMENT, "levels_rr", "levels_rr", {"type": "levels_rr", "target_R": [2.0]}, 4))
    profiles = tuple(item for item in profiles if not (item.kind == MANAGEMENT and item.name == "levels_rr"
                                                       and item.revision == 1))
    catalog = BindingCatalog.from_mappings({}, {"NG": [MACD]}, profiles=profiles)
    try:
        roster.reprofile(catalog)
        assert manager.profiles[0]["levels_rr"]["target_R"] == [2.0] and manager.profiles[1]["levels_rr"] == 4
        assert bot.triple_screens["screen_m3"].multiplier == 3
        assert filters.PROFILES["screen_m3"] == "screen" and [item.multiplier for item in built] == [5, 5, 3]
        assert set(filters.PROFILES) == {"raw", "basic_levels", "triple_screen", "screen_m3"}
    finally:
        filters.PROFILES.clear()
        filters.PROFILES.update({"raw": filters.NullFilter(), "basic_levels": filters.BasicLevelsFilter(),
                                 "triple_screen": None})
        filters._TRIPLE_SCREEN.clear()


# --- сопровождение по типу ---------------------------------------------------------------
def test_named_profile_snapshot_keeps_name_version_and_type():
    snapshot = build_profile_snapshot("atr_wide", {"type": "atr_trend", "atr_period": 14}, 3)
    assert (snapshot.name, snapshot.version, snapshot.kind) == ("atr_wide", "3", "atr_trend")
    assert ProfileSnapshot("levels_rr", "1", {}).kind == "levels_rr"       # планы до справочника
    with pytest.raises(ValueError):
        build_profile_snapshot("atr_wide", {"type": "trailing"})


def test_trade_manager_plans_new_entry_with_profile_version(tmp_path):
    from tests.unit.trade_management.test_plan_economics import _admit, _manager

    manager = _manager(tmp_path)
    wide = {**manager._profiles_config["levels_rr"], "type": "levels_rr"}
    manager.set_profiles({**manager._profiles_config, "levels_rr_wide": wide}, {"levels_rr_wide": 7})
    plan = _admit(manager, management="levels_rr_wide").plan
    assert (plan.profile.name, plan.profile.version, plan.profile.kind) == ("levels_rr_wide", "7", "levels_rr")
    (tmp_path / "plain").mkdir()
    assert _admit(_manager(tmp_path / "plain"), management="levels_rr").plan.profile.version == "1"


def test_controls_reprofile_and_account_hears_about_profile(tmp_path):
    from src.assembly.contour_control import ContourControl
    from src.broker_contour.bindings import binding_member
    from src.broker_contour.control import BrokerControl
    from tests.unit.broker_contour.test_broker_control import CONTRACT, NG, FakeRoster, _card
    from tests.unit.broker_contour.test_broker_control import FakeManager as BrokerManager
    from tests.unit.catalog.test_live import Manager, RebindRoster

    store = _store(tmp_path)
    core = CoreStateStore(store.path)
    # Эмуляция: профиль новой ревизии — до привязок, изменённые профилем привязки — в rebind.
    seen = []
    roster = RebindRoster([])
    roster.reprofile = lambda catalog: seen.append(("reprofile", catalog.revision))
    roster.rebind = lambda catalog, *, everything, keep=(), touched=(): seen.append(("rebind", set(touched))) or []
    follower = CatalogFollower(store.path, catalog=read_snapshot(store.path), load=lambda: read_snapshot(store.path),
                               every_secs=0)
    emulation = ContourControl(core_db=store.path, contour_id="emulation", journal_db=tmp_path / "trades.sqlite3",
                               status_path=tmp_path / "status.json", request_stop=lambda reason: None,
                               catalog=follower)
    emulation.start(Manager(), roster)
    # «Счёт»: привязка состава на изменённом профиле — замена, прогрев и сообщение с параметрами профиля.
    changed, (share, future) = [], ({}, {})
    account = BrokerControl(core_db=store.path, contour_id="account", index=SMALL.index(), strategies=(share, future),
                            request_stop=lambda reason: None, status=lambda **fields: None,
                            catalog=CatalogFollower(store.path, catalog=read_snapshot(store.path),
                                                    load=lambda: read_snapshot(store.path), every_secs=0),
                            on_catalog=lambda update, ids: changed.append(
                                (ids, journal_lines(update, ids[0])[2])))
    core.record_launch("account", "account", [], source="api", members=[binding_member(_card(MACD), NG, CONTRACT)])
    broker_roster = FakeRoster()
    broker_roster.reprofile = lambda catalog: seen.append(("account", catalog.revision))
    account.start(BrokerManager(), broker_roster)
    store.update_profile(MANAGEMENT, "levels_rr", {**TRADE_MANAGEMENT_PROFILES["levels_rr"], "max_adds": 1},
                         validate=_validate(MANAGEMENT))
    emulation.before_tick()
    account.apply()
    assert seen == [("reprofile", 2), ("rebind", {"future-ng-macd"}), ("account", 2)]
    assert changed == [(["future-ng-macd"], ["профиль управления levels_rr версия 1 → 2: max_adds 0 → 1"])]


def test_switch_to_new_profile_is_one_settings_line(tmp_path):
    """Привязку переключили на только что созданный профиль: в сообщении — смена управления, а не перечень
    параметров нового профиля (ручная проверка 6.4, 27.11)."""
    store = _store(tmp_path)
    follower = CatalogFollower(store.path, catalog=read_snapshot(store.path), load=lambda: read_snapshot(store.path),
                               contour_id="finam", every_secs=0)
    store.create_profile(MANAGEMENT, "levels_rr_k4check", "levels_rr", dict(TRADE_MANAGEMENT_PROFILES["levels_rr"]),
                         validate=_validate(MANAGEMENT))
    store.update_binding("future-ng-macd", {"management": "levels_rr_k4check"}, validate=lambda assignment: None)
    update = follower.poll()
    assert journal_lines(update, "future-ng-macd") == (1, 2, ["управление levels_rr → levels_rr_k4check"])
    assert update.changed == {"future-ng-macd"} and update.profiled == frozenset()   # смена ссылки — не профилем
