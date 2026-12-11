"""Торговый контур: каналы, кластерный вердикт, торговая часть, оркестратор и отчёт истории."""

from src.market_context import (
    MarketContextCache,
    SRLevelsCalculator,
    TrendAnalyzer,
)

from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
import json

from src.decision import SignalFilter
from src.bot import TradingBot
from src.config import (
    ANALYSIS_DEPTH,
    MARKET_DATA_SETTINGS,
    HEARTBEAT_EVERY_TICKS,
    TICK_POLL_SECS,
    TICK_TIMEOUT_SECS,
    CLEARING_TIMES,
    INITIAL_DEPOSIT,
    DATABASE_FILE,
    JOURNAL_FILE,
    POSITIONS_FILE,
    RISK_LIMITS,
    AUDIT_FILE,
    AUDIT_MAX_BYTES,
    AUDIT_BACKUP_COUNT,
    CONTRACT_EXPIRY_BLOCK_DAYS,
    CONTRACT_EXPIRY_CLOSE_BEFORE_END_MIN,
    TRADING_DIRECTIONS,
    INTRADAY_SETTINGS,
    trading_enabled,
    TIMEFRAMES,
)
from src.data.timeutil import to_aware_utc, to_aware_utc_series, to_naive
from src.history.preflight import active_pairs
from src.history.selection import HistorySelection
from src.history.warmup import obligation_requirements, warmup_requirements
from src.history.contract_lifecycle import ConstantContractLifecycle, RolloverLifecycle
from src.history.report import (
    CalendarScheduleMetadata,
    MarketDataSync,
    REPORT_TXT,
    RunMetrics,
    collect_result,
    collect_rollover,
    completion_line,
    crash_line,
    write_report,
)
from src.scheduler.clock import HistoricalClock, as_aware
from src.data.htf_provider import HtfFrameProvider
from src.decision.filters import install as install_filters
from src.decision.filters.triple_screen import TripleScreenFilter
from src.events.bus import EventBus
from src.events.event import Event
from src.events.types import EventType
from src.instruments import Instrument, normalize_instrument
from src.instruments.model import instrument_key
from src.logging_setup import get_logger, log_rotation
from src.notifier import build_channels, close_channels


from dataclasses import dataclass

from src.assembly.services import ContourDemand
from src.catalog import BindingCatalog
# Общее с ядром — в нейтральном модуле; имена здесь, чтобы подмены в тестах
# и вызовы контура шли через этот модуль.
from src.assembly.contracts import (  # noqa: F401
    _instrument_ticker, _instrument_type, _load_contracts_metadata, _pattern_pairs, _token_client_context,
)

log = get_logger(__name__)


def _canonical_execution_boundaries(boundaries, aliases):
    """Map legacy ticker obligations to the UID used by live market pairs."""
    result = {}
    for identity, boundary in boundaries.items():
        key = aliases.get(identity, identity)
        previous = result.get(key)
        if previous is None or boundary[0] < previous[0]:
            result[key] = boundary
        elif boundary[0] == previous[0]:
            result[key] = (boundary[0], boundary[1] or previous[1])
    return result


def _market_obligations(boundaries, aliases, instruments, data_cache):
    """Обязательства журнала под UID рыночной пары (fix-live-pair-identity).

    Live-инструменты выбора не знают UID, поэтому их адрес — тикер, а полосы
    ищут обязательство по UID пары. Не найденная пара остаётся под прежним
    ключом: её переведёт следующий тик, когда пара зарегистрируется.
    """
    by_key = {instrument_key(instrument): instrument for instrument in instruments}
    result = {}
    for key, boundary in _canonical_execution_boundaries(boundaries, aliases).items():
        instrument = by_key.get(key)
        uid = (data_cache.pair_uid(instrument, "1m") if instrument is not None
               else _journal_pair_uid(data_cache, key))
        target = uid or key
        previous = result.get(target)
        if previous is None or boundary[0] < previous[0]:
            result[target] = boundary
        elif boundary[0] == previous[0]:
            result[target] = (boundary[0], boundary[1] or previous[1])
    return result


def _journal_pair_uid(data_cache, identity):
    """UID единственной 1m-пары, чей UID или тикер совпадает с адресом сделки в журнале."""
    found = {pair["uid"] for pair in data_cache.live_pairs()
             if pair["timeframe"] == "1m" and identity in (pair["uid"], pair["instrument"].ticker)}
    return found.pop() if len(found) == 1 else None


def _family_warmup(family, catalog: BindingCatalog):
    return warmup_requirements(family, catalog.future, _strategy_map(),
                              catalog.management_profiles(), catalog.triple_screens(), tuple(TIMEFRAMES))


def family_warmup(catalog: BindingCatalog):
    """Прогрев семейства фьючерса по привязкам справочника — для цепочек контрактов истории."""
    return lambda family: _family_warmup(family, catalog)


def _calendar_schedule(data_cache) -> CalendarScheduleMetadata | None:
    """Расписание, которым пользовался прогон; None — календаря у прогона нет."""
    calendar = getattr(data_cache, "market_calendar", None)
    usage = getattr(calendar, "usage", None)
    if not callable(usage):
        return None
    try:
        return CalendarScheduleMetadata(**usage())
    except Exception as exc:  # отчёт не должен падать из-за диагностики
        log.warning("Сводка расписания для отчёта не собрана: %s", exc)
        return None


def _strategy_admissions(session, storage) -> tuple:
    """Сигналы и недопуски по привязкам для отчёта; сбой диагностики отчёт не роняет."""
    stats = getattr(session, "admission_stats", None)
    if stats is None:
        return ()
    try:
        from src.history.admission_stats import trades_by_assignment

        return stats.rows(trades_by_assignment(storage.connection))
    except Exception as exc:
        log.warning("Недопуски по стратегиям для отчёта не собраны: %s", type(exc).__name__)
        return ()


# Исторический прогон переписывает аудит не чаще раза в столько секунд
# настоящего времени, а CSV собирает один раз в конце: проекции собираются из всей
# истории журнала, и экспорт после каждой транзакции замедлял тик пропорционально
# числу накопленных сделок. По ходу прогона данные сделок — в базе журнала.
HISTORY_EXPORT_INTERVAL_SEC = 30.0


