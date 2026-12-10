"""Ядро эмуляции: рыночная база, арбитр, календарь, полосы, приём свечей, локальный API, кластерный поток."""

import os



from src.config import (
    ANALYSIS_DEPTH,
    CATCH_UP_BARS,
    DATA_BACKFILL_WINDOW_SECONDS,
    DATA_REFRESH_MIN_INTERVAL,
    MARKET_DATA_DATABASE_FILE,
    MARKET_DATA_EXPORT_ENABLED,
    MARKET_DATA_EXPORT_HOST,
    MARKET_DATA_EXPORT_PORT,
    MARKET_DATA_SETTINGS,
    MARKET_DATA_EXPORT_TOKEN,
    ROBOT_CONTROL_TOKEN,
    MARKET_STRUCTURE_PATTERNS_ENABLED,
    MARKET_STRUCTURE_QUEUE_MAXSIZE,
    MARKET_STRUCTURE_REDIS_DB,
    MARKET_STRUCTURE_REDIS_HOST,
    MARKET_STRUCTURE_REDIS_PASSWORD,
    MARKET_STRUCTURE_REDIS_PORT,
    MARKET_STRUCTURE_RETENTION_DAYS,
    SLEEP_SECONDS,
    TICK_POLL_SECS,
    TINKOFF_TOKEN,
    DATABASE_FILE,
    CLUSTER_SETTINGS,
    CLUSTER_BARS_SETTINGS,
    CONTOURS_DEMAND_RELEASE_SECS,
    CONTOURS_FEED_POLL_SECS,
    CONTOUR_EMULATION_TELEGRAM_CHANNEL_ENV,
    trading_enabled,
)
from src.api.client import default_client_provider
from src.catalog import BindingCatalog
from src.data.cache import MarketDataCache
from src.data.loader import load_candles
from src.data.market_store import SOURCE_TBANK, MarketDataStore
from src.data.export_api import MarketDataExportServer
from src.data.reconciliation import MarketDataReconciler
from src.data.poller import LiveMarketDataPoller
from src.data.ingestion import IngestionWorker
from src.market_structure.trigger import PatternTrigger
from src.data.lanes import CalendarLane, ChangesRetentionLane, CompletenessLane, EvidenceLane
from src.data.stream_ingestion import StreamSupervisor
from src.instruments import Instrument
from src.instruments.model import instrument_key
from src.logging_setup import get_logger
from src.scheduler.timing import MultiTimeframeScheduler


from src.assembly.services import ContourDemand, _timeframes
from src.assembly.contracts import _load_contracts_metadata, _pattern_pairs, contracts_payload, instrument_payload

log = get_logger(__name__)


def _cluster_report(market_store, state_dir, catalog: BindingCatalog):
    """Отчёт кластерного фильтра по журналу эмуляции и 1m свечам рыночной базы."""
    from src.clusters.report import ClusterReport
    from src.assembly.process import contour_dir

    # Журнал эмуляции живёт в папке контура (add-contour-process, D7).
    return ClusterReport(
        contour_dir(state_dir, "emulation") / DATABASE_FILE,
        lambda uid: market_store.current_frame(source=SOURCE_TBANK, instrument_uid=uid, interval="1m"),
        configured_mode=catalog.cluster_mode(),
    )


def _start_control_api(control):
    """Локальный HTTP API до ядра (add-history-contour): управление сразу, экспорт — когда ядро откроет базу.

    Ошибка подъёма (порт занят) уходит вызывающему: без API роботом не управлять.
    """
    if not MARKET_DATA_EXPORT_TOKEN:
        _say("Экспорт и отчёт кластеров недоступны: в .env не задан MARKET_DATA_EXPORT_TOKEN")
    server = MarketDataExportServer(
        None, MARKET_DATA_EXPORT_TOKEN, host=MARKET_DATA_EXPORT_HOST, port=MARKET_DATA_EXPORT_PORT,
        control=control, control_token=ROBOT_CONTROL_TOKEN, export_enabled=MARKET_DATA_EXPORT_ENABLED,
    )
    server.start()
    return server


CORE_STARTING, CORE_READY, CORE_RETRYING, CORE_FAILED = "starting", "ready", "retrying", "failed"
# Паузы между попытками старта ядра, секунд; дальше — последняя (add-history-contour).
CORE_RETRY_DELAYS = (30, 60, 120, 240, 300)


