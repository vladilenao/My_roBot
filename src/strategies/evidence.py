"""Доказательство сигнала стратегии входа и его трасса (add-decision-trace-api, ``strategy-contract``).

Стратегия чистая: на BUY/SELL она кладёт в ``Decision.evidence`` правило словами, окно и условия с их свечами.
Трассу ``strategy.<имя>.signal`` со ссылками на привязку и сигнал строит менеджер сделок (``signal_trace``):
идентификатор трассы — хеш содержимого вместе со ссылками, поэтому один сигнал двух привязок даёт две трассы.
"""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from typing import Iterable

import pandas as pd

from src.trade_management.audit import (
    CalculationTrace,
    FormulaStep,
    MeasuredValue,
    Rounding,
    TraceLinks,
    TraceOutcome,
    _dump,
)

SIGNAL_TRACE_VERSION = "1"
SIGNAL_TRACE_REASON = "signal"


def signal_algorithm(strategy_name: str | None) -> str:
    return f"strategy.{strategy_name or 'unknown'}.signal"


def is_signal_algorithm(algorithm: str) -> bool:
    return algorithm.startswith("strategy.") and algorithm.endswith(".signal")


def bar_iso(value) -> str | None:
    """Время свечи ISO 8601 в UTC с ``Z``; ``None`` — времени нет."""
    if value is None:
        return None
    try:
        moment = pd.Timestamp(value)
    except (TypeError, ValueError):
        return None
    if pd.isna(moment):
        return None
    moment = moment.tz_localize("UTC") if moment.tzinfo is None else moment.tz_convert("UTC")
    return moment.isoformat().replace("+00:00", "Z")


def number(value) -> float | None:
    """Число свечи или индикатора для доказательства; NaN — ``None``."""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(result) or math.isinf(result) else result


def values(**items: tuple[object, str]) -> tuple[tuple[str, MeasuredValue], ...]:
    """``name=(значение, единица)`` → упорядоченные значения доказательства."""
    return tuple((name, MeasuredValue(value, unit)) for name, (value, unit) in items.items())


@dataclass(frozen=True)
class SignalCondition:
    """Условие сигнала: выполнено ли, на какой свече сработало (``None`` — на сигнальной) и его значения."""

    name: str
    title: str
    met: bool
    bar_time: str | None = None
    values: tuple[tuple[str, MeasuredValue], ...] = ()


@dataclass(frozen=True)
class SignalEvidence:
    """Доказательство сигнала: правило словами, окно в свечах, условия по порядку, значения сигнальной свечи."""

    rule: str
    window: int | None
    conditions: tuple[SignalCondition, ...]
    values: tuple[tuple[str, MeasuredValue], ...] = ()

    def __post_init__(self) -> None:
        if not self.rule or not self.conditions:
            raise ValueError("signal evidence needs a rule and conditions")


def signal_trace(decision, *, assignment_id: str | None, signal_id: str | None) -> CalculationTrace | None:
    """Трасса сигнала стратегии со ссылками; ``None`` — у решения нет доказательства."""
    evidence = getattr(decision, "evidence", None)
    skip = getattr(decision, "skip", None)
    if evidence is None and skip is not None:
        # Пропуск (add-cluster-reversal-strategy): сигнал был возможен, но не состоялся без внешних данных.
        evidence = skip.evidence
    if evidence is None:
        return None
    side = getattr(decision.signal_type, "value", str(decision.signal_type))
    inputs = {
        "signal": MeasuredValue(side, "signal"),
        "bar_close": MeasuredValue(bar_iso(decision.bar_time), "utc-time"),
        "timeframe": MeasuredValue(decision.timeframe, "timeframe"),
        "window": MeasuredValue(evidence.window, "bars"),
        **dict(evidence.values),
    }
    steps = [_condition_step(condition) for condition in evidence.conditions]
    result = MeasuredValue(side, "signal")
    steps.append(FormulaStep(evidence.rule, {condition.name: MeasuredValue(condition.met, "flag")
                                             for condition in evidence.conditions}, result))
    links = TraceLinks(assignment_id=assignment_id, signal_id=signal_id)
    algorithm = signal_algorithm(decision.strategy_name)
    material = _dump({"algorithm": algorithm, "version": SIGNAL_TRACE_VERSION, "inputs": inputs,
                      "steps": steps, "links": links})
    return CalculationTrace(
        calculation_id=hashlib.sha256(material.encode()).hexdigest(),
        algorithm=algorithm,
        algorithm_version=SIGNAL_TRACE_VERSION,
        inputs=inputs,
        steps=tuple(steps),
        rounding=(Rounding("no rounding", result, result),),
        result=result,
        outcome=TraceOutcome.ACCEPTED if skip is None or decision.evidence is not None else TraceOutcome.REJECTED,
        reason=SIGNAL_TRACE_REASON if skip is None or decision.evidence is not None else skip.reason,
        links=links,
    )


def _condition_step(condition: SignalCondition) -> FormulaStep:
    operands = {"bar": MeasuredValue(condition.bar_time, "utc-time"), **dict(condition.values)}
    return FormulaStep(f"{condition.name}: {condition.title}", operands, MeasuredValue(condition.met, "flag"))


def condition_from_step(step: dict) -> dict | None:
    """Условие из шага трассы сигнала (JSON журнала); ``None`` — шаг не условие."""
    formula = str(step.get("formula") or "")
    name, separator, title = formula.partition(": ")
    if not separator:
        return None
    operands = dict(step.get("operands") or {})
    bar = operands.pop("bar", None) or {}
    result = step.get("result") or {}
    return {"name": name, "title": title, "met": bool(result.get("value")), "at": bar.get("value"),
            "values": operands}


def bars_with(series: pd.Series, times: pd.Series, sign: int) -> list[str]:
    """Свечи окна, на которых сигнальный столбец имел знак ``sign``."""
    return [time for value, time in zip(series, times, strict=True)
            if number(value) is not None and number(value) * sign > 0 and time is not None]


def times_of(frame: pd.DataFrame) -> list[str | None]:
    if "datetime" not in frame:
        return [None] * len(frame)
    return [bar_iso(value) for value in frame["datetime"]]


def last(items: Iterable[str]) -> str | None:
    items = list(items)
    return items[-1] if items else None
