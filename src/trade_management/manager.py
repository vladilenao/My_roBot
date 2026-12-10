"""Workflow coordinator for durable, addressed trade management."""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, Decimal, InvalidOperation
from typing import Callable, Mapping, Sequence
from uuid import uuid4
from contextlib import contextmanager

from src.broker.port import BrokerPort, CommissionRate, ExecutionEvent, ExecutionStatus, FeeAdjustment, resolve_execution_fee
from src.logging_setup import get_logger
from src.market_calendar.expiry import expiry_cutoff
from src.portfolio.risk import PortfolioRiskManager, RiskLimits, RiskTrade
from src.scheduler.clock import Clock, as_aware, as_clock
from src.scheduler.timing import tf_period_minutes
from src.strategies.contracts import Decision, SignalType
from src.trade_journal.reducer import ExecutionReducer
from src.trade_journal.observations import observe_bar
from src.trade_journal.storage import RecoveredTrade, ReservationCandidate, Storage
from src.trade_management.actions import (
    AddToTrade, CancelEntry, CloseTrade, MoveStop, OpenTrade, ReduceTrade, TradeAction,
    action_from_payload, action_payload,
)
from src.instruments.futures import family_for, family_key
from src.instruments.model import instrument_key
from src.trade_management.errors import (
    InvalidStopBoundaryError,
    ReservationRejected,
    TradeManagementException,
    RiskStateUnknown,
)
from src.trade_management.audit import (
    CalculationTraceRepository,
    MeasuredValue,
    TraceLinks,
    TraceOutcome,
    calculation_trace,
)
from src.trade_management.economics import plan_economics, entry_price_deviation
from src.trade_management.models import (
    PlanEconomics, PortfolioBudgetPolicy, SignalAdmission, TradePhase, TradePlan, rebase_on_average, rejection_message, rejection_reason,
)
from src.trade_management.opposite_signals import handle_raw_opposite_signal
from src.trade_management.pipeline import (
    PROFILE_CLASSES,
    build_management_market,
    build_profile_snapshot,
)
from src.trade_management.profiles.base import ManagementContext, PlanningContext, ProfileResult
from src.trade_management.notification import lifecycle_snapshot
from src.trade_management import session_guard
from src.trade_management.intraday_settings import IntradaySettings
from src.events.visual import market_snapshot, utc, with_forming_candle
from src.scheduler.timing import CandleScheduler


log = get_logger(__name__)


_INCREASES = (OpenTrade, AddToTrade)
_MANAGEABLE = {TradePhase.OPEN, TradePhase.BUILDING, TradePhase.REDUCING}
# Закрытие с ценой в заявке — ожидающий лимит (add-cluster-exits-profile): не «закрытие в процессе».
_NOT_LIMIT_CLOSE = " AND o.requested_price IS NULL"
# Остановка торгового контура командой (add-control-api).
CONTOUR_NO_ENTRIES = "no_entries"
CONTOUR_CLOSE_ALL = "close_all"
CONTOUR_STOPPING = "contour-stopping"   # отказ новому входу или добору
CONTOUR_STOP = "contour-stop"           # снятие входа и закрытие позиции
# Снятие инструмента из состава контура (add-contour-membership).
INSTRUMENT_REMOVING = "instrument-removing"   # отказ новому входу или добору по инструменту
INSTRUMENT_REMOVE = "instrument-remove"       # снятие входа и закрытие позиции инструмента
# Недоставленное закрытие остановки с устаревшей ревизией снято и поставлено заново (fix-stop-command-freshness).
STOP_COMMAND_RENEWED = "stop-command-renewed"
# Нет пульса ядра (add-contour-recovery): отказ новому входу или добору, остальное — по плану.
CORE_LOST = "core-lost"
# Предохранители контура на брокере (add-account-guards): запрет новых входов и доборов по всему контуру.
GUARD_DAILY_LOSS = "daily-loss"
GUARD_BROKER_REJECTS = "broker-rejects"
GUARD_REASONS = (GUARD_DAILY_LOSS, GUARD_BROKER_REJECTS)
# Контур на брокере (add-tinvest-orders): снятие привязки, заморозка сверкой, капитал не прочитан.
BINDING_REMOVING = "binding-removing"
BINDING_REMOVE = "binding-remove"
INSTRUMENT_FROZEN = "instrument-frozen"
ACCOUNT_UNAVAILABLE = "счёт недоступен"


def _check_stop_mode(mode) -> None:
    if mode not in (None, CONTOUR_NO_ENTRIES, CONTOUR_CLOSE_ALL):
        raise ValueError(f"Неизвестный режим остановки: {mode!r}")
_TERMINAL = {TradePhase.CLOSED, TradePhase.CANCELLED}
_DEFAULT_RISK_LIMITS = RiskLimits(
    per_trade=Decimal("100"),
    per_instrument=Decimal("100"),
    per_group={},
    portfolio=Decimal("2"),
)
STOP_BOUNDARY_REASON = "stop_loss_beyond_market_boundary"
GAP_ENTRY_REASON = "gap-entry"
DEFAULT_SLIPPAGE_TOLERANCE = Decimal("0.005")
BUDGET_REJECTION_CODES = frozenset(
    {"risk-budget", "margin-committed-by-pending-orders", "margin-budget", "broker-margin"}
)


@dataclass(frozen=True)
class DispatchDataEvidence:
    """Read-only допуск данных; None актуальности не означает разрешение.

    Инспектор и его guard предоставляет composition. Здесь нет зависимости
    от gRPC, автоматического TTL или самостоятельного чтения market API.
    """

    execution_ready: bool
    work_ready: bool
    intent_current: bool | None = None

    def __post_init__(self):
        if type(self.execution_ready) is not bool or type(self.work_ready) is not bool:
            raise ValueError("Data evidence требует явные boolean признаки готовности")
        if self.intent_current is not None and type(self.intent_current) is not bool:
            raise ValueError("Актуальность должна быть boolean либо unknown")


@dataclass(frozen=True)
class _Sizing:
    """Результат расчёта размера входа и причина отказа бюджета, если он есть."""

    quantity: int
    risk_amount: Decimal
    code: str | None
    candidate_quantity: int
    per_unit_risk: Decimal
    go: Decimal
    used_risk: Decimal
    used_margin: Decimal
    risk_budget: Decimal
    margin_budget: Decimal
    limiting_constraint: str | None = None


@dataclass(frozen=True)
class _BudgetState:
    base: Decimal
    limit: Decimal
    open_risk: Decimal
    pending_risk: Decimal
    open_margin: Decimal
    pending_margin: Decimal
    trades: tuple[RiskTrade, ...]
    future_cost_sources: Mapping[str, str]

    @property
    def used_risk(self):
        return self.open_risk + self.pending_risk

    @property
    def used_margin(self):
        return self.open_margin + self.pending_margin


def _is_opposite(side: str, signal_type: SignalType) -> bool:
    return (side == SignalType.BUY.value and signal_type is SignalType.SELL) or (
        side == SignalType.SELL.value and signal_type is SignalType.BUY
    )


def _exposure_key(instrument_id: str, ticker: str | None = None, short_name: str | None = None,
                  family: str | None = None) -> str:
    """Ключ общей позиции счёта: семейство фьючерса, для прочих инструментов — сам контракт.

    Семейство берётся из карточки, иначе распознаётся по тикеру и короткому
    имени (``NGV6``, ``BR-6.25``); нераспознанный или неоднозначный инструмент
    сравнивается только по своему адресу.
    """
    try:
        found = family_key(family) if family else family_for(ticker or instrument_id, name=short_name or "")
    except ValueError:
        found = None
    return f"family:{found}" if found else instrument_id


def _expires_within(
    meta, now: datetime, block_days: int, calendar=None, close_before_end: timedelta = timedelta(0),
) -> bool:
    """Наступил ли к ``now`` (naive UTC) рубеж близкой экспирации контракта.

    ``expiration_date`` у акций отсутствует (``None``) — такие контракты всегда
    считаются неистекшими. Календарный рубеж — ``block_days`` суток по 24 часа
    до экспирации; попавший в перерыв по расписанию ``calendar`` рубеж
    сдвигается на конец последней сессии минус ``close_before_end``.
    """
    expiration_date = getattr(meta, "expiration_date", None)
    if expiration_date is None or expiration_date != expiration_date:  # None или NaT — даты нет
        return False
    cutoff = expiry_cutoff(calendar, expiration_date - timedelta(days=block_days), close_before_end)
    return now >= cutoff.at


def plan_reference_entry(plan_json: str) -> Decimal:
    """Planned entry price of a stored plan, as recorded in its immutable json."""
    return Decimal(str(json.loads(plan_json)["reference_entry"]))


UNDELIVERED = "UNDELIVERED"
UNDELIVERED_REASON = "entry-undelivered"
# Снятие ожидающего лимитного закрытия после закрытия сделки (add-cluster-exits-profile).
LIMIT_EXIT_TRADE_CLOSED = "trade-closed"


def created_before_step(created_at, since) -> bool:
    """Команда создана раньше начала торгового шага ``since``: её актуальность не доказать.

    Единственное определение и для допуска доставки, и для снятия недоставленных
    увеличений; наивное время журнала трактуется как UTC.
    """
    if since is None:
        return False
    stamp = datetime.fromisoformat(created_at) if isinstance(created_at, str) else created_at
    return as_aware(stamp) < as_aware(since)


def _known_timeframe(timeframe: str) -> bool:
    """Таймфрейм плана распознан и пригоден для сопровождения по барам."""
    if not timeframe:
        return False
    try:
        tf_period_minutes(timeframe)
    except ValueError:
        return False
    return True


def stop_entry_signal(decision: Decision, price_step: Decimal) -> Decision:
    """Событие со стоп-входом → событие с ценой срабатывания (add-cluster-reversal-strategy): ориентир плюс сдвиг
    в шагах цены, BUY — вверх на сетку, SELL — вниз. Профиль планирует от этой цены, ``reference_entry`` = она."""
    if price_step <= 0:
        raise ValueError("price_step must be positive")
    base = Decimal(str(decision.price))
    offset = price_step * decision.entry.offset_ticks
    if decision.signal_type is SignalType.BUY:
        trigger = ((base + offset) / price_step).to_integral_value(rounding=ROUND_CEILING) * price_step
    else:
        trigger = ((base - offset) / price_step).to_integral_value(rounding=ROUND_FLOOR) * price_step
    return replace(decision, price=float(trigger))


def _entry_overdue(plan_data, acked_at: datetime, now: datetime) -> bool:
    """Истёк ли срок незаполненного входа: срок стоп-входа плана, иначе срок по ТФ от подтверждения заявки.

    ``plan_data`` — ``TradePlan`` или JSON плана из журнала.
    """
    if isinstance(plan_data, Mapping):
        raw = plan_data.get("entry_expires_at")
        expires = None if raw is None else datetime.fromisoformat(str(raw))
        timeframe = str(plan_data.get("timeframe", ""))
    else:
        expires, timeframe = getattr(plan_data, "entry_expires_at", None), plan_data.timeframe
    if expires is not None:
        return now >= as_aware(expires)
    return now - as_aware(acked_at) > timedelta(seconds=_entry_ttl_seconds(timeframe))


def _entry_ttl_seconds(timeframe: str) -> int:
    """Срок ожидания исполнения входа в секундах по таймфрейму сделки.

    Пустой таймфрейм (планы до внедрения этого правила) и крупные таймфреймы
    получают потолок 24 часа, чтобы незаполненный вход не жил вечно.
    """
    if not timeframe:
        return 24 * 3600
    minutes = tf_period_minutes(timeframe)
    if minutes <= 30:
        return 3600
    if minutes < 240:
        return 4 * 3600
    return 24 * 3600


def pd_timestamp_iso(value) -> str:
    """Минута как UTC ISO без пояса — тот же вид, что у рыночной базы."""
    stamp = value if not isinstance(value, str) else datetime.fromisoformat(value)
    if getattr(stamp, "tzinfo", None) is not None:
        stamp = stamp.astimezone(timezone.utc).replace(tzinfo=None)
    return stamp.isoformat()


def _instrument_ids(value) -> tuple[str, ...]:
    return (value,) if isinstance(value, str) else tuple(dict.fromkeys(value))