class CoreStarter:
    """Старт ядра с повтором: сбой не останавливает робота, API и история работают дальше."""

    def __init__(self, core, *, token_required: bool, delays=CORE_RETRY_DELAYS, sleep=None, clock=None) -> None:
        import threading
        import time
        from datetime import datetime, timezone

        self._core = core
        self._token_required = token_required
        self._delays = tuple(delays)
        self._sleep = sleep or time.sleep
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._state = CORE_STARTING
        self._error: str | None = None
        self._attempts = 0
        self._next_retry_at = None

    def payload(self) -> dict:
        with self._lock:
            return {"state": self._state, "error": self._error, "attempts": self._attempts,
                    "next_retry_at": None if self._next_retry_at is None
                    else self._next_retry_at.isoformat().replace("+00:00", "Z")}

    @property
    def ready(self) -> bool:
        with self._lock:
            return self._state == CORE_READY

    def run(self) -> bool:
        """Попытки до успеха; ``False`` — без токена брокера ядро не стартует, повтора нет."""
        from datetime import timedelta

        from src.logging_setup import redact

        if self._token_required and not TINKOFF_TOKEN:
            with self._lock:
                self._state, self._error = CORE_FAILED, "в .env не задан TINKOFF_TOKEN"
            _say("Ядро не запущено: в .env не задан TINKOFF_TOKEN. Эмуляция недоступна, история работает.")
            return False
        while True:
            with self._lock:
                self._state, self._attempts, self._next_retry_at = CORE_STARTING, self._attempts + 1, None
                attempt = self._attempts
            try:
                self._core.start_market()
            except Exception as exc:  # сбой старта ядра не должен ронять робота: API и история работают
                self._core.reset_market()
                delay = self._delays[min(attempt - 1, len(self._delays) - 1)]
                error = f"{type(exc).__name__}: {redact(str(exc))}" if str(exc) else type(exc).__name__
                with self._lock:
                    self._state, self._error = CORE_RETRYING, error
                    self._next_retry_at = self._clock() + timedelta(seconds=delay)
                log.warning("Старт ядра не удался (попытка %d): %s", attempt, error, exc_info=True)
                print(f"Ядро не запустилось ({error}); следующая попытка через {delay} с. История работает.")
                self._sleep(delay)
                continue
            with self._lock:
                self._state, self._error, self._next_retry_at = CORE_READY, None, None
            if attempt > 1:
                _say(f"Ядро запущено с попытки {attempt}")
            return True


def _after(stamp: str, moment) -> bool:
    """Подтверждение курсора сделано после ``moment`` (UTC)."""
    import pandas as pd

    value = pd.Timestamp(stamp)
    value = value.tz_localize("UTC") if value.tzinfo is None else value.tz_convert("UTC")
    return value.to_pydatetime() >= moment


def _say(message: str) -> None:
    log.warning(message)
    print(message)


def _cluster_redis():
    import redis

    return redis.Redis(
        host=MARKET_STRUCTURE_REDIS_HOST,
        port=MARKET_STRUCTURE_REDIS_PORT,
        db=MARKET_STRUCTURE_REDIS_DB,
        password=MARKET_STRUCTURE_REDIS_PASSWORD,
        decode_responses=True,
        socket_timeout=10,
    )


def _live_cluster_gate(*, market_store, data_cache, state_dir, catalog: BindingCatalog):
    """Кластерный фильтр эмуляции: фоновый потребитель Redis и вердикт по 1m свечам базы."""
    if not catalog.clusters_enabled:
        return None, None
    from src.clusters.consumer import ClusterEventsConsumer
    from src.clusters.gate import ClusterGate, store_candles
    from src.clusters.store import FILE_NAME, ClusterEventStore

    store = ClusterEventStore(state_dir / FILE_NAME)
    consumer = ClusterEventsConsumer(store, _cluster_redis(), stream=CLUSTER_SETTINGS.stream,
                                     group=CLUSTER_SETTINGS.consumer_group)
    consumer.start()
    # Инструменты live-выбора без UID: адрес пары свечей знает кэш (pair_uid).
    gate = ClusterGate(store, store_candles(market_store, SOURCE_TBANK, data_cache.pair_uid), CLUSTER_SETTINGS,
                       consumer=consumer, live=True, uid_for=data_cache.pair_uid)
    return gate, consumer


def _live_cluster_bars(state_dir, uid_for):
    """Кластерные бары ядра (add-cluster-bars-feed): хранилище, фоновый потребитель и порт; без потока — пустой порт."""
    from src.clusters.bars_view import NoClusterBarsView, StoreClusterBarsView

    settings = CLUSTER_BARS_SETTINGS
    if not settings.enabled:
        return NoClusterBarsView(settings.classifier_version), None
    from src.clusters.bars_store import FILE_NAME, ClusterBarStore
    from src.clusters.consumer import ClusterEventsConsumer

    store = ClusterBarStore(state_dir / FILE_NAME, classifier_version=settings.classifier_version)
    consumer = ClusterEventsConsumer(
        store, _cluster_redis(), stream=settings.stream, group=settings.consumer_group, thread_name="cluster-bars",
        maintenance=lambda: store.prune(retention_days=settings.retention_days))
    consumer.start()
    log.info("Кластерные бары: ядро читает поток %s группой %s", settings.stream, settings.consumer_group)
    return StoreClusterBarsView(store, settings.classifier_version, uid_for=uid_for), consumer


