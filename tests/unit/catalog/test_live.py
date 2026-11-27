"""Справочник на ходу (add-binding-catalog-edit): снимок робота, ревизия на границе тика контура."""

from __future__ import annotations

import logging
from dataclasses import replace

import pytest

from src.assembly.contour import _Roster
from src.assembly.contour_control import ContourControl, read_status
from src.assembly.core_state import CoreStateStore, Member
from src.broker_contour.bindings import binding_member
from src.broker_contour.control import BrokerControl
from src.catalog import BindingCatalog, CatalogError
from src.catalog.live import (CatalogFollower, LiveCards, LiveCatalog, diff_catalogs, journal_lines,
                              replace_assignments)
from src.catalog.model import instrument_assignments
from src.catalog.store import CatalogStore, read_snapshot
from src.events.bus import EventBus
from src.instruments.model import Instrument
from src.notifier.telegram_templates import catalog_change_text, render_broker_account
from src.strategies.contracts import Assignment
from tests.unit.broker_contour.test_broker_control import CONTRACT, NG, FakeManager, FakeRoster, _card

MACD = Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", timeframe="15m")
FLAT = Assignment("future-ng-flat", "flat_triangle", "levels_rr", timeframe="1h")
SBER = Assignment("share-sber-flat", "flat_triangle", "levels_rr", timeframe="1h")
CATALOG = BindingCatalog.from_mappings({"SBER": [SBER]}, {"NG": [MACD, FLAT]})


@pytest.fixture
def store(tmp_path):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    result = CatalogStore(path)
    result.import_catalog(CATALOG, source="robot.toml")
    return result


def _edit(store, binding_id, **changes):
    return store.update_binding(binding_id, changes, validate=lambda assignment: None)


def _follower(store, clock=None):
    return CatalogFollower(store.path, catalog=read_snapshot(store.path), load=lambda: read_snapshot(store.path),
                           contour_id="sandbox", every_secs=5, clock=clock or (lambda: 0.0))


# --- снимок робота ---------------------------------------------------------------------
def test_live_catalog_refresh_cards_and_listeners(store):
    live = LiveCatalog(store, store.snapshot)
    seen = []
    live.on_change(lambda catalog: seen.append(catalog.revision))
    cards = LiveCards(live)
    assert cards["share-sber-flat"]["filter"] == "basic_levels" and len(cards) == 3
    _edit(store, "share-sber-flat", filter_profile="raw")
    assert cards["share-sber-flat"]["filter"] == "basic_levels"    # до refresh — прежняя ревизия
    live.refresh()
    assert cards["share-sber-flat"]["filter"] == "raw" and seen == [2]
    live.refresh()
    assert seen == [2]                                               # без новой ревизии слушатели молчат


def test_live_catalog_keeps_previous_on_bad_snapshot(store, caplog):
    calls = []

    def load():
        calls.append(1)
        if len(calls) > 1:
            raise CatalogError("core.sqlite3: привязка 'x' ссылается на неизвестный management 'gone'")
        return store.snapshot()

    live = LiveCatalog(store, load)
    with caplog.at_level(logging.ERROR):
        assert live.refresh().revision == 1
    assert "не перечитан" in caplog.text


# --- наблюдатель контура ----------------------------------------------------------------
def test_follower_new_revision_throttle_and_journal(store):
    now = [0.0]
    follower = _follower(store, lambda: now[0])
    assert follower.poll() is None
    _edit(store, "future-ng-macd", management="atr_trend")
    now[0] = 3.0
    assert follower.poll() is None                     # не чаще раза в 5 с
    now[0] = 6.0
    update = follower.poll()
    assert update is not None and follower.revision == 2
    assert update.changed == {"future-ng-macd"} and not update.added and not update.removed
    assert journal_lines(update, "future-ng-macd") == (1, 2, ["управление levels_rr → atr_trend"])
    now[0] = 12.0
    assert follower.poll() is None


def test_follower_skips_bad_snapshot_once(store, caplog):
    now = [0.0]
    broken = [False]

    def load():
        if broken[0]:
            raise CatalogError("core.sqlite3: привязка 'future-ng-macd' ссылается на неизвестный management 'gone'")
        return read_snapshot(store.path)

    follower = CatalogFollower(store.path, catalog=read_snapshot(store.path), load=load, contour_id="account",
                               every_secs=0, clock=lambda: now[0])
    broken[0] = True
    _edit(store, "future-ng-macd", management="atr_trend")
    with caplog.at_level(logging.ERROR):
        assert follower.poll() is None
        assert follower.poll() is None
    assert caplog.text.count("не применён") == 1 and follower.revision == 1
    broken[0] = False
    _edit(store, "future-ng-macd", management="levels_rr")
    assert follower.poll().catalog.revision == 3


