import src.grpc_fork  # noqa: F401  — первым, до загрузки gRPC
from src import __version__, bundle_resources
import contextvars
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
import os
import sys

from src.config import (
    CONTOURS_AUTOSTART,
    CONTOURS_FEED_POLL_SECS,
    CONTOURS_HEARTBEAT_SECS,
    CONTOURS_HEARTBEAT_TIMEOUT_SECS,
    CONTOURS_MAX_HISTORY_RUNS,
    MARKET_DATA_DATABASE_FILE,
    trading_enabled,
    MARKET_DATA_SETTINGS,
    MARKET_DATA_EXPORT_HOST,
    MARKET_DATA_EXPORT_PORT,
    MARKET_DATA_EXPORT_TOKEN,
    ROBOT_CONTROL_TOKEN,
    MARKET_STRUCTURE_REDIS_PASSWORD,
    TINKOFF_TOKEN,
    TINKOFF_SANDBOX_TOKEN,
    TINKOFF_TRADE_TOKEN,
    TINKOFF_ACCOUNT_ID,
    FINAM_SECRET_TOKEN,
    FINAM_ACCOUNT_ID,
    FINAM_DEMO_SECRET_TOKEN,
    FINAM_DEMO_ACCOUNT_ID,
    account_bot_token,
    sandbox_bot_token,
    LOGGING_SERVICE_UID,
    LOGGING_FILE,
    LOGGING_LEVEL,
    LOGGING_MAX_BYTES,
    LOGGING_BACKUP_COUNT,
    TELEGRAM_BOT_TOKEN,
    CLOUDFLARE_URL,
    CONTRACT_EXPIRY_BLOCK_DAYS,
    CONTRACT_EXPIRY_CLOSE_BEFORE_END_MIN,
    INTRADAY_SETTINGS,
    runtime_dir,
    HISTORICAL_LOGGING,
    HISTORICAL_SCHEDULE,
    HISTORICAL_ROLLOVER,
)
from src.api.client import client_context
from src.catalog import BindingCatalog, CatalogError
from src.api.emulator_client import EmulatorClientProvider, EmulatorError
from src.bot.launch import (
    MODE_EMULATION,
    MODE_HISTORY,
    SOURCE_API,
    LaunchError,
    LaunchRequest,
    Rejection,
    describe_choice,
    equivalent_command,
    parse_instrument_tokens,
    parse_launch_args,
    resolve_emulation,
    resolve_history,
)
from src.assembly.contour import ContourSettings, TradingContour, _strategy_map, family_warmup
from src.assembly.core import CoreStarter, LiveCore, _say
from src.assembly.history import HistoricalMarketServices
from src.assembly.history_runs import HistoryRuns, PreflightOutcome, clear_attempt, refusal_reason
from src.assembly.core_state import CORE_DATABASE_FILE, CoreStateStore
from src.assembly.process import JournalMigrationError, contour_dir
from src.assembly.pulse import CorePulseWriter
from src.assembly import recovery as contour_recovery
from src.assembly.services import _timeframes
from src.bot.launch_control import LaunchControl
from src.bot.run_session import build_run_session
from src.data.timeutil import to_naive
from src.history.preflight import active_pairs, run_preflight, run_chain_preflight, smallest_period
from src.history.bindings import selection_bindings
from src.history.selection import HistorySelection
from src.history.report import (
    MarketDataSync,
)
from src.scheduler.clock import HistoricalClock
from src.data.loader import load_candles, resolve_instrument_id
from src.instruments import Instrument, normalize_instrument
from src.logging_setup import get_logger, setup_logging
from src.runtime_lock import RuntimeLockError, acquire_runtime_lock
from src.runtime_limits import describe as describe_open_files, raise_open_files_limit

log = get_logger(__name__)

_SECRETS = (TINKOFF_TOKEN, TELEGRAM_BOT_TOKEN, CLOUDFLARE_URL,
            MARKET_DATA_EXPORT_TOKEN, ROBOT_CONTROL_TOKEN, MARKET_STRUCTURE_REDIS_PASSWORD,
            TINKOFF_SANDBOX_TOKEN, sandbox_bot_token(),
            TINKOFF_TRADE_TOKEN, TINKOFF_ACCOUNT_ID, account_bot_token(),
            FINAM_SECRET_TOKEN, FINAM_ACCOUNT_ID, FINAM_DEMO_SECRET_TOKEN, FINAM_DEMO_ACCOUNT_ID)


# Снимок справочника процесса (add-binding-catalog-store): ставит вход процесса через ``_use_catalog``.
_CATALOG: BindingCatalog | None = None


# Снимок на время одного вызова в своём потоке (add-binding-catalog-edit): проверка прогона с черновиками.
_CATALOG_SCOPE: contextvars.ContextVar[BindingCatalog | None] = contextvars.ContextVar("catalog_scope", default=None)


def _catalog() -> BindingCatalog:
    """Снимок справочника инструментов и привязок (refactor-binding-catalog): точка сборки берёт его
    здесь и передаёт ядру, службам, контурам и API; модули ``src/`` глобалы привязок не читают.

    Источник — справочник в ``core.sqlite3`` (add-binding-catalog-store): у робота и контуров — из базы,
    у прогона истории — снимок его постановки. Пока вход процесса снимок не поставил (тесты внутренних
    функций), — стартовый набор ``default-catalog.json``. Проверка прогона с черновиками подменяет снимок
    только в своём потоке (``_CATALOG_SCOPE``)."""
    scoped = _CATALOG_SCOPE.get()
    if scoped is not None:
        return scoped
    if _CATALOG is not None:
        return _CATALOG
    from src.catalog.document import starter_catalog

    return starter_catalog()


def _use_catalog(catalog: BindingCatalog | None) -> BindingCatalog | None:
    global _CATALOG
    _CATALOG = catalog
    return catalog


# Текущий снимок робота (add-binding-catalog-edit): ставит ``_run_robot``; правка справочника пересобирает его.
_LIVE = None


def _use_live(live):
    global _LIVE
    _LIVE = live
    return live


def _binding_cards(everything: bool = False):
    """Карточки привязок для слоя API: текущая ревизия справочника робота (``LiveCards``), иначе снимок.

    ``everything`` — и черновики, и архив: имена стратегий в ресурсах торговли."""
    if _LIVE is None:
        return _catalog().cards()
    from src.catalog.live import LiveCards

    return LiveCards(_LIVE, everything=everything)


def _live_catalog(path: Path):
    """Поставщик текущего снимка робота: после команды справочника — снимок из базы с проверкой."""
    from src.catalog.live import LiveCatalog
    from src.catalog.store import CatalogStore

    return _use_live(LiveCatalog(CatalogStore(path), lambda: _use_catalog(_stored_catalog(path, readonly=False)),
                                 initial=_catalog(), validate=lambda catalog: _check_catalog(catalog, path.name)))


def _check_catalog(catalog: BindingCatalog, where: str) -> BindingCatalog:
    """Снимок справочника — по правилам конфигурации и его же профилям: управление, фильтры, ТФ, кластеры,
    ``triple_screen`` (add-binding-catalog-profiles)."""
    from src.catalog.validation import validate_catalog
    from src.config import TIMEFRAMES

    validate_catalog(catalog, timeframes=tuple(TIMEFRAMES), path=where)
    return catalog


def _stored_catalog(path: Path, *, readonly: bool) -> BindingCatalog:
    """Справочник из базы ядра (``StoredCatalogSource``) с проверкой; процессы контуров — только на чтение."""
    from src.catalog.store import StoredCatalogSource
    from src.config import TIMEFRAMES

    return StoredCatalogSource(path, timeframes=tuple(TIMEFRAMES), readonly=readonly).load()


def _first_document(legacy):
    """Снимок первого старта (add-binding-catalog-export, design.md решение 5): старые секции ``robot.toml``
    поверх стартового набора или сам стартовый набор, с проверкой; ``(снимок, источник)``."""
    from src.catalog.document import STARTER_FILENAME, document_catalog, starter_document
    from src.catalog.legacy import legacy_document
    from src.config import TIMEFRAME, TIMEFRAMES

    starter = starter_document()
    if legacy is None:
        return document_catalog(starter, timeframes=tuple(TIMEFRAMES), where=STARTER_FILENAME), STARTER_FILENAME
    try:
        document = legacy_document(legacy.path, starter=starter, default_timeframe=TIMEFRAME,
                                   timeframes=tuple(TIMEFRAMES))
        catalog = document_catalog(document, timeframes=tuple(TIMEFRAMES), where=legacy.path.name)
    except CatalogError as exc:
        raise CatalogError(f"Старые секции {', '.join(legacy.sections)} не перенесены в справочник: {exc}. "
                           f"Исправьте их или удалите из {legacy.path.name} — тогда робот возьмёт стартовый "
                           "набор.") from None
    return catalog, legacy.path.name


_CONFIG_LEGACY = object()   # старые секции — из загруженной конфигурации (src.config.LEGACY_CONFIG)


def _prepare_catalog(path: Path, legacy=_CONFIG_LEGACY) -> dict:
    """Робот (add-binding-catalog-store, add-binding-catalog-export): при пустом справочнике — импорт стартового
    набора или однократный перенос старых секций ``robot.toml``; снимок из базы; предупреждение о старых
    секциях. Возвращает сводку для ``GET /api/v1/core``."""
    from src.catalog.legacy import migration_message
    from src.catalog.store import CatalogStore
    from src.config import LEGACY_CONFIG

    legacy = LEGACY_CONFIG if legacy is _CONFIG_LEGACY else legacy
    store = CatalogStore(path)
    state = store.state()
    migrated = False
    if state is None or not store.profiles():
        first, source = _first_document(legacy)
        outcome = store.import_catalog(first, source=source)
        migrated = legacy is not None and (outcome.imported or bool(outcome.profiles))
        if outcome.imported:
            log.info("Справочник привязок импортирован из %s в %s: инструментов %s, привязок %s, профилей %s, "
                     "ревизия %s", source, path.name, outcome.instruments, outcome.bindings, outcome.profiles,
                     outcome.revision)
        elif outcome.profiles:
            # База К1–К3 (add-binding-catalog-profiles): профили управления и фильтры — отдельной ревизией.
            log.info("Профили управления и фильтры импортированы из %s в %s: профилей %s, ревизия %s", source,
                     path.name, outcome.profiles, outcome.revision)
    catalog = _use_catalog(_stored_catalog(path, readonly=False))
    legacy_config = None
    if legacy is not None:
        message = migration_message(legacy.sections, migrated=migrated, where=legacy.path.name)
        log.warning("%s", message)
        legacy_config = {"sections": list(legacy.sections), "migrated": migrated, "message": message}
    return {"revision": catalog.revision, "edited": store.edited(), "legacy_config": legacy_config}