class TradeManager:
    """Coordinates workflow intent without duplicating factual broker state.

    SQLite remains authoritative for plans, orders, and confirmed fills.  This
    class keeps no position cache; ``restore`` always reads the durable snapshot.
    """

    def __init__(
        self,
        storage: Storage,
        broker: BrokerPort,
        *,
        initial_balance: Decimal = Decimal("0"),
        post_fill_check: Callable[[ExecutionEvent], tuple[TradeAction, ...]] | None = None,
        budget_observer: Callable[[Mapping[str, object]], None] | None = None,
        execution_observer: Callable[[ExecutionEvent, Mapping[str, object]], None] | None = None,
        profiles_config: Mapping[str, Mapping[str, object]] | None = None,
        profile_versions: Mapping[str, int] | None = None,
        risk_limits: RiskLimits | None = None,
        max_qty: int | None = None,
        commission: Decimal | float | str | None = None,
        commission_pct: Decimal | float | str | None = None,
        slippage: Decimal | float | str | None = None,
        slippage_tolerance: Decimal | float | str | None = None,
        signal_filter: object | None = None,
        contract_expiry_block_days: int = 2,
        contract_expiry_close_before_end_min: int = 20,
        direction_limits: Mapping[str, Sequence[str]] | None = None,
        min_trade_risk_pct: Decimal | float | str | None = None,
        portfolio_pct: Decimal | float | str | None = None,
        min_risk_cost_ratio: Decimal | float | str = Decimal("2"),
        min_net_payoff: Decimal | float | str = Decimal("1.5"),
        max_slippage_r: Decimal | float | str = Decimal("0.25"),
        max_entry_deviation_r: Decimal | float | str = Decimal("0.25"),
        live_market_provider=None,
        clock: Clock | Callable[[], datetime] | None = None,
        cluster_gate: object | None = None,
        intraday_settings: IntradaySettings | None = None,
        session_calendar: Callable[[object, datetime], object] | None = None,
        protection_timeframe: str = "1m",
        capital_provider: Callable[[], Decimal | None] | None = None,
        commission_rate: Callable[[object, datetime], CommissionRate | None] | None = None,
    ) -> None:
        self._storage = storage
        self._broker = broker
        # Кластерный фильтр входа (src.clusters.gate.ClusterGate); None — выключен.
        self._cluster_gate = cluster_gate
        self._clock = as_clock(clock)
        # Стратегии привязок, прошедших допуск: подпись занявшей инструмент привязки в отказе instrument-busy.
        self._assignment_strategies: dict[str, str] = {}
        self._reducer = ExecutionReducer(storage)
        self._initial_balance = initial_balance
        self._post_fill_check = post_fill_check
        self._budget_observer = budget_observer
        self._execution_observer = execution_observer
        self._visual_instruments = {}
        self._visual_markets = {}
        self._minute_source = None   # (инструмент, с, по) → закрытые минутки для незакрытой свечи графика
        self._management_inputs = None  # крючок кадра сопровождения: кластерные бары (add-cluster-exits-profile)
        self._last_budget_alert = None
        self._profiles_config = dict(profiles_config or {})
        # Ревизии профилей справочника (add-binding-catalog-profiles): версия профиля в плане новой сделки.
        self._profile_versions = dict(profile_versions or {})
        self._risk_limits = risk_limits or _DEFAULT_RISK_LIMITS
        self._max_qty = max_qty if isinstance(max_qty, int) and max_qty > 0 else 10
        self._commission = Decimal(str(commission)) if commission is not None else Decimal("0")
        # Комиссия за сторону, % стоимости контракта (add-commission-pct); None — ``commission`` ₽ за контракт.
        self._commission_pct = Decimal(str(commission_pct)) if commission_pct is not None else None
        # Ставка инструмента вместо общего процента (fix-finam-fee-estimate); None — всегда ``commission_pct``.
        self._commission_rate = commission_rate
        self._slippage = Decimal(str(slippage)) if slippage is not None else Decimal("0")
        self._slippage_tolerance = (
            Decimal(str(slippage_tolerance)) if slippage_tolerance is not None else DEFAULT_SLIPPAGE_TOLERANCE
        )
        self._signal_filter = signal_filter
        self._risk = PortfolioRiskManager()
        self._traces = CalculationTraceRepository(storage)
        self._unknown_timeframe_reported: set[str] = set()
        self._contract_expiry_block_days = contract_expiry_block_days
        self._contract_expiry_close_before_end = timedelta(minutes=contract_expiry_close_before_end_min)
        self._direction_limits = {
            instrument_type: frozenset(str(direction).lower() for direction in directions)
            for instrument_type, directions in (direction_limits or {}).items()
        }
        self._min_trade_risk_pct = (
            Decimal(str(min_trade_risk_pct)) if min_trade_risk_pct is not None else Decimal("0")
        )
        self._budget_policy = PortfolioBudgetPolicy(Decimal(str(
            portfolio_pct if portfolio_pct is not None else risk_limits.portfolio if risk_limits is not None else 2
        )))
        self._min_risk_cost_ratio = Decimal(str(min_risk_cost_ratio))
        self._min_net_payoff = Decimal(str(min_net_payoff))
        self._max_slippage_r = Decimal(str(max_slippage_r))
        self._max_entry_deviation_r = Decimal(str(max_entry_deviation_r))
        self._live_market_provider = live_market_provider
        self._equity_unknown = False
        self._enqueued_at: dict[str, datetime] = {}
        self.contract_lifecycle = None
        # Сессионная защита внутридневных сделок: настройки, провайдер расписания
        # инструмента (instrument, now) -> TradingCalendar и таймфрейм цикла защиты,
        # на котором принимаются решения закрытия. Без провайдера правило выключено.
        self._intraday = intraday_settings
        self._session_calendar = session_calendar
        self._protection_timeframe = protection_timeframe
        self._session_instruments: dict[str, object] = {}
        # Остановка торгового контура командой (add-control-api): None — торгует,
        # иначе режим ``no_entries`` / ``close_all``; новых входов и доборов нет.
        self._contour_stop: str | None = None
        # Снятие инструментов из состава (add-contour-membership): ключ инструмента → режим.
        self._instrument_stops: dict[str, str] = {}
        # Запрет входов без связи с ядром (add-contour-recovery).
        self._core_lost = False
        self._guards: set[str] = set()
        # Контур на брокере (add-tinvest-orders): капитал со счёта вместо журнала, снятие привязок,
        # инструменты, замороженные сверщиком. У эмуляции источника капитала нет.
        self._capital = capital_provider
        self._assignment_stops: dict[str, str] = {}
        self._frozen: frozenset[str] = frozenset()

    def initialize_account(self):
        """Начальный капитал прогона существует и при отсутствии сделок."""
        with self._storage.transaction() as connection:
            self._ensure_account(connection, as_aware(self._clock.now()).isoformat())

    def contract_has_obligations(self, ticker):
        return bool(self._storage.connection.execute(
            "SELECT 1 FROM trades t JOIN positions p USING(trade_id) WHERE t.instrument_id=? "
            "AND (p.quantity>0 OR EXISTS(SELECT 1 FROM orders o WHERE o.trade_id=t.trade_id "
            "AND o.status IN ('PENDING','ACK','PARTIAL') AND o.action_type IN ('OPEN','ADD','CLOSE','REDUCE','CANCEL')))",
            (ticker,)).fetchone())

    def consume_queued_broker_events(self):
        drain = getattr(self._broker, "drain_addressed_events", None)
        if callable(drain):
            for event in drain():
                self.consume(event)

    def enqueued_at(self, command) -> datetime:
        """Момент создания команды для проверки «раньше начала шага» (fix-entry-command-enqueue-time).

        Момент постановки в очередь по рыночным часам менеджера — той же шкале, что
        и начало шага. ``outbox.created_at`` входа хранит время свечи сигнала,
        которая всегда открылась раньше шага; его сравнение с началом шага признало
        бы устаревшим любой свежий вход. Для команды, которую этот процесс не
        ставил (после перезапуска), остаётся запись журнала: она раньше начала шага.
        """
        return self._enqueued_at.get(command.command_id, command.created_at)

    def cancel_undelivered_increases(self, since, now=None) -> tuple[ExecutionEvent, ...]:
        """Снять неактуальные недоставленные входы и доборы (cancel-stale-undelivered-entries).

        Команда, созданная раньше начала текущего шага и не доставленная брокеру,
        уже никогда не пройдёт допуск по актуальности. Брокер о ней не знает,
        поэтому снятие локальное и не ждёт рыночных данных: outbox переводится
        в UNDELIVERED под guard доставки, затем reducer получает CANCEL.
        """
        now = as_aware(now or self._clock.now())
        candidates = [(command, outbox_status) for command, outbox_status in self._storage.undelivered_increases()
                      if outbox_status == UNDELIVERED or created_before_step(self.enqueued_at(command), since)]
        return self._cancel_undelivered(candidates, now)

    def expire_pending_entries(self, now=None) -> tuple[TradeAction, ...]:
        """Снять входы в ожидании с истёкшим сроком по всем инструментам (expire-pending-entries-before-admission).

        Вызывается перед допуском нового входа, чтобы просроченная заявка любого
        инструмента не занимала бюджет риска. Сроки и причина — те же, что у
        ``entry-timeout``: подтверждённая заявка снимается отменой через допуск
        доставки (он же ждёт, пока исполнение обработает минуты простоя), а
        неотправленная — локально, как ``entry-undelivered``. Только live: без
        допуска доставки (исторический режим) сверка не выполняется.
        """
        if not self._storage.outbox_guard_configured:
            return ()
        pending = self._storage.connection.execute(
            "SELECT 1 FROM trades WHERE phase=? LIMIT 1", (TradePhase.ENTRY_PENDING.value,)).fetchone()
        if pending is None:
            return ()
        now = as_aware(now or self._clock.now())
        undelivered = {command.trade_id: (command, outbox_status)
                       for command, outbox_status in self._storage.undelivered_increases()
                       if command.payload.get("type") == "OpenTrade"}
        submitted: list[TradeAction] = []
        local = []
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if state.phase is not TradePhase.ENTRY_PENDING:
                continue
            if self._storage.connection.execute(
                    "SELECT 1 FROM orders WHERE trade_id=? AND action_type='CANCEL' "
                    "AND status IN ('PENDING','ACK','PARTIAL')", (plan.trade_id,)).fetchone():
                continue  # отмена уже ожидает: вторую не создаём
            ttl = timedelta(seconds=_entry_ttl_seconds(plan.timeframe))
            if recovered.entry_ack_at is not None:
                if not _entry_overdue(plan, recovered.entry_ack_at, now):
                    continue
                log.info("Сверка сроков %s: отмена незаполненного входа %s (истёк срок ожидания исполнения)",
                         plan.instrument_id, plan.trade_id)
                action = CancelEntry(command_id=uuid4().hex, trade_id=plan.trade_id,
                                     state_revision=state.state_revision, reason="entry-timeout")
                if self.submit_action(action, assignment_id=plan.assignment_id):
                    submitted.append(action)
            elif plan.trade_id in undelivered:
                command, outbox_status = undelivered[plan.trade_id]
                if outbox_status == UNDELIVERED or now - as_aware(self.enqueued_at(command)) > ttl:
                    local.append((command, outbox_status))
        if submitted:
            # Подтверждение отмены освобождает резервацию до расчёта нового входа.
            self.dispatch(now)
            self.consume_queued_broker_events()
        if local:
            self._cancel_undelivered(local, now)
        return tuple(submitted)

    def _cancel_undelivered(self, candidates, now) -> tuple[ExecutionEvent, ...]:
        """Локально снять неотправленные команды: outbox → UNDELIVERED под guard, затем CANCEL."""
        if not candidates:
            return ()
        fresh = [command.command_id for command, outbox_status in candidates if outbox_status != UNDELIVERED]
        marked = set(self._storage.mark_outbox_undelivered(fresh))
        events = []
        for command, outbox_status in candidates:
            if outbox_status != UNDELIVERED and command.command_id not in marked:
                continue  # доставка успела взять команду: она не снимается
            event = ExecutionEvent(execution_id=f"{command.command_id}:undelivered-local-cancel",
                command_id=command.command_id, order_id=command.command_id, trade_id=command.trade_id,
                status=ExecutionStatus.CANCEL, filled_quantity=0, price=None, fee=Decimal(0),
                timestamp=now, reason=UNDELIVERED_REASON)
            log.info("Снят недоставленный %s %s: команда создана до начала шага и не отправлена брокеру",
                     "вход" if command.payload.get("type") != "AddToTrade" else "добор", command.trade_id)
            self._enqueued_at.pop(command.command_id, None)
            self.consume(event)
            events.append(event)
        return tuple(events)

    def drain_contract(self, ticker, *, market_close=None):
        """Отменить увеличения и закрыть остаток; не создавать второе ожидание."""
        now = as_aware(self._clock.now())
        rows = self._storage.connection.execute(
            "SELECT o.command_id,o.trade_id FROM orders o JOIN trades t USING(trade_id) "
            "JOIN outbox b ON b.command_id=o.command_id WHERE t.instrument_id=? "
            "AND o.action_type IN ('OPEN','ADD') AND o.status='PENDING' AND b.status='PENDING'", (ticker,)).fetchall()
        for command_id, trade_id in rows:
            self.consume(ExecutionEvent(execution_id=f"{command_id}:rollover-local-cancel", command_id=command_id,
                order_id=command_id, trade_id=trade_id, status=ExecutionStatus.CANCEL,
                filled_quantity=0, price=None, fee=Decimal(0), timestamp=now, reason="contract-rollover"))
        submitted = []
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != ticker:
                continue
            pending = self._storage.connection.execute("SELECT 1 FROM orders WHERE trade_id=? AND action_type IN ('OPEN','ADD') AND status IN ('PENDING','ACK','PARTIAL')", (plan.trade_id,)).fetchone()
            cancelling = self._storage.connection.execute("SELECT 1 FROM orders WHERE trade_id=? AND action_type='CANCEL' AND status IN ('PENDING','ACK','PARTIAL')", (plan.trade_id,)).fetchone()
            if pending and not cancelling:
                action = CancelEntry(command_id=uuid4().hex, trade_id=plan.trade_id, state_revision=state.state_revision, reason="contract-rollover")
                if self.submit_action(action, assignment_id=plan.assignment_id, market_close=market_close):
                    submitted.append(action)
        # Подтверждения CANCEL могут изменить ревизию: закрытия строятся после них.
        if submitted:
            self.dispatch(now)
            self.consume_queued_broker_events()
        # CancelEntry подтверждает отмену всех увеличений сделки, включая
        # неопределённую доставку после сбоя ACK. Поздние fills всё равно
        # применяются reducer-ом и снова удерживают переходный барьер.
        unresolved = self._storage.connection.execute(
            "SELECT o.command_id,o.trade_id FROM orders o JOIN trades t USING(trade_id) "
            "WHERE t.instrument_id=? AND o.action_type IN ('OPEN','ADD') AND o.status='PENDING' "
            "AND EXISTS(SELECT 1 FROM orders c WHERE c.trade_id=o.trade_id AND c.action_type='CANCEL' AND c.status='CANCEL')",
            (ticker,)).fetchall()
        for command_id, trade_id in unresolved:
            self.consume(ExecutionEvent(execution_id=f"{command_id}:rollover-confirmed-cancel", command_id=command_id,
                order_id=command_id, trade_id=trade_id, status=ExecutionStatus.CANCEL,
                filled_quantity=0, price=None, fee=Decimal(0), timestamp=now, reason="contract-rollover"))
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != ticker or state.quantity <= 0:
                continue
            closing = self._storage.connection.execute("SELECT 1 FROM orders o WHERE o.trade_id=? AND o.action_type='CLOSE' AND o.status IN ('PENDING','ACK','PARTIAL')" + _NOT_LIMIT_CLOSE, (plan.trade_id,)).fetchone()
            if not closing:
                action = CloseTrade(command_id=uuid4().hex, trade_id=plan.trade_id, state_revision=state.state_revision, reason="contract-rollover")
                if self.submit_action(action, assignment_id=plan.assignment_id, market_close=market_close):
                    submitted.append(action)
        return tuple(submitted)

    def management_obligations(self, instrument_id: str) -> tuple[RecoveredTrade, ...]:
        """Незавершённые сделки инструмента — источник ТФ сопровождения.

        Читает только журнал, без регистрации у брокера: цикл зовёт его на
        каждом шаге, чтобы знать таймфреймы планов, которые надо загружать и
        обходить, даже когда привязок на них в конфигурации не осталось.
        """
        return tuple(trade for trade in self._storage.load_trades() if trade.plan.instrument_id == instrument_id)

    def restore(self) -> tuple[RecoveredTrade, ...]:
        """Return pending and open trades solely from the SQLite snapshot."""
        recovered = self._storage.load_trades()
        register = getattr(self._broker, "register_trade", None)
        if callable(register):
            for trade in recovered:
                register(trade.plan)
        resume = getattr(self._broker, "resume_trade", None)
        if callable(resume):
            for trade in recovered:
                resume(trade)
        # A gap-entry guard first queues CloseTrade at revision N and then marks
        # its still-live trade REJECTED at N+1. It is the sole terminal snapshot
        # whose broker state must be restored for that durable close to survive
        # restart; it remains absent from the ordinary active recovery result.
        resume_guard = getattr(self._broker, "resume_gap_entry_guard_close", None)
        if callable(register) and callable(resume) and callable(resume_guard):
            for trade in self._storage.load_rejected_with_pending_close():
                if trade.state.phase is not TradePhase.REJECTED or trade.state.quantity <= 0:
                    continue
                for action in self._pending_proven_gap_guard_closes(trade):
                    register(trade.plan)
                    resume(trade)
                    resume_guard(trade, action)
        return recovered

    def _pending_proven_gap_guard_closes(self, trade: RecoveredTrade) -> tuple[CloseTrade, ...]:
        rows = self._storage.connection.execute(
            "SELECT b.payload_json FROM outbox b JOIN orders o ON o.command_id=b.command_id "
            "WHERE b.trade_id=? AND b.status='PENDING' AND o.action_type='CLOSE' AND o.status='PENDING'",
            (trade.plan.trade_id,),
        ).fetchall()
        actions = []
        for (payload,) in rows:
            try:
                action = _action_from_payload(json.loads(payload))
            except (TypeError, ValueError, KeyError, json.JSONDecodeError):
                continue
            if self._proven_gap_guard_close(
                self._storage.connection, action, trade.state.phase,
                trade.state.state_revision, trade.state.quantity,
            ):
                actions.append(action)
        return tuple(actions)

    def submit_plan(
        self,
        plan: TradePlan,
        action: OpenTrade,
        *,
        reservation: ReservationCandidate | None = None,
        risk_budget: Decimal | None = None,
        margin_budget: Decimal | None = None,
        traces: tuple[object, ...] = (),
        price_step: Decimal | None = None,
        step_cost: Decimal | None = None,
    ) -> bool:
        """Persist a newly planned entry and its durable broker intent atomically."""
        if action.trade_id != plan.trade_id or action.state_revision != 0:
            raise ValueError("opening action must own the new plan at revision 0")
        if action.quantity <= 0:
            raise ValueError("opening quantity must be positive")
        if reservation is not None and reservation.order_id != action.command_id:
            raise ValueError("reservation order_id must equal the opening command_id")
        if (risk_budget is None) != (margin_budget is None):
            raise ValueError("risk and margin budgets must be provided together")
        now = plan.created_at.isoformat()
        with self._storage.transaction() as connection:
            duplicate = connection.execute(
                "SELECT 1 FROM processed_signals WHERE assignment_id = ? AND signal_id = ?",
                (plan.assignment_id, plan.signal_id),
            ).fetchone()
            if duplicate:
                return False
            existing = connection.execute(
                "SELECT 1 FROM trades WHERE trade_id = ?", (plan.trade_id,)
            ).fetchone()
            if existing:
                return False
            connection.execute(
                "INSERT INTO trades (trade_id, assignment_id, instrument_id, signal_id, side, "
                "plan_json, profile_json, phase, state_revision, profile_state_json, "
                "created_at, updated_at, price_step, step_cost) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 'ENTRY_PENDING', 0, '{}', ?, ?, ?, ?)",
                (plan.trade_id, plan.assignment_id, plan.instrument_id, plan.signal_id, plan.side,
                 json.dumps(_plan_payload(plan), sort_keys=True),
                 json.dumps(_profile_payload(plan), sort_keys=True), now, now,
                 _factor_text(price_step), _factor_text(step_cost)),
            )
            connection.execute(
                "INSERT INTO positions VALUES (?, ?, 0, NULL, '0', '0', '0', ?)",
                (plan.trade_id, plan.side, now),
            )
            connection.execute(
                "INSERT INTO protection VALUES (?, NULL, NULL, NULL, NULL, ?)", (plan.trade_id, now),
            )
            for index, target in enumerate(plan.targets):
                connection.execute(
                    "INSERT INTO targets (target_id, trade_id, target_index, price, "
                    "planned_quantity, filled_quantity, status) VALUES (?, ?, ?, ?, 0, 0, 'PENDING')",
                    (target.target_id, plan.trade_id, index, str(target.price)),
                )
            connection.execute(
                "INSERT INTO processed_signals VALUES (?, ?, ?, ?)",
                (plan.assignment_id, plan.signal_id, plan.trade_id, now),
            )
            self._insert_action(connection, action, now)
            self._ensure_account(connection, now)
            self._reserve(connection, reservation, risk_budget, margin_budget, now)
            for trace in traces:
                self._traces.record_in_transaction(connection, trace)
        register = getattr(self._broker, "register_trade", None)
        if callable(register):
            register(plan)
        return True

    def _assert_stop_within_market(
        self, action: TradeAction, market_close: Decimal | float | None
    ) -> None:
        """Reject a protective stop that already lies beyond the market.

        A stop past the market for a long (above ``close``) or a short (below
        ``close``) fills at once at a worse price than the stop itself, so it
        converts the intended protection into a realised loss. The rejection is
        recorded on its own transaction and only then raised: a trace written
        inside the rolled-back step transaction would not survive the rollback.

        Without a market price (empty frame, no candles for the instrument) the
        check is skipped fail-safe and logged, so a missing feed can never
        freeze emergency protection.
        """
        if not isinstance(action, MoveStop):
            return
        if market_close is None:
            log.warning(
                "submit_action %s: нет цены рынка, граница стопа не проверена",
                action.trade_id,
            )
            return
        row = self._storage.connection.execute(
            "SELECT side FROM trades WHERE trade_id = ?", (action.trade_id,)
        ).fetchone()
        if row is None:
            return
        side, = row
        close = Decimal(str(market_close))
        stop = action.stop_price
        beyond_market = stop >= close if side == "BUY" else stop <= close
        if not beyond_market:
            return
        self._traces.record(
            calculation_trace(
                "management.stop-boundary",
                inputs={
                    "side": MeasuredValue(side, "side"),
                    "stop_price": MeasuredValue(stop, "price"),
                    "market_close": MeasuredValue(close, "price"),
                },
                result=MeasuredValue(False, "rejected"),
                reason=STOP_BOUNDARY_REASON,
                formula="long: stop < market_close; short: stop > market_close",
                links=TraceLinks(trade_id=action.trade_id),
                outcome=TraceOutcome.REJECTED,
            )
        )
        raise InvalidStopBoundaryError(
            f"stop {stop} beyond market {close} for {action.trade_id}"
        )

    def submit_action(
        self,
        action: TradeAction,
        *,
        assignment_id: str | None = None,
        trace=None,
        market_close: Decimal | float | None = None,
    ) -> bool:
        """Validate and durably queue one management action before broker delivery.

        ``market_close`` is the last known market price of the instrument. For a
        protective stop it must lie on the position side of the market; a stop
        already beyond the market would fill immediately at a worse price and
        amplify the loss it is meant to contain. The check runs before the
        step transaction so the rejection trace commits on its own and nothing
        is left half-written.
        """
        self._assert_stop_within_market(action, market_close)
        if isinstance(action, AddToTrade) and self.contract_lifecycle is not None:
            row = self._storage.connection.execute("SELECT instrument_id FROM trades WHERE trade_id=?", (action.trade_id,)).fetchone()
            if row and not self.contract_lifecycle.can_increase(row[0], self._clock.now()):
                return False
        if isinstance(action, AddToTrade) and not self._intraday_add_allowed(action):
            return False
        if isinstance(action, AddToTrade):
            row = self._storage.connection.execute(
                "SELECT instrument_id, assignment_id FROM trades WHERE trade_id=?", (action.trade_id,)).fetchone()
            blocked = self._entry_block(row[0] if row else "", row[1] if row else None)
            if blocked is not None:
                log.info("submit_action %s: добор отклонён — %s", action.trade_id, rejection_message(blocked))
                self._traces.record(self._contour_stop_trace("AddToTrade", TraceLinks(trade_id=action.trade_id),
                                                             reason=blocked))
                return False
        if isinstance(action, CloseTrade) and action.is_limit and action.reference_price is None:
            # Ориентир лимитного закрытия — его цена, а не закрытие бара (add-cluster-exits-profile).
            action = replace(action, reference_price=action.limit_price)
        elif isinstance(action, (CloseTrade, ReduceTrade)) and action.reference_price is None and market_close is not None:
            action = replace(action, reference_price=Decimal(str(market_close)))
        now = as_aware(self._clock.now()).isoformat()
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT assignment_id, phase, state_revision FROM trades WHERE trade_id = ?", (action.trade_id,)
            ).fetchone()
            if row is None:
                raise ValueError("unknown trade")
            owner, phase, revision = row
            if assignment_id is not None and assignment_id != owner:
                raise ValueError("action does not belong to assignment")
            if action.state_revision != revision:
                raise ValueError("stale-state-revision")
            self._validate_phase(action, TradePhase(phase))
            if connection.execute("SELECT 1 FROM outbox WHERE command_id = ?", (action.command_id,)).fetchone():
                return False
            reservation = None
            if isinstance(action, AddToTrade):
                if action.order_type == "market":
                    if market_close is None:
                        raise ValueError("new addition requires its own limit price")
                    action = replace(action, order_type="limit", limit_price=Decimal(str(market_close)))
                action, reservation = self._size_addition(connection, action)
            self._insert_action(connection, action, now)
            if reservation is not None:
                budget = self._budget_state(connection)
                self._reserve(connection, reservation, budget.limit, budget.base, now)
            if isinstance(action, MoveStop):
                connection.execute(
                    "UPDATE protection SET pending_stop=?, pending_command_id=?, updated_at=? WHERE trade_id=?",
                    (str(action.stop_price), action.command_id, now, action.trade_id),
                )
            if trace is not None:
                self._traces.record_in_transaction(connection, trace)
        return True

    def _entry_gap(self, event: ExecutionEvent) -> tuple[str, Decimal, Decimal, int] | None:
        """Adverse entry deviation in price units, or ``None`` when not applicable.

        Reads the confirmed average price of the position rather than the fill
        price of the event: an averaged add-to-trade must be judged as a whole,
        because a single cheap leg does not cancel an expensive one.
        """
        if event.trade_id is None or event.status is not ExecutionStatus.FILL:
            return None
        cursor = self._storage.connection.execute(
            "SELECT o.action_type, t.side, t.plan_json, t.state_revision, p.average_price "
            ", o.requested_price FROM orders o JOIN trades t ON t.trade_id = o.trade_id "
            "JOIN positions p ON p.trade_id = t.trade_id WHERE o.command_id = ?",
            (event.command_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return None
        record = dict(zip((column[0] for column in cursor.description), row, strict=True))
        if str(record["action_type"]).upper().split(":", 1)[0] not in {"OPEN", "ADD"}:
            return None
        if record["average_price"] is None:
            return None
        reference = Decimal(str(plan_reference_entry(record["plan_json"])))
        average = Decimal(str(record["average_price"]))
        side = str(record["side"]).upper()
        payload = self._storage.connection.execute(
            "SELECT payload_json FROM outbox WHERE command_id=?", (event.command_id,),
        ).fetchone()
        if payload and json.loads(payload[0]).get("order_type") == "limit":
            reference = Decimal(str(record["requested_price"]))
            average = event.price
        adverse = average - reference if side == "BUY" else reference - average
        if adverse <= 0:
            return None
        return side, reference, average, int(record["state_revision"])

    def _rebase_open_targets(self, event: ExecutionEvent) -> None:
        """Restate unfilled targets and the stop on the confirmed average price.

        The planned prices stay in ``plan_json``: they are what the trade was
        admitted on and what the journal replays. Only live facts move, and
        only for targets that have not traded yet, so a filled target keeps the
        price it actually executed at.
        """
        if event.trade_id is None:
            return
        cursor = self._storage.connection.execute(
            "SELECT o.action_type, t.plan_json, t.trade_id, t.side, p.average_price "
            "FROM orders o JOIN trades t ON t.trade_id = o.trade_id "
            "JOIN positions p ON p.trade_id = t.trade_id WHERE o.command_id = ?",
            (event.command_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return
        record = dict(zip((column[0] for column in cursor.description), row, strict=True))
        if str(record["action_type"]).upper().split(":", 1)[0] not in {"OPEN", "ADD"}:
            return
        if record["average_price"] is None:
            return
        recovered = self._storage.load_trade(event.trade_id, include_terminal=True)
        if recovered is None:
            return
        if event.status is ExecutionStatus.PARTIAL and recovered.plan.algorithm_version == "legacy-v1":
            return
        rebased = rebase_on_average(recovered.plan, Decimal(str(record["average_price"])))
        now = as_aware(self._clock.now()).isoformat()
        with self._storage.transaction() as connection:
            for target in rebased.targets:
                connection.execute(
                    "UPDATE targets SET price = ? WHERE trade_id = ? AND target_id = ? "
                    "AND filled_quantity = 0",
                    (str(target.price), event.trade_id, target.target_id),
                )
            connection.execute(
                "UPDATE protection SET confirmed_stop = ?, updated_at = ? WHERE trade_id = ?",
                (str(
                    max(rebased.stop_price, recovered.state.confirmed_stop) if rebased.side == "BUY"
                    else min(rebased.stop_price, recovered.state.confirmed_stop)
                ) if recovered.plan.algorithm_version == "economics-v2" and recovered.state.confirmed_stop is not None
                 else str(rebased.stop_price), now, event.trade_id),
            )
        log.info(
            "цели и стоп %s пересчитаны от средней %s", event.trade_id, record["average_price"],
        )

    def _enforce_entry_slippage_guard(self, event: ExecutionEvent) -> None:
        """Reject an entry filled beyond tolerance from the price of its signal.

        A gap against the position hurts twice: the stop distance planned from
        the signal is already spent by the fill, so the trade starts with more
        risk than was admitted and sized for. The deviation is measured on the
        confirmed average price, the rejection is recorded durably, and the
        position is queued to be closed at market instead of being held.
        """
        measured = self._entry_gap(event)
        if measured is None:
            return
        side, reference, average, revision = measured
        allowed = reference * self._slippage_tolerance
        deviation = (average - reference) if side == "BUY" else (reference - average)
        if deviation <= allowed:
            return
        log.warning(
            "вход %s вне допуска: цена %s против сигнальной %s (%s)",
            event.trade_id, average, reference, GAP_ENTRY_REASON,
        )
        self._traces.record(
            calculation_trace(
                "execution.slippage_guard",
                inputs={
                    "signal_price": MeasuredValue(reference, "price"),
                    "filled_price": MeasuredValue(average, "price"),
                    "side": MeasuredValue(side, "side"),
                    "tolerance": MeasuredValue(self._slippage_tolerance, "fraction"),
                },
                result=MeasuredValue(deviation, "price"),
                outcome=TraceOutcome.REJECTED,
                reason=GAP_ENTRY_REASON,
                formula="|filled - signal| / signal, неблагоприятное направление",
                links=TraceLinks(trade_id=event.trade_id),
            )
        )
        self.submit_action(
            CloseTrade(
                command_id=f"{event.trade_id}:{GAP_ENTRY_REASON}:{event.command_id}",
                trade_id=event.trade_id,
                state_revision=revision,
                reason=GAP_ENTRY_REASON,
            )
        )
        now = as_aware(self._clock.now()).isoformat()
        with self._storage.transaction() as connection:
            connection.execute(
                "UPDATE trades SET phase = 'REJECTED', state_revision = state_revision + 1, updated_at = ? "
                "WHERE trade_id = ? AND phase NOT IN ('CLOSED', 'CANCELLED', 'REJECTED', 'ERROR')",
                (now, event.trade_id),
            )

    def dispatch(self, now: datetime, *, limit: int = 100) -> tuple[ExecutionEvent, ...]:
        """Deliver persisted outbox commands and immediately consume their outcomes."""
        if self._storage.outbox_guard_configured:
            return self._dispatch_guarded(now, limit=limit)
        events: list[ExecutionEvent] = []
        for command in self._storage.claim_outbox(limit):
            action = _action_from_payload(command.payload)
            event = self._broker.submit(action, now)
            self._storage.mark_outbox_sent(command.command_id, sent_at=now)
            self.consume(event)
            events.append(event)
        return tuple(events)

    def configure_dispatch_eligibility(self, evidence_for, guard_factory) -> None:
        """Один обязательный порт; прямой dispatch и прямой claim не обходят его."""
        if self._storage.outbox_guard_configured:
            raise ValueError("Обязательный outbox guard уже установлен")
        if not callable(evidence_for) or not callable(guard_factory):
            raise ValueError("Dispatch eligibility требует инспектор и data guard")
        self._dispatch_evidence_for = evidence_for
        self._dispatch_now = None
        self.dispatch_block_reasons = {}
        self._dispatch_reconciliations = set()

        @contextmanager
        def guarded():
            with guard_factory():
                yield self._dispatch_eligible
        self._storage.configure_outbox_guard(guarded)

    def _dispatch_guarded(self, now, *, limit):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
            raise ValueError("limit must be positive")
        # Как старый batch, не отправлять новые команды, созданные consume
        # в этом же вызове (например, slippage guard после входа).
        boundary = self._storage.outbox_dispatch_boundary()
        events = []
        self._dispatch_now = as_aware(now)
        try:
            for _ in range(limit):
                with self._storage.outbox_delivery_guard():
                    commands = self._storage.claim_outbox(1, through_rowid=boundary)
                    if not commands:
                        break
                    command = commands[0]
                    if command.command_id in self._dispatch_reconciliations:
                        event = None  # Подтверждённая доставка: не новый broker.submit.
                    else:
                        event = self._broker.submit(_action_from_payload(command.payload), now)
                # Guard только до локальной доставки. Observer/Telegram и
                # reducer не держат market lock и не фильтруются по hold.
                self._storage.mark_outbox_sent(command.command_id, sent_at=now)
                self._enqueued_at.pop(command.command_id, None)
                if event is not None:
                    self.consume(event)
                    events.append(event)
        finally:
            self._dispatch_now = None
        return tuple(events)

    def _dispatch_eligible(self, connection, command):
        def deny(reason):
            self.dispatch_block_reasons[command.command_id] = reason
            return False

        self._dispatch_reconciliations.discard(command.command_id)
        try:
            action = _action_from_payload(command.payload)
        except (TypeError, ValueError, KeyError):
            return deny("invalid-command")
        if action.command_id != command.command_id or action.trade_id != command.trade_id:
            return deny("command-identity-mismatch")
        outbox = connection.execute("SELECT status FROM outbox WHERE command_id=?", (command.command_id,)).fetchone()
        if outbox is not None and outbox[0] == UNDELIVERED:
            return deny("undelivered-cancelled")
        record = connection.execute(
            "SELECT t.instrument_id,t.phase,t.state_revision,t.plan_json,p.quantity,o.status "
            "FROM trades t JOIN positions p USING(trade_id) JOIN orders o USING(trade_id) "
            "WHERE t.trade_id=? AND o.command_id=?", (action.trade_id, action.command_id),
        ).fetchone()
        if record is None:
            return deny("unknown-trade-or-order")
        instrument, phase, revision, plan_json, quantity, status = record
        if connection.execute("SELECT 1 FROM events WHERE command_id=? AND trade_id=? LIMIT 1",
                              (action.command_id, action.trade_id)).fetchone():
            self._dispatch_reconciliations.add(action.command_id)
            self.dispatch_block_reasons.pop(action.command_id, None)
            return True
        if status != "PENDING":
            return deny("order-state-unconfirmed")
        protected = self._confirmed_guard_close(connection, action, phase, revision, quantity)
        if (action.state_revision != revision and not protected
                and not self._revised_only_by_own_stop_moves(connection, action, revision)):
            return deny("stale-state-revision")
        if isinstance(action, OpenTrade):
            phase_valid = phase == TradePhase.ENTRY_PENDING and quantity == 0
        elif protected:
            phase_valid = True  # Existing guard ставит REJECTED после enqueue.
        else:
            try:
                self._validate_phase(action, TradePhase(phase))
                phase_valid = True
            except ValueError:
                phase_valid = False
        if not phase_valid:
            return deny("stale-trade-phase")
        if isinstance(action, (CloseTrade, ReduceTrade, MoveStop)) and quantity <= 0:
            return deny("trade-not-open")
        if isinstance(action, ReduceTrade) and action.quantity > quantity:
            return deny("quantity-exceeds-trade-remainder")
        evidence = self._dispatch_evidence_for(instrument, action, replace(command, created_at=self.enqueued_at(command)))
        if not isinstance(evidence, DispatchDataEvidence):
            return deny("data-evidence-unconfirmed")
        if protected:
            self.dispatch_block_reasons.pop(action.command_id, None)
            return True
        if not evidence.execution_ready:
            return deny("execution-prefix-unconfirmed")
        now = self._dispatch_now or as_aware(self._clock.now())
        if isinstance(action, CancelEntry) and action.reason == "entry-timeout":
            ack = connection.execute("SELECT updated_at FROM orders WHERE trade_id=? AND action_type='OPEN' "
                                     "AND status='ACK' ORDER BY updated_at DESC LIMIT 1", (action.trade_id,)).fetchone()
            if ack is None:
                return deny("entry-ack-unconfirmed")
            if not _entry_overdue(json.loads(plan_json), datetime.fromisoformat(ack[0]), now):
                return deny("entry-timeout-not-due")
            self.dispatch_block_reasons.pop(action.command_id, None)
            return True
        if not evidence.work_ready:
            return deny("work-input-unconfirmed")
        if evidence.intent_current is not True and not self._stop_demands(connection, action, instrument):
            return deny("freshness-unconfirmed" if evidence.intent_current is None else "stale-intent")
        self.dispatch_block_reasons.pop(action.command_id, None)
        return True

    def _stop_demands(self, connection, action, instrument) -> bool:
        """Команду остановки делает актуальной действующий режим владельца, а не момент постановки.

        Остановку применяет граница тика раньше начала шага, и каждый тик повторяет её:
        по шагу такая команда всегда «создана раньше» (fix-stop-command-freshness).
        """
        if action.reason == CONTOUR_STOP:
            mode = self._contour_stop
        elif action.reason == INSTRUMENT_REMOVE:
            mode = self._instrument_stops.get(instrument)
        elif action.reason == BINDING_REMOVE:
            row = connection.execute("SELECT assignment_id FROM trades WHERE trade_id=?", (action.trade_id,)).fetchone()
            mode = self._assignment_stops.get(row[0]) if row else None
        else:
            return False
        if isinstance(action, CloseTrade):
            return mode == CONTOUR_CLOSE_ALL
        return isinstance(action, CancelEntry) and mode is not None

    @staticmethod
    def _revised_only_by_own_stop_moves(connection, action, revision) -> bool:
        """Ревизию выхода сменили только подтверждённые переносы стопа с той же ревизией (fix-exit-after-stop-confirm).

        Профиль на одном баре ставит перенос стопа и выход с одной ревизией. Брокер контура подтверждает
        стоп сразу при доставке, ``_confirm_stop`` повышает ревизию, и выход за ним иначе навсегда устаревает.
        Перенос стопа не меняет остаток и фазу, на которых основан выход. Любое другое изменение — исполнение,
        смена фазы, перенос стопа другого решения — даёт лишнее повышение, и выход остаётся устаревшим.
        """
        if not isinstance(action, (CloseTrade, ReduceTrade)) or revision <= action.state_revision:
            return False
        rows = connection.execute(
            "SELECT e.payload_json, b.payload_json FROM events e JOIN orders o ON o.command_id=e.command_id "
            "JOIN outbox b ON b.command_id=e.command_id "
            "WHERE e.trade_id=? AND o.action_type='MOVESTOP' AND e.event_type='ACK'", (action.trade_id,),
        ).fetchall()
        confirmed = sum(1 for event, command in rows
                        if "confirmed_stop" in json.loads(event)
                        and json.loads(command).get("state_revision") == action.state_revision)
        return confirmed == revision - action.state_revision

    def _confirmed_guard_close(self, connection, action, phase, revision, quantity):
        """Proof существующего guard, не whitelist по строке reason."""
        if not self._proven_gap_guard_close(connection, action, phase, revision, quantity):
            return False
        # Поддерживаемый runtime — свечной JournalBroker. Другой executor с
        # неизвестными немедленными эффектами не объявляется безопасным.
        from src.broker.journal_broker import JournalBroker
        if not isinstance(self._broker, JournalBroker):
            return False
        state = self._broker.trade_state(action.trade_id)
        if state is None:
            return False
        if state.revision == action.state_revision:
            return True
        return state.revision == action.state_revision + 1 and self._broker.has_recovery_guard_close(action)

    @staticmethod
    def _proven_gap_guard_close(connection, action, phase, revision, quantity):
        if not isinstance(action, CloseTrade) or action.reason != GAP_ENTRY_REASON or quantity <= 0:
            return False
        if phase != TradePhase.REJECTED or revision != action.state_revision + 1:
            return False
        prefix = f"{action.trade_id}:{GAP_ENTRY_REASON}:"
        if not action.command_id.startswith(prefix):
            return False
        original = action.command_id[len(prefix):]
        filled = connection.execute("SELECT 1 FROM fills f JOIN orders o USING(order_id) "
            "WHERE f.trade_id=? AND o.command_id=? AND o.action_type IN ('OPEN','ADD') AND f.quantity>0 LIMIT 1",
            (action.trade_id, original)).fetchone()
        traced = connection.execute("SELECT 1 FROM calculations WHERE trade_id=? "
            "AND algorithm='execution.slippage_guard' AND reason=? AND outcome='REJECTED' LIMIT 1",
            (action.trade_id, GAP_ENTRY_REASON)).fetchone()
        if not filled or not traced:
            return False
        return True

    def consume(self, event: ExecutionEvent | FeeAdjustment) -> bool:
        """Reduce one broker event, then schedule post-fill risk/protection checks."""
        if isinstance(event, FeeAdjustment):
            return self._reducer.apply_fee_adjustment(event)
        previous_protection = self._storage.connection.execute(
            "SELECT s.confirmed_stop,p.quantity FROM protection s JOIN positions p USING(trade_id) WHERE s.trade_id=?",
            (event.trade_id,)).fetchone()
        if event.fee is None:
            row = self._storage.connection.execute("SELECT plan_json FROM trades WHERE trade_id=?", (event.trade_id,)).fetchone()
            snapshot = json.loads(row[0]).get("cost_snapshot") if row else None
            event = resolve_execution_fee(event, None if snapshot is None else Decimal(str(snapshot["commission"])))
        try:
            applied = self._reducer.apply(event)
        except ValueError as exc:
            # Брокер на счёте (песочница) сообщает факт, который журнал не принял: брокер помечает его
            # отвергнутым и откатывает своё представление, расхождение показывает сверка (add-tinvest-orders).
            refuse = getattr(self._broker, "refuse_execution", None)
            if not callable(refuse) or event.status not in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL}:
                raise
            refuse(event, str(exc))
            return False
        if not applied:
            return False
        stop_confirmed = event.status is ExecutionStatus.ACK and self._confirm_stop(event)
        if event.status in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL}:
            self._enforce_entry_slippage_guard(event)
            self._rebase_open_targets(event)
            actual_stop = self._storage.connection.execute("SELECT confirmed_stop FROM protection WHERE trade_id=?",
                                                         (event.trade_id,)).fetchone()
            if actual_stop and actual_stop[0] is not None and previous_protection and (
                    previous_protection[1] == 0 or previous_protection[0] != actual_stop[0]):
                with self._storage.transaction() as connection:
                    payload = json.loads(connection.execute("SELECT payload_json FROM events WHERE event_id=?",
                                                            (event.execution_id,)).fetchone()[0])
                    payload["confirmed_stop"] = {"old": previous_protection[0] if previous_protection[1] else None,
                                                 "new": actual_stop[0], "effective_at": event.timestamp.isoformat()}
                    connection.execute("UPDATE events SET payload_json=? WHERE event_id=?",
                                       (json.dumps(payload, sort_keys=True), event.execution_id))
            self._record_portfolio_budget(event_id=event.execution_id)
        if event.status in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL} and self._post_fill_check:
            for action in self._post_fill_check(event):
                self.submit_action(action)
        if stop_confirmed or event.status in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL, ExecutionStatus.CANCEL, ExecutionStatus.REJECT}:
            self._notify_execution(event)
        return True

    def configure_visual_context(self, instruments):
        """Runtime metadata, independent of the notification channel."""
        self._visual_instruments.update({instrument_key(i): i for i in instruments})

    def configure_management_inputs(self, inputs) -> None:
        """Крючок внешних данных кадра сопровождения (add-cluster-exits-profile): ``enrich_frame`` кластерных баров."""
        self._management_inputs = inputs

    def management_needs(self, instrument_id: str, timeframe: str) -> frozenset[str]:
        """Потребности профилей открытых сделок пары (инструмент, ТФ плана) — для ожидания данных живым циклом."""
        needs: set[str] = set()
        for trade in self.management_obligations(instrument_id):
            if trade.plan.timeframe != timeframe or trade.state.phase not in _MANAGEABLE or trade.state.quantity <= 0:
                continue
            profile_cls = PROFILE_CLASSES.get(trade.plan.profile.kind)
            needs.update(getattr(profile_cls, "NEEDS", ()) or ())
        return frozenset(needs)

    def _profile_inputs(self, profile_cls, plan, instrument, timeframe, frame, now) -> Mapping[str, object]:
        """Входы ``market`` профиля из кадра сопровождения (``market_inputs``); у профиля без них — пусто."""
        inputs = getattr(profile_cls, "market_inputs", None)
        if not callable(inputs):
            return {}
        return inputs(self._management_frame(profile_cls, instrument, timeframe, frame, now),
                      dict(plan.profile.parameters))

    def _management_frame(self, profile_cls, instrument, timeframe, frame, now):
        """Кадр сопровождения с внешними данными профиля; без крючка или потребности — как есть."""
        inputs = self._management_inputs
        if inputs is None or "cluster_bars" not in getattr(profile_cls, "NEEDS", ()) or frame is None:
            return frame
        try:
            return inputs.enrich_frame(instrument, timeframe, frame, now)
        except Exception as exc:  # noqa: BLE001 — сбой данных не ломает сопровождение: бары считаются missing
            log.warning("Кадр сопровождения %s %s не дополнен: %s", instrument_key(instrument), timeframe,
                        type(exc).__name__)
            return frame

    def configure_minute_source(self, source) -> None:
        """Минутки из уже имеющихся данных для незакрытой свечи графика исполнения (fix-trade-close-accuracy)."""
        self._minute_source = source

    def _with_forming_candle(self, instrument, timeframe, market, as_of):
        """Свеча, в которую попало исполнение после закрытия последней свечи окна; сбой — окно как есть."""
        source, meta = self._minute_source, self._visual_instruments.get(instrument)
        if source is None or meta is None or not market.get("candles"):
            return market
        last = utc(market["candles"][-1]["time"])
        since = CandleScheduler(timeframe).bar_close(last)
        if since >= utc(as_of):
            return market
        try:
            return with_forming_candle(market, timeframe, source(meta, since, utc(as_of)), as_of)
        except Exception as exc:  # noqa: BLE001 — график не должен мешать уведомлению
            log.warning("График: незакрытая свеча не собрана (%s)", type(exc).__name__)
            return market

    def remember_market(self, instrument, timeframe, frame, as_of, breaks=None):
        self._visual_instruments[instrument_key(instrument)] = instrument
        self._visual_markets[instrument_key(instrument), timeframe] = market_snapshot(frame, timeframe, as_of, breaks)

    def _notify_execution(self, event):
        if self._execution_observer is None:
            return
        if event.status is ExecutionStatus.CANCEL and event.reason == UNDELIVERED_REASON:
            return  # брокер заявку не получал: пользователю уведомление не нужно
        if event.status is ExecutionStatus.CANCEL and event.reason == LIMIT_EXIT_TRADE_CLOSED:
            return  # лимит закрытия снят вслед за закрытием сделки: о закрытии уже сообщено
        row = self._storage.connection.execute(
            "SELECT o.action_type,t.instrument_id,t.side,p.quantity,p.realized_pnl,p.fees,t.price_step,t.step_cost,o.quantity,b.payload_json "
            "FROM orders o JOIN trades t ON t.trade_id=o.trade_id JOIN positions p ON p.trade_id=t.trade_id "
            "JOIN outbox b ON b.command_id=o.command_id "
            "WHERE o.command_id=?", (event.command_id,)).fetchone()
        if row is None:
            return
        action, instrument, side, quantity, gross, fees, step, cost, selected, payload = row
        details = {"action_type": action, "instrument_id": instrument, "side": side, "quantity_remaining": quantity,
                   "gross_pnl": Decimal(gross), "fees_total": Decimal(fees), "net_pnl": Decimal(gross)-Decimal(fees),
                   "pnl_units": "RUB" if step is not None and cost is not None else "RAW",
                   "fees_known": self._storage.connection.execute("SELECT 1 FROM fills WHERE trade_id=? AND fee_source='unknown' LIMIT 1", (event.trade_id,)).fetchone() is None}
        if action == "ADD":
            metadata = json.loads(payload)
            details.update(selected_quantity=selected, requested_quantity=metadata.get("requested_quantity"),
                            limiting_constraint=metadata.get("limiting_constraint"))
        try:
            # A separate read transaction cannot write or change trade state.
            connection = self._storage.connection
            connection.execute("BEGIN")
            try:
                plan_row = connection.execute("SELECT plan_json FROM trades WHERE trade_id=?", (event.trade_id,)).fetchone()
                saved_plan = json.loads(plan_row[0])
                timeframe = saved_plan.get("timeframe", "")
                if action.startswith("TARGET:"):
                    target_id = action.partition(":")[2]
                    details["target_number"] = next(
                        (index for index, target in enumerate(saved_plan.get("targets", ()), 1)
                         if target.get("target_id") == target_id), None)
                market = self._visual_markets.get((instrument, timeframe))
                if market is not None:
                    grid = CandleScheduler(timeframe)
                    market = dict(market, candles=tuple(c for c in market["candles"]
                                                       if utc(grid.bar_close(utc(c["time"]))) <= utc(event.timestamp)))
                    market = self._with_forming_candle(instrument, timeframe, market, event.timestamp)
                contract_for = getattr(self._broker, "contract_for", None)
                meta = contract_for(instrument) if callable(contract_for) else None
                details["visual"] = lifecycle_snapshot(connection, event,
                    instrument=self._visual_instruments.get(instrument), meta=meta, market=market)
            finally:
                connection.rollback()
            self._execution_observer(event, details)
        except Exception as exc:
            log.warning("Не удалось доставить подтверждённое исполнение: %s", exc)

    def actions_for_signal(
        self,
        assignment,
        decision,
        instrument,
        frame,
        context=None,
        *,
        timeframe: str | None = None,
    ) -> SignalAdmission:
        """Admit one raw strategy event: manage an owned trade or plan a new entry.

        Returns admitted actions plus the reasons why a tradable signal was not
        admitted. HOLD yields an empty admission without reasons (no signal).

        BUY/SELL записывают трассу сигнала стратегии до допуска и итог допуска
        ``signal.admission`` после (add-decision-trace-api); HOLD трасс не пишет.
        """
        if decision.signal_type is SignalType.HOLD:
            if getattr(decision, "skip", None) is not None:
                # Пропуск без внешних данных (cluster_bar_missing): только трасса, без плана и заявок.
                self._record_signal_trace(assignment, decision)
            return SignalAdmission()
        self._record_signal_trace(assignment, decision)
        admission = self._admit_signal(assignment, decision, instrument, frame, context, timeframe=timeframe)
        self._record_admission(assignment, decision, admission, timeframe or assignment.timeframe)
        return admission

    def _record_signal_trace(self, assignment, decision) -> None:
        """Трасса ``strategy.<имя>.signal`` из доказательства стратегии; сбой записи допуск не останавливает."""
        from src.strategies.evidence import signal_trace

        try:
            trace = signal_trace(decision, assignment_id=assignment.id, signal_id=decision.event_id)
            if trace is not None:
                self._traces.record(trace)
        except Exception as exc:  # трасса — аудит, а не решение
            log.warning("Трасса сигнала %s не записана: %s", assignment.id, type(exc).__name__)

    def _record_admission(self, assignment, decision, admission: SignalAdmission, timeframe: str | None) -> None:
        """Итог допуска ``signal.admission``: судьба есть у любого сигнала, включая отказы без своей трассы."""
        codes = [reason.code for reason in admission.rejections]
        trade_id = admission.plan.trade_id if admission.plan is not None else None
        reason = codes[0] if codes else "admitted"
        if not codes and admission.plan is None:
            owned = next((action.trade_id for action in admission.actions), None)
            trade_id = owned or self._owned_trade_id(assignment.id)
            reason = "in-position"
        try:
            self._traces.record(calculation_trace(
                "signal.admission",
                inputs={"signal": MeasuredValue(decision.signal_type.value, "signal"),
                        "timeframe": MeasuredValue(timeframe, "timeframe"),
                        "rejections": MeasuredValue(codes, "codes"),
                        "planned": MeasuredValue(admission.plan is not None, "flag")},
                result=MeasuredValue(not codes, "admitted"),
                reason=reason,
                formula="first refusal stops admission; no refusal -> plan and entry order or management of the own trade",
                links=TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id, trade_id=trade_id),
                outcome=TraceOutcome.REJECTED if codes else TraceOutcome.ACCEPTED,
            ))
        except Exception as exc:  # итог пересказывает уже принятое решение
            log.warning("Итог допуска сигнала %s не записан: %s", assignment.id, type(exc).__name__)

    def _owned_trade_id(self, assignment_id: str) -> str | None:
        row = self._storage.connection.execute(
            "SELECT trade_id FROM trades WHERE assignment_id=? AND phase NOT IN ('CLOSED','CANCELLED','REJECTED','ERROR') "
            "ORDER BY created_at DESC LIMIT 1", (assignment_id,)).fetchone()
        return None if row is None else str(row[0])

    def _admit_signal(self, assignment, decision, instrument, frame, context=None, *,
                      timeframe: str | None = None) -> SignalAdmission:
        """Допуск сигнала BUY/SELL: сделка привязки, контракт, сессия, занятость, затем план входа."""
        timeframe = timeframe or assignment.timeframe
        self._session_instruments[instrument_key(instrument)] = instrument
        strategy = getattr(assignment, "strategy", None)
        if strategy:
            self._assignment_strategies[assignment.id] = str(strategy)
        if self.contract_lifecycle is not None and not self.contract_lifecycle.can_increase(instrument_key(instrument), self._clock.now()):
            return SignalAdmission(rejections=(rejection_reason("contract-expiring", message="Вход запрещён: контрактный переход не завершён"),))
        contract = getattr(self._broker, "contract_for", None)
        meta = contract(instrument_key(instrument)) if callable(contract) else None
        if meta is None:
            log.debug("actions_for_signal %s: нет метаданных контракта", instrument.ticker)
            return SignalAdmission(
                rejections=(rejection_reason("no-contract-metadata"),),
            )
        if self._contract_expiring(instrument, meta, self._clock.now()):
            log.info("actions_for_signal %s: вход отклонён — близкая экспирация", instrument.ticker)
            return SignalAdmission(
                rejections=(rejection_reason("contract-expiring"),),
            )
        try:
            self.expire_pending_entries()
        except Exception as exc:  # сверка не должна ломать допуск сигнала
            log.warning("Не удалось сверить сроки ожидающих входов: %s", exc)
        try:
            recovered = self.restore()
            owned = self._owned_trade(recovered, assignment.id)
            if owned is not None:
                actions = self._manage_owned(owned, assignment, decision, instrument, frame, context, meta, timeframe)
                return SignalAdmission(actions=actions)
            blocked = self._entry_block(instrument_key(instrument), assignment.id)
            if blocked is not None:
                log.info("actions_for_signal %s: вход отклонён — %s", instrument.ticker, rejection_message(blocked))
                self._traces.record(self._contour_stop_trace(
                    None, TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id), reason=blocked))
                return SignalAdmission(rejections=(rejection_reason(blocked),))
            session_rejection = self._intraday_entry_rejection(instrument, assignment, decision, timeframe)
            if session_rejection is not None:
                return SignalAdmission(rejections=(session_rejection,))
            busy_rejection = self._instrument_busy_rejection(assignment, decision, instrument)
            if busy_rejection is not None:
                return SignalAdmission(rejections=(busy_rejection,))
            return self._plan_entry(assignment, decision, instrument, frame, context, meta, timeframe)
        except sqlite3.IntegrityError as exc:
            log.warning("actions_for_signal %s: %s", instrument.ticker, exc, exc_info=True)
            return SignalAdmission(
                rejections=(rejection_reason(
                    "admission-error",
                    message="Ошибка при допуске сигнала: Ошибка на уровне БД: нарушение целостности данных",
                ),),
            )
        except ReservationRejected as rejected:
            log.info("actions_for_signal %s: резервирование отклонено — %s", instrument.ticker, rejected.code)
            return SignalAdmission(
                rejections=(rejection_reason(rejected.code),),
            )
        except RiskStateUnknown as exc:
            log.warning("неизвестен риск портфеля: %s", exc)
            self._traces.record(calculation_trace(
                "portfolio.admission", inputs={"unknown_reason": MeasuredValue(str(exc), "reason")},
                result=MeasuredValue(False, "allowed"), reason="risk-state-unknown",
                formula="all open exposure and account factors must be known",
                links=TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id),
                outcome=TraceOutcome.REJECTED, algorithm_version="economics-v2",
            ))
            return SignalAdmission(rejections=(rejection_reason("risk-state-unknown"),))
        except Exception as exc:
            log.warning("actions_for_signal %s: %s", instrument.ticker, exc, exc_info=True)
            return SignalAdmission(
                rejections=(rejection_reason(
                    "admission-error",
                    message=f"Ошибка при допуске сигнала: {rejection_message(str(exc))}",
                ),),
            )

    def manage(
        self,
        instrument,
        assignments,
        frame,
        context=None,
        *,
        timeframe: str | None = None,
        now: datetime | None = None,
    ) -> tuple[TradeAction, ...]:
        """Protect each live trade of the instrument from the provided frame.

        Профиль сопровождения считается только для сделок, чей таймфрейм плана
        совпадает с ``timeframe`` кадра: бар другого таймфрейма не двигает стоп,
        не даёт сигнальных выходов и не меняет состояние профиля. Действия, не
        связанные с баром (экспирация, переход контракта, таймаут входа),
        выполняются на любом вызове.
        """
        now = now or as_aware(self._clock.now())
        self._session_instruments[instrument_key(instrument)] = instrument
        if self.contract_lifecycle is not None and self.contract_lifecycle.retiring(instrument_key(instrument), now):
            return self.drain_contract(instrument_key(instrument))
        contract = getattr(self._broker, "contract_for", None)
        meta = contract(instrument_key(instrument)) if callable(contract) else None
        if meta is None:
            return ()
        automatic_contract = self.contract_lifecycle is not None and self.contract_lifecycle.contains(instrument_key(instrument))
        if not automatic_contract and self._contract_expiring(instrument, meta, now.replace(tzinfo=None)):
            return self._close_expiring(instrument_key(instrument))
        results: list[TradeAction] = []
        results.extend(self._cancel_stale_entries(instrument_key(instrument), now))
        results.extend(self._guard_sessions(instrument, frame, timeframe, now))
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != instrument_key(instrument) or state.phase not in _MANAGEABLE or state.quantity <= 0:
                continue
            if self._open_order(plan.trade_id, "CLOSE", reason=session_guard.SESSION_END):
                continue
            profile_cls = PROFILE_CLASSES.get(plan.profile.kind)
            if profile_cls is None:
                continue
            if not _known_timeframe(plan.timeframe):
                self._report_unknown_timeframe(plan)
                continue
            if plan.timeframe != timeframe:
                continue
            market = build_management_market(
                contract=meta,
                frame=frame,
                context=context,
                profile_parameters=dict(plan.profile.parameters),
                signal=False,
                commission=self._commission,
                commission_pct=self._commission_percent(instrument)[0],
                slippage=self._slippage,
            )
            self._enrich_owned_market(recovered, market)
            try:
                market.update(self._profile_inputs(profile_cls, plan, instrument, timeframe, frame, now))
                profile = profile_cls()
                result, management_trace = profile.manage_with_trace(ManagementContext(plan, state, market))
            except Exception as exc:
                log.warning("manage %s: %s", plan.trade_id, exc)
                continue
            self._save_profile_result(recovered, result, management_trace)
            for action in result.actions:
                if isinstance(action, AddToTrade):
                    continue
                try:
                    if self.submit_action(
                        action,
                        assignment_id=plan.assignment_id,
                        trace=management_trace,
                        market_close=market.get("close"),
                    ):
                        results.append(action)
                except (ValueError, TradeManagementException) as exc:
                    log.debug("manage %s пропустил %s: %s", plan.trade_id, type(action).__name__, exc)
        return tuple(results)

    def _report_unknown_timeframe(self, plan: TradePlan) -> None:
        """Сделка без распознанного таймфрейма плана не сопровождается по барам.

        Действующая защита остаётся у брокера; причина видна в аудите и логе
        один раз на сделку за запуск, а не на каждом баре.
        """
        if plan.trade_id in self._unknown_timeframe_reported:
            return
        self._unknown_timeframe_reported.add(plan.trade_id)
        log.warning("manage %s: таймфрейм плана %r неизвестен — сопровождение по барам не выполняется, "
                    "действует текущий стоп", plan.trade_id, plan.timeframe)
        self._traces.record(calculation_trace(
            "management.timeframe",
            inputs={"plan_timeframe": MeasuredValue(plan.timeframe or None, "timeframe")},
            result=MeasuredValue([], "actions"),
            reason="management-timeframe-unknown",
            formula="known plan timeframe -> management on its closed bars",
            links=TraceLinks(assignment_id=plan.assignment_id, trade_id=plan.trade_id, signal_id=plan.signal_id),
            outcome=TraceOutcome.REJECTED,
        ))

    def _enrich_owned_market(self, recovered, market):
        """Supply durable factors and causality to versioned profile management."""
        step, cost = self._storage.connection.execute("SELECT price_step,step_cost FROM trades WHERE trade_id=?",
                                                     (recovered.plan.trade_id,)).fetchone()
        if recovered.plan.algorithm_version == "economics-v2":
            market["price_step"] = None if step is None else Decimal(step)
            market["step_cost"] = None if cost is None else Decimal(cost)
        else:
            economics = recovered.plan.economics
            market["legacy_costs_known"] = economics is not None
            # Legacy BE keeps its old per-contract input and formula, but a
            # changed config must not supply an invented historical policy.
            market["entry_cost"] = economics.costs_amount/economics.quantity if economics is not None else None
            market["exit_cost"] = Decimal(0)
            market["slippage_cost"] = Decimal(0)
        market["pending_increase"] = self._storage.connection.execute(
            "SELECT 1 FROM orders WHERE trade_id=? AND action_type IN ('OPEN','ADD') AND status IN ('PENDING','ACK','PARTIAL')",
            (recovered.plan.trade_id,)).fetchone() is not None
        fills = self._storage.connection.execute(
            "SELECT f.price,f.executed_at FROM fills f JOIN orders o ON o.order_id=f.order_id "
            "WHERE f.trade_id=? AND o.action_type IN ('OPEN','ADD') ORDER BY f.executed_at,f.rowid",
            (recovered.plan.trade_id,)).fetchall()
        if fills:
            market["last_entry_price"] = Decimal(fills[-1][0])
            bar_time = market.get("created_at")
            first_time = as_aware(datetime.fromisoformat(fills[0][1]))
            market["holding_bar_eligible"] = bool(bar_time and (
                as_aware(bar_time) > first_time or
                as_aware(bar_time) == first_time and market.get("open") == Decimal(fills[0][0])))

    def _save_profile_result(self, recovered, result, trace):
        with self._storage.transaction() as connection:
            if trace is not None:
                self._traces.record_in_transaction(connection, trace)
            if result.state:
                current = connection.execute("SELECT profile_state_json FROM trades WHERE trade_id=?", (recovered.plan.trade_id,)).fetchone()
                values = {**json.loads(current[0]), **result.state}
                connection.execute("UPDATE trades SET profile_state_json=? WHERE trade_id=?",
                                   (json.dumps(_json_value(values), sort_keys=True), recovered.plan.trade_id))

    def _close_expiring(self, ticker: str) -> tuple[TradeAction, ...]:
        """Принудительная защита сделок по контракту с близкой экспирацией.

        Незаполненные входы отменяются, живые позиции закрываются. Профильные
        расчёты для этого инструмента пропускаются. Повторные тики после
        подтверждения брокера отфильтровываются переходами фаз (``CANCELLED``,
        остаток ``0``).
        """
        submitted: list[TradeAction] = []
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != ticker or state.phase is not TradePhase.ENTRY_PENDING:
                continue
            log.info("manage %s: отмена незаполненного входа %s (близкая экспирация)", ticker, plan.trade_id)
            action = CancelEntry(
                command_id=uuid4().hex,
                trade_id=plan.trade_id,
                state_revision=state.state_revision,
                reason="contract-expiring",
            )
            if self.submit_action(action, assignment_id=plan.assignment_id):
                submitted.append(action)
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != ticker or state.phase not in _MANAGEABLE or state.quantity <= 0:
                continue
            log.info("manage %s: принудительное закрытие %s (близкая экспирация)", ticker, plan.trade_id)
            action = CloseTrade(
                command_id=uuid4().hex,
                trade_id=plan.trade_id,
                state_revision=state.state_revision,
                reason="contract-expiring",
            )
            if self.submit_action(action, assignment_id=plan.assignment_id):
                submitted.append(action)
        return tuple(submitted)

    def _session_guard_active(self) -> bool:
        return self._intraday is not None and self._intraday.enabled and self._session_calendar is not None

    def session_guard_needed(self, timeframes) -> bool:
        """Есть ли у инструмента незавершённые внутридневные сделки (по таймфреймам их планов)."""
        return self._session_guard_active() and any(self._intraday.is_intraday(tf) for tf in timeframes)

    def _contract_expiring(self, instrument, meta, now: datetime) -> bool:
        """Рубеж близкой экспирации по расписанию инструмента; без расписания — календарный."""
        calendar = self._calendar_for(instrument, now) if self._session_calendar is not None else None
        return _expires_within(meta, now, self._contract_expiry_block_days, calendar,
                               self._contract_expiry_close_before_end)

    def _calendar_for(self, instrument, now: datetime):
        """Сохранённое расписание режима торгов инструмента; сбой провайдера — как неизвестное."""
        if instrument is None:
            return None
        try:
            return self._session_calendar(instrument, now)
        except Exception as exc:  # расписание не должно ломать допуск и защиту
            log.warning("Расписание сессий %s недоступно: %s", instrument_key(instrument), type(exc).__name__)
            return None

    def _session_trace(self, *, code: str, action: str | None, timeframe: str | None, now: datetime,
                       schedule, block, links: TraceLinks, outcome: TraceOutcome,
                       extra: Mapping[str, MeasuredValue] | None = None):
        settings = self._intraday
        inputs = {
            "plan_timeframe": MeasuredValue(timeframe or None, "timeframe"),
            "max_timeframe": MeasuredValue(settings.max_timeframe, "timeframe"),
            "market_time": MeasuredValue(session_guard.naive_utc(now).isoformat(), "utc"),
            "trading_date": MeasuredValue(schedule.trading_date.isoformat(), "date"),
            "schedule_version": MeasuredValue(schedule.version, "schedule-day-version"),
            "schedule_provenance": MeasuredValue(schedule.provenance, "schedule-provenance"),
            "schedule_rules_version": MeasuredValue(schedule.rules_version, "schedule-rules-version"),
            "entry_sessions": MeasuredValue(list(settings.entry_sessions), "sessions"),
            "blocks": MeasuredValue([[b.start.isoformat(), b.end.isoformat()] for b in schedule.blocks], "utc-intervals"),
            "entry_cutoff": MeasuredValue(block.entry_cutoff(settings).isoformat() if block else None, "utc"),
            "flatten_at": MeasuredValue(block.flatten_at(settings).isoformat() if block else None, "utc"),
            **(extra or {}),
        }
        return calculation_trace(
            session_guard.ALGORITHM,
            inputs=inputs,
            result=MeasuredValue(action, "action"),
            reason=code,
            formula="entry: now in allowed block and now < end - no_entry_before_close_min; "
                    "holding: outside [block start, end - flatten_before_close_min) -> carry or close",
            links=links,
            outcome=outcome,
            algorithm_version=session_guard.ALGORITHM_VERSION,
        )

    # ── Остановка торгового контура командой (add-control-api) ──
    @property
    def contour_stop(self) -> str | None:
        return self._contour_stop

    def set_profiles(self, profiles: Mapping[str, Mapping[str, object]],
                     versions: Mapping[str, int] | None = None) -> None:
        """Профили новой ревизии справочника (add-binding-catalog-profiles): действуют на новые входы и доборы;
        открытые сделки ведёт снимок профиля в их плане."""
        self._profiles_config = dict(profiles)
        self._profile_versions = dict(versions or {})

    def stop_contour(self, mode: str | None) -> tuple[TradeAction, ...]:
        """Режим остановки контура: запрет входов и доборов, снятие входов, при ``close_all`` — закрытие.

        ``None`` снимает остановку. Повтор безопасен: по сделке с уже идущей
        заявкой снятия или закрытия второе действие не создаётся, а сделки,
        перешедшие в другие фазы, пропускаются.
        """
        _check_stop_mode(mode)
        if mode != self._contour_stop:
            log.info("Остановка контура: режим %s", mode or "снята")
        self._contour_stop = mode
        return () if mode is None else self._stop_trades(mode, CONTOUR_STOP, None)

    def stop_instrument(self, key: str, mode: str | None) -> tuple[TradeAction, ...]:
        """Снятие инструмента из состава контура (add-contour-membership): те же правила, только его сделки."""
        _check_stop_mode(mode)
        if mode != self._instrument_stops.get(key):
            log.info("Снятие инструмента %s: режим %s", key, mode or "снято")
        if mode is None:
            self._instrument_stops.pop(key, None)
            return ()
        self._instrument_stops[key] = mode
        return self._stop_trades(mode, INSTRUMENT_REMOVE, key)

    def stop_assignment(self, assignment_id: str, mode: str | None) -> tuple[TradeAction, ...]:
        """Снятие привязки из состава контура на брокере: те же правила, только сделки этой привязки."""
        _check_stop_mode(mode)
        if mode != self._assignment_stops.get(assignment_id):
            log.info("Снятие привязки %s: режим %s", assignment_id, mode or "снято")
        if mode is None:
            self._assignment_stops.pop(assignment_id, None)
            return ()
        self._assignment_stops[assignment_id] = mode
        return self._stop_trades(mode, BINDING_REMOVE, None, assignment_id=assignment_id)

    def freeze_instruments(self, keys) -> None:
        """Инструменты, замороженные сверщиком: новые входы и доборы запрещены, выходы работают."""
        frozen = frozenset(keys)
        if frozen != self._frozen:
            log.info("Заморозка сверкой: %s", ", ".join(sorted(frozen)) or "снята")
        self._frozen = frozen

    def hold_entries(self, held: bool) -> None:
        """Запрет входов и доборов без связи с ядром; неисполненные входы и закрытия не трогаются."""
        held = bool(held)
        if held == self._core_lost:
            return
        self._core_lost = held
        log.info("Связь с ядром: %s", "потеряна — новые входы запрещены" if held else "восстановлена — запрет снят")
        self._traces.record(calculation_trace(
            "contour.core_link",
            inputs={"held": MeasuredValue(held, "held")},
            result=MeasuredValue(not held, "allowed"),
            reason=CORE_LOST,
            formula="no core heartbeat: no new entries or adds; pending entries and exits follow their plan",
            links=TraceLinks(),
            outcome=TraceOutcome.REJECTED if held else TraceOutcome.ACCEPTED,
            algorithm_version="contour-recovery",
        ))

    def guard_entries(self, reason: str, active: bool) -> None:
        """Запрет входов и доборов предохранителем контура (add-account-guards); причины ставятся и снимаются
        по одной. Неисполненные входы, выходы, стоп и цели не трогаются."""
        if reason not in GUARD_REASONS:
            raise ValueError(f"unknown guard reason {reason!r}")
        if active == (reason in self._guards):
            return
        if active:
            self._guards.add(reason)
        else:
            self._guards.discard(reason)
        log.info("Предохранитель %s: %s", reason, "новые входы запрещены" if active else "запрет снят")
        self._traces.record(calculation_trace(
            "contour.guard",
            inputs={"active": MeasuredValue(active, "active")},
            result=MeasuredValue(not active, "allowed"),
            reason=reason,
            formula="contour guard: no new entries or adds; pending entries and exits follow their plan",
            links=TraceLinks(),
            outcome=TraceOutcome.REJECTED if active else TraceOutcome.ACCEPTED,
            algorithm_version="account-guards",
        ))

    @property
    def guards(self) -> frozenset[str]:
        return frozenset(self._guards)

    def _stop_trades(self, mode: str, reason: str, key: str | None, *,
                     assignment_id: str | None = None) -> tuple[TradeAction, ...]:
        submitted: list[TradeAction] = []
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if key is not None and plan.instrument_id != key:
                continue
            if assignment_id is not None and plan.assignment_id != assignment_id:
                continue
            links = TraceLinks(assignment_id=plan.assignment_id, trade_id=plan.trade_id, signal_id=plan.signal_id)
            if state.phase is TradePhase.ENTRY_PENDING:
                if self._open_order(plan.trade_id, "CANCEL"):
                    continue
                log.info("%s: снятие неисполненного входа %s", rejection_message(reason), plan.trade_id)
                action = CancelEntry(command_id=uuid4().hex, trade_id=plan.trade_id,
                                     state_revision=state.state_revision, reason=reason)
            elif mode == CONTOUR_CLOSE_ALL and state.phase in _MANAGEABLE and state.quantity > 0:
                self._renew_stale_stop_close(plan.trade_id, state.state_revision)
                if self._open_order(plan.trade_id, "CLOSE"):
                    continue
                log.info("%s: закрытие позиции %s", rejection_message(reason), plan.trade_id)
                action = CloseTrade(command_id=uuid4().hex, trade_id=plan.trade_id,
                                    state_revision=state.state_revision, reason=reason)
            else:
                continue
            if self.submit_action(action, assignment_id=plan.assignment_id,
                                  trace=self._contour_stop_trace(type(action).__name__, links, mode=mode,
                                                                 reason=reason)):
                submitted.append(action)
        return tuple(submitted)

    def _renew_stale_stop_close(self, trade_id: str, revision: int) -> None:
        """Снять недоставленное закрытие остановки, чья ревизия устарела: его допуск уже не пропустит.

        Брокер о нём не знает, поэтому снятие локальное: outbox → UNDELIVERED под guard
        доставки, затем CANCEL заявки; фаза и ревизия сделки не меняются.
        """
        rows = self._storage.connection.execute(
            "SELECT b.command_id, b.payload_json FROM orders o JOIN outbox b ON b.command_id=o.command_id "
            "WHERE o.trade_id=? AND o.action_type='CLOSE' AND o.status='PENDING' AND b.status='PENDING' "
            "AND NOT EXISTS (SELECT 1 FROM events e WHERE e.command_id=o.command_id)", (trade_id,)).fetchall()
        stale = [command_id for command_id, payload in rows
                 if (data := json.loads(payload)).get("reason") in (CONTOUR_STOP, INSTRUMENT_REMOVE, BINDING_REMOVE)
                 and data.get("state_revision") != revision]
        now = as_aware(self._clock.now())
        for command_id in self._storage.mark_outbox_undelivered(stale):
            log.info("Недоставленное закрытие %s снято: ревизия сделки сменилась, закрытие ставится заново", trade_id)
            self._enqueued_at.pop(command_id, None)
            self.consume(ExecutionEvent(execution_id=f"{command_id}:{STOP_COMMAND_RENEWED}", command_id=command_id,
                order_id=command_id, trade_id=trade_id, status=ExecutionStatus.CANCEL, filled_quantity=0,
                price=None, fee=Decimal(0), timestamp=now, reason=STOP_COMMAND_RENEWED))

    def contour_remainder(self, key: str | None = None, *, assignment_id: str | None = None) -> tuple[int, int]:
        """Открытые позиции и неисполненные входы контура, одного инструмента или одной привязки."""
        positions = entries = 0
        for recovered in self.restore():
            if key is not None and recovered.plan.instrument_id != key:
                continue
            if assignment_id is not None and recovered.plan.assignment_id != assignment_id:
                continue
            state = recovered.state
            if state.phase is TradePhase.ENTRY_PENDING:
                entries += 1
            elif state.phase in _MANAGEABLE and state.quantity > 0:
                positions += 1
        return positions, entries

    def open_assignments(self) -> set[str]:
        """``id`` привязок с открытой позицией или неисполненным входом (add-binding-catalog-emulation)."""
        found = set()
        for recovered in self.restore():
            state = recovered.state
            if state.phase is TradePhase.ENTRY_PENDING or (state.phase in _MANAGEABLE and state.quantity > 0):
                if recovered.plan.assignment_id:
                    found.add(str(recovered.plan.assignment_id))
        return found

    def _entry_block(self, key: str, assignment_id: str | None = None) -> str | None:
        """Причина отказа новому входу или добору: остановка контура, снятие инструмента или привязки,
        заморозка сверкой, нет связи с ядром."""
        if self._contour_stop is not None:
            return CONTOUR_STOPPING
        if key in self._instrument_stops:
            return INSTRUMENT_REMOVING
        if assignment_id is not None and assignment_id in self._assignment_stops:
            return BINDING_REMOVING
        if key in self._frozen:
            return INSTRUMENT_FROZEN
        if self._core_lost:
            return CORE_LOST
        for reason in GUARD_REASONS:
            if reason in self._guards:
                return reason
        return None

    def _contour_stop_trace(self, action: str | None, links: TraceLinks, *, mode: str | None = None,
                            reason: str | None = None):
        accepted = action in ("CancelEntry", "CloseTrade")
        return calculation_trace(
            "contour.stop",
            inputs={"mode": MeasuredValue(mode or self._contour_stop, "mode"),
                    "action": MeasuredValue(action, "action")},
            result=MeasuredValue(accepted, "allowed"),
            reason=reason or (CONTOUR_STOP if accepted else CONTOUR_STOPPING),
            formula="contour or instrument stopping: no new entries or adds; cancel pending entries; "
                    "close_all closes positions",
            links=links,
            outcome=TraceOutcome.ACCEPTED if accepted else TraceOutcome.REJECTED,
            algorithm_version="control-api",
        )

    def _intraday_entry_rejection(self, instrument, assignment, decision, timeframe: str | None):
        """Недопуск нового внутридневного входа вне окна разрешённых сессий (design D4)."""
        if not self._session_guard_active() or not self._intraday.is_intraday(timeframe):
            return None
        now = self._clock.now()
        verdict = session_guard.entry_decision(self._calendar_for(instrument, now), now, self._intraday)
        if verdict.allowed:
            return None
        log.info("actions_for_signal %s: вход отклонён — %s", instrument.ticker, rejection_message(verdict.code))
        self._traces.record(self._session_trace(
            code=verdict.code, action=None, timeframe=timeframe, now=now, schedule=verdict.schedule,
            block=verdict.block, links=TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id),
            outcome=TraceOutcome.REJECTED,
        ))
        return rejection_reason(verdict.code)

    def _intraday_add_allowed(self, action: AddToTrade) -> bool:
        """Добор внутридневной сделки разрешён только там, где был бы допущен вход (design D8)."""
        if not self._session_guard_active():
            return True
        row = self._storage.connection.execute(
            "SELECT instrument_id, assignment_id, signal_id, plan_json FROM trades WHERE trade_id=?", (action.trade_id,)
        ).fetchone()
        if row is None:
            return True
        instrument_id, assignment_id, signal_id, plan_json = row
        timeframe = json.loads(plan_json).get("timeframe")
        if not self._intraday.is_intraday(timeframe):
            return True
        now = self._clock.now()
        instrument = self._session_instruments.get(instrument_id)
        verdict = session_guard.entry_decision(self._calendar_for(instrument, now), now, self._intraday)
        if verdict.allowed:
            return True
        log.info("submit_action %s: добор отклонён — %s", action.trade_id, rejection_message(verdict.code))
        self._traces.record(self._session_trace(
            code=verdict.code, action="AddToTrade", timeframe=timeframe, now=now, schedule=verdict.schedule,
            block=verdict.block, outcome=TraceOutcome.REJECTED,
            links=TraceLinks(assignment_id=assignment_id, trade_id=action.trade_id, signal_id=signal_id),
        ))
        return False

    def _instrument_busy_rejection(self, assignment, decision, instrument):
        """Недопуск входа по инструменту, занятому другой привязкой (trade-management: «Владелец и жизненный цикл сделки»).

        Счёт один, позиция по инструменту у брокера общая (неттинг), поэтому на
        инструмент — одна привязка-владелица. Инструмент — контракт или всё
        семейство фьючерса (переход BR-6.25 → BR-7.25). Блокирует незавершённая
        сделка — с ожидающим входом или с ненулевым объёмом:
        встречная любой привязки — ``opposite-exposure``; в ту же сторону другой
        привязки — ``instrument-busy``. Существующая сделка не меняется.
        """
        side = decision.signal_type.value
        names = self._storage.instrument_names()
        own_id = instrument_key(instrument)
        key = _exposure_key(own_id, getattr(instrument, "ticker", None),
                            getattr(instrument, "short_name", None), getattr(instrument, "family", None))
        rows = self._storage.connection.execute(
            "SELECT t.trade_id, t.assignment_id, t.instrument_id, t.side, t.plan_json FROM trades t "
            f"LEFT JOIN positions p USING(trade_id) WHERE (t.{self._OPEN_PHASES_SQL} OR COALESCE(p.quantity, 0)>0) "
            "ORDER BY t.created_at",
        ).fetchall()
        exposure = [row for row in rows
                    if row[2] == own_id or _exposure_key(row[2], row[2], names.get(row[2])) == key]
        opposite = [row for row in exposure if row[3] != side]
        if opposite:
            blocking, reason = opposite, "opposite-exposure"
            _, _, instrument_id, other_side, _ = blocking[0]
            contract = names.get(instrument_id)
            message = (f"{'по ' + contract + ' ' if contract else ''}уже есть встречная "
                       f"{'покупка' if other_side == 'BUY' else 'продажа'}")
            formula = "new entry side != side of an unfinished trade on the same contract or futures family -> reject"
        else:
            blocking = [row for row in exposure if row[1] != assignment.id]
            if not blocking:
                return None
            reason = "instrument-busy"
            _, owner_id, instrument_id, _, plan_json = blocking[0]
            contract = names.get(instrument_id)
            message = (f"{'по ' + contract + ' ' if contract else ''}уже ведёт сделку "
                       f"{self._binding_label(owner_id, plan_json)}")
            formula = "unfinished trade of another assignment on the same contract or futures family -> reject"
        log.info("actions_for_signal %s: вход отклонён — %s", instrument.ticker, message)
        self._traces.record(calculation_trace(
            f"portfolio.{reason}",
            inputs={"signal": MeasuredValue(side, "side"),
                    "exposure_key": MeasuredValue(key, "exposure-key"),
                    "blocking_trades": MeasuredValue([row[0] for row in blocking], "trade-ids")},
            result=MeasuredValue(False, "allowed"),
            reason=reason,
            formula=formula,
            links=TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id),
            outcome=TraceOutcome.REJECTED,
        ))
        return rejection_reason(reason, message=message)

    def _binding_label(self, assignment_id: str, plan_json: str) -> str:
        """«стратегия · ТФ» занявшей привязки; стратегия неизвестна (после рестарта) — id привязки."""
        try:
            timeframe = json.loads(plan_json).get("timeframe") or ""
        except (TypeError, ValueError, AttributeError):
            timeframe = ""
        name = self._assignment_strategies.get(assignment_id) or f"привязка {assignment_id}"
        return f"{name} · {timeframe}" if timeframe else name

    def _open_order(self, trade_id: str, action_type: str, *, reason: str | None = None) -> bool:
        """Есть ли незавершённая заявка типа ``action_type`` (при ``reason`` — с этой причиной)."""
        query = ("SELECT b.payload_json FROM orders o JOIN outbox b ON b.command_id=o.command_id "
                 "WHERE o.trade_id=? AND o.action_type=? AND o.status IN ('PENDING','ACK','PARTIAL')")
        if action_type == "CLOSE":
            # Ожидающее лимитное закрытие (лимит RSI cluster_exits) — не «закрытие в процессе».
            query += _NOT_LIMIT_CLOSE
        rows = self._storage.connection.execute(query, (trade_id, action_type)).fetchall()
        if reason is None:
            return bool(rows)
        return any(json.loads(payload).get("reason") == reason for payload, in rows)

    def _carry_approved_at(self, trade_id: str) -> datetime | None:
        row = self._storage.connection.execute(
            "SELECT profile_state_json FROM trades WHERE trade_id=?", (trade_id,)).fetchone()
        value = json.loads(row[0] or "{}").get(session_guard.CARRY_STATE_KEY) if row else None
        return datetime.fromisoformat(value) if value else None

    def _approve_carry(self, trade_id: str, now: datetime, trace) -> None:
        """Одобренный перенос до следующего рубежа закрытия переживает перезапуск."""
        with self._storage.transaction() as connection:
            row = connection.execute("SELECT profile_state_json FROM trades WHERE trade_id=?", (trade_id,)).fetchone()
            values = {**json.loads(row[0] or "{}"),
                      session_guard.CARRY_STATE_KEY: session_guard.naive_utc(now).isoformat()}
            connection.execute("UPDATE trades SET profile_state_json=? WHERE trade_id=?",
                               (json.dumps(values, sort_keys=True), trade_id))
            self._traces.record_in_transaction(connection, trace)

    def _guard_sessions(self, instrument, frame, timeframe: str | None, now: datetime) -> tuple[TradeAction, ...]:
        """Снятие ожидающих входов, закрытие и перенос внутридневных позиций (design D5–D7).

        Решения принимаются только на цикле таймфрейма защиты: его последнее
        закрытие — самая свежая цена рынка для проверки безубытка.
        """
        if not self._session_guard_active() or timeframe != self._protection_timeframe:
            return ()
        ticker = instrument_key(instrument)
        trades = [recovered for recovered in self.restore()
                  if recovered.plan.instrument_id == ticker and self._intraday.is_intraday(recovered.plan.timeframe)]
        if not trades:
            return ()
        calendar = self._calendar_for(instrument, now)
        entry = session_guard.entry_decision(calendar, now, self._intraday)
        holding = session_guard.holding_decision(calendar, now, self._intraday)
        close = None
        if frame is not None and len(frame):
            close = Decimal(str(frame["close"].iloc[-1]))
        submitted: list[TradeAction] = []
        for recovered in trades:
            plan, state = recovered.plan, recovered.state
            links = TraceLinks(assignment_id=plan.assignment_id, trade_id=plan.trade_id, signal_id=plan.signal_id)
            if state.phase is TradePhase.ENTRY_PENDING:
                if entry.code not in (session_guard.SESSION_CLOSED, session_guard.CLOSE_NEAR):
                    continue
                if self._open_order(plan.trade_id, "CANCEL"):
                    continue
                log.info("manage %s: отмена незаполненного входа %s (конец разрешённой сессии)", ticker, plan.trade_id)
                action = CancelEntry(command_id=uuid4().hex, trade_id=plan.trade_id,
                                     state_revision=state.state_revision, reason=session_guard.SESSION_END)
                trace = self._session_trace(code=entry.code, action="CancelEntry", timeframe=plan.timeframe, now=now,
                                            schedule=entry.schedule, block=entry.block, links=links,
                                            outcome=TraceOutcome.ACCEPTED)
                if self._submit_session_action(action, plan, trace, close):
                    submitted.append(action)
                continue
            if state.phase not in _MANAGEABLE or state.quantity <= 0 or not holding.obligated:
                continue
            if holding.carry_valid(self._carry_approved_at(plan.trade_id)):
                continue
            if self._open_order(plan.trade_id, "CLOSE"):
                continue
            step, cost = self._storage.connection.execute(
                "SELECT price_step, step_cost FROM trades WHERE trade_id=?", (plan.trade_id,)).fetchone()
            carry = session_guard.carry_decision(
                plan, state, close=close,
                price_step=None if step is None else Decimal(step),
                step_cost=None if cost is None else Decimal(cost),
                settings=self._intraday,
            )
            extra = {
                "first_fixation": MeasuredValue(carry.first_fixation, "flag"),
                "break_even": MeasuredValue(carry.break_even, "price"),
                "confirmed_stop": MeasuredValue(state.confirmed_stop, "price"),
                "market_close": MeasuredValue(close, "price"),
                "carry_reason": MeasuredValue(carry.reason, "reason"),
            }
            if carry.action == "keep":
                log.info("manage %s: позиция %s переносится — стоп в безубытке", ticker, plan.trade_id)
                self._approve_carry(plan.trade_id, now, self._session_trace(
                    code="intraday-carry", action=None, timeframe=plan.timeframe, now=now,
                    schedule=holding.schedule, block=holding.block, links=links,
                    outcome=TraceOutcome.ACCEPTED, extra=extra))
                continue
            if carry.action == "move":
                if state.pending_stop is not None:
                    continue  # перенос уже ждёт подтверждения; решение повторится на следующем цикле
                log.info("manage %s: стоп %s переносится в безубыток %s перед концом сессии",
                         ticker, plan.trade_id, carry.break_even)
                action = MoveStop(command_id=uuid4().hex, trade_id=plan.trade_id, state_revision=state.state_revision,
                                  reason=session_guard.CARRY_BREAK_EVEN, stop_price=carry.break_even)
            else:
                log.info("manage %s: закрытие %s перед концом разрешённой сессии", ticker, plan.trade_id)
                action = CloseTrade(command_id=uuid4().hex, trade_id=plan.trade_id,
                                    state_revision=state.state_revision, reason=session_guard.SESSION_END)
            trace = self._session_trace(code=action.reason, action=type(action).__name__, timeframe=plan.timeframe,
                                        now=now, schedule=holding.schedule, block=holding.block, links=links,
                                        outcome=TraceOutcome.ACCEPTED, extra=extra)
            if self._submit_session_action(action, plan, trace, close):
                submitted.append(action)
        return tuple(submitted)

    def _submit_session_action(self, action: TradeAction, plan: TradePlan, trace, close) -> bool:
        try:
            return self.submit_action(action, assignment_id=plan.assignment_id, trace=trace, market_close=close)
        except (ValueError, TradeManagementException) as exc:
            log.debug("сессионная защита %s пропустила %s: %s", plan.trade_id, type(action).__name__, type(exc).__name__)
            return False

    def _cancel_stale_entries(self, ticker: str, now: datetime) -> tuple[TradeAction, ...]:
        """Отменить незаполненный вход, чья принятая заявка не исполнилась в срок.

        Отсчёт ведётся от момента подтверждения (ACK) заявки входа, который
        сохраняется в ``updated_at`` OPEN-ордера. Сделки без подтверждённой
        заявки пропускаются: заявка ещё не размещена или время недоступно.
        """
        submitted: list[TradeAction] = []
        for recovered in self.restore():
            plan, state = recovered.plan, recovered.state
            if plan.instrument_id != ticker or state.phase is not TradePhase.ENTRY_PENDING:
                continue
            ack = recovered.entry_ack_at
            if ack is None:
                continue
            if not _entry_overdue(plan, ack, now):
                continue
            log.info("manage %s: отмена незаполненного входа %s (истёк срок ожидания исполнения)", ticker, plan.trade_id)
            action = CancelEntry(
                command_id=uuid4().hex,
                trade_id=plan.trade_id,
                state_revision=state.state_revision,
                reason="entry-timeout",
            )
            if self.submit_action(action, assignment_id=plan.assignment_id):
                submitted.append(action)
        return tuple(submitted)

    def _manage_owned(self, owned, assignment, decision, instrument, frame, context, meta, timeframe) -> tuple[TradeAction, ...]:
        plan, state = owned.plan, owned.state
        profile_cls = PROFILE_CLASSES.get(plan.profile.kind)
        if profile_cls is None:
            return ()
        if plan.timeframe != timeframe:
            # Сигнал своей связки с другого таймфрейма (например, после смены
            # tf в конфигурации) сделку не сопровождает: ни добора, ни выхода.
            log.info("actions_for_signal %s: сигнал %s на %s не относится к сделке %s на %s",
                     plan.instrument_id, decision.event_id, timeframe, plan.trade_id, plan.timeframe or "?")
            self._traces.record(calculation_trace(
                "management.timeframe",
                inputs={"plan_timeframe": MeasuredValue(plan.timeframe or None, "timeframe"),
                        "signal_timeframe": MeasuredValue(timeframe, "timeframe"),
                        "signal": MeasuredValue(decision.signal_type.value, "signal")},
                result=MeasuredValue([], "actions"),
                reason="management-timeframe-mismatch",
                formula="signal timeframe == plan timeframe -> management by signal",
                links=TraceLinks(assignment_id=assignment.id, trade_id=plan.trade_id, signal_id=decision.event_id),
                outcome=TraceOutcome.REJECTED,
            ))
            return ()
        market = build_management_market(
            contract=meta,
            frame=frame,
            context=context,
            profile_parameters=dict(plan.profile.parameters),
            price=decision.price,
            signal=True,
            commission=self._commission,
            commission_pct=self._commission_percent(instrument)[0],
            slippage=self._slippage,
        )
        self._enrich_owned_market(owned, market)
        if _is_opposite(plan.side, decision.signal_type):
            result = handle_raw_opposite_signal(plan, state, decision)
            actions = result.actions
            management_trace = calculation_trace(
                "management.opposite-signal",
                inputs={
                    "current_side": MeasuredValue(plan.side, "side"),
                    "signal": MeasuredValue(decision.signal_type.value, "signal"),
                    "quantity": MeasuredValue(state.quantity, "contracts"),
                },
                result=MeasuredValue([type(action).__name__ for action in actions], "actions"),
                reason="opposite-signal-management",
                formula="opposite signal + current position -> management actions",
                links=TraceLinks(assignment_id=assignment.id, trade_id=plan.trade_id,
                                 signal_id=decision.event_id),
            )
        else:
            if self._signal_filter is not None:
                apply_with_trace = getattr(self._signal_filter, "apply_with_trace", None)
                if callable(apply_with_trace):
                    filtered, filter_trace = apply_with_trace(
                        decision, context, profile_name=assignment.filter_profile,
                        instrument=instrument_key(instrument), timeframe=timeframe
                    )
                    if filter_trace is not None:
                        self._traces.record(filter_trace)
                else:
                    filtered = self._signal_filter.apply(
                        decision,
                        context,
                        profile_name=assignment.filter_profile,
                        instrument=instrument,
                        timeframe=timeframe,
                    )
                if filtered.signal_type is SignalType.HOLD:
                    return ()
            market.update(self._profile_inputs(profile_cls, plan, instrument, timeframe, frame,
                                               as_aware(self._clock.now())))
            profile = profile_cls()
            management_result, management_trace = profile.manage_with_trace(ManagementContext(plan, state, market))
            self._save_profile_result(owned, management_result, management_trace)
            actions = tuple(
                action for action in management_result.actions
                if isinstance(action, AddToTrade)
            )
        submitted: list[TradeAction] = []
        for action in actions:
            if isinstance(action, AddToTrade):
                action = replace(action, order_type="limit", limit_price=Decimal(str(decision.price)))
            try:
                if self.submit_action(
                    action,
                    assignment_id=assignment.id,
                    trace=management_trace,
                    market_close=market.get("close"),
                ):
                    payload = self._storage.connection.execute("SELECT payload_json FROM outbox WHERE command_id=?", (action.command_id,)).fetchone()
                    submitted.append(_action_from_payload(json.loads(payload[0])))
            except (ValueError, KeyError, TypeError) as exc:
                log.debug("actions_for_signal %s пропустил %s: %s", plan.trade_id, type(action).__name__, exc)
        return tuple(submitted)

    def _entry_filter_refusal(self, assignment, decision, instrument, context, timeframe) -> SignalAdmission | None:
        """Фильтр профиля привязки — первый шаг допуска нового входа.

        Решение фильтра пишется трассой со ссылкой на привязку; отказ идёт
        штатным недопуском ``filter-rejected`` с причиной фильтра. Как и в
        циклах робота, без рыночного контекста фильтр не применяется.
        """
        judge = getattr(self._signal_filter, "judge", None)
        if not callable(judge) or context is None:
            return None
        verdict = judge(decision, context, profile_name=assignment.filter_profile,
                        instrument=instrument_key(instrument), timeframe=timeframe)
        if verdict.trace is not None:
            self._traces.record(replace(verdict.trace, links=replace(verdict.trace.links, assignment_id=assignment.id)))
        if not verdict.rejected:
            return None
        log.info("actions_for_signal %s: вход отклонён фильтром %s — %s",
                 instrument.ticker, assignment.filter_profile, verdict.reason)
        return SignalAdmission(rejections=(rejection_reason("filter-rejected", message=verdict.reason),))

    def _plan_entry(self, assignment, decision, instrument, frame, context, meta, timeframe) -> SignalAdmission:
        """Допуск нового входа: кластерный вердикт, фильтр привязки, план и портфельный допуск.

        Вердикт «Кластеров» считается до фильтра профиля, чтобы отчёт видел все
        входные сигналы привязки; недопуск ``cluster-climax`` — только в режиме
        enforce и только если фильтр профиля сигнал пропустил.
        """
        gate = self._cluster_gate
        cluster = gate.evaluate(assignment, decision, instrument) if gate is not None else None
        refused = self._entry_filter_refusal(assignment, decision, instrument, context, timeframe)
        blocked = refused is None and cluster is not None and cluster.blocks(gate.settings.enforce_level)
        if blocked:
            log.info("actions_for_signal %s: вход отклонён кластерным фильтром — %s", instrument.ticker, cluster.message)
            refused = SignalAdmission(rejections=(rejection_reason("cluster-climax"),))
        if cluster is not None:
            self._traces.record(gate.trace(cluster, assignment, decision, instrument, timeframe, rejected=blocked))
        admission = refused if refused is not None else self._plan_new_entry(
            assignment, decision, instrument, frame, context, meta, timeframe)
        return admission if cluster is None else replace(admission, cluster=cluster)

    def _commission_percent(self, instrument) -> tuple[Decimal | None, CommissionRate | None]:
        """Процент комиссии за сторону: ставка инструмента от контура, без неё — ``commission_pct``."""
        rate = None if self._commission_rate is None else self._commission_rate(instrument, as_aware(self._clock.now()))
        return (self._commission_pct, None) if rate is None else (rate.pct, rate)

    def _plan_new_entry(self, assignment, decision, instrument, frame, context, meta, timeframe) -> SignalAdmission:
        live_market = None
        if self._live_market_provider is not None:
            live_market = self._live_market_provider(instrument)
            if not live_market.get("valid"):
                return SignalAdmission(rejections=(rejection_reason("current-price-unavailable",
                    message=live_market.get("reason", "Текущая цена недоступна")),))
            if self.contract_has_obligations(instrument_key(instrument)) and not live_market.get("execution_ready"):
                return SignalAdmission(rejections=(rejection_reason("execution-coverage-blocked",
                    message="Исполнительный курсор остановлен перед неразрешённым базовым интервалом"),))
        instrument_type = getattr(instrument, "instrument_type", None)
        allowed = self._direction_limits.get(instrument_type) if instrument_type is not None else None
        if allowed is not None:
            direction = "short" if decision.signal_type is SignalType.SELL else "long"
            if direction not in allowed:
                log.info(
                    "actions_for_signal %s: вход %s не разрешён для типа %r",
                    instrument.ticker, direction, instrument_type,
                )
                return SignalAdmission(
                    rejections=(rejection_reason("direction-not-allowed"),),
                )
        profile_parameters = self._profiles_config.get(assignment.management, {})
        profile_cls = PROFILE_CLASSES.get(str(profile_parameters.get("type") or assignment.management))
        if profile_cls is None:
            log.warning("Неизвестный профиль управления %r", assignment.management)
            return SignalAdmission(
                rejections=(rejection_reason("unknown-profile", message=f"Неизвестный профиль управления {assignment.management!r}"),),
            )
        snapshot = build_profile_snapshot(
            assignment.management, profile_parameters, self._profile_versions.get(assignment.management, 1)
        )
        if getattr(decision, "entry", None) is not None:
            decision = stop_entry_signal(decision, Decimal(str(meta.price_step)))
        commission_pct, commission_source = self._commission_percent(instrument)
        market = build_management_market(
            contract=meta,
            frame=frame,
            context=context,
            profile_parameters=dict(snapshot.parameters),
            price=decision.price,
            signal=False,
            commission=self._commission,
            commission_pct=commission_pct,
            slippage=self._slippage,
            admission_snapshot={
                "portfolio_pct": self._budget_policy.portfolio_pct,
                "go_per_contract": Decimal(str(meta.go_sell if decision.signal_type is SignalType.SELL else meta.go_buy)),
                "min_trade_risk_pct": self._min_trade_risk_pct,
                "min_risk_cost_ratio": self._min_risk_cost_ratio,
                "min_net_payoff": self._min_net_payoff,
                "max_slippage_r": self._max_slippage_r,
                **({"max_entry_deviation_r": self._max_entry_deviation_r} if live_market is not None else {}),
            },
        )
        if self._commission_rate is not None:
            self._traces.record(calculation_trace(
                "portfolio.commission-estimate",
                inputs={"commission_pct": MeasuredValue(commission_pct, "%"),
                        "source_execution_at": MeasuredValue(
                            None if commission_source is None else commission_source.at, "timestamp"),
                        "price": MeasuredValue(None if decision.price is None else Decimal(str(decision.price)), "price"),
                        "price_step": MeasuredValue(market["price_step"], "price"),
                        "step_cost": MeasuredValue(market["step_cost"], "RUB")},
                result=MeasuredValue(market["entry_cost"], "RUB/contract"),
                reason="commission_pct" if commission_source is None else commission_source.source,
                formula="ceil(price*step_cost/price_step*commission_pct/100, 0.01)",
                links=TraceLinks(assignment_id=assignment.id, signal_id=decision.event_id),
            ))
        trade_id = decision.event_id or f"{assignment.id}:{timeframe}:{decision.signal_type.value}"
        if live_market is not None:
            market["live_market"] = dict(live_market)
        profile = profile_cls()
        plan, plan_trace = profile.plan_with_trace(
            PlanningContext(
                trade_id=trade_id,
                assignment_id=assignment.id,
                instrument_id=instrument_key(instrument),
                signal=decision,
                profile=snapshot,
                market=market,
            )
        )
        if isinstance(plan, ProfileResult) or plan is None:
            code = str((plan.state or {}).get("reason", "profile-rejected")) if isinstance(plan, ProfileResult) else "profile-rejected"
            self._traces.record(replace(
                plan_trace,
                links=replace(plan_trace.links, trade_id=None),
            ))
            return SignalAdmission(
                rejections=(rejection_reason(code),),
            )
        plan = replace(plan, timeframe=timeframe or "")
        if live_market is not None:
            deviation = entry_price_deviation(plan.side, live_market["current_price"],
                plan.reference_entry, plan.stop_price)
            reason = "entry-price-deviation" if deviation is None or deviation > self._max_entry_deviation_r else "current-entry-price-allowed"
            self._traces.record(calculation_trace("portfolio.current-entry-price",
                inputs={"market": MeasuredValue(dict(live_market), "market-snapshot"),
                        "entry": MeasuredValue(plan.reference_entry, "price"),
                        "stop": MeasuredValue(plan.stop_price, "price"),
                        "max_entry_deviation_r": MeasuredValue(self._max_entry_deviation_r, "ratio")},
                result=MeasuredValue(deviation, "ratio"), reason=reason,
                outcome=TraceOutcome.REJECTED if reason == "entry-price-deviation" else TraceOutcome.ACCEPTED,
                formula="max(0,direction*(current-entry))/abs(entry-stop)",
                links=TraceLinks(assignment_id=assignment.id, signal_id=plan.signal_id)))
            if reason == "entry-price-deviation":
                return SignalAdmission(rejections=(rejection_reason(reason,
                    message=f"Цена {live_market['current_price']} ухудшает плановый вход {plan.reference_entry}: "
                            f"отклонение {deviation if deviation is not None else 'неизвестно'}R, предел {self._max_entry_deviation_r}R"),))
        if self._storage.connection.execute(
            "SELECT 1 FROM processed_signals WHERE assignment_id=? AND signal_id=?",
            (plan.assignment_id, plan.signal_id),
        ).fetchone():
            return SignalAdmission(rejections=(rejection_reason("duplicate-signal"),))
        sizing = self._size_open_quantity(plan, meta)
        quantity, risk_amount = sizing.quantity, sizing.risk_amount
        budget = self._budget_base()
        if quantity <= 0:
            if sizing.code in BUDGET_REJECTION_CODES:
                self._log_budget_rejection(
                    sizing.code,
                    used_risk=sizing.used_risk,
                    candidate_risk=sizing.per_unit_risk * sizing.candidate_quantity,
                    risk_budget=sizing.risk_budget,
                    used_margin=sizing.used_margin,
                    candidate_margin=sizing.go * sizing.candidate_quantity,
                    margin_budget=sizing.margin_budget,
                )
            self._traces.record(calculation_trace(
                "portfolio.position_sizing",
                inputs={
                    "risk_budget": MeasuredValue(
                        sizing.risk_budget, "RUB"
                    ),
                    "candidate_quantity": MeasuredValue(quantity, "contracts"),
                    "risk_amount": MeasuredValue(risk_amount, "RUB"),
                },
                result=MeasuredValue(quantity, "contracts"),
                outcome=TraceOutcome.REJECTED,
                reason=sizing.code or "risk-limit-rejects-entry",
                formula="no quantity satisfies risk, exposure, and margin limits",
                links=TraceLinks(assignment_id=assignment.id, signal_id=plan.signal_id),
            ))
            return SignalAdmission(
                rejections=(rejection_reason(sizing.code or "zero-quantity"),),
            )
        economics = plan_economics(
            plan,
            quantity=quantity,
            price_step=Decimal(str(meta.price_step)),
            step_cost=Decimal(str(meta.step_cost)),
            market=market,
        )
        plan = replace(plan, economics=economics)
        refused = self._entry_economics_refusal(plan, economics, quantity, risk_amount, budget)
        if refused is not None:
            return refused
        action = OpenTrade(
            command_id=f"{plan.trade_id}:entry",
            trade_id=plan.trade_id,
            state_revision=0,
            reason="profile-entry",
            quantity=quantity,
            order_type=plan.entry_order_type,
            limit_price=plan.reference_entry if plan.entry_order_type == "limit" else None,
            trigger_price=plan.reference_entry if plan.entry_order_type == "stop" else None,
        )
        go = Decimal(str(meta.go_buy if plan.side == "BUY" else meta.go_sell))
        reservation = ReservationCandidate(
            reservation_id=f"reservation:{plan.trade_id}",
            trade_id=plan.trade_id,
            order_id=action.command_id,
            priority=assignment.priority,
            assignment_id=assignment.id,
            instrument_id=plan.instrument_id,
            signal_id=plan.signal_id,
            risk_amount=risk_amount,
            margin_amount=go * quantity,
        )
        sizing_trace = calculation_trace(
            "portfolio.position_sizing",
            inputs={
                "risk_budget": MeasuredValue(sizing.risk_budget, "RUB"),
                "budget_base": MeasuredValue(budget, "RUB"),
                "portfolio_pct": MeasuredValue(self._budget_policy.portfolio_pct, "%"),
                "used_risk": MeasuredValue(sizing.used_risk, "RUB"),
                "free_risk": MeasuredValue(max(Decimal(0), sizing.risk_budget-sizing.used_risk), "RUB"),
                "used_margin": MeasuredValue(sizing.used_margin, "RUB"),
                "requested_quantity": MeasuredValue(plan.requested_quantity, "contracts"),
                "selected_quantity": MeasuredValue(quantity, "contracts"),
                "limiting_constraint": MeasuredValue(sizing.limiting_constraint, "constraint"),
                "candidate_quantity": MeasuredValue(quantity, "contracts"),
                "risk_amount": MeasuredValue(risk_amount, "RUB"),
            },
            result=MeasuredValue(quantity, "contracts"),
            reason="risk-and-exposure-within-limits",
            formula="largest quantity satisfying risk, exposure, and margin limits",
            links=TraceLinks(assignment_id=assignment.id, trade_id=plan.trade_id, signal_id=plan.signal_id),
        )
        accepted = self.submit_plan(
            plan,
            action,
            reservation=reservation,
            risk_budget=self._budget_policy.budget(budget, budget),
            margin_budget=budget,
            traces=(plan_trace, sizing_trace),
            price_step=Decimal(str(meta.price_step)),
            step_cost=Decimal(str(meta.step_cost)),
        )
        if accepted:
            return SignalAdmission(actions=(action,), plan=plan, diagnostics={
                **self.portfolio_diagnostics(), "requested_quantity": plan.requested_quantity,
                "selected_quantity": quantity, "limiting_constraint": sizing.limiting_constraint})
        return SignalAdmission(
            rejections=(rejection_reason("duplicate-signal"),),
        )

    def _entry_economics_refusal(
        self,
        plan: TradePlan,
        economics: PlanEconomics,
        quantity: int,
        risk_amount: Decimal,
        budget: Decimal,
    ) -> SignalAdmission | None:
        """Отказать вход, когда разрешённый объём не имеет смысла попробовать.

        Обе проверки стоят после риск-размера и до резервирования: расходы и
        минимальный риск известны только при фактическом объёме, а резервировать
        заведомо убыточную или неосмысленно мелкую позицию незачем.  Проверка
        расходов не выполняется для плана без целей — у него нет планового
        дохода, с которым расходы можно сравнить.
        """
        risk_budget = self._budget_policy.budget(budget, budget)
        min_risk = budget * self._min_trade_risk_pct / Decimal("100")
        inputs = {
            "quantity": quantity, "risk_amount": economics.risk_amount,
            "costs_amount": economics.costs_amount, "slippage_amount": economics.slippage_amount,
            "reward_amount": economics.reward_amount, "payoff_ratio": economics.payoff_ratio,
            "min_risk": min_risk, "min_risk_cost_ratio": self._min_risk_cost_ratio,
            "max_slippage_r": self._max_slippage_r, "min_net_payoff": self._min_net_payoff,
        }
        def refuse(code):
            self._traces.record(calculation_trace(
                "portfolio.entry-economics",
                inputs={key: MeasuredValue(value, "contracts" if key == "quantity" else
                        "ratio" if key in {"payoff_ratio", "min_risk_cost_ratio", "max_slippage_r", "min_net_payoff"} else "RUB")
                        for key, value in inputs.items()},
                result=MeasuredValue(False, "allowed"), reason=code,
                formula="reward>C; R>=minimum; R/C>=threshold; S/R<=threshold; net payoff>=threshold",
                links=TraceLinks(assignment_id=plan.assignment_id, signal_id=plan.signal_id),
                outcome=TraceOutcome.REJECTED, algorithm_version=plan.algorithm_version,
            ))
            return SignalAdmission(rejections=(rejection_reason(code),), diagnostics={
                **self.portfolio_diagnostics(), "algorithm_version": plan.algorithm_version,
                "risk_amount": economics.risk_amount, "costs_amount": economics.costs_amount,
                "slippage_amount": economics.slippage_amount, "payoff_ratio": economics.payoff_ratio,
                "selected_quantity": quantity,
                "threshold": {"risk-below-floor": min_risk, "risk-cost-ratio": self._min_risk_cost_ratio,
                              "slippage-risk-ratio": self._max_slippage_r, "payoff-below-floor": self._min_net_payoff}.get(code),
            })

        if economics.reward_amount is not None and economics.reward_amount > 0 and (
            economics.costs_amount >= economics.reward_amount
        ):
            self._log_economics_rejection(
                "cost-exceeds-reward",
                quantity=quantity,
                risk_amount=risk_amount,
                reward_amount=economics.reward_amount,
                costs_amount=economics.costs_amount,
            )
            return refuse("cost-exceeds-reward")
        if self._min_trade_risk_pct > 0 and economics.risk_amount < min_risk:
            self._log_economics_rejection(
                "risk-below-floor",
                quantity=quantity,
                risk_amount=risk_amount,
                min_risk=min_risk,
                risk_budget=risk_budget,
            )
            return refuse("risk-below-floor")
        reason = None
        if self._min_risk_cost_ratio > 0 and economics.costs_amount > 0 and economics.risk_amount / economics.costs_amount < self._min_risk_cost_ratio:
            reason = "risk-cost-ratio"
        elif self._max_slippage_r > 0 and economics.risk_amount > 0 and economics.slippage_amount / economics.risk_amount > self._max_slippage_r:
            reason = "slippage-risk-ratio"
        elif self._min_net_payoff > 0 and economics.payoff_ratio is not None and economics.payoff_ratio < self._min_net_payoff:
            reason = "payoff-below-floor"
        if reason:
            self._log_economics_rejection(reason, quantity=quantity, risk_amount=economics.risk_amount,
                                         costs_amount=economics.costs_amount, slippage_amount=economics.slippage_amount,
                                         threshold=inputs[{"risk-cost-ratio": "min_risk_cost_ratio", "slippage-risk-ratio": "max_slippage_r", "payoff-below-floor": "min_net_payoff"}[reason]])
            return refuse(reason)
        return None

    def _log_economics_rejection(self, code: str, **numbers: Decimal | int) -> None:
        log.warning(
            "Вход отклонён по экономике плана: %s (%s)",
            code,
            ", ".join(f"{name}={value}" for name, value in numbers.items()),
        )

    def _size_open_quantity(self, plan: TradePlan, meta) -> _Sizing:
        """Size a fresh entry within risk and margin available after committed reserves.

        Свободный бюджет считается за вычетом сумм ACTIVE-резервов, поэтому
        расчётный объём по построению помещается в резервирование; если
        свободного бюджета не хватает даже на минимальный вход, размер равен
        нулю, а код причины называет исчерпанный бюджет.
        """
        value_per_point = Decimal(str(meta.step_cost)) / Decimal(str(meta.price_step))
        direction = Decimal("1") if plan.side == "BUY" else Decimal("-1")
        price_risk = direction * (plan.reference_entry - plan.stop_price) * value_per_point
        costs = plan.cost_snapshot.round_trip if plan.cost_snapshot else self._commission * 2 + self._slippage
        per_unit_risk = price_risk + costs
        state = self._budget_state(self._storage.connection)
        budget = state.base
        go = Decimal(str(meta.go_buy if plan.side == "BUY" else meta.go_sell))
        used_risk, used_margin = state.used_risk, self._margin_in_use(state)
        risk_budget = state.limit
        free_risk = risk_budget - used_risk
        free_margin = budget - used_margin
        if self._budget_policy.portfolio_pct == 0 or used_risk > risk_budget:
            return _Sizing(0, Decimal(0), "risk-budget", 1, per_unit_risk, go, used_risk, used_margin, risk_budget, budget)
        if per_unit_risk <= 0 or price_risk <= 0:
            return _Sizing(0, Decimal("0"), "zero-quantity", 0, per_unit_risk, go,
                           used_risk, used_margin, risk_budget, budget)
        def risk_allowed(quantity: int) -> bool:
            return per_unit_risk * quantity <= free_risk

        def margin_allowed(quantity: int) -> bool:
            return go <= 0 or go * quantity <= free_margin

        broker_limit = self._broker_lots_limit(plan.instrument_id, plan.side, plan.reference_entry)

        def broker_allowed(quantity: int) -> bool:
            return broker_limit is None or quantity <= broker_limit

        def allowed(quantity: int) -> bool:
            return risk_allowed(quantity) and margin_allowed(quantity) and broker_allowed(quantity)

        maximum = min(self._max_qty, plan.requested_quantity) if plan.requested_quantity is not None else self._max_qty
        quantity = self._largest_allowed(allowed, maximum)
        if quantity > 0:
            constraint = ("risk" if not risk_allowed(quantity+1) else
                          "margin" if not margin_allowed(quantity+1) else
                          "broker-margin" if not broker_allowed(quantity+1) else
                          "requested-quantity" if plan.requested_quantity is not None and plan.requested_quantity <= self._max_qty else
                          "max-quantity")
            return _Sizing(quantity, per_unit_risk * quantity, None, quantity, per_unit_risk,
                           go, used_risk, used_margin, risk_budget, budget, constraint)
        risk_quantity = self._largest_allowed(risk_allowed, maximum)
        if risk_quantity > 0 and margin_allowed(1) and not broker_allowed(1):
            code = "broker-margin"
        elif risk_quantity > 0:
            code = "margin-committed-by-pending-orders" if state.pending_margin > 0 else "margin-budget"
        elif per_unit_risk > free_risk:
            code = "risk-budget"
        else:
            code = "zero-quantity"
        candidate_quantity = risk_quantity or 1
        return _Sizing(0, Decimal("0"), code, candidate_quantity, per_unit_risk, go,
                       used_risk, used_margin, risk_budget, budget)

    def _broker_lots_limit(self, instrument_id: str, side: str, price) -> int | None:
        """Сколько лотов брокер даёт по обеспечению счёта; ``None`` — брокер не спрашивается.

        Только у контура «Счёт» (``LiveBroker.entry_lots_limit``, ``MarginLimits``): требование
        брокера к марже не равно биржевому ГО (fix 30042, 18.11), поэтому объём
        входа и добора не больше, чем брокер разрешает сейчас.
        """
        limit = getattr(self._broker, "entry_lots_limit", None)
        if not callable(limit) or price is None:
            return None
        value = limit(instrument_id, side, Decimal(str(price)))
        return value if isinstance(value, int) and value >= 0 else None

    def _largest_allowed(self, allowed: Callable[[int], bool], maximum: int | None = None) -> int:
        low, high = 0, self._max_qty if maximum is None else maximum
        while low < high:
            candidate_qty = (low + high + 1) // 2
            if allowed(candidate_qty):
                low = candidate_qty
            else:
                high = candidate_qty - 1
        return low

    def _committed_budget(self) -> tuple[Decimal, Decimal]:
        return self._active_reservation_totals(self._storage.connection)

    @staticmethod
    def _active_reservation_totals(connection) -> tuple[Decimal, Decimal]:
        rows = connection.execute(
            "SELECT risk_amount, margin_amount FROM reservations WHERE status = 'ACTIVE'"
        ).fetchall()
        used_risk = sum((Decimal(row[0]) for row in rows), Decimal("0"))
        used_margin = sum((Decimal(row[1]) for row in rows), Decimal("0"))
        return used_risk, used_margin

    @staticmethod
    def _log_budget_rejection(
        code: str | None,
        *,
        used_risk: Decimal,
        candidate_risk: Decimal,
        risk_budget: Decimal,
        used_margin: Decimal,
        candidate_margin: Decimal,
        margin_budget: Decimal,
    ) -> None:
        log.info(
            "отказ резервирования входа: code=%s used_risk=%s candidate_risk=%s "
            "risk_budget=%s used_margin=%s candidate_margin=%s margin_budget=%s",
            code, used_risk, candidate_risk, risk_budget,
            used_margin, candidate_margin, margin_budget,
        )

    def _margin_in_use(self, state) -> Decimal:
        """Занятое ГО: у капитала со счёта — только неисполненные входы, открытое брокер уже учёл в деньгах."""
        return state.pending_margin if self._capital is not None else state.used_margin

    def _account_capital(self) -> Decimal:
        capital = self._capital()
        if capital is None or not Decimal(capital).is_finite():
            raise RiskStateUnknown(ACCOUNT_UNAVAILABLE)
        return max(Decimal(0), Decimal(capital))

    def _budget_base(self) -> Decimal:
        if self._capital is not None:
            return self._account_capital()
        row = self._storage.connection.execute(
            "SELECT balance, equity FROM account WHERE account_id = 1"
        ).fetchone()
        if row is None:
            return max(Decimal(0), self._initial_balance)
        return max(Decimal(0), min(Decimal(row[0]), Decimal(row[1])))

    def _budget_state(self, connection) -> _BudgetState:
        try:
            return self._known_budget_state(connection)
        except (ValueError, TypeError, KeyError, InvalidOperation) as exc:
            raise RiskStateUnknown(f"некорректные данные портфеля: {exc}") from exc

    def _known_budget_state(self, connection) -> _BudgetState:
        if self._equity_unknown:
            raise RiskStateUnknown("нет полной текущей переоценки счёта")
        if self._capital is not None:
            base = self._account_capital()
        else:
            capital = connection.execute("SELECT balance,equity FROM account WHERE account_id=1").fetchone()
            base = max(Decimal(0), min(Decimal(capital[0]), Decimal(capital[1]))) if capital else max(Decimal(0), self._initial_balance)
        pending_risk, pending_margin = self._active_reservation_totals(connection)
        if not base.is_finite() or not all(value.is_finite() and value >= 0 for value in (pending_risk, pending_margin)):
            raise RiskStateUnknown("некорректные суммы счёта/резервов")
        risk, margin, trades, sources = Decimal(0), Decimal(0), [], {}
        for trade_id, instrument, side, payload, step, cost, quantity, average, stop in connection.execute(
            "SELECT t.trade_id,t.instrument_id,t.side,t.plan_json,t.price_step,t.step_cost,p.quantity,p.average_price,s.confirmed_stop "
            "FROM trades t JOIN positions p ON p.trade_id=t.trade_id LEFT JOIN protection s ON s.trade_id=t.trade_id WHERE p.quantity>0",
        ):
            if step is None or cost is None or stop is None or average is None:
                raise RiskStateUnknown(f"неполные денежные факторы/защита сделки {trade_id}")
            plan = json.loads(payload)
            snapshot = plan.get("cost_snapshot")
            sources[trade_id] = "legacy-future-estimate" if snapshot is None else "saved-cost-snapshot"
            rate = self._commission if snapshot is None else Decimal(str(snapshot["commission"]))
            allowance = self._slippage if snapshot is None else Decimal(str(snapshot["slippage"]))
            try:
                item = RiskTrade(trade_id, instrument, frozenset(), side, quantity, Decimal(average), Decimal(stop),
                                 Decimal(step), Decimal(cost), expected_exit_cost=rate * quantity,
                                 slippage_allowance=allowance / 2 * quantity)
            except ValueError as exc:
                raise RiskStateUnknown(f"некорректные факторы сделки {trade_id}") from exc
            risk += self._risk.trade_risk(item).remaining_loss
            trades.append(item)
            getter = getattr(self._broker, "contract_for", None)
            meta = getter(instrument) if callable(getter) else None
            go = getattr(meta, "go_buy" if side == "BUY" else "go_sell", None) if meta is not None else None
            if go is None:
                go = plan.get("admission_snapshot", {}).get("go_per_contract")
            if go is None:
                raise RiskStateUnknown(f"неизвестно ГО сделки {trade_id}")
            go = Decimal(str(go))
            if not go.is_finite() or go < 0:
                raise RiskStateUnknown(f"некорректное ГО сделки {trade_id}")
            margin += go * quantity
        return _BudgetState(base, self._budget_policy.budget(base, base), risk, pending_risk, margin, pending_margin, tuple(trades), sources)

    def _record_portfolio_budget(self, *, event_id=None) -> None:
        """Audit current exposure; budget excess never creates a broker action."""
        try:
            state = self._budget_state(self._storage.connection)
        except RiskStateUnknown as exc:
            log.warning("Текущий риск неизвестен; новые увеличения запрещены: %s", exc)
            self._notify_budget(self.portfolio_diagnostics())
            return
        excess = max(Decimal(0), state.used_risk-state.limit)
        self._traces.record(calculation_trace(
            "portfolio.current-budget",
            inputs={
                "budget_base": MeasuredValue(state.base, "RUB"),
                "portfolio_pct": MeasuredValue(self._budget_policy.portfolio_pct, "%"),
                "risk_budget": MeasuredValue(state.limit, "RUB"),
                "open_risk": MeasuredValue(state.open_risk, "RUB"),
                "pending_risk": MeasuredValue(state.pending_risk, "RUB"),
                "free_risk": MeasuredValue(max(Decimal(0), state.limit-state.used_risk), "RUB"),
                "future_cost_sources": MeasuredValue(state.future_cost_sources, "provenance"),
            }, result=MeasuredValue(excess, "RUB"), reason="risk-budget" if excess else "within-portfolio-budget",
            formula="excess=max(0,open risk+unfilled reserves-B*portfolio_pct/100)",
            links=TraceLinks(event_id=event_id), algorithm_version="economics-v2",
            outcome=TraceOutcome.REJECTED if excess else TraceOutcome.ACCEPTED,
        ))
        if excess:
            log.warning("Общий риск %s ₽, лимит %s ₽, превышение %s ₽: новые входы/доборы запрещены",
                         state.used_risk, state.limit, excess)
            self._notify_budget(self._budget_details(state))
        else:
            self._last_budget_alert = None

    def _notify_budget(self, details):
        fingerprint = tuple(sorted(details.items()))
        if self._budget_observer is not None and fingerprint != self._last_budget_alert:
            try:
                self._budget_observer(details)
                self._last_budget_alert = fingerprint
            except Exception as exc:
                log.warning("Не удалось доставить диагностику портфельного бюджета: %s", exc)

    def _budget_details(self, state):
        return {"budget_base": state.base, "portfolio_pct": self._budget_policy.portfolio_pct,
                "risk_budget": state.limit, "open_risk": state.open_risk, "pending_risk": state.pending_risk,
                "free_risk": max(Decimal(0), state.limit-state.used_risk),
                "risk_excess": max(Decimal(0), state.used_risk-state.limit), "risk_state": "known"}

    def portfolio_diagnostics(self):
        """Self-contained budget view for admission and notification projections."""
        try:
            return self._budget_details(self._budget_state(self._storage.connection))
        except RiskStateUnknown as exc:
            result = {"portfolio_pct": self._budget_policy.portfolio_pct, "risk_state": "unknown",
                      "unknown_reason": str(exc).partition(" сделки ")[0]}
            try:
                base = self._budget_base()
                if base.is_finite():
                    result.update(budget_base=base, risk_budget=base*self._budget_policy.portfolio_pct/100)
            except (ValueError, ArithmeticError):
                pass
            return result

    def _size_addition(self, connection, action: AddToTrade):
        budget = self._budget_state(connection)
        current = next(t for t in budget.trades if t.trade_id == action.trade_id)
        row = connection.execute("SELECT assignment_id,signal_id,plan_json FROM trades WHERE trade_id=?", (action.trade_id,)).fetchone()
        data = json.loads(row[2])
        costs = data.get("cost_snapshot")
        rate = self._commission if costs is None else Decimal(str(costs["commission"]))
        slip = self._slippage if costs is None else Decimal(str(costs["slippage"]))
        getter = getattr(self._broker, "contract_for", None)
        meta = getter(current.instrument_id) if callable(getter) else None
        go = Decimal(str(getattr(meta, "go_buy" if current.side == "BUY" else "go_sell"))) if meta else Decimal(str(data["admission_snapshot"]["go_per_contract"]))
        before = self._risk.trade_risk(current).remaining_loss
        direction = Decimal(1) if current.side == "BUY" else Decimal(-1)
        def delta(q):
            # Weighted stop exposure before division avoids rounding a repeating
            # average and incorrectly refusing exact budget equality (500 ₽).
            exposure = ((current.average_price-current.stop_price)*current.quantity
                        + (action.limit_price-current.stop_price)*q)
            price = max(Decimal(0), direction * exposure / current.price_step * current.step_cost)
            return max(Decimal(0), price + current.expected_exit_cost + current.slippage_allowance + (2*rate+slip)*q - before)
        requested = action.requested_quantity if action.requested_quantity is not None else action.quantity
        maximum = min(action.quantity, requested, max(0, self._max_qty-current.quantity))
        if maximum <= 0:
            raise ValueError("zero-quantity")
        def risk_allowed(q):
            return self._budget_policy.portfolio_pct > 0 and budget.used_risk <= budget.limit and budget.used_risk+delta(q) <= budget.limit
        def margin_allowed(q):
            return self._margin_in_use(budget)+go*q <= budget.base
        broker_limit = self._broker_lots_limit(current.instrument_id, current.side, action.limit_price)
        def broker_allowed(q):
            return broker_limit is None or q <= broker_limit
        def allowed(q):
            return risk_allowed(q) and margin_allowed(q) and broker_allowed(q)
        quantity = self._largest_allowed(allowed, maximum)
        if quantity <= 0:
            code = ("risk-budget" if self._largest_allowed(risk_allowed, maximum) == 0 else
                    "broker-margin" if margin_allowed(1) and not broker_allowed(1) else
                    "margin-committed-by-pending-orders" if budget.pending_margin > 0 else "margin-budget")
            raise ReservationRejected(code, used_risk=budget.used_risk, candidate_risk=delta(1), risk_budget=budget.limit,
                                      used_margin=budget.used_margin, candidate_margin=go, margin_budget=budget.base)
        constraint = ("risk" if not risk_allowed(quantity+1) else "margin" if not margin_allowed(quantity+1) else
                      "broker-margin" if not broker_allowed(quantity+1) else
                      "max-quantity" if current.quantity+quantity >= self._max_qty else action.limiting_constraint or "profile")
        selected = replace(action, quantity=quantity, requested_quantity=requested, limiting_constraint=constraint)
        self._traces.record_in_transaction(connection, calculation_trace(
            "portfolio.addition-sizing",
            inputs={"budget_base": MeasuredValue(budget.base, "RUB"),
                    "risk_budget": MeasuredValue(budget.limit, "RUB"),
                    "open_risk": MeasuredValue(budget.open_risk, "RUB"),
                    "pending_risk": MeasuredValue(budget.pending_risk, "RUB"),
                    "used_margin": MeasuredValue(budget.used_margin, "RUB"),
                    "requested_quantity": MeasuredValue(requested, "contracts"),
                    "limiting_constraint": MeasuredValue(constraint, "constraint"),
                    "command_id": MeasuredValue(action.command_id, "command"),
                    "additional_risk": MeasuredValue(delta(quantity), "RUB"),
                    "limit_price": MeasuredValue(action.limit_price, "price")},
            result=MeasuredValue(quantity, "contracts"), reason="largest-permitted-integer-quantity",
            formula="resulting stop exposure + future costs + unfilled reserves <= account budget",
            links=TraceLinks(trade_id=action.trade_id),
            algorithm_version="economics-v2",
        ))
        candidate = ReservationCandidate(f"reservation:{action.command_id}", action.trade_id, action.command_id, 0,
                                         row[0], current.instrument_id, row[1], delta(quantity), go*quantity)
        return selected, candidate

    def mark_to_market(self, prices: Mapping[str, float | Decimal]) -> bool:
        """Полная переоценка после баровых исполнений, до допуска новых кандидатов."""
        floating = Decimal(0)
        for instrument, side, quantity, average, step, cost in self._storage.connection.execute(
            "SELECT t.instrument_id,t.side,p.quantity,p.average_price,t.price_step,t.step_cost "
            "FROM positions p JOIN trades t ON t.trade_id=p.trade_id WHERE p.quantity>0",
        ):
            if instrument not in prices or step is None or cost is None or average is None:
                if self._capital is not None and instrument not in prices and None not in (step, cost, average):
                    # Капитал допуска — со счёта брокера: переоценка журнала справочная, и неизвестная
                    # цена одной позиции не запрещает входы всем инструментам (fix-sandbox-restart-safety).
                    log.debug("переоценка журнала пропущена: нет цены %s", instrument)
                    return False
                self._equity_unknown = True
                log.warning("нет полной переоценки: неизвестны цена/факторы открытой позиции")
                return False
            price, step, cost = Decimal(str(prices[instrument])), Decimal(step), Decimal(cost)
            if not all(value.is_finite() and value > 0 for value in (price, step, cost)):
                self._equity_unknown = True
                return False
            direction = Decimal(1) if side == "BUY" else Decimal(-1)
            floating += direction*(price-Decimal(average))/step*cost*quantity
        with self._storage.transaction() as connection:
            row = connection.execute("SELECT balance FROM account WHERE account_id=1").fetchone()
            if row:
                connection.execute("UPDATE account SET equity=? WHERE account_id=1", (str(Decimal(row[0])+floating),))
        self._equity_unknown = False
        self._record_portfolio_budget()
        return True

    _OPEN_PHASES_SQL = "phase NOT IN ('CLOSED','CANCELLED','REJECTED','ERROR')"

    def record_source_absent(self, instrument_ids, minutes, *, observed_at):
        """Исполнение проходит минуты «у источника нет»: явная пометка в журнале сделки.

        Пишется до продвижения границы исполнения, идемпотентно по минуте и
        сделке. Вместе с минутой сохраняются действовавшие стоп и цели — по ним
        позже оценивается поздно пришедшая свеча (решение владельца 13.10.2026).
        ``instrument_ids`` — ключ инструмента или все его псевдонимы журнала.
        """
        ids = _instrument_ids(instrument_ids)
        rows = [(pd_timestamp_iso(minute), evidence) for minute, evidence in minutes]
        if not rows:
            return 0
        written = 0
        with self._storage.transaction() as connection:
            trades = connection.execute(
                "SELECT t.trade_id,t.side,p.confirmed_stop FROM trades t LEFT JOIN protection p ON p.trade_id=t.trade_id "
                f"WHERE t.instrument_id IN ({','.join('?' * len(ids))}) AND t.{self._OPEN_PHASES_SQL}", ids).fetchall()
            for trade_id, side, stop in trades:
                targets = [row[0] for row in connection.execute(
                    "SELECT price FROM targets WHERE trade_id=? ORDER BY target_index", (trade_id,))]
                for minute, evidence in rows:
                    payload = {"minute": minute, "evidence": evidence, "side": side, "stop": stop, "targets": targets,
                               "reason": "source-absent-minute"}
                    event_id = f"source-absent:{trade_id}:{minute}"
                    cursor = connection.execute(
                        "INSERT OR IGNORE INTO events(event_id,trade_id,event_type,payload_json,occurred_at) VALUES(?,?,?,?,?)",
                        (event_id, trade_id, "MARKET_DATA_SOURCE_ABSENT",
                         json.dumps(payload, sort_keys=True), as_aware(observed_at).isoformat()))
                    written += cursor.rowcount
                    if cursor.rowcount:
                        self._traces.record_in_transaction(connection, calculation_trace(
                            "execution.source_absent_minute",
                            inputs={"minute": MeasuredValue(minute, "utc_minute"),
                                    "evidence": MeasuredValue(evidence, "coverage_evidence"),
                                    "side": MeasuredValue(side, "side"),
                                    "stop": MeasuredValue(stop, "price"),
                                    "targets": MeasuredValue(targets, "price")},
                            result=MeasuredValue("skipped", "execution"),
                            reason="source-absent-minute",
                            formula="минута без свечи у источника после всех проверок: без стопа, тейка и переоценки",
                            links=TraceLinks(trade_id=trade_id, event_id=event_id)))
        if written:
            log.warning("Исполнение %s прошло минут без свечи у источника: %d", ids[0], len(rows))
        return written

    def record_late_candle(self, instrument_ids, minute, ohlc, *, observed_at):
        """Свеча минуты, пройденной исполнением как «у источника нет»: факты не меняются.

        В журнал пишется позднее поступление и признак возможного касания
        стопа или цели, действовавших в момент пропуска.
        """
        ids = _instrument_ids(instrument_ids)
        stamp = pd_timestamp_iso(minute)
        open_price, high, low, close = (Decimal(str(value)) for value in ohlc)
        written = 0
        with self._storage.transaction() as connection:
            skipped = connection.execute(
                "SELECT e.trade_id,e.payload_json FROM events e JOIN trades t ON t.trade_id=e.trade_id "
                f"WHERE e.event_type='MARKET_DATA_SOURCE_ABSENT' AND t.instrument_id IN ({','.join('?' * len(ids))}) "
                "AND e.event_id LIKE ?", (*ids, f"source-absent:%:{stamp}")).fetchall()
            for trade_id, payload_json in skipped:
                payload = json.loads(payload_json)
                stop = None if payload.get("stop") is None else Decimal(payload["stop"])
                targets = [Decimal(value) for value in payload.get("targets") or ()]
                buy = payload.get("side") == "BUY"
                touched_stop = stop is not None and (low <= stop if buy else high >= stop)
                touched_target = any((high >= target if buy else low <= target) for target in targets)
                reason = ("late-candle-touched-stop" if touched_stop
                          else "late-candle-touched-target" if touched_target else "late-candle")
                event_id = f"late-candle:{trade_id}:{stamp}"
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO events(event_id,trade_id,event_type,payload_json,occurred_at) VALUES(?,?,?,?,?)",
                    (event_id, trade_id, "MARKET_DATA_LATE_CANDLE",
                     json.dumps({"minute": stamp, "open": str(open_price), "high": str(high), "low": str(low),
                                 "close": str(close), "touched_stop": touched_stop, "touched_target": touched_target,
                                 "reason": reason}, sort_keys=True), as_aware(observed_at).isoformat()))
                written += cursor.rowcount
                if cursor.rowcount:
                    self._traces.record_in_transaction(connection, calculation_trace(
                        "execution.late_candle",
                        inputs={"minute": MeasuredValue(stamp, "utc_minute"),
                                "high": MeasuredValue(high, "price"), "low": MeasuredValue(low, "price"),
                                "side": MeasuredValue(payload.get("side"), "side"),
                                "stop": MeasuredValue(stop, "price"), "targets": MeasuredValue(targets, "price")},
                        result=MeasuredValue({"touched_stop": touched_stop, "touched_target": touched_target}, "flag"),
                        reason=reason,
                        formula="BUY: low <= стоп, high >= цель; SELL: high >= стоп, low <= цель; факты не меняются",
                        links=TraceLinks(trade_id=trade_id, event_id=event_id)))
                if cursor.rowcount and (touched_stop or touched_target):
                    log.warning("Поздняя свеча %s %s могла задеть %s сделки %s; исполнение не переигрывается",
                                ids[0], stamp, "стоп" if touched_stop else "цель", trade_id)
        return written

    def observe_bars(self, prices, bar_times, *, timeframe="1m", gap_before=False):
        """Journal closed holding bars directly, independently of notifications."""
        with self._storage.transaction() as connection:
            return sum(observe_bar(connection, instrument, bar_times[instrument], bar,
                                   timeframe=timeframe, gap_before=gap_before)
                       for instrument, bar in prices.items() if instrument in bar_times)

    def _risk_trades(self) -> tuple[RiskTrade, ...]:
        return self._budget_state(self._storage.connection).trades

    @staticmethod
    def _owned_trade(recovered, assignment_id: str) -> RecoveredTrade | None:
        for trade in recovered:
            if trade.plan.assignment_id == assignment_id and trade.state.phase not in _TERMINAL:
                return trade
        return None

    @staticmethod
    def _validate_phase(action: TradeAction, phase: TradePhase) -> None:
        if isinstance(action, OpenTrade):
            allowed = phase is TradePhase.PLANNED
        elif isinstance(action, AddToTrade):
            allowed = phase in {TradePhase.OPEN, TradePhase.BUILDING}
        elif isinstance(action, CancelEntry):
            allowed = phase is TradePhase.ENTRY_PENDING or (action.reason == "contract-rollover" and phase in _MANAGEABLE)
        else:
            allowed = phase in _MANAGEABLE
        if not allowed:
            raise ValueError(f"action {type(action).__name__} is invalid in phase {phase}")

    def _insert_action(self, connection, action: TradeAction, now: str) -> None:
        payload = _action_payload(action)
        self._enqueued_at[action.command_id] = as_aware(self._clock.now())
        connection.execute(
            "INSERT INTO outbox VALUES (?, ?, ?, 'PENDING', ?, NULL)",
            (action.command_id, action.trade_id, json.dumps(payload, sort_keys=True), now),
        )
        quantity = action.quantity if isinstance(action, (OpenTrade, AddToTrade, ReduceTrade)) else 1
        if isinstance(action, CloseTrade):
            row = connection.execute(
                "SELECT quantity FROM positions WHERE trade_id = ?", (action.trade_id,)
            ).fetchone()
            if row is None or row[0] <= 0:
                raise ValueError("cannot close a trade without an open quantity")
            quantity = row[0]
        requested_price = (
            str(action.stop_price) if isinstance(action, MoveStop)
            else str(action.limit_price) if isinstance(action, (OpenTrade, AddToTrade, CloseTrade))
            and action.limit_price is not None
            else None
        )
        action_type = {
            OpenTrade: "OPEN",
            AddToTrade: "ADD",
            ReduceTrade: "REDUCE",
            CloseTrade: "CLOSE",
            MoveStop: "MOVESTOP",
            CancelEntry: "CANCEL",
        }[type(action)]
        if isinstance(action, ReduceTrade) and action.target_id:
            action_type = f"TARGET:{action.target_id}"
        connection.execute(
            "INSERT INTO orders VALUES (?, ?, ?, ?, 'PENDING', ?, 0, ?, ?, ?)",
            (action.command_id, action.trade_id, action.command_id, action_type, quantity,
             requested_price, now, now),
        )

    def _reserve(self, connection, candidate, risk_budget, margin_budget, now: str) -> None:
        if candidate is None:
            return
        if risk_budget is None or margin_budget is None:
            raise ValueError("reservation requires risk and margin budgets")
        state = self._budget_state(connection)
        used_risk, used_margin = state.used_risk, self._margin_in_use(state)
        risk_budget = min(risk_budget, state.limit)
        margin_budget = min(margin_budget, state.base)
        if used_risk + candidate.risk_amount > risk_budget:
            code = "risk-budget"
        elif used_margin + candidate.margin_amount > margin_budget:
            code = "margin-committed-by-pending-orders" if state.pending_margin > 0 else "margin-budget"
        else:
            code = None
        if code is not None:
            self._log_budget_rejection(
                code,
                used_risk=used_risk,
                candidate_risk=candidate.risk_amount,
                risk_budget=risk_budget,
                used_margin=used_margin,
                candidate_margin=candidate.margin_amount,
                margin_budget=margin_budget,
            )
            raise ReservationRejected(
                code,
                used_risk=used_risk,
                candidate_risk=candidate.risk_amount,
                risk_budget=risk_budget,
                used_margin=used_margin,
                candidate_margin=candidate.margin_amount,
                margin_budget=margin_budget,
            )
        connection.execute(
            "INSERT INTO reservations VALUES (?, ?, ?, ?, ?, ?, ?, 'ACTIVE', ?, ?)",
            (candidate.reservation_id, candidate.trade_id, candidate.order_id,
             str(candidate.risk_amount), str(candidate.margin_amount), str(candidate.risk_amount),
             str(candidate.margin_amount), now, now),
        )

    def _ensure_account(self, connection, now: str) -> None:
        connection.execute(
            "INSERT OR IGNORE INTO account VALUES (1, ?, ?, '0', '0', '0', ?)",
            (str(self._initial_balance), str(self._initial_balance), now),
        )

    def _confirm_stop(self, event: ExecutionEvent) -> bool:
        if event.reason == "next-bar":
            return False  # Request acceptance; simulator protection is not active yet.
        with self._storage.transaction() as connection:
            row = connection.execute(
                "SELECT requested_price FROM orders WHERE command_id = ? AND action_type = 'MOVESTOP'",
                (event.command_id,),
            ).fetchone()
            if row is not None:
                old = connection.execute("SELECT confirmed_stop FROM protection WHERE trade_id=?",
                                         (event.trade_id,)).fetchone()[0]
                connection.execute(
                    "UPDATE protection SET confirmed_stop=?, pending_stop=NULL, confirmed_order_id=?, "
                    "pending_command_id=NULL, updated_at=? WHERE trade_id=?",
                    (row[0], event.order_id, event.timestamp.isoformat(), event.trade_id),
                )
                connection.execute(
                    "UPDATE trades SET state_revision = state_revision + 1, updated_at = ? WHERE trade_id = ?",
                    (event.timestamp.isoformat(), event.trade_id),
                )
                payload = json.loads(connection.execute("SELECT payload_json FROM events WHERE event_id=?",
                                                        (event.execution_id,)).fetchone()[0])
                payload["confirmed_stop"] = {"old": old, "new": row[0], "effective_at": event.timestamp.isoformat()}
                connection.execute("UPDATE events SET payload_json=? WHERE event_id=?",
                                   (json.dumps(payload, sort_keys=True), event.execution_id))
                return True
        return False