def _build_market_data(*, state_dir, clock, provider, history, timeframes, market_calendar=None):
    """Часы, рыночная база, арбитр, календарь, сверка и владелец входа."""
    settings = MARKET_DATA_SETTINGS
    lanes = not history and settings.independent_lanes
    timeline = MultiTimeframeScheduler(
        timeframes=timeframes,
        sleep_secs=SLEEP_SECONDS if clock is None else clock.pause_secs,
        catch_up_bars=CATCH_UP_BARS,
        clock=clock,
    )
    market_store = None if history else MarketDataStore(state_dir / MARKET_DATA_DATABASE_FILE)
    if market_store is not None:
        # Готовность прошлого запуска не действует: пары заново проходят прогрев.
        market_store.drop_pair_readiness(source=SOURCE_TBANK)
    from src.data.request_budget import RequestBudget
    # Полосы: без глобального окна темпа (свежий опрос ограничен для пары),
    # раздельные сервисы и доли полос (design 2).
    request_budget = None if history else RequestBudget(
        timeline.now, 0 if lanes else DATA_REFRESH_MIN_INTERVAL,
        per_minute=settings.unary_requests_per_minute,
        per_minute_by_service={"instruments": settings.instrument_requests_per_minute if lanes else 200},
        lane_shares=settings.lane_shares() if lanes else None)
    if market_store is not None:
        from src.market_calendar.service import MarketCalendar

        market_calendar = MarketCalendar(
            market_store,
            provider.calendar_source(
                market_store, token=TINKOFF_TOKEN, request_budget=request_budget,
                horizon_days=MARKET_DATA_SETTINGS.schedule_horizon_days,
                refresh_seconds=MARKET_DATA_SETTINGS.schedule_refresh_interval_secs,
            ),
            schedule_max_age_secs=MARKET_DATA_SETTINGS.schedule_max_age_secs,
        )
    market_reconciler = None if market_store is None else MarketDataReconciler(
        market_store, source="tbank_exchange", token=TINKOFF_TOKEN,
        client_provider=provider,
        request_budget=request_budget,
        market_calendar=market_calendar,
        calendar_evidence=MARKET_DATA_SETTINGS.calendar_evidence,
        candle_publication_timeout_secs=MARKET_DATA_SETTINGS.candle_publication_timeout_secs,
        candle_publication_timeout_by_tf=MARKET_DATA_SETTINGS.candle_publication_timeout_by_tf,
    )
    data_cache = MarketDataCache(
        loader=load_candles,
        timeline=timeline,
        token=TINKOFF_TOKEN,
        data_refresh_min_interval=DATA_REFRESH_MIN_INTERVAL if clock is None else 0.0,
        data_backfill_window_seconds=None if clock is not None else DATA_BACKFILL_WINDOW_SECONDS,
        freshness_tolerance_bars=CATCH_UP_BARS,
        clock=clock,
        client_provider=provider,
        market_store=market_store,
        market_reconciler=market_reconciler,
        market_calendar=market_calendar,
        request_budget=request_budget,
        recovery_retry_seconds=MARKET_DATA_SETTINGS.recovery_recheck_interval_secs,
        history_depth=ANALYSIS_DEPTH,
    )
    return timeline, market_store, request_budget, market_calendar, market_reconciler, data_cache


class _EarlyMarketData:
    """Слой данных боевого режима, собранный до выбора инструментов."""

    def __init__(self, **values):
        self.__dict__.update(values)


def _start_early_market_data(state_dir, provider, timeframes):
    """Рыночная база, арбитр, календарь, владелец входа и фоновые полосы до выбора.

    Состав — сохранённые пары прошлого запуска и незавершённых сделок; граница
    запуска — момент старта процесса (design 9).
    """
    settings = MARKET_DATA_SETTINGS
    timeline, market_store, request_budget, market_calendar, market_reconciler, data_cache = _build_market_data(
        state_dir=state_dir, clock=None, provider=provider, history=False, timeframes=timeframes)
    log.info("Live-ingestion: эффективный профиль %s", settings.as_dict())
    for name in settings.deprecated_overrides():
        log.warning("Параметр [market_data] %s не используется при независимых полосах", name)
    worker = IngestionWorker(data_cache, settings=settings)
    completeness = CompletenessLane(worker)
    evidence = EvidenceLane(worker, completeness)
    worker.evidence = evidence
    worker.completeness = completeness
    lanes = [CalendarLane(market_reconciler, timeline), evidence, completeness]
    if settings.changes_retention_days:
        lanes.append(ChangesRetentionLane(market_store, settings.changes_retention_days))
    registered = _register_saved_roster(data_cache, market_store)
    poller = LiveMarketDataPoller(data_cache, timeframes, TICK_POLL_SECS, worker=worker, lanes=lanes,
                                  status_interval=settings.lane_status_log_interval_secs,
                                  stall_timeout=settings.lane_stall_timeout_secs)
    poller.start_background()
    log.info("Полосы данных запущены до выбора инструментов: пар сохранённого состава %d", registered)
    return _EarlyMarketData(timeline=timeline, market_store=market_store, request_budget=request_budget,
                            market_calendar=market_calendar, market_reconciler=market_reconciler,
                            data_cache=data_cache, worker=worker, completeness=completeness, poller=poller)


def _register_saved_roster(data_cache, market_store):
    """Пары прошлого запуска регистрируются у владельца входа, без сети."""
    count = 0
    for entry in market_store.roster(source=data_cache._market_source):
        instrument = Instrument(entry["short_name"] or entry["ticker"], entry["ticker"], entry["instrument_type"],
                                entry["short_name"], entry["instrument_uid"])
        min_bars = max(int((entry["requirements"] or {}).get("min_bars", 1)), 1)
        try:
            data_cache.register_live_pair(instrument, entry["instrument_uid"], entry["interval"], min_bars)
            count += 1
        except ValueError as exc:
            log.warning("Пара сохранённого состава %s %s не зарегистрирована: %s",
                        entry["ticker"], entry["interval"], exc)
    return count


