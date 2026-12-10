"""Стратегия cluster_reversal — кластерный разворот после проторговки (add-cluster-reversal-strategy).

Методика — урок 19 продвинутого курса (стратегии 2 и 3), спецификация владелицы
``docs/cluster-reversal-strategy.md``, разд. 4. Long: проторговка → серия медвежьих баров с POC в нижней половине
бара и не узким спредом → бар-экстремум с признаками остановки (DU любой силы или SD с положительной дельтой вверху)
и минимумом серии → buy-stop от High экстремума. Short зеркально: бычья серия, POC вверху, DD любой силы или SU с
отрицательной дельтой внизу, sell-stop от Low.

Признаки бара (метка, направление, POC, дельта) — из колонок ``cluster_*``, которые контур дописывает в кадр
(add-cluster-bars-feed); все цены — из свечей брокера. Стратегия — чистая функция кадра.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

import numpy as np
import pandas as pd
import pandas_ta_classic as ta

from src.logging_setup import get_logger
from src.market_structure.range import RangeParams, find_range
from src.market_structure.spread import SpreadClass, classify, spread_medians
from src.part_about import StrategyAbout
from src.strategies.base_strategy import StrategyConfig
from src.strategies.contracts import ENTRY_STOP, Decision, EntryCondition, SignalSkip, SignalType
from src.strategies.evidence import SignalCondition, SignalEvidence, bar_iso, number, values
from src.strategies.indicators.atr import AtrWilderIndicator
from src.strategies.parameters import CHOICE, INTEGER, NUMBER, OPTIONAL_NUMBER, ParameterSpec, StrategyParameters
from src.strategies.registry import register

log = get_logger(__name__)

NAME = "cluster_reversal"
ATR_PERIOD = 14
ADX_PERIOD = 14
MISSING_REASON = "cluster_bar_missing"
USABLE_STATES = ("preliminary", "final")
AFTER_SERIES, LAST_OF_SERIES = "after_series", "last_of_series"

DEFAULT_CONFIG = StrategyConfig(name=NAME, strategy_window=1, indicators=())


def _rules(values: Mapping[str, Any]) -> list[str]:
    found = []
    if values["range_max_bars"] < values["range_min_bars"]:
        found.append("range_max_bars должен быть не меньше range_min_bars")
    if values["series_max_bars"] < values["series_min_bars"]:
        found.append("series_max_bars должен быть не меньше series_min_bars")
    if values["spread_wide_ratio"] <= values["spread_narrow_ratio"]:
        found.append("spread_wide_ratio должен быть больше spread_narrow_ratio")
    return found


PARAMETERS = StrategyParameters((
    ParameterSpec("range_min_bars", INTEGER, 4, "Проторговка: минимум свечей", "свечи", 2, 50),
    ParameterSpec("range_max_bars", INTEGER, 12, "Проторговка: максимум свечей", "свечи", 2, 100),
    ParameterSpec("range_max_height_atr", NUMBER, 2.0, "Проторговка: высота не больше", "ATR(14)", 0, 20,
                  exclusive_min=True),
    ParameterSpec("range_max_drift", NUMBER, 0.5, "Проторговка: дрейф закрытий не больше", "доля высоты", 0, 1),
    ParameterSpec("range_adx_max", OPTIONAL_NUMBER, None, "Проторговка: ADX(14) ниже", "", 1, 100),
    ParameterSpec("series_min_bars", INTEGER, 2, "Серия: минимум баров", "бары", 2, 10),
    ParameterSpec("series_max_bars", INTEGER, 5, "Серия: максимум баров", "бары", 2, 10),
    ParameterSpec("series_poc_max_pos", NUMBER, 0.5, "Серия: POC в баре не выше (long)", "доля бара", 0, 1,
                  exclusive_min=True),
    ParameterSpec("delta_top_threshold", NUMBER, 0.5, "Экстремум SD: место дельты не ниже (long)", "доля бара",
                  0, 1),
    ParameterSpec("spread_lookback_bars", INTEGER, 50, "Спред: медиана за", "свечи", 5, 500),
    ParameterSpec("spread_narrow_ratio", NUMBER, 0.7, "Спред узкий: меньше", "медианы", 0, 10, exclusive_min=True),
    ParameterSpec("spread_wide_ratio", NUMBER, 1.3, "Спред широкий: больше", "медианы", 0, 10, exclusive_min=True),
    ParameterSpec("spread_applies_to", CHOICE, "series", "Спред проверяется у", "",
                  choices=("series", "series_and_extremum", "none")),
    ParameterSpec("min_score", INTEGER, 0, "Оценка не ниже", "баллы", 0, 3),
    ParameterSpec("entry_offset_ticks", INTEGER, 0, "Вход: сдвиг от экстремума", "тики", 0, 100),
    ParameterSpec("entry_ttl_bars", INTEGER, 1, "Вход: заявка живёт", "свечи", 1, 20),
    ParameterSpec("cluster_bar_wait_secs", INTEGER, 20, "Ожидание кластерного бара", "секунды", 0, 120),
), _rules)


@dataclass(frozen=True)
class _Side:
    """Сторона стратегии: что значит «серия» и «экстремум» для long (sign = 1) и short (sign = −1)."""

    sign: int
    series_direction: str
    drive_direction: str
    stop_direction: str

    @property
    def signal(self) -> SignalType:
        return SignalType.BUY if self.sign > 0 else SignalType.SELL


LONG = _Side(1, "D", "U", "D")
SHORT = _Side(-1, "U", "D", "U")

COLUMNS = ("cr_signal", "cr_role", "cr_series_start", "cr_series_len", "cr_range_start", "cr_range_end",
           "cr_range_height", "cr_range_drift", "cr_score", "cr_poc_trend", "cr_all_stop", "cr_super", "cr_skip",
           "cr_atr", "cr_adx", "cr_spread_median", "cr_spread_class")


def _column(frame: pd.DataFrame, name: str) -> list:
    if name not in frame.columns:
        return [None] * len(frame)
    return [None if _missing(value) else value for value in frame[name].tolist()]


def _missing(value) -> bool:
    if value is None:
        return True
    try:
        return bool(pd.isna(value))
    except (TypeError, ValueError):
        return False


def _flag(value) -> bool:
    if isinstance(value, str):
        return value.strip().lower() in ("true", "1")
    return bool(value) if value is not None else False


@register
class ClusterReversalStrategy:
    """Кластерный разворот: вход стоп-заявкой от бара-экстремума после проторговки и серии (КБ6)."""

    NAME = NAME
    STRATEGY_WINDOW = 1
    PARAMETERS = PARAMETERS
    ABOUT = StrategyAbout(
        title="Кластерный разворот",
        style="mean_reversion",
        summary=("После проторговки и серии из 2–5 баров со смещённым вниз объёмом покупает пробой High бара "
                 "с признаками остановки (продаёт — зеркально)."),
        details=("Решает по меткам кластерных баров ClusterSource; без кластерного бара не входит. Работает на "
                 "ТФ, для которых ClusterSource строит бары (5m, 15m, 1h)."),
        window=0,
        capabilities=frozenset({"cluster_extreme"}),
        needs=frozenset({"cluster_bars"}),
        entry=ENTRY_STOP,
    )

    def __init__(self, config: StrategyConfig | None = None, parameters: Mapping[str, Any] | None = None) -> None:
        self._config = config or DEFAULT_CONFIG
        self.NAME = self._config.name
        self.STRATEGY_WINDOW = self._config.strategy_window
        self.parameters = PARAMETERS.normalize(parameters)
        p = self.parameters
        self._range = RangeParams(p["range_min_bars"], p["range_max_bars"], p["range_max_height_atr"],
                                  p["range_max_drift"], p["range_adx_max"])

    # --- расчёт ряда ---------------------------------------------------------------
    def required_history(self) -> int:
        p = self.parameters
        tail = p["range_max_bars"] + p["series_max_bars"] + 1
        return max(p["spread_lookback_bars"] + tail, tail + 2 * ADX_PERIOD, ATR_PERIOD + tail)

    def compute(self, df: pd.DataFrame) -> pd.DataFrame:
        data = df.copy().reset_index(drop=True)
        n = len(data)
        p = self.parameters
        high = data["high"].astype(float).tolist()
        low = data["low"].astype(float).tolist()
        close = data["close"].astype(float).tolist()
        atr = AtrWilderIndicator(ATR_PERIOD).compute(data[["high", "low", "close"]])["atr_wilder"].tolist()
        adx = self._adx(data)
        medians = spread_medians(high, low, p["spread_lookback_bars"])
        classes = [classify(h - lo, m, p["spread_narrow_ratio"], p["spread_wide_ratio"])
                   for h, lo, m in zip(high, low, medians, strict=True)]
        bars = self._bar_facts(data)
        result = {column: [None] * n for column in COLUMNS}
        result["cr_signal"] = [0] * n
        result["cr_skip"] = [0] * n
        result["cr_atr"] = atr
        result["cr_adx"] = adx
        result["cr_spread_median"] = medians
        result["cr_spread_class"] = [None if item is None else item.value for item in classes]

        sides = (LONG, SHORT)
        series_ok = {side.sign: [self._series_bar(bars[i], classes[i], side) for i in range(n)] for side in sides}
        extreme_ok = {side.sign: [self._extreme_bar(bars[i], classes[i], side) for i in range(n)] for side in sides}
        runs = {side.sign: self._runs(series_ok[side.sign]) for side in sides}
        for t in range(n):
            for side in sides:
                found = self._signal_at(t, side, bars, high, low, close, atr, adx, series_ok, extreme_ok, runs)
                if found is not None:
                    for key, value in found.items():
                        result[key][t] = value
                    result["cr_signal"][t] = side.sign
                    break
            if result["cr_signal"][t] == 0 and bars[t]["state"] not in USABLE_STATES:
                for side in sides:
                    found = self._missing_candidate(t, side, high, low, close, atr, adx, runs)
                    if found is not None:
                        for key, value in found.items():
                            result[key][t] = value
                        result["cr_skip"][t] = side.sign
                        break
        for column in COLUMNS:
            data[column] = pd.Series(result[column], index=data.index, dtype=object)
        return data

    @staticmethod
    def _adx(data: pd.DataFrame) -> list:
        if len(data) < 2 * ADX_PERIOD:
            return [np.nan] * len(data)
        frame = ta.adx(data["high"].astype(float), data["low"].astype(float), data["close"].astype(float),
                       length=ADX_PERIOD)
        column = f"ADX_{ADX_PERIOD}"
        if frame is None or column not in frame:
            return [np.nan] * len(data)
        return frame[column].astype(float).tolist()

    @staticmethod
    def _bar_facts(data: pd.DataFrame) -> list[dict]:
        names = ("state", "label", "kind", "direction", "quality", "poc_bar_pos", "poc_price", "delta",
                 "delta_peak_pos", "super", "revision", "event_id", "classifier_version")
        columns = {name: _column(data, f"cluster_{name}") for name in names}
        facts = []
        for index in range(len(data)):
            item = {name: columns[name][index] for name in names}
            item["state"] = item["state"] or "missing"
            item["usable"] = (item["state"] in USABLE_STATES and item["quality"] == "ok"
                              and item["label"] not in (None, "NONE"))
            facts.append(item)
        return facts

    def _series_bar(self, bar: dict, spread: SpreadClass | None, side: _Side) -> bool:
        if not bar["usable"] or bar["direction"] != side.series_direction or bar["poc_bar_pos"] is None:
            return False
        position = float(bar["poc_bar_pos"])
        limit = self.parameters["series_poc_max_pos"]
        if not (position <= limit if side.sign > 0 else position >= 1 - limit):
            return False
        if self.parameters["spread_applies_to"] == "none":
            return True
        return spread in (SpreadClass.MEDIUM, SpreadClass.WIDE)

    def _extreme_bar(self, bar: dict, spread: SpreadClass | None, side: _Side) -> bool:
        if not bar["usable"]:
            return False
        if self.parameters["spread_applies_to"] == "series_and_extremum" and spread not in (
                SpreadClass.MEDIUM, SpreadClass.WIDE):
            return False
        if bar["kind"] == "D" and bar["direction"] == side.drive_direction:
            return True
        if bar["kind"] != "S" or bar["direction"] != side.stop_direction:
            return False
        delta, peak = bar["delta"], bar["delta_peak_pos"]
        if delta is None or peak is None:
            return False
        threshold = self.parameters["delta_top_threshold"]
        if side.sign > 0:
            return float(delta) > 0 and float(peak) >= threshold
        return float(delta) < 0 and float(peak) <= 1 - threshold

    @staticmethod
    def _runs(flags: list[bool]) -> list[int]:
        runs, count = [], 0
        for flag in flags:
            count = count + 1 if flag else 0
            runs.append(count)
        return runs

    def _series_bounds(self, length: int) -> bool:
        return self.parameters["series_min_bars"] <= length <= self.parameters["series_max_bars"]

    def _signal_at(self, t, side, bars, high, low, close, atr, adx, series_ok, extreme_ok, runs) -> dict | None:
        if not extreme_ok[side.sign][t]:
            return None
        if series_ok[side.sign][t]:
            length, role = runs[side.sign][t], LAST_OF_SERIES
        else:
            length, role = (runs[side.sign][t - 1] if t > 0 else 0), AFTER_SERIES
        if not self._series_bounds(length):
            return None
        last = t if role == LAST_OF_SERIES else t - 1
        start = last - length + 1
        if side.sign > 0:
            if low[t] > min(low[start:last + 1]):
                return None
        elif high[t] < max(high[start:last + 1]):
            return None
        window = find_range(high, low, close, atr, adx, start - 1, self._range)
        if window is None:
            return None
        series = bars[start:last + 1]
        prices = [bar["poc_price"] for bar in series]
        trend = all(value is not None for value in prices) and all(
            (float(b) < float(a)) if side.sign > 0 else (float(b) > float(a)) for a, b in zip(prices, prices[1:]))
        all_stop = all(bar["kind"] == "S" for bar in series)
        is_super = _flag(bars[t]["super"])
        score = int(trend) + int(all_stop) + int(is_super)
        if score < self.parameters["min_score"]:
            return None
        return {"cr_role": role, "cr_series_start": start, "cr_series_len": length, "cr_range_start": window.start,
                "cr_range_end": window.end, "cr_range_height": window.height, "cr_range_drift": window.drift,
                "cr_score": score, "cr_poc_trend": trend, "cr_all_stop": all_stop, "cr_super": is_super}

    def _missing_candidate(self, t, side, high, low, close, atr, adx, runs) -> dict | None:
        """Сигнал был возможен: серия до ``t − 1`` нужной длины и проторговка перед ней, а бара у ``t`` нет."""
        length = runs[side.sign][t - 1] if t > 0 else 0
        if not self._series_bounds(length):
            return None
        start = t - length
        window = find_range(high, low, close, atr, adx, start - 1, self._range)
        if window is None:
            return None
        return {"cr_role": AFTER_SERIES, "cr_series_start": start, "cr_series_len": length,
                "cr_range_start": window.start, "cr_range_end": window.end, "cr_range_height": window.height,
                "cr_range_drift": window.drift}

    # --- решение ---------------------------------------------------------------------
    def decide(self, ta: pd.DataFrame, timeframe: str | None = None) -> Decision:
        row = ta.iloc[-1]
        bar_time = pd.Timestamp(row["datetime"]) if "datetime" in row else None
        close = float(row["close"])
        signal = int(row.get("cr_signal") or 0)
        hold = Decision(SignalType.HOLD, close, bar_time=bar_time, timeframe=timeframe, strategy_name=self.NAME)
        if signal == 0:
            skip = int(row.get("cr_skip") or 0)
            if skip == 0:
                return hold
            side = LONG if skip > 0 else SHORT
            evidence = self._evidence(ta, side, timeframe, missing=True)
            return Decision(SignalType.HOLD, close, bar_time=bar_time, timeframe=timeframe, strategy_name=self.NAME,
                            skip=SignalSkip(MISSING_REASON, evidence))
        side = LONG if signal > 0 else SHORT
        price = float(row["high"] if side.sign > 0 else row["low"])
        step = _tf_delta(timeframe)
        close_time = None if bar_time is None else _utc(bar_time) + (step or pd.Timedelta(0))
        valid_until = None if close_time is None else close_time + (step or pd.Timedelta(0)) * int(
            self.parameters["entry_ttl_bars"])
        entry = None if valid_until is None else EntryCondition(ENTRY_STOP, int(self.parameters["entry_offset_ticks"]),
                                                                valid_until)
        references = self._references(ta, side, valid_until)
        event_id = f"{self.NAME}:{timeframe or ''}:{bar_iso(bar_time) or ''}:{side.signal.value}"
        return Decision(side.signal, price, bar_time=bar_time, event_id=event_id,
                        timeframe=timeframe,
                        strategy_name=self.NAME, idea_references=references,
                        evidence=self._evidence(ta, side, timeframe, missing=False, valid_until=valid_until),
                        entry=entry)

    def _series_rows(self, ta: pd.DataFrame) -> tuple[int, int]:
        row = ta.iloc[-1]
        return int(row["cr_series_start"]), int(row["cr_series_len"])

    def _references(self, ta: pd.DataFrame, side: _Side, valid_until) -> dict[str, float | str]:
        row = ta.iloc[-1]
        start, length = self._series_rows(ta)
        series = ta.iloc[start:start + length]
        return {
            "extreme_time": bar_iso(row.get("datetime")) or "",
            "extreme_high": float(row["high"]),
            "extreme_low": float(row["low"]),
            "series_high": float(series["high"].max()),
            "series_low": float(series["low"].min()),
            "entry_level": float(row["high"] if side.sign > 0 else row["low"]),
            "valid_until": bar_iso(valid_until) or "",
            "score": int(row["cr_score"]),
            "cluster_event_id": str(row.get("cluster_event_id") or ""),
        }

    def _evidence(self, ta: pd.DataFrame, side: _Side, timeframe: str | None, *, missing: bool,
                  valid_until=None) -> SignalEvidence:
        p = self.parameters
        row = ta.iloc[-1]
        start, length = self._series_rows(ta)
        range_start, range_end = int(row["cr_range_start"]), int(row["cr_range_end"])
        range_row = ta.iloc[range_end]
        atr = number(range_row.get("cr_atr"))
        height = number(row.get("cr_range_height"))
        conditions = [SignalCondition(
            name="range", title="проторговка перед серией", met=True, bar_time=bar_iso(range_row.get("datetime")),
            values=values(bars=(range_end - range_start + 1, "bars"),
                          start=(bar_iso(ta.iloc[range_start].get("datetime")), "utc-time"),
                          height=(height, "price"), atr=(atr, "price"),
                          height_atr=(None if not atr or height is None else height / atr, "atr"),
                          drift=(number(row.get("cr_range_drift")), "price"),
                          adx=(number(range_row.get("cr_adx")), "adx")))]
        bear = side.sign > 0
        for number_, index in enumerate(range(start, start + length), start=1):
            bar = ta.iloc[index]
            conditions.append(SignalCondition(
                name=f"series_{number_}",
                title=("медвежий бар серии, POC в нижней половине" if bear
                       else "бычий бар серии, POC в верхней половине"),
                met=True, bar_time=bar_iso(bar.get("datetime")), values=self._bar_values(bar, spread=True)))
        if missing:
            conditions.append(SignalCondition(
                name="extreme", title="бар-экстремум: кластерного бара нет", met=False,
                bar_time=bar_iso(row.get("datetime")),
                values=values(label=(None, "label"), state=(str(row.get("cluster_state") or "missing"), "state"))))
        else:
            series = ta.iloc[start:start + length]
            extreme_values = self._bar_values(row, spread=False) + values(
                delta=(number(row.get("cluster_delta")), "delta"),
                delta_peak_pos=(number(row.get("cluster_delta_peak_pos")), "ratio"),
                super=(_flag(row.get("cluster_super")), "flag"),
                role=(str(row["cr_role"]), "role"))
            extreme_values += (values(low=(float(row["low"]), "price"), series_low=(float(series["low"].min()), "price"))
                               if bear else
                               values(high=(float(row["high"]), "price"),
                                      series_high=(float(series["high"].max()), "price")))
            conditions.append(SignalCondition(
                name="extreme", title=("бар-экстремум DU или SD с дельтой вверху, Low — минимум серии" if bear
                                       else "бар-экстремум DD или SU с дельтой внизу, High — максимум серии"),
                met=True, bar_time=bar_iso(row.get("datetime")), values=extreme_values))
            conditions.append(SignalCondition(
                name="score", title="оценка по желательным условиям не ниже порога", met=True,
                values=values(score=(int(row["cr_score"]), "score"), min_score=(p["min_score"], "score"),
                              **{("poc_falling" if bear else "poc_rising"): (bool(row["cr_poc_trend"]), "flag")},
                              all_stop=(bool(row["cr_all_stop"]), "flag"),
                              super_extreme=(bool(row["cr_super"]), "flag"))))
        extreme_label = None if missing else str(row.get("cluster_label"))
        rule = self._rule(side, range_end - range_start + 1, length, extreme_label,
                          None if missing else int(row["cr_score"]))
        summary = values(price=(number(row["high"] if bear else row["low"]), "price"),
                         entry_offset_ticks=(p["entry_offset_ticks"], "ticks"),
                         valid_until=(bar_iso(valid_until), "utc-time"),
                         score=(None if missing else int(row["cr_score"]), "score"),
                         classifier_version=(self._classifier(ta, start, length), "version"))
        return SignalEvidence(rule=rule, window=None, conditions=tuple(conditions), values=summary)

    @staticmethod
    def _classifier(ta: pd.DataFrame, start: int, length: int) -> str | None:
        if "cluster_classifier_version" not in ta.columns:
            return None
        versions = [value for value in ta["cluster_classifier_version"].iloc[start:start + length + 1].tolist()
                    if not _missing(value)]
        return str(versions[-1]) if versions else None

    @staticmethod
    def _bar_values(bar: pd.Series, *, spread: bool):
        items = values(label=(_text(bar.get("cluster_label")), "label"),
                       revision=(_text(bar.get("cluster_revision")), "revision"),
                       cluster_event_id=(_text(bar.get("cluster_event_id")), "event-id"),
                       poc_bar_pos=(number(bar.get("cluster_poc_bar_pos")), "ratio"),
                       poc_price=(number(bar.get("cluster_poc_price")), "price"))
        if spread:
            items += values(spread=(float(bar["high"]) - float(bar["low"]), "price"),
                            spread_median=(number(bar.get("cr_spread_median")), "price"),
                            spread_class=(_text(bar.get("cr_spread_class")), "class"))
        return items

    def _rule(self, side: _Side, range_bars: int, length: int, label: str | None, score: int | None) -> str:
        p = self.parameters
        bear = side.sign > 0
        head = "Покупка" if bear else "Продажа"
        bars = "медвежьих" if bear else "бычьих"
        half = "нижней" if bear else "верхней"
        where = "вверху" if bear else "внизу"
        threshold = p["delta_top_threshold"] if bear else 1 - p["delta_top_threshold"]
        order = "buy-stop от High" if bear else "sell-stop от Low"
        extreme = (f"экстремум {label}" if label else "экстремум не известен (нет кластерного бара)")
        tail = "" if score is None else f", оценка {score} из 3 (порог {p['min_score']})"
        return (f"{head} после проторговки {range_bars} свечей: серия {length} {bars} баров с POC в {half} половине "
                f"бара, {extreme} (SD/SU — с дельтой {where}, порог {threshold:g}){tail}; вход {order} экстремума "
                f"+{p['entry_offset_ticks']} тиков, заявка живёт {p['entry_ttl_bars']} свеч.")


def _text(value) -> str | None:
    return None if _missing(value) else str(value)


def _utc(moment) -> pd.Timestamp:
    stamp = pd.Timestamp(moment)
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _tf_delta(timeframe: str | None) -> pd.Timedelta | None:
    if not timeframe:
        return None
    from src.scheduler.timing import tf_period_minutes

    try:
        return pd.Timedelta(minutes=tf_period_minutes(timeframe))
    except ValueError:
        return None