def _profile_payload(plan: TradePlan) -> dict[str, object]:
    return {
        "name": plan.profile.name,
        "version": plan.profile.version,
        "parameters": _json_value(dict(plan.profile.parameters)),
    }


def _plan_payload(plan: TradePlan) -> dict[str, object]:
    return {
        "reference_entry": str(plan.reference_entry), "stop_price": str(plan.stop_price),
        "targets": [
            {"target_id": target.target_id, "share": str(target.share), "price": str(target.price),
             "initial_step": str(target.initial_step), "price_basis": str(target.price_basis)}
            for target in plan.targets
        ],
        "timeframe": plan.timeframe,
        "stop_basis": str(plan.stop_basis),
        "economics": _economics_payload(plan.economics),
        "algorithm_version": plan.algorithm_version,
        "entry_order_type": str(plan.entry_order_type),
        "requested_quantity": plan.requested_quantity,
        "price_step": None if plan.price_step is None else str(plan.price_step),
        "cost_snapshot": None if plan.cost_snapshot is None else {
            "commission": str(plan.cost_snapshot.commission), "slippage": str(plan.cost_snapshot.slippage),
        },
        "admission_snapshot": _json_value(plan.admission_snapshot),
        # Срок стоп-входа (add-cluster-reversal-strategy) — только у плана со сроком: прежние планы без изменений.
        **({} if plan.entry_expires_at is None else {"entry_expires_at": plan.entry_expires_at.isoformat()}),
    }