def _finish_history(
    storage, session, data_cache, timeline, state_dir,
    market_data_sync: MarketDataSync | None = None, bindings=None,
) -> None:
    """Отчёт и одна строка консоли — и для штатного, и для аварийного финиша."""
    if storage is None:
        return
    # CSV прогона собираются здесь, до отчёта: на диске они совпадают с базой и при аварийном финише.
    try:
        storage.flush_exports()
    except Exception as exc:
        log.warning("Не удалось дописать CSV и аудит журнала сделок: %s", type(exc).__name__)
    original_reason = session.stop_reason()
    lifecycle = getattr(session, "contract_lifecycle", None)
    if isinstance(lifecycle, RolloverLifecycle):
        lifecycle.finish(timeline.now())
        if any(state["phase"] == "DRAINING" for state in lifecycle.states.values()):
            session.mark_contract_failure("старые обязательства не завершены к концу прогона")
    reason = session.stop_reason()
    crashed = not original_reason
    longest_gap = getattr(data_cache, "longest_gap", None)
    exhaustion = getattr(session, "exhaustion", None)
    last_processed = getattr(data_cache, "last_processed_bar", None)
    metrics = RunMetrics(
        start=session.start,
        end=session.end,
        ticks=session.ticks_done(),
        missed_bars=data_cache.missed_bars,
        gaps=getattr(data_cache, "gaps", 0),
        longest_gap_seconds=0.0 if longest_gap is None else longest_gap.total_seconds(),
        covered=bool(getattr(session, "covered", False)),
        stop_reason=reason or "остановлено оператором",
        market_now=to_naive(timeline.now()),
        crashed=crashed,
        horizon_start=None if exhaustion is None else exhaustion.horizon_start,
        horizon_end=None if exhaustion is None else exhaustion.horizon_end,
        horizon_limited=bool(getattr(exhaustion, "horizon_limited", False)),
        market_data_sync=market_data_sync or MarketDataSync(),
        boundary_checks=tuple(getattr(session, "boundary_checks", ())),
        last_processed_bar=last_processed if isinstance(last_processed, datetime) else None,
        terminal_gap=bool(getattr(session, "terminal_gap", None)),
        rollover=collect_rollover(storage, lifecycle.selection) if isinstance(lifecycle, RolloverLifecycle) else None,
        calendar_schedule=_calendar_schedule(data_cache),
        log_rotation=log_rotation(),
        strategy_admissions=_strategy_admissions(session, storage),
        bindings=None if bindings is None else tuple(bindings),
        cluster_bars=getattr(session, "cluster_bars", None),
    )
    write_report(
        state_dir, metrics, collect_result(storage), source=str(state_dir / DATABASE_FILE)
    )
    print(crash_line(metrics) if crashed else completion_line(state_dir / REPORT_TXT))


def _run_bot(instruments, bus, runtime, data_cache, timeline, session=None, live_waiter=None,
             update_obligations=None, after_tick=None, control=None, forget=None, strategies=None,
             poll=None, binding_inputs=None, *, catalog: BindingCatalog) -> None:
    # Свои словари стратегий у контура на брокере (состав привязок); иначе — все привязки справочника.
    share_strategies, future_strategies = strategies or catalog.strategies

    def post_tick(ready_tfs):
        # Желаемое ядра применяется на границе тика, до сопровождения и исполнения (add-control-api).
        if control is not None:
            control.before_tick()
        # Обязательства после тика контур считает сам и передаёт службам.
        if update_obligations is not None and runtime.storage is not None:
            update_obligations(_market_obligations(
                runtime.storage.execution_bar_boundaries(), runtime.execution_aliases,
                runtime.execution_instruments, data_cache))
        result = runtime.post_tick(ready_tfs) if runtime.post_tick is not None else True
        if runtime.storage is not None:
            # Отложенный аудит журнала догоняет базу и в затишье без транзакций.
            try:
                runtime.storage.export_if_due()
            except Exception as exc:
                log.warning("Не удалось обновить CSV и аудит журнала сделок: %s", type(exc).__name__)
        if control is not None:
            control.after_tick()
        # Курсор ленты подтверждается только после commit тика.
        if after_tick is not None and result is not False:
            after_tick()
        return result

    bot = TradingBot(
        instruments=instruments,
        bus=bus,
        strategy_map=_strategy_map(),
        data_cache=data_cache,
        timeline=timeline,
        share_strategies=share_strategies,
        future_strategies=future_strategies,
        heartbeat_every_ticks=HEARTBEAT_EVERY_TICKS,
        tick_poll_secs=TICK_POLL_SECS,
        tick_timeout_secs=TICK_TIMEOUT_SECS,
        market_data_settings=MARKET_DATA_SETTINGS,
        live_data_waiter=live_waiter,
        context_cache=MarketContextCache(
            data_cache=data_cache,
            trend_analyzer=TrendAnalyzer(),
            sr_calculator=SRLevelsCalculator(),
        ),
        signal_filter=SignalFilter(),
        # Без финансовой части хук нужен только для команд ядра.
        post_tick=post_tick if runtime.post_tick is not None or control is not None else None,
        trade_manager=runtime.trade_manager,
        contract_lifecycle=runtime.contract_lifecycle,
        action_executor=runtime.action_executor,
        run=session,
        poll=poll,
        catalog=catalog,
        binding_inputs=binding_inputs,
    )
    if control is not None:
        control.start(runtime.trade_manager, _Roster(bot, runtime, data_cache, forget))
    try:
        bot.run()
    finally:
        if control is not None:
            control.close()


