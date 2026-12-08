"""Снимок справочника привязок и его запросы (refactor-binding-catalog)."""

from src.broker_contour.bindings import binding_catalog
from src.catalog import BindingCatalog, CatalogInstrument
from src.instruments import Instrument
from src.strategies.contracts import Assignment


def _a(binding_id, timeframe="1h", **kwargs):
    return Assignment(binding_id, kwargs.pop("strategy", "macd_rsi_stoch"), kwargs.pop("management", "levels_rr"),
                      timeframe=timeframe, **kwargs)


SBER = Instrument("SBER", "SBER", "share", "SBER", "uid-sber")
NG = Instrument("NG", "NGZ6", "future", "NG-12.26", "uid-ng")
RTS = Instrument("RI", "RIZ6", "future", "RTS-12.26", "uid-ri")
UNKNOWN = Instrument("XX", "XXZ6", "future", None, "uid-xx")

SHARE = {"SBER": [_a("sber-macd", "1h"), _a("sber-flat", "4h", strategy="flat_triangle")],
         "GAZP": [_a("gazp-macd", "15m", clusters="shadow")]}
FUTURE = {"NG": [_a("ng-macd", "1h")], "RI": [_a("ri-macd", "5m")], "XX": [_a("xx-macd", "1d")]}
CATALOG = BindingCatalog.from_mappings(SHARE, FUTURE)


def test_from_mappings_keeps_configuration_order_and_kinds():
    assert [(item.key, item.instrument_type) for item in CATALOG.instruments] == [
        ("SBER", "share"), ("GAZP", "share"), ("NG", "future"), ("RI", "future"), ("XX", "future")]
    assert [item.id for item in CATALOG.bindings()] == [
        "sber-macd", "sber-flat", "gazp-macd", "ng-macd", "ri-macd", "xx-macd"]
    assert CATALOG.revision == 0
    assert CATALOG.share == SHARE and CATALOG.future == FUTURE
    assert CATALOG.strategies == (SHARE, FUTURE)


def test_mappings_are_copies_snapshot_is_not_spoiled():
    share = CATALOG.share
    share["SBER"].append(_a("intruder"))
    share["LKOH"] = [_a("lkoh")]
    assert CATALOG.share == SHARE
    assert CATALOG.binding("intruder") is None


def test_binding_index_and_cards():
    assert CATALOG.binding("ng-macd") == FUTURE["NG"][0]
    assert CATALOG.binding("missing") is None
    assert CATALOG.index() == {
        "sber-macd": ("share", "SBER", SHARE["SBER"][0]), "sber-flat": ("share", "SBER", SHARE["SBER"][1]),
        "gazp-macd": ("share", "GAZP", SHARE["GAZP"][0]), "ng-macd": ("future", "NG", FUTURE["NG"][0]),
        "ri-macd": ("future", "RI", FUTURE["RI"][0]), "xx-macd": ("future", "XX", FUTURE["XX"][0])}
    assert CATALOG.cards() == binding_catalog(SHARE, FUTURE)
    assert CATALOG.cards()["sber-flat"] == {"id": "sber-flat", "instrument": "SBER", "instrument_type": "share",
                                            "strategy": "flat_triangle", "management": "levels_rr",
                                            "filter": "basic_levels", "timeframe": "4h"}


def test_assignments_for_share_family_code_and_two_letters():
    assert CATALOG.assignments_for(SBER) == SHARE["SBER"]
    assert CATALOG.assignments_for(Instrument("LKOH", "LKOH", "share")) == []
    assert CATALOG.assignments_for(NG) == FUTURE["NG"]
    # Семейство RTS без привязок под своим именем — по коду семейства «RI».
    assert CATALOG.assignments_for(RTS) == FUTURE["RI"]
    # Семейство не определилось — по двум буквам тикера.
    assert CATALOG.assignments_for(UNKNOWN) == FUTURE["XX"]
    # Результат — копия: правка не трогает снимок.
    CATALOG.assignments_for(SBER).clear()
    assert CATALOG.assignments_for(SBER) == SHARE["SBER"]


def test_timeframes_and_pairs():
    assert CATALOG.timeframes_for(SBER) == {"1h", "4h"}
    assert CATALOG.pairs([NG, SBER]) == ((NG, "1h"), (SBER, "1h"), (SBER, "4h"))
    assert CATALOG.active_timeframes == frozenset({"1h", "4h", "15m", "5m", "1d"})


def test_clusters_enabled_and_mode():
    assert CATALOG.clusters_enabled and CATALOG.cluster_mode() == "mixed"
    off = BindingCatalog.from_mappings({"SBER": [_a("a")]}, {"NG": [_a("b")]})
    assert not off.clusters_enabled and off.cluster_mode() == "off"
    shadow = BindingCatalog.from_mappings({"SBER": [_a("a", clusters="shadow")]})
    assert shadow.clusters_enabled and shadow.cluster_mode() == "shadow"
    empty = BindingCatalog()
    assert not empty.clusters_enabled and empty.cluster_mode() == "mixed" and empty.active_timeframes == frozenset()


def test_snapshot_is_frozen_and_keeps_instrument_timeframe():
    catalog = BindingCatalog.from_mappings({"SBER": [_a("a")]}, timeframes={("share", "SBER"): "15m"})
    assert catalog.instruments == (CatalogInstrument("SBER", "share", "15m", (_a("a"),)),)
    try:
        catalog.revision = 5
    except AttributeError:
        pass
    else:
        raise AssertionError("снимок справочника должен быть неизменяемым")
