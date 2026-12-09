"""Прогоны истории — контуры вида ``history`` (add-history-contour).

Сторона робота — ``HistoryRuns``: очередь не больше ``max_history_runs``
прогонов сразу, сверка импорта эмулятора данных по одной перед каждым
стартом, процесс ``--contour history <имя>`` с выводом в ``console.log``,
журнал прогонов в ``core.sqlite3`` (``history_runs``). Очередь работает своим
потоком и не зависит от готовности ядра: свечи прогону даёт эмулятор данных.

Сторона процесса прогона — ``HistoryProgress``: ``status.json`` (фаза, ход по
рыночному времени, отказы, признак жизни, итог) и остановка после тика по
stdin, Ctrl+C, пульсу робота ``stopped`` или флагу своей строки.
"""

from __future__ import annotations

import json
import shutil
import threading
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Collection

from src.assembly.contour_control import STATUS_FILE, read_status, write_status
from src.assembly.core_state import (
    RUN_CANCELLED, RUN_FAILED, RUN_FINISHED, RUN_INTERRUPTED, RUN_QUEUED, RUN_RUNNING, RUN_STARTING, RUN_STOPPED,
    RUN_STOPPING, parse_time, read_heartbeat, read_history_stop,
)
from src.assembly.process import LAUNCH_FILE, contour_dir, write_launch
from src.logging_setup import get_logger
from src.runtime_lock import LOCK_FILE, _process_alive, _read_pid

log = get_logger(__name__)

HISTORY_KIND = "history"
RUN_PREFIX = "history-"
CONSOLE_LOG = "console.log"
REPORT_JSON = "report.json"
# Исходы сделок последних прогонов в памяти (add-run-binding-stats): журнал завершённого прогона не меняется;
# сводке по стратегии (add-binding-stats-api) нужны главные прогоны всех её привязок.
STATS_CACHE_RUNS = 32
LIST_LIMIT_DEFAULT = 20
LIST_LIMIT_MAX = 200
OPERATOR_STOP = "остановлено оператором"
# Серия прогонов (add-history-series): ``id`` — ``series-ГГГГММДД-ЧЧММСС[-N]``, итог по состояниям прогонов.
SERIES_PREFIX = "series-"
SERIES_STOP = "серия остановлена"
SERIES_ACTIVE, SERIES_FINISHED, SERIES_PARTIAL, SERIES_FAILED = "active", "finished", "partial", "failed"
# Фазы процесса прогона в status.json.
PHASE_CHECKING, PHASE_RUNNING, PHASE_FINISHING = "checking", "running", "finishing"
# Что остаётся в папке прогона при повторе после сдвига начала.
_KEEP = (LAUNCH_FILE, STATUS_FILE, STATUS_FILE + ".tmp", CONSOLE_LOG, LOCK_FILE)


def refusal_reason(message: str) -> str:
    """Причина ``failed`` прогона, отклонённого до первого тика: первая строка сообщения консоли."""
    return message.strip().splitlines()[0] if message.strip() else "прогон отклонён"


def rejection_reason(rejections) -> str:
    """Причина ``failed`` прогона, у которого инструменты не разрешились у эмулятора."""
    return "; ".join(f"{item.token}: {item.reason}" for item in rejections) or "инструменты не выбраны"


@dataclass(frozen=True)
class PreflightOutcome:
    """Итог проверки прогона без постановки (add-history-preflight-api).

    ``report`` — ``PreflightReport`` последней попытки, ``refusal`` — сообщение отказа
    до первого тика, ``rejections`` — инструменты, не разрешившиеся у эмулятора,
    ``exit_code`` — служебный код процесса (``3`` — начало сдвинулось повторно).
    """

    start: datetime
    end: datetime
    report: object = None
    refusal: str | None = None
    rejections: tuple = ()
    bindings: list = field(default_factory=list)
    notes: tuple = ()
    exit_code: int | None = None

    @property
    def reason(self) -> str | None:
        """``reason`` прогона с тем же телом — так же, как его получит ``HistoryRun``."""
        if self.rejections:
            return rejection_reason(self.rejections)
        if self.refusal is not None:
            return refusal_reason(self.refusal)
        if self.exit_code:
            return f"процесс прогона завершился с кодом {self.exit_code}"
        return None

    @property
    def ok(self) -> bool:
        return self.reason is None

    def problems(self) -> list[str]:
        if self.report is not None and getattr(self.report, "problems", ()):
            return list(self.report.problems)
        if self.refusal is not None:
            return [self.refusal]
        if self.exit_code == 3:
            return [f"начало диапазона сдвинулось повторно, на {_iso(self.report.start)} — "
                    "процесс прогона остановится служебным кодом 3"]
        return []

    def all_notes(self) -> list[str]:
        own = list(getattr(self.report, "notes", ()) or ())
        return list(self.notes) + [note for note in own if note not in self.notes]


def _pair_payload(pair) -> dict:
    return {"instrument": pair.instrument, "instrument_type": pair.instrument_type, "timeframe": pair.timeframe,
            "segment": None if pair.segment is None else {"from": _iso(pair.segment[0]), "to": _iso(pair.segment[1])},
            "found": None if pair.first is None else {"from": _iso(pair.first),
                                                      "to": None if pair.last is None else _iso(pair.last)},
            "ok": pair.ok}


def _request_payload(request) -> dict:
    payload = {"from": f"{request.start:%Y-%m-%d %H:%M}", "to": f"{request.end:%Y-%m-%d %H:%M}",
               "pause": float(request.pause), "instruments": list(request.instruments)}
    bindings = list(getattr(request, "bindings", ()) or ())
    if bindings:
        # Прогон только этих привязок (add-history-series): черновики среди них в теле не названы.
        payload["bindings"] = bindings
        if getattr(request, "holdout", False):
            payload["holdout"] = True
        return payload
    drafts = list(getattr(request, "drafts", ()) or ())
    if drafts:
        payload["drafts"] = drafts       # черновики привязок прогона (add-binding-catalog-edit)
    return payload


def series_state(states) -> str:
    """Итог серии: ``active`` — хоть один ждёт или идёт; ``finished`` — все завершены; ``partial`` — часть;
    ``failed`` — ни одного завершённого."""
    from src.assembly.core_state import RUN_ACTIVE

    states = list(states)
    if any(state in RUN_ACTIVE for state in states):
        return SERIES_ACTIVE
    done = sum(state == RUN_FINISHED for state in states)
    if states and done == len(states):
        return SERIES_FINISHED
    return SERIES_PARTIAL if done else SERIES_FAILED


def _bindings_rejected(message: str, refused) -> dict:
    return {"code": "BINDINGS_REJECTED", "message": message,
            "rejections": [{"binding": item, "reason": reason} for item, reason in refused]}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


def history_dir(data_dir: Path) -> Path:
    return contour_dir(data_dir, HISTORY_KIND)