class _Roster:
    """Состав торговой части для ``ContourControl`` (add-contour-membership).

    Знает внутренности бота и живого анализа, чтобы модуль управления их не
    знал: прогрев, готовность пар, обзор и вход в цикл, выход из цикла.
    """

    def __init__(self, bot, runtime, cache, forget=None) -> None:
        self._bot = bot
        self._runtime = runtime
        self._cache = cache
        self._forget = forget

    def keys(self) -> set:
        return {instrument_key(item) for item in self._bot._instruments}

    def instrument(self, key):
        return next((item for item in self._bot._instruments if instrument_key(item) == key), None)

    def warm(self, instrument) -> bool:
        """Потребности прогрева — ядру; ``False``, пока живой анализ ещё не запущен."""
        live = self._bot._live_analysis
        if live is None:
            return False
        live.register_needs_for(instrument)
        return True

    def ready(self, instrument) -> bool:
        timeframes = {self._bot._protection_timeframe} | {a.timeframe for a in self._bot._strategies_for(instrument)}
        status = getattr(self._cache, "pair_status", None)
        return status is None or all(status(instrument, tf)["state"] != "BOOTSTRAPPING" for tf in timeframes)

    def admit(self, instrument, contracts=None) -> None:
        """Стартовый обзор без переигрывания истории, затем инструмент — в цикле анализа и исполнения."""
        self._runtime.add_instrument(instrument, contracts)
        live = self._bot._live_analysis
        if live is not None:
            live.bootstrap_instrument(instrument)
        if instrument_key(instrument) not in self.keys():
            self._bot._instruments.append(instrument)

    def forget(self, ids) -> None:
        """Требования привязок новой ревизии считаются заново (add-binding-catalog-edit)."""
        self._bot.forget_bindings(ids)

    def reprofile(self, catalog) -> None:
        """Профили и фильтры новой ревизии справочника (add-binding-catalog-profiles, design.md решение 9):
        менеджер сделок — для новых входов и доборов, бот — для требований прогрева, реестр фильтров — заново.
        Открытые сделки ведёт снимок профиля в плане."""
        from src.decision.filters import install

        self._bot.set_profiles(catalog)
        manager = getattr(self._runtime, "trade_manager", None)
        if manager is not None and hasattr(manager, "set_profiles"):
            manager.set_profiles(catalog.management_profiles(), catalog.profile_versions())
        install(catalog.filter_profiles())

    def assignment_ids(self) -> set[str]:
        """``id`` привязок в словарях бота (add-binding-catalog-emulation)."""
        bot = self._bot
        return {item.id for items in (*bot._share_strategies.values(), *bot._future_strategies.values())
                for item in items}

    def keep(self, kind: str, key: str, assignment) -> None:
        """Привязка вне активных снимка остаётся в словарях бота, пока эмуляция доводит её сделки."""
        target = self._bot._share_strategies if kind == "share" else self._bot._future_strategies
        items = target.setdefault(key, [])
        if all(item.id != assignment.id for item in items):
            items.append(assignment)
            self.forget({assignment.id})

    def drop(self, kind: str, key: str, binding_id: str) -> None:
        """Доведённая привязка уходит из словарей бота."""
        target = self._bot._share_strategies if kind == "share" else self._bot._future_strategies
        items = [item for item in target.get(key, []) if item.id != binding_id]
        if items:
            target[key] = items
        else:
            target.pop(key, None)
        self.forget({binding_id})

    def rebind(self, catalog, *, everything: bool, keep=(), touched=()) -> list[tuple[object, bool]]:
        """Новая ревизия справочника в словарях бота (add-binding-catalog-edit, design.md решение 8).

        Кэши требований изменённых привязок сбрасываются. Возвращает инструменты состава, чьи привязки
        изменились, с признаком «появился новый ТФ» — такой инструмент проходит прогрев и обзор заново.
        """
        from src.catalog.live import replace_assignments

        bot = self._bot
        before = {instrument_key(item): {a.timeframe for a in bot._strategies_for(item)} for item in bot._instruments}
        assigned = {instrument_key(item): list(bot._strategies_for(item)) for item in bot._instruments}
        changed = replace_assignments((bot._share_strategies, bot._future_strategies), catalog,
                                      everything=everything, keep=keep, touched=touched)
        self.forget(changed)
        affected = []
        for item in bot._instruments:
            key = instrument_key(item)
            now = list(bot._strategies_for(item))
            # Привязка с изменённым профилем (``touched``) — тоже изменение: требования и прогрев заново.
            if now != assigned[key] or any(binding.id in changed for binding in now):
                affected.append((item, bool({a.timeframe for a in now} - before[key])))
        return affected

    def retire(self, instrument) -> None:
        key = instrument_key(instrument)
        self._bot._instruments[:] = [item for item in self._bot._instruments if instrument_key(item) != key]
        self._runtime.remove_instrument(instrument)
        if self._bot._live_analysis is not None:
            self._bot._live_analysis.forget_instrument(instrument)
        if self._forget is not None:
            self._forget(instrument)


# Сторож исполнения 1m (fix-sandbox-restart-safety): удержание на минуту-другую — норма тонкого
# рынка (минута без сделок разрешается ядром за 1–3 мин), дольше порога — тревога.
EXECUTION_HOLD_ALARM_SECS = 300
EXECUTION_HOLD_REPEAT_SECS = 900


