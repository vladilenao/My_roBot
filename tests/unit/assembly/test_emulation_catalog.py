"""Состав эмуляции из справочника (add-binding-catalog-emulation): план сверки, сверщик, исключения, доведение."""

from __future__ import annotations

from datetime import datetime

import pytest

from src.assembly.contour_control import ContourControl, read_status
from src.assembly.core_state import ACCEPTED, IGNORED, CoreStateStore, Exclusion, Member
from src.assembly.emulation_catalog import (CatalogIndex, EmulationComposer, Resolved, filtered_strategies,
                                            plan_composition)
from src.catalog.live import CatalogUpdate
from src.catalog.model import BindingCatalog
from src.catalog.store import CatalogStore
from src.instruments.model import Instrument
from src.strategies.contracts import Assignment

NOW = datetime(2026, 11, 27, 10, 0)
SBER_FLAT = Assignment("share-sber-flat", "flat_triangle", "levels_rr", timeframe="1h")
GAZP_FLAT = Assignment("share-gazp-flat", "flat_triangle", "levels_rr", timeframe="1h")
NG_MACD = Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", timeframe="15m")


def catalog(share=None, future=None, revision=1) -> BindingCatalog:
    return BindingCatalog.from_mappings({"SBER": [SBER_FLAT]} if share is None else share,
                                        {"NG": [NG_MACD]} if future is None else future, revision=revision)


def card(ticker, kind, short=None, family=None) -> dict:
    return {"label": short or ticker, "ticker": ticker, "instrument_type": kind, "short_name": short or ticker,
            "uid": None, "family": family}


def contract(expiry: str) -> dict:
    return {"NGZ6": {"ticker": "NGZ6", "price_step": 0.001, "step_cost": 8.2, "go_buy": 1.0, "go_sell": 1.0,
                     "currency": "RUB", "expiration_date": expiry}}


SBER = Member("SBER", card("SBER", "share"))
NG_DEC = Member("NGZ6", card("NGZ6", "future", "NG-12.26"), contract=contract("2026-12-24T00:00:00"))
NG_NOV = Member("NGX6", card("NGX6", "future", "NG-11.26"), contract=contract("2026-11-28T12:00:00"))


# --- план -----------------------------------------------------------------------------------
def test_plan_adds_missing_and_removes_without_bindings():
    index = CatalogIndex(catalog({"SBER": [SBER_FLAT], "GAZP": [GAZP_FLAT]}, {"NG": [NG_MACD]}))
    gazp = Member("GAZP-OLD", card("LKOH", "share"))           # акция без привязок справочника
    plan = plan_composition(index, [SBER, gazp], (), now=NOW, block_days=2)
    assert plan.add == (("share", "GAZP"), ("future", "NG")) and plan.remove == ("GAZP-OLD",)
    assert plan.rollover == ()


def test_plan_skips_excluded_and_removed_members():
    index = CatalogIndex(catalog())
    removed = Member("SBER", SBER.instrument, active=False, remove_mode="no_entries")
    plan = plan_composition(index, [removed], (Exclusion("future", "NG"),), now=NOW, block_days=2)
    assert plan.add == (("share", "SBER"),) and plan.remove == ()


def test_plan_rolls_over_expiring_contract():
    index = CatalogIndex(catalog())
    plan = plan_composition(index, [SBER, NG_NOV], (), now=NOW, block_days=2)
    assert plan.rollover == (("NGX6", ("future", "NG")),) and plan.add == () and plan.remove == ()
    assert plan_composition(index, [SBER, NG_DEC], (), now=NOW, block_days=2).empty


def test_index_names_and_filtered_launch():
    index = CatalogIndex(catalog())
    assert index.of_name("sber") == ("share", "SBER") and index.of_name("NG") == ("future", "NG")
    assert index.of_name("NG-3.27") == ("future", "NG") and index.of_name("AFLT") is None
    share, future = filtered_strategies(catalog(), (Exclusion("future", "NG"),))
    assert list(share) == ["SBER"] and future == {}


# --- хранилище исключений -----------------------------------------------------------------------
@pytest.fixture
def core(tmp_path):
    store = CoreStateStore(tmp_path / "core.sqlite3")
    store.record_launch("emulation", "emulation", [SBER.instrument], members=[SBER])
    return store


def test_exclusions_change_with_members_in_one_generation(core):
    outcome = core.record_membership("emulation", remove=["SBER"], exclude=[("share", "SBER")], action="exclude")
    assert outcome.outcome == ACCEPTED and outcome.generation == 2
    assert [(item.ref, item.remove_mode) for item in core.exclusions("emulation")] == [(("share", "SBER"),
                                                                                         "no_entries")]
    assert core.record_membership("emulation", remove=["SBER"], exclude=[("share", "SBER")]).outcome == IGNORED
    outcome = core.record_membership("emulation", include=[("share", "SBER")], action="include")
    assert outcome.generation == 3 and core.exclusions("emulation") == ()
    assert [item["action"] for item in core.commands("emulation")] == ["include", "remove", "exclude", "launch"]