def _economics_payload(economics: PlanEconomics | None) -> dict[str, object] | None:
    """Денежное представление плана в том же виде, в каком его читает журнал."""
    if economics is None:
        return None
    return {
        "quantity": economics.quantity,
        "risk_amount": str(economics.risk_amount),
        "reward_amount": None if economics.reward_amount is None else str(economics.reward_amount),
        "costs_amount": str(economics.costs_amount),
        "payoff_ratio": None if economics.payoff_ratio is None else str(economics.payoff_ratio),
        "fixed_reward_amount": None if economics.fixed_reward_amount is None else str(economics.fixed_reward_amount),
        "fixed_quantity": economics.fixed_quantity,
        "target_quantities": dict(economics.target_quantities),
        "slippage_amount": str(economics.slippage_amount),
    }


def _factor_text(value: Decimal | None) -> str | None:
    """Текстовое представление снапшота фактора контракта или ``None``."""
    return format(value, "f") if value is not None else None


def _action_payload(action: TradeAction) -> dict[str, object]:
    return action_payload(action)


def _action_from_payload(payload: dict[str, object]) -> TradeAction:
    return action_from_payload(payload)


def _json_value(value: object) -> object:
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, Mapping):
        return {key: _json_value(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [_json_value(item) for item in value]
    return value