def test_follower_without_database(tmp_path):
    follower = CatalogFollower(tmp_path / "none.sqlite3", catalog=CATALOG, load=lambda: CATALOG, every_secs=0)
    assert follower.poll() is None


def test_diff_and_replace_assignments(store):
    _edit(store, "future-ng-macd", priority=3)
    store.set_binding_status("future-ng-flat", "archived")
    new = read_snapshot(store.path)
    assert diff_catalogs(CATALOG, new) == ({"future-ng-macd"}, frozenset(), {"future-ng-flat"})

    # Контур на брокере: только привязки состава, пропавшая остаётся прежней.
    broker = ({}, {"NG": [MACD, FLAT]})
    assert replace_assignments(broker, new, everything=False) == {"future-ng-macd"}
    assert broker[1]["NG"][0].priority == 3 and broker[1]["NG"][1] is FLAT
    # Эмуляция: словари = все активные привязки снимка (те же объекты словарей).
    emulation = ({"SBER": [SBER]}, {"NG": [MACD, FLAT]})
    share = emulation[0]
    assert replace_assignments(emulation, new, everything=True) == {"future-ng-macd", "future-ng-flat"}
    assert emulation[0] is share and [item.id for item in emulation[1]["NG"]] == ["future-ng-macd"]


# --- бот: словари и кэши требований ------------------------------------------------------
class FakeLive:
    def __init__(self):
        self.requirements = {"future-ng-macd": {"15m": 60}}
        self.depths = {"future-ng-macd": {"15m": 150}}


class FakeBot:
    def __init__(self, instruments, share, future):
        self._instruments = instruments
        self._share_strategies, self._future_strategies = share, future
        self._binding_minimums = {"future-ng-macd": 60}
        self._live_analysis = FakeLive()

    def _strategies_for(self, instrument):
        return instrument_assignments(instrument, self._share_strategies, self._future_strategies)

    def forget_bindings(self, ids):
        from src.bot.trading_bot import TradingBot

        TradingBot.forget_bindings(self, ids)


NG_INSTRUMENT = Instrument("NG-12.26", "NGZ6", "future", short_name="NG-12.26", family="NG")
SBER_INSTRUMENT = Instrument("SBER", "SBER", "share")


def test_roster_rebind_reports_changed_instruments_and_new_timeframes():
    bot = FakeBot([NG_INSTRUMENT, SBER_INSTRUMENT], {"SBER": [SBER]}, {"NG": [MACD]})
    roster = _Roster(bot, runtime=None, cache=None)
    settings = BindingCatalog.from_mappings({"SBER": [SBER]}, {"NG": [replace(MACD, filter_profile="raw")]})
    affected = roster.rebind(settings, everything=True)
    assert [(item.short_name, new_tf) for item, new_tf in affected] == [("NG-12.26", False)]
    assert bot._binding_minimums == {} and bot._live_analysis.requirements == {} and bot._live_analysis.depths == {}
    grown = BindingCatalog.from_mappings({"SBER": [SBER]}, {"NG": [replace(MACD, filter_profile="raw"), FLAT]})
    assert [(item.ticker, new_tf) for item, new_tf in roster.rebind(grown, everything=True)] == [("NGZ6", True)]


# --- эмуляция ---------------------------------------------------------------------------
class RebindRoster:
    """Состав эмуляции для ``ContourControl``: инструмент NG, у которого появился новый ТФ."""

    def __init__(self, affected):
        self.affected, self.calls, self.ready_now = affected, [], False

    def keys(self):
        return {"NGZ6"}

    def rebind(self, catalog, *, everything, keep=(), touched=()):
        self.calls.append(("rebind", catalog.revision, everything))
        return self.affected

    def warm(self, instrument):
        self.calls.append(("warm", instrument.ticker))
        return True

    def ready(self, instrument):
        return self.ready_now

    def admit(self, instrument, contracts=None):
        self.calls.append(("admit", instrument.ticker))


class Manager:
    def hold_entries(self, held):
        pass

    def stop_contour(self, mode):
        return ()

    def contour_remainder(self):
        return (0, 0)


