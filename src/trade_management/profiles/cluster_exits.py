"""Профиль выхода ``cluster_exits`` для стратегии ``cluster_reversal`` (add-cluster-exits-profile, КБ7).

Правила урока (спецификация владелицы, разд. 5):

- стоп за Low бара-экстремума минус ``stop_offset_ticks`` (short — за High), целей нет;
- кластерный выход: закрылся бар с меткой из ``exit_labels_long``/``exit_labels_short`` — закрытие по рынку
  сразу после закрытия бара; бар без кластерного бара, с ``quality ≠ ok`` или меткой ``NONE`` выхода не даёт;
- выход по RSI: на закрытии предыдущего бара RSI ниже ``rsi_overbought``, на закрытии текущего — не ниже
  («пересёк насквозь») — лимит на закрытие по High этого бара (short — пересечение ``rsi_oversold`` сверху вниз,
  лимит по Low).

Профиль — чистая функция плана, состояния и ``market``; колонки ``cluster_*`` кадра сопровождения дописывает
менеджер (``NEEDS``), значения последнего бара и RSI собирает ``market_inputs``.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from typing import Mapping

import pandas as pd

from src.clusters.bars import BAR_LABELS
from src.part_about import PartAbout
from src.strategies.contracts import SignalType
from src.strategies.parameters import (
    BOOLEAN, CHOICE, INTEGER, LABELS, NUMBER, OPTIONAL_NUMBER, ParameterSpec, StrategyParameters,
)
from src.trade_management.actions import CloseTrade, ExitOrderType
from src.trade_management.audit import MeasuredValue
from src.trade_management.models import TradePlan
from src.trade_management.profiles.base import (
    ManagementContext,
    PlanningContext,
    ProfileResult,
    TradeManagementProfile,
    shared_management_rules,
    shared_planning_rules,
)
from src.trade_management.profiles.rules import initial_stop, validate_price, validate_price_step, validate_stop

MARKET_AFTER_CLOSE = "market_after_close"
LIMIT_AT_BAR_EXTREME = "limit_at_bar_extreme"
USABLE_STATES = frozenset({"preliminary", "final"})

# Причины решения сопровождения: в трассе ``profile.cluster_exits.manage`` и в состоянии профиля сделки.
CLUSTER_EXIT = "cluster-label-exit"
RSI_EXIT = "rsi-cross-exit"
CLUSTER_MISSING = "cluster-bar-missing"
NO_EXIT = "no-exit"
RSI_OVERBOUGHT_EXIT = "rsi-overbought-exit"
RSI_OVERSOLD_EXIT = "rsi-oversold-exit"


def _rsi_rules(values: Mapping[str, object]) -> list[str]:
    """Перепроданность строго ниже середины шкалы (граница 50 включительно схемой не выражается)."""
    return [] if values["rsi_oversold"] < 50 else ["rsi_oversold: меньше 50"]


PARAMETERS = StrategyParameters((
    ParameterSpec("stop_offset_ticks", INTEGER, 2, "Стоп за экстремумом: отступ", "тики", 0, 1000),
    ParameterSpec("exit_labels_long", LABELS, ("SU1", "DD1"), "Метки выхода из покупки", choices=BAR_LABELS),
    ParameterSpec("exit_labels_short", LABELS, ("SD1", "DU1"), "Метки выхода из продажи", choices=BAR_LABELS),
    ParameterSpec("exit_require_super", BOOLEAN, False, "Выход только по супер-бару"),
    ParameterSpec("exit_order", CHOICE, MARKET_AFTER_CLOSE, "Кластерный выход", choices=(MARKET_AFTER_CLOSE,)),
    ParameterSpec("rsi_period", INTEGER, 14, "Период RSI", "свечи", 2, 100),
    ParameterSpec("rsi_overbought", NUMBER, 70.0, "RSI: перекупленность", "", 50, 100, exclusive_min=True),
    ParameterSpec("rsi_oversold", NUMBER, 30.0, "RSI: перепроданность", "", 0, 50),
    ParameterSpec("rsi_exit_order", CHOICE, LIMIT_AT_BAR_EXTREME, "Выход по RSI",
                  choices=(LIMIT_AT_BAR_EXTREME, MARKET_AFTER_CLOSE)),
    # Общая геометрия стопа: свои значения по умолчанию, чтобы стоп остался за экстремумом (design 1).
    ParameterSpec("min_stop_atr", NUMBER, 0.0, "Стоп не ближе", "ATR", 0, 100),
    ParameterSpec("min_stop_ticks", INTEGER, 1, "Стоп не ближе", "тики", 0, 100000),
    ParameterSpec("stop_beyond_bar", NUMBER, 0.0, "Стоп не ближе", "диапазоны бара", 0, 100),
    ParameterSpec("max_stop_atr", OPTIONAL_NUMBER, 6.0, "Стоп не дальше", "ATR", 0, 1000),
), rules=_rsi_rules)


class ClusterExitsProfile(TradeManagementProfile):
    """Стоп за экстремумом входа, выход по кластерной метке рынком и по RSI лимитом по High/Low бара."""

    NAME = "cluster_exits"
    ABOUT = PartAbout(
        title="Кластерный выход",
        summary=(
            "Стоп за экстремумом входа; выход по рынку после бара с меткой SU1/DD1 (short — SD1/DU1) и лимитом по"
            " High бара, где RSI пересёк 70 (short — по Low, 30); фиксированных целей нет."
        ),
    )
    REQUIRED_STRATEGY_CAPABILITIES = frozenset({"cluster_extreme"})
    NEEDS = frozenset({"cluster_bars"})
    PARAMETERS = PARAMETERS

    # ── план ──────────────────────────────────────────────────────────────
    @shared_planning_rules
    def plan(self, context: PlanningContext) -> TradePlan | ProfileResult:
        side = _side(context.signal.signal_type)
        if side is None:
            return ProfileResult(state={"reason": "missing-cluster-extreme"})
        extreme = _extreme(context, side)
        if isinstance(extreme, ProfileResult):
            return extreme
        params = _parameters(context.profile.parameters)
        try:
            entry = validate_price(context.signal.price, "entry")
            step = validate_price_step(context.market.get("price_step"))
            offset = step * int(params["stop_offset_ticks"])
            stop = initial_stop(extreme - offset if side == "BUY" else extreme + offset, step, side)
            entry, stop = validate_stop(entry, stop, side)
        except (TypeError, ValueError):
            return ProfileResult(state={"reason": "invalid-cluster-extreme"})
        return TradePlan(
            trade_id=context.trade_id,
            assignment_id=context.assignment_id,
            instrument_id=context.instrument_id,
            side=side,
            signal_id=context.signal.event_id or context.trade_id,
            reference_entry=entry,
            stop_price=stop,
            targets=(),
            profile=context.profile,
            created_at=_created_at(context),
        )

    def plan_trace_inputs(self, context: PlanningContext) -> Mapping[str, MeasuredValue]:
        references = dict(context.signal.idea_references or {})
        return {
            "extreme_low": MeasuredValue(references.get("extreme_low"), "price"),
            "extreme_high": MeasuredValue(references.get("extreme_high"), "price"),
            "extreme_time": MeasuredValue(references.get("extreme_time"), "time"),
            "extreme_cluster_event_id": MeasuredValue(references.get("cluster_event_id"), "id"),
            "stop_offset_ticks": MeasuredValue(_parameters(context.profile.parameters)["stop_offset_ticks"], "ticks"),
        }

    # ── входы кадра ───────────────────────────────────────────────────────
    @classmethod
    def market_inputs(cls, frame, parameters: Mapping[str, object]) -> Mapping[str, object]:
        """Кластерный бар и RSI последнего закрытого бара ТФ плана."""
        if frame is None or len(frame) == 0:
            return {"cluster_state": "missing"}
        last = frame.iloc[-1]
        values: dict[str, object] = {"cluster_state": _cell(last, "cluster_state") or "missing"}
        for name in ("label", "super", "quality", "revision", "event_id"):
            values[f"cluster_{name}"] = _cell(last, f"cluster_{name}")
        moment = last.get("datetime") if hasattr(last, "get") else None
        values["cluster_open_time"] = None if moment is None or pd.isna(moment) else pd.Timestamp(moment).isoformat()
        period = int(_parameters(parameters)["rsi_period"])
        values["rsi_previous"], values["rsi_current"] = _rsi_pair(frame, period)
        return values

    # ── сопровождение ─────────────────────────────────────────────────────
    @shared_management_rules
    def manage(self, context: ManagementContext) -> ProfileResult:
        return self._decide(context)[0]

    def manage_explanation(self, context: ManagementContext, result: ProfileResult
                           ) -> tuple[str | None, Mapping[str, MeasuredValue]]:
        _, reason, facts = self._decide(context)
        units = {"rsi_previous": "rsi", "rsi_current": "rsi", "rsi_level": "rsi", "limit_price": "price",
                 "cluster_open_time": "time", "exit_labels": "labels"}
        return reason, {key: MeasuredValue(value, units.get(key, "value")) for key, value in facts.items()}

    def _decide(self, context: ManagementContext) -> tuple[ProfileResult, str, dict[str, object]]:
        plan, state, market = context.plan, context.state, context.market
        params = _parameters(plan.profile.parameters)
        long = plan.side == "BUY"
        labels = list(params["exit_labels_long"] if long else params["exit_labels_short"])
        cluster_state = str(market.get("cluster_state") or "missing")
        label = market.get("cluster_label")
        facts: dict[str, object] = {
            "cluster_state": cluster_state, "cluster_label": label, "cluster_super": market.get("cluster_super"),
            "cluster_quality": market.get("cluster_quality"), "cluster_revision": market.get("cluster_revision"),
            "cluster_event_id": market.get("cluster_event_id"), "cluster_open_time": market.get("cluster_open_time"),
            "exit_labels": labels, "exit_require_super": params["exit_require_super"],
            "rsi_previous": _decimal(market.get("rsi_previous")), "rsi_current": _decimal(market.get("rsi_current")),
            "rsi_level": _decimal(params["rsi_overbought"] if long else params["rsi_oversold"]),
            "limit_price": None,
        }
        if state.quantity <= 0 or state.average_price is None:
            return ProfileResult(), NO_EXIT, facts
        bar_id = str(market.get("bar_id", state.state_revision))
        usable = (cluster_state in USABLE_STATES and market.get("cluster_quality") == "ok"
                  and isinstance(label, str) and label in BAR_LABELS)
        if usable and label in labels and (not params["exit_require_super"] or market.get("cluster_super") is True):
            action = CloseTrade(f"{plan.trade_id}:cluster-exit:{bar_id}", plan.trade_id, state.state_revision,
                                CLUSTER_EXIT, order_type=ExitOrderType.MARKET)
            return ProfileResult((action,), _exit_state(CLUSTER_EXIT, bar_id, facts)), CLUSTER_EXIT, facts
        if _rsi_crossed(long, facts["rsi_previous"], facts["rsi_current"], facts["rsi_level"]):
            reason = RSI_OVERBOUGHT_EXIT if long else RSI_OVERSOLD_EXIT
            command_id = f"{plan.trade_id}:rsi-exit:{bar_id}"
            if params["rsi_exit_order"] == LIMIT_AT_BAR_EXTREME:
                price = market.get("high") if long else market.get("low")
                try:
                    limit = validate_price(price, "high" if long else "low")
                except (TypeError, ValueError):
                    return ProfileResult(), NO_EXIT, facts
                facts["limit_price"] = limit
                action = CloseTrade(command_id, plan.trade_id, state.state_revision, reason,
                                    order_type=ExitOrderType.LIMIT, limit_price=limit)
            else:
                action = CloseTrade(command_id, plan.trade_id, state.state_revision, reason,
                                    order_type=ExitOrderType.MARKET)
            return ProfileResult((action,), _exit_state(reason, bar_id, facts)), RSI_EXIT, facts
        return ProfileResult(), CLUSTER_MISSING if cluster_state == "missing" else NO_EXIT, facts


def _parameters(parameters: Mapping[str, object]) -> dict[str, object]:
    """Параметры профиля поверх значений по умолчанию: служебный ``type`` и посторонние ключи не мешают."""
    known = {key: value for key, value in dict(parameters or {}).items() if key in PARAMETERS.names()}
    return {**PARAMETERS.defaults(), **known}


def _extreme(context: PlanningContext, side: str) -> Decimal | ProfileResult:
    references = context.signal.idea_references or {}
    key = "extreme_low" if side == "BUY" else "extreme_high"
    try:
        extreme = validate_price(references[key], key)
    except (KeyError, TypeError, ValueError):
        return ProfileResult(state={"reason": "missing-cluster-extreme"})
    moment, available = references.get("extreme_time"), context.signal.available_at
    if moment is not None and available is not None:
        try:
            if _utc(moment) > _utc(available):
                return ProfileResult(state={"reason": "cluster-extreme-unavailable"})
        except (TypeError, ValueError):
            return ProfileResult(state={"reason": "missing-cluster-extreme"})
    return extreme


def _utc(value) -> pd.Timestamp:
    stamp = pd.Timestamp(value)
    if pd.isna(stamp):
        raise ValueError("time")
    return stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")


def _rsi_pair(frame, period: int) -> tuple[Decimal | None, Decimal | None]:
    if "close" not in frame.columns or len(frame) < period + 2:
        return None, None
    from src.strategies.indicators.rsi.indicator import RsiIndicator

    series = RsiIndicator(period=period).compute(frame[["close"]])["rsi"]
    return _decimal(series.iloc[-2]), _decimal(series.iloc[-1])


def _rsi_crossed(long: bool, previous: Decimal | None, current: Decimal | None, level: Decimal | None) -> bool:
    """«Пересёк насквозь»: LONG — снизу вверх через перекупленность, SHORT — сверху вниз через перепроданность."""
    if previous is None or current is None or level is None:
        return False
    return previous < level <= current if long else previous > level >= current


def _exit_state(reason: str, bar_id: str, facts: Mapping[str, object]) -> dict[str, object]:
    """Последнее решение о выходе — в состоянии профиля сделки: «почему вышли» без разбора трасс."""
    return {"exit_reason": reason, "exit_bar": bar_id,
            **{f"exit_{key}": facts[key] for key in ("cluster_label", "cluster_event_id", "cluster_revision",
                                                    "rsi_previous", "rsi_current", "limit_price")}}


def _cell(row, column: str):
    try:
        value = row[column]
    except (KeyError, IndexError):
        return None
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    if hasattr(value, "item"):
        value = value.item()
    return value


def _decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        return None
    return Decimal(str(value))


def _side(signal_type: SignalType) -> str | None:
    if signal_type is SignalType.BUY:
        return "BUY"
    if signal_type is SignalType.SELL:
        return "SELL"
    return None


def _created_at(context: PlanningContext) -> datetime:
    created_at = context.market.get("created_at") or context.signal.bar_time
    if created_at is None:
        return datetime.min
    if isinstance(created_at, datetime):
        return created_at
    if hasattr(created_at, "to_pydatetime"):
        return created_at.to_pydatetime()
    raise ValueError("created_at must be a datetime")