def _process_catalog(data_dir: Path) -> BindingCatalog | None:
    """Процесс контура: справочник из ``core.sqlite3`` только на чтение; ошибка — в лог, ``None``."""
    try:
        return _use_catalog(_stored_catalog(data_dir / CORE_DATABASE_FILE, readonly=True))
    except CatalogError as exc:
        log.error("Справочник привязок не загружен: %s", exc)
        print(f"Справочник привязок не загружен: {exc}")
        return None


def _catalog_follower(data_dir: Path, contour_id: str):
    """Ревизия справочника на ходу в процессе контура (add-binding-catalog-edit): только чтение базы ядра."""
    from src.catalog.live import CatalogFollower

    path = data_dir / CORE_DATABASE_FILE
    return CatalogFollower(path, catalog=_catalog(), load=lambda: _stored_catalog(path, readonly=True),
                           contour_id=contour_id)


def _history_catalog(launch: dict, data_dir: Path) -> BindingCatalog:
    """Прогон истории: снимок справочника его постановки из ``launch.json``; у прогона без снимка — из базы."""
    from dataclasses import replace

    from src.catalog.model import catalog_from_payload

    if launch.get("catalog") is not None:
        catalog = catalog_from_payload(launch["catalog"])
        if "profiles" not in launch["catalog"]:
            # Прогон поставлен до К4 (add-binding-catalog-export): профилей конфигурации больше нет — профили из базы.
            from src.catalog.store import read_snapshot

            catalog = replace(catalog, profiles=read_snapshot(data_dir / CORE_DATABASE_FILE).profiles)
        return _use_catalog(_check_catalog(catalog, "launch.json"))
    return _use_catalog(_stored_catalog(data_dir / CORE_DATABASE_FILE, readonly=True))


def _live_contour_secrets() -> tuple:
    """Секреты контуров на брокере из их описаний (add-finam-contour): токен, номер счёта, токен бота."""
    from src.broker_contour.contours import LIVE_CONTOURS
    from src.config import contour_env

    found = []
    for spec in LIVE_CONTOURS:
        found += [os.getenv(spec.token_env), contour_env(spec.contour_id, "telegram_bot_env")]
        if spec.account_id_env:
            found.append(os.getenv(spec.account_id_env))
    return tuple(found)


_SECRETS += _live_contour_secrets()


_OPEN_FILES = None  # итог подъёма предела открытых файлов при запуске процесса (fix-sqlite-connection-close)


def _log_open_files() -> None:
    """Строка журнала о пределе открытых файлов — после настройки журнала процесса."""
    line = None if _OPEN_FILES is None else describe_open_files(_OPEN_FILES)
    if line is not None:
        getattr(log, line[0])("%s", line[1])


def main(argv=None):
    """Точка входа: служебный вход процесса контура или робот без параметров (add-history-contour)."""
    try:
        return _main(argv)
    finally:
        _use_catalog(None)     # снимок справочника — на время процесса; тесты зовут main много раз
        _use_live(None)


def _main(argv=None):
    global _OPEN_FILES
    _OPEN_FILES = raise_open_files_limit()  # до открытия баз, сокетов и запуска процессов контуров
    # Сертификаты сборки — в память до первых подключений: временная распаковка onefile
    # через ~3 суток пропадает (fix-onefile-bundle-resources).
    bundle_resources.preload()
    argv = list(argv or [])
    if argv[:1] == ["--contour"]:
        # Служебный вход процесса контура: его запускает робот (add-contour-process).
        return _run_contour(argv[1] if len(argv) > 1 else "", argv[2:])
    try:
        parse_launch_args(argv)
    except LaunchError as exc:
        print(str(exc))
        return 2
    return _run_robot()


def _run_contour(kind: str, args=()) -> int:
    """Процесс торгового контура: блокировка и журнал в своей папке, файл запуска, лента ядра (D1)."""
    import signal

    from src.assembly.contracts import contracts_from_payload, instrument_from_payload
    from src.assembly.contour_control import STATUS_FILE, ContourControl
    from src.config import DATABASE_FILE
    from src.assembly.feed import FeedMarketServices
    from src.assembly.process import LaunchFileError, StdinStop, read_launch
    from src.assembly.pulse import CorePulse
    from src.bot.run_session import StoppableRunSession
    from src.data.market_store import MarketDataStore

    from src.broker_contour.contours import LIVE_CONTOURS, live_contour

    if kind == MODE_HISTORY:
        return _run_history_contour(args[0] if args else "")
    if live_contour(kind) is not None:
        return _run_broker_contour(kind)
    if kind != MODE_EMULATION:
        names = [MODE_EMULATION, MODE_HISTORY, *sorted((contour.contour_id for contour in LIVE_CONTOURS), reverse=True)]
        print(f"Неизвестный вид контура {kind!r}: поддерживаются {', '.join(names[:-1])} и {names[-1]}.")
        return 2
    data_dir = runtime_dir()
    directory = contour_dir(data_dir, kind)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        acquire_runtime_lock(directory)
    except RuntimeLockError as exc:
        print(str(exc))
        return 1
    setup_logging(
        service_uid=LOGGING_SERVICE_UID, log_file=str(directory / LOGGING_FILE),
        secrets=_SECRETS,
        **_log_settings(False, None),
    )
    log.info("Контур %s v%s запущен", kind, __version__)
    _log_open_files()
    try:
        launch = read_launch(directory, kind)
    except LaunchFileError as exc:
        log.error("%s", exc)
        print(str(exc))
        return 2
    if _process_catalog(data_dir) is None:
        return 2
    stop = StdinStop()
    stop.start()
    # Ctrl+C в консоли доходит и до контура: останавливаемся на границе тика, а не посреди него.
    signal.signal(signal.SIGINT, lambda *_: stop.request("Ctrl+C"))
    # Желаемое ядра читается на границе тика; завершение остановки ставит тот же флаг, что stdin.
    control = ContourControl(core_db=data_dir / CORE_DATABASE_FILE, contour_id=kind,
                             journal_db=directory / DATABASE_FILE, status_path=directory / STATUS_FILE,
                             request_stop=stop.request, version=__version__,
                             warm_timeout=MARKET_DATA_SETTINGS.startup_wait_timeout_secs,
                             catalog=_catalog_follower(data_dir, kind))
    # Пульс ядра (add-contour-recovery): без него — запрет входов, «остановлено» и чужая версия — выход.
    pulse = CorePulse(data_dir / CORE_DATABASE_FILE, version=__version__, interval=CONTOURS_HEARTBEAT_SECS,
                      timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS, on_stop=stop.request, on_check=control.touch)
    pulse.start()
    instruments = [instrument_from_payload(item) for item in launch["instruments"]]
    services = FeedMarketServices(MarketDataStore(data_dir / MARKET_DATA_DATABASE_FILE), contour_id=kind,
                                  data_dir=data_dir, tracks_obligations=trading_enabled(), catalog=_catalog(),
                                  poll_seconds=CONTOURS_FEED_POLL_SECS)
    contour = TradingContour(ContourSettings(
        kind=kind, state_dir=directory, channel_names=None, clock=None,
        session=StoppableRunSession(stop.requested), client_provider=None, instruments=instruments,
        catalog=_catalog(), contracts=contracts_from_payload(launch.get("contracts") or {}), control=control,
        portfolio_pct=_contour_portfolio_pct(kind), commission_pct=_contour_commission_pct(kind),
    ), services)
    try:
        contour.build()
        contour.run(services.serve(contour.demand()))
        pulse.close()
        # Штатный выход — отметка для ядра, подхватившего процесс без кода возврата.
        control.finish(stop.reason or "цикл завершён")
    finally:
        pulse.close()
        services.close()
        contour.close()
    log.info("Контур %s остановлен: %s", kind, stop.reason or "цикл завершён")
    return 0


def _run_broker_contour(contour_id: str) -> int:
    """Процесс контура на брокере по его описанию (refactor-broker-port): песочница, «Счёт», на Ф2 — Финам.

    Настройки — из ``[contours.<номер>]``, токен и номер счёта — из окружения по именам описания, адаптер
    брокера — ``_broker_sessions``. При ``orders = false`` — только чтение счёта, при ``true`` — торговля
    привязками (add-tinvest-orders, enable-live-trading).
    """
    import signal

    from src.assembly.process import LaunchFileError, StdinStop, read_launch
    from src.assembly.pulse import CorePulse
    from src.broker_contour.broker import ExitPolicy
    from src.broker_contour.notify import build_channels
    from src.broker_contour.process import BrokerContour, BrokerContourSettings
    from src.broker_contour.contours import live_contour
    from src.config import (BAR_TIME_TZ_OFFSET_HOURS, CLOUDFLARE_URL, NOTIFIER_TELEGRAM_MAX_TRANSPORT_ATTEMPTS,
                            NOTIFIER_TELEGRAM_REQUEST_TIMEOUT, contour_env, contour_setting)
    from src.events.bus import EventBus
    from src.notifier.factory import close_channels

    spec = live_contour(contour_id)
    data_dir = runtime_dir()
    directory = contour_dir(data_dir, contour_id)
    directory.mkdir(parents=True, exist_ok=True)
    try:
        acquire_runtime_lock(directory)
    except RuntimeLockError as exc:
        print(str(exc))
        return 1
    setup_logging(service_uid=LOGGING_SERVICE_UID, log_file=str(directory / LOGGING_FILE), secrets=_SECRETS,
                  **_log_settings(False, None))
    log.info("Контур %s v%s запущен", contour_id, __version__)
    _log_open_files()
    try:
        launch = read_launch(directory, contour_id)
    except LaunchFileError as exc:
        log.error("%s", exc)
        print(str(exc))
        return 2
    if _process_catalog(data_dir) is None:
        return 2
    stop = StdinStop()
    stop.start()
    signal.signal(signal.SIGINT, lambda *_: stop.request("Ctrl+C"))

    def setting(key: str):
        return contour_setting(contour_id, key)

    orders = bool(setting("orders"))       # true — настоящие заявки (enable-live-trading); включает владелец
    settings = BrokerContourSettings(
        orders=orders, max_daily_loss_pct=setting("max_daily_loss_pct"),
        max_rejects_in_row=setting("max_rejects_in_row"),
        exit_policy=ExitPolicy(setting("exit_offset_steps"), setting("exit_requote_secs"),
                               setting("exit_requote_attempts"), stop_place_secs=setting("stop_place_secs")),
        contour_id=contour_id, kind=spec.kind, broker=spec.broker, provider=spec.provider, directory=directory,
        core_db=data_dir / CORE_DATABASE_FILE, version=__version__, token=os.getenv(spec.token_env) or None,
        token_env=spec.token_env,
        account_id=(os.getenv(spec.account_id_env) or None) if spec.account_id_env else None,
        account_id_env=spec.account_id_env,
        bot_token=contour_env(contour_id, "telegram_bot_env"), bot_env=setting("telegram_bot_env"),
        channel_id=contour_env(contour_id, "telegram_channel_env"), channel_env=setting("telegram_channel_env"),
        reconcile_every_secs=setting("reconcile_every_min") * 60, catalog=_catalog(),
        catalog_load=lambda: _stored_catalog(data_dir / CORE_DATABASE_FILE, readonly=True))
    bus, channels = EventBus(), []
    if settings.bot_token and settings.channel_id:
        channels = build_channels(bot_token=settings.bot_token, channel_id=settings.channel_id, directory=directory,
                                  cloudflare_url=CLOUDFLARE_URL, tz_offset_hours=BAR_TIME_TZ_OFFSET_HOURS,
                                  request_timeout=NOTIFIER_TELEGRAM_REQUEST_TIMEOUT,
                                  max_transport_attempts=NOTIFIER_TELEGRAM_MAX_TRANSPORT_ATTEMPTS,
                                  contour=contour_id, orders=orders)
        bus.subscribe_all(channels)
    contour = BrokerContour(settings, session_factory=_broker_sessions(spec, settings), bus=bus, stop=stop,
                            pid=os.getpid(),
                            trading_factory=_broker_trading_factory(contour_id, directory, data_dir, launch, stop, bus))
    pulse = CorePulse(data_dir / CORE_DATABASE_FILE, version=__version__, interval=CONTOURS_HEARTBEAT_SECS,
                      timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS, on_stop=stop.request, on_check=contour.touch)
    pulse.start()
    try:
        return contour.run()
    finally:
        pulse.close()
        close_channels(channels)


