from __future__ import annotations

import pandas as pd

from src.strategies.contracts import Decision, SignalType
from src.strategies.indicators.bb import BollingerBandsIndicator
from src.strategies.indicators.rsi import RsiIndicator
from src.strategies.indicators.stochastic import StochasticIndicator
from src.strategies.indicators.stochastic.signalEnum import SignalMode
from src.strategies.registry import register
from src.part_about import StrategyAbout
from src.strategies.base_strategy import StrategyConfig
from src.logging_setup import get_logger
from src.strategies.evidence import SignalCondition, SignalEvidence, number, values

log = get_logger(__name__)

# ══════════════════════════════════════════════════════════════
# КОНФИГУРАЦИЯ СТРАТЕГИИ
# Bollinger Bands: length=20, std=2.0
# RSI: period=14
# Stochastic: k=5, d=3, smooth_k=3, signal_mode=KD_CROSSOVER
# Window: 1
# ══════════════════════════════════════════════════════════════

DEFAULT_CONFIG = StrategyConfig(
    name="flat_triangle",
    strategy_window=1,
    indicators=(
        BollingerBandsIndicator(length=20, std=2.0),
        RsiIndicator(period=14),
        StochasticIndicator(
            k=5, d=3, smooth_k=3, signal_mode=SignalMode.KD_CROSSOVER
        ),
    ),
)


@register
class FlatTriangleStrategy:
    """Стратегия для бокового движения рынка на основе BB, RSI и Stochastic.

    Использует компаунд-условие: все три индикатора должны сработать
    одновременно на текущей свече.
    """

    NAME = "flat_triangle"
    STRATEGY_WINDOW = 1
    ABOUT = StrategyAbout(
        title="Флэт: Боллинджер + RSI + Стохастик",
        style="mean_reversion",
        summary=(
            "Покупает, когда на одной свече цена у нижней полосы Боллинджера или ниже, RSI 30 и ниже, "
            "а стохастик ниже 20 и развернулся вверх; продаёт зеркально у верхней полосы."
        ),
        details=(
            "Ставит на возврат цены внутрь канала — хорошо в боковике; на сильном тренде цена идёт вдоль "
            "полосы, и входы против движения убыточны."
        ),
    )

    def __init__(self, config: StrategyConfig | None = None) -> None:
        self._config = config or DEFAULT_CONFIG
        self.NAME = self._config.name
        self.STRATEGY_WINDOW = self._config.strategy_window

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        data = df.copy()
        for indicator in self._config.indicators:
            data = indicator.compute(data)
        return data

    def decide(self, ta: pd.DataFrame, timeframe: str | None = None) -> Decision:
        row = ta.iloc[-1]

        bb_lower = float(row["bbl_20_2.0"])
        bb_upper = float(row["bbu_20_2.0"])
        rsi = float(row["rsi"])

        stoch_k_col = "stochk_5_3_3"
        stoch_d_col = "stochd_5_3_3"
        stoch_k = float(row[stoch_k_col])
        stoch_d = float(row[stoch_d_col])
        stoch_k_prev = float(ta[stoch_k_col].iloc[-2])
        stoch_d_prev = float(ta[stoch_d_col].iloc[-2])

        price = float(row["close"])
        bar_time = pd.Timestamp(row["datetime"]) if "datetime" in row else None

        indicators = {
            "bb_lower": bb_lower,
            "bb_upper": bb_upper,
            "rsi": rsi,
            "stoch_k": stoch_k,
            "stoch_d": stoch_d,
        }

        buy = (
            price <= bb_lower
            and rsi <= 30
            and stoch_k < 20
            and stoch_k > stoch_d
            and stoch_k_prev <= stoch_d_prev
        )

        sell = (
            price >= bb_upper
            and rsi >= 70
            and stoch_k > 80
            and stoch_k < stoch_d
            and stoch_k_prev >= stoch_d_prev
        )

        if buy:
            return Decision(
                SignalType.BUY,
                price,
                bar_time=bar_time,
                event_id=f"{self.NAME}:{timeframe or ''}:{bar_time.isoformat() if bar_time is not None else len(ta)}:BUY",
                available_at=bar_time,
                timeframe=timeframe,
                strategy_name=self.NAME,
                indicator_values=indicators,
                evidence=_evidence(buy, price, bb_lower, bb_upper, rsi, stoch_k, stoch_d, stoch_k_prev, stoch_d_prev),
            )
        if sell:
            return Decision(
                SignalType.SELL,
                price,
                bar_time=bar_time,
                event_id=f"{self.NAME}:{timeframe or ''}:{bar_time.isoformat() if bar_time is not None else len(ta)}:SELL",
                available_at=bar_time,
                timeframe=timeframe,
                strategy_name=self.NAME,
                indicator_values=indicators,
                evidence=_evidence(buy, price, bb_lower, bb_upper, rsi, stoch_k, stoch_d, stoch_k_prev, stoch_d_prev),
            )
        return Decision(SignalType.HOLD, price, bar_time=bar_time, timeframe=timeframe, strategy_name=self.NAME)

    def required_history(self) -> int:
        return self._config.required_history


