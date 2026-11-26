"""Источник справочника из конфигурации и проверки привязок (refactor-binding-catalog)."""

import pytest

from src.catalog import TOML_REVISION, CatalogError, TomlCatalogSource
from src.catalog.validation import validate_entry, validate_ids_and_management, validate_tables
from src.strategies.contracts import Assignment

TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")


def _source(share=None, future=None, multiplier=5):
    config = {"share_strategies": share or {}, "future_strategies": future or {}}
    return TomlCatalogSource(config, default_timeframe="1h", timeframes=TIMEFRAMES,
                             triple_screen_multiplier=multiplier, path="robot.toml")


def _entry(binding_id, **kwargs):
    return {"id": binding_id, "name": kwargs.pop("name", "macd_rsi_stoch"),
            "management": kwargs.pop("management", "levels_rr"), **kwargs}


def test_cascade_defaults_and_revision():
    catalog = _source(
        share={"SBER": {"strategies": [_entry("a", tf="15m"), _entry("b")], "timeframe": "4h"},
               "GAZP": {"strategies": [_entry("c", filter="raw", priority=2, clusters="shadow")]}},
        future={"NG": {"strategies": [_entry("d")]}},
    ).load()
    assert catalog.revision == TOML_REVISION == 0
    assert catalog.share == {
        "SBER": [Assignment("a", "macd_rsi_stoch", "levels_rr", timeframe="15m"),
                 Assignment("b", "macd_rsi_stoch", "levels_rr", timeframe="4h")],
        "GAZP": [Assignment("c", "macd_rsi_stoch", "levels_rr", "raw", 2, timeframe="1h", clusters="shadow")],
    }
    assert catalog.future == {"NG": [Assignment("d", "macd_rsi_stoch", "levels_rr", timeframe="1h")]}
    assert [(item.key, item.timeframe) for item in catalog.instruments] == [("SBER", "4h"), ("GAZP", None),
                                                                            ("NG", None)]


def test_duplicate_id_across_kinds_is_rejected():
    with pytest.raises(CatalogError, match="id привязки должен быть глобально уникальным"):
        _source(share={"SBER": {"strategies": [_entry("same")]}},
                future={"NG": {"strategies": [_entry("same")]}}).load()


def test_unknown_timeframe_is_rejected_with_place():
    with pytest.raises(CatalogError, match=r"недопустимый таймфрейм '2h' \(tf привязки 'macd_rsi_stoch' для 'SBER'\)"):
        _source(share={"SBER": {"strategies": [_entry("a", tf="2h")]}}).load()
    with pytest.raises(CatalogError, match=r"недопустимый таймфрейм '2h' \(timeframe тикера 'SBER'\)"):
        _source(share={"SBER": {"strategies": [_entry("a")], "timeframe": "2h"}}).load()


def test_triple_screen_hierarchy_outside_ladder_is_rejected():
    with pytest.raises(CatalogError, match="robot.toml: привязка 'SBER'.*triple_screen"):
        _source(share={"SBER": {"strategies": [_entry("a", tf="1d", filter="triple_screen")]}}).load()


def test_entry_and_table_shape():
    with pytest.raises(CatalogError, match="незнакомые ключи \\['bogus'\\]"):
        validate_entry(_entry("a", bogus=1), "SBER", "robot.toml")
    with pytest.raises(CatalogError, match="требует непустой строковый ключ 'management'"):
        validate_entry({"id": "a", "name": "macd_rsi_stoch"}, "SBER", "robot.toml")
    with pytest.raises(CatalogError, match="привязка 'a'"):
        validate_entry(_entry("a", clusters="loud"), "SBER", "robot.toml")
    with pytest.raises(CatalogError, match="плоский список более не поддерживается"):
        validate_tables({"SBER": ["macd_rsi_stoch"]}, "share_strategies", "robot.toml")
    assert validate_tables({"SBER": {"strategies": [_entry("a")]}}, "share_strategies", "robot.toml") == {
        "SBER": {"strategies": [_entry("a")], "timeframe": None}}


def test_ids_and_management_rules():
    profiles = {"levels_rr": {"type": "levels_rr"}, "pattern_targets": {"type": "pattern_targets"}}
    config = {"share_strategies": {"SBER": {"strategies": [_entry("a")]}},
              "future_strategies": {"NG": {"strategies": [_entry("a")]}}}
    with pytest.raises(CatalogError, match="повторяющийся id привязки 'a'"):
        validate_ids_and_management(config, "robot.toml")
    unknown = {"share_strategies": {"SBER": {"strategies": [_entry("a", management="ghost")]}},
               "trade_management_profiles": profiles}
    with pytest.raises(CatalogError, match="ссылается на неизвестный management 'ghost'"):
        validate_ids_and_management(unknown, "robot.toml")
    pattern = {"share_strategies": {"SBER": {"strategies": [_entry("a", management="pattern_targets")]}},
               "trade_management_profiles": profiles}
    with pytest.raises(CatalogError, match="pattern_targets несовместим со стратегией 'macd_rsi_stoch'"):
        validate_ids_and_management(pattern, "robot.toml")
    harmonic = {"share_strategies": {"SBER": {"strategies": [_entry("a", name="harmonic_abcd",
                                                                     management="pattern_targets")]}},
                "trade_management_profiles": profiles}
    validate_ids_and_management(harmonic, "robot.toml")
