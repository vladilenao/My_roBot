"""Неизменяемое событие шины и конструкторы для каждого типа из каталога.

Событие самодостаточно: всё, что нужно для представления, лежит в нём самом,
поэтому получателю не требуется обращаться к базе, брокеру или конфигурации.
Сериализуемая форма описана в ``docs/notification/event-schemas.md``, её источник
правды — ``src/events/schema.py``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Mapping

from src.events.types import EventType
from src.events.schema import DIAGNOSTIC_PAYLOAD_FIELDS
from src.events.visual import VisualSnapshot, freeze

_EXECUTION_AMOUNTS = frozenset(
    {"price", "stop", "previous_stop", "take_profit", "pnl", "pnl_at_stop", "fee", "balance", "gross_pnl", "net_pnl", "fees_total",
     "budget_base", "portfolio_pct", "risk_budget", "open_risk", "pending_risk", "free_risk", "risk_excess"}
)


def _diagnostics_payload(details, *, economics=False):
    names = (*DIAGNOSTIC_PAYLOAD_FIELDS, "algorithm_version", "risk_amount", "costs_amount", "slippage_amount", "payoff_ratio", "threshold") if economics else DIAGNOSTIC_PAYLOAD_FIELDS
    amounts = {"budget_base", "portfolio_pct", "risk_budget", "open_risk", "pending_risk", "free_risk", "risk_excess",
               "risk_amount", "costs_amount", "slippage_amount", "payoff_ratio", "threshold"}
    return {key: _amount(value) if key in amounts else value for key, value in (details or {}).items() if key in names}


def _freeze(payload: Mapping[str, Any] | None) -> Mapping[str, Any]:
    """Сделать payload неизменяемым и убрать незаполненные необязательные поля.

    ``None`` означает «поля нет»: незаполненная цена в JSON не должна выглядеть как
    ``null``, потому что получатель читает отсутствие ключа иначе, чем значение.
    """
    if not payload:
        return MappingProxyType({})
    return freeze({key: value.data if isinstance(value, VisualSnapshot) else value
                   for key, value in payload.items() if value is not None})


def _amount(value: Any) -> Any:
    """Привести цену, цель или сумму к ``Decimal``.

    В сериализованной форме это строка: так не теряются ни знаки, ни точность,
    а схема payload остаётся исполнимым контрактом, а не пожеланием.
    """
    if value is None or isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _text(value: Any) -> Any:
    """Привести значение к JSON-совместимому виду.

    Контейнеры разворачиваются рекурсивно: ``targets`` — это кортеж значений, и в
    сериализованной форме он должен быть массивом, а не строкой repr.
    """
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, datetime):
        return value.isoformat()
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    if isinstance(value, (tuple, list)):
        return [_text(item) for item in value]
    if isinstance(value, Mapping):
        return {str(key): _text(item) for key, item in value.items()}
    return str(value)


def _as_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        return value
    to_pydatetime = getattr(value, "to_pydatetime", None)
    if callable(to_pydatetime):
        return to_pydatetime()
    raise TypeError(f"Не удалось привести {type(value).__name__} к datetime")


@dataclass(frozen=True)
class Event:
    """Событие шины: тип, контекст и неизменяемый payload."""

    type: EventType
    instrument: str = ""
    bar_time: datetime | None = None
    timeframe: str = ""
    payload: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "payload", _freeze(self.payload))
        object.__setattr__(self, "bar_time", _as_datetime(self.bar_time))
        object.__setattr__(self, "type", EventType(self.type))

    def get(self, key: str, default: Any = None) -> Any:
        """Значение payload или запасное значение, если поля нет."""
        return self.payload.get(key, default)

    def to_dict(self) -> dict[str, Any]:
        """Сериализуемая форма, соответствующая JSON Schema типа."""
        return {
            "type": self.type.value,
            "instrument": self.instrument,
            "bar_time": self.bar_time.isoformat() if self.bar_time else None,
            "timeframe": self.timeframe,
            "payload": {key: _text(value) for key, value in self.payload.items()},
        }

    @classmethod
    def _make(cls, event_type: EventType, **kwargs: Any) -> "Event":
        return cls(type=event_type, **kwargs)

    @classmethod
    def startup_analysis(cls, instrument: str, *, published_at: datetime,
                         results: list[Mapping[str, Any]] | tuple = (),
                         available_bars: int, required_bars: int,
                         coverage_complete: bool, reason: str = "",
                         bar_time: Any = None, timeframe: str = "") -> "Event":
        """Информационный обзор, не торговое решение или принятая заявка."""
        return cls._make(EventType.STARTUP_ANALYSIS, instrument=instrument,
                         bar_time=bar_time, timeframe=timeframe,
                         payload={"published_at": published_at, "results": results,
                                  "available_bars": available_bars, "required_bars": required_bars,
                                  "coverage_complete": coverage_complete, "reason": reason})

    @classmethod
    def market_data_status(cls, instrument: str, *, timeframe: str, session: str,
                            data_state: str, observed_at: datetime, reason: str = "",
                            phase: str = "unknown", break_kind: str | None = None,
                            last_due: Any = None, next_event: Any = None, schedule: Any = None,
                           received_bar: Any = None, analyzed_bar: Any = None,
                           analysis_mode: str = "", expected_bar: Any = None,
                           publication_deadline: Any = None, next_open: Any = None,
                           available_bars: int = 0, required_bars: int = 0,
                           coverage_complete: bool = False, ingestion: dict | None = None,
                           hold: dict | None = None) -> "Event":
        return cls._make(EventType.MARKET_DATA_STATUS, instrument=instrument, timeframe=timeframe,
                          payload={"session": session, "phase": phase, "break_kind": break_kind,
                                   "last_due": last_due, "next_event": next_event, "schedule": schedule,
                                   "data_state": data_state,
                                  "observed_at": observed_at, "reason": reason,
                                  "received_bar": received_bar, "analyzed_bar": analyzed_bar,
                                  "analysis_mode": analysis_mode, "expected_bar": expected_bar,
                                  "publication_deadline": publication_deadline, "next_open": next_open,
                                  "available_bars": available_bars, "required_bars": required_bars,
                                  "coverage_complete": coverage_complete, "ingestion": ingestion,
                                  "hold": hold})

    @classmethod
    def decision(
        cls,
        instrument: str,
        *,
        outcome: str,
        side: str,
        price: Any = None,
        strategy: str = "",
        filter_profile: str = "",
        filtered_out: bool = False,
        event_id: str = "",
        bar_time: Any = None,
        timeframe: str = "",
        analysis_mode: str = "",
    ) -> "Event":
        """Исход анализа по контракту за тик."""
        return cls._make(
            EventType.DECISION,
            instrument=instrument,
            bar_time=bar_time,
            timeframe=timeframe,
            payload={
                "outcome": outcome,
                "side": side,
                "price": _amount(price),
                "strategy": strategy,
                "filter_profile": filter_profile,
                "filtered_out": filtered_out,
                "event_id": event_id,
                "analysis_mode": analysis_mode or None,
            },
        )

    @classmethod
    def signal(
        cls,
        instrument: str,
        *,
        side: str,
        quantity: int,
        entry: Any,
        stop: Any,
        targets: tuple[Any, ...] = (),
        expected_r: Any = None,
        risk_amount: Any = None,
        reward_amount: Any = None,
        costs_amount: Any = None,
        payoff_ratio: Any = None,
        fixed_reward_amount: Any = None,
        fixed_quantity: int | None = None,
        net_reward_amount: Any = None,
        algorithm_version: str | None = None,
        diagnostics: Mapping[str, Any] | None = None,
        strategy: str = "",
        filter_profile: str = "",
        bar_time: Any = None,
        timeframe: str = "",
        trade_id: str = "",
        visual: VisualSnapshot | Mapping | None = None,
        event_id: str = "",
        clusters: Mapping[str, str] | None = None,
    ) -> "Event":
        """Рекомендация: план допущен и уйдёт в заявку, но ещё не исполнен."""
        return cls._make(
            EventType.SIGNAL,
            instrument=instrument,
            bar_time=bar_time,
            timeframe=timeframe,
            payload={
                "side": side,
                "quantity": quantity,
                "entry": _amount(entry),
                "stop": _amount(stop),
                "targets": tuple(_amount(target) for target in targets),
                "expected_r": _amount(expected_r),
                "risk_amount": _amount(risk_amount),
                "reward_amount": _amount(reward_amount),
                "costs_amount": _amount(costs_amount),
                "payoff_ratio": _amount(payoff_ratio),
                "fixed_reward_amount": _amount(fixed_reward_amount),
                "fixed_quantity": fixed_quantity,
                "net_reward_amount": _amount(net_reward_amount),
                "algorithm_version": algorithm_version,
                **_diagnostics_payload(diagnostics),
                "strategy": strategy,
                "filter_profile": filter_profile,
                "trade_id": trade_id,
                "visual": visual,
                "event_id": event_id,
                **({"clusters": dict(clusters)} if clusters else {}),
            },
        )

    @classmethod
    def rejected(
        cls,
        instrument: str,
        *,
        reason: str,
        code: str = "",
        diagnostics: Mapping[str, Any] | None = None,
        side: str = "",
        price: Any = None,
        strategy: str = "",
        filter_profile: str = "",
        bar_time: Any = None,
        timeframe: str = "",
        event_id: str = "",
        clusters: Mapping[str, str] | None = None,
    ) -> "Event":
        """Недопуск сделки на допуске."""
        return cls._make(
            EventType.REJECTED,
            instrument=instrument,
            bar_time=bar_time,
            timeframe=timeframe,
            payload={
                "reason": reason,
                "code": code,
                "side": side,
                "price": _amount(price),
                "strategy": strategy,
                "filter_profile": filter_profile,
                "event_id": event_id,
                **_diagnostics_payload(diagnostics, economics=True),
                **({"clusters": dict(clusters)} if clusters else {}),
            },
        )

    @classmethod
    def broker_event(
        cls,
        event_type: EventType,
        *,
        trade_id: str = "",
        instrument: str = "",
        bar_time: Any = None,
        timeframe: str = "",
        **payload: Any,
    ) -> "Event":
        """Событие исполнителя: структурный факт без готового текста.

        Исполнитель сообщает, что произошло, а как это показать решает шаблон
        канала. ``trade_id`` остаётся внутри события для корреляции и в текст
        не выводится; у события клиринга нет ни сделки, ни контракта.
        """
        body = {
            key: _amount(value) if key in _EXECUTION_AMOUNTS else value
            for key, value in payload.items()
        }
        if trade_id:
            body["trade_id"] = trade_id
        return cls._make(
            event_type,
            instrument=instrument,
            bar_time=bar_time,
            timeframe=timeframe,
            payload=body,
        )

    @classmethod
    def broker_account(cls, kind: str, *, contour: str, account: str, event_id: str, **fields: Any) -> "Event":
        """Событие контура на брокере (add-sandbox-contour): ``started``, ``refused``, ``reconcile_alarm``,
        ``reconcile_cleared``, ``execution_hold``, ``execution_resumed``, ``catalog_changed``, ``drift``, ``stopped``.
        ``account`` — только последние символа номера."""
        return cls._make(EventType.BROKER_ACCOUNT,
                         payload={"kind": kind, "contour": contour, "account": account, "event_id": event_id,
                                  **{key: value for key, value in fields.items() if value is not None}})

    @classmethod
    def broker_order(cls, kind: str, *, contour: str, trade_id: str, event_id: str, instrument: str = "",
                     bar_time: Any = None, **fields: Any) -> "Event":
        """Заявка контура на брокере (add-tinvest-orders): ``sent``, ``unknown``, ``found``, ``resent``,
        ``cancelling``, ``requoted``, ``exit_rejected``, ``emergency_market``. Номер заявки — последние символы."""
        return cls._make(EventType.BROKER_ORDER, instrument=instrument, bar_time=bar_time,
                         payload={"kind": kind, "contour": contour, "trade_id": trade_id, "event_id": event_id,
                                  **{key: _amount(value) if key == "price" else value
                                     for key, value in fields.items() if value is not None}})

    @classmethod
    def clearing_done(cls, *, balance: Any = None, positions: int = 0, bar_time: Any = None) -> "Event":
        """Сверка счёта завершена: снимок баланса и число открытых позиций."""
        return cls._make(
            EventType.CLEARING_DONE,
            bar_time=bar_time,
            payload={"balance": _amount(balance), "positions": positions},
        )

    @classmethod
    def heartbeat(cls, *, tick_count: int, error_count: int, feed_lag: int | None = None) -> "Event":
        """Пульс робота по окончании тика; ``feed_lag`` — неприменённые изменения ленты ядра."""
        payload = {"tick_count": tick_count, "error_count": error_count}
        if feed_lag is not None:
            payload["feed_lag"] = feed_lag
        return cls._make(EventType.HEARTBEAT, payload=payload)

    @classmethod
    def tick_started(cls, *, tick_id: str) -> "Event":
        """Служебная граница начала обработки одного тика."""
        return cls._make(EventType.TICK_STARTED, payload={"tick_id": tick_id})

    @classmethod
    def tick_finished(cls, *, tick_id: str, completed: bool) -> "Event":
        """Служебная граница завершения обработки одного тика."""
        return cls._make(
            EventType.TICK_FINISHED,
            payload={"tick_id": tick_id, "completed": completed},
        )

    @classmethod
    def error(cls, *, operation: str, message: str = "") -> "Event":
        """Ошибка операции: пользователю достаётся название операции, не дамп."""
        return cls._make(
            EventType.ERROR,
            payload={"operation": operation, "message": message},
        )

    @classmethod
    def rate_limited(cls, *, source: str = "") -> "Event":
        """Исчерпан лимит запросов к брокеру; пользователю не показывается."""
        return cls._make(EventType.RATE_LIMITED, payload={"source": source})