def _broker_sessions(spec, settings):
    """Точка сборки адаптера брокера по описанию контура (refactor-broker-port, решение 4; add-finam-contour).

    Единственное место, где выбирается пакет адаптера; общий код контура получает готовую фабрику сессий.
    """
    from src.broker_contour.tinvest.session import adapter

    if spec.adapter == "tinvest-sandbox":
        return adapter("sandbox", token=settings.token)
    if spec.adapter == "tinvest-account":
        from src.account.fee_probes import FeeProbes

        # Разведка комиссий — только при чтении: свои сделки комиссию берут из операций сами.
        return adapter("account", token=settings.token, account_id=settings.account_id, orders=settings.orders,
                       fee_probes=None if settings.orders else FeeProbes)
    if spec.adapter == "finam-account":
        from src.broker_contour.finam.session import adapter as finam_adapter
        from src.broker_contour.tinvest.catalog import catalog

        # Карточки ядра — справочник Т-Инвест на токене ядра (add-finam-contour, решение 4).
        return finam_adapter(secret=settings.token, account_id=settings.account_id, orders=settings.orders,
                             catalog_factory=catalog(TINKOFF_TOKEN))
    raise ValueError(f"Неизвестный адаптер брокера {spec.adapter!r} контура {spec.contour_id}")


class _BrokerTradingPart:
    """Торговая часть контура на брокере: ``TradingContour`` эмуляции на ленте ядра (add-tinvest-orders)."""

    def __init__(self, contour, services):
        self._contour, self._services = contour, services

    @property
    def runtime(self):
        return self._contour.runtime

    def build(self):
        self._contour.build()

    def waiter(self):
        return self._services.serve(self._contour.demand())

    def run(self, waiter):
        self._contour.run(waiter)

    def close(self):
        self._services.close()
        self._contour.close()


def _broker_trading_factory(kind: str, directory: Path, data_dir: Path, launch: dict, stop, bus):
    """Фабрика торговой части: инструменты и карточки контрактов привязок — из ``launch.json`` ядра."""

    def factory(trading, control, strategies):
        from src.assembly.contracts import contracts_from_payload, instrument_from_payload
        from src.assembly.feed import FeedMarketServices
        from src.bot.run_session import StoppableRunSession
        from src.data.market_store import MarketDataStore

        instruments = [instrument_from_payload(item) for item in launch.get("instruments") or ()]
        services = FeedMarketServices(MarketDataStore(data_dir / MARKET_DATA_DATABASE_FILE), contour_id=kind,
                                      data_dir=data_dir, tracks_obligations=True, catalog=_catalog(),
                                      poll_seconds=CONTOURS_FEED_POLL_SECS)
        contour = TradingContour(ContourSettings(
            kind=kind, state_dir=directory, channel_names=None, clock=None,
            session=StoppableRunSession(stop.requested), client_provider=None, instruments=instruments,
            catalog=_catalog(), contracts=contracts_from_payload(launch.get("contracts") or {}), control=control,
            strategies=strategies, broker_trading=trading, bus=bus,
            portfolio_pct=_contour_portfolio_pct(kind), commission_pct=_contour_commission_pct(kind)), services)
        return _BrokerTradingPart(contour, services)

    return factory


def _contour_commission_pct(kind: str):
    """Своя комиссия контура, % стоимости контракта за сторону (add-commission-pct); None — общий процент."""
    from src.config import (CONTOUR_ACCOUNT_COMMISSION_PCT, CONTOUR_EMULATION_COMMISSION_PCT,
                            CONTOUR_SANDBOX_COMMISSION_PCT, contour_setting)

    known = {MODE_EMULATION: CONTOUR_EMULATION_COMMISSION_PCT, "sandbox": CONTOUR_SANDBOX_COMMISSION_PCT,
             "account": CONTOUR_ACCOUNT_COMMISSION_PCT}
    return known[kind] if kind in known else contour_setting(kind, "commission_pct")


def _contour_portfolio_pct(kind: str):
    """Свой риск портфеля контура (add-contour-risk-limit); None — общий [trading.risk_limits] portfolio_pct."""
    from src.config import (CONTOUR_ACCOUNT_PORTFOLIO_PCT, CONTOUR_EMULATION_PORTFOLIO_PCT,
                            CONTOUR_SANDBOX_PORTFOLIO_PCT, contour_setting)

    known = {MODE_EMULATION: CONTOUR_EMULATION_PORTFOLIO_PCT, "sandbox": CONTOUR_SANDBOX_PORTFOLIO_PCT,
             "account": CONTOUR_ACCOUNT_PORTFOLIO_PCT}
    return known[kind] if kind in known else contour_setting(kind, "portfolio_pct")   # другие контуры на брокере


def _run_history_contour(name: str) -> int:
    """Процесс прогона истории (add-history-contour): папка прогона, снимок от робота, прежний путь истории."""
    import signal

    from src.assembly.history_runs import RUN_PREFIX, HistoryProgress, history_dir
    from src.assembly.process import LaunchFileError, StdinStop, read_launch
    from src.bot.launch import parse_moment

    data_dir = runtime_dir()
    directory = history_dir(data_dir) / name
    if not name or not directory.is_dir():
        print(f"Нет папки прогона истории {directory}: прогон запускает робот командой API.")
        return 2
    try:
        acquire_runtime_lock(directory)
    except RuntimeLockError as exc:
        print(str(exc))
        return 1
    setup_logging(service_uid=LOGGING_SERVICE_UID, log_file=str(directory / LOGGING_FILE), secrets=_SECRETS,
                  **_log_settings(True, None))
    run_id = RUN_PREFIX + name
    log.info("Прогон %s v%s запущен", run_id, __version__)
    _log_open_files()
    try:
        launch = read_launch(directory, run_id)
    except LaunchFileError as exc:
        log.error("%s", exc)
        print(str(exc))
        return 2
    stop = StdinStop()
    stop.start()
    # Ctrl+C в консоли доходит и до прогона: отчёт пишется после тика, а не обрывается.
    signal.signal(signal.SIGINT, lambda *_: stop.request("Ctrl+C"))
    progress = HistoryProgress(directory, run_id=run_id, core_db=data_dir / CORE_DATABASE_FILE, version=__version__,
                               interval=CONTOURS_HEARTBEAT_SECS, stop_event=stop.requested)
    progress.start()
    provider = EmulatorClientProvider()
    provider.use_snapshot(launch.get("snapshot_generation"))
    sync = MarketDataSync(**(launch.get("market_data_sync") or {}))
    request = LaunchRequest(MODE_HISTORY, SOURCE_API, tuple(launch["instruments"]),
                            start=parse_moment(launch["from"]), end=parse_moment(launch["to"]),
                            pause=float(launch["pause"]))
    code = 1
    try:
        _history_catalog(launch, data_dir)
        code = _run_history(request.start, request.end, request.pause, request, state_dir=directory,
                            provider=provider, market_data_sync=sync, progress=progress)
    except CatalogError as exc:
        log.error("Прогон %s: справочник привязок не загружен: %s", run_id, exc)
        progress.fail(f"справочник привязок не загружен: {exc}")
        code = 2
    except Exception as exc:
        log.exception("Прогон %s завершился сбоем", run_id)
        progress.fail(f"сбой прогона: {type(exc).__name__}")
        code = 1
    finally:
        progress.finish(code)
    log.info("Прогон %s завершён с кодом %s", run_id, code)
    return code


