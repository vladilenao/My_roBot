"""Процесс контура на брокере (add-sandbox-contour, add-tinvest-orders).

Допуск до первого шага. При ``orders = false`` — шаг раз в ``step_secs``:
целевое состояние из ``core.sqlite3``, сверка по расписанию, ``status.json``;
остановка любого режима — выход на шаге её применения, счёт не трогается.

При ``orders = true`` после допуска поднимается торговая часть эмуляции с
``LiveBroker`` (design.md решение 1): до первого тика разбираются
незавершённые заявки и непроведённые исполнения, проходит сверка; затем бот
работает на главном потоке, а слой брокера (исполнения, капитал, ГО, сверка,
``status.json``) — на границах тика и в опросе между тиками. Пульс ядра идёт
своим потоком (``CorePulse``) и через ``touch`` освежает ``alive_at``.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from src.assembly.contour_control import STATUS_FILE, write_status
from src.assembly.core_state import read_desired
from src.broker_contour.admission import AdmissionError, admit_account, check_settings
from src.broker_contour.notify import BrokerNotifier
from src.broker_contour.orders import ACCEPTED, PARTIAL
from src.broker_contour.port import AccountSnapshot, BrokerCallError, BrokerOutage, BrokerSession, TradingSession
from src.broker_contour.reconcile import JournalView, Reconciler
from src.broker_contour.store import BROKER_DATABASE_FILE, BrokerStore
from src.catalog import BindingCatalog
from src.logging_setup import get_logger, register_secrets

log = get_logger(__name__)

STEP_SECS = 10
OUTAGE_RETRY_SECS = 60        # допуск в плановом окне брокера повторяется раз в минуту (add-finam-contour)
STOPPED, FAILED, RUNNING, STARTING = "stopped", "failed", "running", "starting"
# Связь со счётом в status.json: снимок прочитан · брокер не ответил · брокер в плановом окне обслуживания.
LINK_OK, LINK_LOST, LINK_MAINTENANCE = "ok", "lost", "maintenance"
OUTAGE_REASON = "окно обслуживания брокера"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def _first_start_note(admitted) -> str | None:
    """Отпечаток записан сейчас, а счёт не пуст (add-account-contour): причина первой тревоги сверки."""
    snapshot = admitted.snapshot
    if not admitted.fingerprint_created or admitted.facts is None:
        return None
    names = sorted({name for name, _ in snapshot.holdings} | set(snapshot.orders) | set(snapshot.stop_orders))
    return f"Счёт не пуст на первом старте: {', '.join(names)}" if names else None


def _admission_card(facts: dict | None) -> dict:
    """Права токена и предупреждения допуска «Счёта» для карточки старта."""
    if facts is None:
        return {}
    return {"access_level": facts.get("access_level"), "warnings": list(facts.get("warnings") or ())}


@dataclass(frozen=True)
class BrokerContourSettings:
    contour_id: str
    kind: str                             # вид контура из описания (refactor-broker-port): sandbox · account
    broker: str
    directory: Path
    core_db: Path
    version: str
    token: str | None
    token_env: str
    bot_token: str | None
    bot_env: str
    channel_id: str | None
    channel_env: str
    reconcile_every_secs: float
    # Снимок справочника привязок (refactor-binding-catalog): индекс ``id → привязка`` для состава.
    catalog: BindingCatalog
    step_secs: float = STEP_SECS
    # Перечитать справочник с проверкой (add-binding-catalog-edit): ревизии на ходу; None — снимок старта навсегда.
    catalog_load: Callable[[], BindingCatalog] | None = None
    orders: bool = False
    exit_policy: object = None
    max_daily_loss_pct: float = 3.0       # предохранители (add-account-guards)
    max_rejects_in_row: int = 3
    account_id: str | None = None         # номер счёта «Счёта» из окружения (add-account-contour); у песочницы нет
    account_id_env: str | None = None
    provider: str | None = None           # брокер адаптера из описания: tinvest · finam (add-finam-contour)


class BrokerContour:
    """Процесс контура на брокере.

    ``session_factory()`` — контекстный менеджер открытой сессии брокера (``BrokerSession``): её собирает
    точка сборки ``run.py`` из адаптера брокера (refactor-broker-port). SDK брокера процесс не знает.
    """

    def __init__(self, settings: BrokerContourSettings, *, session_factory: Callable, bus, stop,
                 pid: int, clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
                 trading_factory: Callable | None = None):
        self.settings = settings
        self._fee_probes = None
        # ``trading_factory(trading, control, strategies)`` — торговая часть эмуляции (run.py);
        # нужна только при ``orders = true``.
        self._trading_factory = trading_factory
        self._bus = bus
        self._core_link = "ok"
        self._holder: dict | None = None     # брокер, менеджер и комиссии контура с заявками
        self._capital: Decimal | None = None
        self._guards_read: datetime | None = None
        settings.directory.mkdir(parents=True, exist_ok=True)
        self._session_factory = session_factory
        self._stop = stop
        self._pid = pid
        self._clock = clock
        self._lock = threading.Lock()
        self.notifier = BrokerNotifier(bus, contour=settings.contour_id)
        self._status = {"contour_id": settings.contour_id, "kind": settings.kind, "broker": settings.provider,
                        "state": STARTING,
                        "applied_generation": None, "stop_mode": None, "version": settings.version, "pid": pid,
                        "members": [], "account": None, "capital": None, "positions": [], "orders": 0,
                        "stop_orders": 0, "frozen": [], "last_reconcile_at": None, "account_link": None,
                        "core_link": "ok", "reason": None, "exited_at": None, "exit_reason": None,
                        "orders_enabled": settings.orders, "trades": 0, "orders_in_flight": 0,
                        "stream_link": None, "account_at": None, "execution_holds": [], "admission": None}
        self._generation: int | None = None

    # --- status.json ------------------------------------------------------
    def _write(self, **fields) -> None:
        with self._lock:
            self._status.update(fields)
            payload = {**self._status, "alive_at": _now(), "updated_at": _now()}
            try:
                write_status(self.settings.directory / STATUS_FILE, payload)
            except OSError as exc:
                log.warning("status.json контура не записан (%s)", type(exc).__name__)

    def touch(self, link: str) -> None:
        """Пульс ядра (поток ``CorePulse``): связь и свежий ``alive_at`` без ожидания шага."""
        self._core_link = link
        self._write(core_link=link)

    # --- жизнь процесса ---------------------------------------------------
    def run(self) -> int:
        settings = self.settings
        try:
            check_settings(token=settings.token, token_env=settings.token_env, bot_token=settings.bot_token,
                           bot_env=settings.bot_env, channel_id=settings.channel_id, channel_env=settings.channel_env,
                           account_id=settings.account_id, account_id_env=settings.account_id_env)
        except AdmissionError as exc:
            return self._refuse(exc)
        store = BrokerStore(settings.directory / BROKER_DATABASE_FILE)
        while True:
            admitted = None
            try:
                with self._session_factory() as session:
                    try:
                        admitted = admit_account(session, store, broker=settings.broker)
                    except AdmissionError as exc:
                        return self._refuse(exc)
                    if settings.orders:
                        return self._serve_trading(session, store, admitted)
                    return self._serve(session, store, admitted)
            except BrokerOutage as exc:
                if admitted is not None:        # после допуска окно не ждут: прежний отказ
                    return self._refuse(AdmissionError(f"Брокер недоступен: {exc}", alarm=True))
                if not self._wait_outage(exc):
                    return self._stopped_waiting()
            except BrokerCallError as exc:
                return self._refuse(AdmissionError(f"Брокер недоступен: {exc}", alarm=True))

    def _wait_outage(self, exc: BrokerOutage) -> bool:
        """Допуск в плановом окне брокера: без тревоги, ``starting`` с причиной, повтор через минуту.

        ``False`` — пока ждали, пришла остановка (из stdin или целевого состояния ядра).
        """
        log.info("Контур %s ждёт конца окна обслуживания брокера (%s)", self.settings.contour_id, exc.code)
        self._write(state=STARTING, reason=OUTAGE_REASON, account_link=LINK_MAINTENANCE)
        self._apply(read_desired(self.settings.core_db, self.settings.contour_id))
        if self._stop.requested.is_set():
            return False
        return not self._stop.requested.wait(OUTAGE_RETRY_SECS)

    def _stopped_waiting(self) -> int:
        reason = self._stop.reason or "остановка"
        log.info("Контур %s остановлен до допуска: %s", self.settings.contour_id, reason)
        self._write(state=STOPPED, exited_at=_now(), exit_reason=reason)
        return 0

    def _refuse(self, exc: AdmissionError) -> int:
        log.error("Контур %s не стартует: %s", self.settings.contour_id, exc.reason)
        print(f"Контур {self.settings.contour_id} не стартует: {exc.reason}")
        if exc.alarm:
            self.notifier.account_tail = exc.account_tail
            self.notifier.refused(exc.reason)
        self._write(state=FAILED, reason=exc.reason, exited_at=_now(), exit_reason=exc.reason)
        return 2

    def _serve(self, session: BrokerSession, store: BrokerStore, admitted) -> int:
        settings = self.settings
        account = admitted.account
        register_secrets([account.account_id])
        self.notifier.account_tail = account.masked
        reconciler = Reconciler(store=store, notifier=self.notifier, account_tail=account.masked,
                                every_secs=settings.reconcile_every_secs)
        reconciler.note = _first_start_note(admitted)
        self._fee_probes = session.fee_probes(settings.directory / BROKER_DATABASE_FILE)
        desired = read_desired(settings.core_db, settings.contour_id)
        self._apply(desired)
        self._account(admitted.snapshot)
        if admitted.facts is not None:
            self._write(admission=admitted.facts)
        self.notifier.started(admitted.snapshot, bindings=len(self._status["members"]), generation=self._generation,
                              orders_enabled=False, **_admission_card(admitted.facts))
        log.info("Контур %s запущен: счёт %s, поколение %s", settings.contour_id, account.masked, self._generation)
        self._reconcile(reconciler, session, account, admitted.snapshot)
        self._write(state=RUNNING, account=account.masked, account_link=LINK_OK, reason=None)
        while not self._stop.requested.wait(settings.step_secs):
            self.step(session, account, reconciler)
        reason = self._stop.reason or "цикл завершён"
        self._final_account(session, account)
        self.notifier.stopped(reason)
        self._write(state=STOPPED, exited_at=_now(), exit_reason=reason)
        log.info("Контур %s остановлен: %s", settings.contour_id, reason)
        return 0

    def step(self, session: BrokerSession, account, reconciler: Reconciler) -> None:
        """Один шаг: целевое состояние, сверка по расписанию, ``status.json``."""
        self._apply(read_desired(self.settings.core_db, self.settings.contour_id))
        if self._stop.requested.is_set():
            return
        if reconciler.due(self._clock()):
            self._reconcile(reconciler, session, account)
        self._write()

    def _apply(self, desired) -> None:
        if desired is None:
            return
        if desired.generation != self._generation:
            self._generation = desired.generation
            members = [{"key": member.key, "name": member.key, "state": "watching" if member.active else "removed"}
                       for member in desired.members]
            self._write(applied_generation=desired.generation, members=members, stop_mode=desired.stop_mode)
            log.info("Контур %s: применено поколение %s", self.settings.contour_id, desired.generation)
        if not desired.running and desired.stop_mode:
            # С2: своих сделок нет — остановка любого режима завершает процесс; счёт не трогается.
            self._stop.request(f"остановка командой ({desired.stop_mode})")

    def _read(self, session: BrokerSession, account) -> tuple[str, AccountSnapshot | None]:
        """Снимок счёта одним методом (add-finam-contour, решение 8): ``(связь, снимок или None)``.

        ``lost`` — брокер не ответил, ``maintenance`` — брокер в плановом окне обслуживания.
        """
        try:
            return LINK_OK, session.read_account(account)
        except BrokerOutage as exc:
            log.info("Счёт не прочитан: окно обслуживания брокера (%s)", exc.code)
            return LINK_MAINTENANCE, None
        except BrokerCallError as exc:
            log.warning("Счёт не прочитан (%s)", exc.code)
            return LINK_LOST, None

    def _account(self, snapshot: AccountSnapshot) -> None:
        # ``account_at`` — момент снимка: позиции и заявки в статусе верны на него, а не на «сейчас».
        self._write(**snapshot.payload(), account_link=LINK_OK, account_at=_now())

    def _final_account(self, session: BrokerSession, account) -> None:
        """Снимок счёта перед STOPPED (fix-sandbox-restart-safety): после остановки статус не обновит никто.

        Без него ``status.json`` показывал позиции последней сверки — до выхода ``close_all``. Брокер не
        ответил — снимок прежний, ``account_link: lost`` говорит, что он мог устареть.
        """
        link, snapshot = self._read(session, account)
        if snapshot is None:
            self._write(account_link=link)
            return
        self._capital = snapshot.rub
        self._account(snapshot)

    def _reconcile(self, reconciler: Reconciler, session: BrokerSession, account,
                   snapshot: AccountSnapshot | None = None) -> None:
        now = self._clock()
        if snapshot is None:
            link, snapshot = self._read(session, account)
            if snapshot is None:
                report = reconciler.run(now, None, planned=link == LINK_MAINTENANCE)
                self._write(account_link=link, last_reconcile_at=report["at"])
                return
            self._account(snapshot)
        report = reconciler.run(now, snapshot, JournalView())
        self._write(frozen=report["frozen"], last_reconcile_at=report["at"])
        if self._fee_probes is not None:
            self._fee_probes.observe(now, snapshot)
            self._fee_probes.run(account, now)

    # --- торговля привязками (add-tinvest-orders) -----------------------------
    def _serve_trading(self, session: TradingSession, store: BrokerStore, admitted) -> int:
        from src.assembly.contour import BrokerTrading
        from src.broker_contour.broker import ExitPolicy, LiveBroker
        from src.broker_contour.contours import order_features
        from src.broker_contour.control import BrokerControl
        from src.broker_contour.guards import Guards, GuardStore
        from src.broker_contour.orders import OrderLedger
        from src.broker_contour.prices import PriceBook
        from src.broker_contour.stops import StopLedger
        from src.broker_contour.stream import OrderStream
        from src.trade_management.manager import _entry_ttl_seconds

        settings = self.settings
        account = admitted.account
        admitted_at = self._clock()         # снимок допуска не новее: сделки, разобранные дальше, — после него
        register_secrets([account.account_id])
        self.notifier.account_tail = account.masked
        book = PriceBook()                  # карточки цен — общие у брокера контура и адаптера
        link = session.trading(account, book)
        ledger = OrderLedger(settings.directory / BROKER_DATABASE_FILE)
        stops = StopLedger(ledger)          # стоп у брокера (add-broker-protection)
        guards = Guards(GuardStore(ledger), max_daily_loss_pct=settings.max_daily_loss_pct,
                        max_rejects_in_row=settings.max_rejects_in_row, clock=self._clock,
                        tripped=lambda state: self._guard_event(guards, state, None),
                        cleared=lambda state, why: self._guard_event(guards, state, why))
        reconciler = Reconciler(store=store, notifier=self.notifier, account_tail=account.masked,
                                every_secs=settings.reconcile_every_secs)
        reconciler.note = _first_start_note(admitted)
        self._capital = admitted.snapshot.rub
        self._account(admitted.snapshot)
        holder: dict = {}
        self._holder = holder
        holder["drift"] = self._drift_watch(store)
        # Расходы счёта без сделки (add-finam-compare): дневная комиссия Финама — в broker.sqlite3 контура.
        holder["account_fees"] = None if link.account_fees is None else link.account_fees(store)

        def broker_factory(storage):
            holder["storage"] = storage
            def journal_has(execution_id: str) -> bool:
                return storage.connection.execute(
                    "SELECT 1 FROM fills WHERE execution_id=? UNION SELECT 1 FROM events WHERE event_id=?",
                    (execution_id, execution_id)).fetchone() is not None

            broker = LiveBroker(link.api, ledger, contour=settings.contour_id, book=book,
                                fills_prefix=link.fills_prefix, margin_every=link.margin_every,
                                margin_limits=link.margin_limits,
                                policy=settings.exit_policy or ExitPolicy(), publish=self._bus.publish,
                                journal_has=journal_has, entry_ttl=_entry_ttl_seconds, clock=self._clock,
                                stops=stops, order_outcome=guards.order_outcome,
                                features=order_features(settings.contour_id))
            holder["broker"] = broker
            # Настоящие комиссии брокера (add-account-vs-emulation-report): источник — у адаптера.
            holder["fees"] = (None if link.fee_source is None
                              else link.fee_source(lambda: storage.connection, ledger))
            # Ставка комиссии инструмента до клиринга (fix-finam-fee-estimate).
            holder["commission_rate"] = (None if link.commission_rate is None
                                         else link.commission_rate(lambda: storage.connection))
            return broker

        # Свои изменяемые словари стратегий: в них управление кладёт привязки состава контура.
        strategies: tuple[dict, dict] = ({}, {})
        follower = None
        if settings.catalog_load is not None:
            from src.catalog.live import CatalogFollower

            follower = CatalogFollower(settings.core_db, catalog=settings.catalog, load=settings.catalog_load,
                                       contour_id=settings.contour_id)
        control = BrokerControl(
            core_db=settings.core_db, contour_id=settings.contour_id,
            index=settings.catalog.index(), strategies=strategies, catalog=follower,
            on_catalog=self._catalog_changed,
            request_stop=self._stop.request, status=self._write, poll=lambda: self._poll(holder, session, account,
                                                                                         reconciler),
            broker_busy=lambda: holder["broker"].busy() if "broker" in holder else False,
            core_lost=lambda: self._core_link == "lost")
        self._control = control
        trading = BrokerTrading(broker_factory=broker_factory, capital=lambda: self._capital,
                                initial_deposit=admitted.snapshot.rub, poll=control.apply,
                                execution_alarm=self._execution_alarm,
                                commission_rate=None if link.commission_rate is None else
                                lambda instrument, now: holder["commission_rate"](instrument, now))
        contour = self._trading_factory(trading, control, strategies)
        stream = None
        try:
            contour.build()
            broker, manager = holder["broker"], contour.runtime.trade_manager
            holder["manager"] = manager
            holder["guards"] = guards
            guards.attach(manager)              # сработавшие предохранители — до первого тика (add-account-guards)
            self._write(guards=guards.states())
            if admitted.facts is not None:      # факты допуска «Счёта» (add-account-contour)
                self._write(admission=admitted.facts)
            # До первого тика: «отправлена» без ответа и «неизвестно» — поиск по ключу; непроведённые
            # исполнения — в журнал; затем сверка (design.md решение 8).
            now = self._clock()
            broker.refresh_margins(now)
            broker.recover(now)
            self._consume(broker, manager)
            # Стопы — до сверки и первого тика: исполненные за простой проведены, недостающие поставлены,
            # лишние срезаны по позиции счёта (add-broker-protection, решение 6). Сверка читает счёт заново:
            # снимок допуска — до этих стоп-заявок.
            broker.set_account_positions(self._positions_by_uid(admitted.snapshot), at=admitted_at)
            broker.service(self._clock())
            self._consume(broker, manager)
            self._reconcile_trading(reconciler, session, account, broker, manager)
            stream = OrderStream(link.api, broker, stop=self._stop.requested)
            stream.start()
            desired = read_desired(settings.core_db, settings.contour_id)
            self.notifier.started(admitted.snapshot, bindings=0 if desired is None else
                                  sum(1 for member in desired.members if member.active),
                                  generation=None if desired is None else desired.generation, orders_enabled=True,
                                  **_admission_card(admitted.facts))
            log.info("Контур %s запущен с заявками: счёт %s", settings.contour_id, account.masked)
            self._write(state=RUNNING, account=account.masked, account_link=LINK_OK, reason=None)
            contour.run(contour.waiter())
        finally:
            if stream is not None:
                stream.close()
            contour.close()
        reason = self._stop.reason or "цикл завершён"
        broker = holder.get("broker")
        positions = sum(1 for lots in broker.open_positions().values() if lots) if broker is not None else 0
        broker_stops = len(broker.active_stops()) if broker is not None else 0
        self._final_account(session, account)
        self.notifier.stopped(reason, open_positions=positions, broker_stops=broker_stops)
        self._write(state=STOPPED, exited_at=_now(), exit_reason=reason)
        ledger.close()
        log.info("Контур %s остановлен: %s", settings.contour_id, reason)
        return 0

    def _drift_watch(self, store: BrokerStore):
        """Правило отключения участников (add-launch-guard): только у контура вида «счёт»; песочнице — ``None``."""
        from src.broker_contour import ACCOUNT
        from src.broker_contour.contours import live_contour
        from src.broker_contour.drift import DriftWatch
        from src.config import DATABASE_FILE

        contour_id = self.settings.contour_id
        spec = live_contour(contour_id)
        if spec is None or spec.kind != ACCOUNT:
            return None
        return DriftWatch(core_db=self.settings.core_db, contour_id=contour_id,
                          journal=self.settings.directory / DATABASE_FILE, store=store,
                          title=spec.name or contour_id, notify=self.notifier.drift_triggered, clock=self._clock)

    def _guards_tick(self, holder: dict) -> None:
        """Предохранители на опросе: убыток дня (не чаще раза в 10 с) и поколение сброса из ядра."""
        guards, broker, storage = holder.get("guards"), holder.get("broker"), holder.get("storage")
        if guards is None or broker is None:
            return
        guards.evaluate_daily(self._capital, getattr(storage, "connection", None), broker.last_closes())
        now = self._clock()
        if self._guards_read is None or (now - self._guards_read).total_seconds() >= 10:
            self._guards_read = now
            desired = read_desired(self.settings.core_db, self.settings.contour_id)
            guards.apply_reset(None if desired is None else desired.guards_reset)

    def _guard_event(self, guards, state, why: str | None) -> None:
        """Предохранитель сработал (``why is None``) или снят: сообщение в канал и ``guards`` в ``status.json``."""
        if why is None:
            self.notifier.guard_tripped(state.kind, state.detail, since=state.since, until=state.until)
        else:
            self.notifier.guard_cleared(state.kind, why)
        self._write(guards=guards.states())

    @staticmethod
    def _positions_by_uid(snapshot: AccountSnapshot) -> dict[str, int]:
        """Знаковые лоты счёта по UID: снимок хранит короткие имена, ``names`` — их UID."""
        by_name = {short: uid for uid, short in snapshot.names.items()}
        return {by_name.get(name, name): lots for name, lots in snapshot.holdings}

    def _catalog_changed(self, update, bindings: list[str]) -> None:
        """Привязки состава изменились в новой ревизии справочника: сообщение в канал контура (design.md решение 7)."""
        from src.catalog.live import journal_lines

        for binding_id in bindings:
            before, after, lines = journal_lines(update, binding_id)
            self.notifier.catalog_changed(binding_id, before=before, after=after, changes=lines,
                                          catalog_revision=update.catalog.revision)

    def _execution_alarm(self, raised, resumed, holds) -> None:
        """Сторож исполнения 1m: тревога и возобновление — в канал, текущие удержания — в ``status.json``."""
        if raised:
            self.notifier.execution_hold(raised)
        if resumed:
            self.notifier.execution_resumed(resumed)
        self._write(execution_holds=holds)

    def _consume(self, broker, manager) -> int:
        events = broker.drain_addressed_events()
        for event in events:
            manager.consume(event)
        return len(events)

    def _poll(self, holder: dict, session: TradingSession, account, reconciler: Reconciler) -> None:
        """Опрос между тиками и граница тика: исполнения, капитал, ГО, сверка, доставка команд."""
        broker, manager = holder.get("broker"), holder.get("manager")
        if broker is None or manager is None:
            return
        now = self._clock()
        broker.service(now)
        self._consume(broker, manager)
        if broker.fills_since_capital:
            broker.fills_since_capital = False
            try:
                self._capital = session.capital(account)
            except BrokerCallError as exc:
                log.warning("Капитал после исполнения не прочитан (%s)", exc.code)
        broker.refresh_margins(now)
        self._guards_tick(holder)
        if holder.get("drift") is not None:
            holder["drift"].tick()
        if reconciler.due(now):
            self._reconcile_trading(reconciler, session, account, broker, manager)
        try:
            manager.dispatch(now)
        except Exception as exc:  # noqa: BLE001 — доставка повторится на следующем опросе
            log.warning("Сбой доставки команд брокеру (%s)", type(exc).__name__)
        self._consume(broker, manager)
        positions, _ = manager.contour_remainder()
        self._write(trades=positions, orders_in_flight=len(broker.live_orders()), stream_link=broker.stream_link)

    def _reconcile_trading(self, reconciler: Reconciler, session: TradingSession, account, broker, manager,
                           snapshot: AccountSnapshot | None = None) -> None:
        """Сверка со своим журналом: позиции сделок, заявки в работе; «в пути» не сравнивается."""
        now = self._clock()
        self._consume(broker, manager)
        broker.service(now)                 # хранитель стопа — до снимка: свежие стоп-заявки уже в журнале
        self._consume(broker, manager)
        snapshot_at = self._clock()
        if snapshot is None:
            link, snapshot = self._read(session, account)
            if snapshot is None:
                report = reconciler.run(now, None, planned=link == LINK_MAINTENANCE)
                self._capital = None
                self._write(account_link=link, last_reconcile_at=report["at"])
                return
        self._capital = snapshot.rub
        self._account(snapshot)
        names = snapshot.names

        def name(uid: str) -> str:
            try:
                return session.short_name(uid, names)
            except BrokerCallError:
                return uid

        broker.set_account_positions(self._positions_by_uid(snapshot), at=snapshot_at)
        # Стоп-заявка входа — стоп-заявка инструмента, лимит выхода — заявка (add-broker-stop-entry-and-exits).
        journal = JournalView(
            holdings=tuple((name(uid), lots) for uid, lots in broker.open_positions().items() if lots),
            orders=tuple(name(row.instrument_uid) for row in broker.live_orders()
                         if row.broker_order_id and row.state in (ACCEPTED, PARTIAL) and row.order_type != "stop"),
            stop_orders=tuple(name(row.instrument_uid) for row in [*broker.active_stops(), *broker.entry_stops()]))
        in_flight = {name(uid) for uid in broker.in_flight_instruments()}
        report = reconciler.run(now, snapshot, journal, in_flight=in_flight)
        by_name = {short: uid for uid, short in names.items()}
        manager.freeze_instruments({broker.key_for(by_name.get(item, item)) for item in report["frozen"]})
        self._write(frozen=report["frozen"], last_reconcile_at=report["at"])
        self._sync_fees(manager)
        self._sync_account_fees()

    def _sync_account_fees(self) -> None:
        """Расходы счёта без сделки (add-finam-compare): источник сам решает, пора ли читать брокера."""
        source = self._holder.get("account_fees") if self._holder is not None else None
        if source is None:
            return
        try:
            source.run(self._clock())
        except Exception as exc:  # noqa: BLE001 — расход счёта не должен останавливать сверку и торговлю
            log.warning("Расходы счёта не прочитаны (%s)", type(exc).__name__)

    def _sync_fees(self, manager) -> None:
        """Настоящие комиссии из операций брокера в журнал сделок (add-account-vs-emulation-report)."""
        fees = self._holder.get("fees") if self._holder is not None else None
        if fees is None:
            return
        try:
            adjusted = sum(1 for event in fees.run(self._clock()) if manager.consume(event))
        except Exception as exc:  # noqa: BLE001 — комиссии не должны останавливать сверку и торговлю
            log.warning("Комиссии из операций не проведены (%s)", type(exc).__name__)
            return
        if adjusted:
            log.info("Комиссии брокера проведены по %d исполнениям", adjusted)
