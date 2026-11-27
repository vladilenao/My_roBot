"""Справочник в core.sqlite3: миграция, импорт, снимок, проверка, сверка (add-binding-catalog-store)."""

import sqlite3

import pytest

from src.assembly.core_state import SCHEMA_VERSION, CoreStateStore
from src.catalog import BindingCatalog, CatalogError
from src.catalog.model import catalog_from_payload, catalog_payload
from src.catalog.store import (CatalogMissing, CatalogStore, StoredCatalogSource, compare_catalogs, read_snapshot)
from src.config import BINDING_CATALOG, TIMEFRAMES, TRADE_MANAGEMENT_PROFILES, TRIPLE_SCREEN_PARAMS
from src.strategies.contracts import Assignment

PROFILES = {"levels_rr": {"type": "levels_rr"}, "pattern_targets": {"type": "pattern_targets"}}


def _a(binding_id, timeframe="1h", **kwargs):
    return Assignment(binding_id, kwargs.pop("strategy", "macd_rsi_stoch"), kwargs.pop("management", "levels_rr"),
                      timeframe=timeframe, **kwargs)


SMALL = BindingCatalog.from_mappings(
    {"SBER": [_a("sber-macd", "4h", priority=10, clusters="shadow"), _a("sber-flat", strategy="flat_triangle")]},
    {"NG": [_a("ng-macd", "15m", filter_profile="raw")]}, timeframes={("share", "SBER"): "4h"})


def _source(path, *, readonly=False, profiles=PROFILES):
    return StoredCatalogSource(path, profiles=profiles, timeframes=tuple(TIMEFRAMES), triple_screen_multiplier=5,
                               readonly=readonly)


def _rows(path, table):
    with sqlite3.connect(path) as conn:
        return conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]


# --- миграция базы ядра -----------------------------------------------------------
def test_old_core_database_migrates_without_losing_rows(tmp_path):
    path = tmp_path / "core.sqlite3"
    store = CoreStateStore(path)
    store.record_launch("emulation", "emulation", [{"ticker": "SBER"}], source="api", command="{}")
    store.add_history_run("history-20261126-100000", "20261126-100000", {"from": "a"}, bindings=[{"id": "x"}])
    with sqlite3.connect(path) as conn:          # база ядра версии 1: без справочника и catalog_json
        for table in ("catalog_profiles", "catalog_changes", "catalog_bindings", "catalog_instruments", "catalog_state"):
            conn.execute(f"DROP TABLE {table}")
        conn.execute("ALTER TABLE history_runs DROP COLUMN catalog_json")
        conn.execute("UPDATE metadata SET value='1' WHERE key='schema_version'")
    with pytest.raises(CatalogMissing, match="прежней версии"):
        read_snapshot(path)

    reopened = CoreStateStore(path)
    assert reopened.schema_version == SCHEMA_VERSION == 4
    assert reopened.desired("emulation").generation == 1
    run = reopened.history_run("history-20261126-100000")
    assert run.bindings == [{"id": "x"}] and run.catalog is None
    assert CatalogStore(path).state() is None
    with pytest.raises(CatalogMissing):
        read_snapshot(path)


def test_history_run_keeps_catalog_snapshot(tmp_path):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    payload = catalog_payload(SMALL)
    store.add_history_run("history-1", "1", {"from": "a"}, bindings=[], catalog=payload)
    assert store.history_run("history-1").catalog == payload