def _run_robot(state_dir: Path | None = None, client_provider=None) -> int:
    """Робот без параметров: API управления и очередь истории, затем ядро с повтором старта (add-history-contour)."""
    state_dir = Path(state_dir or runtime_dir())
    state_dir.mkdir(parents=True, exist_ok=True)
    try:
        acquire_runtime_lock(state_dir)
    except RuntimeLockError as exc:
        print(str(exc))
        return 1
    setup_logging(service_uid=LOGGING_SERVICE_UID, log_file=str(state_dir / LOGGING_FILE), secrets=_SECRETS,
                  **_log_settings(False, None))
    log.info("Робот v%s запущен", __version__)
    _log_open_files()
    if not ROBOT_CONTROL_TOKEN:
        _say("Робот не запущен: в .env не задан ROBOT_CONTROL_TOKEN — без ключа управления роботом нельзя "
             "управлять (эмуляция и история запускаются командами API).")
        return 2
    core_state = CoreStateStore(state_dir / CORE_DATABASE_FILE)
    # Пульс — до любого решения о контурах: свежий контур не должен прочитать «остановлено» прошлого робота.
    pulse = CorePulseWriter(core_state, pid=os.getpid(), version=__version__, interval=CONTOURS_HEARTBEAT_SECS)
    pulse.start()
    try:
        catalog_info = _prepare_catalog(state_dir / CORE_DATABASE_FILE)
    except CatalogError as exc:
        _say(f"Робот не запущен: справочник привязок — {exc}")
        pulse.stop()
        return 2
    live = _live_catalog(state_dir / CORE_DATABASE_FILE)
    control = LaunchControl(core_state=core_state, contour_dir=contour_dir(state_dir, MODE_EMULATION),
                            log_file=LOGGING_FILE, catalog=_binding_cards(),
                            all_catalog=_binding_cards(everything=True))
    control.accept_commands()
    history = HistoryRuns(core_state, state_dir, max_runs=CONTOURS_MAX_HISTORY_RUNS, version=__version__,
                          heartbeat_timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS, share_strategies=_catalog().share,
                          future_strategies=_catalog().future, log_file=LOGGING_FILE,
                          provider_factory=EmulatorClientProvider, say=_say, checker=_history_preflight,
                          catalog=live)
    history.recover()
    control.history = history
    core = LiveCore(state_dir, client_provider, catalog=_catalog())
    core.catalog_info = catalog_info
    # Правка справочника: ревизия в GET /api/v1/core; ядро (ТФ полос, кластеры) остаётся на снимке старта.
    live.on_change(lambda catalog: catalog_info.update(revision=catalog.revision, edited=True))
    core.pulse = pulse
    core.starter = CoreStarter(core, token_required=client_provider is None)
    control.core_status = core.core_snapshot
    control.contour_busy = lambda: _contour_busy(state_dir)
    supervisors = _broker_supervisors(state_dir, core_state)
    sandbox = supervisors["sandbox"]
    live = _live_supervisors(supervisors)
    try:
        server = core.start_control_api(control)
    except OSError as exc:
        _say(f"Робот не запущен: API управления не поднялся на {MARKET_DATA_EXPORT_HOST}:{MARKET_DATA_EXPORT_PORT} "
             f"({type(exc).__name__}) — порт занят другим процессом?")
        pulse.stop()
        return 2
    server.sandbox = _sandbox_control(sandbox, core_state, resolve_binding=_binding_resolver(core))
    server.trading = _contour_trading(state_dir, sandbox, {base: supervisor for base, (_, supervisor) in live.items()})
    server.live = {base: _account_control(spec, supervisor, core_state, resolve_binding=_binding_resolver(core),
                                          trades=server.trading.get(base), history=history)
                   for base, (spec, supervisor) in live.items()}
    server.comparison = _contour_comparison(server.trading, core_state)
    server.comparisons = _live_comparisons(server.trading, core_state)
    server.indicators = _indicators_view()
    server.catalog = _catalog_view(state_dir, core_state, server.trading, lambda: core.catalog_info, core=core,
                                   history=history)
    host, port = server.address
    _say(f"Робот запущен, API: http://{host}:{port}")
    history.start()
    code = 0
    try:
        if core.starter.run():
            # Контуры на брокере — раньше эмуляции, в порядке описаний: первым «Счёт», затем песочница.
            _recover_broker_contours(*supervisors.values())
            code = _serve_emulation(state_dir, core, core_state, control, client_provider)
        else:
            _wait_for_ctrl_c()
    except KeyboardInterrupt:
        log.info("Робот останавливается по Ctrl+C")
    finally:
        # «Остановлено» в пульсе — раньше ожидания прогонов: подхваченные прогоны узнают об остановке из него.
        pulse.stop()
        history.close()
        for supervisor in supervisors.values():
            supervisor.stop()
        core.close()
    return code


def _recover_broker_contours(*supervisors) -> None:
    """Судьбы контуров на брокере по порядку; сбой подъёма одного не держит следующие (add-account-contour)."""
    for supervisor in supervisors:
        try:
            supervisor.recover()
        except Exception as exc:  # noqa: BLE001 — сбой подъёма одного контура не держит остальные
            log.error("Подъём контура %s не удался (%s)", supervisor.contour_id, type(exc).__name__)


def _broker_supervisors(state_dir, core_state) -> dict:
    """Надзиратели контуров на брокере по их описаниям (refactor-broker-port): свой поток ядра у каждого.

    Порядок словаря — порядок описаний и подъёма: первым «Счёт» (add-account-contour), затем песочница.
    """
    from src.assembly.broker_supervisor import BrokerContourSupervisor
    from src.broker_contour.contours import LIVE_CONTOURS

    return {spec.contour_id: BrokerContourSupervisor(
        contour_id=spec.contour_id, kind=spec.kind, state_dir=state_dir, core_state=core_state, version=__version__,
        autostart=CONTOURS_AUTOSTART, heartbeat_timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS,
        heartbeat_secs=CONTOURS_HEARTBEAT_SECS, say=_say) for spec in LIVE_CONTOURS}


def _active_members(core_state, kind: str) -> set[str]:
    desired = core_state.desired(kind)
    return set() if desired is None else {member.key for member in desired.members if member.active}


def _live_supervisors(supervisors: dict) -> dict:
    """Контуры вида «счёт» по описаниям (add-finam-contour): базовый путь API → (описание, надзиратель)."""
    from src.bot import control_views as views
    from src.broker_contour import ACCOUNT
    from src.broker_contour.contours import LIVE_CONTOURS

    return {views.live_base(spec.contour_id): (spec, supervisors[spec.contour_id])
            for spec in LIVE_CONTOURS if spec.kind == ACCOUNT}


def _account_control(spec, supervisor, core_state, resolve_binding=None, trades=None, history=None):
    """Ресурс контура вида «счёт» (add-account-contour, add-finam-contour): состав — любые активные привязки
    справочника (add-launch-guard), заявки — по ``[contours.<номер>] orders`` (enable-live-trading); свои части — по
    описанию и адаптеру. ``trades`` — журнал контура и ``history`` — прогоны истории для правила отключения."""
    from src.bot import control_views as views
    from src.bot.account_control import AccountControl
    from src.bot.binding_stats import BindingStats
    from src.config import contour_setting

    def emulation_members():
        desired = core_state.desired(MODE_EMULATION)
        return () if desired is None else desired.members

    extras = None
    if spec.adapter == "tinvest-account":
        from src.account.fee_probes import fee_probe_extras

        extras = fee_probe_extras         # разведка комиссий на чужих сделках — только у Т-Инвест
    return AccountControl(kind=supervisor.contour_id, core_state=core_state, supervisor=supervisor,
                          catalog=_binding_cards(),
                          emulation_members=emulation_members, log_file=LOGGING_FILE,
                          resolve_binding=resolve_binding, orders_enabled=bool(contour_setting(spec.contour_id, "orders")),
                          trades=trades, drift_base=BindingStats(trading={}, titles={}, history=history).drift_baseline,
                          base=views.live_base(spec.contour_id), title=spec.name,
                          provider=spec.provider, section=spec.contour_id, reconcile_extras=extras,
                          comparison=spec.comparison, guards=spec.trading)


def _account_comparison(trading: dict, core_state):
    """«Счёт» против песочницы и эмуляции (enable-live-trading); без заявок на счёте ресурса нет."""
    from src.bot import control_views as views
    from src.bot.comparison_view import AccountComparison
    from src.broker_contour import ACCOUNT
    from src.config import CONTOUR_ACCOUNT_ORDERS

    if not CONTOUR_ACCOUNT_ORDERS or views.ACCOUNT not in trading:
        return None
    return AccountComparison(account=trading[views.ACCOUNT], sandbox=trading[views.SANDBOX],
                             emulation=trading[views.EMULATION], members=lambda: _active_members(core_state, ACCOUNT),
                             catalog=_binding_cards())


def _live_comparisons(trading: dict, core_state) -> dict:
    """Сравнения контуров вида «счёт» по описаниям (add-finam-compare): путь отчёта → отчёт.

    Отчёт строится у описания со сравнением и включёнными заявками. «Счёт» — прежний отчёт
    (``_account_comparison``); другой «счёт» сравнивается ещё и со «Счётом» — деньги брокеров на лот."""
    from src.bot import control_views as views
    from src.bot.comparison_view import AccountComparison
    from src.broker_contour import ACCOUNT
    from src.broker_contour.contours import LIVE_CONTOURS
    from src.config import contour_setting

    found = {}
    account = _account_comparison(trading, core_state)
    if account is not None:
        found[views.ACCOUNT_COMPARISON] = account
    for spec in LIVE_CONTOURS:
        base = views.live_base(spec.contour_id)
        if spec.kind != ACCOUNT or spec.contour_id == ACCOUNT or not spec.comparison or base not in trading \
                or not contour_setting(spec.contour_id, "orders"):
            continue
        own = trading[base]
        found[base + "/comparison"] = AccountComparison(
            account=own, sandbox=trading[views.SANDBOX], emulation=trading[views.EMULATION],
            members=lambda contour=spec.contour_id: _active_members(core_state, contour),
            catalog=_binding_cards(), own=spec.contour_id, base=base,
            peers={ACCOUNT: trading[views.ACCOUNT]} if views.ACCOUNT in trading else None,
            brokers=ACCOUNT if views.ACCOUNT in trading else None,
            account_fees=own.account_fees if own.has_account_fees else None)
    return found


def _indicators_view():
    """Индикаторы стратегий привязок на свечах базы ядра (add-indicators-api): та же конфигурация и глубина,
    что у живого анализа."""
    from src.bot.indicators_view import IndicatorsView
    from src.config import ANALYSIS_DEPTH, TIMEFRAMES

    live, started = _LIVE, _catalog()
    return IndicatorsView(share_strategies=started.share, future_strategies=started.future,
                          catalog=None if live is None else live.current, strategy_map=_strategy_map(),
                          profiles=started.management_profiles(), triple_screen=started.triple_screens(),
                          ladder=tuple(TIMEFRAMES), depth=ANALYSIS_DEPTH)


def _contour_trading(state_dir, sandbox, live=None):
    """Позиции, сделки и итоги эмуляции, песочницы и контуров вида «счёт» по журналам контуров
    (add-contour-trades-api, add-finam-contour); ``live`` — базовый путь → надзиратель."""
    from src.bot import control_views as views
    from src.bot.trades_view import ContourTrades
    from src.broker_contour.store import BROKER_DATABASE_FILE
    from src.config import DATABASE_FILE, INITIAL_DEPOSIT

    catalog = _binding_cards(everything=True)   # имена стратегий — и у сделок архивных привязок
    emulation = contour_dir(state_dir, MODE_EMULATION) / DATABASE_FILE
    return {
        views.EMULATION: ContourTrades(base=views.EMULATION, journal=lambda: emulation, catalog=catalog,
                                       initial_deposit=INITIAL_DEPOSIT),
        views.SANDBOX: ContourTrades(base=views.SANDBOX, journal=lambda: sandbox.directory / DATABASE_FILE,
                                     catalog=catalog, broker_db=lambda: sandbox.directory / BROKER_DATABASE_FILE),
        **{base: ContourTrades(base=base, journal=lambda supervisor=supervisor: supervisor.directory / DATABASE_FILE,
                               catalog=catalog,
                               broker_db=lambda supervisor=supervisor: supervisor.directory / BROKER_DATABASE_FILE,
                               account_fees=_has_account_fees(supervisor.contour_id))
           for base, supervisor in (live or {}).items()},
    }