# --- сверщик ----------------------------------------------------------------------------------------
class Resolver:
    """Брокер: акция — тикер, NG — контракт из ``self.ng``; TCSG не подтверждается."""

    def __init__(self):
        self.ng = NG_DEC
        self.calls = []

    def __call__(self, refs):
        self.calls.append(list(refs))
        result = {}
        for kind, key in refs:
            if key == "TCSG":
                result[(kind, key)] = "Брокер не подтвердил рабочий инструмент: свечи по нему недоступны."
            elif kind == "share":
                result[(kind, key)] = Resolved(Instrument(key, key, "share", key), Member(key, card(key, "share")))
            else:
                result[(kind, key)] = Resolved(Instrument("NG", self.ng.key, "future", self.ng.name), self.ng)
        return result


@pytest.fixture
def composer(core):
    state = {"catalog": catalog(), "clock": 0.0}
    resolver, added = Resolver(), []
    composer = EmulationComposer(core_state=core, catalog=lambda: state["catalog"], resolve=resolver, block_days=2,
                                 on_added=added.extend, clock=lambda: state["clock"], now=lambda: NOW)
    return composer, core, state, resolver, added


def _members(core):
    return {member.key: member.active for member in core.desired("emulation").members}


def test_sync_adds_instrument_and_waits_for_reason_to_sync_again(composer):
    composer, core, state, resolver, added = composer
    outcome = composer.sync()
    assert outcome.outcome == ACCEPTED and _members(core) == {"SBER": True, "NGZ6": True}
    assert [item.ticker for item in added] == ["NGZ6"]
    assert core.commands("emulation")[0]["action"] == "catalog"
    assert composer.sync() is None and resolver.calls == [[("future", "NG")]]      # ни ревизии, ни часа
    state["clock"] = 3600.0
    assert composer.sync() is None and len(resolver.calls) == 1                     # час: менять нечего


def test_sync_removes_instrument_whose_bindings_left(composer):
    composer, core, state, _, _ = composer
    composer.sync()
    state["catalog"] = catalog({"SBER": []}, revision=2)
    composer.sync()
    assert _members(core) == {"SBER": False, "NGZ6": True}
    assert core.desired("emulation").members[0].remove_mode == "no_entries"


def test_unresolved_does_not_block_and_is_retried(composer):
    composer, core, state, resolver, _ = composer
    tcsg = Assignment("share-tcsg-flat", "flat_triangle", "levels_rr", timeframe="1h")
    state["catalog"] = catalog({"SBER": [SBER_FLAT], "TCSG": [tcsg]})
    composer.sync()
    assert "NGZ6" in _members(core) and "TCSG" not in _members(core)
    assert "свечи" in composer.unresolved()[("share", "TCSG")]
    state["clock"] = 3600.0
    composer.sync()
    assert resolver.calls[-1] == [("share", "TCSG")]
    state["catalog"] = catalog({"SBER": [SBER_FLAT], "TCSG": []}, revision=2)
    composer.sync()
    assert composer.unresolved() == {}                                              # больше не нужен


def test_rollover_adds_next_contract_and_drains_old(composer, core):
    composer, core, state, resolver, _ = composer
    core.record_membership("emulation", add=[NG_NOV])
    composer.sync()
    assert _members(core) == {"SBER": True, "NGX6": False, "NGZ6": True}
    entry = core.commands("emulation")[0]
    assert entry["payload"]["rollover"] == ["NGX6 → NG-12.26"]


def test_rollover_without_next_contract_keeps_member(composer, core):
    composer, core, state, resolver, _ = composer
    core.record_membership("emulation", add=[NG_NOV])
    resolver.ng = NG_NOV                                       # следующего контракта ещё нет
    assert composer.sync() is None and _members(core) == {"SBER": True, "NGX6": True}


def test_sync_waits_for_running_contour(composer, core):
    composer, core, _, resolver, _ = composer
    core.record_stop("emulation", "no_entries")
    assert composer.sync(force=True) is None and resolver.calls == []


def test_exclude_and_include_commands(composer):
    composer, core, state, resolver, added = composer
    composer.sync()
    outcome = composer.exclude(["NG-12.26"], "no_entries")
    assert outcome.status == 202 and _members(core)["NGZ6"] is False
    assert [item.ref for item in core.exclusions("emulation")] == [("future", "NG")]
    state["catalog"] = catalog(revision=2)
    composer.sync()
    assert _members(core)["NGZ6"] is False                                          # исключённый не вернулся
    assert composer.exclude(["NG-12.26"], "no_entries").status == 200               # повтор
    outcome = composer.include(["NG"])
    assert outcome.status == 202 and _members(core)["NGZ6"] is True and core.exclusions("emulation") == ()
    assert composer.include(["SBER"]).status == 200                                 # уже торгует


