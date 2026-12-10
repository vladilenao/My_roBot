import pytest
from typing import get_args

# Модули стратегий регистрируются в настоящем реестре при сборе тестов, а не внутри теста с подменённым
# реестром (иначе первая регистрация ушла бы в пустой словарь фикстуры и пропала).
import src.strategies.cluster_reversal_strategy  # noqa: F401
import src.strategies.flat_triangle_strategy  # noqa: F401
import src.strategies.harmonic_abcd_strategy  # noqa: F401
import src.strategies.ma_cloud_rsi_macd_strategy  # noqa: F401
import src.strategies.macd_rsi_stoch_strategy  # noqa: F401

from src.strategies.contracts import Assignment, Decision, SignalType
from src.strategies.registry import (
    _discover_strategies,
    all_strategies,
    get_strategy,
    register,
    strategy_names,
    validate_assignments,
)
from src.strategies.names import StrategyName
from src.strategies.base_strategy import StrategyConfig
from src.part_about import StrategyAbout

DUMMY_ABOUT = StrategyAbout(title="Тест", style="trend", summary="Тестовая стратегия.", details="Только для тестов.")


@pytest.fixture(autouse=True)
def clean_registry(monkeypatch):
    monkeypatch.setattr("src.strategies.registry._registry", {})


class DummyStrategy:
    NAME = "dummy_a"
    ABOUT = DUMMY_ABOUT
    STRATEGY_WINDOW = 3

    def __init__(self, config=None):
        pass

    def compute(self, df):
        return df

    def decide(self, ta):
        return Decision(SignalType.HOLD, 0.0)

    def required_history(self):
        return self.STRATEGY_WINDOW + 10


def test_register_returns_class():
    assert register(DummyStrategy) is DummyStrategy


def test_get_strategy_returns_instance():
    register(DummyStrategy)
    config = StrategyConfig(name="dummy_a", strategy_window=3, indicators=())
    strategy = get_strategy("dummy_a", config=config)
    assert strategy.NAME == "dummy_a"
    assert strategy.STRATEGY_WINDOW == 3


def test_unknown_name_raises_with_available_list():
    register(DummyStrategy)
    config = StrategyConfig(name="dummy_a", strategy_window=3, indicators=())
    with pytest.raises(ValueError, match="dummy_a"):
        get_strategy("nonexistent", config=config)


def test_duplicate_name_raises():
    class AnotherDummy:
        NAME = "dummy_a"

    register(DummyStrategy)
    with pytest.raises(ValueError, match="уже зарегистрирована"):
        register(AnotherDummy)


def test_all_strategies_returns_instances():
    register(DummyStrategy)
    strategies = all_strategies()
    assert len(strategies) == 1
    assert isinstance(strategies[0], DummyStrategy)


def test_registry_starts_empty_in_isolation(monkeypatch):
    monkeypatch.setattr("src.strategies.registry._registry", {})
    from src.strategies.registry import _registry as fresh

    assert fresh == {}


def test_literal_names_match_registry():
    from src.strategies.registry import _registry as live
    from src.strategies.macd_rsi_stoch_strategy import MacdRsiStochStrategy
    from src.strategies.flat_triangle_strategy import FlatTriangleStrategy
    from src.strategies.harmonic_abcd_strategy import HarmonicAbcdStrategy
    from src.strategies.ma_cloud_rsi_macd_strategy import MaCloudRsiMacdStrategy
    from src.strategies.cluster_reversal_strategy import ClusterReversalStrategy

    register(ClusterReversalStrategy)
    register(MacdRsiStochStrategy)
    register(FlatTriangleStrategy)
    register(HarmonicAbcdStrategy)
    register(MaCloudRsiMacdStrategy)
    assert set(get_args(StrategyName)) == set(live)