def _has_account_fees(contour_id: str) -> bool:
    """Расходы счёта без сделки в итогах контура — по описанию (add-finam-compare)."""
    from src.broker_contour.contours import live_contour

    spec = live_contour(contour_id)
    return spec is not None and spec.account_fees


def _catalog_view(state_dir, core_state, trading: dict, divergence, core=None, history=None):
    """Справочник для API (add-binding-catalog-store): таблицы справочника, состав и журналы сделок контуров;
    с текущим снимком робота — и команды правки (add-binding-catalog-edit); ``history`` — прогоны истории для
    статистики по ступеням (add-binding-stats-api)."""
    from src.assembly.core_state import members_in
    from src.bot.catalog_commands import CatalogCommands
    from src.bot.catalog_view import CatalogView
    from src.broker_contour import ACCOUNT
    from src.broker_contour.contours import LIVE_CONTOURS
    from src.catalog.store import CatalogStore
    from src.config import TIMEFRAME, TIMEFRAMES

    def members(contour: str) -> tuple:
        desired = core_state.desired(contour)
        return () if desired is None else desired.members

    contours = {base.rsplit("/", 1)[-1]: resource for base, resource in trading.items()}
    store = CatalogStore(state_dir / CORE_DATABASE_FILE)
    view = CatalogView(store=store, trading=contours, members=members, divergence=divergence,
                       timeframes=tuple(TIMEFRAMES),
                       titles={spec.contour_id: spec.name for spec in LIVE_CONTOURS},
                       confirm={spec.contour_id: spec.name for spec in LIVE_CONTOURS if spec.kind == ACCOUNT},
                       history=history)
    if _LIVE is not None:
        from src.clusters.activation import store_activation
        from src.clusters.bars_store import FILE_NAME as CLUSTER_BARS_FILE
        from src.config import CLUSTER_BARS_SETTINGS

        CatalogCommands(store=store, live=_LIVE, view=view, timeframes=tuple(TIMEFRAMES), default_timeframe=TIMEFRAME, members_in=members_in,
                        check_instrument=None if core is None else _instrument_checker(core),
                        notices=_restart_notices(getattr(core, "catalog", None) or _catalog()),
                        activation=store_activation(state_dir / CLUSTER_BARS_FILE, CLUSTER_BARS_SETTINGS))
    return view


def _restart_notices(started: BindingCatalog):
    """Что заработает в полную силу после перезапуска робота (add-binding-catalog-edit, design.md решение 9):
    ядро строит ТФ полос и кластерный приёмник по снимку своего старта."""
    from src.assembly.services import _timeframes

    timeframes, clusters = set(_timeframes(started)), started.clusters_enabled

    def notices(assignment) -> list[str]:
        result = []
        if assignment.timeframe not in timeframes:
            result.append(f"ТФ {assignment.timeframe} ядро начнёт собирать после перезапуска робота: до этого "
                          "привязка ждёт данных.")
        if assignment.clusters != "off" and not clusters:
            result.append("Кластеры собираются ядром только если они нужны привязкам на старте: режим "
                          f"{assignment.clusters} заработает после перезапуска робота.")
        return result

    return notices


