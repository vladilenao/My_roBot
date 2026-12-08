"""Правка справочника в core.sqlite3: проверки, ревизии, журнал, статусы, архив (add-binding-catalog-edit)."""

import pytest

from src.assembly.core_state import CatalogStatusRefused, CoreStateStore, Member
from src.catalog import BindingCatalog, CatalogError
from src.catalog.store import (CATALOG_CONFLICT, CATALOG_EXISTS, CONFIRM_REQUIRED, NOT_FOUND, CatalogConflict,
                               CatalogRefused, CatalogStore, read_changes, read_revision, read_snapshot)
from src.catalog.validation import check_binding_id, check_instrument, validate_binding
from src.config import TIMEFRAMES
from src.strategies.contracts import Assignment
from tests.unit.catalog.support import STARTER

PROFILES = {"levels_rr": {"type": "levels_rr"}, "atr_trail": {"type": "atr_trail"},
            "pattern_targets": {"type": "pattern_targets"}}
STRATEGIES = frozenset({"macd_rsi_stoch", "flat_triangle", "harmonic_abcd"})
FILTERS = frozenset({"raw", "basic_levels", "triple_screen"})


def _a(binding_id, timeframe="1h", **kwargs):
    return Assignment(binding_id, kwargs.pop("strategy", "macd_rsi_stoch"), kwargs.pop("management", "levels_rr"),
                      timeframe=timeframe, **kwargs)


SMALL = BindingCatalog.from_mappings(
    {"SBER": [_a("sber-macd", "4h", priority=10), _a("sber-flat", strategy="flat_triangle")]},
    {"NG": [_a("ng-macd", "15m", filter_profile="raw")]}, timeframes={("share", "SBER"): "4h"},
    profiles=STARTER.profiles)


def _validate(assignment):
    validate_binding(assignment, profiles=PROFILES, timeframes=tuple(TIMEFRAMES), triple_screen_multiplier=5,
                     strategies=STRATEGIES, filters=FILTERS)


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    result = CatalogStore(path)
    result.import_catalog(SMALL, source="robot.toml")
    return result


def _create(store, **kwargs):
    fields = {"instrument_type": "share", "key": "SBER", "strategy": "flat_triangle", "timeframe": None,
              "management": "levels_rr", "filter_profile": "basic_levels", "priority": 0, "clusters": "off",
              "status": "draft", "binding_id": None, "default_timeframe": "1h", "validate": _validate}
    return store.create_binding(**{**fields, **kwargs})


# --- проверки ----------------------------------------------------------------------
def test_validation_of_ids_and_instruments():
    assert check_binding_id("share-sber-flat_2.x") == "share-sber-flat_2.x"
    for bad in ("Share", "-x", "a", "x y", "", None, "a" * 70):
        with pytest.raises(CatalogError):
            check_binding_id(bad)
    assert check_instrument("share", " sber ") == "SBER"
    assert check_instrument("future", "Si") == "SI" and check_instrument("future", "RI") == "RTS"
    for kind, key in (("bond", "X"), ("share", "SB-ER"), ("future", "ZZ"), ("share", "")):
        with pytest.raises(CatalogError):
            check_instrument(kind, key)


@pytest.mark.parametrize("binding, text", [
    (_a("x-1", management="no_such"), "неизвестный management 'no_such'"),
    (_a("x-1", management="pattern_targets"), "Выходу «Цели фигуры» нужны ориентиры фигуры"),
    (_a("x-1", strategy="nope"), "неизвестная стратегия"),
    (_a("x-1", filter_profile="nope"), "неизвестный фильтр"),
    (_a("x-1", "2h"), "недопустимый таймфрейм"),
    (_a("x-1", clusters="loud"), "x-1"),
    (_a("x-1", "1d", filter_profile="triple_screen"), "Фильтру «Старшие ТФ» с множителем 5"),
])
def test_validate_binding_rules(binding, text):
    with pytest.raises(CatalogError, match=text):
        _validate(binding)


def test_validate_binding_accepts_pattern_targets_with_harmonic():
    _validate(_a("x-1", strategy="harmonic_abcd", management="pattern_targets"))