def test_discover_strategies_imports_packages_once(monkeypatch):
    import types

    calls = []
    monkeypatch.setattr("src.strategies.registry._packages_loaded", False)

    mock_package = types.ModuleType("src.strategies")
    mock_package.__path__ = []

    def mock_import(name):
        calls.append(name)
        return mock_package

    monkeypatch.setattr("src.strategies.registry.importlib.import_module", mock_import)

    _discover_strategies()
    _discover_strategies()

    assert calls == ["src.strategies"]


def test_discover_strategies_skips_when_already_loaded(monkeypatch):
    import types

    calls = []
    monkeypatch.setattr("src.strategies.registry._packages_loaded", True)

    mock_package = types.ModuleType("src.strategies")
    mock_package.__path__ = []

    def mock_import(name):
        calls.append(name)
        return mock_package

    monkeypatch.setattr("src.strategies.registry.importlib.import_module", mock_import)

    _discover_strategies()

    assert calls == []


class AlphaDummy:
    NAME = "a_dummy"
    ABOUT = DUMMY_ABOUT
    STRATEGY_WINDOW = 3

    def __init__(self, config=None):
        pass

    def compute(self, df):
        return df

    def decide(self, ta):
        return Decision(SignalType.HOLD, 0.0)


def test_strategy_names_returns_sorted_keys():
    register(DummyStrategy)
    register(AlphaDummy)

    assert strategy_names() == ["a_dummy", "dummy_a"]


def _a(name: str, profile: str = "basic_levels") -> Assignment:
    return Assignment(id=f"test-{name}-{profile}", strategy=name, management="levels_rr", filter_profile=profile, timeframe="1h")


def test_validate_assignments_accepts_known_names():
    register(DummyStrategy)

    validate_assignments({"T1": [_a("dummy_a")], "T2": []})


def test_validate_assignments_lists_unknown_and_available():
    register(DummyStrategy)

    with pytest.raises(ValueError) as exc_info:
        validate_assignments({"T1": [_a("z_ghost"), _a("a_ghost")], "T2": [_a("dummy_a")]})

    message = str(exc_info.value)
    assert "z_ghost" in message
    assert "a_ghost" in message
    assert "dummy_a" in message
    assert message.index("a_ghost") < message.index("z_ghost")


def test_validate_assignments_reports_source_dictionary():
    register(DummyStrategy)

    with pytest.raises(ValueError) as exc_info:
        validate_assignments({"NG": [_a("z_ghost")]}, source="FUTURE_STRATEGIES")

    message = str(exc_info.value)
    assert "FUTURE_STRATEGIES" in message
    assert "z_ghost" in message
    assert "dummy_a" in message


def test_validate_assignments_applies_to_both_dictionaries():
    register(DummyStrategy)

    validate_assignments({"SBER": [_a("dummy_a")]}, source="SHARE_STRATEGIES")

    with pytest.raises(ValueError) as exc_info:
        validate_assignments({"NG": [_a("a_ghost"), _a("z_ghost")]}, source="FUTURE_STRATEGIES")

    message = str(exc_info.value)
    assert "FUTURE_STRATEGIES" in message
    assert "a_ghost" in message
    assert "z_ghost" in message


def test_validate_assignments_accepts_known_filter_profiles():
    register(DummyStrategy)

    validate_assignments({"T1": [_a("dummy_a", profile="raw"), _a("dummy_a")]})


def test_validate_assignments_lists_unknown_filter_profiles():
    register(DummyStrategy)

    with pytest.raises(ValueError) as exc_info:
        validate_assignments({"T1": [_a("dummy_a", profile="no_such_profile")]})

    message = str(exc_info.value)
    assert "no_such_profile" in message
    assert "basic_levels" in message
    assert "raw" in message


def test_import_names_module_is_light():
    import subprocess
    import sys
    from pathlib import Path

    repo_root = Path(__file__).resolve().parents[3]
    code = (
        "import sys;"
        "import src.strategies.names;"
        "assert not any(m.startswith('src.strategies.macd_rsi_stoch_strategy') for m in sys.modules);"
        "assert not any('pandas_ta' in m for m in sys.modules)"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=repo_root,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