def run_dir(data_dir: Path, run_id: str) -> Path:
    return history_dir(data_dir) / run_id.removeprefix(RUN_PREFIX)


def clear_attempt(directory: Path, log_file: str) -> None:
    """Повтор после сдвига начала: убрать журнал и выбор прошлой попытки, оставить запуск, статус и логи."""
    for item in Path(directory).iterdir():
        if item.name in _KEEP or item.name.startswith(log_file):
            continue
        if item.is_dir():
            shutil.rmtree(item, ignore_errors=True)
        else:
            item.unlink(missing_ok=True)


def prepare_import(provider):
    """Сверка импорта My Robot в эмуляторе данных: ``(MarketDataSync, номер снимка, строка для консоли)``."""
    from src.api.emulator_client import EmulatorError
    from src.history.report import MarketDataSync

    try:
        sync = provider.prepare_snapshot()
    except EmulatorError as exc:
        return MarketDataSync(reason=exc.message), None, f"импорт My Robot не подтверждён: {exc.message}"
    if sync["synchronized"]:
        result = MarketDataSync(status="synchronized", producer_id=sync["producer_id"],
                                target_change_id=sync["target_change_id"], after_id=sync["after_id"],
                                snapshot_generation=sync["snapshot_generation"])
        return result, sync["snapshot_generation"], (
            f"импорт My Robot подтверждён: снимок {sync['snapshot_generation']}, "
            f"курсор {sync['after_id']}/{sync['target_change_id']}")
    source = sync.get("source")
    state = source.get("state") if isinstance(source, dict) else None
    reason = (f"эмулятор сообщил состояние {state}" if state in {"incomplete", "blocked", "error"}
              else "эмулятор не подтвердил полноту журнала")
    result = MarketDataSync(producer_id=sync["producer_id"], target_change_id=sync["target_change_id"],
                            after_id=sync["after_id"], reason=reason)
    return result, None, f"импорт My Robot не подтверждён: {reason}"


def _money(amount) -> dict | None:
    """Сумма итога ``report.json`` (строка) → ``Money`` контракта; суммы прогона — в рублях."""
    return None if amount is None else {"amount": str(amount), "currency": "RUB"}


def _read_json(path: Path) -> dict | None:
    try:
        payload = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _journal_name(report: dict) -> str:
    """Имя журнала прогона в его папке: из ``report.json`` (``journal`` — путь на момент записи), иначе по
    конфигурации. Папка — всегда папка прогона: путь отчёта мог устареть после переноса данных."""
    from src.config import DATABASE_FILE

    return Path(str(report.get("journal") or "")).name or DATABASE_FILE


def _stats_bindings(reported, queued, journal_ids) -> dict[str, dict | None]:
    """Связки статистики: из отчёта (или постановки) по порядку, затем привязки журнала без связки — по алфавиту.

    Связка отчёта дополняется полями связки постановки с тем же ``id``: в ``report.json`` нет ``priority`` и
    ``clusters``, а попытки на одном инструменте различаются в том числе приоритетом.
    """
    extra = {str(row["id"]): row for row in queued or () if isinstance(row, dict) and row.get("id")}
    result: dict[str, dict | None] = {}
    for row in reported or queued or ():
        if isinstance(row, dict) and row.get("id"):
            key = str(row["id"])
            result.setdefault(key, {**extra.get(key, {}), **row})
    for key in sorted(set(journal_ids) - set(result)):
        result[key] = None
    return result


def _journal_key(path: Path) -> tuple | None:
    """Ключ журнала для кэша: время и размер файла и непустого WAL; ``None`` — журнала нет."""
    try:
        info = path.stat()
    except OSError:
        return None
    # Пустой WAL создаёт само чтение — он ключ не меняет.
    wal = path.with_name(path.name + "-wal")
    wal_info = wal.stat() if wal.is_file() else None
    return (info.st_mtime_ns, info.st_size,
            (wal_info.st_mtime_ns, wal_info.st_size) if wal_info is not None and wal_info.st_size else None)


def _utc_stamp(text: object) -> datetime | None:
    """Граница диапазона ``report.json`` (``YYYY-MM-DD HH:MM``, UTC без пояса) → время с поясом."""
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


@dataclass(frozen=True)
class RunOutcomes:
    """Завершённый прогон с привязками для статистики по ступеням (add-binding-stats-api)."""

    run_id: str
    state: str
    start: datetime | None
    end: datetime | None
    finished_at: str | None
    # Привязки прогона из запрошенных: ``id`` → связка (``HistoryBinding``) или ``None`` — только в журнале.
    bindings: dict[str, dict | None]
    outcomes: object | None          # ``JournalOutcomes`` или ``None`` — журнала нет
    unavailable: bool = False        # журнал не читается
    series: str | None = None        # серия прогона (add-history-series)
    holdout: bool = False            # прогон — отложенная проверка


@dataclass(frozen=True)
class _Prepared:
    """Прогон, проверенный к постановке: запрос с выведенными инструментами, тело, связки, снимок, черновики."""

    request: object
    body: dict
    bindings: list
    catalog: object
    snapshot: dict | None
    drafts: tuple[str, ...] = ()

    @property
    def stored(self) -> dict:
        """``request`` в журнале: у прогона с ``bindings`` черновики хранятся рядом (в ответе — ``drafts``)."""
        return {**self.body, "drafts": list(self.drafts)} if "bindings" in self.body and self.drafts else self.body


def _echo(request: dict | None) -> dict:
    """``request`` прогона в ответе: у прогона с ``bindings`` — без служебных ``drafts``."""
    request = dict(request or {})
    if "bindings" in request:
        request.pop("drafts", None)
    return request


def _drafts(request: dict | None) -> list:
    return list((request or {}).get("drafts") or [])


@dataclass(frozen=True)
class BindingRuns:
    runs: list[RunOutcomes]
    active: set[str]


def _confirmed(status: dict | None, pid: int, timeout: float, now: datetime) -> bool:
    if not status or status.get("pid") != pid or status.get("exited_at") or not status.get("alive_at"):
        return False
    try:
        return (now - parse_time(status["alive_at"])).total_seconds() <= timeout
    except (TypeError, ValueError):
        return False


def _progress(status: dict) -> float | None:
    try:
        start, end = parse_time(status["start"]), parse_time(status["end"])
        now = parse_time(status["market_now"])
    except (KeyError, TypeError, ValueError):
        return None
    total = (end - start).total_seconds()
    if total <= 0:
        return None
    return round(min(max((now - start).total_seconds() / total, 0.0), 1.0), 4)