def test_commands_are_strict(composer):
    composer, core, state, _, _ = composer
    composer.sync()
    outcome = composer.exclude(["SBER", "AFLT"], "no_entries")
    assert outcome.status == 422 and outcome.payload["rejections"][0]["token"] == "AFLT"
    assert _members(core)["SBER"] is True
    state["catalog"] = catalog({"SBER": [SBER_FLAT], "GAZP": []}, revision=2)
    outcome = composer.include(["GAZP"])
    assert outcome.status == 422 and "активируйте привязку" in outcome.payload["rejections"][0]["reason"]


def test_close_all_over_rolled_contract_does_not_exclude_family(composer, core):
    composer, core, _, _, _ = composer
    core.record_membership("emulation", add=[NG_NOV])
    composer.sync()                                            # NG-11.26 снят переходом
    outcome = composer.exclude(["NG-11.26"], "close_all")
    assert outcome.status == 202 and core.exclusions("emulation") == ()
    assert {member.key: member.remove_mode for member in core.desired("emulation").members}["NGX6"] == "close_all"


# --- процесс: доведение сделок привязки ------------------------------------------------------------------
class DrainManager:
    def __init__(self):
        self.open, self.stops = {"share-sber-flat"}, []

    def hold_entries(self, held):
        pass

    def stop_contour(self, mode):
        return ()

    def stop_assignment(self, binding_id, mode):
        self.stops.append((binding_id, mode))
        return ()

    def open_assignments(self):
        return set(self.open)

    def contour_remainder(self, key=None, *, assignment_id=None):
        if assignment_id is not None:
            return (1, 0) if assignment_id in self.open else (0, 0)
        return (len(self.open), 0)


class DrainRoster:
    def __init__(self, ids=()):
        self.ids, self.kept, self.dropped, self.rebinds = set(ids), [], [], []

    def keys(self):
        return {"SBER"}                                        # SBER уже торгует

    def assignment_ids(self):
        return set(self.ids)

    def keep(self, kind, key, assignment):
        self.kept.append((kind, key, assignment.id))
        self.ids.add(assignment.id)

    def drop(self, kind, key, binding_id):
        self.dropped.append(binding_id)
        self.ids.discard(binding_id)

    def rebind(self, catalog, *, everything, keep=(), touched=()):
        self.rebinds.append(sorted(item[2].id for item in keep))
        return []


class Follower:
    def __init__(self, before):
        self.catalog, self.update = before, None

    @property
    def revision(self):
        return self.catalog.revision

    def poll(self):
        update, self.update = self.update, None
        if update is not None:
            self.catalog = update.catalog
        return update

    def push(self, after):
        self.update = CatalogUpdate(self.catalog, after, frozenset(), frozenset(), frozenset())


def _contour(tmp_path, follower):
    return ContourControl(core_db=tmp_path / "core.sqlite3", contour_id="emulation",
                          journal_db=tmp_path / "trades.sqlite3", status_path=tmp_path / "status.json",
                          request_stop=lambda reason: None, catalog=follower)


def tick(contour):
    contour.before_tick()
    contour.after_tick()


def test_draft_with_open_trade_is_drained_then_dropped(core, tmp_path):
    follower = Follower(catalog())
    contour, manager, roster = _contour(tmp_path, follower), DrainManager(), DrainRoster({"share-sber-flat"})
    contour.start(manager, roster)
    follower.push(catalog({"SBER": []}, revision=2))
    tick(contour)
    assert roster.rebinds == [["share-sber-flat"]] and ("share-sber-flat", "no_entries") in manager.stops
    assert read_status(tmp_path / "status.json")["draining_bindings"] == ["share-sber-flat"]
    manager.open.clear()
    tick(contour)
    assert roster.dropped == ["share-sber-flat"] and manager.stops[-1] == ("share-sber-flat", None)
    assert read_status(tmp_path / "status.json")["draining_bindings"] == []


def test_binding_back_to_active_lifts_entry_stop(core, tmp_path):
    follower = Follower(catalog())
    contour, manager, roster = _contour(tmp_path, follower), DrainManager(), DrainRoster({"share-sber-flat"})
    contour.start(manager, roster)
    follower.push(catalog({"SBER": []}, revision=2))
    tick(contour)
    follower.push(catalog(revision=3))
    tick(contour)
    assert manager.stops[-1] == ("share-sber-flat", None) and roster.rebinds[-1] == []


def test_restart_reads_draft_of_open_trade_from_catalog(core, tmp_path):
    store = CatalogStore(tmp_path / "core.sqlite3")
    store.import_catalog(catalog(), source="robot.toml")
    store.set_binding_status("share-sber-flat", "draft")
    contour, manager, roster = _contour(tmp_path, None), DrainManager(), DrainRoster()
    contour.start(manager, roster)
    assert roster.kept == [("share", "SBER", "share-sber-flat")]
    assert manager.stops == [("share-sber-flat", "no_entries")]
    assert read_status(tmp_path / "status.json")["draining_bindings"] == ["share-sber-flat"]