def _instrument_checker(core):
    """Проверка нового инструмента справочника у брокера клиентом ядра (add-binding-catalog-edit): акция —
    тикер существует и торгуется, фьючерс — у семейства есть действующий контракт. Без текста запроса и секретов."""
    from src.bot.catalog_commands import CoreNotReady, InstrumentRejected

    def check(kind: str, key: str) -> dict:
        from src.api.instruments import find_working_instrument_with_name
        from src.assembly.contracts import BatchClient
        from src.bot.launch import _entry_family
        from src.instruments.selector import active_futures_with_expiry

        if core.client_provider is None or not getattr(core.starter, "ready", True):
            raise CoreNotReady("Ядро не готово: проверить инструмент у брокера нельзя; состояние — GET /api/v1/core.")
        try:
            with core.client_provider.client_context() as raw_client:
                budget = core.request_budget
                client = BatchClient(raw_client if budget is None else budget.wrap_client(raw_client,
                                                                                          lane="interactive"))
                if kind == "share":
                    try:
                        _, short = find_working_instrument_with_name(client, key, "share")
                    except ValueError:
                        raise InstrumentRejected(f"Брокер не подтвердил акцию {key}: нет такого тикера или "
                                                 "по ней не идут свечи.") from None
                    return {"name": short or key}
                from datetime import datetime, timezone

                now = datetime.now(timezone.utc).replace(tzinfo=None)
                contracts = sorted((entry for entry in active_futures_with_expiry(client, now)
                                    if _entry_family(entry) == key), key=lambda entry: entry[4])
        except (InstrumentRejected, CoreNotReady):
            raise
        except Exception as exc:  # noqa: BLE001 — сеть и прочие сбои: только тип, без текста запроса
            log.warning("Проверка инструмента %s/%s у брокера не выполнена: %s", kind, key, type(exc).__name__)
            raise InstrumentRejected(f"Проверка у брокера не выполнена ({type(exc).__name__}).") from None
        if not contracts:
            raise InstrumentRejected(f"У семейства {key} нет действующих контрактов у брокера.")
        nearest = contracts[0]
        return {"name": key, "contract": nearest[3], "days_to_expiry": int((nearest[4] - now).total_seconds() // 86400)}

    return check


def _contour_comparison(trading: dict, core_state):
    """Песочница против эмуляции по журналам контуров (add-account-vs-emulation-report)."""
    from src.bot import control_views as views
    from src.bot.comparison_view import ContourComparison
    from src.broker_contour import SANDBOX

    def members() -> set[str]:
        desired = core_state.desired(SANDBOX)
        return set() if desired is None else {member.key for member in desired.members if member.active}

    return ContourComparison(emulation=trading[views.EMULATION], sandbox=trading[views.SANDBOX], members=members,
                             catalog=_binding_cards())


def _binding_resolver(core):
    """Инструмент привязки по правилам запуска эмуляции (add-tinvest-orders): акция — по тикеру, фьючерс —
    ближайший контракт семейства с запасом до экспирации; карточка контракта — как у эмуляции.

    Пакет привязок — один клиент, один каталог фьючерсов и маржа по разу на контракт
    (fix-sandbox-restart-safety): по одной привязке 19 штук давали 76 запросов и упирались в квоту брокера."""

    def resolve_one(card: dict, client, provider):
        from src.assembly.contracts import _load_contracts_metadata, contracts_payload, instrument_payload
        from src.bot.launch import ALL, resolve_emulation
        from src.instruments import normalize_instrument
        from src.instruments.model import instrument_key

        assignments = {card["instrument"]: [card["id"]]}
        share = card.get("instrument_type") == "share"
        # «Все с привязками» из одной привязки: у фьючерса — ближайший контракт её семейства.
        resolution = resolve_emulation([ALL], client, share_strategies=assignments if share else {},
                                       future_strategies={} if share else assignments,
                                       block_days=CONTRACT_EXPIRY_BLOCK_DAYS)
        if not resolution.instruments:
            reasons = [item.reason for item in resolution.rejections]
            return reasons[0] if reasons else "Инструмент привязки не определён."
        instrument = normalize_instrument(resolution.instruments[0])
        contracts = _load_contracts_metadata([instrument], client_provider=provider)
        own = {address: meta for address, meta in contracts.items()
               if address in (instrument_key(instrument), instrument.ticker)}
        return instrument_payload(instrument), contracts_payload(own) if own else None

    def resolve(cards):
        from contextlib import nullcontext
        from types import SimpleNamespace

        from src.assembly.contracts import BatchClient

        results = []
        with core.client_provider.client_context() as raw_client:
            budget = core.request_budget
            client = BatchClient(raw_client if budget is None else budget.wrap_client(raw_client, lane="interactive"))
            provider = SimpleNamespace(client_context=lambda: nullcontext(client))
            for card in cards:
                try:
                    results.append(resolve_one(card, client, provider))
                except Exception as exc:  # noqa: BLE001 — отказ одной привязки, не всего пакета
                    results.append(f"Инструмент привязки не определён: {type(exc).__name__}.")
        return results

    return resolve


def _catalog_resolver(core):
    """Инструменты справочника для состава эмуляции (add-binding-catalog-emulation, design.md решение 2): по правилам
    запуска «все с привязками» — акция по тикеру, фьючерс — ближайший контракт семейства с запасом до экспирации;
    один клиент на пакет, полоса интерактивных запросов, карточки контрактов ядра."""

    def resolve(refs):
        from src.assembly.contracts import _load_contracts_metadata
        from src.assembly.core import _member, _normalized
        from src.assembly.emulation_catalog import CatalogIndex, Resolved
        from src.bot.launch import ALL
        from src.instruments.futures import family_key

        catalog = _catalog()
        index = CatalogIndex(catalog)
        share = {key: catalog.share[key] for kind, key in refs if kind == "share" and catalog.share.get(key)}
        future = {key: catalog.future[key] for kind, key in refs if kind == "future" and catalog.future.get(key)}
        budget = core.request_budget
        with core.client_provider.client_context() as raw_client:
            client = raw_client if budget is None else budget.wrap_client(raw_client, lane="interactive")
            resolution = resolve_emulation([ALL], client, share_strategies=share, future_strategies=future,
                                           block_days=CONTRACT_EXPIRY_BLOCK_DAYS)
        instruments = [_normalized(item) for item in resolution.instruments]
        contracts = _load_contracts_metadata(instruments, client_provider=core.client_provider,
                                             request_budget=budget) if instruments else {}
        chosen = [item.payload() for item in resolution.chosen]
        results = {}
        for instrument in instruments:
            member = _member(instrument, contracts, chosen)
            ref = index.of_instrument(member.instrument)
            target = next((item for item in refs if ref is not None and item[0] == ref[0]
                           and item[1].upper() == ref[1].upper()), None)
            if target is not None:
                results[target] = Resolved(instrument, member)
        for rejection in resolution.rejections:
            token = rejection.token.upper()
            for kind, key in refs:
                same = key.upper() == token
                if kind == "future" and not same:
                    try:
                        same = family_key(key) == family_key(token)
                    except ValueError:
                        same = False
                if same and (kind, key) not in results:
                    results[(kind, key)] = rejection.reason
        return results

    return resolve


def _emulation_composer(core, core_state):
    """Сверщик состава эмуляции со справочником робота (add-binding-catalog-emulation)."""
    from src.assembly.emulation_catalog import EmulationComposer

    return EmulationComposer(core_state=core_state, catalog=_catalog, resolve=_catalog_resolver(core),
                             block_days=CONTRACT_EXPIRY_BLOCK_DAYS)


def _sandbox_control(supervisor, core_state, resolve_binding=None):
    from src.bot.sandbox_control import SandboxControl

    def emulation_members():
        desired = core_state.desired(MODE_EMULATION)
        return () if desired is None else desired.members

    return SandboxControl(kind=supervisor.contour_id, core_state=core_state, supervisor=supervisor,
                          catalog=_binding_cards(),
                          emulation_members=emulation_members, log_file=LOGGING_FILE,
                          resolve_binding=resolve_binding)


def _wait_for_ctrl_c() -> None:
    """Ядро не стартует без токена брокера: робот держит API и историю до Ctrl+C."""
    import time

    while True:
        time.sleep(1)


def _contour_busy(state_dir) -> int | None:
    """pid процесса, который держит папку эмуляции и не подтверждает себя контуром; иначе ``None``."""
    plan = contour_recovery.plan_recovery(
        contour_dir(state_dir, MODE_EMULATION), version=__version__, desired=None, explicit=True, autostart=False,
        timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS)
    return plan.pid if plan.action == contour_recovery.BLOCKED else None


def _serve_emulation(state_dir, core, core_state, control, client_provider) -> int:
    """Ядро готово: судьба контура эмуляции (подхват, автоподъём) или ожидание команды, затем надзор.

    Состав эмуляции ведёт сверщик справочника (add-binding-catalog-emulation): запуск — активные привязки без
    исключений, на ходу — сверка в надзоре, команды состава — исключения и возврат."""
    budget = None if core.early is None else core.early.request_budget
    composer = _emulation_composer(core, core_state)
    control.composer = composer
    recovery = _recover_contour(state_dir, core_state, control)
    if recovery.action in (contour_recovery.ADOPT, contour_recovery.AUTOSTART):
        instruments = recovery.instruments()
    else:
        recovery = None
        instruments = [normalize_instrument(item)
                       for item in _await_command(control, core.export_server, client_provider, budget, None,
                                                  composer=composer)]
    core.ensure_market_data()

    def next_launch():
        """После выхода контура — следующая команда API (повторный запуск)."""
        chosen = _await_command(control, core.export_server, client_provider,
                                None if core.early is None else core.early.request_budget, None, composer=composer)
        snapshot = control.snapshot()
        return [normalize_instrument(item) for item in chosen], SOURCE_API, snapshot.get("command") or ""

    def resolve_tokens(tokens):
        """Токены команды состава — по правилам запуска, в главном потоке ядра (add-contour-membership)."""
        request = LaunchRequest(MODE_EMULATION, SOURCE_API, parse_instrument_tokens(tokens))
        return _resolve_request(request, client_provider,
                                None if core.early is None else core.early.request_budget, None, history=False)

    try:
        return core.run_contour(instruments, kind=MODE_EMULATION, control=control, core_state=core_state,
                                source=SOURCE_API, command=control.snapshot().get("command") or "",
                                next_launch=next_launch, resolve=resolve_tokens, recovery=recovery,
                                composer=composer)
    except JournalMigrationError as exc:
        print(str(exc))
        return 2


def _run_history(start, end, pause, request: LaunchRequest | None = None, *, state_dir, provider,
                 market_data_sync: MarketDataSync | None = None, progress=None, instruments=None):
    """Прогон с повтором, если проверка сдвинула начало на первую доступную свечу.

    Сдвиг меняет часы, поэтому прогон собирается заново в той же папке: файлы
    журнала прошлой попытки удаляются, запуск, статус и логи остаются (add-history-contour).
    Уже выбранные инструменты передаются в повтор. Повтор ровно один и идёт
    на том же снимке эмулятора — сверку импорта сделал робот до старта.
    """
    for _ in range(2):
        clock = HistoricalClock(start, end, smallest_period(_timeframes(_catalog())), pause)
        session = build_run_session(MODE_HISTORY, clock)
        if progress is not None:
            progress.attach(clock, session)
        code, shifted, instruments = _launch(
            state_dir=state_dir,
            client_provider=provider,
            clock=clock,
            session=session,
            channel_names=[],
            history=True,
            instruments=instruments,
            market_data_sync=market_data_sync,
            launch=request,
            progress=progress,
        )
        if shifted is None:
            return code
        clear_attempt(state_dir, LOGGING_FILE)
        start = shifted
    return code


def _warmup_bars() -> int:
    """Сколько баров прогрева требуют активные стратегии — проверка границ."""
    from src.strategies.registry import get_strategy

    needed = 1
    for assignments in _catalog().strategies:
        for group in assignments.values():
            for assignment in group:
                config = _strategy_map().get(assignment.strategy)
                if config is None:
                    continue
                try:
                    needed = max(
                        needed, get_strategy(assignment.strategy, config).required_history()
                    )
                except Exception as exc:  # noqa: BLE001 — стратегию проверит бот при старте
                    log.debug("Прогрев для %s не посчитан: %s", assignment.strategy, exc)
    return needed


def _source_ping(client_provider):
    """Проверка живости источника: у эмулятора есть ``/health``, у T-API нет."""
    client_context = getattr(client_provider, "client_context", None)
    if client_context is None:
        return None

    def ping() -> None:
        with client_context() as client:
            probe = getattr(client, "ping", None)
            if probe is not None:
                probe()

    return ping


def _source_coverage(client_provider):
    """Счётная проверка покрытия на источнике: у эмулятора есть ``/coverage``."""
    client_context = getattr(client_provider, "client_context", None)
    if client_context is None:
        return None

    def coverage(*, instrument_id, timeframe, start_date, end_date):
        with client_context() as client:
            probe = getattr(client, "coverage", None)
            if probe is None:
                raise EmulatorError("UNSUPPORTED", "источник не умеет проверять покрытие")
            return probe(instrument_id=instrument_id, timeframe=timeframe,
                         from_=start_date, to=end_date)

    return coverage


def _historical_calendar_expectation(market_calendar):
    """Загружает календарь снимка только во время предпроверки границы."""
    from src.market_calendar.rules import candle_rule

    def expectation(pair, now):
        if not pair.instrument_id:
            return None
        timeout = MARKET_DATA_SETTINGS.candle_publication_timeout_by_tf.get(
            pair.timeframe, MARKET_DATA_SETTINGS.candle_publication_timeout_secs,
        )
        result = market_calendar.expectation(
            pair.instrument_id, candle_rule(pair.timeframe), to_naive(now).to_pydatetime(),
            timedelta(seconds=timeout),
        )
        if result.phase.value == "unknown":
            # В отличие от live-тиков preflight допускает один запрос к
            # эмулятору, чтобы проверить границу того же snapshot.
            market_calendar.service(to_naive(now).to_pydatetime())
            result = market_calendar.expectation(
                pair.instrument_id, candle_rule(pair.timeframe), to_naive(now).to_pydatetime(),
                timedelta(seconds=timeout),
            )
        return result

    return expectation


def _log_settings(history: bool, clock) -> dict:
    """Порог и ротация лога: у исторического прогона своя секция [historical.logging]."""
    if not history:
        return {"level": LOGGING_LEVEL, "max_bytes": LOGGING_MAX_BYTES, "backup_count": LOGGING_BACKUP_COUNT}
    window = HISTORICAL_LOGGING["debug_from"], HISTORICAL_LOGGING["debug_to"]
    return {
        "level": HISTORICAL_LOGGING["level"],
        "max_bytes": HISTORICAL_LOGGING["max_bytes"],
        "backup_count": HISTORICAL_LOGGING["backup_count"],
        "clock": None if clock is None else clock.now,  # HistoricalClock: naive UTC
        "debug_window": None if window[0] is None else window,
    }


def _launch(
    *,
    state_dir,
    client_provider,
    clock,
    session,
    channel_names,
    history: bool = True,
    instruments=None,
    market_data_sync: MarketDataSync | None = None,
    launch: LaunchRequest | None = None,
    progress=None,
) -> tuple[int, object, list]:
    """Сборка исторического прогона: историческая служба данных, затем торговый контур поверх неё.

    Контур (``TradingContour``) тот же, что у эмуляции, поэтому исторический
    прогон идёт по тому же конвейеру. Эмуляцию с add-history-contour собирает
    ``_run_robot``; ``history`` остаётся для совместимости вызовов.

    Возвращает код завершения, сдвиг начала и выбранные инструменты: если
    проверка перенесла начало на первую доступную свечу, собранные часы уже не
    годятся, а прогонять диапазон должен вызывающий — он же передаст сюда
    ``instruments``, чтобы не разрешать их повторно. ``progress`` —
    ``HistoryProgress`` процесса прогона: фазы, отказы и причина для API.
    """
    state_dir.mkdir(parents=True, exist_ok=True)
    setup_logging(
        service_uid=LOGGING_SERVICE_UID,
        log_file=str(state_dir / LOGGING_FILE),
        secrets=_SECRETS,
        **_log_settings(True, clock),
    )
    log.info("Робот v%s запущен", __version__)
    if instruments is None:
        instruments = _history_instruments(launch, client_provider, clock, progress)
        if instruments is None:
            return 2, None, None
    if not isinstance(instruments, HistorySelection):
        instruments = [item if isinstance(item, Instrument) else normalize_instrument(item) for item in instruments]

    check = _history_check(instruments, session=session, clock=clock, client_provider=client_provider,
                           state_dir=state_dir)
    selection, instruments, market_calendar, report = (check.selection, check.instruments, check.market_calendar,
                                                       check.report)
    if check.refusal is not None:
        return _refused(check.refusal, progress), None, selection or instruments
    if selection is not None:
        session.contract_selection = selection
    provider = client_provider
    if report.start != session.start:
        print(report.message())
        return 3, report.start, selection or instruments
    if report.notes:
        print(report.message())
    session.set_boundary_checks(report.boundaries)
    # Сводка кластерных баров — в отчёт прогона (add-cluster-bars-feed).
    session.cluster_bars = getattr(report, "cluster_bars", None)
    if selection is None:
        _preload_history_schedule(market_calendar, selection, instruments, session)

    services = HistoricalMarketServices(state_dir, clock, provider, market_calendar, report.boundaries,
                                        catalog=_catalog())
    contour = TradingContour(ContourSettings(
        kind=MODE_HISTORY, state_dir=state_dir, channel_names=channel_names,
        clock=clock, session=session, client_provider=provider, instruments=instruments,
        catalog=_catalog(), market_data_sync=market_data_sync,
    ), services)
    try:
        contour.build()
        if progress is not None:
            progress.phase("running")
        contour.run(services.serve(contour.demand()))
    finally:
        if progress is not None:
            progress.phase("finishing")
        services.close()
        contour.finish()
        contour.close()
    return 0, None, selection or instruments


@dataclass
class _HistoryCheck:
    """Итог общей проверки прогона: выбор, календарь, отчёт предпроверки или причина отказа."""

    selection: HistorySelection | None
    instruments: object
    market_calendar: object = None
    report: object = None
    refusal: str | None = None


def _history_check(instruments, *, session, clock, client_provider, state_dir=None, notices=None) -> _HistoryCheck:
    """Цепочка контрактов, расписание участков и предпроверка данных (add-history-preflight-api).

    Одна функция для процесса прогона (``_launch``) и проверки
    ``POST /api/v1/history/preflight``: так проверка без очереди даёт тот же
    вердикт, что прогон на тех же данных. ``state_dir`` — папка прогона, куда
    сохраняется выбор цепочки; у проверки её нет, и файлы не пишутся.
    ``notices`` — список для заметок о расписании вместо консоли.
    """
    from src.market_calendar.service import EmulatorScheduleSource, MarketCalendar, SnapshotScheduleStore

    selection = instruments if isinstance(instruments, HistorySelection) else None
    if selection is not None:
        try:
            selection = selection.planned(session.start, session.end, HISTORICAL_ROLLOVER, CONTRACT_EXPIRY_BLOCK_DAYS)
        except ValueError as exc:
            return _HistoryCheck(selection, instruments, refusal=f"Прогон невозможен — контрактная цепочка: {exc}")
        instruments = selection.instruments

    snapshot_store = SnapshotScheduleStore()
    market_calendar = MarketCalendar(
        snapshot_store,
        EmulatorScheduleSource(snapshot_store, client_provider),
        schedule_max_age_secs=MARKET_DATA_SETTINGS.schedule_max_age_secs,
        allow_reconstructed=HISTORICAL_SCHEDULE["use_reconstructed"],
    )
    calendar_expectation = _historical_calendar_expectation(market_calendar)
    if selection is not None:
        # Рубежи экспирации уточняются по расписанию цепочки до сохранения и предпроверки.
        _preload_history_schedule(market_calendar, selection, instruments, session, notices=notices)
        try:
            selection = selection.planned(session.start, session.end, HISTORICAL_ROLLOVER, CONTRACT_EXPIRY_BLOCK_DAYS,
                                          cutoff_for=_history_expiry_cutoff(market_calendar))
        except ValueError as exc:
            return _HistoryCheck(selection, instruments, market_calendar,
                                 refusal=f"Прогон невозможен — контрактная цепочка: {exc}")
        instruments = selection.instruments
        if state_dir is not None:
            selection.save(state_dir)

    if selection is not None and selection.families:
        report = run_chain_preflight(selection,
            requirements=family_warmup(_catalog()), start=session.start, end=session.end,
            load_candles=load_candles, client_provider=client_provider, clock=clock,
            ping=_source_ping(client_provider),
            coverage=_source_coverage(client_provider),
            fixed_pairs=active_pairs(selection.fixed, *_catalog().strategies),
            fixed_warmup=_warmup_bars(), calendar_expectation=calendar_expectation)
    else:
        report = run_preflight(
            active_pairs(instruments, *_catalog().strategies),
            start=session.start,
            end=session.end,
            warmup_bars=_warmup_bars(),
            load_candles=load_candles,
            client_provider=client_provider,
            clock=clock,
            ping=_source_ping(client_provider),
            coverage=_source_coverage(client_provider),
            calendar_expectation=calendar_expectation,
        )
    report = _with_cluster_bars(report, instruments, selection, session, client_provider)
    return _HistoryCheck(selection, instruments, market_calendar, report,
                         None if report.ok else report.message())


def _with_cluster_bars(report, instruments, selection, session, client_provider):
    """Покрытие кластерных баров у пар, которым они нужны (add-cluster-bars-feed): проблемы, заметки, сводка."""
    from dataclasses import replace as _replace

    from src.config import CLUSTER_BARS_SETTINGS
    from src.history.cluster_bars_check import check_cluster_bars, cluster_bar_targets

    start = report.start or session.start

    def uid_for(instrument):
        # Акции истории — карточки справочника без UID: адрес у эмулятора по тикеру, как у загрузки свечей (КБ9).
        # Рабочий инструмент ищется по свечам до конца периода прогона, а не до системного «сейчас».
        try:
            return resolve_instrument_id(ticker=instrument.ticker, instrument_type=instrument.instrument_type,
                                         client_provider=client_provider,
                                         clock=lambda: to_naive(session.end).to_pydatetime())
        except Exception as exc:  # noqa: BLE001 — без UID проверка покажет проблему «нет UID»
            log.warning("UID %s для проверки кластерных баров не найден (%s)", instrument.ticker, type(exc).__name__)
            return None

    targets = cluster_bar_targets(instruments, *_catalog().strategies, start=start, end=session.end,
                                  selection=selection, uid_for=uid_for)
    if not targets:
        return report
    client_context = getattr(client_provider, "client_context", None)

    def coverage(*, instrument_id, timeframe, classifier_version, start, end):
        if client_context is None:
            raise EmulatorError("UNSUPPORTED", "источник не отдаёт кластерные бары")
        with client_context() as client:
            probe = getattr(client, "cluster_bars_coverage", None)
            if probe is None:
                raise EmulatorError("UNSUPPORTED", "источник не отдаёт кластерные бары")
            return probe(instrument_id=instrument_id, timeframe=timeframe, classifier_version=classifier_version,
                         from_=start, to=end)

    problems, notes, summary = check_cluster_bars(
        targets, coverage, classifier_version=CLUSTER_BARS_SETTINGS.classifier_version,
        snapshot_generation=getattr(client_provider, "snapshot_generation", None))
    return _replace(report, problems=tuple(report.problems) + problems, notes=tuple(report.notes) + notes,
                    cluster_bars=summary)


def _history_preflight(request, provider, catalog: BindingCatalog | None = None) -> PreflightOutcome:
    """Проверка прогона; ``catalog`` — снимок с черновиками (add-binding-catalog-edit) только для этого вызова."""
    if catalog is None:
        return _history_preflight_now(request, provider)
    token = _CATALOG_SCOPE.set(catalog)
    try:
        return _history_preflight_now(request, provider)
    finally:
        _CATALOG_SCOPE.reset(token)


def _history_preflight_now(request, provider) -> PreflightOutcome:
    """Проверка прогона для ``POST /api/v1/history/preflight`` (add-history-preflight-api).

    Те же шаги, что у процесса прогона до первого тика: разрешение инструментов
    у эмулятора на начало диапазона, ``_history_check`` и один повтор, если
    предпроверка сдвинула начало (как ``_run_history``). Ничего не печатает в
    консоль робота и не пишет файлов. Недоступный эмулятор — ``EmulatorError``:
    очередь отвечает ``503``.
    """
    with provider.client_context() as client:
        client.ping()
    start, end, pause = request.start, request.end, request.pause or 0.0
    clock = HistoricalClock(start, end, smallest_period(_timeframes(_catalog())), pause)
    resolution = _resolve_request(request, provider, None, clock.now(), history=True)
    if not resolution.ok:
        return PreflightOutcome(start, end, rejections=tuple(
            resolution.rejections or [Rejection("*", "Не выбрано ни одного инструмента.")]))
    instruments = resolution.instruments
    if not isinstance(instruments, HistorySelection):
        instruments = [item if isinstance(item, Instrument) else normalize_instrument(item) for item in instruments]
    bindings = selection_bindings(instruments, *_catalog().strategies)
    notices: list[str] = []
    shift_notes: tuple = ()
    for attempt in range(2):
        clock = HistoricalClock(start, end, smallest_period(_timeframes(_catalog())), pause)
        session = build_run_session(MODE_HISTORY, clock)
        check = _history_check(instruments, session=session, clock=clock, client_provider=provider,
                               notices=notices)
        report = check.report
        if check.refusal is not None:
            return PreflightOutcome(session.start, session.end, report=report, refusal=check.refusal,
                                    bindings=bindings, notes=shift_notes + tuple(notices))
        if report.start == session.start:
            return PreflightOutcome(session.start, session.end, report=report, bindings=bindings,
                                    notes=shift_notes + tuple(notices))
        if attempt:
            # Процесс прогона здесь выходит с кодом 3: начало сдвинулось повторно.
            return PreflightOutcome(session.start, session.end, report=report, bindings=bindings,
                                    notes=shift_notes + tuple(notices), exit_code=3)
        shift_notes = tuple(note for note in report.notes if note.startswith("начало диапазона сдвинуто"))
        start, notices = report.start, []
        instruments = check.selection or check.instruments
    raise AssertionError("недостижимо")


def _refused(message: str, progress) -> int:
    """Прогон отклонён до первого тика: причина в консоль прогона и в ``status.json``."""
    print(message)
    if progress is not None:
        progress.fail(refusal_reason(message))
    return 2


def _history_instruments(launch, client_provider, clock, progress):
    """Инструменты прогона из токенов команды: семейства — цепочкой, акции и контракты — фиксированно."""
    if launch is None or launch.instruments is None:
        _refused("Инструменты прогона не заданы.", progress)
        return None
    resolution = _resolve_request(launch, client_provider, None, clock.now(), history=True)
    _print_resolution(resolution)
    if not resolution.ok:
        print("Прогон не запущен: инструменты отклонены.")
        if progress is not None:
            progress.reject(resolution.rejections or [Rejection("*", "Не выбрано ни одного инструмента.")])
        return None
    return resolution.instruments


def _recover_contour(state_dir, core_state, control):
    """Судьба контура эмуляции, когда ядро готово: подхват, замена другой версии, автоподъём (add-contour-recovery).

    Явного запуска при старте нет (add-history-contour): робот всегда стартует в ожидании команды.
    """
    from src.assembly.process import STOP_TIMEOUT_SECS, terminate_pid, wait_exit

    directory = contour_dir(state_dir, MODE_EMULATION)

    def plan():
        return contour_recovery.plan_recovery(
            directory, version=__version__, desired=core_state.desired(MODE_EMULATION), explicit=False,
            autostart=CONTOURS_AUTOSTART, timeout=CONTOURS_HEARTBEAT_TIMEOUT_SECS)

    result = plan()
    if result.action == contour_recovery.REPLACE:
        if result.status.get("version") != __version__:
            _say(f"Контур другой версии ({result.status.get('version')}, pid {result.pid}) завершается: "
                 f"робот {__version__} поднимет контур своей версии")
        else:
            _say(f"Контур (pid {result.pid}) ещё завершается — робот ждёт его выхода")
        # Контур увидит пульс чужой версии и выйдет после тика; иначе — принудительно.
        if not wait_exit(result.pid, STOP_TIMEOUT_SECS + CONTOURS_HEARTBEAT_SECS):
            log.error("Контур pid %s не вышел за %.0f с — завершается принудительно", result.pid, STOP_TIMEOUT_SECS)
            terminate_pid(result.pid)
            wait_exit(result.pid, 5)
        result = plan()
        if result.action in (contour_recovery.ADOPT, contour_recovery.REPLACE):
            result = contour_recovery.RecoveryPlan(contour_recovery.BLOCKED, result.pid, result.status)
    desired = core_state.desired(MODE_EMULATION)
    if result.action == contour_recovery.BLOCKED:
        message = (f"Папка контура {directory} занята процессом pid {result.pid}, который не подтверждает себя "
                   f"как контур робота. Завершите этот процесс; если такого процесса робота нет — удалите "
                   f"{directory / 'robot.pid'}. Эмуляция не запускается, пока папка занята; API и история работают.")
        print(message)
        log.error("%s", message)
    elif result.action == contour_recovery.ADOPT:
        _say(f"Контур эмуляции подхвачен: pid {result.pid}, поколение {desired.generation if desired else '—'}")
        control.mark_recovered(contour_recovery.RECOVERY_ADOPTED, desired)
    elif result.action == contour_recovery.AUTOSTART:
        names = ", ".join(member.name for member in result.members)
        _say(f"Контур эмуляции поднимается без команды: {names}, поколение {desired.generation}")
        control.mark_recovered(contour_recovery.RECOVERY_AUTOSTART, desired)
    return result



def _resolve_request(request, client_provider, budget, market_now, history):
    context = client_provider.client_context() if client_provider is not None else client_context()
    with context as raw_client:
        client = raw_client if budget is None else budget.wrap_client(raw_client, lane="interactive")
        if history:
            return resolve_history(request.instruments, client, share_strategies=_catalog().share,
                                   future_strategies=_catalog().future, market_now=market_now)
        return resolve_emulation(request.instruments, client, share_strategies=_catalog().share,
                                 future_strategies=_catalog().future, block_days=CONTRACT_EXPIRY_BLOCK_DAYS,
                                 market_now=market_now)


def _catalog_launch(request, client_provider, budget, market_now, composer):
    """Запуск эмуляции по справочнику: «все с привязками» без исключений; отказы — неразрешённые инструменты."""
    from src.assembly.emulation_catalog import CatalogIndex, filtered_strategies
    from src.bot.launch import ALL, Resolution

    catalog = _catalog()
    share, future = filtered_strategies(catalog, composer.exclusions())
    if not share and not future:
        return Resolution(instruments=[], rejections=[Rejection(
            "*", "В справочнике нет активных привязок вне исключений эмуляции.")])
    context = client_provider.client_context() if client_provider is not None else client_context()
    with context as raw_client:
        client = raw_client if budget is None else budget.wrap_client(raw_client, lane="interactive")
        resolution = resolve_emulation([ALL], client, share_strategies=share, future_strategies=future,
                                       block_days=CONTRACT_EXPIRY_BLOCK_DAYS, market_now=market_now)
    if not resolution.chosen:
        return resolution
    index = CatalogIndex(catalog)
    refused = {}
    for rejection in resolution.rejections:
        ref = index.of_name(rejection.token)
        if ref is not None:
            refused[ref] = rejection.reason
    composer.note_unresolved(refused)
    for item in resolution.rejections:
        log.warning("Инструмент справочника %s не определён: %s", item.token, item.reason)
    return Resolution(instruments=resolution.instruments, chosen=resolution.chosen, rejections=[])


def _print_resolution(resolution) -> None:
    for item in resolution.chosen:
        print(f"  ✓ {describe_choice(item)}")
    for item in resolution.rejections:
        print(f"  ✗ {item.token}: {item.reason}")


def _announce(launch, chosen, control, source, pending=None, instruments=None) -> bool:
    """Запуск принят: целевое «работает» записывается сразу; ``False`` — ревизия из If-Match устарела."""
    command = equivalent_command(launch, chosen)
    if control is not None and not control.mark_launched(source, chosen, command, pending, instruments=instruments):
        return False
    print(f"Повторить запуск: PUT /api/v1/emulation/target {command}")
    log.info("Повторить запуск: PUT /api/v1/emulation/target %s", command)
    return True


def _await_command(control, export_server, client_provider, budget, market_now, composer=None):
    """Главный поток ждёт команду API на месте выбора инструментов в консоли.

    Со сверщиком (add-binding-catalog-emulation) состав запуска — активные привязки справочника без исключений;
    неразрешённые инструменты запуск не роняют, если разрешился хотя бы один."""
    control.accept_commands()
    host, port = export_server.address
    _say(f"Робот ждёт команду запуска: PUT http://{host}:{port}/api/v1/emulation/target")
    while True:
        pending = control.next_command()
        try:
            if composer is not None:
                resolution = _catalog_launch(pending.request, client_provider, budget, market_now, composer)
            else:
                resolution = _resolve_request(pending.request, client_provider, budget, market_now, history=False)
        except Exception as exc:  # сбой разрешения не должен оставлять API без ответа
            log.warning("Команда запуска не разрешена: %s", type(exc).__name__)
            control.reject(pending, [Rejection("*", f"Внутренняя ошибка разрешения инструментов ({type(exc).__name__}).")])
            continue
        _print_resolution(resolution)
        if not resolution.ok:
            control.reject(pending, resolution.rejections or [Rejection("*", "Не выбрано ни одного инструмента.")])
            print("Команда запуска отклонена, робот ждёт следующую.")
            continue
        if not _announce(pending.request, resolution.chosen, control, SOURCE_API, pending,
                         instruments=resolution.instruments):
            print("Команда запуска отклонена: целевое состояние уже изменилось (If-Match), робот ждёт следующую.")
            continue
        return resolution.instruments


def _history_expiry_cutoff(market_calendar):
    """Эффективный рубеж экспирации контракта цепочки по загруженному расписанию прогона."""
    from src.market_calendar.expiry import expiry_cutoff

    margin = timedelta(minutes=CONTRACT_EXPIRY_CLOSE_BEFORE_END_MIN)

    def cutoff_for(card, calendar_cutoff):
        exchange = market_calendar.exchange_for(card.uid)
        # Восстановленные дни календарь отдаёт, только если прогон их разрешил.
        calendar = None if exchange is None else market_calendar.calendar(
            exchange, calendar_cutoff, include_reconstructed=True)
        return expiry_cutoff(calendar, calendar_cutoff, margin)
    return cutoff_for


def _preload_history_schedule(market_calendar, selection, instruments, session, notices=None) -> None:
    """Расписание прогона до первого тика; пропуски для внутридневных стратегий — предупреждением.

    ``notices`` — список, куда проверка без очереди собирает сообщение вместо консоли.
    """
    from src.history.schedule_notice import preload_history_schedule, report_notice, schedule_ranges

    try:
        ranges = schedule_ranges(selection, instruments, session.start, session.end,
                                 INTRADAY_SETTINGS, *_catalog().strategies)
        notice = preload_history_schedule(market_calendar, ranges, session.start, INTRADAY_SETTINGS)
        if notices is None:
            report_notice(notice)
        elif notice is not None:
            notices.append(notice.text)
    except Exception as exc:  # предзагрузка не должна останавливать прогон
        if getattr(exc, "code", None) == "SNAPSHOT_MISMATCH":
            raise
        log.warning("Предзагрузка расписания прогона не выполнена: %s", type(exc).__name__)


_UTF8_STREAMS_SET = False


def _force_utf8_streams() -> None:
    """Запуск без терминала (pipe, CI) на Windows использует cp1252.

    Замороженный PyInstaller-бинарь не подхватывает PYTHONUTF8 из окружения и
    падает на кириллице при перенаправлении stdout. Локальная консоль не
    трогается: там Python сам выбирает подходящий codepage.
    """
    global _UTF8_STREAMS_SET
    if _UTF8_STREAMS_SET:
        return
    for stream in (sys.stdout, sys.stderr):
        if stream is None or getattr(stream, "isatty", lambda: False)():
            continue
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, OSError, ValueError):
            pass
    _UTF8_STREAMS_SET = True


def _config_smoke() -> None:
    """Проверяет bundled default.toml и стартовый набор справочника без пользовательских файлов и сети."""
    from src.catalog.document import STARTER_FILENAME, document_catalog, read_document
    from src.config import _DEFAULTS, TIMEFRAMES
    from src.config_loader import load_config

    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parent))
    load_config(_DEFAULTS, config_file=root / "missing-robot.toml", bundled_file=root / "default.toml")
    print("Конфигурация по умолчанию загружена.")
    starter = document_catalog(read_document(root / STARTER_FILENAME), timeframes=tuple(TIMEFRAMES),
                               where=STARTER_FILENAME)
    print(f"Стартовый набор справочника загружен: инструментов {len(starter.instruments)}, "
          f"привязок {len(starter.bindings())}, профилей {len(starter.profiles)}.")