class _ExecutionWatch:
    """Барьер покрытия держит минуты инструмента со сделками дольше порога.

    Пока исполнение 1m стоит, виртуальный стоп и переоценка по инструменту не работают,
    поэтому удержание видно в журнале (повтор раз в ``repeat_secs``) и у владельца
    (``report`` — канал и ``status.json`` контура на брокере). Удержание без сделок
    последствий не имеет и тревоги не даёт.
    """

    def __init__(self, *, alarm_secs=EXECUTION_HOLD_ALARM_SECS, repeat_secs=EXECUTION_HOLD_REPEAT_SECS,
                 report=None) -> None:
        self._alarm = timedelta(seconds=alarm_secs)
        self._repeat = timedelta(seconds=repeat_secs)
        self._report = report
        self._holds: dict[str, dict] = {}

    @staticmethod
    def _minutes(since, now) -> int:
        return int((now - since).total_seconds() // 60)

    def _view(self, hold, now) -> dict:
        return {"name": hold["name"], "since": hold["since"].isoformat(), "minutes": self._minutes(hold["since"], now),
                "executed": hold["executed"].isoformat() if hold["executed"] is not None else None,
                "received": hold["received"].isoformat() if hold["received"] is not None else None}

    def alarms(self, now) -> list[dict]:
        return [self._view(hold, now) for hold in self._holds.values() if hold["alarmed"] is not None]

    def observe(self, now, held: dict, tracked) -> None:
        """``held``: ключ → (имя, последняя исполненная минута, последняя полученная); ``tracked(ключ)`` — есть сделки."""
        raised, resumed = [], []
        for key in [key for key in self._holds if key not in held]:
            hold = self._holds.pop(key)
            if hold["alarmed"] is not None:
                log.info("Исполнение 1m %s возобновлено после %s мин удержания", hold["name"],
                         self._minutes(hold["since"], now))
                resumed.append(self._view(hold, now))
        for key, (name, executed, received) in held.items():
            hold = self._holds.setdefault(key, {"name": name, "since": now, "alarmed": None})
            hold.update(executed=executed, received=received)
            if now - hold["since"] < self._alarm:
                continue
            if hold["alarmed"] is None and not tracked(key):
                continue
            if hold["alarmed"] is None or now - hold["alarmed"] >= self._repeat:
                if hold["alarmed"] is None:
                    raised.append(self._view(hold, now))
                hold["alarmed"] = now
                log.warning("Исполнение 1m %s стоит %s мин: исполнена минута %s, получены свечи до %s — "
                            "стоп и переоценка по инструменту не работают", name, self._minutes(hold["since"], now),
                            executed, received)
        if (raised or resumed) and self._report is not None:
            try:
                self._report(raised, resumed, self.alarms(now))
            except Exception as exc:  # noqa: BLE001 — тревога не должна ронять исполнение
                log.warning("Не удалось доставить тревогу исполнения (%s)", type(exc).__name__)


class _UnsafeExecutionState(RuntimeError):
    """The in-memory simulator must be rebuilt from durable state."""

    fatal_execution = True


class _Runtime:
    def __init__(self, post_tick=None, trade_manager=None, action_executor=None, storage=None, contract_lifecycle=None) -> None:
        self.post_tick = post_tick
        self.trade_manager = trade_manager
        self.action_executor = action_executor
        self.storage = storage
        self.contract_lifecycle = contract_lifecycle
        self.ingestion_worker = None
        self.execution_aliases = {}
        self.execution_instruments = []
        # Финансовая часть (add-contour-membership): список допуска доставки и приём карточек контрактов.
        self.instruments = None
        self.on_contracts = None
        self.broker = None

    def add_instrument(self, instrument, contracts=None) -> None:
        """Инструмент вошёл в состав на ходу: карточки, жизненный цикл, исполнение, алиасы."""
        key = instrument_key(instrument)
        for target in self._instrument_lists():
            if key not in {instrument_key(item) for item in target}:
                target.append(instrument)
        if self.storage is not None:
            self.execution_aliases.update({key: key, instrument.ticker: key})
        if self.on_contracts is not None:
            # И без карточек: имя нового инструмента нужно событиям исполнений (fix-contour-added-instrument-names).
            self.on_contracts(contracts or {})

    def remove_instrument(self, instrument) -> None:
        """Инструмент вышел из состава: сделок по нему нет, исполнение его больше не ведёт."""
        key = instrument_key(instrument)
        for target in self._instrument_lists():
            target[:] = [item for item in target if instrument_key(item) != key]
        self.execution_aliases = {alias: value for alias, value in self.execution_aliases.items() if value != key}

    def _instrument_lists(self):
        lists = [self.execution_instruments]
        if self.instruments is not None:
            lists.append(self.instruments)
        lifecycle = self.contract_lifecycle
        if lifecycle is not None and not getattr(lifecycle, "automatic", False) and hasattr(lifecycle, "instruments"):
            lists.append(lifecycle.instruments)
        return [target for index, target in enumerate(lists) if all(target is not other for other in lists[:index])]


@dataclass(frozen=True)
class BrokerTrading:
    """Подстановки торговой части контура на брокере (add-tinvest-orders); у эмуляции и истории их нет.

    ``broker_factory(storage)`` — брокер вместо симулятора; ``capital`` — капитал со счёта для допуска;
    ``initial_deposit`` — стартовый счёт журнала; ``poll`` — работа между тиками (исполнения, сверка).
    """

    broker_factory: object
    capital: object
    initial_deposit: Decimal
    poll: object = None
    # ``execution_alarm(raised, resumed, holds)`` — тревога сторожа исполнения 1m (fix-sandbox-restart-safety).
    execution_alarm: object = None
    # ``commission_rate(инструмент, сейчас)`` — ставка комиссии инструмента (fix-finam-fee-estimate); None — процент контура.
    commission_rate: object = None


def _build_runtime(
    instruments, data_cache, bus, state_dir, clock=None, session=None, client_provider=None, cluster_gate=None,
    contracts=None, broker_trading: BrokerTrading | None = None, portfolio_pct: float | None = None,
    commission_pct: float | None = None, *, catalog: BindingCatalog,
) -> _Runtime:
    """Compose notification-only or SQLite-backed simulated runtime services.

    Neither mode constructs an exchange adapter. The only broker selected here is
    the addressed candle simulator, and durable trade state is restored from
    SQLite rather than either legacy CSV projection. ``state_dir`` — каталог
    состояния прогона: общий для боевого режима, отдельный у исторического.
    """
    instruments = [
        i if isinstance(i, Instrument) else normalize_instrument(i) for i in instruments
    ]
    historical = isinstance(clock, HistoricalClock)
    if not trading_enabled() and not historical and broker_trading is None:
        log.info("Торговый режим выключен — NotifyOnly.")
        return _Runtime()

    from src.broker import create_addressable_journal_broker
    from src.trade_journal.storage import Storage
    from src.trade_management.manager import TradeManager
    from src.trade_management.notification import stop_move_fields

    deposit = INITIAL_DEPOSIT if broker_trading is None else broker_trading.initial_deposit
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
        storage = Storage(
            state_dir / DATABASE_FILE,
            journal_path=state_dir / JOURNAL_FILE,
            positions_path=state_dir / POSITIONS_FILE,
            audit_path=state_dir / AUDIT_FILE,
            audit_max_bytes=AUDIT_MAX_BYTES,
            audit_backup_count=AUDIT_BACKUP_COUNT,
            initial_deposit=str(deposit),
            clock=clock,
            export_interval=HISTORY_EXPORT_INTERVAL_SEC if historical else None,
            csv_on_flush_only=historical,
        )
        if broker_trading is not None:
            broker = broker_trading.broker_factory(storage)
            broker.set_names(_instrument_names(instruments))
            if hasattr(broker, "set_order_window"):
                broker.set_order_window(_order_window_provider(data_cache, instruments))
        else:
            broker = create_addressable_journal_broker(
                INITIAL_DEPOSIT,
                CLEARING_TIMES,
                contract_names=_instrument_names(instruments),
            )
    except Exception as exc:
        if historical or broker_trading is not None:
            raise RuntimeError(f"Не удалось создать исторический симулятор/журнал: {exc}") from exc
        log.warning("Не удалось поднять SQLite-симуляцию (%s) — NotifyOnly.", exc)
        return _Runtime()

    # Свой риск портфеля контура (add-contour-risk-limit); None — общий [trading.risk_limits] portfolio_pct.
    pct = RISK_LIMITS.get("portfolio_pct", 2) if portfolio_pct is None else portfolio_pct
    risk_limits = _risk_limits() if portfolio_pct is None else _risk_limits(portfolio_pct)
    names = _instrument_names(instruments)
    costs = {"commission": 1.5, "slippage": 1.0} if historical else {}

    def publish_execution(execution, details):
        action = details["action_type"].split(":", 1)[0]
        if str(execution.status) == "reject":
            event_type = EventType.ORDER_REJECTED
        elif str(execution.status) == "cancel":
            event_type = EventType.TRADE_CANCELLED
        elif action == "MOVESTOP":
            event_type = EventType.STOP_MOVED
        else:
            event_type = {"OPEN": EventType.TRADE_OPENED, "ADD": EventType.POSITION_ADDED,
                      "STOP": EventType.STOP_HIT, "TARGET": EventType.TARGET_HIT,
                      "REDUCE": EventType.TRADE_CLOSED, "CLOSE": EventType.TRADE_CLOSED}[action]
        bus.publish(Event.broker_event(event_type, trade_id=execution.trade_id,
            instrument=names.get(details["instrument_id"]) or "контракт не указан",
            **({"side": details["side"]} if details.get("side") else {}),
            bar_time=execution.timestamp, quantity=execution.filled_quantity, price=execution.price,
             reason=execution.reason,
             **({"fee": execution.fee, "fee_source": str(execution.fee_source)}
                if str(execution.status) in {"fill", "partial"} else {}),
             execution_id=execution.execution_id, status=str(execution.status),
             visual=details.get("visual"),
             timeframe=details["visual"].data["timeframe"] if details.get("visual") else "",
             # Перенос стопа: прежний и новый уровни, остаток и оценка до стопа —
             # явными полями, чтобы шаблоны не разбирали снимок графика.
             **(stop_move_fields(details["visual"].data)
                if event_type is EventType.STOP_MOVED and details.get("visual") else {}),
             **{key: details[key] for key in ("gross_pnl", "net_pnl", "fees_total", "fees_known", "pnl_units", "quantity_remaining", "target_number",
                                            "requested_quantity", "selected_quantity", "limiting_constraint")
                if key in details and str(execution.status) in {"fill", "partial"}}))

    trade_manager = TradeManager(
        storage,
        broker,
        initial_balance=Decimal(str(deposit)),
        capital_provider=None if broker_trading is None else broker_trading.capital,
        budget_observer=lambda details: bus.publish(Event.broker_event(EventType.RISK_LIMIT_HIT, risk_scope="portfolio", **details)),
        execution_observer=publish_execution,
        profiles_config=catalog.management_profiles(),
        profile_versions=catalog.profile_versions(),
        risk_limits=risk_limits,
        max_qty=RISK_LIMITS.get("max_qty"),
        commission=RISK_LIMITS.get("commission", costs.get("commission")),
        # Своя комиссия контура, % стоимости контракта (add-commission-pct); None — общий [trading.risk_limits].
        commission_pct=RISK_LIMITS.get("commission_pct") if commission_pct is None else commission_pct,
        commission_rate=None if broker_trading is None else broker_trading.commission_rate,
        slippage=RISK_LIMITS.get("slippage", costs.get("slippage")),
        slippage_tolerance=RISK_LIMITS.get("slippage_tolerance"),
        min_trade_risk_pct=RISK_LIMITS.get("min_trade_risk_pct"),
        portfolio_pct=pct,
        min_risk_cost_ratio=RISK_LIMITS.get("min_risk_cost_ratio", 2),
        min_net_payoff=RISK_LIMITS.get("min_net_payoff", 1.5),
        max_slippage_r=RISK_LIMITS.get("max_slippage_r", 0.25),
        max_entry_deviation_r=RISK_LIMITS.get("max_entry_deviation_r", 0.25),
        live_market_provider=None if historical else data_cache.entry_market if getattr(data_cache, "live_session_enabled", False) is True else None,
        contract_expiry_block_days=CONTRACT_EXPIRY_BLOCK_DAYS,
        contract_expiry_close_before_end_min=CONTRACT_EXPIRY_CLOSE_BEFORE_END_MIN,
        direction_limits=TRADING_DIRECTIONS,
        signal_filter=SignalFilter(),
        clock=clock,
        cluster_gate=cluster_gate,
        intraday_settings=INTRADAY_SETTINGS,
        session_calendar=_session_calendar_provider(data_cache),
    )
    if historical:
        trade_manager.initialize_account()
    trade_manager.restore()
    # Live: общий outbox доставляется только по read-only рыночным фактам
    # owner (design 9a). Начало торгового шага отличает текущее намерение
    # от удержанного раньше, актуальность которого не доказана.
    intent_since = [None]
    live_dispatch = not historical and getattr(data_cache, "live_session_enabled", False) is True
    if live_dispatch:
        trade_manager.configure_dispatch_eligibility(
            _dispatch_evidence(data_cache, instruments, storage, intent_since), lambda: data_cache._lock)
    trade_manager.configure_visual_context(instruments)
    action_executor = _OutboxExecutor(trade_manager)
    selection = getattr(session, "contract_selection", None)
    if isinstance(selection, HistorySelection) and selection.families:
        from src.portfolio.models import ContractMeta
        contracts = _load_contracts_metadata(selection.fixed, client_provider=client_provider)
        for chain in selection.chains:
            for segment in chain:
                card = segment.card
                contracts[card.uid] = ContractMeta(card.uid, float(card.price_step), float(card.step_cost),
                    float(card.go_buy), float(card.go_sell), currency=(card.currency or "RUB").upper(), expiration_date=card.expiration_date)
    elif contracts is None:
        contracts = _load_contracts_metadata(instruments, client_provider=client_provider,
                                             request_budget=getattr(data_cache, "_request_budget", None))
    broker.set_contracts(contracts)
    storage.set_contract_metadata(contracts)
    storage.set_names(_instrument_names(instruments))
    broker.set_names(_instrument_names(instruments))
    print_contract_metadata(contracts, _instrument_names(instruments))
    lifecycle = ConstantContractLifecycle(instruments)
    if isinstance(selection, HistorySelection) and selection.families:
        share, future = catalog.strategies
        lifecycle = RolloverLifecycle(selection, storage, trade_manager, data_cache, family_warmup(catalog), session.end,
            work_timeframes=lambda instrument: {pair.timeframe for pair in active_pairs([instrument], share, future)})
        trade_manager.contract_lifecycle = lifecycle
        broker.increase_allowed = lifecycle.execution_increase_allowed
        lifecycle.configure_cache()
        session.contract_lifecycle = lifecycle

    # Cursors advance only after executions and observations of a minute have
    # committed. On restart SQLite provides the safe boundary of live state —
    # read on the first bar, not here: the broker contour consumes fills that
    # happened while it was down between build and the first tick
    # (add-tinvest-orders 3.10).
    execution_cursors = {}
    cursors_loaded = []
    execution_closes = {}
    pending_bar = None
    # Live owner: каждая исполняемая минута закрепляется до симуляции, а после
    # рестарта рыночный marker догоняет уже durable финансовую границу.
    pin_input = getattr(data_cache, "pin_execution_input", None)
    pinned_execution = getattr(data_cache, "live_session_enabled", False) is True and callable(pin_input)
    resumed_markers = set()
    execution_watch = None if historical else _ExecutionWatch(
        report=None if broker_trading is None else broker_trading.execution_alarm)

    def commit_bar(stamp, prices, addressed, broker_events):
        instrument_bar_times = {ticker: stamp for ticker in prices}
        for event in addressed:
            trade_manager.consume(event)
        addressed_ids = {event.trade_id for event in addressed}
        for event in broker_events:
            if event.trade_id not in addressed_ids:
                bus.publish(_broker_event(event))
        trade_manager.observe_bars(prices, instrument_bar_times)
        execution_closes.update({ticker: values[3] for ticker, values in prices.items()})
        trade_manager.mark_to_market(execution_closes)
        # Только после всех durable операций минуты курсоры обеих БД могут
        # продвинуться. При исключении pending_bar будет повторён.
        for ticker in prices:
            execution_cursors[ticker] = (stamp, False)
            instrument = next((item for item in instruments if instrument_key(item) == ticker), None)
            mark_processed = getattr(data_cache, "mark_processed", None)
            if instrument is not None and callable(mark_processed):
                mark_processed(instrument, "1m", stamp)

    runtime_ref: list = []

    def journal_ids(key):
        """Ключ инструмента и его псевдонимы, под которыми сделки лежат в журнале."""
        aliases = (getattr(runtime_ref[0], "execution_aliases", None) or {}) if runtime_ref else {}
        canonical = aliases.get(key, key)
        return [canonical, *(alias for alias, target in aliases.items() if target == canonical and alias != canonical)]

    def on_bar(ready_tfs: set[str]) -> None:
        nonlocal pending_bar
        intent_since[0] = as_aware(trade_manager._clock.now())
        if live_dispatch:
            # Удержанный в своём шаге вход или добор больше не станет актуальным:
            # снимается до исполнения бара, не дожидаясь данных инструмента.
            try:
                trade_manager.cancel_undelivered_increases(intent_since[0])
            except Exception as exc:
                log.warning("Не удалось снять недоставленные входы и доборы: %s", exc)
        try:
            # The simulator has already advanced if a durable write failed.
            # Retry those same events before asking it to execute another bar.
            if pending_bar is not None:
                commit_bar(*pending_bar)
                pending_bar = None
            # Свечи минут, пройденных как «у источника нет»: только отметка в
            # журнале сделки, исполнение задним числом не переигрывается.
            drain_late = getattr(data_cache, "drain_late_source_absent", None)
            for uid, minute, ohlc in (drain_late() if callable(drain_late) else ()):
                trade_manager.record_late_candle(journal_ids(uid), minute, ohlc,
                                                 observed_at=trade_manager._clock.now())
            if not cursors_loaded:
                execution_cursors.update(storage.execution_bar_boundaries())
                cursors_loaded.append(True)
            batches = {}
            initial_boundaries = None
            held = {}
            seeded = False
            for instrument in lifecycle.execution_instruments():
                try:
                    frame = data_cache.frame_for(instrument, "1m")
                except Exception as exc:
                    log.warning(
                        "Сбой загрузки бара 1m по %s: %s",
                        _instrument_ticker(instrument), exc,
                    )
                    continue
                if frame.empty:
                    continue
                try:
                    ticker = instrument_key(instrument)
                    stamps = to_aware_utc_series(frame["datetime"])
                    boundary = execution_cursors.get(ticker)
                    if boundary is None:
                        if initial_boundaries is None:
                            initial_boundaries = storage.execution_bar_boundaries()
                        boundary = initial_boundaries.get(ticker, (stamps.max(), True))
                    last, inclusive = boundary
                    if ticker not in execution_closes:
                        # После рестарта цена позиции — закрытие последней исполненной минуты, как и до
                        # рестарта: переоценка не ждёт новую минутку тихого инструмента, а удержанные
                        # барьером минуты в неё не попадают (fix-sandbox-restart-safety).
                        executed = frame.loc[stamps < last if inclusive else stamps <= last]
                        if not executed.empty:
                            execution_closes[ticker] = float(executed.sort_values("datetime")["close"].iloc[-1])
                            seeded = True
                    if pinned_execution and ticker not in resumed_markers:
                        resumed_markers.add(ticker)
                        if not inclusive:
                            data_cache.resume_execution_marker(instrument, last)
                    fresh = frame.loc[stamps >= last if inclusive else stamps > last]
                    fresh = fresh.sort_values("datetime").drop_duplicates("datetime", keep="last")
                    contiguous = getattr(data_cache, "contiguous_after", None)
                    if callable(contiguous):
                        protected = contiguous(instrument, "1m", fresh, last)
                        # Старые адаптеры и тестовые double не обязаны знать
                        # новый контракт покрытия; в таком случае оставляем
                        # исходный DataFrame.
                        if isinstance(protected, type(fresh)):
                            if len(protected) < len(fresh):
                                # Барьер держит полученные минуты: сторожу исполнения.
                                held[ticker] = (names.get(ticker) or "контракт не указан", last,
                                                to_aware_utc(fresh["datetime"].max()).to_pydatetime())
                            fresh = protected
                    skipped = getattr(data_cache, "source_absent_between", None)
                    absent = skipped(instrument, last, fresh) if callable(skipped) and not fresh.empty else []
                    if absent:
                        # Пометка пропуска — до продвижения границы исполнения.
                        trade_manager.record_source_absent(journal_ids(ticker), absent,
                                                           observed_at=trade_manager._clock.now())
                    for row in fresh.itertuples(index=False):
                        stamp = to_aware_utc(row.datetime).to_pydatetime()
                        values = (float(row.open), float(row.low), float(row.high), float(row.close))
                        if pinned_execution:
                            try:
                                _, pinned = pin_input(instrument, row.datetime)
                            except ValueError as exc:
                                # Конфликт/integrity-hold: не выдумываем OHLC и
                                # не перескакиваем минуту; healthy UID идут дальше.
                                log.warning("Исполнение %s удержано перед %s: %s",
                                            _instrument_ticker(instrument), stamp, exc)
                                held[ticker] = (names.get(ticker) or "контракт не указан", last,
                                                to_aware_utc(fresh["datetime"].max()).to_pydatetime())
                                break
                            values = tuple(float(pinned[key]) for key in ("open", "low", "high", "close"))
                        batches.setdefault(stamp, {})[ticker] = values
                except Exception as exc:
                    log.warning(
                        "Сбой подготовки минутных баров по %s: %s",
                        _instrument_ticker(instrument), exc,
                    )
                    continue
            for stamp, prices in sorted(batches.items()):
                instrument_bar_times = {ticker: stamp for ticker in prices}
                try:
                    broker.track_bar(stamp, prices, contracts, bar_times=instrument_bar_times)
                    addressed = list(broker.drain_addressed_events())
                    broker_events = list(broker.drain_events())
                except Exception as exc:
                    # track_bar may have mutated the in-memory simulator. It is
                    # unsafe to retry another bar until SQLite rehydrates it.
                    raise _UnsafeExecutionState("Сбой симуляции до фиксации минуты") from exc
                pending_bar = (stamp, prices, addressed, broker_events)
                commit_bar(*pending_bar)
                pending_bar = None
            if seeded and not batches:
                trade_manager.mark_to_market(execution_closes)
            if execution_watch is not None:
                tracked = []

                def has_trades(key):
                    if not tracked:
                        tracked.append(set(storage.execution_bar_boundaries()))
                    return any(alias in tracked[0] for alias in journal_ids(key))
                now = as_aware(trade_manager._clock.now())
                if isinstance(now, datetime):
                    execution_watch.observe(now, held, has_trades)
            if live_dispatch:
                # Команды остановки ставит граница тика, а не действие шага: без этой доставки
                # их никто не отправит (fix-stop-command-freshness). Устаревшие увеличения уже сняты.
                action_executor.submit(None, as_aware(trade_manager._clock.now()))
            return True
        except _UnsafeExecutionState:
            log.exception("Исполнение остановлено до восстановления из SQLite")
            raise
        except Exception as exc:
            log.warning("Сбой обработки бара исполнением: %s", exc)
            return False

    runtime = _Runtime(
        post_tick=on_bar,
        trade_manager=trade_manager,
        action_executor=action_executor,
        storage=storage,
        contract_lifecycle=lifecycle,
    )
    runtime.instruments = instruments
    runtime.broker = broker

    def accept_contracts(metas):
        # Тот же словарь видит исполнение по барам: карточка нового контракта — сразу в работе.
        if metas:
            contracts.update(metas)
            broker.set_contracts(metas)
            storage.set_contract_metadata(metas)
        # Тот же словарь читает publish_execution: инструмент, добавленный на ходу, подписан своим именем
        # в карточках исполнений, а не «контракт не указан» (fix-contour-added-instrument-names).
        names.update(_instrument_names(runtime.execution_instruments or instruments))
        storage.set_names(names)
        broker.set_names(names)
        trade_manager.configure_visual_context(runtime.execution_instruments or instruments)
    runtime.on_contracts = accept_contracts
    runtime_ref.append(runtime)
    return runtime


def _session_calendar_provider(data_cache):
    """Расписание режима торгов инструмента для сессионной защиты: только сохранённые дни.

    Live и исторический прогон используют один и тот же ``MarketCalendar``
    кэша (в истории — расписание снимка прогона); сеть на тике не трогается.
    """
    def provider(instrument, now):
        calendar = getattr(data_cache, "market_calendar", None)
        uid = data_cache.instrument_uid(instrument)
        if calendar is None or not uid:
            return None
        # Восстановленные дни прогона — только для сессионной защиты; календарь
        # отдаёт их, лишь если прогон их разрешил ([historical.schedule]).
        return calendar.calendar_for(uid, now, include_reconstructed=True)
    return provider


def _order_window_provider(data_cache, instruments):
    """Начало ближайшего окна торгов инструмента по сохранённому расписанию (fix-target-retry-closed-market).

    Ключ — адрес инструмента контура (UID или тикер); состав читается на каждом вызове, он меняется на ходу.
    """
    from src.market_calendar import next_order_window

    def provider(key, now):
        calendar = getattr(data_cache, "market_calendar", None)
        if calendar is None:
            return None
        instrument = next((item for item in instruments if instrument_key(item) == key), None)
        if instrument is not None:
            uid = data_cache.instrument_uid(instrument)
        else:   # вне состава (прежний контракт): ключ — UID, если режим торгов по нему уже известен
            uid = key if calendar.exchange_for(key) is not None else None
        if not uid:
            return None
        schedule = calendar.calendar_for(uid, now)
        return None if schedule is None else next_order_window(schedule, now)
    return provider


def _dispatch_evidence(data_cache, instruments, storage, intent_since):
    """Готовность входа для допуска доставки; без сети и без stream-reader.

    Вызывается в финансовом потоке под guard кэша: срез качества не меняется
    между проверкой и локальной доставкой.
    """
    from src.trade_management.manager import DispatchDataEvidence, created_before_step

    def inspect(instrument_id, action, command):
        # Список живой: инструмент, добавленный в состав на ходу, тоже получает допуск доставки.
        instrument = next((item for item in instruments if instrument_key(item) == instrument_id), None)
        if instrument is None:
            return None
        execution = data_cache.pair_status(instrument, "1m")["state"] == "READY"
        row = storage.connection.execute("SELECT plan_json FROM trades WHERE trade_id=?", (command.trade_id,)).fetchone()
        timeframe = json.loads(row[0]).get("timeframe", "") if row else ""
        work = bool(timeframe) and data_cache.pair_status(instrument, timeframe)["state"] == "READY"
        since = intent_since[0]
        current = True if since is not None and not created_before_step(command.created_at, since) else None
        return DispatchDataEvidence(execution, work, current)

    return inspect


class _OutboxExecutor:
    """Flushes the durable trade-management outbox after fresh intent is queued."""

    def __init__(self, trade_manager) -> None:
        self._trade_manager = trade_manager

    def submit(self, action, now) -> None:
        dispatch = getattr(self._trade_manager, "dispatch", None)
        if dispatch is None:
            return
        try:
            dispatch(now)
        except Exception as exc:
            log.warning("Сбой доставки команд исполнению: %s", exc)


def _broker_event(event) -> Event:
    """Publish one structured executor fact without a single word of wording.

    Clearing is a portfolio-wide snapshot rather than a trade outcome, so it
    carries neither a trade nor a contract name and has its own constructor.
    """
    if event.type is EventType.CLEARING_DONE:
        return Event.clearing_done(
            balance=event.payload.get("balance"),
            positions=event.payload.get("positions", 0),
            bar_time=event.ts,
        )
    return Event.broker_event(
        event.type,
        trade_id=event.trade_id,
        instrument=event.instrument,
        bar_time=event.ts,
        **event.payload,
    )


def _risk_limits(pct=None):
    """Build typed portfolio limits from the validated configuration values; ``pct`` — процент контура."""
    from src.portfolio import RiskLimits

    value = Decimal(str(RISK_LIMITS.get("portfolio_pct", 2) if pct is None else pct))
    return RiskLimits(per_trade=value, per_instrument=value, per_group={}, portfolio=value)




def _instrument_names(instruments) -> dict[str, str]:
    """Карта адрес контракта (UID/legacy ticker) → короткое имя.

    В карту попадают только настоящие короткие имена: тикер и полный label
    пользователю не показываются, для неизвестного контракта остаётся
    ``контракт не указан``.
    """
    names: dict[str, str] = {}
    for instrument in instruments:
        ticker = _instrument_ticker(instrument) if isinstance(instrument, (tuple, list)) else instrument_key(instrument)
        if not ticker:
            continue
        if isinstance(instrument, (tuple, list)):
            short = instrument[3] if len(instrument) > 3 else None
        else:
            short = getattr(instrument, "short_name", None)
        if short:
            names[ticker] = short
    return names








def print_contract_metadata(contracts, names=None) -> None:
    for ticker, meta in sorted(contracts.items()):
        log.info(
            "Контракт %s: шаг %.6f, стоимость шага %.4f, ГО(купли) %.2f, ГО(продажи) %.2f",
            (names or {}).get(ticker) or "контракт не указан", meta.price_step, meta.step_cost, meta.go_buy, meta.go_sell,
        )


def _strategy_map():
    """Конфигурации стратегий, которыми торгуют контуры и история; стратегии без строки здесь бот пропускает.

    Покрывает все стратегии реестра (тест ``test_strategy_map_covers_registry``): справочник принимает привязку
    любой зарегистрированной стратегии.
    """
    from src.strategies.cluster_reversal_strategy import DEFAULT_CONFIG as CLUSTER_REVERSAL
    from src.strategies.macd_rsi_stoch_strategy import DEFAULT_CONFIG as MACD
    from src.strategies.flat_triangle_strategy import DEFAULT_CONFIG as FLAT
    from src.strategies.harmonic_abcd_strategy import DEFAULT_CONFIG as HARMONIC
    from src.strategies.ma_cloud_rsi_macd_strategy import DEFAULT_CONFIG as MA_CLOUD

    return {
        "macd_rsi_stoch": MACD,
        "flat_triangle": FLAT,
        "harmonic_abcd": HARMONIC,
        "ma_cloud_rsi_macd": MA_CLOUD,
        "cluster_reversal": CLUSTER_REVERSAL,
    }


def build_demand(runtime, instruments, data_cache, catalog: BindingCatalog) -> ContourDemand:
    """Потребности контура для рыночных служб; финансовая база читается главным потоком.

    Состав учитывает роли жизненного цикла контрактов: инструменты исполнения
    (в том числе DRAINING с обязательствами) и рынка, без автоматического
    rollover. Алиасы и инструменты исполнения остаются у торговой части контура.
    """
    lifecycle = getattr(runtime, "contract_lifecycle", None)
    roster = list(instruments)
    for source in ("execution_instruments", "market_instruments"):
        extra = getattr(lifecycle, source, None)
        for instrument in (extra() if callable(extra) else ()):
            if instrument_key(instrument) not in {instrument_key(item) for item in roster}:
                roster.append(instrument)
    patterns = _pattern_pairs(instruments, catalog)
    storage = getattr(runtime, "storage", None)
    if storage is None:
        return ContourDemand(tuple(roster), pattern_pairs=patterns)
    trades = storage.load_trades()
    aliases = {alias: instrument_key(instrument)
               for instrument in roster
               for alias in (instrument_key(instrument), instrument.ticker)}
    runtime.execution_aliases = aliases
    runtime.execution_instruments = list(roster)
    journal = storage.execution_bar_boundaries()
    boundaries = _canonical_execution_boundaries(journal, aliases)
    requests, lowers = [], []
    for instrument in roster:
        key = instrument_key(instrument)
        for timeframe, count in obligation_requirements(
                [t for t in trades if aliases.get(t.plan.instrument_id) == key], ANALYSIS_DEPTH).items():
            requests.append((instrument, timeframe, count))
        if key in boundaries:
            lowers.append((instrument, boundaries[key][0]))
    return ContourDemand(tuple(roster), aliases, _market_obligations(journal, aliases, roster, data_cache),
                         tuple(requests), tuple(lowers), patterns)




@dataclass(frozen=True)
class ContourSettings:
    """То, что различается между контурами; общие настройки робота — в ``src.config``."""

    kind: str
    state_dir: Path
    channel_names: list | None
    clock: object
    session: object
    client_provider: object
    instruments: list
    # Снимок справочника привязок (refactor-binding-catalog): пары паттернов, ТФ цепочек, связки отчёта.
    catalog: BindingCatalog
    market_data_sync: MarketDataSync | None = None
    # Карточки контрактов от ядра (launch.json); None — контур грузит их сам (история).
    contracts: dict | None = None
    # Желаемое состояние ядра (add-control-api); None — процесс без управления (история).
    control: object = None
    # Контур на брокере (add-tinvest-orders): свои словари стратегий состава и подстановки торговой
    # части; None — бот торгует всеми привязками справочника.
    strategies: tuple | None = None
    broker_trading: BrokerTrading | None = None
    # Готовая шина со своими каналами (контур на брокере); None — каналы эмуляции по настройкам.
    bus: object = None
    # Свой риск портфеля, % (add-contour-risk-limit); None — общий [trading.risk_limits] portfolio_pct.
    portfolio_pct: float | None = None
    # Своя комиссия, % стоимости контракта за сторону (add-commission-pct); None — общий [trading.risk_limits].
    commission_pct: float | None = None


class TradingContour:
    """Торговый контур: каналы, кластерный вердикт, торговая часть, оркестратор, отчёт истории.

    Данные приходят только через порт ``MarketServices``; контур не знает,
    живые они (ядро) или исторические (эмулятор).
    """

    def __init__(self, settings: ContourSettings, services) -> None:
        self.settings = settings
        self.services = services
        self.channels: list = []
        self.bus = None
        self.runtime = None
        self.binding_inputs = None

    def build(self) -> "TradingContour":
        settings, services = self.settings, self.services
        # Отметки исполнения в рыночной базе пишутся под ключом контура.
        if hasattr(services.data_cache, "contour_id"):
            services.data_cache.contour_id = settings.kind
        if settings.bus is not None:
            self.bus = settings.bus
        else:
            self.channels = build_channels(settings.channel_names, state_dir=settings.state_dir)
            self.bus = EventBus()
            self.bus.subscribe_all(self.channels)
        htf_provider = HtfFrameProvider(cache=services.data_cache, timeline=services.timeline)
        # Фильтры справочника (add-binding-catalog-profiles): имя → экземпляр типа с параметрами профиля.
        install_filters(settings.catalog.filter_profiles(),
                        triple_screen=lambda params: TripleScreenFilter(provider=htf_provider, params=params,
                                                                         depth=ANALYSIS_DEPTH))
        cluster_gate = services.cluster_gate(settings.state_dir)
        # Кластерные бары (add-cluster-bars-feed): порт служб → колонки кадра и ожидание в живом цикле.
        cluster_bars = getattr(services, "cluster_bars", None)
        view = cluster_bars() if callable(cluster_bars) else None
        if view is not None:
            from src.clusters.bars_view import ClusterBarInputs
            from src.config import CLUSTER_BARS_SETTINGS

            self.binding_inputs = ClusterBarInputs(view, wait_secs=CLUSTER_BARS_SETTINGS.wait_secs)
        self.runtime = _build_runtime(
            settings.instruments, services.data_cache, self.bus, settings.state_dir, clock=settings.clock,
            session=settings.session, client_provider=settings.client_provider, cluster_gate=cluster_gate,
            contracts=settings.contracts, broker_trading=settings.broker_trading,
            portfolio_pct=settings.portfolio_pct,
            commission_pct=settings.commission_pct,
            catalog=settings.catalog,
        )
        return self

    def demand(self) -> ContourDemand:
        return build_demand(self.runtime, self.settings.instruments, self.services.data_cache, self.settings.catalog)

    def run(self, live_waiter=None) -> None:
        services = self.services
        _run_bot(self.settings.instruments, self.bus, self.runtime, services.data_cache, services.timeline,
                 session=self.settings.session, live_waiter=live_waiter,
                 update_obligations=services.update_obligations if services.tracks_obligations else None,
                 after_tick=services.acknowledge_tick, control=self.settings.control,
                 forget=getattr(services, "forget_instrument", None), strategies=self.settings.strategies,
                 catalog=self.settings.catalog, binding_inputs=self.binding_inputs,
                 poll=None if self.settings.broker_trading is None else self.settings.broker_trading.poll)

    def finish(self) -> None:
        """Отчёт исторического прогона — и для штатного, и для аварийного финиша."""
        storage = None if self.runtime is None else self.runtime.storage
        self._note_cluster_misses()
        _finish_history(storage, self.settings.session, self.services.data_cache, self.services.timeline,
                        self.settings.state_dir, self.settings.market_data_sync, bindings=self._bindings())

    def _note_cluster_misses(self) -> None:
        """Пропуски без кластерного бара и параметры стратегий привязок — в блок ``cluster_bars`` отчёта (КБ6)."""
        from src.clusters.bars_view import needs_cluster_bars

        session = self.settings.session
        inputs = getattr(self, "binding_inputs", None)
        bindings = [binding for binding in self.settings.catalog.bindings() if needs_cluster_bars(binding)]
        if inputs is None or not bindings or session is None:
            return
        profiles = self.settings.catalog.strategy_profiles()
        summary = dict(getattr(session, "cluster_bars", None) or {})
        summary["bindings"] = [
            {"binding": binding.id, "strategy_profile": binding.strategy_profile,
             "parameters": (profiles.get(binding.strategy_profile) or (None, None))[1],
             "missing_decisions": inputs.missing.get(binding.id, 0),
             "missing_candidates": inputs.missing_candidates.get(binding.id, 0)}
            for binding in bindings]
        session.cluster_bars = summary

    def _bindings(self) -> list | None:
        """Связки, по которым торговал прогон, — в ``report.json`` (add-history-preflight-api)."""
        from src.history.bindings import selection_bindings

        share, future = self.settings.strategies or self.settings.catalog.strategies
        selection = getattr(self.settings.session, "contract_selection", None)
        try:
            return selection_bindings(selection or self.settings.instruments, share, future)
        except Exception as exc:  # отчёт не должен падать из-за сводки связок
            log.warning("Связки прогона для отчёта не собраны: %s", type(exc).__name__)
            return None

    def close(self) -> None:
        close_channels(self.channels)
