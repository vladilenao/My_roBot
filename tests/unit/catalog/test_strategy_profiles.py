"""Профили стратегий и привязки стратегии кластерных баров в справочнике (add-cluster-reversal-strategy)."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.assembly.core_state import CoreStateStore, members_in
from src.bot import control_views as views
from src.bot.catalog_commands import CatalogCommands
from src.bot.catalog_view import CatalogView, CatalogViewError
from src.catalog import BindingCatalog, CatalogError
from src.catalog.document import export_document, parse_document
from src.catalog.live import LiveCatalog, profiled_bindings
from src.catalog.model import STRATEGY, CatalogProfile
from src.catalog.parts import Choice, parts_reference, part_options
from src.catalog.store import CatalogStore, read_snapshot
from src.catalog.validation import check_profile, strategy_binding_refusal, validate_catalog
from src.clusters.activation import STREAM_OFF, coverage_refusal
from src.config import TIMEFRAMES
from src.strategies.contracts import Assignment
from tests.unit.bot.test_catalog_api import CATALOG, _contours
from tests.unit.catalog.support import STARTER

DEFAULT = STARTER.strategy_profiles()["cluster_reversal"][1]
CLUSTER = Assignment("future-si-cluster", "cluster_reversal", "atr_trend", "raw", timeframe="5m",
                     strategy_profile="cluster_reversal")


# --- проверки ---------------------------------------------------------------------------------------
def test_starter_has_full_cluster_reversal_profile():
    assert DEFAULT["min_score"] == 0 and DEFAULT["entry_ttl_bars"] == 1 and DEFAULT["range_adx_max"] is None
    assert len(DEFAULT) == 17


def test_strategy_profile_is_checked_by_schema_and_completed():
    params = check_profile(STRATEGY, "cluster_reversal_strict", "cluster_reversal", {"min_score": 2})
    assert params["min_score"] == 2 and params["series_max_bars"] == 5
    with pytest.raises(CatalogError, match="range_max_drift"):
        check_profile(STRATEGY, "bad", "cluster_reversal", {"range_max_drift": 1.5})
    with pytest.raises(CatalogError, match="не стратегия с параметрами"):
        check_profile(STRATEGY, "ma", "ma_cloud_rsi_macd", {})


@pytest.mark.parametrize("binding, reason", [
    (CLUSTER, None),
    (Assignment("b", "cluster_reversal", "atr_trend", timeframe="5m"), "нужен профиль параметров"),
    (Assignment("b", "cluster_reversal", "atr_trend", timeframe="4h", strategy_profile="cluster_reversal"),
     "не строит кластерные бары 4h"),
    (Assignment("b", "cluster_reversal", "atr_trend", timeframe="5m", clusters="shadow",
                strategy_profile="cluster_reversal"), "кластеры уже учтены"),
    (Assignment("b", "ma_cloud_rsi_macd", "ma_cloud", timeframe="1h", strategy_profile="cluster_reversal"),
     "нет параметров"),
    (Assignment("b", "cluster_reversal", "atr_trend", timeframe="5m", strategy_profile="ghost"), "нет среди активных"),
])
def test_binding_refusals(binding, reason):
    found = strategy_binding_refusal(binding, strategy_profiles={"cluster_reversal": "cluster_reversal"},
                                     cluster_timeframes=("5m", "15m", "1h"))
    assert (found is None) if reason is None else reason in found


def test_snapshot_validation_uses_strategy_profiles():
    catalog = BindingCatalog.from_mappings({}, {"Si": [CLUSTER]}, profiles=STARTER.profiles)
    validate_catalog(catalog, timeframes=tuple(TIMEFRAMES), path="тест")
    bare = BindingCatalog.from_mappings({}, {"Si": [CLUSTER]},
                                        profiles=tuple(item for item in STARTER.profiles if item.kind != STRATEGY))
    with pytest.raises(CatalogError, match="нет среди активных"):
        validate_catalog(bare, timeframes=tuple(TIMEFRAMES), path="тест")


# --- хранилище -----------------------------------------------------------------------------------------
def test_store_keeps_strategy_profile_of_binding(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(BindingCatalog.from_mappings({}, {"Si": [CLUSTER]}, profiles=STARTER.profiles), source="t")
    snapshot = read_snapshot(path)
    assert snapshot.bindings() == (CLUSTER,)
    assert snapshot.strategy_parameters_for(CLUSTER) == DEFAULT


def test_old_database_gets_strategy_column_and_profiles_once(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    store = CatalogStore(path)
    old = BindingCatalog.from_mappings({}, {"NG": [Assignment("ng", "ma_cloud_rsi_macd", "ma_cloud", timeframe="1h")]},
                                       profiles=tuple(item for item in STARTER.profiles if item.kind != STRATEGY))
    store.import_catalog(old, source="robot.toml")
    with sqlite3.connect(path) as conn:      # база до КБ6: без колонки и без вида strategy
        for table in ("catalog_profiles", "catalog_changes"):
            sql = conn.execute("SELECT sql FROM sqlite_master WHERE name=?", (table,)).fetchone()[0]
            if table == "catalog_changes":
                conn.execute("DROP INDEX catalog_changes_entity")
            conn.execute(f"ALTER TABLE {table} RENAME TO old")
            conn.execute(sql.replace(", 'strategy'", ""))
            conn.execute(f"INSERT INTO {table} SELECT * FROM old")
            conn.execute("DROP TABLE old")
        conn.execute("ALTER TABLE catalog_bindings DROP COLUMN strategy_profile")
    assert read_snapshot(path).bindings()[0].strategy_profile is None    # чтение базы без колонки
    store = CatalogStore(path)                                            # перестройка при открытии
    outcome = store.import_catalog(STARTER, source="default-catalog.json")
    assert (outcome.imported, outcome.revision, outcome.profiles) == (False, 2, 1)
    assert store.changes(limit=1)[0]["message"] == "Импорт профилей стратегий из default-catalog.json"
    assert read_snapshot(path).strategy_profiles()["cluster_reversal"][1] == DEFAULT
    assert store.import_catalog(STARTER, source="default-catalog.json").profiles == 0


# --- файл выгрузки ---------------------------------------------------------------------------------------
def test_export_version_2_and_version_1_gets_default_profile(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(BindingCatalog.from_mappings({}, {"Si": [CLUSTER]}, profiles=STARTER.profiles), source="t")
    document = store.export(robot_version="test")
    assert document["schema_version"] == 2
    assert document["instruments"][0]["bindings"][0]["strategy_profile"] == "cluster_reversal"
    assert any(item["kind"] == "strategy" for item in document["profiles"])
    old = dict(document, schema_version=1)
    old["profiles"] = [item for item in document["profiles"] if item["kind"] != "strategy"]
    for instrument in old["instruments"]:
        for binding in instrument["bindings"]:
            binding.pop("strategy_profile")
    parsed = parse_document(old)
    assert parsed.bindings()[0][1].strategy_profile == "cluster_reversal"
    assert export_document is not None


# --- команды API --------------------------------------------------------------------------------------------
@pytest.fixture
def env(tmp_path):
    path = tmp_path / "core.sqlite3"
    core = CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(CATALOG, source="robot.toml")
    activation = SimpleNamespace(reason=None)

    def members(contour):
        desired = core.desired(contour)
        return () if desired is None else desired.members

    view = CatalogView(store=store, trading=_contours(tmp_path), members=members, titles={"account": "Счёт"},
                       confirm={"account": "Счёт"})
    live = LiveCatalog(store, lambda: store.snapshot())
    commands = CatalogCommands(store=store, live=live, view=view, timeframes=tuple(TIMEFRAMES),
                               default_timeframe="1h", members_in=members_in,
                               activation=lambda assignment, kind, key: activation.reason)
    return SimpleNamespace(store=store, commands=commands, activation=activation)


def _create(env, **body):
    payload = {"instrument": {"type": "future", "key": "NG"}, "strategy": "cluster_reversal", "timeframe": "5m",
               "management": "atr_trend", "filter": "raw", **body}
    return env.commands.handle("POST", views.CATALOG_BINDINGS, payload, None)


def test_create_binding_defaults_to_strategy_named_profile(env):
    status, payload, _ = _create(env)
    assert status == 201 and payload["strategy_profile"] == "cluster_reversal"
    binding = env.store.snapshot(drafts=[payload["id"]]).binding(payload["id"])
    assert binding.strategy_profile == "cluster_reversal"


def test_activation_refused_without_cluster_bars(env):
    env.activation.reason = STREAM_OFF
    status, payload, _ = _create(env)               # черновик создаётся
    assert status == 201 and payload["status"] == "draft"
    with pytest.raises(CatalogViewError) as caught:
        env.commands.handle("POST", f"{views.CATALOG_BINDINGS}/{payload['id']}/status", {"status": "active"}, None)
    assert caught.value.code == "CATALOG_INVALID" and "выключен" in caught.value.detail
    with pytest.raises(CatalogViewError):
        _create(env, id="si-active", status="active")
    env.activation.reason = None
    assert _create(env, id="si-active-2", status="active")[1]["status"] == "active"


def test_switch_binding_to_strict_profile_and_profile_edit(env):
    _, payload, _ = _create(env)
    env.commands.handle("POST", views.CATALOG_PROFILES + "/strategy/cluster_reversal/copy",
                        {"name": "cluster_reversal_strict", "parameters": {"min_score": 2}}, None)
    _, updated, _ = env.commands.handle("PATCH", f"{views.CATALOG_BINDINGS}/{payload['id']}",
                                        {"strategy_profile": "cluster_reversal_strict"}, None)
    assert updated["strategy_profile"] == "cluster_reversal_strict"
    with pytest.raises(CatalogViewError) as caught:
        env.commands.handle("PATCH", views.CATALOG_PROFILES + "/strategy/cluster_reversal_strict",
                            {"parameters": {"series_min_bars": 6}}, None)
    assert "series_max_bars" in caught.value.detail
    status, profile, _ = env.commands.handle("PATCH", views.CATALOG_PROFILES + "/strategy/cluster_reversal_strict",
                                             {"parameters": {"min_score": 1}}, None)
    assert status == 200 and profile["parameters"]["min_score"] == 1 and profile["revision"] == 2


def test_cluster_mode_refused(env):
    with pytest.raises(CatalogViewError) as caught:
        _create(env, clusters="shadow")
    assert "кластеры уже учтены" in caught.value.detail


# --- подхват ревизии -----------------------------------------------------------------------------------------
def test_profile_edit_marks_binding_changed():
    before = BindingCatalog.from_mappings({}, {"Si": [CLUSTER]}, profiles=STARTER.profiles)
    edited = tuple(CatalogProfile(item.kind, item.name, item.profile_type, {**item.parameters, "min_score": 2}, 2)
                   if item.kind == STRATEGY else item for item in STARTER.profiles)
    after = BindingCatalog.from_mappings({}, {"Si": [CLUSTER]}, profiles=edited)
    assert profiled_bindings(before, after) == frozenset({"future-si-cluster"})


# --- активация по базе ядра -------------------------------------------------------------------------------------
NOW = datetime(2026, 12, 10, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("kind, key, secids, expected", [
    ("future", "Si", {"SiZ6"}, None),
    ("future", "NG", {"SiZ6"}, "кластерные бары в ядро не приходят"),
    ("share", "SBER", {"SBER"}, None),
    ("share", "GAZP", set(), "кластерные бары в ядро не приходят"),
])
def test_coverage_refusal(kind, key, secids, expected):
    binding = Assignment("b", "cluster_reversal", "atr_trend", timeframe="5m", strategy_profile="cluster_reversal")
    seen = []

    def recent(timeframe, since):
        seen.append((timeframe, since))
        return secids

    reason = coverage_refusal(binding, kind, key, enabled=True, recent_secids=recent, now=NOW)
    assert (reason is None) if expected is None else expected in reason
    assert seen == [("5m", NOW - timedelta(days=3))]


def test_coverage_not_needed_and_stream_off():
    ma = Assignment("b", "ma_cloud_rsi_macd", "ma_cloud", timeframe="1h")
    assert coverage_refusal(ma, "share", "SBER", enabled=False, recent_secids=lambda *a: set()) is None
    assert coverage_refusal(CLUSTER, "future", "Si", enabled=False, recent_secids=lambda *a: {"SiZ6"}) == STREAM_OFF


# --- справочник частей ------------------------------------------------------------------------------------------
def test_parts_reference_shows_entry_needs_and_parameters():
    strategies = {item["name"]: item for item in parts_reference()["strategies"]}
    cluster = strategies["cluster_reversal"]
    assert cluster["entry"] == "stop" and [item["name"] for item in cluster["needs"]] == ["cluster_bars"]
    assert len(cluster["parameters"]) == 17
    assert strategies["ma_cloud_rsi_macd"]["entry"] == "limit" and strategies["ma_cloud_rsi_macd"]["parameters"] == []


def test_part_options_block_cluster_filter_for_cluster_strategy(env):
    options = part_options(Choice(strategy="cluster_reversal"), profiles=env.store.profiles(), bindings=[],
                           timeframes=tuple(TIMEFRAMES))
    modes = {item["mode"]: item["available"] for item in options["clusters"]}
    assert modes == {"off": True, "shadow": False, "enforce": False}
    assert [item["name"] for item in options["strategy_profiles"]] == ["cluster_reversal"]
    assert views.CATALOG  # ресурс справочника на месте