def _evidence(buy: bool, price, bb_lower, bb_upper, rsi, k, d, k_prev, d_prev) -> SignalEvidence:
    """Пять условий сигнальной свечи (add-decision-trace-api); ``buy`` — сторона сработавшего сигнала."""
    if buy:
        rows = (("band", "цена у нижней полосы Боллинджера или ниже", price <= bb_lower,
                 values(close=(number(price), "price"), bb_lower=(number(bb_lower), "price"))),
                ("rsi", "RSI 30 и ниже", rsi <= 30, values(rsi=(number(rsi), "index"))),
                ("stoch_zone", "стохастик %K ниже 20", k < 20, values(stoch_k=(number(k), "%K"))),
                ("stoch_cross", "%K выше %D", k > d, values(stoch_k=(number(k), "%K"), stoch_d=(number(d), "%K"))),
                ("stoch_turn", "на прошлой свече %K был не выше %D — разворот вверх", k_prev <= d_prev,
                 values(stoch_k_prev=(number(k_prev), "%K"), stoch_d_prev=(number(d_prev), "%K"))))
        rule = ("Покупка на одной свече: цена у нижней полосы Боллинджера (20, 2) или ниже, RSI 30 и ниже, "
                "стохастик ниже 20 и развернулся вверх (%K пересёк %D); вход по закрытию свечи.")
    else:
        rows = (("band", "цена у верхней полосы Боллинджера или выше", price >= bb_upper,
                 values(close=(number(price), "price"), bb_upper=(number(bb_upper), "price"))),
                ("rsi", "RSI 70 и выше", rsi >= 70, values(rsi=(number(rsi), "index"))),
                ("stoch_zone", "стохастик %K выше 80", k > 80, values(stoch_k=(number(k), "%K"))),
                ("stoch_cross", "%K ниже %D", k < d, values(stoch_k=(number(k), "%K"), stoch_d=(number(d), "%K"))),
                ("stoch_turn", "на прошлой свече %K был не ниже %D — разворот вниз", k_prev >= d_prev,
                 values(stoch_k_prev=(number(k_prev), "%K"), stoch_d_prev=(number(d_prev), "%K"))))
        rule = ("Продажа на одной свече: цена у верхней полосы Боллинджера (20, 2) или выше, RSI 70 и выше, "
                "стохастик выше 80 и развернулся вниз (%K пересёк %D); вход по закрытию свечи.")
    return SignalEvidence(
        rule=rule, window=1,
        conditions=tuple(SignalCondition(name, title, bool(met), None, found) for name, title, met, found in rows),
        values=values(price=(number(price), "price"), bb_lower=(number(bb_lower), "price"),
                      bb_upper=(number(bb_upper), "price"), rsi=(number(rsi), "index"),
                      stoch_k=(number(k), "%K"), stoch_d=(number(d), "%K")))
