"""``LiveBroker`` — исполнение команд ``TradeManager`` настоящими заявками (add-tinvest-orders, refactor-broker-port).

Брокер — через порты ``src.broker_contour.port``: адаптер передаёт сборка, SDK здесь неизвестен.

``submit`` отвечает сразу: ``ACK`` (принята или судьба неизвестна) либо
``REJECT``. Исполнения, подтверждённые снятия и поздние отказы приходят позже:
поток стрима пишет их в журнал заявок (``ingest``), главный поток превращает в
``ExecutionEvent`` (``drain_addressed_events``) и проводит через ``consume``.

Выходы — лимитом (design.md, решение 6): цели стоят у брокера сразу после
входа; стоп — стоп-лимит: условие по закрытой минуте проверяет контур, лимит
с запасом перевыставляется от последней цены, после исчерпания попыток —
аварийный рынок. Сигнальные выходы и закрытие идут тем же циклом.

КБ7б (add-broker-stop-entry-and-exits): вход типа ``stop`` — стоп-заявка брокера (строка входа способом
``stop``, опрос — вместе с защитными стоп-заявками); ``CloseTrade`` способом ``market`` — рыночная заявка
сразу; способом ``limit`` — лимит выхода ``exit_limit`` рядом со стоп-заявкой, как цель.
"""

from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from decimal import ROUND_CEILING, ROUND_FLOOR, ROUND_HALF_UP, Decimal
from typing import Callable, Mapping
from zoneinfo import ZoneInfo

from src.broker.journal_broker import JournalBroker, stop_triggered
from src.broker.port import BrokerPort, ExecutionEvent, ExecutionStatus, FeeSource
from src.broker_contour.port import BrokerApi, MarginLimits, OrderFailure, OrderReport
from src.broker_contour.contours import LIMIT_EXIT, ORDER_FEATURES, STOP_ENTRY
from src.broker_contour.orders import (ACCEPTED, CANCELLED, CANCELLING, FILLED, PARTIAL, REJECTED, SENDING, UNKNOWN, LedgerExecution, LedgerOrder, OrderLedger, order_key)
from src.broker_contour.stops import StopKeeping, StopLedger
from src.broker_contour.prices import (PriceBook, PriceCard, card_from_meta, entry_limit, executed_lots, exit_limit,
                                       in_band, target_limit, to_step, trade_lots, with_margin)
from src.events.event import Event
from src.events.types import EventType
from src.logging_setup import get_logger
from src.trade_management.actions import (AddToTrade, CancelEntry, CloseTrade, EntryOrderType, ExitOrderType, MoveStop,
                                          OpenTrade, ReduceTrade, TradeAction)
from src.trade_management.models import TradePlan, rebase_on_average

log = get_logger(__name__)

_STATE = {"new": ACCEPTED, "partial": PARTIAL, "fill": FILLED, "cancelled": CANCELLED, "rejected": REJECTED}
ENTRY_KINDS = ("entry", "add")
EXIT_KINDS = ("exit", "stop", "emergency", "broker_stop")
BESIDE_STOP = ("target", "exit_limit")     # лимиты рядом со стоп-заявкой на весь остаток: цели и лимит выхода
CANCEL_CONFIRM_SECS = 10
ORDER_LOST = timedelta(seconds=15)   # сколько ждать заявку с потерянным ответом, прежде чем верить, что её нет
SYNC_EVERY_SECS = 60
MINUTE = timedelta(minutes=1)
MARGIN_RETRY = timedelta(minutes=5)   # ГО не прочитано — следующая попытка не раньше (fix-margin-refresh-retry)
# Цель отклонена «торги закрыты» (fix-target-retry-closed-market): следующая попытка — в начале окна торгов
# по расписанию с запасом, без расписания — через паузу; ошибка расписания задерживает цель не дольше потолка.
CLOSED_TARGET_RETRY = timedelta(minutes=5)
CLOSED_TARGET_GRACE = timedelta(seconds=10)
CLOSED_TARGET_LONGEST = timedelta(hours=6)
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_CENT = Decimal("0.01")
_MSK = ZoneInfo("Europe/Moscow")


def fee_share(total: Decimal | None, lots: int, of: int) -> Decimal | None:
    """Доля комиссии заявки на ``lots`` из ``of`` исполненных лотов, до копейки; неизвестна — ``None``."""
    if total is None or total <= 0 or lots <= 0 or of <= 0:
        return None
    return (total * lots / of).quantize(_CENT, rounding=ROUND_HALF_UP)


@dataclass(frozen=True)
class ExitPolicy:
    offset_steps: int = 5
    requote_secs: int = 15
    attempts: int = 3
    retry_secs: int = 60
    stop_place_secs: int = 30     # стоп-заявка у брокера должна стать активной за этот срок (С4)


@dataclass
class TradeView:
    """Сделка глазами брокера: план, подтверждённый стоп, исполненные лоты и цели — только по фактам."""

    plan: TradePlan
    original_plan: TradePlan = field(init=False)
    entry_quantity: int = 0
    position: int = 0
    average: Decimal | None = None
    confirmed_stop: Decimal | None = None
    target_filled: dict[str, int] = field(default_factory=dict)
    cancel_command: str | None = None
    cancel_reason: str = ""
    entry_commands: dict[str, int] = field(default_factory=dict)   # команда входа → её лоты
    exit_limit: "ExitLimit | None" = None                          # текущий лимит выхода (CloseTrade limit)
    retired_limits: dict[str, str] = field(default_factory=dict)   # прежние команды лимита → причина CANCEL
    limit_reasons: dict[str, str] = field(default_factory=dict)    # команда лимита → причина выхода
    restored: bool = False              # позиция взята из журнала при подъёме, а не из исполнения этого процесса
    opened_at: datetime | None = None   # первое исполнение входа: стоп не проверяется по минутам раньше него

    def __post_init__(self) -> None:
        self.original_plan = self.plan
        if not self.target_filled:
            self.target_filled = {target.target_id: 0 for target in self.plan.targets}

    @property
    def exit_side(self) -> str:
        return "SELL" if self.plan.side == "BUY" else "BUY"


@dataclass(frozen=True)
class ExitLimit:
    """Лимит выхода по цене команды (add-broker-stop-entry-and-exits): заявка ``exit_limit`` рядом со стоп-заявкой."""

    command_id: str
    price: Decimal
    reason: str


@dataclass
class ExitJob:
    """Выход сделки циклом «лимит с запасом → перевыставление → аварийный рынок»."""

    job_id: str
    trade_id: str
    kind: str                         # exit — команда TradeManager · stop — условие стопа
    quantity: int | None              # None — весь остаток
    command_id: str | None = None
    base: Decimal | None = None       # цена первой заявки (стоп); дальше — последняя цена
    reference: Decimal | None = None
    reason: str = ""
    attempt: int = 0
    executed: int = 0
    retry_after: datetime | None = None
    alarmed: bool = False
    rejected_reported: bool = False
    market: bool = False              # CloseTrade способом market: рыночная заявка сразу, без перевыставлений