class HistoryRuns:
    """Очередь и надзор прогонов истории в процессе робота."""

    def __init__(self, store, data_dir: Path, *, max_runs: int, version: str, heartbeat_timeout: float,
                 share_strategies: dict, future_strategies: dict, log_file: str = "bot_debug.log",
                 provider_factory=None, prepare=prepare_import, process_factory=None, adopt_factory=None,
                 alive=_process_alive, say=print, checker=None, catalog=None) -> None:
        self._store = store
        self._data_dir = Path(data_dir)
        self.max_runs = max_runs
        self._version = version
        self._heartbeat_timeout = heartbeat_timeout
        self._share = share_strategies
        self._future = future_strategies
        # Снимок справочника (add-binding-catalog-store): фиксируется у прогона при постановке; None — без снимка.
        # Поставщик текущего снимка (``LiveCatalog``, add-binding-catalog-edit) — новая ревизия и черновики.
        self._catalog = catalog
        self._log_file = log_file
        self._provider_factory = provider_factory
        self._prepare = prepare
        self._process_factory = process_factory
        self._adopt_factory = adopt_factory
        self._alive = alive
        self._say = say
        # Проверка прогона без очереди (add-history-preflight-api): шаги процесса прогона до первого тика.
        self._checker = checker
        self._lock = threading.Lock()
        # Сверки импорта очереди и проверки идут по одной.
        self._sync_lock = threading.Lock()
        self._wake = threading.Event()
        self._halt = threading.Event()
        self._processes: dict = {}
        self._thread: threading.Thread | None = None
        self._outcomes: dict[str, tuple[tuple, object]] = {}
        # Привязки журнала прогона (add-binding-stats-api): ``run_id`` → (ключ журнала, ``id``).
        self._journal_ids: dict[str, tuple[tuple, frozenset[str]]] = {}
        # Связки отчётов завершённых прогонов для попыток (add-history-series): отчёт после записи не меняется.
        self._reports: dict[str, list | None] = {}

    # --- запуск и остановка робота -----------------------------------------
    def recover(self) -> None:
        """Старт робота: очередь не возобновляется, живой прогон подхватывается по pid, прочие — ``interrupted``."""
        now = datetime.now(timezone.utc)
        for run in self._store.history_runs(active=True):
            if run.state in (RUN_QUEUED, RUN_STARTING):
                self._store.update_history_run(run.run_id, state=RUN_CANCELLED, finished_at=_now(),
                                               reason="робот перезапущен")
                continue
            directory = run_dir(self._data_dir, run.run_id)
            pid = _read_pid(directory / LOCK_FILE)
            status = read_status(directory / STATUS_FILE)
            if pid is not None and self._alive(pid) and _confirmed(status, pid, self._heartbeat_timeout, now):
                self._adopt(run.run_id, pid)
                continue
            self._store.update_history_run(run.run_id, state=RUN_INTERRUPTED, finished_at=_now(), pid=None,
                                           reason="робот перезапущен, процесса прогона нет")

    def _adopt(self, run_id: str, pid: int) -> None:
        from src.assembly.process import AdoptedProcess

        factory = self._adopt_factory or AdoptedProcess
        process = factory(HISTORY_KIND, pid, on_exit=lambda code, stopping: self._exited(run_id, None, stopping))
        with self._lock:
            self._processes[run_id] = process
        process.start()
        log.info("Прогон %s подхвачен живым, pid %s", run_id, pid)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="history-queue", daemon=True)
        self._thread.start()

    def close(self) -> None:
        """Остановка робота: очередь отменяется, идущие прогоны пишут отчёт, не вышедшие — принудительно."""
        self._halt.set()
        self._wake.set()
        for run in self._store.history_runs(active=True):
            if run.state == RUN_QUEUED:
                self._store.update_history_run(run.run_id, state=RUN_CANCELLED, finished_at=_now(),
                                               reason="робот остановлен")
        with self._lock:
            processes = dict(self._processes)
        for run_id, process in processes.items():
            self._store.update_history_run(run_id, state=RUN_STOPPING, stop_requested=True)
            process.request_stop()
        for process in processes.values():
            process.stop()
        if self._thread is not None:
            self._thread.join(timeout=5)

    # --- API ------------------------------------------------------------------
    # ``id`` прогона в API — имя его папки, без префикса ``history-`` (rework-contour-api);
    # ключ строки ``history_runs`` прежний, поэтому строки прежней версии читаются без миграции.
    def submit(self, request) -> tuple[int, dict]:
        """Прогон из команды API: привязки и конфликт проверяются сразу, остальное — процессом прогона."""
        prepared, refused = self._prepare_run(request)
        if refused is not None:
            return 422, refused
        mark = self._holdout(prepared) if getattr(prepared.request, "holdout", False) else None
        with self._lock:
            name = self._free_name(datetime.now())
            run = self._store.add_history_run(RUN_PREFIX + name, f"{name}", prepared.stored, bindings=prepared.bindings,
                                              catalog=prepared.snapshot, holdout=mark)
        body = prepared.body
        log.info("Прогон %s принят: %s — %s, %s%s", name, body["from"], body["to"], ",".join(body["instruments"]),
                 "" if mark is None else (", отложенная проверка " + ("чистая" if mark["clean"] else "не чистая")))
        self._wake.set()
        return 202, self.payload(run)

    def _prepare_run(self, request) -> tuple[_Prepared | None, dict | None]:
        """Снимок, инструменты и связки прогона к постановке; ``(None, отказ)`` — не ставится."""
        from src.bot.launch import classify_tokens
        from src.history.bindings import target_bindings

        request, catalog, drafts, refused = self._resolve(request)
        if refused is not None:
            return None, refused
        share, future = (self._share, self._future) if catalog is None else catalog.strategies
        targets, rejections = classify_tokens(request.instruments, share, future)
        if rejections:
            return None, _rejected(rejections, "Прогон не поставлен в очередь.")
        # Связки — на момент постановки: смена конфигурации потом их не меняет (add-history-preflight-api).
        bindings = target_bindings(targets, share, future)
        snapshot = None
        if catalog is not None:
            from src.catalog.model import catalog_payload

            # Полный снимок справочника (add-binding-catalog-store): прогон торгует по нему, а связки — все поля.
            snapshot = catalog_payload(catalog)
            full = {item.id: item for item in catalog.bindings()}
            bindings = [{**row, "priority": full[row["id"]].priority, "clusters": full[row["id"]].clusters}
                        if row["id"] in full else row for row in bindings]
        return _Prepared(request, _request_payload(request), bindings, catalog, snapshot, drafts), None

    def _resolve(self, request):
        """Снимок прогона и запрос с инструментами: ``(запрос, снимок или None, черновики, отказ или None)``.

        С ``bindings`` (add-history-series) — снимок только этих привязок, инструменты — их; иначе текущая ревизия
        справочника и черновики запроса (add-binding-catalog-edit).
        """
        from dataclasses import replace

        chosen = tuple(getattr(request, "bindings", ()) or ())
        if not chosen:
            catalog, refused = self._run_catalog(request)
            return request, catalog, tuple(getattr(request, "drafts", ()) or ()), refused
        only = getattr(self._catalog, "only", None)
        if only is None:
            return request, None, (), _bindings_rejected("Привязки недоступны: справочника нет.",
                                                         [(item, "Справочника нет.") for item in chosen])
        from src.catalog.store import CatalogMissing
        from src.catalog.validation import CatalogError

        try:
            catalog, refused, drafts = only(chosen)
        except (CatalogError, CatalogMissing) as exc:
            return request, None, (), _bindings_rejected(str(exc), [(item, str(exc)) for item in chosen])
        if refused:
            return request, None, (), _bindings_rejected("Прогон не принят: привязки отклонены.", refused)
        instruments = tuple(item.key for item in catalog.instruments)
        return replace(request, instruments=instruments), catalog, tuple(drafts), None

    def _run_catalog(self, request):
        """Снимок прогона: текущая ревизия справочника и черновики запроса (add-binding-catalog-edit).

        Возвращает ``(снимок или None, отказ или None)``; ``None`` вместо снимка — робот без справочника
        (тесты), торгуют словари конструктора.
        """
        drafts = tuple(getattr(request, "drafts", ()) or ())
        current = getattr(self._catalog, "current", None)
        if current is None:
            if drafts:
                return None, {"code": "BINDINGS_REJECTED", "message": "Черновики недоступны: справочника нет.",
                              "rejections": [{"binding": item, "reason": "Справочника нет."} for item in drafts]}
            return self._catalog, None
        if not drafts:
            return current(), None
        from src.catalog.validation import CatalogError

        try:
            catalog, refused = self._catalog.with_drafts(drafts)
        except CatalogError as exc:
            return None, {"code": "BINDINGS_REJECTED", "message": str(exc),
                          "rejections": [{"binding": item, "reason": str(exc)} for item in drafts]}
        if refused:
            return None, {"code": "BINDINGS_REJECTED", "message": "Прогон не принят: черновики не найдены.",
                          "rejections": [{"binding": item, "reason": reason} for item, reason in refused]}
        return catalog, None

    def preflight(self, request) -> tuple[int, dict]:
        """Проверка прогона без очереди: те же отказы, сверка и предпроверка, что у прогона; файлов нет."""
        from src.api.emulator_client import EmulatorError
        from src.bot import control_views as views
        from src.bot.launch import classify_tokens

        request, catalog, _, refused = self._resolve(request)
        if refused is not None:
            return 422, refused
        share, future = (self._share, self._future) if catalog is None else catalog.strategies
        _, rejections = classify_tokens(request.instruments, share, future)
        if rejections:
            return 422, _rejected(rejections, "Прогон не проверен.")
        if self._checker is None:
            return 409, {"code": "HISTORY_UNAVAILABLE", "message": "Проверка прогона не подключена."}
        provider = self._provider_factory() if self._provider_factory is not None else _emulator_provider()
        try:
            with self._sync_lock:
                sync, _, _ = self._prepare(provider)
            # Черновики и выбранные привязки — снимком только этой проверки; без них — текущий снимок робота.
            outcome = self._checker(request, provider, catalog) \
                if getattr(request, "drafts", ()) or getattr(request, "bindings", ()) \
                else self._checker(request, provider)
        except EmulatorError as exc:
            log.warning("Проверка прогона не выполнена: эмулятор данных — %s", exc.code)
            return 503, {"code": "SOURCE_UNAVAILABLE", "message": f"Проверка не выполнена — {exc.message}"
                         if exc.code in ("SOURCE_UNAVAILABLE", "SOURCE_TIMEOUT")
                         else f"Проверка не выполнена — эмулятор данных ответил ошибкой {exc.code}: {exc.message}"}
        except Exception as exc:  # сбой проверки — ответ 500 с типом, подробности в журнале робота
            log.exception("Проверка прогона не выполнена")
            return 500, {"code": "INTERNAL", "message": f"Проверка прогона не выполнена ({type(exc).__name__})."}
        body = _request_payload(request)
        report = outcome.report
        ok = outcome.ok
        mark = None
        if getattr(request, "holdout", False) and catalog is not None:
            mark = self._holdout(_Prepared(request, body, [], catalog, None))
        log.info("Проверка прогона %s — %s, %s: %s", body["from"], body["to"], ",".join(body["instruments"]),
                 "пройдена" if ok else outcome.reason)
        return 200, {
            "ok": ok, "request": body, "start": _iso(outcome.start), "end": _iso(outcome.end),
            "market_data_sync": {"status": sync.status, "snapshot_generation": sync.snapshot_generation},
            "pairs": [_pair_payload(item) for item in getattr(report, "pairs", ()) or ()],
            "problems": outcome.problems(), "notes": outcome.all_notes(),
            "rejections": [{"instrument": item.token, "reason": item.reason} for item in outcome.rejections],
            "reason": outcome.reason, "bindings": list(outcome.bindings), "holdout": mark,
            "_links": views.links(history=views.HISTORY),
            "_actions": [views.history_start_action(body)] if ok else [],
        }

    # --- отложенная проверка и периоды (add-history-series) ------------------------
    def _holdout(self, prepared: _Prepared, exclude: str | None = None) -> dict:
        """Отметка отложенной проверки: тронут ли период прогона на инструменте его привязки."""
        from src.history import periods

        body = prepared.body
        start, end = periods.request_moment(body["from"]), periods.request_moment(body["to"])
        instrument = prepared.catalog.instruments[0].key
        found = periods.attempts(self._store.history_runs(), instrument, self._report_bindings, exclude=exclude)
        return periods.holdout_mark(found, start, end, datetime.now(timezone.utc))

    def _report_bindings(self, run) -> list | None:
        """Связки отчёта завершённого прогона (для попыток прогонов без связок постановки); кэш навсегда."""
        if run.active:
            return None
        with self._lock:
            if run.run_id in self._reports:
                return self._reports[run.run_id]
        report = _read_json(run_dir(self._data_dir, run.run_id) / REPORT_JSON) or {}
        rows = report.get("bindings") if isinstance(report.get("bindings"), list) else None
        with self._lock:
            self._reports[run.run_id] = rows
        return rows

    def periods(self, instrument: str, start: datetime | None = None, end: datetime | None = None) -> dict:
        """``HistoryPeriods`` инструмента без ``_links``: попытки, тронутые и нетронутые отрезки, проверка."""
        from src.history import periods

        return {"instrument": self._instrument_name(instrument),
                **periods.periods(self._store.history_runs(), instrument, self._report_bindings, start, end)}

    def _instrument_name(self, instrument: str) -> str:
        """Имя инструмента, как в справочнике (``Si``, ``BR``), если он там есть; иначе как задано."""
        current = getattr(self._catalog, "current", None)
        catalog = current() if current is not None else self._catalog
        for item in getattr(catalog, "instruments", ()) or ():
            if item.key.casefold() == instrument.strip().casefold():
                return item.key
        return instrument.strip()

    # --- серия прогонов (add-history-series) ----------------------------------------
    def submit_series(self, series) -> tuple[int, dict]:
        """Серия: все варианты проверяются до постановки; хоть один неверный — ничего не ставится."""
        refusals: list[dict] = []
        prepared: list[_Prepared] = []
        seen: set[str] = set()
        for binding_id in series.bindings:
            if binding_id in seen:
                refusals.append({"binding": binding_id, "reason": "Вариант повторяется в серии."})
                continue
            seen.add(binding_id)
            one, refused = self._prepare_run(series.run(binding_id))
            if refused is not None:
                refusals += [{"binding": binding_id, "reason": item.get("reason")}
                             for item in refused.get("rejections") or [{"reason": refused.get("message")}]]
                continue
            prepared.append(one)
        if refusals:
            return 422, {"code": "BINDINGS_REJECTED", "message": "Серия не поставлена: варианты отклонены.",
                         "rejections": refusals}
        from src.assembly.core_state import NewRun

        request = {"from": prepared[0].body["from"], "to": prepared[0].body["to"],
                   "pause": prepared[0].body["pause"], "bindings": list(series.bindings)}
        with self._lock:
            moment = datetime.now()
            series_id = self._free_series(moment)
            names = self._free_names(moment, len(prepared))
            self._store.add_history_series(
                series_id, series.title, request,
                [NewRun(RUN_PREFIX + name, name, item.stored, item.bindings, item.snapshot)
                 for name, item in zip(names, prepared)])
        log.info("Серия %s принята: %s — %s, вариантов %s", series_id, request["from"], request["to"], len(prepared))
        self._wake.set()
        return 202, self.series_payload(self._store.history_series(series_id))

    def series_list(self, limit: int = LIST_LIMIT_DEFAULT) -> list[dict]:
        return [self.series_payload(item) for item in self._store.history_series_list(limit)]

    def series(self, series_id: str) -> dict | None:
        found = self._store.history_series(series_id)
        return None if found is None else self.series_payload(found)

    def stop_series(self, series_id: str) -> tuple[int, dict]:
        """Ждущие прогоны серии — ``cancelled``, идущие — остановка с отчётом; нечего — ``409 NOT_RUNNING``."""
        found = self._store.history_series(series_id)
        if found is None:
            return 404, {"code": "NOT_FOUND", "message": f"Серии {series_id!r} нет."}
        active = [run for run in self._store.series_runs(series_id) if run.active]
        if not active:
            return 409, {"code": "NOT_RUNNING", "message": "У серии нет ждущих и идущих прогонов."}
        for run in active:
            self.stop(run.run_id.removeprefix(RUN_PREFIX), reason=SERIES_STOP)
        log.info("Серия %s останавливается командой", series_id)
        return 202, self.series_payload(found)

    def series_payload(self, found) -> dict:
        """Серия в форме ``HistorySeries`` контракта."""
        from src.bot import control_views as views

        # Очередь — раньше прогонов серии: прогон, ушедший из очереди между чтениями, будет уже не ``queued``,
        # и места у него не будет (а не ``queued`` без места).
        queued = [item.run_id for item in self._store.history_runs(active=True) if item.state == RUN_QUEUED]
        runs = self._store.series_runs(found.series_id)
        counts: dict[str, int] = {"total": len(runs)}
        for run in runs:
            counts[run.state] = counts.get(run.state, 0) + 1
        href = views.series_href(found.series_id)
        state = series_state([run.state for run in runs])
        return {
            "id": found.series_id, "title": found.title, "request": dict(found.request),
            "accepted_at": found.accepted_at, "state": state, "counts": counts,
            "runs": [self._series_run(run, queued) for run in runs],
            "_links": views.links(self=href, collection=views.HISTORY_SERIES),
            "_actions": views.series_action_list(found.series_id) if state == SERIES_ACTIVE else [],
        }

    def _series_run(self, run, queued: list[str]) -> dict:
        from src.bot import control_views as views

        run_id = run.run_id.removeprefix(RUN_PREFIX)
        status = read_status(run_dir(self._data_dir, run.run_id) / STATUS_FILE) if run.state != RUN_QUEUED else None
        links = views.links(self=views.run_href(run_id))
        if not run.active and (run_dir(self._data_dir, run.run_id) / REPORT_JSON).is_file():
            links["stats"] = {"href": views.stats_href(run_id)}
        return {"id": run_id, "binding": (run.bindings or [None])[0], "state": run.state, "reason": run.reason,
                "queue_position": queued.index(run.run_id) + 1
                if run.state == RUN_QUEUED and run.run_id in queued else None,
                "fraction": None if status is None else _progress(status), "_links": links}

    def _free_series(self, moment: datetime) -> str:
        base = SERIES_PREFIX + moment.strftime("%Y%m%d-%H%M%S")
        name, number = base, 1
        while self._store.history_series(name) is not None:
            number += 1
            name = f"{base}-{number}"
        return name

    def _free_names(self, moment: datetime, count: int) -> list[str]:
        """Свободные имена прогонов серии подряд: ``base``, ``base-2``, …"""
        base = moment.strftime("%Y%m%d-%H%M%S")
        names: list[str] = []
        number = 1
        while len(names) < count:
            name = base if number == 1 else f"{base}-{number}"
            number += 1
            if self._store.history_run(RUN_PREFIX + name) is None and not (history_dir(self._data_dir) / name).exists():
                names.append(name)
        return names

    def _free_name(self, moment: datetime) -> str:
        base = moment.strftime("%Y%m%d-%H%M%S")
        name, number = base, 1
        while self._store.history_run(RUN_PREFIX + name) is not None or (history_dir(self._data_dir) / name).exists():
            number += 1
            name = f"{base}-{number}"
        return name

    def runs(self, state: str | None = None, limit: int = LIST_LIMIT_DEFAULT) -> list[dict]:
        """Прогоны в очереди и в работе (по очереди) и ``limit`` последних завершённых; ``state`` — active/finished."""
        runs = [] if state == "finished" else self._store.history_runs(active=True)
        if state != "active":
            runs += self._store.history_runs(active=False, limit=limit)
        return [self.payload(run) for run in runs]

    def run(self, run_id: str) -> dict | None:
        run = self._store.history_run(RUN_PREFIX + run_id)
        return None if run is None else self.payload(run)

    def limits(self) -> dict:
        active = self._store.history_runs(active=True)
        return {"max": self.max_runs,
                "running": sum(run.state != RUN_QUEUED for run in active),
                "queued": sum(run.state == RUN_QUEUED for run in active)}

    def stop(self, run_id: str, reason: str = "убран из очереди командой") -> tuple[int, dict]:
        """Из очереди — ``cancelled`` с ``reason``; идущий — ``stopping``, отчёт пишет процесс; повтор — ``200``."""
        key = RUN_PREFIX + run_id
        run = self._store.history_run(key)
        if run is None:
            return 404, {"code": "NOT_FOUND", "message": f"Прогона {run_id!r} нет."}
        if not run.active:
            return 409, {"code": "NOT_RUNNING", "message": "Прогон завершён: останавливать нечего."}
        if run.state == RUN_QUEUED:
            run = self._store.update_history_run(key, state=RUN_CANCELLED, finished_at=_now(), reason=reason)
            log.info("Прогон %s убран из очереди", run_id)
            return 202, self.payload(run)
        if run.stop_requested or run.state == RUN_STOPPING:
            return 200, self.payload(run)
        run = self._store.update_history_run(key, state=RUN_STOPPING, stop_requested=True)
        with self._lock:
            process = self._processes.get(key)
        if process is not None:
            process.request_stop()
        log.info("Прогон %s останавливается командой", run_id)
        return 202, self.payload(run)

    def report(self, run_id: str) -> tuple[int, dict]:
        """Итог из ``report.json``: только у завершённого прогона, иначе ``404 REPORT_NOT_READY``."""
        from src.bot import control_views as views

        run = self._store.history_run(RUN_PREFIX + run_id)
        if run is None:
            return 404, {"code": "NOT_FOUND", "message": f"Прогона {run_id!r} нет."}
        report = None if run.active else _read_json(run_dir(self._data_dir, run.run_id) / REPORT_JSON)
        if report is None:
            return 404, {"code": "REPORT_NOT_READY", "message": "Прогон ещё не завершён или отчёт не записан."}
        summary = report.get("result") or {}
        return 200, {
            "covered": bool(report.get("covered")), "stop_reason": report.get("stop_reason") or "",
            "trades": summary.get("trades"), "net_pnl": _money(summary.get("net_pnl")),
            "fees": _money(summary.get("fees")), "balance": _money(summary.get("balance")),
            "open_positions": list(summary.get("open_positions") or ()),
            # Связки, по которым шёл прогон; отчёт прежней версии — null (add-history-preflight-api).
            "bindings": report.get("bindings"),
            "_links": views.links(run=views.run_href(run_id), stats=views.stats_href(run_id)),
        }

    def stats(self, run_id: str, binding_id: str | None = None) -> tuple[int, dict]:
        """Статистика завершённого прогона по связкам (add-run-binding-stats): сводка или одна связка целиком.

        Считается из журнала прогона по запросу; журнал открывается только на чтение. Пока прогон идёт или
        отчёт не записан — ``404 REPORT_NOT_READY``, как у итога.
        """
        from src.bot import control_views as views
        from src.bot.trades_view import TradesError
        from src.trade_journal.stats import MIN_TRADES, CURRENCY, trade_stats

        run = self._store.history_run(RUN_PREFIX + run_id)
        if run is None:
            return 404, {"code": "NOT_FOUND", "message": f"Прогона {run_id!r} нет."}
        directory = run_dir(self._data_dir, run.run_id)
        report = None if run.active else _read_json(directory / REPORT_JSON)
        if report is None:
            return 404, {"code": "REPORT_NOT_READY", "message": "Прогон ещё не завершён или отчёт не записан."}
        try:
            outcomes = self._journal_outcomes(run_id, directory / _journal_name(report))
        except TradesError as exc:
            return int(exc.status), {"code": exc.code, "message": exc.detail}
        closed = {} if outcomes is None else outcomes.closed
        opened = {} if outcomes is None else outcomes.open
        bindings = _stats_bindings(report.get("bindings"), run.bindings, (*closed, *opened))
        if binding_id is not None:
            if binding_id not in bindings:
                return 404, {"code": "NOT_FOUND", "message": f"Связки {binding_id!r} в прогоне {run_id!r} нет."}
            bindings = {binding_id: bindings[binding_id]}

        def item(key: str, card: dict | None) -> dict:
            computed = trade_stats(closed.get(key, ()))
            return {"id": key, "binding": card, "open_at_end": opened.get(key, 0),
                    **(computed.detail() if binding_id is not None else computed.summary()),
                    "_links": views.links(self=views.stats_href(run_id, key))}

        items = [item(key, card) for key, card in bindings.items()]
        if binding_id is not None:
            return 200, {**items[0], "_links": views.links(self=views.stats_href(run_id, binding_id),
                                                            collection=views.stats_href(run_id),
                                                            run=views.run_href(run_id))}
        href = views.run_href(run_id)
        return 200, {"run": run_id, "min_trades": MIN_TRADES, "currency": CURRENCY, "items": items,
                     "_links": views.links(self=views.stats_href(run_id), run=href, report=href + "/report")}

    def journal_path(self, run_id: str) -> Path | None:
        """Журнал прогона (идущего или завершённого) для «Расчётов и решений»; ``None`` — прогона нет."""
        run = self._store.history_run(RUN_PREFIX + run_id)
        if run is None:
            return None
        directory = run_dir(self._data_dir, run.run_id)
        return directory / _journal_name(_read_json(directory / REPORT_JSON) or {})

    def trace(self, run_id: str, what: str, ref: str) -> tuple[int, dict]:
        """Расчёты и решения сигнала или сделки прогона (add-decision-trace-api): прогон может ещё идти."""
        from src.bot import control_views as views
        from src.bot.decision_trace import read_trace
        from src.bot.trades_view import TradesError

        path = self.journal_path(run_id)
        if path is None:
            return 404, {"code": "NOT_FOUND", "message": f"Прогона {run_id!r} нет."}
        try:
            return 200, read_trace(path, base=views.run_href(run_id), stage="history", run=run_id,
                                   strategies=self._strategy_of(run_id), what=what, ref=ref)
        except TradesError as exc:
            return int(exc.status), {"code": exc.code, "message": exc.detail}

    def _strategy_of(self, run_id: str):
        """Стратегия привязки по связкам прогона (отчёт, затем постановка)."""
        run = self._store.history_run(RUN_PREFIX + run_id)
        report = _read_json(run_dir(self._data_dir, run.run_id) / REPORT_JSON) or {}
        bindings = _stats_bindings(report.get("bindings"), run.bindings, ())

        def strategy(assignment_id: str) -> str | None:
            card = bindings.get(assignment_id)
            return None if not isinstance(card, dict) else card.get("strategy")

        return strategy

    def binding_runs(self, binding_ids: Collection[str]) -> BindingRuns:
        """Прогоны с этими привязками для статистики по ступеням (add-binding-stats-api), новые первыми.

        Прогон входит, если он завершён, записал отчёт и привязка есть в связках отчёта, постановки или в
        ``assignment_id`` журнала (указатель по ключу журнала, без повторного чтения). Исходы — тем же кэшем, что у ``…/stats``;
        нечитаемый журнал — ``unavailable``, а не отказ. ``active`` — привязки прогонов в очереди и в работе.
        """
        from src.bot.trades_view import TradesError

        wanted = set(binding_ids)
        active = {str(row.get("id")) for run in self._store.history_runs(active=True)
                  for row in run.bindings or () if isinstance(row, dict)} & wanted
        result = []
        for run in self._store.history_runs(active=False):
            directory = run_dir(self._data_dir, run.run_id)
            report = _read_json(directory / REPORT_JSON)
            if report is None:
                continue
            run_id = run.run_id.removeprefix(RUN_PREFIX)
            path = directory / _journal_name(report)
            bindings = _stats_bindings(report.get("bindings"), run.bindings, ())
            listed = set(bindings)
            try:
                if not wanted <= listed:   # привязка может быть только в журнале (прогоны до справочника)
                    listed |= self._journal_assignments(run_id, path)
                if not listed & wanted:
                    continue
                outcomes, unavailable = self._journal_outcomes(run_id, path), False
            except TradesError:
                if not listed & wanted:   # журнал не читается, а по спискам связок привязки в прогоне нет
                    continue
                outcomes, unavailable = None, True
            span = report.get("range") or {}
            result.append(RunOutcomes(
                run_id=run_id, state=run.state, start=_utc_stamp(span.get("start")), end=_utc_stamp(span.get("end")),
                finished_at=run.finished_at, bindings={key: bindings.get(key) for key in sorted(listed & wanted)},
                outcomes=outcomes, unavailable=unavailable, series=run.series, holdout=run.holdout is not None))
        return BindingRuns(runs=result, active=active)

    def _journal_assignments(self, run_id: str, path: Path) -> set[str]:
        """``assignment_id`` журнала прогона; запоминаются по ключу журнала навсегда (журнал прогона не меняется)."""
        key = _journal_key(path)
        if key is None:
            return set()
        with self._lock:
            known = self._journal_ids.get(run_id)
        if known is not None and known[0] == key:
            return set(known[1])
        from src.bot.trades_view import journal_assignments

        ids = frozenset(journal_assignments(path))
        with self._lock:
            self._journal_ids[run_id] = (key, ids)
        return set(ids)

    def _journal_outcomes(self, run_id: str, path: Path):
        """Исходы сделок журнала прогона; кэш на ``STATS_CACHE_RUNS`` последних прочитанных прогонов по времени
        и размеру журнала и его WAL."""
        from src.bot.trades_view import read_outcomes

        key = _journal_key(path)
        if key is None:
            return None
        with self._lock:
            cached = self._outcomes.pop(run_id, None)
            if cached is not None and cached[0] == key:
                self._outcomes[run_id] = cached
                return cached[1]
        outcomes = read_outcomes(path)
        with self._lock:
            self._outcomes.pop(run_id, None)
            self._outcomes[run_id] = (key, outcomes)
            while len(self._outcomes) > STATS_CACHE_RUNS:
                self._outcomes.pop(next(iter(self._outcomes)))
        return outcomes

    def log_tail(self, run_id: str, count: int) -> str | None:
        from src.bot.launch_control import tail_lines

        if self._store.history_run(RUN_PREFIX + run_id) is None:
            return None
        return tail_lines(run_dir(self._data_dir, run_id) / self._log_file, count)

    def payload(self, run) -> dict:
        """Прогон в форме ``HistoryRun`` контракта: ход по ``status.json``, процесс, ссылки и действия."""
        from src.bot import control_views as views

        run_id = run.run_id.removeprefix(RUN_PREFIX)
        directory = run_dir(self._data_dir, run.run_id)
        status = read_status(directory / STATUS_FILE) if run.state != RUN_QUEUED else None
        position = None
        if run.state == RUN_QUEUED:
            queued = [item.run_id for item in self._store.history_runs(active=True) if item.state == RUN_QUEUED]
            position = queued.index(run.run_id) + 1 if run.run_id in queued else None
        sync = run.market_data_sync
        progress = None if status is None else {
            "phase": status.get("phase"), "start": status.get("start"), "end": status.get("end"),
            "market_now": status.get("market_now"), "ticks": status.get("ticks"), "fraction": _progress(status)}
        process = None if run.started_at is None or run.state == RUN_CANCELLED and run.pid is None else {
            "pid": run.pid if run.active else None, "exit_code": run.exit_code,
            "exited_at": (status or {}).get("exited_at") or (None if run.active else run.finished_at),
            "dir": directory.relative_to(self._data_dir).as_posix()}
        href = views.run_href(run_id)
        links = views.links(self=href, log=href + "/log", collection=views.HISTORY)
        if not run.active and (directory / REPORT_JSON).is_file():
            links["report"] = {"href": href + "/report"}
            links["stats"] = {"href": views.stats_href(run_id)}
        if run.series is not None:
            links["series"] = {"href": views.series_href(run.series)}
        return {
            "id": run_id, "state": run.state, "request": _echo(run.request),
            "accepted_at": run.accepted_at, "started_at": run.started_at, "finished_at": run.finished_at,
            "queue_position": position, "reason": run.reason,
            "market_data_sync": None if sync is None else {"status": sync.get("status"),
                                                           "snapshot_generation": sync.get("snapshot_generation")},
            "progress": progress, "process": process, "bindings": run.bindings,
            "catalog_revision": None if run.catalog is None else run.catalog.get("revision"),
            "drafts": _drafts(run.request), "series": run.series, "holdout": run.holdout,
            "_links": links, "_actions": views.run_action_list(run_id, views.run_actions(run.state)),
        }

    # --- поток очереди ---------------------------------------------------------
    def _run(self) -> None:
        while not self._halt.is_set():
            self._wake.wait(1.0)
            self._wake.clear()
            if self._halt.is_set():
                return
            try:
                self._fill()
            except Exception:  # поток очереди не должен умирать: прогоны остались бы в queued навсегда
                log.exception("Очередь прогонов истории: сбой запуска")

    def _fill(self) -> None:
        while not self._halt.is_set():
            with self._lock:
                running = len(self._processes)
            queued = [run for run in self._store.history_runs(active=True) if run.state == RUN_QUEUED]
            if running >= self.max_runs or not queued:
                return
            self._launch(queued[0])

    def _launch(self, run) -> None:
        from src import __version__
        from src.assembly.process import ContourProcess, contour_command

        run_id = run.run_id
        directory = run_dir(self._data_dir, run_id)
        self._store.update_history_run(run_id, state=RUN_STARTING, started_at=_now())
        provider = self._provider_factory() if self._provider_factory is not None else _emulator_provider()
        with self._sync_lock:
            sync, generation, message = self._prepare(provider)
        self._say(f"Прогон {run_id}: {message}")
        current = self._store.history_run(run_id)
        if current is None or current.stop_requested or self._halt.is_set():
            self._store.update_history_run(run_id, state=RUN_CANCELLED, finished_at=_now(),
                                           reason="остановлен до старта процесса")
            return
        from dataclasses import asdict

        sync_payload = asdict(sync)
        try:
            write_launch(directory, {
                "contour_id": run_id, "kind": HISTORY_KIND, "core_pid": _pid(), "core_version": __version__,
                "from": run.request["from"], "to": run.request["to"], "pause": run.request["pause"],
                "instruments": run.request["instruments"], "market_data_sync": sync_payload,
                "snapshot_generation": generation,
                # Снимок справочника при постановке (add-binding-catalog-store); у прежних прогонов — нет.
                **({"catalog": run.catalog} if run.catalog is not None else {}),
            })
            factory = self._process_factory or ContourProcess
            process = factory(HISTORY_KIND, command=contour_command(HISTORY_KIND, directory.name),
                              on_exit=lambda code, stopping: self._exited(run_id, code, stopping),
                              output=directory / CONSOLE_LOG)
            with self._lock:
                self._processes[run_id] = process
            pid = process.start()
        except Exception as exc:
            with self._lock:
                self._processes.pop(run_id, None)
            log.exception("Прогон %s не запущен", run_id)
            self._store.update_history_run(run_id, state=RUN_FAILED, finished_at=_now(), market_data_sync=sync_payload,
                                           reason=f"процесс прогона не запустился: {type(exc).__name__}")
            self._say(f"Прогон {run_id} не запущен: {type(exc).__name__}")
            return
        self._store.update_history_run(run_id, state=RUN_RUNNING, pid=pid, market_data_sync=sync_payload)
        request = run.request
        self._say(f"Прогон {run_id} запущен: {request['from']} — {request['to']}, "
                  f"{','.join(request['instruments'])}, pid {pid}")

    def _exited(self, run_id: str, code: int | None, stopping: bool) -> None:
        """Итог прогона по коду выхода и ``status.json``; освободившееся место — следующему в очереди."""
        with self._lock:
            self._processes.pop(run_id, None)
        run = self._store.history_run(run_id)
        status = read_status(run_dir(self._data_dir, run_id) / STATUS_FILE) or {}
        if code is None:
            # Подхваченный процесс: кода выхода нет, итог процесс записал в status.json.
            code = status.get("exit_code") if status.get("exited_at") else None
        stopped = stopping or (run is not None and run.stop_requested)
        if code == 0:
            state, reason = (RUN_STOPPED, OPERATOR_STOP) if stopped else (RUN_FINISHED, None)
        else:
            state = RUN_FAILED
            reason = status.get("reason") or ("процесс прогона завершился без отметки выхода" if code is None
                                              else f"процесс прогона завершился с кодом {code}")
        self._store.update_history_run(run_id, state=state, finished_at=_now(), exit_code=code, reason=reason)
        self._say(f"Прогон {run_id}: {state}" + (f" — {reason}" if reason and state == RUN_FAILED else ""))
        self._wake.set()