# --- инструменты -------------------------------------------------------------------
def test_add_instrument_revision_journal_and_order(store):
    write = store.add_instrument("share", "GAZP", None, expected=1)
    assert (write.revision, write.changed, write.item.status) == (2, True, "active")
    _, instruments, _ = store.contents()
    assert [item.ref for item in instruments] == ["share:SBER", "share:GAZP", "future:NG"]
    change = store.changes(limit=1)[0]
    assert (change["action"], change["entity_id"], change["source"], change["revision"]) == (
        "create", "share:GAZP", "api", 2)
    with pytest.raises(CatalogRefused) as caught:
        store.add_instrument("share", "GAZP", None)
    assert caught.value.code == CATALOG_EXISTS
    assert store.state().revision == 2


def test_if_match_conflict_writes_nothing(store):
    with pytest.raises(CatalogConflict) as caught:
        store.add_instrument("share", "GAZP", None, expected=7)
    assert (caught.value.expected, caught.value.current) == (7, 1)
    assert store.state().revision == 1 and len(store.contents()[1]) == 2


def test_instrument_timeframe_and_archive(store):
    same = store.set_instrument_timeframe("share", "SBER", "4h")
    assert (same.changed, same.revision) == (False, 1)
    write = store.set_instrument_timeframe("share", "SBER", "1h")
    assert (write.item.timeframe, write.revision) == ("1h", 2)
    with pytest.raises(CatalogRefused) as caught:
        store.set_instrument_status("share", "SBER", "archived")
    assert caught.value.code == CATALOG_CONFLICT and "sber-macd" in caught.value.detail
    store.set_binding_status("ng-macd", "archived")
    archived = store.set_instrument_status("future", "NG", "archived")
    assert archived.item.status == "archived"
    assert [item.key for item in read_snapshot(store.path).instruments] == ["SBER"]
    with pytest.raises(CatalogRefused):
        store.set_instrument_timeframe("future", "NG", "1h")
    with pytest.raises(CatalogRefused) as caught:
        _create(store, instrument_type="future", key="NG")
    assert caught.value.code == CATALOG_CONFLICT
    assert store.set_instrument_status("future", "NG", "active").item.status == "active"
    with pytest.raises(CatalogRefused) as caught:
        store.set_instrument_status("future", "BR", "archived")
    assert caught.value.code == NOT_FOUND


# --- привязки ----------------------------------------------------------------------
def test_create_binding_auto_id_timeframe_and_journal(store):
    write = _create(store)
    row = write.item
    # ТФ — инструмента (4h); id — от сервера.
    assert (row.binding_id, row.timeframe, row.status, row.revision) == ("share-sber-flat_triangle-4h", "4h",
                                                                          "draft", 1)
    second = _create(store).item
    assert second.binding_id == "share-sber-flat_triangle-4h-2"
    assert store.state().revision == 3
    change = store.changes(entity="binding", entity_id=row.binding_id)[0]
    assert change["after"]["revision"] == 1 and change["after"]["status"] == "draft"
    # Черновик в снимок торговли не входит.
    assert "share-sber-flat_triangle-4h" not in read_snapshot(store.path).index()


def test_create_binding_explicit_id_is_unique_forever(store):
    store.set_binding_status("sber-flat", "archived")
    with pytest.raises(CatalogRefused) as caught:
        _create(store, binding_id="sber-flat")
    assert caught.value.code == CATALOG_EXISTS and "архиве" in caught.value.detail
    with pytest.raises(CatalogError, match="no_such.* нет в справочнике"):
        _create(store, binding_id="sber-new", management="no_such")
    assert store.state().revision == 2      # отказ проверки ничего не записал


def test_update_binding_new_revision_and_unchanged(store):
    write = store.update_binding("sber-flat", {"filter_profile": "raw", "priority": 3}, validate=_validate,
                                 expected=1)
    assert (write.item.revision, write.item.filter_profile, write.item.priority, write.revision) == (2, "raw", 3, 2)
    change = store.changes(entity="binding", entity_id="sber-flat", limit=1)[0]
    assert change["action"] == "update" and change["before"]["revision"] == 1 and change["after"]["filter"] == "raw"
    assert change["message"] == "Ревизия 1 → 2: фильтр basic_levels → raw; приоритет 0 → 3"
    same = store.update_binding("sber-flat", {"filter_profile": "raw"}, validate=_validate)
    assert (same.changed, same.revision, same.item.revision) == (False, 2, 2)
    snapshot = read_snapshot(store.path)
    assert snapshot.binding("sber-flat").filter_profile == "raw" and snapshot.revision == 2
    with pytest.raises(CatalogRefused):
        store.update_binding("sber-flat", {"timeframe": "4h"}, validate=_validate)
    with pytest.raises(CatalogError, match="Старшие ТФ"):
        store.update_binding("ng-macd", {"filter_profile": "triple_screen", "management": "levels_rr"},
                             validate=lambda a: _validate(Assignment(a.id, a.strategy, a.management,
                                                                     a.filter_profile, timeframe="1d")))