def _start_live_ingestion(data_cache, demand, client_provider, early=None, *, timeframes):
    """Сеть live-данных принадлежит фоновым полосам; бот только читает кэш.

    Потребности (обязательства, запросы истории, границы исполнения) собирает
    контур главным потоком из своей финансовой базы и передаёт объектом
    ``ContourDemand``: ядро финансовую SQLite не открывает.
    Возвращает поллер и владельца входа.
    """
    settings = MARKET_DATA_SETTINGS
    if early is None:
        log.info("Live-ingestion: эффективный профиль %s", settings.as_dict())
        worker = IngestionWorker(data_cache, settings=settings)
    else:
        worker = early.worker
    instruments = list(demand.instruments)
    if demand.obligations is not None:
        worker.set_execution_obligations(demand.obligations)
        # Прежний порядок: по каждому инструменту запросы истории, затем граница исполнения.
        for instrument in instruments:
            for item, timeframe, count in demand.history_requests:
                if item is instrument:
                    data_cache.request_live_history(instrument, timeframe, count)
            for item, lower in demand.execution_lower:
                if item is instrument:
                    data_cache.note_execution_lower(instrument, lower)
    if early is not None:
        _retire_unselected_pairs(data_cache, instruments, worker)
        worker.roster_dirty = True
    stream = None
    if settings.live_transport == "stream":
        provider = client_provider or default_client_provider()
        factory = getattr(provider, "stream_session", None)
        if factory is None:
            log.warning("Live-stream недоступен у провайдера %s — используется polling", type(provider).__name__)
        else:
            stream = StreamSupervisor(data_cache, worker, lambda: factory(
                TINKOFF_TOKEN, control_queue_max_messages=settings.stream_control_queue_max_messages),
                settings=settings)
    if early is not None:
        poller = early.poller
        poller.attach_stream(stream)
    else:
        poller = LiveMarketDataPoller(data_cache, timeframes, TICK_POLL_SECS, worker=worker, stream=stream,
                                      stall_timeout=settings.lane_stall_timeout_secs)
    poller.start()
    return poller, worker


def _sync_composition(composer) -> None:
    """Сверка состава эмуляции в надзоре: сбой не роняет надзор, повтор — на следующем круге по правилам сверщика."""
    try:
        composer.sync()
    except Exception as exc:  # noqa: BLE001 — сверка не должна останавливать надзор процесса
        log.warning("Сверка состава эмуляции не выполнена: %s", type(exc).__name__)


def _normalized(item):
    from src.instruments import normalize_instrument
    return item if isinstance(item, Instrument) else normalize_instrument(item)


def _member(instrument, contracts, chosen):
    """Участник желаемого состава: карточка, как назван при разрешении, карточка контракта."""
    from src.assembly.core_state import Member

    key = instrument_key(instrument)
    name = instrument.short_name or instrument.ticker
    match = next((item for item in chosen or () if item.get("name") == name), None)
    own = {address: meta for address, meta in contracts.items() if address in (key, instrument.ticker)}
    return Member(key, instrument_payload(instrument), match, contracts_payload(own) if own else None)


def _retire_unselected_pairs(data_cache, instruments, worker):
    """Пары сохранённого состава, не выбранные сейчас и без обязательств, снимаются."""
    tickers = {instrument.ticker for instrument in instruments}
    uids = {instrument.uid for instrument in instruments if getattr(instrument, "uid", None)}
    for pair in data_cache.live_pairs():
        instrument = pair["instrument"]
        if pair["uid"] in uids or instrument.ticker in tickers:
            continue
        if worker.execution_boundary(pair["uid"]) is not None:
            continue
        if data_cache.unregister_live_pair(pair["uid"], pair["timeframe"]):
            log.info("Пара %s %s прошлого запуска не выбрана — снята с обслуживания",
                     instrument.ticker, pair["timeframe"])


def _live_startup_waiter(poller, *, timeout):
    """Ожидание прогрева перед стартовым обзором (retire-unrequired-roster-pairs).

    LiveAnalysis вызывает его сразу после регистрации потребностей стратегий,
    фильтров и сопровождения. Пары сохранённого состава, которые никто не
    запросил, сначала снимаются: их прогрев не начнётся никогда. Ожидание
    ограничено ``timeout``: неготовые пары выходят в обзор с причиной.
    """
    def wait():
        for ticker, timeframe in poller.retire_unrequested_pairs():
            log.info("Пара %s %s сохранённого состава не нужна ни стратегиям, ни сделкам — снята с обслуживания",
                     ticker, timeframe)
        if poller.wait_startup(timeout):
            return True
        log.warning("Прогрев не завершился за %d с, стартовый обзор выходит без него. Ждали: %s",
                    timeout, "; ".join(poller.startup_pending()) or "нет данных")
        return False
    return wait