# --- импорт -------------------------------------------------------------------------
def test_import_of_defaults_gives_the_same_snapshot(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    outcome = CatalogStore(path).import_catalog(BINDING_CATALOG, source="robot.toml")
    count = len(BINDING_CATALOG.bindings())
    assert outcome.imported and outcome.revision == 1
    assert (outcome.instruments, outcome.bindings) == (len(BINDING_CATALOG.instruments), count)

    for readonly in (False, True):
        catalog = StoredCatalogSource(path, profiles=TRADE_MANAGEMENT_PROFILES, timeframes=tuple(TIMEFRAMES),
                                      triple_screen_multiplier=TRIPLE_SCREEN_PARAMS.multiplier,
                                      readonly=readonly).load()
        assert catalog.revision == 1
        # Инструменты, ТФ по умолчанию, привязки, поля и порядок — как у снимка конфигурации.
        assert catalog.instruments == BINDING_CATALOG.instruments
        assert catalog.share == BINDING_CATALOG.share and catalog.future == BINDING_CATALOG.future
        assert compare_catalogs(BINDING_CATALOG, catalog) == []

    state, instruments, bindings = CatalogStore(path).contents()
    assert state.import_source == "robot.toml" and state.revision == 1
    assert {item.status for item in instruments} == {"active"} and {item.status for item in bindings} == {"active"}
    assert {item.revision for item in bindings} == {1}
    changes = CatalogStore(path).changes(limit=1000)
    profiles = len(BINDING_CATALOG.profile_list())
    assert len(changes) == 1 + len(instruments) + count + profiles
    assert changes[0]["action"] == "import" and changes[0]["after"] == {
        "source": "robot.toml", "instruments": len(instruments), "bindings": count, "profiles": profiles}
    assert {item["source"] for item in changes} == {"config"} and {item["revision"] for item in changes} == {1}


def test_import_journal_has_full_binding_state(tmp_path):
    store = CatalogStore(tmp_path / "core.sqlite3")
    store.import_catalog(SMALL, source="robot.toml")
    [created] = store.changes(entity="binding", entity_id="sber-macd")
    assert created["action"] == "create" and created["before"] is None
    assert created["after"] == {"id": "sber-macd", "strategy": "macd_rsi_stoch", "management": "levels_rr",
                                "filter": "basic_levels", "priority": 10, "timeframe": "4h", "clusters": "shadow",
                                "instrument": {"type": "share", "key": "SBER"}, "status": "active"}
    [instrument] = store.changes(entity="instrument", entity_id="share:SBER")
    assert instrument["after"] == {"type": "share", "key": "SBER", "timeframe": "4h", "status": "active"}


def test_import_is_idempotent(tmp_path):
    path = tmp_path / "core.sqlite3"
    store = CatalogStore(path)
    store.import_catalog(SMALL, source="robot.toml")
    again = store.import_catalog(BindingCatalog.from_mappings({"GAZP": [_a("gazp")]}), source="robot.toml")
    assert not again.imported and again.revision == 1 and (again.instruments, again.bindings) == (2, 3)
    assert store.snapshot().instruments == SMALL.instruments
    assert _rows(path, "catalog_changes") == 1 + 2 + 3 + 7      # + профили конфигурации (add-binding-catalog-profiles)


def test_import_without_bindings_left_is_not_repeated(tmp_path):
    path = tmp_path / "core.sqlite3"
    store = CatalogStore(path)
    store.import_catalog(SMALL, source="robot.toml")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE catalog_bindings SET status='archived'")
    assert not store.import_catalog(SMALL, source="robot.toml").imported
    assert store.snapshot().bindings() == ()


def test_failed_import_rolls_back_everything(tmp_path, monkeypatch):
    path = tmp_path / "core.sqlite3"
    store = CatalogStore(path)
    calls = []

    def broken(conn, row):
        calls.append(row.binding_id)
        if len(calls) == 2:
            raise sqlite3.OperationalError("disk I/O error")
        original(conn, row)

    original = CatalogStore._put_binding
    monkeypatch.setattr(CatalogStore, "_put_binding", staticmethod(broken))
    with pytest.raises(sqlite3.OperationalError):
        store.import_catalog(SMALL, source="robot.toml")
    assert store.state() is None
    assert [_rows(path, table) for table in ("catalog_instruments", "catalog_bindings", "catalog_changes")] == [0, 0, 0]
    monkeypatch.undo()
    assert store.import_catalog(SMALL, source="robot.toml").imported


# --- снимок ---------------------------------------------------------------------------
def test_missing_catalog(tmp_path):
    with pytest.raises(CatalogMissing, match="базы ядра нет"):
        read_snapshot(tmp_path / "core.sqlite3")
    CoreStateStore(tmp_path / "core.sqlite3")
    for readonly in (False, True):
        with pytest.raises(CatalogMissing, match="справочника инструментов и привязок нет"):
            _source(tmp_path / "core.sqlite3", readonly=readonly).load()


def test_drafts_and_archive_do_not_trade(tmp_path):
    path = tmp_path / "core.sqlite3"
    CatalogStore(path).import_catalog(SMALL, source="robot.toml")
    with sqlite3.connect(path) as conn:
        conn.execute("UPDATE catalog_bindings SET status='draft' WHERE binding_id='sber-flat'")
        conn.execute("UPDATE catalog_instruments SET status='archived' WHERE instrument_key='NG'")
    catalog = _source(path, readonly=True).load()
    assert [item.id for item in catalog.bindings()] == ["sber-macd"]
    assert [item.key for item in catalog.instruments] == ["SBER"]
    # В конфигурации есть, в торговом снимке справочника нет — «added».
    assert compare_catalogs(SMALL, catalog) == [{"instrument": "future:NG", "change": "added"},
                                                {"binding": "sber-flat", "change": "added"},
                                                {"binding": "ng-macd", "change": "added"}]


def test_readonly_source_does_not_write(tmp_path):
    path = tmp_path / "core.sqlite3"
    CatalogStore(path).import_catalog(SMALL, source="robot.toml")
    path.chmod(0o444)
    try:
        assert _source(path, readonly=True).load().revision == 1
    finally:
        path.chmod(0o644)


# --- проверка снимка из базы ------------------------------------------------------------
@pytest.mark.parametrize("binding, message", [
    (_a("x", management="gone"), "core.sqlite3: привязка 'x' ссылается на неизвестный management 'gone'"),
    (_a("x", management="pattern_targets"), "pattern_targets несовместим со стратегией 'macd_rsi_stoch'"),
    (_a("x", "2h"), "привязка 'x': недопустимый таймфрейм '2h'"),
    (_a("x", clusters="loud"), "привязка 'x': clusters должен быть одним из"),
    (_a("x", "1M", filter_profile="triple_screen"), "привязка 'SBER'.*triple_screen"),
])
def test_stored_catalog_is_checked_against_configuration(tmp_path, binding, message):
    path = tmp_path / "core.sqlite3"
    CatalogStore(path).import_catalog(BindingCatalog.from_mappings({"SBER": [binding]}), source="robot.toml")
    with pytest.raises(CatalogError, match=message):
        _source(path).load()


def test_pattern_targets_with_pattern_strategy_is_fine(tmp_path):
    path = tmp_path / "core.sqlite3"
    binding = _a("abcd", strategy="harmonic_abcd", management="pattern_targets")
    CatalogStore(path).import_catalog(BindingCatalog.from_mappings({"SBER": [binding]}), source="robot.toml")
    assert _source(path).load().binding("abcd") == binding


# --- сверка с конфигурацией -----------------------------------------------------------
def test_compare_catalogs_reports_changes_without_order():
    reordered = BindingCatalog.from_mappings(
        {"SBER": [_a("sber-flat", strategy="flat_triangle"), _a("sber-macd", "4h", priority=10, clusters="shadow")]},
        {"NG": [_a("ng-macd", "15m", filter_profile="raw")]}, timeframes={("share", "SBER"): "4h"})
    assert compare_catalogs(SMALL, reordered) == []
    edited = BindingCatalog.from_mappings(
        {"SBER": [_a("sber-macd", "4h", priority=10, clusters="shadow"), _a("sber-new")]},
        {"NG": [_a("ng-macd", "15m", filter_profile="basic_levels")]})
    assert compare_catalogs(edited, SMALL) == [{"instrument": "share:SBER", "change": "changed"},
                                               {"binding": "sber-new", "change": "added"},
                                               {"binding": "ng-macd", "change": "changed"},
                                               {"binding": "sber-flat", "change": "removed"}]


def test_snapshot_round_trips_through_json():
    assert catalog_from_payload(catalog_payload(SMALL)) == SMALL
    stored = BindingCatalog(SMALL.instruments, 7)
    assert catalog_from_payload(catalog_payload(stored)) == stored
    assert catalog_from_payload(catalog_payload(BINDING_CATALOG)) == BINDING_CATALOG