def test_guard_runs_inside_transaction(store):
    def refuse(conn, row, action):
        assert conn.execute("SELECT revision FROM catalog_state").fetchone()[0] == 1
        raise CatalogRefused(CONFIRM_REQUIRED, f"{row.binding_id}: {action}")

    with pytest.raises(CatalogRefused) as caught:
        store.update_binding("sber-flat", {"priority": 1}, validate=_validate, guard=refuse)
    assert caught.value.detail == "sber-flat: edit" and store.state().revision == 1


def test_status_transitions(store):
    draft = _create(store).item.binding_id
    with pytest.raises(CatalogRefused):
        store.set_binding_status(draft, "bogus")
    active = store.set_binding_status(draft, "active", validate=_validate)
    assert (active.item.status, active.item.revision) == ("active", 2)
    assert draft in read_snapshot(store.path).index()
    calls = []
    store.set_binding_status(draft, "archived", guard=lambda conn, row, action: calls.append(action))
    assert calls == ["archive"]
    with pytest.raises(CatalogRefused) as caught:
        store.set_binding_status(draft, "active")
    assert caught.value.code == CATALOG_CONFLICT and "скопируйте" in caught.value.detail
    with pytest.raises(CatalogRefused) as caught:
        store.update_binding(draft, {"priority": 1}, validate=_validate)
    assert caught.value.code == CATALOG_CONFLICT


def test_drafts_and_snapshot_with_drafts(store):
    draft = _create(store, timeframe="1h").item.binding_id
    found, refused = store.drafts([draft, "sber-flat", "nope"])
    assert [item.binding_id for item in found] == [draft]
    assert [item for item, _ in refused] == ["sber-flat", "nope"]
    snapshot = store.snapshot(drafts=[draft])
    assert [item.id for item in snapshot.share["SBER"]] == ["sber-macd", "sber-flat", draft]


def test_edited_and_readonly_reads(store):
    assert not store.edited() and read_revision(store.path) == 1
    store.update_binding("sber-flat", {"priority": 1}, validate=_validate)
    store.update_binding("sber-flat", {"priority": 2}, validate=_validate)
    assert store.edited() and read_revision(store.path) == 3
    rows = read_changes(store.path, 1, 3)
    assert [(item["before"]["priority"], item["after"]["priority"]) for item in rows] == [(0, 1), (1, 2)]
    assert read_revision(store.path.parent / "none.sqlite3") is None


# --- состав контура на брокере --------------------------------------------------------
def test_draft_and_archived_rejected_from_broker_contour(store):
    core = CoreStateStore(store.path)
    draft = _create(store).item.binding_id
    with pytest.raises(CatalogStatusRefused) as caught:
        core.record_bindings("sandbox", "sandbox", add=[Member(draft, {"id": draft})])
    assert caught.value.refused == [(draft, "Привязка — черновик: в состав контура на брокере входят только "
                                            "активные.")]
    assert core.desired("sandbox").members == ()
    assert core.commands("sandbox")[0]["outcome"] == "rejected"
    store.set_binding_status("ng-macd", "archived")
    with pytest.raises(CatalogStatusRefused):
        core.record_launch("sandbox", "sandbox", [], members=[Member("ng-macd", {"id": "ng-macd"})])
    # Активная и неизвестная справочнику (тестовая база без строки) — прежние правила.
    core.record_bindings("sandbox", "sandbox", add=[Member("sber-flat", {"id": "sber-flat"}),
                                                    Member("not-in-catalog", {"id": "not-in-catalog"})])
    assert {member.key for member in core.desired("sandbox").members} == {"sber-flat", "not-in-catalog"}