class LiveCore:
    """Ядро эмуляции: рыночные данные, приём, локальный API и кластерный поток.

    Реализует ``MarketServices`` для контура эмуляции. Порядок запуска и
    остановки повторяет прежний ``_launch``: ранний сбор до выбора
    инструментов, приём и паттерны после сборки торговой части.
    """

    def __init__(self, state_dir, client_provider=None, *, catalog: BindingCatalog) -> None:
        self.state_dir = state_dir
        # Снимок справочника привязок (refactor-binding-catalog): ТФ, кластеры, пары паттернов.
        self.catalog = catalog
        self.client_provider = client_provider if client_provider is not None else default_client_provider()
        self.early = None
        self.export_server = None
        self.timeline = self.market_store = self.request_budget = None
        self.market_calendar = self.market_reconciler = self.data_cache = None
        self.pattern_sink = None
        self._pattern_trigger = None
        self._poller = None
        self._worker = None
        self._cluster_consumer = None
        self._cluster_bars_consumer = None
        self._cluster_bars_view = None
        self._tracks = False
        # Пульс ядра (add-contour-recovery): ставит run.py, останавливается до ожидания контура.
        self.pulse = None
        # Старт ядра с повтором (add-history-contour): ставит run.py; состояние — в GET /api/v1/core.
        self.starter = None
        # Сводка справочника привязок (add-binding-catalog-store): ставит run.py после импорта; в GET /api/v1/core.
        self.catalog_info = None

    def start_early(self):
        """Ранний сбор данных до выбора инструментов (независимые полосы)."""
        self.early = _start_early_market_data(self.state_dir, self.client_provider, _timeframes(self.catalog))
        self._adopt(self.early)
        return self.early

    def start_control_api(self, control):
        """API управления до рыночных данных (add-history-contour); ``OSError`` — порт занят."""
        self.export_server = _start_control_api(control)
        self.export_server.core_state = self.core_snapshot
        return self.export_server

    def start_market(self):
        """Попытка старта ядра: рыночная база и полосы (или только база без независимых полос), затем экспорт."""
        if MARKET_DATA_SETTINGS.independent_lanes:
            self.start_early()
        else:
            self.ensure_market_data()
        if self.export_server is not None:
            self.export_server.attach_market(self.market_store, _cluster_report(self.market_store, self.state_dir,
                                                                                   self.catalog))
        return self

    def reset_market(self) -> None:
        """Неудачная попытка: закрыть то, что успело открыться, чтобы повтор начинал с чистого листа."""
        poller = getattr(self.early, "poller", None)
        if poller is not None:
            try:
                poller.close()
            except Exception:  # закрытие обломков не должно мешать повтору
                log.warning("Полосы неудачной попытки старта не закрыты", exc_info=True)
        self.early = None
        self.timeline = self.market_store = self.request_budget = None
        self.market_calendar = self.market_reconciler = self.data_cache = None

    def core_snapshot(self) -> dict:
        """``GET /api/v1/core`` (add-contour-recovery): версия, пульс, готовность пар, запросы к брокеру, полосы."""
        from collections import Counter

        from src import __version__

        pulse = getattr(self, "pulse", None)
        starter = getattr(self, "starter", None)
        market = None
        if self.market_store is not None:
            info = self.market_store.source_info()
            readiness = self.market_store.pair_readiness_all(source=SOURCE_TBANK)
            market = {"producer_id": info.producer_id, "max_change_id": info.max_change_id,
                      "pairs": {"total": len(readiness),
                                "by_status": dict(Counter(str(item.get("state")) for item in readiness))}}
        return {
            **({"state": CORE_READY, "error": None, "attempts": 1, "next_retry_at": None}
               if starter is None else starter.payload()),
            "version": __version__, "pid": os.getpid(),
            "started_at": None if pulse is None else pulse.started_at,
            "heartbeat": None if pulse is None else pulse.payload(),
            "market_data": market,
            "quotas": {} if self.request_budget is None else {
                service: {**value, "retry_after": None if value.get("retry_after") is None
                          else value["retry_after"].isoformat().replace("+00:00", "Z")}
                for service, value in self.request_budget.snapshot().items()},
            "lanes": self._lanes_snapshot(),
            "catalog": getattr(self, "catalog_info", None),
        }

    def _lanes_snapshot(self) -> dict:
        """Состояние полос данных (fix-live-lane-stall): из сторожа, без блокировок кэша."""
        poller = getattr(self, "_poller", None) or getattr(getattr(self, "early", None), "poller", None)
        watchdog = getattr(poller, "watchdog", None)
        if self.market_store is None or watchdog is None:
            return {}
        return watchdog.snapshot()

    def ensure_market_data(self):
        """Без независимых полос данные собираются после выбора инструментов, как раньше."""
        if self.data_cache is None:
            (self.timeline, self.market_store, self.request_budget, self.market_calendar,
             self.market_reconciler, self.data_cache) = _build_market_data(
                state_dir=self.state_dir, clock=None, provider=self.client_provider, history=False,
                timeframes=_timeframes(self.catalog))
        return self

    def _adopt(self, early) -> None:
        for name in ("timeline", "market_store", "request_budget", "market_calendar", "market_reconciler", "data_cache"):
            setattr(self, name, getattr(early, name, None))

    def start_clusters(self) -> None:
        """Читатель Redis кластеров — у ядра; контур только читает хранилище (D7)."""
        if self._cluster_consumer is None:
            _, self._cluster_consumer = _live_cluster_gate(
                market_store=self.market_store, data_cache=self.data_cache, state_dir=self.state_dir,
                catalog=self.catalog)

    def start_cluster_bars(self) -> None:
        """Читатель Redis кластерных баров — у ядра, только при ``[cluster_bars] enabled`` (add-cluster-bars-feed)."""
        if getattr(self, "_cluster_bars_view", None) is None:
            uid_for = getattr(self.data_cache, "pair_uid", None)
            from src.clusters.bars_view import card_uid

            self._cluster_bars_view, self._cluster_bars_consumer = _live_cluster_bars(
                self.state_dir, uid_for if callable(uid_for) else card_uid)

    def cluster_bars(self):
        self.start_cluster_bars()
        return self._cluster_bars_view

    def run_contour(self, instruments, *, kind: str, control=None, source: str = "", command: str = "",
                    core_state=None, next_launch=None, resolve=None, process_factory=None,
                    poll_secs: float = 1.0, recovery=None, composer=None) -> int:
        """Цикл ядра: прогрев один раз, затем запуск процесса контура и надзор (add-contour-process, add-control-api).

        После выхода процесса ``next_launch`` ждёт следующую команду запуска и
        возвращает ``(инструменты, источник, команда)``; контур запускается
        заново без перезапуска приёма данных. Без ``next_launch`` (или если она
        вернула ``None``) ядро, как прежде, ждёт Ctrl+C: приём данных и API
        работают, контур сам не перезапускается.

        ``recovery`` — план старта ядра (add-contour-recovery): первый процесс
        подхватывается живым (``adopt``) или поднимается по желаемому без
        нового поколения (``autostart``).

        ``composer`` — сверка состава эмуляции со справочником (add-binding-catalog-emulation): между командами
        состава надзор сверяет состав, а команды состава становятся исключениями и возвратом инструментов.
        """
        import time

        from src.assembly.demand import ContourDemandPoller

        tracks = trading_enabled()
        poller = ContourDemandPoller(self.market_store, self.data_cache, instruments=instruments,
                                     tracks_obligations=tracks, poll_seconds=CONTOURS_FEED_POLL_SECS,
                                     release_seconds=CONTOURS_DEMAND_RELEASE_SECS, on_release=self._release_patterns)
        # Строки обязательств прошлого запуска действуют сразу: целостность до старта контура.
        demand = ContourDemand(tuple(instruments), obligations=poller.obligations() if tracks else None,
                               pattern_pairs=_pattern_pairs(instruments, self.catalog))
        waiter = self.serve(demand)
        poller._worker = self._worker
        poller.start()
        self.start_clusters()
        self.start_cluster_bars()
        if waiter is not None:
            waiter()
        if composer is not None:
            def added(items):
                # Как у прежней команды add: сопровождение и паттерны нового инструмента — сразу.
                poller.add_instruments(items)
                if self._pattern_trigger is not None:
                    self._pattern_trigger.add_pairs(_pattern_pairs(items, self.catalog))

            composer.on_added = added
        process = None
        try:
            while True:
                if recovery is not None and recovery.action == "adopt":
                    process = self._adopt_contour_process(recovery.pid, kind=kind, control=control,
                                                          poll_secs=poll_secs)
                else:
                    # Автоподъём или запуск, который команда уже записала в core.sqlite3 (rework-contour-api):
                    # поколение — из базы, второго не создаётся.
                    recorded = recovery is not None or (control is not None and control.launch_recorded())
                    process = self._start_contour_process(
                        instruments, kind=kind, control=control, source=source, command=command,
                        core_state=core_state, process_factory=process_factory,
                        desired=core_state.desired(kind) if recorded and core_state is not None else None)
                recovery = None
                if composer is not None:
                    composer.reset()
                self._supervise(process, kind=kind, control=control, poll_secs=poll_secs,
                                membership=lambda command: self._membership_command(
                                    command, kind=kind, control=control, core_state=core_state, poller=poller,
                                    resolve=resolve, composer=composer),
                                idle=None if composer is None else lambda: _sync_composition(composer))
                launch = None if next_launch is None else next_launch()
                if launch is None:
                    while True:
                        time.sleep(poll_secs)
                instruments, source, command = launch
                # Новые инструменты повторного запуска: сопровождение и паттерны ядра.
                poller.add_instruments(instruments)
                if self._pattern_trigger is not None:
                    self._pattern_trigger.add_pairs(_pattern_pairs(instruments, self.catalog))
        except KeyboardInterrupt:
            log.info("Ядро останавливается: контур %s получает stop", kind)
        finally:
            # Пульс «остановлено» — раньше ожидания: подхваченный контур узнаёт об остановке только из него.
            if getattr(self, "pulse", None) is not None:
                self.pulse.stop()
            if process is not None:
                process.stop()
            poller.stop()
        return 0 if process is None or process.exit_code in (0, None) else 1

    def _release_patterns(self, instrument, timeframe) -> None:
        """Пара снята за отсутствием спроса — её закрытые бары больше не ставятся воркеру паттернов."""
        if getattr(self, "_pattern_trigger", None) is not None:
            self._pattern_trigger.remove_pairs([(instrument, timeframe)])

    def _start_contour_process(self, instruments, *, kind, control, source, command, core_state, process_factory,
                               desired=None):
        """Переезд журнала, карточки контрактов, желаемое «работает», ``launch.json`` и процесс.

        С ``desired`` — автоподъём (add-contour-recovery) или запуск, уже
        записанный командой (rework-contour-api): желаемое не меняется, процесс
        получает текущее поколение, карточки, которые брокер не отдал, берутся из
        сохранённого состава, а полученные сохраняются участникам состава.
        """
        from src import __version__
        from src.assembly.contracts import contracts_from_payload
        from src.assembly.process import ContourProcess, contour_dir, migrate_journal, write_launch

        directory = contour_dir(self.state_dir, kind)
        migrate_journal(self.state_dir, directory, version=__version__)
        contracts = _load_contracts_metadata(instruments, client_provider=self.client_provider,
                                             request_budget=self.request_budget)
        payloads = [instrument_payload(item) for item in instruments]
        chosen = control.chosen_payloads() if control is not None else []
        if desired is not None:
            stored = {}
            for member in desired.members:
                try:
                    stored.update(contracts_from_payload(member.contract or {}))
                except (KeyError, TypeError, ValueError):
                    log.warning("Сохранённая карточка контракта %s не читается — без запасной карточки", member.name)
            contracts = {**stored, **contracts}
            generation, source, command = desired.generation, desired.source or "", desired.command or ""
            if core_state is not None:
                cards = {member.key: member.contract for member in (_member(item, contracts, chosen) for item in instruments)
                         if member.contract is not None}
                core_state.attach_contracts(kind, cards)
        else:
            # Желаемое — до запуска процесса: контур на старте не должен увидеть прежнюю остановку.
            generation = None if core_state is None else core_state.record_launch(
                kind, kind, payloads, source=source, command=command,
                members=[_member(item, contracts, chosen) for item in instruments])
        write_launch(directory, {
            "contour_id": kind, "kind": kind, "core_pid": os.getpid(), "core_version": __version__,
            "source": source, "command": command, "generation": generation,
            "telegram_channel_env": CONTOUR_EMULATION_TELEGRAM_CHANNEL_ENV,
            "instruments": payloads,
            "contracts": contracts_payload(contracts),
        })

        def exited(code, stopping):
            if control is not None:
                control.mark_exited(code, stopping=stopping)

        factory = process_factory or ContourProcess
        process = factory(kind, on_exit=exited)
        pid = process.start()
        if control is not None:
            control.mark_process(pid)
        return process

    def _adopt_contour_process(self, pid, *, kind, control, poll_secs):
        """Живой контур той же версии: надзор по pid, команды — через ``core.sqlite3`` (add-contour-recovery)."""
        from datetime import datetime, timezone

        from src.assembly.contour_control import STATUS_FILE, read_status
        from src.assembly.core_state import parse_time
        from src.assembly.process import AdoptedProcess, contour_dir

        adopted_at = datetime.now(timezone.utc)
        status_path = contour_dir(self.state_dir, kind) / STATUS_FILE

        def exited(code, stopping):
            # Кода выхода у чужого процесса нет: штатный выход контур отмечает в status.json.
            status = read_status(status_path) or {}
            try:
                clean = bool(status.get("exited_at")) and parse_time(status["exited_at"]) >= adopted_at
            except (TypeError, ValueError):
                clean = False
            if not clean:
                log.error("Подхваченный контур %s завершился без отметки штатного выхода", kind)
            if control is not None:
                control.mark_exited(0 if clean else None, stopping=stopping)

        process = AdoptedProcess(kind, pid, on_exit=exited, poll_secs=poll_secs)
        process.start()
        if control is not None:
            control.mark_process(pid)
        return process

    def _membership_command(self, command, *, kind, control, core_state, poller, resolve, composer=None) -> None:
        """Команда состава в главном потоке: разрешение, карточки, желаемое, потребности ядра.

        Со сверщиком справочника (add-binding-catalog-emulation) ``add`` — возврат исключённых инструментов,
        ``remove`` — исключение."""
        from src.assembly.core_state import RevisionChanged

        if core_state is None:
            control.answer_membership(command, 409, {"code": "NOT_RUNNING", "message": "Нет базы ядра."})
            return
        try:
            if composer is not None:
                outcome = (composer.include(command.add, command.expected) if command.add
                           else composer.exclude(command.remove, command.mode, command.expected))
                control.answer_membership(command, outcome.status, outcome.payload)
                return
            self._change_members(command, kind=kind, control=control, core_state=core_state, poller=poller,
                                 resolve=resolve)
        except RevisionChanged as exc:
            # If-Match не совпал при записи: состав не менялся, в журнале — conflict.
            control.answer_membership(command, 412, {"code": "REVISION_CHANGED", "message": str(exc)})

    def _change_members(self, command, *, kind, control, core_state, poller, resolve) -> None:
        from src.assembly.core_state import ACCEPTED, IGNORED, match_members

        payload = {"add": list(command.add)} if command.add else {"remove": list(command.remove), "mode": command.mode}
        added: list = []
        if command.add:
            try:
                resolution = resolve(list(command.add))
            except Exception as exc:  # сбой разрешения не должен оставлять API без ответа
                log.warning("Команда состава не разрешена: %s", type(exc).__name__)
                resolution = None
            if resolution is None or not resolution.ok:
                rejections = ([(item.token, item.reason) for item in resolution.rejections] if resolution
                              else [("*", "Внутренняя ошибка разрешения инструментов.")])
                self._reject_membership(command, control, core_state, kind, payload, rejections or [
                    ("*", "Не выбрано ни одного инструмента.")])
                return
            added = [_normalized(item) for item in resolution.instruments]
            contracts = _load_contracts_metadata(added, client_provider=self.client_provider,
                                                 request_budget=self.request_budget)
            chosen = [item.payload() for item in resolution.chosen]
            outcome = core_state.record_membership(kind, add=[_member(item, contracts, chosen) for item in added],
                                                   payload=payload, expected=command.expected)
        else:
            desired = core_state.desired(kind)
            keys, rejections = match_members(() if desired is None else desired.members, command.remove)
            if rejections:
                self._reject_membership(command, control, core_state, kind, payload, rejections)
                return
            outcome = core_state.record_membership(kind, remove=keys, mode=command.mode, payload=payload,
                                                   expected=command.expected)
        if outcome.outcome == ACCEPTED and added:
            # Ядро сразу ведёт сопровождение и паттерны нового инструмента; пары греет спрос контура.
            poller.add_instruments(added)
            if self._pattern_trigger is not None:
                self._pattern_trigger.add_pairs(_pattern_pairs(added, self.catalog))
        if outcome.outcome in (ACCEPTED, IGNORED):
            log.info("Состав контура %s: %s — поколение %d", kind, payload, outcome.generation)
            control.answer_membership(command, 202 if outcome.outcome == ACCEPTED else 200,
                                      {"revision": outcome.generation})
        else:
            code = "STOPPING" if "останавливается" in outcome.reason else "MODE_CONFLICT"
            control.answer_membership(command, 409, {"code": code, "message": f"Состав не изменён: {outcome.reason}."})

    @staticmethod
    def _reject_membership(command, control, core_state, kind, payload, rejections) -> None:
        core_state.record_command(kind, "add" if command.add else "remove", payload, "rejected",
                                  "; ".join(f"{token}: {reason}" for token, reason in rejections))
        control.answer_membership(command, 422, {
            "code": "INSTRUMENTS_REJECTED", "message": "Состав не изменён.",
            "rejections": [{"token": token, "reason": reason} for token, reason in rejections]})

    def _supervise(self, process, *, kind, control, poll_secs, membership=None, idle=None) -> None:
        """Пока процесс жив: первое подтверждение курсора ленты переводит контур в ``running``.

        Вместо паузы главный поток ждёт команду состава и разбирает её здесь
        (add-contour-membership); между командами — ``idle`` (сверка состава со справочником).
        """
        import time
        from datetime import datetime, timezone

        from src.data.market_store import CONTOUR_CONSUMER_PREFIX

        started = datetime.now(timezone.utc)
        consumer = CONTOUR_CONSUMER_PREFIX + kind
        while process.running:
            if control is not None:
                saved = self.market_store.consumer_checkpoint(consumer)
                if saved is not None and _after(saved["acknowledged_at"], started):
                    control.mark_contour_running()
            if idle is not None and process.running:
                idle()
            command = control.next_membership(poll_secs) if control is not None else None
            if command is None:
                if control is None:
                    time.sleep(poll_secs)
                continue
            try:
                membership(command)
            except Exception as exc:
                log.exception("Команда состава не выполнена")
                control.answer_membership(command, 500, {"code": "INTERNAL", "message": type(exc).__name__})

    def cluster_gate(self, state_dir):
        gate, self._cluster_consumer = _live_cluster_gate(
            market_store=self.market_store, data_cache=self.data_cache, state_dir=state_dir,
            catalog=self.catalog)
        return gate

    def serve(self, demand: ContourDemand):
        """Потребности контура → приём, поток, ожидание прогрева, обработчик паттернов и его сторож."""
        self._poller, self._worker = _start_live_ingestion(
            self.data_cache, demand, self.client_provider, early=self.early, timeframes=_timeframes(self.catalog))
        self._tracks = demand.obligations is not None
        waiter = _live_startup_waiter(self._poller, timeout=MARKET_DATA_SETTINGS.startup_wait_timeout_secs)
        if MARKET_STRUCTURE_PATTERNS_ENABLED:
            import redis
            from src.market_structure.worker import PatternWorker

            self.pattern_sink = PatternWorker(
                self.market_store,
                redis.Redis(
                    host=MARKET_STRUCTURE_REDIS_HOST,
                    port=MARKET_STRUCTURE_REDIS_PORT,
                    db=MARKET_STRUCTURE_REDIS_DB,
                    password=MARKET_STRUCTURE_REDIS_PASSWORD,
                    decode_responses=True,
                ),
                # Как прежде: восстановление по паттернам — только при финансовой базе контура.
                recovery_requester=self._worker.note_loss if demand.obligations is not None else None,
                queue_maxsize=MARKET_STRUCTURE_QUEUE_MAXSIZE,
                retention_days=MARKET_STRUCTURE_RETENTION_DAYS,
            )
            self.pattern_sink.start()
            # Закрытые бары пар привязок ставит ядро, не тик контура.
            self._pattern_trigger = PatternTrigger(self.data_cache, self.timeline, self.pattern_sink,
                                                   demand.pattern_pairs)
            self._pattern_trigger.start()
        return waiter

    @property
    def tracks_obligations(self) -> bool:
        """Владелец входа ведёт обязательства только при финансовой базе контура."""
        return self._worker is not None and self._tracks

    def update_obligations(self, obligations) -> None:
        if self._worker is not None and obligations is not None:
            self._worker.set_execution_obligations(obligations)

    def acknowledge_tick(self) -> None:
        """Контур на памяти ядра курсора ленты не держит."""
        return None

    def stop_patterns(self) -> None:
        if self._pattern_trigger is not None:
            self._pattern_trigger.stop()
            self._pattern_trigger = None
        if self.pattern_sink is not None:
            self.pattern_sink.stop()
            self.pattern_sink = None

    def close(self) -> None:
        """Прежний порядок: паттерны, поллер (или ранние полосы), кластерный поток, API; пульс — «остановлено»."""
        if getattr(self, "pulse", None) is not None:
            self.pulse.stop()
        self.stop_patterns()
        if self._poller is not None:
            self._poller.close()
        elif self.early is not None:
            poller = getattr(self.early, "poller", None)
            if poller is not None:
                poller.close()
        if self._cluster_consumer is not None:
            self._cluster_consumer.stop()
        if getattr(self, "_cluster_bars_consumer", None) is not None:
            self._cluster_bars_consumer.stop()
        if self.export_server is not None:
            self.export_server.close()
        # Общее подключение к брокеру (fix-broker-channel-reuse): после поллера вызовов нет.
        close_provider = getattr(getattr(self, "client_provider", None), "close", None)
        if close_provider is not None:
            close_provider()
