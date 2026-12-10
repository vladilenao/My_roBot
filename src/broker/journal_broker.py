import csv
import shutil
from collections import deque
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Optional

from src.broker.events import BrokerEvent
from src.broker.port import BrokerPort, ExecutionEvent, ExecutionStatus, FeeSource
from src.events.types import EventType
from src.logging_setup import get_logger
from src.scheduler.clock import Clock, as_clock
from src.portfolio import (
    ContractMeta,
    OrderResult,
    OrderStatus,
    PendingOrder,
    Position,
    PositionManager,
    ProtectiveOrder,
    Signal,
)
from src.trade_journal import (
    COLUMNS_RU,
    JournalEvent,
    OpType,
    TradeJournal,
    format_dt,
    parse_hhmm,
)
from src.trade_management.actions import (
    AddToTrade,
    CancelEntry,
    CloseTrade,
    MoveStop,
    OpenTrade,
    ReduceTrade,
    TradeAction,
    EntryOrderType,
)
from src.trade_management.models import TradePlan, rebase_on_average

UTC = timezone.utc
_MSK = timezone(timedelta(hours=3))

_CLOSE_REASONS = ("protective", "over_risk", "signal", "reverse")

log = get_logger(__name__)


@dataclass
class Order:
    """Живой отложенный ордер исполнения."""

    order_id: int
    position_id: str
    ticker: str
    side: str
    qty: int
    limit_price: float
    stop_price: Optional[float]
    take_profit: Optional[float]
    timeframe: str
    ts_order: datetime
    deadline: datetime
    contract: str
    risk_pct: Optional[float] = None
    risk_rub: Optional[float] = None
    source: str = ""
    status: OrderStatus = OrderStatus.NEW


@dataclass
class AddressedTrade:
    """Simulator state keyed by trade ID rather than by an instrument ticker."""

    plan: TradePlan
    revision: int = 0
    confirmed_stop: Decimal | None = None
    pending_stop: Decimal | None = None
    target_filled: dict[str, int] = field(default_factory=dict)
    entry_quantity: int = 0
    opened_bar: datetime | None = None
    last_stop_fill: Decimal | None = None
    entry_command_id: str | None = None
    average_price: Decimal | None = None
    original_plan: TradePlan = field(init=False)
    restored_increase_price: Decimal | None = None

    def __post_init__(self) -> None:
        self.original_plan = self.plan
        if not self.target_filled:
            self.target_filled = {target.target_id: 0 for target in self.plan.targets}


@dataclass(frozen=True)
class ScheduledAction:
    action: TradeAction
    submitted_at: datetime


def _next_clearing_utc(now: datetime, clearing_times_msk: list[str]) -> datetime:
    """Ближайший момент клиринга (в UTC) для `now`."""
    offsets = sorted(parse_hhmm(item) for item in clearing_times_msk)
    msk_now = now.astimezone(_MSK)
    base = datetime(msk_now.year, msk_now.month, msk_now.day, tzinfo=_MSK)
    for off in offsets:
        cand = base + off
        if cand > msk_now:
            return cand.astimezone(UTC)
    return (base + timedelta(days=1) + offsets[0]).astimezone(UTC)


def _waiting(action) -> bool:
    """Ожидающий вход: лимит или стоп-заявка (add-cluster-reversal-strategy) — ждёт цены до срока."""
    return isinstance(action, (OpenTrade, AddToTrade)) and action.order_type in (EntryOrderType.LIMIT,
                                                                                 EntryOrderType.STOP)


def _limit_exit(action) -> bool:
    """Ожидающее лимитное закрытие (add-cluster-exits-profile): ждёт касания цены до закрытия сделки."""
    return isinstance(action, CloseTrade) and action.is_limit


def _limit_exit_touched(side: str, limit: Decimal, bar) -> bool:
    """Касание лимита закрытия, включительно: закрытие LONG — ``high ≥ L``, SHORT — ``low ≤ L``."""
    _, low, high, _ = bar
    return Decimal(str(high)) >= limit if side == "BUY" else Decimal(str(low)) <= limit


def _waiting_reason(action) -> str:
    if getattr(action, "order_type", None) is EntryOrderType.STOP:
        return "stop-waiting"
    return "limit-waiting" if getattr(action, "order_type", None) is EntryOrderType.LIMIT else "next-bar"


def _entry_level(action) -> Decimal:
    return action.trigger_price if action.order_type is EntryOrderType.STOP else action.limit_price


def _at_open(action, side: str, opening: Decimal) -> bool:
    """Исполнение по открытию: лимит — открытие не хуже лимита, стоп — открытие уже за ценой срабатывания."""
    level = _entry_level(action)
    if action.order_type is EntryOrderType.STOP:
        return opening >= level if side == "BUY" else opening <= level
    return opening <= level if side == "BUY" else opening >= level


def _touched(action, side: str, bar) -> bool:
    """Касание внутри бара: лимит BUY — Low, стоп BUY — High (SELL зеркально); касание включается."""
    # Бар симулятора — (open, low, high, close).
    level, low, high = _entry_level(action), Decimal(str(bar[1])), Decimal(str(bar[2]))
    buy = side == "BUY"
    if action.order_type is EntryOrderType.STOP:
        return high >= level if buy else low <= level
    return low <= level if buy else high >= level


def _entry_deadline(trade, scheduled) -> datetime:
    """Срок ожидающего входа: срок стоп-входа плана, иначе от постановки по ТФ."""
    expires = getattr(trade.plan, "entry_expires_at", None)
    if expires is not None:
        return expires
    return scheduled.submitted_at + timedelta(seconds=_ttl_for(trade.plan.timeframe) or 86400)


def _ttl_for(timeframe: str) -> Optional[int]:
    from src.scheduler.timing import tf_period_minutes

    if not timeframe:
        return None
    minutes = tf_period_minutes(timeframe)
    if minutes <= 30:
        return 3600
    if minutes < 240:
        return 4 * 3600
    return None  # живёт до ближайшего клиринга


def stop_triggered(side: str, stop, bar: tuple[float, float, float, float]) -> tuple[bool, bool]:
    """Условие стопа на свече: (сработал, гэп через стоп на открытии). Общее у симулятора и контура на брокере."""
    open_price, low, high, _ = bar
    level = float(stop)
    triggered = low <= level if side == "BUY" else high >= level
    gap = open_price < level if side == "BUY" else open_price > level
    return triggered, gap


def _fee(pnl_rub: float) -> float:
    return round(abs(pnl_rub) * 0.001, 2)


def _pnl(side: str, avg: float, exit_price: float, qty: int, contract: ContractMeta) -> float:
    if contract.price_step <= 0:
        return round((exit_price - avg) * qty * (-1 if side == "SELL" else 1), 2)
    delta = (exit_price - avg) / contract.price_step * contract.step_cost
    return round(delta * qty * (-1 if side == "SELL" else 1), 2)


def _bar_extremes(bar: tuple[float, float, float, float] | None) -> dict[str, Decimal]:
    """Full range of the bar a fill happened on, for excursion metrics.

    Only a bar the position was actually held through carries information about
    how far it went against the trade. Outside a bar the fields stay empty
    rather than being filled with the fill price, which would make a trade that
    never dipped look as if it did.
    """
    if bar is None:
        return {}
    return {"market_low": Decimal(str(bar[1])), "market_high": Decimal(str(bar[2]))}


def _naive_utc(value: datetime) -> datetime:
    """Приводит время к единой базе naive UTC для сравнения активации заявок.

    Naive значение трактуется как уже UTC; aware — конвертируется в UTC и
    лишается пояса, чтобы сравнение не падало на смешении naive/aware.
    """
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


def _notes(timeframe: str, over_risk: bool = False, extra: str = "", source: str = "") -> str:
    parts = [extra] if extra else []
    if timeframe:
        parts.append(f"tf={timeframe}")
    if source:
        parts.append(f"source={source}")
    if over_risk:
        parts.append("over_risk=true")
    return " ".join(parts)


