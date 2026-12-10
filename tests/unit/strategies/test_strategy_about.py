"""Описание стратегии входа обязательно и полно (add-strategy-parts-api, strategy-registry)."""

from __future__ import annotations

import pytest

from src.part_about import STYLES, StrategyAbout
from src.strategies.registry import (default_config, register, strategy_about, strategy_capabilities, strategy_names,
                                     strategy_window)

# Боевые стратегии; интеграционные тесты регистрируют в общем реестре свои (always_buy).
STRATEGIES = ["flat_triangle", "harmonic_abcd", "ma_cloud_rsi_macd", "macd_rsi_stoch"]
GOOD = StrategyAbout(title="Тест", style="trend", summary="Покупает всегда.", details="Только для тестов.")


@pytest.fixture
def empty_registry(monkeypatch):
    # Сначала настоящий реестр: иначе обнаружение стратегий пройдёт в подменённый словарь.
    strategy_names()
    monkeypatch.setattr("src.strategies.registry._registry", {})


def _strategy(name: str, about=None):
    attrs = {"NAME": name, "STRATEGY_WINDOW": 1}
    if about is not None:
        attrs["ABOUT"] = about
    return type("Probe", (), attrs)


def test_register_refuses_strategy_without_about(empty_registry):
    with pytest.raises(ValueError, match="'new_strategy'.*ABOUT"):
        register(_strategy("new_strategy"))
    with pytest.raises(ValueError):
        strategy_about("new_strategy")


@pytest.mark.parametrize("about, words", [
    (StrategyAbout(title=" ", style="trend", summary="x", details="y"), "title"),
    (StrategyAbout(title="x", style="trend", summary="", details="y"), "summary"),
    (StrategyAbout(title="x", style="trend", summary="x", details=""), "details"),
    (StrategyAbout(title="x", style="scalping", summary="x", details="y"), "характер 'scalping'.*mean_reversion"),
    (StrategyAbout(title="x", style="trend", summary="x", details="y", capabilities=frozenset({"magic"})),
     "возможности \\['magic'\\]"),
    (StrategyAbout(title="x", style="trend", summary="x", details="y", window=-1), "окно"),
])
def test_register_refuses_incomplete_about(empty_registry, about, words):
    with pytest.raises(ValueError, match=words):
        register(_strategy("probe", about))


def test_register_accepts_complete_about(empty_registry):
    cls = _strategy("probe", GOOD)
    assert register(cls) is cls
    assert strategy_about("probe") is GOOD


def test_all_strategies_are_described():
    assert set(STRATEGIES) <= set(strategy_names())
    for name in strategy_names():
        about = strategy_about(name)
        assert about.title.strip() and about.summary.strip() and about.details.strip(), name
        assert about.style in STYLES
    styles = {name: strategy_about(name).style for name in STRATEGIES}
    assert styles == {"flat_triangle": "mean_reversion", "harmonic_abcd": "pattern", "ma_cloud_rsi_macd": "trend",
                      "macd_rsi_stoch": "trend"}


def test_windows_and_capabilities():
    assert {name: strategy_window(name) for name in STRATEGIES} == {
        "flat_triangle": 1, "harmonic_abcd": None, "ma_cloud_rsi_macd": 6, "macd_rsi_stoch": 5}
    assert {name for name in STRATEGIES if strategy_capabilities(name)} == {"harmonic_abcd"}
    assert strategy_capabilities("harmonic_abcd") == {"pattern_context"}


def test_indicators_come_from_default_config():
    titles = {name: [item.chart.title for item in default_config(name).indicators] for name in STRATEGIES}
    assert titles == {"flat_triangle": ["Боллинджер 20/2", "RSI 14", "Стохастик 5/3/3"], "harmonic_abcd": [],
                      "ma_cloud_rsi_macd": ["Облако MA 10/40", "RSI 14", "MACD 12/26/9"],
                      "macd_rsi_stoch": ["MACD 12/26/9", "RSI 14", "Стохастик 14/3/3"]}