def _rejected(rejections, message: str) -> dict:
    return {"code": "INSTRUMENTS_REJECTED", "message": message,
            "rejections": [{"token": item.token, "reason": item.reason} for item in rejections]}


def _pid() -> int:
    import os
    return os.getpid()


def _emulator_provider():
    from src.api.emulator_client import EmulatorClientProvider
    return EmulatorClientProvider()


class HistoryProgress:
    """Процесс прогона: ``status.json`` и остановка после тика (add-history-contour)."""

    def __init__(self, directory: Path, *, run_id: str, core_db: Path, version: str, interval: float,
                 pid: int | None = None, stop_event: threading.Event | None = None,
                 read_stop=read_history_stop, read_beat=read_heartbeat) -> None:
        import os

        self._path = Path(directory) / STATUS_FILE
        self._run_id = run_id
        self._core_db = Path(core_db)
        self._version = version
        self._interval = interval
        self._pid = pid if pid is not None else os.getpid()
        self._stop_event = stop_event if stop_event is not None else threading.Event()
        self._read_stop = read_stop
        self._read_beat = read_beat
        self._lock = threading.Lock()
        self._halt = threading.Event()
        self._thread: threading.Thread | None = None
        self._phase = PHASE_CHECKING
        self._clock = None
        self._session = None
        self._rejections: list[dict] = []
        self._reason: str | None = None
        self.stop_reason = ""
        self._exit: dict = {}

    # --- путь истории ------------------------------------------------------------
    def attach(self, clock, session) -> None:
        """Новая попытка прогона: свои часы и сессия; уже запрошенный стоп действует сразу."""
        with self._lock:
            self._clock, self._session = clock, session
            self._phase = PHASE_CHECKING
            reason = self.stop_reason
        if reason:
            session.request_stop(reason)
        self.write()

    def phase(self, name: str) -> None:
        with self._lock:
            self._phase = name
        self.write()

    def reject(self, rejections) -> None:
        with self._lock:
            self._rejections = [{"token": item.token, "reason": item.reason} for item in rejections]
            self._reason = rejection_reason(rejections)
        self.write()

    def fail(self, reason: str) -> None:
        with self._lock:
            self._reason = reason
        self.write()

    def request_stop(self, reason: str = OPERATOR_STOP) -> None:
        with self._lock:
            if self.stop_reason:
                return
            self.stop_reason = reason
            session = self._session
        log.info("Прогон %s останавливается после тика: %s", self._run_id, reason)
        if session is not None:
            session.request_stop(reason)

    # --- поток признака жизни и стопа ------------------------------------------
    def start(self) -> None:
        # Первая проверка — сразу: стоп мог прийти, пока процесс запускался.
        self.check()
        self._thread = threading.Thread(target=self._loop, name="history-progress", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        import time

        last = 0.0
        while not self._halt.wait(0.5):
            if self._stop_event.is_set():
                self.request_stop()
            if time.monotonic() - last < self._interval:
                continue
            last = time.monotonic()
            try:
                self.check()
            except Exception:  # поток не должен умирать молча: прогон остался бы без признака жизни
                log.exception("Проверка стопа прогона не выполнена")

    def check(self) -> None:
        """Пульс робота ``stopped`` и флаг стопа своей строки; затем ``alive_at``."""
        beat = self._read_beat(self._core_db)
        if beat is not None and beat.stopped:
            self.request_stop()
        elif self._read_stop(self._core_db, self._run_id):
            self.request_stop()
        self.write()

    def finish(self, code: int) -> None:
        self._halt.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
        with self._lock:
            self._exit = {"exited_at": _now(), "exit_code": code,
                          "exit_reason": self.stop_reason or ("прогон завершён" if code == 0 else self._reason)}
        self.write()

    def write(self) -> None:
        with self._lock:
            clock, session = self._clock, self._session
            payload = {
                "contour_id": self._run_id, "kind": HISTORY_KIND, "pid": self._pid, "version": self._version,
                "alive_at": _now(), "phase": self._phase, "rejections": list(self._rejections),
                "reason": self._reason, **self._exit,
            }
        if clock is not None:
            payload["start"] = _iso(clock.start)
            payload["end"] = _iso(clock.end)
            payload["market_now"] = _iso(clock.now())
            payload["ticks"] = session.ticks_done() if session is not None else 0
        try:
            write_status(self._path, payload)
        except OSError as exc:
            log.warning("status.json прогона не записан: %s", type(exc).__name__)


def _iso(moment) -> str:
    value = moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")