class JournalBroker(BrokerPort):
    """Имитированное исполнение: состояния восстановливаются из журнала сделок.

    Все изменения пишутся в `TradeJournal` append-only. Позиции, защитные стопы,
    TTL и клиринг пересчитываются на каждой закрытой свече в `track_bar`.
    """

    def __init__(
        self,
        journal: TradeJournal | None,
        manager: PositionManager,
        clearing_times_msk: list[str],
        contract_names: Optional[Mapping[str, str]] = None,
        clock: Optional[Clock] = None,
    ):
        self.journal = journal
        self.manager = manager
        self._clock = as_clock(clock)
        self.clearing_times_msk = list(clearing_times_msk)
        self._orders: dict[int, Order] = {}
        self._events: deque[BrokerEvent] = deque()
        self._last_clearing_check: Optional[datetime] = None
        self._contracts: dict[str, ContractMeta] = {}
        self._names: dict[str, str] = dict(contract_names or {})
        self._command_events: dict[str, ExecutionEvent] = {}
        self._addressed_events: list[ExecutionEvent] = []
        self._addressed_trades: dict[str, AddressedTrade] = {}
        self._scheduled_actions: list[ScheduledAction] = []
        self._processing_due: list[ScheduledAction] = []
        self._recovery_guard_closes: set[str] = set()
        self._processed_addressed_bars: set[tuple[str, datetime]] = set()
        self.increase_allowed = None
        # Addressed SQLite runtime starts with no CSV-derived state. Legacy CSV
        # callers retain their explicit replay path below.
        if journal is not None:
            self.load_state()

    # ——— Порт ———

    def register_trade(self, plan: TradePlan) -> None:
        """Register the immutable details required to execute a trade command."""
        existing = self._addressed_trades.get(plan.trade_id)
        if existing is not None and existing.plan != plan:
            if existing.entry_quantity:
                # The position is live here and its prices are quoted from the
                # average it actually holds; the durable plan is the one it was
                # admitted on. Neither is wrong, so the live view wins.
                return
            raise ValueError(f"trade {plan.trade_id!r} is already registered with another plan")
        self._addressed_trades.setdefault(plan.trade_id, AddressedTrade(plan))

    def resume_trade(self, recovered: object) -> None:
        """Восстановить живое состояние защиты открытой сделки после рестарта.

        Вызывается из ``TradeManager.restore``: для сделки, впервые
        зарегистрированной в этом процессе, возвращается позиция, активный стоп,
        состояние целей и ревизия из durable-снимка, чтобы сопровождение
        (защитный стоп по закрытым барам) и проверки менеджера продолжали
        работать. Сделки, уже живые в этом процессе (``revision != 0`` или
        исполненная позиция), решением не перезаписываются.
        """
        plan = getattr(recovered, "plan", None)
        state = getattr(recovered, "state", None)
        if plan is None or state is None:
            return
        trade = self._addressed_trades.get(plan.trade_id)
        if trade is None or trade.revision != 0 or trade.entry_quantity != 0:
            return
        if state.quantity <= 0 or state.average_price is None:
            self._resume_pending_increases(trade, recovered)
            return
        active_stop = state.confirmed_stop or plan.stop_price
        trade.confirmed_stop = active_stop
        trade.entry_quantity = getattr(recovered, "entry_quantity", None) or state.quantity
        trade.revision = state.state_revision
        trade.opened_bar = None
        if plan.algorithm_version == "economics-v2":
            trade.opened_bar = getattr(recovered, "last_increase_at", None)
            trade.restored_increase_price = getattr(recovered, "last_increase_price", None)
            observed = getattr(recovered, "last_observed_bar", None)
            if observed is not None:
                self._processed_addressed_bars.add((plan.instrument_id, _naive_utc(observed)))
        trade.average_price = state.average_price
        trade.plan = rebase_on_average(plan, state.average_price)
        trade.plan = replace(trade.plan, targets=tuple(
            replace(t, price=state.target_prices.get(t.target_id, t.price)) for t in trade.plan.targets
        ))
        for target_id, filled in (getattr(recovered, "target_filled", None) or {}).items():
            if target_id in trade.target_filled:
                trade.target_filled[target_id] = filled
        self.manager.positions[plan.trade_id] = Position(
            position_id=plan.trade_id,
            ticker=plan.instrument_id,
            side=plan.side,
            qty=state.quantity,
            avg_price=float(state.average_price),
            stop_price=float(active_stop),
            take_profit=None,
            ts_entry=plan.created_at,
        )
        self._resume_pending_increases(trade, recovered)
        for pending in getattr(recovered, "pending_stops", ()):
            if pending.action.command_id not in self._command_events:
                self._scheduled_actions.append(ScheduledAction(pending.action, pending.submitted_at))
                self._command_events[pending.action.command_id] = self._command_outcome(pending.action, pending.submitted_at, ExecutionStatus.ACK, "next-bar")
                trade.pending_stop = pending.action.stop_price
        for pending in getattr(recovered, "pending_exits", ()):
            if pending.action.command_id not in self._command_events:
                self._scheduled_actions.append(ScheduledAction(pending.action, pending.submitted_at))
                self._command_events[pending.action.command_id] = self._command_outcome(pending.action, pending.submitted_at, ExecutionStatus.ACK, "next-bar")

    def resume_gap_entry_guard_close(self, recovered: object, action: CloseTrade) -> bool:
        """Allow only the persisted pre-REJECTED guard-close after restart.

        The trade snapshot has revision N+1 because the slippage guard marked
        it REJECTED after queuing its close at N. TradeManager has already
        proven the durable fill/trace/order origin before this narrow marker is
        installed; arbitrary stale closes cannot create it.
        """
        plan = getattr(recovered, "plan", None)
        state = getattr(recovered, "state", None)
        trade = None if plan is None else self._addressed_trades.get(plan.trade_id)
        if (
            plan is None or state is None or trade is None
            or action.trade_id != plan.trade_id
            or action.state_revision + 1 != state.state_revision
            or action.reason != "gap-entry"
            or not action.command_id.startswith(f"{plan.trade_id}:gap-entry:")
            or state.quantity <= 0
            or trade.revision != state.state_revision
        ):
            return False
        self._recovery_guard_closes.add(action.command_id)
        return True

    def has_recovery_guard_close(self, action: TradeAction) -> bool:
        return isinstance(action, CloseTrade) and action.command_id in self._recovery_guard_closes

    def _resume_pending_increases(self, trade: AddressedTrade, recovered: object) -> None:
        scheduled = {s.action.command_id for s in self._scheduled_actions}
        for pending in getattr(recovered, "pending_increases", ()):
            action = pending.action
            if action.command_id in scheduled or action.command_id in self._command_events:
                continue
            if isinstance(action, OpenTrade):
                trade.entry_command_id = action.command_id
            self._scheduled_actions.append(ScheduledAction(action, pending.submitted_at))
            self._command_events[action.command_id] = self._command_outcome(
                action, pending.submitted_at, ExecutionStatus.ACK, _waiting_reason(action),
            )

    def trade_state(self, trade_id: str) -> AddressedTrade | None:
        """Return simulator state for tests and the orchestration boundary."""
        return self._addressed_trades.get(trade_id)

    def submit(self, action: TradeAction, now: datetime) -> ExecutionEvent:
        """Execute an addressed command against its owning trade only.

        Entries, stop changes, and signal exits activate on the next processed
        bar. Target reductions remain immediate commands because their price is
        supplied by the target plan rather than a closing-bar signal.
        """
        previous = self._command_events.get(action.command_id)
        if previous is not None:
            return previous
        trade = self._addressed_trades.get(action.trade_id)
        if trade is None:
            event = self._command_outcome(action, now, ExecutionStatus.REJECT, "unknown-trade")
        elif action.state_revision != trade.revision and not self.has_recovery_guard_close(action):
            event = self._command_outcome(action, now, ExecutionStatus.REJECT, "stale-state-revision")
        elif isinstance(action, (OpenTrade, AddToTrade)) and trade.plan.algorithm_version == "economics-v2" and not _waiting(action):
            event = self._command_outcome(action, now, ExecutionStatus.REJECT, "limit-entry-required")
        elif isinstance(action, (OpenTrade, AddToTrade, MoveStop, CloseTrade)) or (
            isinstance(action, ReduceTrade) and action.target_id is None
        ):
            if isinstance(action, OpenTrade):
                trade.entry_command_id = action.command_id
            if _limit_exit(action):
                # У сделки не больше одного ожидающего лимитного закрытия: новое заменяет прежнее.
                self._cancel_limit_exits(trade, now, "exit-limit-replaced")
            self._scheduled_actions.append(ScheduledAction(action, now))
            event = self._command_outcome(action, now, ExecutionStatus.ACK,
                                          "limit-waiting" if _limit_exit(action) else "next-bar")
        else:
            event = self._execute_action(trade, action, now)
        self._command_events[action.command_id] = event
        return event

    def _execute_action(
        self, trade: AddressedTrade, action: TradeAction, now: datetime, fill_price: Decimal | None = None,
        bar: tuple[float, float, float, float] | None = None,
    ) -> ExecutionEvent:
        plan = trade.plan
        position = self.manager.positions.get(action.trade_id)
        if isinstance(action, CancelEntry):
            pending = [s for s in self._scheduled_actions if s.action.trade_id == action.trade_id
                       and isinstance(s.action, (OpenTrade, AddToTrade))]
            if position is not None and position.qty and not pending:
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "trade-already-open")
            self._cancel_increases(trade, now, action.reason)
            if position is None or not position.qty:
                trade.revision += 1
            return self._command_outcome(action, now, ExecutionStatus.CANCEL, action.reason)
        if isinstance(action, MoveStop):
            if position is None or position.qty == 0:
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
            trade.pending_stop = action.stop_price
            # ACK is the simulated broker confirmation; never claim a pending stop is active.
            position.stop_price = float(action.stop_price)
            trade.confirmed_stop = action.stop_price
            trade.pending_stop = None
            trade.revision += 1
            return replace(self._command_outcome(action, now, ExecutionStatus.ACK, action.reason),
                           execution_id=f"{action.command_id}:stop-active:{_naive_utc(now).isoformat()}")
        if isinstance(action, (OpenTrade, AddToTrade)):
            quantity = action.quantity
            if quantity <= 0:
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "quantity-non-positive")
            if isinstance(action, OpenTrade) and position is not None and position.qty and not (
                _waiting(action) and trade.entry_command_id == action.command_id
            ):
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "trade-already-open")
            if isinstance(action, AddToTrade) and (position is None or position.qty == 0):
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
            if position is None:
                price = fill_price or plan.reference_entry
                position = Position(
                    position_id=plan.trade_id, ticker=plan.instrument_id, side=plan.side,
                    qty=quantity, avg_price=float(price),
                    stop_price=float(plan.stop_price), take_profit=None, ts_entry=now,
                )
                self.manager.positions[plan.trade_id] = position
            else:
                price = fill_price or plan.reference_entry
                previous_quantity = position.qty
                position.apply_fill(float(price), quantity)
                if trade.average_price is not None:
                    trade.average_price = (trade.average_price * previous_quantity + price * quantity) / (previous_quantity + quantity)
            # A fill sets the average the position is actually held at, so the
            # targets and stop that follow it must be quoted from that average
            # rather than from the price the trade was admitted on.
            if trade.average_price is None:
                trade.average_price = price
            rebased = rebase_on_average(trade.original_plan if plan.algorithm_version == "economics-v2" else trade.plan,
                                       trade.average_price)
            if plan.algorithm_version == "economics-v2":
                previous_targets = {t.target_id: t for t in trade.plan.targets}
                rebased = replace(rebased, targets=tuple(previous_targets[t.target_id]
                    if trade.target_filled.get(t.target_id, 0) else t for t in rebased.targets))
            trade.plan = rebased
            trade.entry_quantity += quantity
            # The initial stop is active only after the entry fill is confirmed.
            trade.confirmed_stop = (
                max(trade.confirmed_stop, trade.plan.stop_price) if plan.side == "BUY"
                else min(trade.confirmed_stop, trade.plan.stop_price)
            ) if trade.confirmed_stop is not None and plan.algorithm_version == "economics-v2" else trade.plan.stop_price
            position.stop_price = float(trade.confirmed_stop)
            trade.revision += 1
            event = self._command_fill(action, now, quantity, price, bar)
            if _waiting(action):
                kind = "limit" if action.order_type is EntryOrderType.LIMIT else "stop"
                event = replace(event, execution_id=f"{action.command_id}:{kind}-fill:{_naive_utc(now).isoformat()}:{trade.entry_quantity}")
            return event
        if isinstance(action, (ReduceTrade, CloseTrade)):
            if position is None or position.qty == 0:
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
            quantity = position.qty if isinstance(action, CloseTrade) else action.quantity
            if quantity <= 0 or quantity > position.qty:
                return self._command_outcome(action, now, ExecutionStatus.REJECT, "quantity-exceeds-trade-remainder")
            target_id = action.target_id if isinstance(action, ReduceTrade) else None
            if target_id is not None:
                if target_id not in trade.target_filled:
                    return self._command_outcome(action, now, ExecutionStatus.REJECT, "unknown-target")
                if quantity > self._target_remaining(trade, target_id):
                    return self._command_outcome(action, now, ExecutionStatus.REJECT, "quantity-exceeds-target-remainder")
                trade.target_filled[target_id] += quantity
            position.reduce(quantity)
            if position.qty == 0:
                self.manager.positions.pop(plan.trade_id, None)
                trade.confirmed_stop = None
            trade.revision += 1
            price = fill_price or next(
                (target.price for target in plan.targets if target.target_id == target_id), plan.reference_entry
            )
            return self._command_fill(action, now, quantity, price, bar)
        return self._command_outcome(action, now, ExecutionStatus.REJECT, "unsupported-command")

    @staticmethod
    def _target_remaining(trade: AddressedTrade, target_id: str) -> int:
        """Allocate target shares from confirmed entries; the last target gets rounding remainder."""
        targets = trade.plan.targets
        if trade.plan.algorithm_version == "economics-v2":
            from src.trade_management.profiles.rules import allocate_target_quantities
            allocations = allocate_target_quantities(trade.entry_quantity, targets,
                retain_remainder_for_trailing=trade.plan.profile.kind == "atr_trend")
            planned = next((a.quantity for a in allocations.targets if a.target_id == target_id), 0)
            return max(0, planned-trade.target_filled[target_id])
        allocated = 0
        for index, target in enumerate(targets):
            planned = (
                trade.entry_quantity - allocated
                if index == len(targets) - 1
                else int(trade.entry_quantity * target.share)
            )
            allocated += planned
            if target.target_id == target_id:
                return planned - trade.target_filled[target_id]
        return 0

    @staticmethod
    def _command_outcome(action: TradeAction, now: datetime, status: ExecutionStatus, reason: str) -> ExecutionEvent:
        execution_id = f"{action.command_id}:{status.value}"
        if status is ExecutionStatus.CANCEL:
            r = (reason or "cancel").replace(":", "-")
            execution_id = f"cancel:{action.trade_id}:{r}:{action.command_id}"
        return ExecutionEvent(
            execution_id=execution_id, order_id=action.command_id,
            command_id=action.command_id, trade_id=action.trade_id, status=status,
            filled_quantity=0, price=None, fee=Decimal("0"), timestamp=now, reason=reason,
            fee_source=FeeSource.UNKNOWN,
        )

    def _command_fill(
        self, action: TradeAction, now: datetime, quantity: int, price: Decimal,
        bar: tuple[float, float, float, float] | None = None,
    ) -> ExecutionEvent:
        plan = self._addressed_trades[action.trade_id].plan
        current = plan.algorithm_version == "economics-v2" and plan.cost_snapshot is not None
        increase = isinstance(action, (OpenTrade, AddToTrade))
        reference = action.limit_price if increase else getattr(action, "reference_price", None)
        reference_kind = "signal" if increase else "limit-exit" if _limit_exit(action) else "market-exit"
        if _limit_exit(action) and reference is None:
            reference = action.limit_price      # ориентир лимитного закрытия — его цена
        if isinstance(action, ReduceTrade) and action.target_id is not None:
            reference = next(t.price for t in plan.targets if t.target_id == action.target_id)
            reference_kind = "target"
        return ExecutionEvent(
            execution_id=f"{action.command_id}:fill", order_id=action.command_id,
            command_id=action.command_id, trade_id=action.trade_id, status=ExecutionStatus.FILL,
            filled_quantity=quantity, price=price,
            fee=plan.cost_snapshot.commission * quantity if current else Decimal(0),
            fee_source=FeeSource.CONFIGURED if current else FeeSource.UNKNOWN,
            timestamp=now, reason=action.reason,
            reference_price=reference, reference_kind=reference_kind,
            order_side=plan.side if increase else ("SELL" if plan.side == "BUY" else "BUY"),
            slippage_source="simulated" if reference is not None else None,
            **_bar_extremes(bar),
        )

    def _pv_fill(self, trade: AddressedTrade, now: datetime, quantity: int, price: Decimal, *,
                 kind: str, target_id: str | None = None,
                 reference_price: Decimal | None = None,
                 bar: tuple[float, float, float, float] | None = None) -> ExecutionEvent:
        """Исполнение защитного закрытия с детерминированным (сделка, бар) id.

        ``kind`` — ``stop`` (стоп) либо ``tp`` (исполненная цель). Идентификаторы
        строятся из сделки, вида, цели (для целей) и времени бара, поэтому
        повторная доставка по тому же бару воспроизводится и не задваивает
        объёмы.
        """
        command_id = f"{trade.plan.trade_id}:pv:{kind}"
        if target_id is not None:
            command_id += f":{target_id}"
        command_id += f":{_naive_utc(now).isoformat()}"
        return ExecutionEvent(
            execution_id=f"{command_id}:fill", order_id=command_id, command_id=command_id,
            trade_id=trade.plan.trade_id, status=ExecutionStatus.FILL, filled_quantity=quantity,
            price=price,
            fee=trade.plan.cost_snapshot.commission * quantity if trade.plan.algorithm_version == "economics-v2" else Decimal(0),
            fee_source=FeeSource.CONFIGURED if trade.plan.algorithm_version == "economics-v2" else FeeSource.UNKNOWN,
            reference_price=reference_price, reference_kind="stop" if kind == "stop" else "target",
            order_side="SELL" if trade.plan.side == "BUY" else "BUY",
            slippage_source="simulated" if reference_price is not None else None, timestamp=now,
            reason=f"tp:{target_id}" if kind == "tp" else "protective",
            **_bar_extremes(bar),
        )

    def set_names(self, names: Optional[Mapping[str, str]]) -> None:
        """Отображение тикер -> короткое имя (NG-10.26) для пользовательских файлов/сообщений."""
        if names:
            self._names.update(names)

    def _display(self, ticker: str) -> str:
        """Short contract name for user-visible rows and messages."""
        return self._names.get(ticker) or "контракт не указан"

    def load_state(self) -> None:
        self._orders = {}
        for order_id, restored in self.manager.pending.items():
            ts = restored.ts_order
            deadline = ts + timedelta(seconds=restored.ttl) if restored.ttl else _next_clearing_utc(ts, self.clearing_times_msk)
            self._orders[order_id] = Order(
                order_id=order_id,
                position_id=restored.position_id,
                ticker=restored.ticker,
                side=restored.side,
                qty=restored.qty,
                limit_price=restored.limit_price,
                stop_price=restored.stop_price,
                take_profit=restored.take_profit,
                timeframe=restored.timeframe,
                ts_order=ts,
                deadline=deadline,
                contract=restored.ticker,
                risk_pct=restored.risk_pct,
                risk_rub=restored.risk_rub,
            )
        for pos in self.manager.positions.values():
            ts = pos.ts_entry or self._clock.now().replace(microsecond=0)
            pos.protective = self._protective_for(pos, ts)

    def contract_for(self, ticker: str) -> Optional[ContractMeta]:
        return self._contracts.get(ticker)

    def record_rejection(self, signal: Signal, reason: str, now: datetime) -> OrderResult:
        """Фиксация отклонённой заявки в журнале без размещения ордера.

        Используется на пути дедупликации входа («один ордер на бар»): повторный
        входящий сигнал за тот же бар записывается причиной `duplicate`,
        ордер не создаётся.
        """
        return self._reject(signal, reason, now)

    def set_contracts(self, contracts: Mapping[str, ContractMeta]) -> None:
        self._contracts.update(contracts)
        for pos in self.manager.positions.values():
            pos.ticker = pos.ticker  # noop, поле фиксировано при восстановлении

    def place_order(
        self,
        signal: Signal,
        contract: ContractMeta,
        now: datetime,
        reject_reason: str = "",
    ) -> OrderResult:
        ticker = signal.ticker
        self._contracts[ticker] = contract
        if signal.qty is None or signal.qty < 1:
            return self._reject(signal, reject_reason or "qty-negative", now)
        if self.manager.has_open_for(ticker):
            return self._reject(signal, "otherexisting", now)
        if not self.manager.margin_ok(signal.qty, contract, signal.side):
            return self._reject(signal, "margin", now)

        order_id = self.journal.next_id
        ttl = _ttl_for(signal.timeframe)
        deadline = now + timedelta(seconds=ttl) if ttl else _next_clearing_utc(now, self.clearing_times_msk)
        order = Order(
            order_id=order_id,
            position_id=signal.position_id,
            ticker=ticker,
            side=signal.side,
            qty=signal.qty,
            limit_price=signal.entry_price,
            stop_price=signal.stop_price,
            take_profit=signal.take_profit,
            timeframe=signal.timeframe,
            ts_order=now,
            deadline=deadline,
            contract=ticker,
            risk_pct=signal.risk_pct,
            risk_rub=signal.risk_rub,
            source=signal.source,
        )
        row = self._order_row(order, contract, now)
        self.journal.append(row)
        self._orders[order_id] = order
        self.manager.register_order(self._pending(order))
        display = self._display(ticker)
        self._publish_event(
            EventType.ORDER_ACCEPTED,
            now,
            trade_id=signal.position_id,
            instrument=display,
            side=signal.side,
            quantity=signal.qty,
            price=signal.entry_price,
            order_id=order_id,
        )
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.NEW,
            position_id=signal.position_id,
            side=signal.side,
            qty=signal.qty,
            limit_price=signal.entry_price,
            stop_price=signal.stop_price,
            take_profit=signal.take_profit,
            reason="",
            message=f"Заявка {signal.side} {signal.qty} {display} по {signal.entry_price} размещена",
            ts_order=now,
        )

    def cancel_order(self, order_id: int, reason: str) -> OrderResult:
        order = self._orders.get(order_id)
        if order is None or order.status != OrderStatus.NEW:
            return self._noop_result("Заявка не найдена или не активна")
        order.status = OrderStatus.CANCELLED
        self._write_terminal(order, reason, now := self._clock.now().replace(microsecond=0))
        self._orders.pop(order_id, None)
        self.manager.drop_order(order_id)
        self._publish_event(
            EventType.TRADE_CANCELLED,
            now,
            trade_id=order.position_id,
            instrument=self._display(order.ticker),
            order_id=order_id,
            reason=reason,
        )
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.CANCELLED,
            position_id=order.position_id,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            take_profit=order.take_profit,
            reason=reason,
            message=f"Заявка {self._display(order.ticker)} отменена ({reason})",
            ts_order=now,
        )

    def track_bar(
        self,
        now: datetime,
        prices: Mapping[str, tuple[float, ...]],
        contracts: Mapping[str, ContractMeta],
        *, bar_times: Mapping[str, datetime] | None = None,
    ) -> list[OrderResult]:
        self.set_contracts(contracts)
        results: list[OrderResult] = []
        ohlc = {ticker: self._ohlc(values) for ticker, values in prices.items()}
        lows = {ticker: values[1] for ticker, values in ohlc.items()}
        highs = {ticker: values[2] for ticker, values in ohlc.items()}
        closes = {ticker: values[3] for ticker, values in ohlc.items()}

        self._track_addressed_bars(now, ohlc, bar_times=bar_times)

        # The addressed runtime has no legacy CSV journal or legacy orders.
        # Its positions and financial results are owned by TradeManager/SQLite.
        if self.journal is None:
            return results

        cancel_pids = self.manager.track_bar(closes, dict(self._contracts))
        for pid in cancel_pids:
            order = next((o for o in self._orders.values() if o.position_id == pid and o.status == OrderStatus.NEW), None)
            if order is not None:
                results.append(self.cancel_order(order.order_id, "risk_cap"))

        for pos in list(self.manager.positions.values()):
            if pos.position_id in self._addressed_trades:
                continue
            if pos.qty <= 0 or pos.ticker not in closes:
                continue
            low, high = lows.get(pos.ticker, closes[pos.ticker]), highs.get(pos.ticker, closes[pos.ticker])
            if pos.side == "BUY" and pos.stop_price is not None and low <= pos.stop_price:
                results.append(self.close_position(pos, pos.stop_price, now, "protective"))
            elif pos.side == "SELL" and pos.stop_price is not None and high >= pos.stop_price:
                results.append(self.close_position(pos, pos.stop_price, now, "protective"))
            elif pos.take_profit is not None and (
                (pos.side == "BUY" and high >= pos.take_profit) or (pos.side == "SELL" and low <= pos.take_profit)
            ):
                results.append(self.close_position(pos, pos.take_profit, now, "tp"))

        for order_id in list(self._orders):
            order = self._orders.get(order_id)
            if order is None or order.status != OrderStatus.NEW:
                continue
            if now >= order.deadline:
                results.append(self._expire_order(order_id, now))
                continue
            low, high = lows.get(order.ticker, closes.get(order.ticker, order.limit_price)), highs.get(order.ticker, closes.get(order.ticker, order.limit_price))
            reached = (order.side == "BUY" and low <= order.limit_price) or (order.side == "SELL" and high >= order.limit_price)
            if reached:
                results.extend(self._execute_entry(order, now))

        self._update_floating(closes)
        return results

    @staticmethod
    def _ohlc(values: tuple[float, ...]) -> tuple[float, float, float, float]:
        """Accept legacy (low, high, close) bars and explicit (open, low, high, close) bars."""
        if len(values) == 3:
            low, high, close = values
            return close, low, high, close
        if len(values) == 4:
            return values  # type: ignore[return-value]
        raise ValueError("bar must contain low/high/close or open/low/high/close")

    def _track_addressed_bars(
        self, now: datetime, ohlc: Mapping[str, tuple[float, float, float, float]],
        *, bar_times: Mapping[str, datetime] | None = None,
    ) -> None:
        """Process each addressed trade at most once for a closed OHLC bar."""
        moments = {ticker: (bar_times or {}).get(ticker, now) for ticker in ohlc}
        active_tickers = {
            ticker for ticker in ohlc
            if (ticker, _naive_utc(moments[ticker])) not in self._processed_addressed_bars
        }
        if not active_tickers:
            return
        self._processed_addressed_bars.update((ticker, _naive_utc(moments[ticker])) for ticker in active_tickers)

        due, pending = [], []
        for scheduled in self._scheduled_actions:
            trade = self._addressed_trades.get(scheduled.action.trade_id)
            is_limit = isinstance(scheduled.action, (OpenTrade, AddToTrade)) and _waiting(scheduled.action)
            moment = moments.get(trade.plan.instrument_id, now) if trade else now
            inclusive = is_limit or (trade is not None and trade.plan.algorithm_version == "economics-v2")
            eligible = _naive_utc(scheduled.submitted_at) <= _naive_utc(moment) if inclusive else _naive_utc(scheduled.submitted_at) < _naive_utc(moment)
            if trade is not None and trade.plan.instrument_id in active_tickers and eligible:
                due.append(scheduled)
            else:
                pending.append(scheduled)
        self._scheduled_actions = pending
        self._processing_due = due

        if self.increase_allowed is not None:
            for scheduled in due:
                action = scheduled.action
                trade = self._addressed_trades[action.trade_id]
                if isinstance(action, (OpenTrade, AddToTrade)) and not self.increase_allowed(
                        trade.plan.instrument_id, moments[trade.plan.instrument_id]):
                    self._cancel_increases(trade, moments[trade.plan.instrument_id], "contract-rollover")

        # A confirmed stop amendment is active at this bar's open, before its range.
        for scheduled in due:
            if isinstance(scheduled.action, MoveStop):
                trade = self._addressed_trades[scheduled.action.trade_id]
                self._execute_scheduled(trade, scheduled.action, moments[trade.plan.instrument_id])

        # For v2, known open-time events precede later intrabar extrema. A gap
        # through the active stop still wins at open; an exit cancels increases.
        open_handled = set()
        for trade in self._addressed_trades.values():
            if trade.plan.algorithm_version == "economics-v2" and trade.plan.instrument_id in active_tickers:
                opening = ohlc[trade.plan.instrument_id][0]
                self._process_addressed_stop(trade, moments[trade.plan.instrument_id], (opening, opening, opening, opening))
        for action_types in ((CloseTrade, ReduceTrade), (OpenTrade, AddToTrade)):
            for scheduled in due:
                action = scheduled.action
                trade = self._addressed_trades[action.trade_id]
                if trade.plan.algorithm_version != "economics-v2" or not isinstance(action, action_types):
                    continue
                if _limit_exit(action):
                    continue  # лимит закрытия проверяется после стопа бара
                moment, bar = moments[trade.plan.instrument_id], ohlc[trade.plan.instrument_id]
                opening = Decimal(str(bar[0]))
                if isinstance(action, (OpenTrade, AddToTrade)):
                    if self._command_events.get(action.command_id) and self._command_events[action.command_id].status is ExecutionStatus.CANCEL:
                        open_handled.add(action.command_id)
                        continue
                    if _waiting(action):
                        deadline = _entry_deadline(trade, scheduled)
                        if _naive_utc(moment) >= _naive_utc(deadline):
                            continue
                        if not _at_open(action, trade.plan.side, opening):
                            continue
                event = self._execute_scheduled(trade, action, moment, opening, bar)
                open_handled.add(action.command_id)
                if event.status in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL}:
                    if isinstance(action, (OpenTrade, AddToTrade)):
                        trade.opened_bar = None
                    else:
                        self._cancel_increases(trade, moment, "first-reduction-filled")

        # Existing protection takes priority over targets and over a signal exit.
        for trade in self._addressed_trades.values():
            if trade.plan.instrument_id in active_tickers:
                self._process_addressed_protection(trade, moments[trade.plan.instrument_id], ohlc[trade.plan.instrument_id])

        for scheduled in due:
            action = scheduled.action
            if isinstance(action, MoveStop) or action.command_id in open_handled:
                continue
            trade = self._addressed_trades.get(action.trade_id)
            if trade is None or trade.plan.instrument_id not in active_tickers:
                continue
            open_price = Decimal(str(ohlc[trade.plan.instrument_id][0]))
            bar = ohlc[trade.plan.instrument_id]
            moment = moments[trade.plan.instrument_id]
            if isinstance(action, (OpenTrade, AddToTrade)):
                if self._command_events.get(action.command_id) and self._command_events[action.command_id].status is ExecutionStatus.CANCEL:
                    continue
                at_open = True
                if _waiting(action):
                    deadline = _entry_deadline(trade, scheduled)
                    if _naive_utc(moment) >= _naive_utc(deadline):
                        event = self._command_outcome(action, deadline, ExecutionStatus.CANCEL, "entry-timeout")
                        self._command_events[action.command_id] = event
                        self._addressed_events.append(event)
                        continue
                    level = _entry_level(action)
                    at_open = _at_open(action, trade.plan.side, open_price)
                    touched = _touched(action, trade.plan.side, bar)
                    if not at_open and not touched:
                        self._scheduled_actions.append(scheduled)
                        continue
                    price = open_price if at_open else level
                else:
                    price = open_price
                event = self._execute_scheduled(trade, action, moment, price, bar)
                if event.status not in {ExecutionStatus.FILL, ExecutionStatus.PARTIAL}:
                    continue
                trade.opened_bar = None if _waiting(action) and at_open else moment
                # A newly filled entry may be stopped during its own bar, but its
                # targets cannot use high/low that occurred before that fill.
                if _waiting(action) and at_open:
                    self._process_addressed_protection(trade, moment, bar)
                else:
                    self._process_addressed_stop(trade, moment, bar)
            elif _limit_exit(action):
                self._process_limit_exit(trade, scheduled, moment, bar)
            elif isinstance(action, (CloseTrade, ReduceTrade)):
                self._execute_scheduled(trade, action, moment, open_price, bar)
        self._processing_due = []
        self._sweep_limit_exits(now)

    def _cancel_increases(self, trade: AddressedTrade, now: datetime, reason: str) -> None:
        candidates = self._scheduled_actions + self._processing_due
        for scheduled in candidates:
            action = scheduled.action
            if action.trade_id != trade.plan.trade_id or not isinstance(action, (OpenTrade, AddToTrade)):
                continue
            if self._command_events.get(action.command_id) and self._command_events[action.command_id].status in {
                ExecutionStatus.FILL, ExecutionStatus.CANCEL, ExecutionStatus.REJECT,
            }:
                continue
            event = self._command_outcome(action, now, ExecutionStatus.CANCEL, reason)
            self._command_events[action.command_id] = event
            self._addressed_events.append(event)
        self._scheduled_actions = [s for s in self._scheduled_actions if s.action.trade_id != trade.plan.trade_id
                                   or not isinstance(s.action, (OpenTrade, AddToTrade))]

    def _process_limit_exit(self, trade: AddressedTrade, scheduled: "ScheduledAction", now: datetime,
                            bar: tuple[float, float, float, float]) -> None:
        """Лимит закрытия после стопа бара: касание — весь остаток по цене лимита, иначе ждёт."""
        action = scheduled.action
        if self._command_events.get(action.command_id) and self._command_events[action.command_id].status in {
                ExecutionStatus.CANCEL, ExecutionStatus.FILL, ExecutionStatus.REJECT}:
            return
        position = self.manager.positions.get(trade.plan.trade_id)
        if position is None or position.qty == 0:
            self._cancel_limit_exit(action, now, "trade-closed")
            return
        if not _limit_exit_touched(trade.plan.side, action.limit_price, bar):
            self._scheduled_actions.append(scheduled)
            return
        self._execute_scheduled(trade, action, now, action.limit_price, bar)

    def _cancel_limit_exit(self, action: CloseTrade, now: datetime, reason: str) -> None:
        event = self._command_outcome(action, now, ExecutionStatus.CANCEL, reason)
        self._command_events[action.command_id] = event
        self._addressed_events.append(event)

    def _cancel_limit_exits(self, trade: AddressedTrade, now: datetime, reason: str) -> None:
        """Снять ожидающие лимитные закрытия сделки (замена новым лимитом или закрытие сделки)."""
        kept = []
        for scheduled in self._scheduled_actions:
            action = scheduled.action
            if action.trade_id == trade.plan.trade_id and _limit_exit(action):
                self._cancel_limit_exit(action, now, reason)
            else:
                kept.append(scheduled)
        self._scheduled_actions = kept

    def _sweep_limit_exits(self, now: datetime) -> None:
        """Сделка закрыта (стоп, рынок, цели) — её ожидающий лимит закрытия снимается ``trade-closed``."""
        closed = {scheduled.action.trade_id for scheduled in self._scheduled_actions
                  if _limit_exit(scheduled.action) and not getattr(
                      self.manager.positions.get(scheduled.action.trade_id), "qty", 0)}
        for trade_id in closed:
            trade = self._addressed_trades.get(trade_id)
            if trade is not None:
                self._cancel_limit_exits(trade, now, "trade-closed")

    def _execute_scheduled(
        self, trade: AddressedTrade, action: TradeAction, now: datetime, fill_price: Decimal | None = None,
        bar: tuple[float, float, float, float] | None = None,
    ) -> ExecutionEvent:
        accepted_limit = (isinstance(action, (OpenTrade, AddToTrade)) and _waiting(action)) or _limit_exit(action)
        accepted_v2 = (trade.plan.algorithm_version == "economics-v2" and self._command_events.get(action.command_id)
                       and self._command_events[action.command_id].status is ExecutionStatus.ACK)
        recovery_guard = self.has_recovery_guard_close(action)
        if not isinstance(action, MoveStop) and not accepted_limit and not accepted_v2 and not recovery_guard and action.state_revision != trade.revision:
            event = self._command_outcome(action, now, ExecutionStatus.REJECT, "stale-state-revision")
            self._addressed_events.append(event)
            return event
        event = self._execute_action(trade, action, now, fill_price, bar=bar)
        if recovery_guard:
            self._recovery_guard_closes.discard(action.command_id)
        if accepted_limit or trade.plan.algorithm_version == "economics-v2":
            self._command_events[action.command_id] = event
        self._addressed_events.append(event)
        return event

    def _process_addressed_protection(
        self, trade: AddressedTrade, now: datetime, bar: tuple[float, float, float, float]) -> None:
        position = self.manager.positions.get(trade.plan.trade_id)
        if position is None or position.qty == 0:
            return
        if trade.opened_bar is not None and _naive_utc(trade.opened_bar) == _naive_utc(now):
            if trade.restored_increase_price is not None and trade.restored_increase_price == Decimal(str(bar[0])):
                trade.opened_bar = None
                trade.restored_increase_price = None
            else:
                self._process_addressed_stop(trade, now, bar)
                return
        if self._process_addressed_stop(trade, now, bar):
            return
        _, low, high, _ = bar
        targets = sorted(
            trade.plan.targets,
            key=lambda target: target.price,
            reverse=trade.plan.side == "SELL",
        )
        for target in targets:
            if position.qty == 0:
                return
            reached = high >= float(target.price) if trade.plan.side == "BUY" else low <= float(target.price)
            remaining = self._target_remaining(trade, target.target_id)
            if reached and remaining > 0:
                filled = min(remaining, position.qty)
                position.reduce(filled)
                trade.target_filled[target.target_id] += filled
                trade.revision += 1
                event = self._pv_fill(
                    trade, now, filled, Decimal(str(target.price)), kind="tp",
                    target_id=target.target_id, bar=bar,
                    reference_price=target.price,
                )
                self._addressed_events.append(event)
                self._cancel_increases(trade, now, "first-reduction-filled")
                self._publish_event(
                    EventType.TARGET_HIT,
                    now,
                    trade_id=trade.plan.trade_id,
                    instrument=self._display(trade.plan.instrument_id),
                    quantity=filled,
                    price=target.price,
                    target_number=next((index for index, planned in enumerate(trade.plan.targets, 1)
                                        if planned.target_id == target.target_id), None),
                )
                if position.qty == 0:
                    self.manager.positions.pop(trade.plan.trade_id, None)
                    trade.confirmed_stop = None

    def _process_addressed_stop(self, trade: AddressedTrade, now: datetime, bar: tuple[float, float, float, float]) -> bool:
        position = self.manager.positions.get(trade.plan.trade_id)
        if position is None or position.qty == 0 or trade.confirmed_stop is None:
            return False
        open_price = bar[0]
        stop = float(trade.confirmed_stop)
        triggered, gap = stop_triggered(trade.plan.side, trade.confirmed_stop, bar)
        if not triggered:
            return False
        price = Decimal(str(open_price if gap else stop))
        quantity = position.qty
        position.reduce(quantity)
        self.manager.positions.pop(trade.plan.trade_id, None)
        trade.confirmed_stop = None
        trade.last_stop_fill = price
        trade.revision += 1
        event = self._pv_fill(trade, now, quantity, price, kind="stop", bar=bar, reference_price=Decimal(str(stop)))
        self._addressed_events.append(event)
        self._cancel_increases(trade, now, "protective")
        self._publish_event(
            EventType.STOP_HIT,
            now,
            trade_id=trade.plan.trade_id,
            instrument=self._display(trade.plan.instrument_id),
            quantity=quantity,
            price=price,
        )
        return True

    def _update_floating(self, closes: Mapping[str, float]) -> None:
        floating = 0.0
        for pos in self.manager.positions.values():
            if pos.qty <= 0 or pos.ticker not in closes:
                continue
            contract = self._contracts.get(pos.ticker)
            if contract is None:
                continue
            floating += _pnl(pos.side, pos.avg_price, closes[pos.ticker], pos.qty, contract)
        self.manager.account.set_floating_pnl(round(floating, 2))

    def run_clearing(self, now: datetime) -> list[OrderResult]:
        results: list[OrderResult] = []
        for order_id in list(self._orders):
            order = self._orders.get(order_id)
            if order is not None and order.status == OrderStatus.NEW:
                results.append(self.cancel_order(order_id, "clearing"))
        for pos in self.manager.positions.values():
            pos.protective = self._protective_for(pos, now)

        open_positions = [p for p in self.manager.positions.values() if p.qty > 0]
        self._append_snapshot(
            now,
            balance=self.manager.account.balance,
            realized=self.manager.account.realized_cycle,
            positions=len(open_positions),
            max_risk_pct=self.manager.max_risk_pct,
        )
        self.manager.account.clear()
        self._publish_event(
            EventType.CLEARING_DONE,
            now,
            balance=self.manager.account.balance,
            positions=len(open_positions),
        )
        return results

    def run_clearing_if_due(self, now: datetime) -> bool:
        if not self.clearing_times_msk:
            return False
        msk_now = now.astimezone(_MSK)
        today = datetime(msk_now.year, msk_now.month, msk_now.day, tzinfo=_MSK)
        instants = sorted((today + parse_hhmm(t) for t in self.clearing_times_msk))
        latest_passed = max((i for i in instants if i <= msk_now), default=None)
        if latest_passed is None:
            return False
        if self._last_clearing_check is not None and latest_passed.astimezone(UTC) <= self._last_clearing_check:
            return False
        self._last_clearing_check = latest_passed.astimezone(UTC)
        self.run_clearing(now)
        return True

    def drain_events(self) -> list[BrokerEvent]:
        events = list(self._events)
        self._events.clear()
        return events

    def drain_addressed_events(self) -> list[ExecutionEvent]:
        """Return the bar-time outcomes of scheduled addressed commands."""
        events = list(self._addressed_events)
        self._addressed_events.clear()
        return events

    # ——— Внутренняя логика ———

    def _protective_for(self, pos: Position, ts: datetime) -> ProtectiveOrder:
        return ProtectiveOrder(
            position_id=pos.position_id,
            ticker=pos.ticker,
            side="SELL" if pos.side == "BUY" else "BUY",
            qty=pos.qty,
            stop_price=pos.stop_price if pos.stop_price else None,
            take_profit=pos.take_profit if pos.take_profit else None,
            ts_created=ts,
        )

    def _reject(self, signal: Signal, reason: str, now: datetime) -> OrderResult:
        display = self._display(signal.ticker)
        event = JournalEvent(
            id=self.journal.next_id,
            op=OpType.CANCEL.value,
            ts=format_dt(now),
            order_id="",
            position_id=signal.position_id,
            contract=display,
            side=signal.side,
            qty=str(signal.qty or 0),
            price=_fmt(signal.entry_price),
            stop=_fmt(signal.stop_price),
            pnl_part="",
            fee="",
            deposit="",
            risk_pct=_fmt(signal.risk_pct),
            risk_rub=_fmt(signal.risk_rub),
            go="",
            reason=reason,
            notes=_notes(signal.timeframe, source=signal.source),
        )
        self.journal.append(event)
        self._publish_event(
            EventType.ORDER_REJECTED,
            now,
            trade_id=signal.position_id,
            instrument=display,
            side=signal.side,
            quantity=signal.qty or 0,
            price=signal.entry_price,
            reason=reason,
        )
        return OrderResult(
            order_id=event.id,
            status=OrderStatus.CANCELLED,
            position_id=signal.position_id,
            side=signal.side,
            qty=signal.qty or 0,
            limit_price=signal.entry_price,
            stop_price=signal.stop_price,
            take_profit=signal.take_profit,
            reason=reason,
            message=f"Сделка {signal.side} {display} отклонена ({reason})",
            ts_order=now,
        )

    def _order_row(self, order: Order, contract: ContractMeta, now: datetime) -> JournalEvent:
        """ЗАЯВКА: принятая, но не исполненная заявка (связь с ВХОД по order_id)."""
        return JournalEvent(
            id=order.order_id,
            op=OpType.ORDER.value,
            ts=format_dt(now),
            order_id=str(order.order_id),
            position_id=order.position_id,
            contract=self._display(order.ticker),
            side=order.side,
            qty=str(order.qty),
            price=_fmt(order.limit_price),
            stop=_fmt(order.stop_price),
            pnl_part="",
            fee="",
            deposit="",
            risk_pct=_fmt(order.risk_pct),
            risk_rub=_fmt(order.risk_rub),
            go=_fmt(self.manager.get_go(order.qty, contract, order.side)),
            reason="",
            notes=_notes(order.timeframe, source=order.source),
        )

    def _fill_row(
        self,
        order: Order,
        contract: ContractMeta,
        now: datetime,
        over_risk: bool = False,
        op: str = OpType.ENTRY.value,
    ) -> JournalEvent:
        """Исполнение заявки: ВХОД для новой позиции, ДОБОР — для добора."""
        return JournalEvent(
            id=self.journal.next_id,
            op=op,
            ts=format_dt(now),
            order_id=str(order.order_id),
            position_id=order.position_id,
            contract=self._display(order.ticker),
            side=order.side,
            qty=str(order.qty),
            price=_fmt(order.limit_price),
            stop=_fmt(order.stop_price),
            pnl_part="",
            fee="",
            deposit="",
            risk_pct=_fmt(order.risk_pct),
            risk_rub=_fmt(order.risk_rub),
            go=_fmt(self.manager.get_go(order.qty, contract, order.side)),
            reason="",
            notes=_notes(order.timeframe, over_risk=over_risk, source=order.source),
        )

    def _write_terminal(self, order: Order, reason: str, now: datetime) -> None:
        notes = _notes(order.timeframe, extra="expired" if reason == "ttl" else "", source=order.source)
        event = JournalEvent(
            id=self.journal.next_id,
            op=OpType.CANCEL.value,
            ts=format_dt(now),
            order_id=str(order.order_id),
            position_id=order.position_id,
            contract=self._display(order.ticker),
            side=order.side,
            qty=str(order.qty),
            price=_fmt(order.limit_price),
            stop=_fmt(order.stop_price),
            pnl_part="",
            fee="",
            deposit="",
            risk_pct=_fmt(order.risk_pct),
            risk_rub=_fmt(order.risk_rub),
            go="",
            reason=reason,
            notes=notes,
        )
        self.journal.append(event)

    def _expire_order(self, order_id: int, now: datetime) -> OrderResult:
        order = self._orders.get(order_id)
        if order is None:
            return self._noop_result("")
        order.status = OrderStatus.EXPIRED
        self._write_terminal(order, "ttl", now)
        self._orders.pop(order_id, None)
        self.manager.drop_order(order_id)
        self._publish_event(
            EventType.TRADE_CANCELLED,
            now,
            trade_id=order.position_id,
            instrument=self._display(order.ticker),
            order_id=order_id,
            reason="ttl",
        )
        return OrderResult(
            order_id=order_id,
            status=OrderStatus.EXPIRED,
            position_id=order.position_id,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            take_profit=order.take_profit,
            reason="ttl",
            message=f"Заявка {self._display(order.ticker)} истекла по TTL",
            ts_order=now,
        )

    def _execute_entry(self, order: Order, now: datetime) -> list[OrderResult]:
        contract = self._contracts.get(order.ticker)
        if contract is None:
            return [self._noop_result(f"Нет метаданных контракта для {self._display(order.ticker)}")]
        order.status = OrderStatus.FILLED
        over_risk = self._position_over_limit(order.position_id, order.qty, order.limit_price, contract)
        pos = self.manager.positions.get(order.position_id)
        is_add = pos is not None and pos.qty > 0
        if pos is None:
            pos = Position(
                position_id=order.position_id,
                ticker=order.ticker,
                side=order.side,
                qty=order.qty,
                avg_price=order.limit_price,
                stop_price=order.stop_price,
                take_profit=order.take_profit,
                ts_entry=now,
                timeframe=order.timeframe,
            )
            self.manager.positions[order.position_id] = pos
        else:
            pos.apply_fill(order.limit_price, order.qty)
        if over_risk:
            pos.mark_over_risk()
        pos.protective = self._protective_for(pos, now)

        event = self._fill_row(
            order,
            contract,
            now,
            over_risk=over_risk,
            op=OpType.ADD.value if is_add else OpType.ENTRY.value,
        )
        self.journal.append(event)
        if is_add:
            self._publish_event(
                EventType.POSITION_ADDED,
                now,
                trade_id=order.position_id,
                instrument=self._display(order.ticker),
                side=order.side,
                quantity=order.qty,
                price=order.limit_price,
            )
        self._orders.pop(order.order_id, None)
        self.manager.drop_order(order.order_id)
        display = self._display(order.ticker)
        if not is_add:
            self._publish_event(
                EventType.TRADE_OPENED,
                now,
                trade_id=order.position_id,
                instrument=display,
                side=order.side,
                quantity=order.qty,
                price=order.limit_price,
            )
        if pos.protective is not None:
            self._publish_event(
                EventType.PROTECTION_ARMED,
                now,
                trade_id=order.position_id,
                instrument=display,
                stop=order.stop_price,
                take_profit=order.take_profit,
            )
        if over_risk:
            self._publish_event(
                EventType.RISK_LIMIT_HIT,
                now,
                trade_id=order.position_id,
                instrument=display,
            )

        result = OrderResult(
            order_id=order.order_id,
            status=OrderStatus.FILLED,
            position_id=order.position_id,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            take_profit=order.take_profit,
            reason="over_risk" if over_risk else "",
            message=f"Вход {order.side} {order.qty} {self._display(order.ticker)} по {order.limit_price}",
            ts_order=now,
        )
        results = [result]
        return results

    def _position_over_limit(self, position_id: str, qty: int, price: float, contract: ContractMeta) -> bool:
        existing = self.manager.positions.get(position_id)
        total_qty = qty + (existing.qty if existing else 0)
        return contract.position_value(total_qty, price) > self.manager.over_risk_cap()

    def close_position(self, pos: Position, exit_price: float, now: datetime, reason: str) -> OrderResult:
        contract = self._contracts.get(pos.ticker)
        closed_qty = pos.qty
        pnl = _pnl(pos.side, pos.avg_price, exit_price, closed_qty, contract) if contract else 0.0
        fee = _fee(pnl)
        pnl -= fee
        self.manager.account.realize(pnl)
        event = JournalEvent(
            id=self.journal.next_id,
            op=OpType.EXIT.value if closed_qty >= pos.qty else OpType.TAKE.value,
            ts=format_dt(now),
            order_id="",
            position_id=pos.position_id,
            contract=self._display(pos.ticker),
            side="SELL" if pos.side == "BUY" else "BUY",
            qty=str(closed_qty),
            price=_fmt(exit_price),
            stop="",
            pnl_part=_fmt(pnl),
            fee=_fmt(fee),
            deposit="",
            risk_pct="",
            risk_rub="",
            go="",
            reason=reason,
            notes=_notes(pos.timeframe),
        )
        self.journal.append(event)
        display = self._display(pos.ticker)
        self._publish_event(
            EventType.TRADE_CLOSED,
            now,
            trade_id=pos.position_id,
            instrument=display,
            quantity=closed_qty,
            price=exit_price,
            pnl=pnl,
            reason=reason if reason in _CLOSE_REASONS else None,
        )
        side = pos.side
        pos.reduce(closed_qty)
        if pos.qty == 0:
            self.manager.positions.pop(pos.position_id, None)
            self.manager.drop_order_stale(pos.position_id)
        return OrderResult(
            order_id=event.id,
            status=OrderStatus.FILLED,
            position_id=pos.position_id,
            side="SELL" if side == "BUY" else "BUY",
            qty=closed_qty,
            limit_price=None,
            stop_price=pos.stop_price,
            take_profit=pos.take_profit,
            reason=reason,
            message=f"Закрытие {display} по {exit_price}, PnL {pnl:g} руб",
            ts_order=now,
        )

    def _append_snapshot(
        self,
        now: datetime,
        balance: float,
        realized: float,
        positions: int,
        max_risk_pct: float,
    ) -> None:
        event = JournalEvent(
            id=self.journal.next_id,
            op=OpType.SNAPSHOT.value,
            ts=format_dt(now),
            order_id="",
            position_id="",
            contract="",
            side="",
            qty=str(positions),
            price="",
            stop="",
            pnl_part=_fmt(realized),
            fee="",
            deposit=_fmt(balance),
            risk_pct=_fmt(max_risk_pct),
            risk_rub="",
            go="",
            reason="clearing",
            notes=f"Клиринговый снимок: {positions} позиций",
        )
        self.journal.append(event)

    def _pending(self, order: Order) -> PendingOrder:
        return PendingOrder(
            order_id=order.order_id,
            position_id=order.position_id,
            ticker=order.ticker,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            take_profit=order.take_profit,
            timeframe=order.timeframe,
            ts_order=order.ts_order,
            risk_pct=order.risk_pct,
            risk_rub=order.risk_rub,
            ttl=_ttl_for(order.timeframe),
        )

    def _publish_event(
        self,
        event_type: EventType,
        now: datetime,
        *,
        trade_id: str = "",
        instrument: str = "",
        **payload,
    ) -> None:
        """Publish a structured executor fact; wording belongs to the channel template.

        The call site picks the catalogue type because only it knows whether the
        fill opened a trade, hit a target, hit a stop or closed a position.
        """
        self._events.append(
            BrokerEvent(
                type=event_type,
                ts=now,
                trade_id=trade_id,
                instrument=instrument,
                payload=payload,
            )
        )


    def _noop_result(self, message: str) -> OrderResult:
        now = self._clock.now().replace(microsecond=0)
        return OrderResult(
            order_id=0,
            status=OrderStatus.NONE,
            position_id="",
            side="",
            qty=0,
            limit_price=None,
            stop_price=None,
            take_profit=None,
            reason="",
            message=message or "",
            ts_order=now,
        )


