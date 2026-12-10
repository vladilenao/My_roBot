"""Экземпляр стратегии по параметрам привязки и трасса пропуска (add-cluster-reversal-strategy)."""

from dataclasses import replace
from types import SimpleNamespace

from src.bot.trading_bot import TradingBot
from src.catalog import BindingCatalog
from src.catalog.model import STRATEGY, CatalogProfile
from src.strategies.contracts import Assignment, SignalType
from src.strategies.evidence import signal_trace
from src.strategies.registry import get_strategy
from src.trade_management.audit import TraceOutcome
from tests.unit.catalog.support import STARTER
from tests.unit.strategies.cluster_frames import bar, long_setup

BASE = STARTER.strategy_profiles()["cluster_reversal"][1]
STRICT = CatalogProfile(STRATEGY, "cluster_reversal_strict", "cluster_reversal", {**BASE, "min_score": 2}, 3)
SOFT = Assignment("future-si-cluster", "cluster_reversal", "atr_trend", "raw", timeframe="5m",
                  strategy_profile="cluster_reversal")
HARD = Assignment("future-ng-cluster", "cluster_reversal", "atr_trend", "raw", timeframe="5m",
                  strategy_profile="cluster_reversal_strict")
MA = Assignment("future-br-ma", "ma_cloud_rsi_macd", "ma_cloud", "raw", timeframe="5m")


def _bot(catalog, calls):
    def factory(name, config=None, parameters=None):
        calls.append((name, parameters))
        return get_strategy(name, config, parameters)

    from src.strategies.cluster_reversal_strategy import DEFAULT_CONFIG as CR
    from src.strategies.ma_cloud_rsi_macd_strategy import DEFAULT_CONFIG as MAC

    return TradingBot(instruments=[], bus=SimpleNamespace(publish=lambda event: None),
                      strategy_map={"cluster_reversal": CR, "ma_cloud_rsi_macd": MAC}, data_cache=None,
                      timeline=None, strategy_factory=factory, share_strategies={},
                      future_strategies=catalog.future, catalog=catalog)


def test_bindings_with_different_profiles_get_their_own_instances():
    catalog = BindingCatalog.from_mappings({}, {"SI": [SOFT], "NG": [HARD], "BR": [MA]},
                                           profiles=(*STARTER.profiles, STRICT))
    calls = []
    bot = _bot(catalog, calls)
    soft, hard = bot._strategy_for(SOFT), bot._strategy_for(HARD)
    assert soft is not hard
    assert soft.parameters["min_score"] == 0 and hard.parameters["min_score"] == 2
    assert bot._strategy_key(HARD) == ("cluster_reversal", "5m", "cluster_reversal_strict", 3)
    assert bot._strategy_key(MA) == ("ma_cloud_rsi_macd", "5m")
    assert ("ma_cloud_rsi_macd", None) in calls          # стратегия без параметров — прежний вызов фабрики


def test_new_profile_revision_builds_new_instance():
    catalog = BindingCatalog.from_mappings({}, {"NG": [HARD]}, profiles=(*STARTER.profiles, STRICT))
    bot = _bot(catalog, [])
    before = bot._strategy_for(HARD)
    edited = replace(STRICT, parameters={**STRICT.parameters, "min_score": 3}, revision=4)
    bot.set_profiles(BindingCatalog.from_mappings({}, {"NG": [HARD]}, profiles=(*STARTER.profiles, edited)))
    after = bot._strategy_for(HARD)
    assert after is not before and after.parameters["min_score"] == 3


def test_skip_is_traced_as_rejected_signal():
    strategy = get_strategy("cluster_reversal")
    frame = long_setup(bar(99.0, 99.5, 98.1, 99.3, state="missing"))
    decision = strategy.decide(strategy.compute(frame), timeframe="5m")
    assert decision.signal_type is SignalType.HOLD and decision.skip is not None
    trace = signal_trace(replace(decision, event_id="future-si-cluster:SiZ6:5m:x:HOLD"),
                         assignment_id="future-si-cluster", signal_id="future-si-cluster:SiZ6:5m:x:HOLD")
    assert trace.outcome is TraceOutcome.REJECTED and trace.reason == "cluster_bar_missing"
    assert trace.algorithm == "strategy.cluster_reversal.signal"
    plain = strategy.decide(strategy.compute(long_setup()), timeframe="5m")
    assert signal_trace(plain, assignment_id="a", signal_id="s").outcome is TraceOutcome.ACCEPTED


def test_manager_records_skip_without_plan(tmp_path):
    from src.trade_management.manager import TradeManager
    from src.trade_journal.storage import Storage

    strategy = get_strategy("cluster_reversal")
    decision = strategy.decide(strategy.compute(long_setup(bar(99.0, 99.5, 98.1, 99.3, state="missing"))),
                               timeframe="5m")
    decision = replace(decision, event_id="future-si-cluster:SiZ6:5m:x:HOLD")
    with Storage(tmp_path / "trades.sqlite3") as storage:
        manager = TradeManager(storage, None)
        admission = manager.actions_for_signal(SOFT, decision, SimpleNamespace(ticker="SiZ6"), None)
        assert admission.plan is None and admission.actions == ()
        rows = storage.connection.execute("SELECT algorithm, outcome, reason FROM calculations").fetchall()
        assert [tuple(row) for row in rows] == [("strategy.cluster_reversal.signal", "REJECTED",
                                                 "cluster_bar_missing")]