class LiveBroker(StopKeeping, BrokerPort):
    """Брокер контура на настоящих заявках.

    ``book`` — карточки цен, общие с адаптером; ``margin_limits`` — объём по обеспечению брокера (только у
    «Счёта»); ``fills_prefix`` — номера исполнений ``<префикс>:<сделка>`` и ``<префикс>-order:<заявка>:<лоты>``
    (у Т-Инвест ``tinvest``: номера старых баз не меняются); ``margin_every`` — как часто перечитывать ГО.
    """

    def __init__(self, api: BrokerApi, ledger: OrderLedger, *, contour: str, book: PriceBook, fills_prefix: str,
                 margin_every: timedelta, margin_limits: MarginLimits | None = None, policy: ExitPolicy = ExitPolicy(),
                 publish: Callable[[Event], None] = lambda event: None,
                 journal_has: Callable[[str], bool] = lambda execution_id: False,
                 entry_ttl: Callable[[str], int] = lambda timeframe: 3600,
                 clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 stops: StopLedger | None = None,
                 order_outcome: Callable[[bool, str], None] = lambda accepted, reason: None,
                 features: frozenset = ORDER_FEATURES):
        self._api = api
        self._margin_limits = margin_limits   # «Счёт»: объём входа не больше GetMaxLots (fix 30042)
        self._fill = f"{fills_prefix}:"              # исполнение по сделке биржи: <префикс>:<номер сделки>
        self._by_order = f"{fills_prefix}-order:"    # без сделок биржи: <префикс>-order:<заявка>:<итог lots_executed>
        self._margin_every = margin_every
        self._ledger = ledger
        ledger.clock = clock
        self._contour = contour
        self._policy = policy
        self._publish = publish
        self._journal_has = journal_has
        self._entry_ttl = entry_ttl
        self._clock = clock
        self._lock = threading.RLock()
        self._views: dict[str, TradeView] = {}
        self._resumed: set[str] = set()
        self._jobs: dict[str, ExitJob] = {}          # trade_id → активный выход
        self._queued: dict[str, list[ExitJob]] = {}  # trade_id → выходы, ждущие активного
        self._events: list[ExecutionEvent] = []
        self._emitted: set[str] = set()
        self._applied: dict[str, tuple[str, dict]] = {}   # исполнение → (сделка, что оно изменило в представлении)
        self._contracts: dict = {}
        self._book = book
        self._cards: dict[str, PriceCard] = book.cards
        self._margins: dict[str, dict] = {}
        self._margin_at: dict[str, datetime] = {}
        self._margin_retry_at: dict[str, datetime] = {}   # UID → не спрашивать ГО раньше (после отказа)
        self._names: dict[str, str] = {}
        self._keys: dict[str, str] = book.keys       # UID брокера → ключ инструмента контура (тикер или UID)
        self._last_close: dict[str, Decimal] = {}
        self._processed_bars: set[tuple[str, datetime]] = set()
        self._sync: set[str] = set()
        self._target_retry: dict[str, datetime] = {}
        self._target_alarmed: set[str] = set()       # «сделка:цель» с тревогой об отказе до успешной постановки
        self._closed_rejects: set[str] = set()       # ключи заявок, отклонённых «торги закрыты»
        # ``(ключ инструмента, now) → начало ближайшего окна торгов`` (UTC); ``None`` — окно идёт или неизвестно.
        self._order_window: Callable[[str, datetime], datetime | None] = lambda key, now: None
        self._last_sync: datetime | None = None
        self.fills_since_capital = False
        self.stream_link = "ok"
        self._order_outcome = order_outcome   # итог заявки входа и стоп-заявки — счётчик отказов (add-account-guards)
        self._features = frozenset(features)  # умения заявок контура (add-broker-stop-entry-and-exits)
        self._init_stops(stops)     # стоп у брокера (add-broker-protection); None — стоп держит контур, как на С3

    # --- карточки ---------------------------------------------------------
    def set_contracts(self, contracts: Mapping[str, object]) -> None:
        with self._lock:
            for uid, meta in contracts.items():
                self._contracts[uid] = meta
                self._cards[uid] = with_margin(card_from_meta(uid, meta), self._margins.get(uid, {}))

    def set_names(self, names: Mapping[str, str] | None) -> None:
        self._names.update(names or {})

    def set_order_window(self, provider: Callable[[str, datetime], datetime | None]) -> None:
        """Расписание инструментов контура: когда снова ставить цель после отказа «торги закрыты»."""
        self._order_window = provider

    def contract_for(self, uid: str):
        """Карточка для допуска и бюджета ``TradeManager``: ГО — из ``GetFuturesMargin``, если прочитано."""
        meta = self._contracts.get(uid)
        margin = self._margins.get(uid)
        if meta is None or not margin:
            return meta
        return replace(meta, go_buy=float(margin["go_buy"]), go_sell=float(margin["go_sell"]))

    def entry_lots_limit(self, key: str, side: str, price: Decimal) -> int | None:
        """Лоты входа, которые брокер даёт по обеспечению счёта; ``None`` — не спрашиваем или нет ответа.

        Цена — та же, что уйдёт в заявку (на сетке шага в безопасную сторону).
        Сбой запроса не запрещает вход: остаётся проверка ГО бюджета.
        """
        if self._margin_limits is None:
            return None
        card = self._card_for(key)
        if card is None:
            return None
        try:
            return int(self._margin_limits.max_lots(card.uid, side, entry_limit(card, Decimal(str(price)), side)))
        except OrderFailure as failure:
            log.warning("Лимит лотов %s у брокера не прочитан: %s", self._display(key), failure.kind)
            return None

    def refresh_margins(self, now: datetime) -> list[str]:
        """ГО фьючерсов у брокера: при допуске инструмента и раз в ``margin_every``.

        Истёкший контракт не спрашивается: брокер его уже не знает, а карточка остаётся для сделок по нему.
        Отказ откладывает следующую попытку на ``MARGIN_RETRY``, но не дальше ``margin_every``
        (fix-margin-refresh-retry: Финам 03.12 отклонял ГО истёкшего BR-12.26 дважды в секунду).
        """
        updated = []
        for uid in list(self._cards):
            card = self._card_for(uid)
            if card is None or not card.future or self._expired(uid, now):
                continue
            if uid in self._margin_at and now - self._margin_at[uid] < self._margin_every:
                continue
            if uid in self._margin_retry_at and now < self._margin_retry_at[uid]:
                continue
            try:
                margin = self._api.futures_margin(card.uid)
            except OrderFailure as failure:
                self._margin_retry_at[uid] = now + min(MARGIN_RETRY, self._margin_every)
                log.warning("ГО %s не прочитано: %s", self._display(uid), failure.kind)
                continue
            with self._lock:
                self._margins[uid] = margin
                self._margin_at[uid] = now
                self._margin_retry_at.pop(uid, None)
                self._cards[uid] = with_margin(card, margin)
            updated.append(uid)
        return updated

    def _expired(self, uid: str, now: datetime) -> bool:
        """Контракт истёк: ``expiration_date`` карточки ядра (naive UTC) не позже ``now``."""
        expiration = getattr(self._contracts.get(uid), "expiration_date", None)
        if expiration is None:
            return False
        moment = now.astimezone(timezone.utc).replace(tzinfo=None) if now.tzinfo else now
        return expiration <= moment

    def _display(self, uid: str) -> str:
        key = self._keys.get(uid, uid)
        return self._names.get(key, key)

    def _card_for(self, key: str) -> PriceCard | None:
        """Карточка инструмента с UID брокера: ключ эмуляции бывает тикером, а заявке нужен UID."""
        card = self._cards.get(key)
        if card is None or card.uid in self._keys:
            return card
        if _UUID.fullmatch(key):
            uid = key
        else:
            meta = self._contracts.get(key)
            try:
                uid = self._api.instrument_uid(getattr(meta, "ticker", None) or key, card.future)
            except OrderFailure as failure:
                log.warning("UID %s не определён: %s", self._display(key), failure.kind)
                return None
        card = replace(card, uid=uid)
        self._cards[key] = card
        self._keys[uid] = key
        return card

    def _card_by_uid(self, uid: str) -> PriceCard:
        return self._book.by_uid(uid)

    def key_for(self, uid: str) -> str:
        return self._keys.get(uid, uid)

    # --- сделки -----------------------------------------------------------
    def register_trade(self, plan: TradePlan) -> None:
        with self._lock:
            self._views.setdefault(plan.trade_id, TradeView(plan))

    def resume_trade(self, recovered) -> None:
        """Состояние сделки из журнала после рестарта; выходы в работе — из журнала заявок и outbox."""
        plan, state = getattr(recovered, "plan", None), getattr(recovered, "state", None)
        if plan is None or state is None:
            return
        with self._lock:
            # TradeManager.restore зовётся часто; живое представление берётся из журнала один раз за процесс,
            # дальше его ведут только исполнения брокера.
            if plan.trade_id in self._resumed:
                return
            self._resumed.add(plan.trade_id)
            view = self._views.setdefault(plan.trade_id, TradeView(plan))
            if view.position or view.entry_quantity:
                return
            view.restored = state.quantity > 0
            view.position = state.quantity
            view.entry_quantity = getattr(recovered, "entry_quantity", None) or state.quantity
            view.average = state.average_price
            if state.quantity > 0 and state.average_price is not None:
                view.plan = rebase_on_average(plan, state.average_price)
                view.plan = replace(view.plan, targets=tuple(
                    replace(t, price=state.target_prices.get(t.target_id, t.price)) for t in view.plan.targets))
                view.confirmed_stop = state.confirmed_stop or plan.stop_price
            for target_id, filled in (getattr(recovered, "target_filled", None) or {}).items():
                view.target_filled[target_id] = filled
            for pending in getattr(recovered, "pending_increases", ()):
                view.entry_commands[pending.action.command_id] = pending.action.quantity
            fills = [e.at for row in self._ledger.orders(trade_id=plan.trade_id, kinds=ENTRY_KINDS)
                     for e in self._ledger.executions(row.key)]
            view.opened_at = min(fills, default=None)
            limits = []
            for pending in getattr(recovered, "pending_exits", ()):
                if isinstance(pending.action, CloseTrade) and pending.action.is_limit:
                    limits.append(pending)          # лимит выхода — без задания выхода (решение 4)
                else:
                    self._start_exit(view, pending.action, pending.submitted_at, send=False)
            for pending in sorted(limits, key=lambda item: item.submitted_at):
                self._set_exit_limit(view, pending.action)
            rows = self._ledger.orders(trade_id=plan.trade_id, kinds=EXIT_KINDS)
            for row in rows:
                if not row.live or plan.trade_id in self._jobs:
                    continue
                stop = ":pv:stop:" in row.job
                self._jobs[plan.trade_id] = ExitJob(row.job, plan.trade_id, "stop" if stop else "exit", None,
                                                    None if stop else row.job, reason="protective" if stop else "exit")
            for job in (self._jobs.get(plan.trade_id), *self._queued.get(plan.trade_id, ())):
                if job is not None:
                    mine = [row for row in rows if row.job == job.job_id]
                    job.attempt = len(mine)
                    job.executed = sum(e.lots for row in mine for e in self._ledger.executions(row.key))

    def trade_state(self, trade_id: str) -> TradeView | None:
        return self._views.get(trade_id)

    def has_recovery_guard_close(self, action: TradeAction) -> bool:
        return False

    # --- порт -------------------------------------------------------------
    def submit(self, action: TradeAction, now: datetime) -> ExecutionEvent:
        with self._lock:
            view = self._views.get(action.trade_id)
            if view is None:
                return self._outcome(action, now, ExecutionStatus.REJECT, "unknown-trade")
            if isinstance(action, (OpenTrade, AddToTrade)):
                return self._submit_entry(view, action, now)
            if isinstance(action, MoveStop):
                if view.position <= 0:
                    return self._outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
                view.confirmed_stop = action.stop_price
                return replace(self._outcome(action, now, ExecutionStatus.ACK, action.reason),
                               execution_id=f"{action.command_id}:stop-active:{now.isoformat()}")
            if isinstance(action, CancelEntry):
                return self._submit_cancel(view, action, now)
            if isinstance(action, (CloseTrade, ReduceTrade)):
                if isinstance(action, ReduceTrade) and action.target_id is not None:
                    return self._outcome(action, now, ExecutionStatus.REJECT, "targets-at-broker")
                if isinstance(action, CloseTrade) and action.is_limit:
                    return self._submit_exit_limit(view, action, now)
                if view.position <= 0:
                    return self._outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
                self._start_exit(view, action, now)
                return self._outcome(action, now, ExecutionStatus.ACK, "exit-accepted")
            return self._outcome(action, now, ExecutionStatus.REJECT, "unsupported-command")

    def _submit_entry(self, view: TradeView, action, now: datetime) -> ExecutionEvent:
        if isinstance(action, OpenTrade) and action.order_type is EntryOrderType.STOP:
            return self._submit_stop_entry(view, action, now)
        if action.order_type is not EntryOrderType.LIMIT:
            return self._outcome(action, now, ExecutionStatus.REJECT, "limit-entry-required")
        key = order_key(action.command_id)
        existing = self._ledger.get(key)
        if existing is not None:
            return self._entry_answer(action, existing, now)
        if isinstance(action, AddToTrade) and not self.stop_in_sync(view.plan.trade_id):
            return self._outcome(action, now, ExecutionStatus.REJECT, "stop-pending")
        card = self._card_for(view.plan.instrument_id)
        if card is None:
            return self._outcome(action, now, ExecutionStatus.REJECT, "no-contract-card")
        price = entry_limit(card, action.limit_price, view.plan.side)
        try:
            band = self._api.price_band(card.uid)
        except OrderFailure:
            band = None  # коридор не прочитан — проверку делает биржа
        if not in_band(price, band):
            return self._outcome(action, now, ExecutionStatus.REJECT, "price-out-of-band")
        view.entry_commands[action.command_id] = action.quantity
        row = LedgerOrder(key, action.command_id, view.plan.trade_id, "entry" if isinstance(action, OpenTrade) else "add",
                          card.uid, view.plan.side, "limit", action.quantity, price, job=action.command_id)
        row = self._send(row, now)
        return self._entry_answer(action, row, now)

    def _submit_stop_entry(self, view: TradeView, action: OpenTrade, now: datetime) -> ExecutionEvent:
        """Вход стоп-заявкой брокера; уровень уже пройден — рыночная заявка (add-broker-stop-entry-and-exits)."""
        key = order_key(action.command_id)
        existing = self._ledger.get(key)
        if existing is not None:
            return self._entry_answer(action, existing, now)
        if STOP_ENTRY not in self._features:
            return self._outcome(action, now, ExecutionStatus.REJECT, "stop-entry-unsupported")
        card = self._card_for(view.plan.instrument_id)
        if card is None:
            return self._outcome(action, now, ExecutionStatus.REJECT, "no-contract-card")
        side = view.plan.side
        trigger = to_step(action.trigger_price, card.price_step, ROUND_CEILING if side == "BUY" else ROUND_FLOOR)
        try:
            band = self._api.price_band(card.uid)
        except OrderFailure:
            band = None
        if not in_band(trigger, band):
            return self._outcome(action, now, ExecutionStatus.REJECT, "price-out-of-band")
        view.entry_commands[action.command_id] = action.quantity
        last = self._last_price(card.uid)
        if last is not None and (last >= trigger if side == "BUY" else last <= trigger):
            # Уровень пройден к постановке: рынок сразу, как исполнение по open в симуляторе (решение 2, вопрос 2).
            row = LedgerOrder(key, action.command_id, view.plan.trade_id, "entry", card.uid, side, "market",
                              action.quantity, trigger, job=action.command_id)
            self._notify("entry_level_passed", row, last=last)
            return self._entry_answer(action, self._send(row, now), now)
        row = self._ledger.create(LedgerOrder(key, action.command_id, view.plan.trade_id, "entry", card.uid, side,
                                              "stop", action.quantity, trigger, job=action.command_id))
        expires = view.plan.entry_expires_at
        self._notify("sent", row, until=None if expires is None else
                     _utc(expires).astimezone(_MSK).strftime("%H:%M МСК"))
        try:
            stop_id = self._api.post_stop(card.uid, side, action.quantity, trigger, key,
                                          expires_at=view.plan.entry_expires_at)
        except OrderFailure as failure:
            if failure.kind in ("unknown", "duplicate"):
                # Повтора тем же ключом нет: стоп-заявку ищет опрос (решение 2, «потерянный ответ»).
                log.warning("Стоп-вход %s: ответ брокера потерян (%s) — ищем у брокера",
                            self._display(card.uid), failure.code)
                row = self._ledger.update(key, state=UNKNOWN, reason=failure.code)
                self._notify("unknown", row)
                self._last_stop_poll = None
            else:
                log.warning("Стоп-вход %s отклонён: %s", self._display(card.uid), failure)
                row = self._ledger.update(key, state=REJECTED, reason=failure.reason)
            return self._entry_answer(action, row, now)
        row = self._ledger.update(key, state=ACCEPTED, broker_order_id=stop_id)
        self._order_outcome(True, "")
        self._publish(Event.broker_event(EventType.ORDER_ACCEPTED, trade_id=row.trade_id,
                                         instrument=self._display(row.instrument_uid), bar_time=now,
                                         order_id=stop_id, status="ack", reason="accepted"))
        return self._entry_answer(action, row, now)

    def _submit_exit_limit(self, view: TradeView, action: CloseTrade, now: datetime) -> ExecutionEvent:
        """Лимит выхода по цене команды рядом со стоп-заявкой (решение 4): ``ACK limit-waiting``."""
        if LIMIT_EXIT not in self._features:
            return self._outcome(action, now, ExecutionStatus.REJECT, "limit-exit-unsupported")
        known = (view.exit_limit is not None and view.exit_limit.command_id == action.command_id) or \
            action.command_id in view.retired_limits
        if known:
            return self._outcome(action, now, ExecutionStatus.ACK, "limit-waiting")
        if view.position <= 0:
            return self._outcome(action, now, ExecutionStatus.REJECT, "trade-not-open")
        if self._card_for(view.plan.instrument_id) is None:
            return self._outcome(action, now, ExecutionStatus.REJECT, "no-contract-card")
        self._set_exit_limit(view, action)
        self._ensure_exit_limit(view, now)
        return self._outcome(action, now, ExecutionStatus.ACK, "limit-waiting")

    @staticmethod
    def _set_exit_limit(view: TradeView, action: CloseTrade) -> None:
        """Новая команда лимита — текущая; прежняя снимается с причиной ``exit-limit-replaced``."""
        current = view.exit_limit
        if current is not None and current.command_id != action.command_id:
            view.retired_limits[current.command_id] = "exit-limit-replaced"
        view.limit_reasons[action.command_id] = action.reason
        view.exit_limit = ExitLimit(action.command_id, action.limit_price, action.reason)

    def _entry_answer(self, action, row: LedgerOrder, now: datetime) -> ExecutionEvent:
        if row.state == REJECTED:
            if not row.reported and _broker_reject(row.reason):
                self._order_outcome(False, row.reason)
            self._ledger.update(row.key, reported=1)
            return self._outcome(action, now, ExecutionStatus.REJECT, row.reason or "broker-rejected")
        reason = "broker-unknown" if row.state in (UNKNOWN, SENDING) else "accepted"
        # order_id события — заявка журнала сделок (= command_id); номер брокера живёт в журнале заявок.
        return self._outcome(action, now, ExecutionStatus.ACK, reason)

    def _submit_cancel(self, view: TradeView, action: CancelEntry, now: datetime) -> ExecutionEvent:
        entries = [row for row in self._ledger.orders(trade_id=view.plan.trade_id, live=True, kinds=ENTRY_KINDS)]
        if not entries:
            if view.position > 0:
                return self._outcome(action, now, ExecutionStatus.REJECT, "trade-already-open")
            return self._outcome(action, now, ExecutionStatus.CANCEL, action.reason)
        view.cancel_command, view.cancel_reason = action.command_id, action.reason
        for row in entries:
            self._request_cancel(row, now, notify=True)
        return self._outcome(action, now, ExecutionStatus.ACK, "cancelling")

    # --- отправка и снятие --------------------------------------------------
    def _send(self, row: LedgerOrder, now: datetime, *, resend: bool = False) -> LedgerOrder:
        """Строка журнала до вызова, затем ``PostOrder``; ошибки по виду из ``api.classify``."""
        if resend:
            row = self._ledger.update(row.key, state=SENDING, sends=row.sends + 1, sent_at=now.isoformat())
            self._notify("resent", row)
        else:
            row = self._ledger.create(row)
            self._notify("sent", row)
        try:
            if row.order_type == "market":
                report = self._api.post_market(row.instrument_uid, row.side, row.lots, row.key)
            else:
                report = self._api.post_limit(row.instrument_uid, row.side, row.lots, row.price, row.key)
        except OrderFailure as failure:
            return self._send_failed(row, failure, now)
        self._apply_report(row, replace(report, key=row.key), now)
        row = self._ledger.get(row.key)
        if row.kind in ENTRY_KINDS and row.state in (ACCEPTED, PARTIAL, FILLED):
            self._order_outcome(True, "")
            self._publish(Event.broker_event(EventType.ORDER_ACCEPTED, trade_id=row.trade_id,
                                             instrument=self._display(row.instrument_uid), bar_time=now,
                                             order_id=row.broker_order_id, status="ack", reason="accepted"))
        return row

    def _send_failed(self, row: LedgerOrder, failure: OrderFailure, now: datetime) -> LedgerOrder:
        if failure.kind == "duplicate":
            row = self._ledger.update(row.key, state=UNKNOWN, reason="duplicate")
            self._resolve(row, now)
            return self._ledger.get(row.key)
        if failure.kind == "unknown":
            log.warning("Заявка %s %s: ответ брокера потерян (%s)", row.kind, self._display(row.instrument_uid),
                        failure.code)
            row = self._ledger.update(row.key, state=UNKNOWN, reason=failure.code)
            self._notify("unknown", row)
            return row
        reason = "rate-limited" if failure.kind == "rate_limited" else failure.reason
        if failure.kind == "market_closed" and (row.kind in BESIDE_STOP or (row.kind == "exit"
                                                                          and row.order_type == "market")):
            self._closed_rejects.add(row.key)       # штатно: цель встанет после открытия, без тревоги
            return self._ledger.update(row.key, state=REJECTED, reason=reason)
        log.warning("Заявка %s %s отклонена: %s", row.kind, self._display(row.instrument_uid), failure)
        return self._ledger.update(row.key, state=REJECTED, reason=reason)

    def _request_cancel(self, row: LedgerOrder, now: datetime, *, notify: bool = False) -> None:
        if row.terminal:
            return
        if row.order_type == "stop":
            self._cancel_entry_stop(row, notify=notify)
            return
        if row.state in (UNKNOWN, SENDING) or not row.broker_order_id:
            self._ledger.update(row.key, cancel_requested=1)  # снимется после поиска по ключу
            return
        if row.state == CANCELLING:
            return
        try:
            self._api.cancel(row.broker_order_id)
        except OrderFailure as failure:
            log.warning("Снятие заявки %s %s: %s — уточняем по ключу", row.kind, self._display(row.instrument_uid),
                        failure.kind)
            self._ledger.update(row.key, cancel_requested=1)
            self._sync.add(row.key)
            return
        row = self._ledger.update(row.key, state=CANCELLING, cancel_requested=1)
        if notify:
            self._notify("cancelling", row)

    def _cancel_entry_stop(self, row: LedgerOrder, *, notify: bool = False) -> None:
        """Снять стоп-заявку входа: успех — «снята»; сбой — «снимается», итог скажет опрос стоп-заявок."""
        if row.state in (UNKNOWN, SENDING) or not row.broker_order_id:
            self._ledger.update(row.key, cancel_requested=1)       # снимется, когда опрос её найдёт
            return
        try:
            self._api.cancel_stop(row.broker_order_id)
        except OrderFailure as failure:
            log.warning("Снятие стоп-входа %s: %s — уточняем у брокера", self._display(row.instrument_uid),
                        failure.kind)
            self._ledger.update(row.key, state=CANCELLING, cancel_requested=1)
            self._last_stop_poll = None
            return
        row = self._ledger.update(row.key, state=CANCELLED, cancel_requested=1)
        if notify:
            self._notify("cancelled", row)

    # --- отчёты брокера -----------------------------------------------------
    def ingest(self, report: OrderReport) -> bool:
        """Отчёт стрима (поток стрима): строка журнала по ключу или по номеру брокера; чужой — ``False``."""
        with self._lock:
            row = (self._ledger.get(report.key) if report.key else None) or (
                self._ledger.by_broker_id(report.broker_order_id) if report.broker_order_id else None)
            if row is None:
                self.note_stranger(report)
                return False
            self._apply_report(row, report, self._clock())
            return True

    def _in_lots(self, row: LedgerOrder, report: OrderReport) -> OrderReport:
        """Отчёт с исполнением в лотах нашей заявки (песочница может прислать штуки)."""
        lots = executed_lots(self._card_by_uid(row.instrument_uid), report.lots_executed, row.lots)
        return report if lots == report.lots_executed else replace(report, lots_executed=lots)

    def _apply_report(self, row: LedgerOrder, report: OrderReport, now: datetime) -> None:
        report = self._in_lots(row, report)
        card = self._card_by_uid(row.instrument_uid)
        known = self._ledger.executions(row.key)
        seen = {e.execution_id for e in known}
        fresh = [trade for trade in report.trades if f"{self._fill}{trade.trade_id}" not in seen]
        if fresh:
            self.note_fill(row.instrument_uid)
            lots = trade_lots(card, [t.quantity for t in fresh], report.lots_executed - sum(e.lots for e in known))
            for trade, quantity in zip(fresh, lots):
                self._ledger.add_execution(LedgerExecution(f"{self._fill}{trade.trade_id}", row.key, quantity,
                                                           trade.price, trade.at))
            self._settle(row)
        values = self._executed(row)
        if min(report.lots_executed, row.lots) > values["lots_executed"]:
            self._sync.add(row.key)   # сделки не пришли в этом отчёте — добрать из GetOrderState.stages
        if report.broker_order_id and (not report.temporary or not row.broker_order_id):
            values["broker_order_id"] = report.broker_order_id
        state = _STATE.get(report.status)
        if state is not None and not row.terminal:
            if row.state == CANCELLING and state in (ACCEPTED, PARTIAL):
                state = CANCELLING
            if state == FILLED and values["lots_executed"] < row.lots:
                state = PARTIAL       # статус «исполнена» без всех сделок — ждём их
            values["state"] = state
        self._ledger.update(row.key, **values)

    def _executed(self, row: LedgerOrder) -> dict:
        """Исполненные лоты и средняя заявки по журналу исполнений."""
        card = self._card_by_uid(row.instrument_uid)
        executions = self._ledger.executions(row.key)
        executed = sum(e.lots for e in executions)
        values: dict = {"lots_executed": executed}
        if executed:
            values["average"] = (sum(e.price * e.lots for e in executions) / executed).quantize(
                card.price_step if card.price_step > 0 else Decimal("0.000001"))
        return values

    def _settle(self, row: LedgerOrder) -> bool:
        """Объём исполнений заявки не больше её лотов и итога брокера; ``True`` — что-то перекрыто.

        Исполнение ``<префикс>-order:`` пишется по сумме заявки, когда сделок биржи ещё нет. Сделки стрима,
        пришедшие после, — те же лоты: лишнее снимается с непроведённых исполнений, сначала с исполнения
        без сделок, затем с последних сделок. Проведённое в журнал сделок не трогается.
        """
        executions = self._ledger.executions(row.key)
        limit = min([row.lots, *(int(e.execution_id.rsplit(":", 1)[1]) for e in executions
                                 if e.execution_id.startswith(self._by_order))])
        excess = sum(e.lots for e in executions) - limit
        if excess <= 0:
            return False
        free = [e for e in executions if not e.consumed and e.execution_id not in self._emitted
                and not self._journal_has(e.execution_id)]
        free = [e for e in free if e.execution_id.startswith(self._by_order)] + [
            e for e in reversed(free) if not e.execution_id.startswith(self._by_order)]
        log.warning("Исполнения заявки %s %s сверх итога брокера на %d лот.: лишнее перекрыто",
                    row.kind, self._display(row.instrument_uid), excess)
        for execution in free:
            if excess <= 0:
                break
            take = min(execution.lots, excess)
            self._ledger.supersede(execution.execution_id, execution.lots - take)
            excess -= take
        if excess > 0:
            log.error("Исполнения заявки %s %s уже проведены сверх итога брокера на %d лот. — разберёт сверщик",
                      row.kind, self._display(row.instrument_uid), excess)
        return True

    # --- неизвестные заявки и досверка ----------------------------------------
    def _resolve(self, row: LedgerOrder, now: datetime) -> None:
        """Поиск по ключу: найдена — её состояние; пусто дольше ``ORDER_LOST`` — повтор тем же ключом или «не дошла»."""
        try:
            report = self._api.order_state(row.instrument_uid, row.key, row.broker_order_id or None)
        except OrderFailure as failure:
            log.warning("Поиск заявки по ключу не удался: %s", failure.kind)
            return
        if report is not None:
            self._apply_report(row, report, now)
            row = self._ledger.get(row.key)
            self._notify("found", row, state=row.state)
            if row.cancel_requested and row.live:
                self._request_cancel(row, now)
            return
        if row.reason == "duplicate":
            return  # брокер назвал ключ занятым, а поиск пуст — спросим снова на следующем шаге
        if now - datetime.fromisoformat(row.sent_at) < ORDER_LOST:
            return  # брокер мог ещё не зарегистрировать принятую заявку (fix-lost-order-resend)
        if self._actual(row, now):
            self._send(row, now, resend=True)
        else:
            self._ledger.update(row.key, state=CANCELLED, reason="entry-undelivered")

    def _actual(self, row: LedgerOrder, now: datetime) -> bool:
        view = self._views.get(row.trade_id)
        if view is None or row.cancel_requested:
            return False
        if row.kind in ENTRY_KINDS:
            created = datetime.fromisoformat(row.created_at)
            expires = view.plan.entry_expires_at
            alive = _utc(now) < _utc(expires) if expires is not None else \
                now - created < timedelta(seconds=self._entry_ttl(view.plan.timeframe))
            return view.cancel_command is None and alive
        if row.kind == "exit_limit":
            return view.position > 0 and view.exit_limit is not None and view.exit_limit.command_id == row.command_id
        job = self._jobs.get(row.trade_id)
        return view.position > 0 and (row.kind == "target" or (job is not None and job.job_id == row.job))

    def recover(self, now: datetime) -> None:
        """До первого тика: «отправлена» без ответа — «неизвестно», затем поиск по ключу всего незавершённого."""
        with self._lock:
            for row in self._ledger.orders(live=True):
                if row.state == SENDING:
                    row = self._ledger.update(row.key, state=UNKNOWN)
                self._sync.add(row.key)
            self._synchronize(now, force=True)
            self.recover_stops(now)
            self._synchronize(now, force=True)    # заявки стопов, исполненных за простой

    def _synchronize(self, now: datetime, *, force: bool = False) -> None:
        due = force or self._last_sync is None or (now - self._last_sync).total_seconds() >= SYNC_EVERY_SECS
        for row in self._ledger.orders(live=True):
            if row.order_type == "stop":
                continue          # стоп-заявку входа читает опрос стоп-заявок (решение 2)
            stale_cancel = row.state == CANCELLING and (
                now - datetime.fromisoformat(row.updated_at)).total_seconds() >= CANCEL_CONFIRM_SECS
            if row.state == UNKNOWN or row.key in self._sync or stale_cancel or due:
                self._sync.discard(row.key)
                if row.state == UNKNOWN:
                    self._resolve(row, now)
                else:
                    self._refresh(row, now)
        for key in list(self._sync):     # завершённые заявки с недостающими сделками
            self._sync.discard(key)
            row = self._ledger.get(key)
            if row is not None and row.order_type != "stop":
                self._refresh(row, now)
        if due:
            self._last_sync = now

    def resync(self, now: datetime | None = None) -> None:
        """После переподключения стрима: досверить всё незавершённое по ключу."""
        with self._lock:
            self._synchronize(now or self._clock(), force=True)

    def _refresh(self, row: LedgerOrder, now: datetime) -> None:
        try:
            # Заявку, порождённую стоп-заявкой, брокер знает только по номеру: нашего ключа у неё нет.
            foreign = _generated(row)
            report = self._api.order_state(row.instrument_uid, None if foreign else row.key,
                                           row.broker_order_id or None)
            if report is not None and foreign:
                report = replace(report, key=row.key)
        except OrderFailure as failure:
            log.warning("Состояние заявки не прочитано: %s", failure.kind)
            self._sync.add(row.key)
            return
        if report is None:
            return
        report = self._in_lots(row, report)
        self._apply_report(row, report, now)
        executed = sum(e.lots for e in self._ledger.executions(row.key))
        rest = min(report.lots_executed, row.lots) - executed
        if report.terminal and rest > 0 and not report.trades and report.average is not None:
            # Брокер сообщил исполнение без сделок биржи и в stages (в песочнице stages всегда пусты):
            # остаток проводится по средней заявки за вычетом уже известных сделок.
            card = self._card_by_uid(row.instrument_uid)
            known = self._ledger.executions(row.key)
            average = report.average
            price = average
            if known:
                price = to_step((average * report.lots_executed - sum(e.price * e.lots for e in known)) / rest,
                                card.price_step, ROUND_HALF_UP)
                if price <= 0:
                    price = average
            self.note_fill(row.instrument_uid)
            # Комиссия заглушки — её доля в executed_commission заявки (fix-trade-close-accuracy):
            # по операциям её не сопоставить, номера сделки биржи у заглушки нет.
            fee = fee_share(report.executed_fee, rest, report.lots_executed)
            self._ledger.add_execution(LedgerExecution(
                f"{self._by_order}{report.broker_order_id}:{report.lots_executed}", row.key, rest, price, now, fee=fee))
            self._apply_report(self._ledger.get(row.key), replace(report, trades=()), now)

    # --- обслуживание: выходы, цели, итоги ------------------------------------
    def service(self, now: datetime) -> None:
        """Граница тика или опрос: досверка, выходы, цели, повторы отказов."""
        with self._lock:
            self._synchronize(now)
            for row in self._ledger.orders(live=True):
                if row.cancel_requested and row.state in (ACCEPTED, PARTIAL):
                    self._request_cancel(row, now)
            self.keep_stops(now)
            for trade_id in list(self._jobs):
                self._pump(trade_id, now)
            for view in list(self._views.values()):
                self._ensure_targets(view, now)
                self._ensure_exit_limit(view, now)

    def track_bar(self, now: datetime, ohlc: Mapping[str, tuple], contracts=None, *, bar_times=None) -> None:
        """Закрытая минута ядра: последняя цена инструмента и условие стопа открытых сделок."""
        with self._lock:
            for uid, bar in ohlc.items():
                moment = (bar_times or {}).get(uid, now)
                if (uid, moment) in self._processed_bars:
                    continue
                self._processed_bars.add((uid, moment))
                self._last_close[uid] = Decimal(str(bar[3]))
                for view in self._views.values():
                    if view.plan.instrument_id != uid or view.position <= 0 or view.confirmed_stop is None:
                        continue
                    if view.opened_at is not None and _utc(moment) + MINUTE <= _utc(view.opened_at):
                        continue      # минута закрылась до входа: после рестарта прогоняются и старые минуты
                    job = self._jobs.get(view.plan.trade_id)
                    if job is not None and job.kind == "stop":
                        continue
                    if self.broker_stop_covers(view.plan.trade_id):
                        continue      # стоп стоит у брокера на весь остаток: условие держит он (решение 4)
                    triggered, _ = stop_triggered(view.plan.side, view.confirmed_stop, bar)
                    if triggered:
                        log.info("Стоп %s %s по минуте %s: выход стоп-лимитом", view.plan.trade_id,
                                 self._display(uid), moment)
                        self._start_stop(view, moment)
            self.service(self._clock())

    _CONFIRMED = object()

    def _start_stop(self, view: TradeView, moment: datetime, *, job_id: str | None = None, base=_CONFIRMED,
                    reason: str = "protective", attempt: int = 0) -> None:
        """Выход по стопу: условие контура (база — стоп), стоп не поставлен (база — рынок) или сработавшая
        стоп-заявка брокера (её рыночная заявка — попытка 0, остаток добирает цикл)."""
        trade_id = view.plan.trade_id
        job = ExitJob(job_id or f"{trade_id}:pv:stop:{moment.isoformat()}", trade_id, "stop", None,
                      base=view.confirmed_stop if base is self._CONFIRMED else base,
                      reference=view.confirmed_stop, reason=reason, attempt=attempt)
        current = self._jobs.get(trade_id)
        if current is not None:   # стоп важнее сигнального выхода: тот ждёт и потом проверит остаток
            self._queued.setdefault(trade_id, []).insert(0, current)
            for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=EXIT_KINDS):
                self._request_cancel(row, moment)
        self._jobs[trade_id] = job
        for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=BESIDE_STOP):
            self._request_cancel(row, moment)

    def _start_exit(self, view: TradeView, action, now: datetime, *, send: bool = True) -> None:
        trade_id = view.plan.trade_id
        quantity = None if isinstance(action, CloseTrade) else action.quantity
        job = ExitJob(action.command_id, trade_id, "exit", quantity, action.command_id,
                      reference=getattr(action, "reference_price", None), reason=action.reason,
                      market=isinstance(action, CloseTrade) and action.order_type is ExitOrderType.MARKET)
        if any(j.job_id == job.job_id for j in (self._jobs.get(trade_id), *self._queued.get(trade_id, ())) if j):
            return
        if trade_id in self._jobs:
            self._queued.setdefault(trade_id, []).append(job)
            return
        self._jobs[trade_id] = job
        for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=("exit_limit",)):
            self._request_cancel(row, now)       # лимит выхода снимается перед любым выходом (решение 4)
        if quantity is None:
            for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=("target",)):
                self._request_cancel(row, now)
        else:
            self._free_targets(view, quantity, now)
        if send:
            self._pump(trade_id, now)

    def _free_targets(self, view: TradeView, quantity: int, now: datetime) -> None:
        """Сокращение берёт свободные лоты, затем уменьшает заявку самой дальней цели."""
        targets = self._ledger.orders(trade_id=view.plan.trade_id, live=True, kinds=("target",))
        free = view.position - sum(row.remaining for row in targets)
        distance = {t.target_id: abs(t.price - (view.average or t.price)) for t in view.plan.targets}
        for row in sorted(targets, key=lambda r: distance.get(r.target_id, Decimal(0)), reverse=True):
            if free >= quantity:
                break
            self._request_cancel(row, now)
            free += row.remaining

    def _pump(self, trade_id: str, now: datetime) -> None:
        job, view = self._jobs.get(trade_id), self._views.get(trade_id)
        if job is None or view is None or self._unsettled(trade_id, job.job_id):
            return
        live = self._ledger.orders(trade_id=trade_id, live=True, kinds=EXIT_KINDS)
        live = [row for row in live if row.job == job.job_id]
        wanted = view.position if job.quantity is None else min(view.position, job.quantity - job.executed)
        if wanted <= 0:
            for row in live:
                self._request_cancel(row, now)
            if not live:
                self._finish_job(job, view, now)
            return
        if live:
            row = live[-1]
            age = (now - datetime.fromisoformat(row.sent_at)).total_seconds()
            if row.order_type == "limit" and row.state in (ACCEPTED, PARTIAL) and age >= self._policy.requote_secs:
                self._request_cancel(row, now)
            return
        if job.retry_after is not None and now < job.retry_after:
            return
        busy = sum(row.remaining for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=BESIDE_STOP))
        # Стоп у брокера и заявка выхода вместе не больше остатка (add-broker-protection, решение 3).
        lots = min(wanted, view.position - busy, view.position - self.stop_lots_live(trade_id))
        if lots <= 0:
            return        # ждём подтверждения снятия заявок целей
        card = self._card_for(view.plan.instrument_id)
        if card is None:
            return
        attempt = job.attempt
        if job.market:
            # Рыночный выход сразу (решение 3): без лимитов, перевыставлений и аварийной тревоги.
            row = LedgerOrder(order_key(f"{job.job_id}:{attempt}"), job.job_id, trade_id, "exit", card.uid,
                              view.exit_side, "market", lots, job=job.job_id)
        elif attempt > self._policy.attempts:
            row = LedgerOrder(order_key(f"{job.job_id}:{attempt}"), job.job_id, trade_id, "emergency",
                              card.uid, view.exit_side, "market", lots, job=job.job_id)
            if not job.alarmed:
                job.alarmed = True
                self._notify("emergency_market", row)
        else:
            base = job.base if attempt == 0 and job.base is not None else self._last_price(card.uid)
            if base is None:
                return
            price = exit_limit(card, base, view.exit_side, self._policy.offset_steps)
            row = LedgerOrder(order_key(f"{job.job_id}:{attempt}"), job.job_id, trade_id, job.kind, card.uid,
                              view.exit_side, "limit", lots, price, job=job.job_id)
            if attempt > 0:
                self._notify("requoted", row, attempt=attempt)
        existing = self._ledger.get(row.key)
        row = existing if existing is not None else self._send(row, now)
        if row.state == REJECTED and row.key in self._closed_rejects:
            self._closed_rejects.discard(row.key)
            job.retry_after = self._closed_retry(view.plan.instrument_id, row, now)
            job.attempt += 1          # торги закрыты: повтор в начале окна торгов, без тревоги
            return
        if row.state == REJECTED:
            job.retry_after = now + timedelta(seconds=self._policy.retry_secs)
            job.attempt += 1          # повтор — новым ключом
            if not job.rejected_reported:
                job.rejected_reported = True
                self._notify("exit_rejected", row, reason=row.reason)
            return
        job.attempt += 1

    def _finish_job(self, job: ExitJob, view: TradeView, now: datetime) -> None:
        trade_id = job.trade_id
        self._jobs.pop(trade_id, None)
        if job.kind == "exit" and job.executed == 0 and view.position <= 0 and job.command_id:
            self._events.append(ExecutionEvent(
                execution_id=f"{job.command_id}:reject", order_id=job.command_id, command_id=job.command_id,
                trade_id=trade_id, status=ExecutionStatus.REJECT, filled_quantity=0, price=None, fee=Decimal(0),
                timestamp=now, reason="trade-not-open", fee_source=FeeSource.UNKNOWN))
        queued = self._queued.get(trade_id) or []
        if queued:
            self._jobs[trade_id] = queued.pop(0)
            self._pump(trade_id, now)

    def _ensure_targets(self, view: TradeView, now: datetime) -> None:
        """Лимитные заявки целей на остаток после входа; снятые брокером в конце дня ставятся заново."""
        trade_id = view.plan.trade_id
        if view.position <= 0 or trade_id in self._jobs or view.average is None or self._unsettled(trade_id):
            return
        card = self._card_for(view.plan.instrument_id)
        if card is None:
            return
        rows = self._ledger.orders(trade_id=trade_id, kinds=("target",))
        budget = view.position
        ordered = sorted(view.plan.targets, key=lambda t: t.price, reverse=view.plan.side == "SELL")
        for target in ordered:
            wanted = min(budget, max(0, JournalBroker._target_remaining(view, target.target_id)))
            budget -= wanted
            price = target_limit(card, target.price, view.exit_side)
            live = [row for row in rows if row.target_id == target.target_id and row.live]
            if live:
                row = live[-1]
                if row.state != CANCELLING and (row.remaining != wanted or row.price != price):
                    self._request_cancel(row, now)
                continue
            if wanted <= 0:
                continue
            retry = self._target_retry.get(f"{trade_id}:{target.target_id}")
            if retry is not None and now < retry:
                continue
            number = sum(1 for row in rows if row.target_id == target.target_id)
            row = self._send(LedgerOrder(order_key(f"{trade_id}:tp:{target.target_id}:{number}"),
                                         f"{trade_id}:tp:{target.target_id}", trade_id, "target", card.uid,
                                         view.exit_side, "limit", wanted, price, target_id=target.target_id), now)
            mark = f"{trade_id}:{target.target_id}"
            if row.key in self._closed_rejects:
                self._closed_rejects.discard(row.key)
                self._target_retry[mark] = self._closed_retry(view.plan.instrument_id, row, now)
            elif row.state == REJECTED:
                self._target_retry[mark] = now + timedelta(seconds=self._policy.retry_secs)
                if mark not in self._target_alarmed:
                    self._target_alarmed.add(mark)
                    self._notify("exit_rejected", row, reason=row.reason)
            else:
                self._target_retry.pop(mark, None)
                self._target_alarmed.discard(mark)    # следующий настоящий отказ — снова с тревогой

    def _closed_retry(self, key: str, row: LedgerOrder, now: datetime) -> datetime:
        """Когда снова ставить цель, отклонённую «торги закрыты»: начало окна торгов по расписанию."""
        try:
            opens = self._order_window(key, now)
        except Exception as exc:   # расписание не должно ломать сопровождение сделки
            log.warning("Расписание %s недоступно: %s", self._display(row.instrument_uid), type(exc).__name__)
            opens = None
        wait = CLOSED_TARGET_RETRY if opens is None else \
            max(MINUTE, min(_utc_naive(opens) - _utc_naive(now) + CLOSED_TARGET_GRACE, CLOSED_TARGET_LONGEST))
        at = now + wait
        what = {"target": f"Цель {row.target_id}", "exit_limit": "Лимит выхода"}.get(row.kind, "Выход по рынку")
        log.info("%s %s: торги закрыты, следующая попытка %s UTC", what,
                 self._display(row.instrument_uid), f"{_utc_naive(at):%d.%m %H:%M:%S}")
        return at

    def _ensure_exit_limit(self, view: TradeView, now: datetime) -> None:
        """Лимит выхода сделки (решение 4): одна заявка ``exit_limit`` текущей команды на остаток минус цели.

        Заявки прежних команд снимаются первыми; команда без живых заявок получает ``CANCEL`` с причиной замены
        или закрытия сделки. Пока у сделки задание выхода или непроведённые исполнения, лимит не ставится.
        """
        trade_id = view.plan.trade_id
        current = view.exit_limit
        if current is None and not view.retired_limits:
            return
        if current is not None and view.position <= 0 and view.entry_quantity > 0 and not self._unsettled(trade_id):
            view.retired_limits[current.command_id] = "trade-closed"
            view.exit_limit = current = None
        live = self._ledger.orders(trade_id=trade_id, live=True, kinds=("exit_limit",))
        for row in live:
            if (current is None or row.command_id != current.command_id) and row.state != CANCELLING:
                self._request_cancel(row, now)
        self._report_retired(view, now)
        if current is None or view.position <= 0 or trade_id in self._jobs or view.average is None \
                or self._unsettled(trade_id):
            return
        if any(row.command_id != current.command_id for row in live):
            return            # ждём снятия заявки прежней команды: двух лимитов выхода у брокера не бывает
        card = self._card_for(view.plan.instrument_id)
        if card is None:
            return
        targets = sum(row.remaining for row in self._ledger.orders(trade_id=trade_id, live=True, kinds=("target",)))
        wanted = view.position - targets
        price = target_limit(card, current.price, view.exit_side)
        mine = [row for row in live if row.command_id == current.command_id]
        if mine:
            row = mine[-1]
            if row.state != CANCELLING and (row.remaining != wanted or row.price != price):
                self._request_cancel(row, now)
            return
        if wanted <= 0:
            return
        mark = f"{trade_id}:exit-limit"
        retry = self._target_retry.get(mark)
        if retry is not None and now < retry:
            return
        number = sum(1 for row in self._ledger.orders(trade_id=trade_id, kinds=("exit_limit",))
                     if row.command_id == current.command_id)
        row = self._send(LedgerOrder(order_key(f"{current.command_id}:xl:{number}"), current.command_id, trade_id,
                                     "exit_limit", card.uid, view.exit_side, "limit", wanted, price,
                                     job=current.command_id), now)
        if row.key in self._closed_rejects:
            self._closed_rejects.discard(row.key)
            self._target_retry[mark] = self._closed_retry(view.plan.instrument_id, row, now)
        elif row.state == REJECTED:
            self._target_retry[mark] = now + timedelta(seconds=self._policy.retry_secs)
            if mark not in self._target_alarmed:
                self._target_alarmed.add(mark)
                self._notify("exit_rejected", row, reason=row.reason)
        else:
            self._target_retry.pop(mark, None)
            self._target_alarmed.discard(mark)

    def _report_retired(self, view: TradeView, now: datetime) -> None:
        """``CANCEL`` прежним командам лимита, у которых не осталось живых заявок."""
        for command_id, reason in list(view.retired_limits.items()):
            if any(row.live and row.command_id == command_id
                   for row in self._ledger.orders(trade_id=view.plan.trade_id, kinds=("exit_limit",))):
                continue
            view.retired_limits.pop(command_id)
            event = self._outcome_ids(command_id, view.plan.trade_id, now, ExecutionStatus.CANCEL, reason)
            if not self._journal_has(event.execution_id) and event.execution_id not in self._emitted:
                self._emitted.add(event.execution_id)
                self._events.append(event)

    def _unsettled(self, trade_id: str, job_id: str | None = None) -> bool:
        """Исполнения сделки ещё не учтены её представлением — объём выхода и целей по нему считать нельзя.

        Позиция и исполненное выходом меняются, когда исполнение выдаётся в ``consume``. Заявка, исполненная
        сразу (в ответе ``PostOrder`` или в стриме), до этого выглядит неисполненной, и новая заявка на тот же
        объём исполнилась бы второй (инцидент 02.11, Si). Заявка выхода, ждущая своих сделок, — тоже не учтена.
        """
        if any(e.execution_id not in self._emitted for e in self._ledger.pending_for_trade(trade_id)):
            return True
        return job_id is not None and any(row.key in self._sync and row.job == job_id
                                          for row in self._ledger.orders(trade_id=trade_id, kinds=EXIT_KINDS))

    def _last_price(self, uid: str) -> Decimal | None:
        try:
            price = self._api.last_price(uid)
        except OrderFailure:
            price = None
        return price or self._last_close.get(self.key_for(uid))

    # --- исполнения в TradeManager -------------------------------------------
    def drain_addressed_events(self) -> list[ExecutionEvent]:
        """Новые сделки биржи и итоги заявок — события для ``consume`` по порядку прихода."""
        with self._lock:
            now = self._clock()
            for key in dict.fromkeys(e.key for e in self._ledger.pending_executions()):
                row = self._ledger.get(key)
                if self._settle(row):
                    self._ledger.update(key, **self._executed(row))
            for execution in self._ledger.pending_executions():
                if self._journal_has(execution.execution_id):
                    self._ledger.mark_consumed(execution.execution_id)
                    continue
                if execution.execution_id in self._emitted:
                    continue
                row = self._ledger.get(execution.key)
                event = self._execution_event(row, execution)
                self._emitted.add(execution.execution_id)
                if event is None:
                    self._ledger.refuse(execution.execution_id)
                    continue
                self._events.append(event)
                self.fills_since_capital = True
            for row in self._ledger.unreported():
                if row.kind not in ENTRY_KINDS:
                    self._ledger.update(row.key, reported=1)
                    continue
                event = self._entry_outcome(row, now)
                if self._journal_has(event.execution_id):
                    self._ledger.update(row.key, reported=1)
                elif event.execution_id not in self._emitted:
                    self._emitted.add(event.execution_id)
                    self._events.append(event)
            self._finish_cancels(now)
            events, self._events = self._events, []
            return events

    def drain_events(self) -> list:
        return []

    def _entry_outcome(self, row: LedgerOrder, now: datetime) -> ExecutionEvent:
        view = self._views.get(row.trade_id)
        if row.state == REJECTED:
            status, reason = ExecutionStatus.REJECT, row.reason or "broker-rejected"
            if _broker_reject(row.reason):
                self._order_outcome(False, row.reason)          # поздний отказ брокера (стрим, поиск по ключу)
        else:
            status = ExecutionStatus.CANCEL
            reason = row.reason if row.reason in ("entry-undelivered", "entry-timeout") else (
                view.cancel_reason if view is not None and view.cancel_reason else "broker-cancelled")
        return self._outcome_ids(row.command_id, row.trade_id, now, status, reason)

    def _finish_cancels(self, now: datetime) -> None:
        """Снятие входа завершено, когда все входы сделки завершены: итог самой команды отмены."""
        for view in self._views.values():
            if view.cancel_command is None:
                continue
            if self._ledger.orders(trade_id=view.plan.trade_id, live=True, kinds=ENTRY_KINDS):
                continue
            event = self._outcome_ids(view.cancel_command, view.plan.trade_id, now, ExecutionStatus.CANCEL,
                                      view.cancel_reason or "cancel")
            if not self._journal_has(event.execution_id) and event.execution_id not in self._emitted:
                self._emitted.add(event.execution_id)
                self._events.append(event)
            view.cancel_command = None

    def _execution_event(self, row: LedgerOrder, execution: LedgerExecution) -> ExecutionEvent | None:
        view = self._views.get(row.trade_id)
        if view is None:
            log.error("Исполнение брокера %s на %d лот. по сделке вне журнала %s: на счёте вне журнала — "
                      "расхождение покажет сверка", self._display(row.instrument_uid), execution.lots, row.trade_id)
            return None
        plan = view.plan
        # order_id — заявка журнала сделок: у неё id команды (у целей и стопа — синтезированной reducer'ом).
        # fee=None — оценка менеджера по настройке; известная брокеру комиссия идёт как есть.
        common = dict(execution_id=execution.execution_id, trade_id=row.trade_id, filled_quantity=execution.lots,
                      price=execution.price, fee=execution.fee, timestamp=execution.at, fee_source=FeeSource.BROKER)
        if row.kind in ENTRY_KINDS:
            done = self._done_through(row.trade_id, ENTRY_KINDS, lambda other: other.command_id == row.command_id,
                                      execution)
            self._apply_entry_fill(view, execution)
            self._applied[execution.execution_id] = (row.trade_id, {"position": execution.lots,
                                                                    "entry": execution.lots})
            status = ExecutionStatus.FILL if done >= row.lots else ExecutionStatus.PARTIAL
            # Вход стоп-заявкой (порождённая заявка или рынок при пройденном уровне): ориентир — цена срабатывания.
            reason = "stop-fill" if row.order_type == "market" else "limit-fill"
            return ExecutionEvent(command_id=row.command_id, order_id=row.command_id, status=status, reason=reason,
                                  reference_price=row.price, reference_kind="signal", order_side=plan.side,
                                  slippage_source="broker", **common)
        removed = min(view.position, execution.lots)
        view.position -= removed
        applied: dict = {"position": -removed}
        self._applied[execution.execution_id] = (row.trade_id, applied)
        if row.kind == "target":
            view.target_filled[row.target_id] = view.target_filled.get(row.target_id, 0) + execution.lots
            applied["target"] = (row.target_id, execution.lots)
            target = next((t for t in plan.targets if t.target_id == row.target_id), None)
            command = f"{row.trade_id}:pv:tp:{row.target_id}:{execution.execution_id.removeprefix(self._fill)}"
            return ExecutionEvent(command_id=command, order_id=command, status=ExecutionStatus.FILL,
                                  reason=f"tp:{row.target_id}",
                                  reference_price=None if target is None else target.price, reference_kind="target",
                                  order_side=view.exit_side, slippage_source="broker", **common)
        if row.kind == "exit_limit":
            status = ExecutionStatus.FILL if view.position <= 0 else ExecutionStatus.PARTIAL
            if view.position <= 0 and view.exit_limit is not None and view.exit_limit.command_id == row.command_id:
                view.exit_limit = None        # лимит закрыл сделку сам: снимать его некому
            return ExecutionEvent(command_id=row.command_id, order_id=row.command_id, status=status,
                                  reason=view.limit_reasons.get(row.command_id, "limit-exit"),
                                  reference_price=row.price, reference_kind="limit-exit",
                                  order_side=view.exit_side, slippage_source="broker", **common)
        job = self._jobs.get(row.trade_id)
        if job is not None and job.job_id == row.job:
            job.executed += execution.lots
            applied["job"] = (job.job_id, execution.lots)
        if ":pv:stop:" in row.job:
            command = f"{row.job}:{execution.execution_id.removeprefix(self._fill)}"
            return ExecutionEvent(command_id=command, order_id=command, status=ExecutionStatus.FILL, reason="protective",
                                  reference_price=view.confirmed_stop, reference_kind="stop",
                                  order_side=view.exit_side, slippage_source="broker", **common)
        done = self._done_through(row.trade_id, EXIT_KINDS, lambda other: other.job == row.job, execution)
        total = job.quantity if job is not None and job.job_id == row.job and job.quantity else None
        status = ExecutionStatus.FILL if total is None or done >= total else ExecutionStatus.PARTIAL
        if total is None and view.position > 0:
            status = ExecutionStatus.PARTIAL
        return ExecutionEvent(command_id=row.job, order_id=row.job, status=status, reason=job.reason if job else "exit",
                              reference_price=job.reference if job else None, reference_kind="market-exit",
                              order_side=view.exit_side, slippage_source="broker", **common)

    def refuse_execution(self, event: ExecutionEvent, reason: str) -> None:
        """Журнал сделок не принял исполнение брокера: откат представления, исполнение — «отвергнуто».

        Исполнение было на счёте, поэтому оно не прячется «в пути»: расхождение со счётом покажет сверка
        тревогой и заморозкой входов инструмента, выходы сделки работают от позиции журнала.
        """
        with self._lock:
            self._ledger.refuse(event.execution_id)
            trade_id, applied = self._applied.pop(event.execution_id, (event.trade_id, {}))
            view = self._views.get(trade_id)
            if view is not None:
                view.position -= applied.get("position", 0)
                view.entry_quantity -= applied.get("entry", 0)
                if "target" in applied:
                    target_id, lots = applied["target"]
                    view.target_filled[target_id] = view.target_filled.get(target_id, 0) - lots
            if "job" in applied:
                job_id, lots = applied["job"]
                for job in (self._jobs.get(trade_id), *self._queued.get(trade_id, ())):
                    if job is not None and job.job_id == job_id:
                        job.executed -= lots
            log.error("Исполнение брокера по сделке %s на %d лот. не принято журналом (%s): на счёте вне журнала — "
                      "расхождение покажет сверка", trade_id, event.filled_quantity, reason)

    def _done_through(self, trade_id: str, kinds, same, execution: LedgerExecution) -> int:
        """Лоты команды по её заявкам до этой сделки биржи включительно (порядок прихода)."""
        rows = [other for other in self._ledger.orders(trade_id=trade_id, kinds=kinds) if same(other)]
        items = sorted((e for other in rows for e in self._ledger.executions(other.key)), key=lambda e: e.at)
        total = 0
        for item in items:
            total += item.lots
            if item.execution_id == execution.execution_id:
                break
        return total

    def _apply_entry_fill(self, view: TradeView, execution: LedgerExecution) -> None:
        if view.opened_at is None or _utc(execution.at) < _utc(view.opened_at):
            view.opened_at = execution.at
        previous = view.position
        view.position += execution.lots
        view.entry_quantity += execution.lots
        view.average = execution.price if view.average is None or previous == 0 else (
            (view.average * previous + execution.price * execution.lots) / view.position)
        current = view.plan.algorithm_version == "economics-v2"
        rebased = rebase_on_average(view.original_plan if current else view.plan, view.average)
        if current:
            previous_targets = {t.target_id: t for t in view.plan.targets}
            rebased = replace(rebased, targets=tuple(previous_targets[t.target_id]
                              if view.target_filled.get(t.target_id, 0) else t for t in rebased.targets))
        view.plan = rebased
        view.confirmed_stop = (max(view.confirmed_stop, view.plan.stop_price) if view.plan.side == "BUY"
                               else min(view.confirmed_stop, view.plan.stop_price)) \
            if view.confirmed_stop is not None and current else view.plan.stop_price

    # --- сводка -------------------------------------------------------------
    def in_flight_instruments(self) -> set[str]:
        with self._lock:
            pending = {self._ledger.get(e.key).instrument_uid for e in self._ledger.pending_executions()
                       if not self._journal_has(e.execution_id)}
            return pending | {row.instrument_uid for row in self._ledger.orders(live=True)
                              if row.state in (SENDING, UNKNOWN, CANCELLING) or _generated(row)} \
                | self.stop_in_flight_uids(self._clock())

    def last_closes(self) -> dict[str, Decimal]:
        """Закрытие последней минуты ядра по ключу инструмента контура (предохранитель дневного убытка)."""
        with self._lock:
            return dict(self._last_close)

    def live_orders(self) -> list[LedgerOrder]:
        return self._ledger.orders(live=True)

    def entry_stops(self) -> list[LedgerOrder]:
        """Принятые стоп-заявки входа: в сверке они — стоп-заявки инструмента (решение 6)."""
        return [row for row in self._ledger.orders(live=True, kinds=("entry",))
                if row.order_type == "stop" and row.state in (ACCEPTED, CANCELLING)]

    def open_positions(self) -> dict[str, int]:
        """Знаковые лоты открытых сделок по UID брокера (сверщик)."""
        with self._lock:
            result: dict[str, int] = {}
            for view in self._views.values():
                if view.position > 0:
                    card = self._card_for(view.plan.instrument_id)
                    uid = card.uid if card is not None else view.plan.instrument_id
                    sign = 1 if view.plan.side == "BUY" else -1
                    result[uid] = result.get(uid, 0) + sign * view.position
            return result

    def busy(self) -> bool:
        """Есть ли открытые позиции или незавершённые заявки — контур ещё не может завершиться."""
        with self._lock:
            return any(view.position > 0 for view in self._views.values()) or bool(self._ledger.orders(live=True)) \
                or self.live_stop_count() > 0

    # --- служебное ------------------------------------------------------------
    def _notify(self, kind: str, row: LedgerOrder, **fields) -> None:
        self._publish(Event.broker_order(
            kind, contour=self._contour, trade_id=row.trade_id, event_id=str(uuid.uuid4()),
            instrument=self._display(row.instrument_uid), bar_time=self._clock(), order=row.kind, order_type=row.order_type, side=row.side,
            lots=row.lots, price=row.price,
            broker_order=row.broker_order_id[-4:] if row.broker_order_id else None, **fields))

    @staticmethod
    def _outcome(action: TradeAction, now: datetime, status: ExecutionStatus, reason: str) -> ExecutionEvent:
        return LiveBroker._outcome_ids(action.command_id, action.trade_id, now, status, reason)

    @staticmethod
    def _outcome_ids(command_id: str, trade_id: str, now: datetime, status: ExecutionStatus,
                     reason: str) -> ExecutionEvent:
        execution_id = f"{command_id}:{status.value}"
        if status is ExecutionStatus.CANCEL:
            execution_id = f"cancel:{trade_id}:{(reason or 'cancel').replace(':', '-')}:{command_id}"
        return ExecutionEvent(execution_id=execution_id, order_id=command_id, command_id=command_id,
                              trade_id=trade_id, status=status, filled_quantity=0, price=None, fee=Decimal("0"),
                              timestamp=now, reason=reason, fee_source=FeeSource.UNKNOWN)


def _generated(row: LedgerOrder) -> bool:
    """Заявку породила стоп-заявка брокера: нашего ключа у брокера нет, её знают только по номеру."""
    return row.kind == "broker_stop" or (row.kind in ENTRY_KINDS and row.order_type == "market"
                                         and row.key != order_key(row.command_id))


def _utc_naive(moment: datetime) -> datetime:
    return moment if moment.tzinfo is None else moment.astimezone(timezone.utc).replace(tzinfo=None)


def _broker_reject(reason: str | None) -> bool:
    """Отказ, который видел брокер: ``broker:<код>`` или исчерпанный повтор частоты; проверки до отправки — нет."""
    return bool(reason) and (reason.startswith("broker:") or reason == "rate-limited")


def _utc(moment: datetime) -> datetime:
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)