def _fmt(value: Optional[float]) -> str:
    return "" if value is None else repr(round(value, 6))


_OP_BY_LEGACY_STATUS: dict[str, tuple[str, ...]] = {
    "NEW": (OpType.ORDER.value,),
    "FILLED": (OpType.ENTRY.value, OpType.ADD.value, OpType.TAKE.value, OpType.EXIT.value),
    "CLEARING": (OpType.SNAPSHOT.value,),
    "CANCELLED": (OpType.CANCEL.value,),
}


def filter_rows(journal: TradeJournal, op_or_status: str) -> list[JournalEvent]:
    """Выборка строк журнала по операции («ВХОД», «ОТМЕНА»…) или легаси-статусу (NEW/FILLED/…)."""
    ops = _OP_BY_LEGACY_STATUS.get(op_or_status, (op_or_status,))
    return [e for e in journal.events() if e.op in ops]


def count_status_rows(journal: TradeJournal, op_or_status: str) -> int:
    return len(filter_rows(journal, op_or_status))


def _migrate_legacy_journal(path: Path) -> None:
    """При наличии легаси-журнала (ограниченная схема) — резервная копия .bak.

    Старые строки не переносятся: журнал начинается с чистого файла, а состояние
    восстанавливается из резервной копии вручную при необходимости.
    """
    if not path.exists():
        return
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as fh:
            header = next(csv.reader(fh), [])
    except Exception:  # битый файл — не мешаем старту
        log.warning("Легаси-журнал %s не читается, пропускаю миграцию", path)
        return
    if header == COLUMNS_RU:
        return
    backup = path.with_name(path.name + ".bak")
    shutil.copy2(path, backup)
    log.warning("Легаси-журнал %s сохранён как %s", path, backup)


