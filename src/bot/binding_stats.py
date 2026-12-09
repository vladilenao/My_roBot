"""Статистика привязки и стратегии по ступеням (add-binding-stats-api, ``trade-stats``).

Ступени — «История», затем контуры робота по порядку: «Эмуляция», «Песочница», контуры вида «счёт». Показатели —
общим расчётом П1 (``src.trade_journal.stats``), сделки — тем же чтением журнала (``read_outcomes``): у контура —
сделки привязки в его журнале, у истории — сделки одного прогона, главного (больше всего сделок с R в периоде, при
равенстве — новее) или заданного. Ступень без сделок — ``empty`` с причиной, нечитаемый журнал — ``unavailable``
только у своей ступени. Модуль без HTTP: маршруты — ``src.bot.catalog_view``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from http import HTTPStatus
from typing import Callable, Mapping, Sequence
from urllib.parse import urlencode

from src.bot import control_views as views
from src.trade_journal.stats import (CURRENCY, MIN_TRADES, TradeOutcome, drift_baseline, drift_check, drift_place,
                                     trade_stats, within)

HISTORY = "history"
HISTORY_TITLE = "История"
OK, EMPTY, UNAVAILABLE = "ok", "empty", "unavailable"
JOURNAL_UNAVAILABLE = "JOURNAL_UNAVAILABLE"
# Причины пустой ступени: код → текст для людей (спецификация «Пустая ступень»).
REASONS = {
    "NO_RUNS": "Прогонов истории с этой привязкой нет.",
    "RUN_ACTIVE": "Прогон с этой привязкой ещё идёт: цифры будут после его завершения.",
    "NO_JOURNAL": "Контур ещё не запускался.",
    "NOT_IN_CONTOUR": "Привязки нет в составе контура, сделок по ней не было.",
    "NO_TRADES": "Закрытых сделок нет.",
    "NO_TRADES_IN_PERIOD": "За выбранный период закрытых сделок нет.",
    "NO_BINDINGS": "У стратегии нет привязок в справочнике.",
    JOURNAL_UNAVAILABLE: "Журнал не читается.",
}
# Причина ступени стратегии из причин её привязок: первая по этому порядку.
_POOLED_REASON = ("NO_TRADES_IN_PERIOD", "NO_TRADES", "RUN_ACTIVE", "NOT_IN_CONTOUR", "NO_RUNS", "NO_JOURNAL")
_JOURNAL_OK, _JOURNAL_MISSING = "ok", "missing"


def _error(status: HTTPStatus, code: str, detail: str):
    from src.bot.catalog_view import CatalogViewError

    return CatalogViewError(status, code, detail)


@dataclass(frozen=True)
class Window:
    """Период статистики ``[lower, upper)`` по ``closed_at``; ``None`` — без границы."""

    lower: datetime | None = None
    upper: datetime | None = None

    @property
    def bounded(self) -> bool:
        return self.lower is not None or self.upper is not None

    def payload(self) -> dict:
        return {"from": _iso(self.lower), "to": _iso(self.upper)}

    def query(self) -> dict[str, str]:
        return {key: value for key, value in self.payload().items() if value is not None}


def parse_query(query: Mapping[str, list[str]], allowed: tuple[str, ...]) -> tuple[Window, str | None]:
    """``from``/``to`` (ISO 8601 с зоной) и ``run``; неизвестный параметр или плохое значение — ``400``."""
    unknown = sorted(set(query) - set(allowed))
    if unknown:
        raise _bad(f"Неизвестные параметры: {', '.join(unknown)}; допустимые: {', '.join(allowed)}.")
    for key, values in query.items():
        if len(values) != 1 or not values[0].strip():
            raise _bad(f"{key} — одно непустое значение.")
    lower, upper = _moment(query, "from"), _moment(query, "to")
    if lower is not None and upper is not None and lower >= upper:
        raise _bad("from должен быть раньше to.")
    run = query["run"][0].strip() if "run" in query else None
    return Window(lower, upper), run


_ABSENT = object()


@dataclass
class _Stage:
    """Ступень одной привязки или стратегии до вывода."""

    stage: str
    title: str
    status: str
    reason: str | None = None
    trades: list[TradeOutcome] = field(default_factory=list)
    period: tuple[datetime | None, datetime | None] | None = None
    run: str | None = None
    member: str | None = None
    open_trades: int | None = None
    links: dict = field(default_factory=dict)
    bindings: int | None = None
    # Правило отключения у ступени контура вида «счёт» (add-launch-guard): ``Drift``, ``None`` — правила нет;
    # ``_ABSENT`` — у ступени поля нет.
    drift: object = _ABSENT

    def payload(self) -> dict:
        computed = None if self.status == UNAVAILABLE else trade_stats(self.trades)
        result = {
            "stage": self.stage, "title": self.title, "status": self.status,
            "reason": None if self.reason is None else {"code": self.reason, "text": REASONS[self.reason]},
            "period": None if self.period is None else {"from": _iso(self.period[0]), "to": _iso(self.period[1])},
            "run": self.run, "member": self.member, "open_trades": self.open_trades,
            "stats": None if computed is None else computed.summary(),
            "curve": None if computed is None else computed.curve(),
        }
        if self.bindings is not None:
            result["bindings"] = self.bindings
        if self.drift is not _ABSENT:
            result["drift"] = self.drift
        return {**result, "_links": views.links(**self.links)}

    def brief(self) -> dict:
        return {"stage": self.stage, "status": self.status, "run": self.run,
                "brief": None if self.status == UNAVAILABLE else trade_stats(self.trades).brief()}


@dataclass(frozen=True)
class _Contour:
    """Журнал контура для ступеней: ``journal`` — ``ok``/``missing``/``unavailable``."""

    key: str
    title: str
    base: str
    journal: str
    outcomes: object | None


class BindingStats:
    """Статистика по ступеням: ``history`` — очередь прогонов (``HistoryRuns``) или ``None``, ``trading`` — контур
    → ``ContourTrades`` в порядке ступеней, ``titles`` — названия контуров."""

    def __init__(self, *, trading: Mapping, titles: Mapping[str, str], history=None,
                 drift: Callable[[str], Mapping[str, dict | None] | None] | None = None) -> None:
        self._trading = trading
        self._titles = titles
        self._history = history
        # Правила отключения участников (add-launch-guard): контур → {привязка: правило}; ``None`` — контур не «счёт».
        self._drift = drift or (lambda contour: None)

    # --- база правила отключения ----------------------------------------------
    def drift_baseline(self, binding_id: str, run_id: str | None = None) -> tuple[dict | None, str | None]:
        """База правила отключения при запуске (add-launch-guard, решение 4): заданный прогон привязки или главный
        (без периода). Ответ — ``(база или None, причина отказа или None)``: отказ — только за заданный прогон."""
        own = [run for run in self._runs([binding_id]).runs if binding_id in run.bindings]
        if run_id is None:
            run_id = _main_run(own, binding_id, Window())
            if run_id is None:
                return None, None
        run = next((item for item in own if item.run_id == run_id), None)
        if run is None or run.unavailable:
            return None, f"Прогон {run_id} не прогон этой привязки, не завершён или его журнал не читается."
        return drift_baseline(run.run_id, run.start, run.end, _run_trades(run, binding_id)[0]), None

    # --- привязка ------------------------------------------------------------
    def binding(self, binding_id: str, card: dict, where: Mapping[str, dict], query) -> dict:
        """Паспорт привязки: ``card`` — карточка справочника, ``where`` — «где торгуется» по контурам."""
        window, chosen = parse_query(query, ("from", "to", "run"))
        runs = self._runs([binding_id])
        own = [run for run in runs.runs if binding_id in run.bindings]
        if chosen is not None and chosen not in {run.run_id for run in own}:
            raise _error(HTTPStatus.NOT_FOUND, "NOT_FOUND",
                         f"Прогона {chosen!r} среди завершённых прогонов привязки {binding_id!r} нет.")
        main = _main_run(own, binding_id, window)
        selected = chosen if chosen is not None else main
        stages = [self._history_stage(binding_id, own, selected, binding_id in runs.active, window,
                                      chosen=chosen is not None),
                  *self._contour_stages(binding_id, self._contours([binding_id]), where, window)]
        href = views.CATALOG_BINDINGS + f"/{binding_id}"
        return {
            "binding": card, "window": window.payload(), "min_trades": MIN_TRADES, "currency": CURRENCY,
            "stages": [stage.payload() for stage in stages],
            "runs": [_run_entry(run, binding_id, window, main, selected) for run in own],
            "_links": views.links(self=_href(href + "/stats", window.query() | ({"run": chosen} if chosen else {})),
                                  binding=href, strategy=strategy_href(card["strategy"]), catalog=views.CATALOG),
        }

    # --- стратегия -----------------------------------------------------------
    def strategy(self, entry: dict, items: Sequence, where: Mapping[str, Mapping[str, dict]], query) -> dict:
        """Сводка стратегии: ``entry`` — ``name``/``title``/``style``, ``items`` — её привязки справочника."""
        window, _ = parse_query(query, ("from", "to"))
        ids = [item.binding_id for item in items]
        runs = self._runs(ids) if ids else None
        contours = self._contours(ids)
        per_binding: list[tuple[object, list[_Stage]]] = []
        for item in items:
            own = [run for run in runs.runs if item.binding_id in run.bindings]
            history = self._history_stage(item.binding_id, own, _main_run(own, item.binding_id, window),
                                          item.binding_id in runs.active, window)
            per_binding.append((item, [history, *self._contour_stages(item.binding_id, contours,
                                                                      where[item.binding_id], window)]))
        titles = [(HISTORY, HISTORY_TITLE)] + [(contour.key, contour.title) for contour in contours]
        if per_binding:
            stages = [_pooled([stages[index] for _, stages in per_binding]) for index in range(len(titles))]
        else:
            stages = [_Stage(key, title, EMPTY, "NO_BINDINGS", bindings=0) for key, title in titles]
        for stage, contour in zip(stages[1:], contours, strict=True):
            stage.links = _contour_links(contour)
        name = entry["name"]
        return {
            "strategy": entry, "window": window.payload(), "min_trades": MIN_TRADES, "currency": CURRENCY,
            "stages": [stage.payload() for stage in stages],
            "bindings": [{"id": item.binding_id, "instrument": {"type": item.instrument_type, "key": item.instrument_key},
                          "timeframe": item.timeframe, "filter": item.filter_profile, "management": item.management,
                          "status": item.status, "stages": [stage.brief() for stage in own_stages],
                          "_links": views.links(stats=binding_stats_href(item.binding_id))}
                         for item, own_stages in per_binding],
            "_links": views.links(self=_href(strategy_href(name), window.query()), parts=views.CATALOG_PARTS,
                                  bindings=_href(views.CATALOG_BINDINGS, {"strategy": name})),
        }

    # --- источники -----------------------------------------------------------
    def _runs(self, ids: Sequence[str]):
        from src.assembly.history_runs import BindingRuns

        return BindingRuns(runs=[], active=set()) if self._history is None else self._history.binding_runs(ids)

    def _contours(self, ids: Sequence[str]) -> list[_Contour]:
        """Исходы сделок привязок по журналу каждого контура — одно чтение на контур."""
        from src.bot.trades_view import TradesError

        result = []
        for key, trading in self._trading.items():
            if not ids:   # у стратегии без привязок журналы не читаются: нужны только названия ступеней
                result.append(_Contour(key, self._titles.get(key, key), trading.base, _JOURNAL_MISSING, None))
                continue
            try:
                outcomes = trading.outcomes(ids)
                journal = _JOURNAL_OK if outcomes is not None else _JOURNAL_MISSING
            except TradesError:
                outcomes, journal = None, UNAVAILABLE
            result.append(_Contour(key, self._titles.get(key, key), trading.base, journal, outcomes))
        return result

    # --- ступени -------------------------------------------------------------
    def _history_stage(self, binding_id: str, runs: list, selected: str | None, active: bool,
                       window: Window, chosen: bool = False) -> _Stage:
        """``chosen`` — прогон задан запросом: «нет сделок в периоде» судится только по нему."""
        run = next((item for item in runs if item.run_id == selected), None)
        if run is None:
            if runs:   # прогоны есть, но ни один журнал не читается
                return _Stage(HISTORY, HISTORY_TITLE, UNAVAILABLE, JOURNAL_UNAVAILABLE)
            return _Stage(HISTORY, HISTORY_TITLE, EMPTY, "RUN_ACTIVE" if active else "NO_RUNS")
        links = {"stats": views.stats_href(run.run_id, binding_id)}
        if run.unavailable:
            return _Stage(HISTORY, HISTORY_TITLE, UNAVAILABLE, JOURNAL_UNAVAILABLE, run=run.run_id, links=links)
        closed, opened = _run_trades(run, binding_id)
        trades = within(closed, window.lower, window.upper)
        candidates = [run] if chosen else [item for item in runs if not item.unavailable]
        outside = window.bounded and any(_run_trades(item, binding_id)[0] for item in candidates)
        return _Stage(HISTORY, HISTORY_TITLE, OK if trades else EMPTY,
                      None if trades else ("NO_TRADES_IN_PERIOD" if outside else "NO_TRADES"),
                      trades=trades, period=_clip(run.start, run.end, window), run=run.run_id,
                      open_trades=opened, links=links)

    def _contour_stages(self, binding_id: str, contours: list[_Contour], where: Mapping[str, dict],
                        window: Window) -> list[_Stage]:
        stages = []
        for contour in contours:
            info = where.get(contour.key, {})
            member = info.get("member")
            opened = None if info.get("open") is None else (info.get("open") or 0) + (info.get("pending") or 0)
            links = _contour_links(contour)
            if contour.journal == UNAVAILABLE:
                stages.append(_Stage(contour.key, contour.title, UNAVAILABLE, JOURNAL_UNAVAILABLE, member=member,
                                     open_trades=None, links=links, drift=self._stage_drift(contour, binding_id, ())))
                continue
            if contour.journal == _JOURNAL_MISSING:
                stages.append(_Stage(contour.key, contour.title, EMPTY, "NO_JOURNAL", member=member,
                                     open_trades=opened, links=links, drift=self._stage_drift(contour, binding_id, ())))
                continue
            closed = contour.outcomes.closed.get(binding_id, [])
            drift = self._stage_drift(contour, binding_id, closed)
            trades = within(closed, window.lower, window.upper)
            if trades:
                reason = None
            elif closed:
                reason = "NO_TRADES_IN_PERIOD"
            elif member is None and not opened:
                reason = "NOT_IN_CONTOUR"
            else:
                reason = "NO_TRADES"
            stages.append(_Stage(contour.key, contour.title, OK if trades else EMPTY, reason, trades=trades,
                                 period=_span(trades), member=member, open_trades=opened, links=links, drift=drift))
        return stages

    def _stage_drift(self, contour: _Contour, binding_id: str, closed) -> object:
        """``drift`` ступени: у контура вида «счёт» — правило участника по всем его сделкам с ``since`` (период
        статистики не урезает), ``None`` — правила нет; у остальных контуров поля нет."""
        rules = self._drift(contour.key)
        if rules is None:
            return _ABSENT
        rule = rules.get(binding_id)
        if rule is None:
            return None
        return drift_check(rule, None if contour.journal == UNAVAILABLE else closed, drift_place(contour.title))


# --- выбор прогона ------------------------------------------------------------
def _run_trades(run, binding_id: str) -> tuple[list[TradeOutcome], int]:
    if run.outcomes is None:
        return [], 0
    return list(run.outcomes.closed.get(binding_id, ())), run.outcomes.open.get(binding_id, 0)


def _main_run(runs: list, binding_id: str, window: Window) -> str | None:
    """Главный прогон: больше всего закрытых сделок с R в периоде, при равенстве — новее; нечитаемые — нет.

    Отложенная проверка (add-history-series) главной не становится, пока у привязки есть прогон подбора: она —
    проверка вне выборки, а не подбор; только отложенные — главный среди них.
    """
    best, best_key = None, None
    for run in runs:
        if run.unavailable:
            continue
        trades = within(_run_trades(run, binding_id)[0], window.lower, window.upper)
        key = (not getattr(run, "holdout", False), sum(item.result_r is not None for item in trades), run.run_id)
        if best_key is None or key > best_key:
            best, best_key = run.run_id, key
    return best


def _run_entry(run, binding_id: str, window: Window, main: str | None, selected: str | None) -> dict:
    closed, opened = _run_trades(run, binding_id)
    return {
        "id": run.run_id, "state": run.state,
        "period": {"from": _iso(run.start), "to": _iso(run.end)}, "finished_at": run.finished_at,
        "main": run.run_id == main, "selected": run.run_id == selected,
        "series": run.series, "holdout": run.holdout,
        "binding": run.bindings.get(binding_id), "open_at_end": opened,
        "brief": None if run.unavailable else trade_stats(within(closed, window.lower, window.upper)).brief(),
        "_links": views.links(stats=views.stats_href(run.run_id, binding_id), run=views.run_href(run.run_id)),
    }


# --- ступень стратегии --------------------------------------------------------
def _pooled(stages: list[_Stage]) -> _Stage:
    """Ступень стратегии из ступеней её привязок: сделки вместе, нечитаемые привязки пропускаются."""
    first = stages[0]
    readable = [stage for stage in stages if stage.status != UNAVAILABLE]
    if not readable:
        return _Stage(first.stage, first.title, UNAVAILABLE, JOURNAL_UNAVAILABLE, bindings=0)
    trades = [trade for stage in readable for trade in stage.trades]
    reason = None
    if not trades:
        reasons = {stage.reason for stage in readable}
        reason = next(code for code in _POOLED_REASON if code in reasons)
    periods = [stage.period for stage in readable if stage.period is not None]
    opened = [stage.open_trades for stage in readable if stage.open_trades is not None]
    return _Stage(first.stage, first.title, OK if trades else EMPTY, reason, trades=trades,
                  period=(min(_dates(item[0] for item in periods), default=None),
                          max(_dates(item[1] for item in periods), default=None)) if periods else None,
                  open_trades=sum(opened) if opened else None,
                  bindings=sum(1 for stage in readable if stage.trades))


def _dates(values) -> list[datetime]:
    return [value for value in values if value is not None]


# --- мелочи -------------------------------------------------------------------
def binding_stats_href(binding_id: str) -> str:
    return f"{views.CATALOG_BINDINGS}/{binding_id}/stats"


def strategy_href(name: str) -> str:
    return f"{views.CATALOG_STRATEGIES}/{name}/stats"


def _contour_links(contour: _Contour) -> dict:
    return {"trades": contour.base + "/trades", "performance": contour.base + "/performance"}


def _href(path: str, query: Mapping[str, str]) -> str:
    return path + (f"?{urlencode(dict(query), safe=':')}" if query else "")


def _span(trades: list[TradeOutcome]) -> tuple[datetime, datetime] | None:
    if not trades:
        return None
    return min(item.opened_at for item in trades), max(item.closed_at for item in trades)


def _clip(start: datetime | None, end: datetime | None, window: Window) -> tuple | None:
    """Диапазон прогона, урезанный периодом статистики."""
    if start is None and end is None:
        return None
    if window.lower is not None and (start is None or start < window.lower):
        start = window.lower
    if window.upper is not None and (end is None or end > window.upper):
        end = window.upper
    if start is not None and end is not None and start >= end:   # прогон целиком вне периода
        return None
    return start, end


def _moment(query: Mapping[str, list[str]], key: str) -> datetime | None:
    raw = (query.get(key) or [None])[0]
    if raw is None:
        return None
    try:
        moment = datetime.fromisoformat(raw.strip().replace("Z", "+00:00"))
    except ValueError:
        moment = None
    if moment is None or moment.tzinfo is None:
        raise _bad(f"{key} — момент ISO 8601 с зоной, например 2026-10-31T16:00:00Z.")
    return moment.astimezone(timezone.utc)


def _bad(detail: str):
    return _error(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", detail)


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat().replace("+00:00", "Z")