def _run_smoke_command(args: list[str]) -> bool:
    """Выполняет неинтерактивные проверки binary и сообщает, была ли команда."""
    if "--version" in args:
        print(__version__)
        return True
    if "--config-smoke" in args:
        _config_smoke()
        return True
    if "--telegram-chart-smoke" in args:
        from src.notifier.telegram_chart import smoke

        smoke()
        return True
    return False


if __name__ == "__main__":
    _force_utf8_streams()
    if _run_smoke_command(sys.argv[1:]):
        pass
    elif any(flag in sys.argv[1:] for flag in ("--telegram-pending", "--telegram-retry", "--telegram-cleanup-files")):
        import argparse
        from src import config
        from src.notifier.telegram_recovery import cleanup, list_pending, retry

        parser = argparse.ArgumentParser(description="Восстановление уведомлений Telegram")
        action = parser.add_mutually_exclusive_group(required=True)
        action.add_argument("--telegram-pending", action="store_true")
        action.add_argument("--telegram-retry", action="store_true")
        action.add_argument("--telegram-cleanup-files", action="store_true")
        # Доставка Telegram — журнал контура эмуляции (add-contour-process).
        parser.add_argument("--state-dir", type=Path, default=contour_dir(runtime_dir(), MODE_EMULATION))
        parser.add_argument("--id", type=int, dest="operation_id")
        parser.add_argument("--trade-id")
        parser.add_argument("--from", dest="day_from")
        parser.add_argument("--to", dest="day_to")
        parser.add_argument("--include-uncertain", action="store_true")
        args = parser.parse_args()
        try:
            if args.telegram_pending:
                code = list_pending(config, args.state_dir, trade_id=args.trade_id, day_from=args.day_from, day_to=args.day_to)
            elif args.telegram_cleanup_files:
                code = cleanup(config, args.state_dir)
            else:
                # Ручной replay не должен пересекаться с работающим роботом.
                acquire_runtime_lock(args.state_dir)
                code = retry(config, args.state_dir, operation_id=args.operation_id, trade_id=args.trade_id,
                             day_from=args.day_from, day_to=args.day_to, include_uncertain=args.include_uncertain)
        except (RuntimeLockError, ValueError) as exc:
            print(str(exc))
            code = 2
        sys.exit(code)
    else:
        sys.exit(main(sys.argv[1:]) or 0)