def create_journal_broker(
    journal_file: str,
    initial_deposit: float,
    max_risk_pct: float,
    clearing_times_msk: list[str],
    positions_file: Optional[str] = None,
    contract_names: Optional[Mapping[str, str]] = None,
) -> JournalBroker:
    """Сборка симулятора из конфига: журнал + восстановление состояния портфеля."""
    from src.config_loader import app_dir
    from src.portfolio import PositionManager

    path = Path(app_dir()) / journal_file
    _migrate_legacy_journal(path)
    positions_path = Path(app_dir()) / positions_file if positions_file else None
    journal = TradeJournal.created_on_init(path, positions_path=positions_path)
    state = journal.replay(initial_deposit=initial_deposit)
    positions = [
        Position(
            position_id=pos.position_id,
            ticker=pos.ticker,
            side=pos.side,
            qty=pos.qty,
            avg_price=pos.avg_price,
            stop_price=pos.stop_price,
            take_profit=pos.take_profit,
            ts_entry=pos.ts_entry,
            over_risk=pos.over_risk,
            timeframe=pos.timeframe,
        )
        for pos in state.positions.values()
    ]
    pending = [
        PendingOrder(
            order_id=order.order_id,
            position_id=order.position_id,
            ticker=order.ticker,
            side=order.side,
            qty=order.qty,
            limit_price=order.limit_price,
            stop_price=order.stop_price,
            take_profit=order.take_profit,
            timeframe=order.timeframe,
            ts_order=order.ts_order,
            risk_pct=order.risk_pct,
            risk_rub=order.risk_rub,
            ttl=order.ttl,
        )
        for order in state.orders.values()
    ]
    manager = PositionManager(initial_deposit, max_risk_pct, realized=state.realized, positions=positions, pending=pending)
    return JournalBroker(journal, manager, clearing_times_msk, contract_names=contract_names)


def create_addressable_journal_broker(
    initial_deposit: float,
    clearing_times_msk: list[str],
    contract_names: Optional[Mapping[str, str]] = None,
) -> JournalBroker:
    """Create the addressed simulator without reading or creating legacy CSV state."""
    from src.portfolio import PositionManager

    return JournalBroker(
        None,
        PositionManager(initial_deposit, 0),
        clearing_times_msk,
        contract_names=contract_names,
    )
