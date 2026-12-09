"""Сигналы привязки на ступени и их судьба (add-decision-trace-api): «Расчёты и решения» паспорта.

Ступень — «История» (главный прогон по правилу ``trade-stats`` или заданный ``run``) или контур робота; сигналы —
по трассам журнала ступени (``src.bot.decision_trace``), новые первыми. Ступень без сигналов — ``empty`` с причиной,
нечитаемый журнал — ``unavailable``. Модуль без HTTP: маршрут — ``src.bot.catalog_view``.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime
from http import HTTPStatus
from typing import Mapping

from src.bot import control_views as views
from src.bot.binding_stats import (
    EMPTY, HISTORY, HISTORY_TITLE, JOURNAL_UNAVAILABLE, OK, UNAVAILABLE, Window, _bad, _error, _href, _iso,
    _main_run, binding_stats_href, parse_query,
)
from src.bot.decision_trace import OUTCOMES, TraceReader

PARAMETERS = ("stage", "run", "from", "to", "outcome", "limit")
LIMIT_DEFAULT, LIMIT_MAX = 50, 500
REASONS = {
    "NO_RUNS": "Прогонов истории с этой привязкой нет.",
    "RUN_ACTIVE": "Прогон с этой привязкой ещё идёт: сигналы будут после его завершения.",
    "NO_JOURNAL": "Контур ещё не запускался.",
    "NOT_IN_CONTOUR": "Привязки нет в составе контура, сигналов по ней не было.",
    "NO_SIGNALS": "Сигналов нет.",
    "NO_SIGNALS_IN_PERIOD": "За выбранный период сигналов нет.",
    JOURNAL_UNAVAILABLE: "Журнал не читается.",
}


def binding_signals(*, binding_id: str, card: dict, where: Mapping[str, dict], trading: Mapping,
                    titles: Mapping[str, str], history, query: Mapping[str, list[str]]) -> dict:
    """``BindingSignals`` привязки: ``card`` — карточка справочника, ``where`` — «где торгуется» по контурам,
    ``trading`` — контур → ``ContourTrades``, ``history`` — очередь прогонов (``HistoryRuns``) или ``None``."""
    window, chosen = parse_query(query, PARAMETERS)
    stage = _one(query, "stage") or HISTORY
    if stage != HISTORY and stage not in trading:
        raise _bad(f"stage — {', '.join((HISTORY, *trading))}.")
    if chosen is not None and stage != HISTORY:
        raise _bad("run — только у stage=history.")
    outcome = _one(query, "outcome")
    if outcome is not None and outcome not in OUTCOMES:
        raise _bad(f"outcome — {', '.join(OUTCOMES)}.")
    limit = _limit(query)
    head = {"binding": {"id": binding_id, "strategy": card.get("strategy"), "timeframe": card.get("timeframe")},
            "stage": stage, "title": HISTORY_TITLE if stage == HISTORY else titles.get(stage, stage),
            "window": window.payload()}
    params = {**window.query(), **({"stage": stage} if "stage" in query else {}),
              **({"run": chosen} if chosen else {}), **({"outcome": outcome} if outcome else {}),
              **({"limit": str(limit)} if "limit" in query else {})}
    href = f"{views.CATALOG_BINDINGS}/{binding_id}"
    links = {"self": _href(href + "/signals", params), "binding": href, "stats": binding_stats_href(binding_id)}

    run = None
    if stage == HISTORY:
        runs = _runs(history, binding_id)
        own = [item for item in runs.runs if binding_id in item.bindings]
        if chosen is not None and chosen not in {item.run_id for item in own}:
            raise _error(HTTPStatus.NOT_FOUND, "NOT_FOUND",
                         f"Прогона {chosen!r} среди завершённых прогонов привязки {binding_id!r} нет.")
        run = chosen if chosen is not None else _main_run(own, binding_id, Window())
        if run is None:
            if own:   # прогоны есть, но ни один журнал не читается
                return _empty(head, None, UNAVAILABLE, JOURNAL_UNAVAILABLE, links)
            return _empty(head, None, EMPTY, "RUN_ACTIVE" if binding_id in runs.active else "NO_RUNS", links)
        path, base = history.journal_path(run), views.run_href(run)
    else:
        contour = trading[stage]
        path, base = contour.journal_path(), contour.base

    from src.bot.trades_view import TradesError, _Snapshot, _unavailable

    try:
        with _Snapshot(path, lambda assignment_id, trade_id: {"id": assignment_id}) as journal:
            if journal is None:
                return _empty(head, run, EMPTY, "NO_SIGNALS" if stage == HISTORY else "NO_JOURNAL", links)
            try:
                reader = TraceReader(journal, base=base, stage=stage, run=run)
                every = reader.signals(binding_id)
                inside = [item for item in every if _within(item["at"], window)]
                counts = {"total": len(inside), **{code: 0 for code in OUTCOMES}}
                for item in inside:
                    counts[item["fate"].code] += 1
                chosen_items = [item for item in inside if outcome is None or item["fate"].code == outcome]
                page = chosen_items[:limit]
                if page:
                    edge = page[-1]["at"]
                    page += [item for item in chosen_items[limit:] if item["at"] == edge]
                items = [reader.summary(item) for item in page]
            except sqlite3.Error as exc:
                raise _unavailable(exc) from None
    except TradesError:
        return _empty(head, run, UNAVAILABLE, JOURNAL_UNAVAILABLE, links)
    if len(chosen_items) > len(page) and page and page[-1]["at"] is not None:
        links["earlier"] = _href(href + "/signals", {**params, "to": _iso(page[-1]["at"])})
    if inside:
        status, reason = OK, None
    elif every:
        status, reason = EMPTY, "NO_SIGNALS_IN_PERIOD"
    else:
        info = where.get(stage, {})
        idle = stage != HISTORY and info.get("member") is None and not (info.get("open") or info.get("pending"))
        status, reason = EMPTY, "NOT_IN_CONTOUR" if idle else "NO_SIGNALS"
    return {**head, "status": status, "reason": _reason(reason), "run": run, "counts": counts, "items": items,
            "_links": views.links(**links)}


def _empty(head: dict, run: str | None, status: str, reason: str, links: dict) -> dict:
    counts = None if status == UNAVAILABLE else {"total": 0, **{code: 0 for code in OUTCOMES}}
    return {**head, "status": status, "reason": _reason(reason), "run": run, "counts": counts, "items": [],
            "_links": views.links(**links)}


def _reason(code: str | None) -> dict | None:
    return None if code is None else {"code": code, "text": REASONS[code]}


def _runs(history, binding_id: str):
    from src.assembly.history_runs import BindingRuns

    return BindingRuns(runs=[], active=set()) if history is None else history.binding_runs([binding_id])


def _within(moment: datetime | None, window: Window) -> bool:
    if moment is None:
        return not window.bounded
    return (window.lower is None or moment >= window.lower) and (window.upper is None or moment < window.upper)


def _one(query: Mapping[str, list[str]], key: str) -> str | None:
    values = query.get(key)
    return None if not values else values[0].strip()


def _limit(query: Mapping[str, list[str]]) -> int:
    raw = _one(query, "limit")
    if raw is None:
        return LIMIT_DEFAULT
    try:
        value = int(raw)
    except ValueError:
        value = 0
    if not 1 <= value <= LIMIT_MAX:
        raise _bad(f"limit — целое от 1 до {LIMIT_MAX}.")
    return value
