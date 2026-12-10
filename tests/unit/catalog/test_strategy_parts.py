"""Описания фильтров, выходов, режимов кластеров и правила совместимости (add-strategy-parts-api)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from src.catalog import validation
from src.catalog.parts import Choice, part_options, parts_reference
from src.clusters.settings import CLUSTER_MODES_ABOUT, MODES
from src.config import TIMEFRAMES
from src.decision.filters import FILTER_TYPES, filter_about, filter_refusal
from src.part_about import PartAbout, check_about
from src.strategies.registry import strategy_names
from src.trade_management.profiles import PatternTargetsProfile
from src.trade_management.profiles.registry import exit_refusal, get_profile_definition, profile_names

LADDER = tuple(TIMEFRAMES)
# Боевые стратегии; интеграционные тесты регистрируют в общем реестре свои (always_buy).
STRATEGIES = ["flat_triangle", "harmonic_abcd", "ma_cloud_rsi_macd", "macd_rsi_stoch"]
PATTERN_REASON = ("Выходу «Цели фигуры» нужны ориентиры фигуры A, B, C, D, а стратегия «Флэт: Боллинджер + RSI + "
                  "Стохастик» их не даёт.")
SCREEN_REASON = "Фильтру «Старшие ТФ» с множителем 5 нужны два таймфрейма старше рабочего 1d, а таких нет."


# --- описания -------------------------------------------------------------------------
def test_filter_descriptions():
    assert list(FILTER_TYPES) == ["raw", "basic_levels", "triple_screen"]
    assert [filter_about(kind).title for kind in FILTER_TYPES] == ["Без фильтра", "По тренду", "Старшие ТФ"]
    assert [kind for kind in FILTER_TYPES if filter_about(kind).requires] == ["triple_screen"]
    assert validation.FILTER_TYPES == tuple(FILTER_TYPES)


def test_exit_descriptions_come_from_classes():
    assert profile_names() == ("atr_trend", "cluster_exits", "levels_rr", "ma_cloud", "pattern_targets")
    titles = {name: get_profile_definition(name).about.title for name in profile_names()}
    assert titles == {"atr_trend": "ATR-трейлинг", "levels_rr": "От уровня, цели в R", "ma_cloud": "По облаку MA",
                      "pattern_targets": "Цели фигуры", "cluster_exits": "Кластерный выход"}
    definition = get_profile_definition("pattern_targets")
    assert definition.about is PatternTargetsProfile.ABOUT
    assert definition.required_strategy_capabilities == PatternTargetsProfile.REQUIRED_STRATEGY_CAPABILITIES
    # Типы профилей управления справочника — те же, что в реестре выходов.
    assert set(validation.MANAGEMENT_TYPES) == set(profile_names())


def test_cluster_mode_descriptions():
    assert tuple(CLUSTER_MODES_ABOUT) == MODES == ("off", "shadow", "enforce")
    assert [CLUSTER_MODES_ABOUT[mode].title for mode in MODES] == ["Выключены", "В тени", "Решают"]


def test_part_without_full_description_is_refused():
    with pytest.raises(ValueError, match="нет описания"):
        check_about("new_filter", None, PartAbout)
    with pytest.raises(ValueError, match="summary"):
        check_about("new_filter", PartAbout(title="Новый", summary=" "), PartAbout)


# --- правила ---------------------------------------------------------------------------
@pytest.mark.parametrize("timeframe, multiplier, refused", [
    ("1h", 5, False), ("4h", 5, False), ("1d", 5, True), ("1w", 5, True), ("1M", 5, True),
    ("4h", 8, True), ("1h", 4, False)])
def test_filter_refusal_triple_screen(timeframe, multiplier, refused):
    reason = filter_refusal("triple_screen", {"multiplier": multiplier}, timeframe, LADDER)
    assert (reason is not None) == refused
    if refused:
        assert f"множителем {multiplier}" in reason and f"рабочего {timeframe}" in reason


def test_filter_refusal_text_and_other_types():
    assert filter_refusal("triple_screen", {}, "1d", LADDER) == SCREEN_REASON
    assert filter_refusal("raw", {}, "1M", LADDER) is None
    assert filter_refusal("basic_levels", {}, "1M", LADDER) is None


def test_exit_refusal_matrix():
    refused = {(strategy, exit_type) for strategy in STRATEGIES for exit_type in profile_names()
               if exit_refusal(exit_type, strategy)}
    assert refused == {("flat_triangle", "pattern_targets"), ("ma_cloud_rsi_macd", "pattern_targets"),
                       ("macd_rsi_stoch", "pattern_targets")} | {
                       (strategy, "cluster_exits") for strategy in STRATEGIES if strategy != "cluster_reversal"}
    assert exit_refusal("pattern_targets", "flat_triangle") == PATTERN_REASON


def test_catalog_validation_uses_same_reasons():
    def binding(**kwargs):
        base = dict(id="share-sber-x", strategy="flat_triangle", management="levels_rr", filter_profile="raw",
                    timeframe="1h", clusters="off", priority=0)
        return SimpleNamespace(**{**base, **kwargs})

    profiles = {"levels_rr": {"type": "levels_rr"}, "pattern_targets": {"type": "pattern_targets"}}
    with pytest.raises(validation.CatalogError) as caught:
        validation._check_binding_fields(binding(management="pattern_targets"), profiles=profiles,
                                         timeframes=LADDER, path="справочник")
    assert str(caught.value) == f"справочник: привязка 'share-sber-x': {PATTERN_REASON}"
    with pytest.raises(validation.CatalogError) as caught:
        validation.validate_triple_screen_hierarchy({"SBER": [binding(filter_profile="triple_screen", timeframe="1d")]},
                                                    5, LADDER, "справочник")
    assert str(caught.value) == f"справочник: привязка 'share-sber-x': {SCREEN_REASON}"
    with pytest.raises(validation.CatalogError, match="Цели фигуры.*'ghost' неизвестна"):
        validation._check_binding_fields(binding(strategy="ghost", management="pattern_targets"), profiles=profiles,
                                         timeframes=LADDER, path="справочник")


# --- справочник частей и варианты ------------------------------------------------------
def test_parts_reference_shape():
    parts = parts_reference()
    assert [item["name"] for item in parts["styles"]] == ["trend", "mean_reversion", "pattern"]
    strategies = {item["name"]: item for item in parts["strategies"]}
    assert list(strategies) == strategy_names() and set(STRATEGIES) <= set(strategies)
    harmonic = strategies["harmonic_abcd"]
    assert harmonic["window"] is None and harmonic["indicators"] == []
    assert harmonic["capabilities"] == [{"name": "pattern_context", "title": "ориентиры фигуры A, B, C, D"}]
    assert all(item["available"] for item in harmonic["exits"] if item["type"] != "cluster_exits")
    flat = {item["type"]: item for item in strategies["flat_triangle"]["exits"]}
    assert list(flat) == list(profile_names())
    assert flat["pattern_targets"] == {"type": "pattern_targets", "available": False, "reason": PATTERN_REASON}
    assert strategies["flat_triangle"]["indicators"][0] == {"key": "bbands", "title": "Боллинджер 20/2",
                                                            "params": {"length": 20, "std": 2.0}}
    assert [item["type"] for item in parts["filters"]] == ["raw", "basic_levels", "triple_screen"]
    assert parts["filters"][2]["defaults"]["multiplier"] == 5 and parts["filters"][0]["defaults"] == {}
    assert [item["mode"] for item in parts["clusters"]] == ["off", "shadow", "enforce"]
    exits = {item["type"]: item for item in parts["exits"]}
    assert exits["pattern_targets"]["requires"] == harmonic["capabilities"] and exits["ma_cloud"]["requires"] == []


def _profile(kind, name, profile_type, parameters=None, status="active"):
    return SimpleNamespace(kind=kind, name=name, profile_type=profile_type, parameters=parameters or {}, status=status)


PROFILES = [_profile("management", "levels_rr", "levels_rr"), _profile("management", "pattern_targets", "pattern_targets"),
            _profile("management", "old", "atr_trend", status="archived"),
            _profile("filter", "basic_levels", "basic_levels"), _profile("filter", "screen", "triple_screen"),
            _profile("filter", "screen_m8", "triple_screen", {"multiplier": 8})]


def _binding(binding_id, status="active", **kwargs):
    base = dict(binding_id=binding_id, instrument_type="share", instrument_key="SBER", strategy="flat_triangle",
                timeframe="1h", filter_profile="basic_levels", management="levels_rr", clusters="off", status=status)
    return SimpleNamespace(**{**base, **kwargs})


def test_options_without_choice_everything_available():
    options = part_options(Choice(), profiles=PROFILES, bindings=[], timeframes=LADDER)
    assert [item["name"] for item in options["management"]] == ["levels_rr", "pattern_targets"]   # без архива
    assert [item["name"] for item in options["filters"]] == ["basic_levels", "screen", "screen_m8"]
    assert all(item["available"] for key in ("management", "filters", "clusters", "timeframes") for item in options[key])
    assert options["duplicates"] == []


def test_options_apply_rules():
    options = part_options(Choice(strategy="flat_triangle", timeframe="4h"), profiles=PROFILES, bindings=[],
                           timeframes=LADDER)
    management = {item["name"]: item for item in options["management"]}
    assert management["pattern_targets"]["reason"] == PATTERN_REASON and management["levels_rr"]["available"]
    filters = {item["name"]: item["available"] for item in options["filters"]}
    assert filters == {"basic_levels": True, "screen": True, "screen_m8": False}
    by_filter = part_options(Choice(filter="screen"), profiles=PROFILES, bindings=[], timeframes=LADDER)
    assert [item["timeframe"] for item in by_filter["timeframes"] if not item["available"]] == ["1d", "1w", "1M"]


def test_options_duplicates_ignore_priority_and_archive():
    bindings = [_binding("share-sber-flat", priority=5), _binding("share-sber-old", status="archived"),
                _binding("share-sber-draft", status="draft"), _binding("share-sber-ma", management="ma_cloud"),
                _binding("future-si-flat", instrument_type="future", instrument_key="SI")]
    choice = Choice(strategy="flat_triangle", timeframe="1h", instrument=("share", "SBER"), filter="basic_levels",
                    management="levels_rr", clusters="off")
    found = part_options(choice, profiles=PROFILES, bindings=bindings, timeframes=LADDER)["duplicates"]
    assert [item.binding_id for item in found] == ["share-sber-flat", "share-sber-draft"]
    partial = Choice(strategy="flat_triangle", timeframe="1h", instrument=("share", "SBER"))
    assert part_options(partial, profiles=PROFILES, bindings=bindings, timeframes=LADDER)["duplicates"] == []