def test_emulation_applies_revision_and_rewarms_new_timeframe(store, tmp_path):
    CoreStateStore(store.path).record_launch("emulation", "emulation", [NG], members=[Member("NGZ6", NG)])
    follower = CatalogFollower(store.path, catalog=read_snapshot(store.path), load=lambda: read_snapshot(store.path),
                               every_secs=0)
    contour = ContourControl(core_db=store.path, contour_id="emulation", journal_db=tmp_path / "trades.sqlite3",
                             status_path=tmp_path / "status.json", request_stop=lambda reason: None, catalog=follower)
    roster = RebindRoster([(NG_INSTRUMENT, True)])
    contour.start(Manager(), roster)
    assert read_status(tmp_path / "status.json")["catalog_revision"] == 1
    contour.before_tick()
    contour.after_tick()
    assert roster.calls == []                           # ревизия прежняя — словари не трогаются
    _edit(store, "future-ng-macd", priority=2)
    contour.before_tick()
    assert roster.calls[:2] == [("rebind", 2, True), ("warm", "NGZ6")]
    contour.before_tick()
    assert ("admit", "NGZ6") not in roster.calls        # ждёт готовности пары
    roster.ready_now = True
    contour.before_tick()
    contour.after_tick()
    assert roster.calls[-1] == ("admit", "NGZ6")
    assert read_status(tmp_path / "status.json")["catalog_revision"] == 2


# --- контур на брокере -------------------------------------------------------------------
def test_broker_control_swaps_member_bindings_and_notifies(store, tmp_path):
    core = CoreStateStore(store.path)
    changed, statuses, (share, future) = [], [], ({}, {})
    control = BrokerControl(core_db=store.path, contour_id="account", index=CATALOG.index(), strategies=(share, future),
                            request_stop=lambda reason: None, status=lambda **fields: statuses.append(fields),
                            catalog=_follower(store, lambda: 100.0 + len(statuses) * 10),
                            on_catalog=lambda update, ids: changed.append((update.catalog.revision, ids)))
    core.record_launch("account", "account", [], source="api", members=[binding_member(_card(MACD), NG, CONTRACT)])
    control.start(FakeManager(), FakeRoster())
    control.write()
    assert future == {"NG": [MACD]} and statuses[-1]["catalog_revision"] == 1
    # Правка не из состава — без сообщения; правка привязки состава — новая ревизия в словарях и сообщение.
    _edit(store, "future-ng-flat", priority=4)
    control.apply()
    control.write()
    assert changed == [] and statuses[-1]["catalog_revision"] == 2
    _edit(store, "future-ng-macd", management="atr_trend")
    control.apply()
    control.write()
    assert future["NG"][0].management == "atr_trend" and changed == [(3, ["future-ng-macd"])]
    # Новая активная привязка доступна для состава без перезапуска.
    store.create_binding(instrument_type="future", key="NG", strategy="levels", timeframe="5m", management="levels_rr",
                         filter_profile="raw", priority=0, clusters="off", status="active", binding_id="future-ng-new",
                         default_timeframe="1h", validate=lambda assignment: None)
    control.apply()
    core.record_bindings("account", "account", add=[binding_member({**_card(MACD), "id": "future-ng-new"}, NG,
                                                                    CONTRACT)])
    control.apply()
    assert [item.id for item in future["NG"]] == ["future-ng-macd", "future-ng-new"]


def test_catalog_change_message():
    event = {"contour": "account", "kind": "catalog_changed", "account": "…1234", "binding": "future-si-levels",
             "revision_before": 3, "revision_after": 4, "catalog_revision": 9,
             "changes": ["управление levels_rr → atr_trend", "фильтр raw → basic_levels"]}
    assert catalog_change_text(event) == ("Справочник: привязка future-si-levels — ревизия 3 → 4: управление "
                                          "levels_rr → atr_trend; фильтр raw → basic_levels")
    text = render_broker_account(event)
    assert "Правка привязки" in text and "открытые сделки идут по своему плану" in text


def test_broker_contour_publishes_catalog_change(store):
    from types import SimpleNamespace

    from src.broker_contour.notify import BrokerNotifier
    from src.broker_contour.process import BrokerContour

    from src.events.types import EventType

    class Sink:
        supported_types = frozenset({EventType.BROKER_ACCOUNT})

        def handle(self, event):
            events.append(event)

    bus, events = EventBus(), []
    bus.subscribe(Sink())
    holder = SimpleNamespace(notifier=BrokerNotifier(bus, contour="account", account_tail="…1234"))
    follower = _follower(store)
    _edit(store, "future-ng-macd", filter_profile="raw", priority=2)
    update = follower.poll()
    BrokerContour._catalog_changed(holder, update, ["future-ng-macd"])
    payload = events[0].payload
    assert (payload["kind"], payload["binding"], payload["revision_before"], payload["revision_after"]) == (
        "catalog_changed", "future-ng-macd", 1, 2)
    assert list(payload["changes"]) == ["фильтр basic_levels → raw", "приоритет 0 → 2"]
