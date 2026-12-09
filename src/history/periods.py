"""Тронутые периоды инструмента и отложенная проверка (add-history-series, design.md решения 3–5).

Попытка — пара «прогон × привязка» на инструменте с периодом прогона ``[from, to)`` из запроса. Период тронут
для инструмента, если его захватила хоть одна попытка прогона, результат которого оператор видел или увидит
(ждущий, идущий, завершённый, остановленный с отчётом), — независимо от стратегии и состава привязки.

Считается по журналу прогонов (``history_runs``) и, у прогонов без связок постановки, по связкам отчёта —
без журналов сделок. Функции чистые: строки журнала и чтение отчёта приходят снаружи.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Callable, Iterable

from src.assembly.core_state import (
    RUN_FINISHED, RUN_QUEUED, RUN_RUNNING, RUN_STARTING, RUN_STOPPED, RUN_STOPPING,
)

# Прогоны, которые трогают период: их результат оператор видел или увидит.
TOUCHING = (RUN_QUEUED, RUN_STARTING, RUN_RUNNING, RUN_STOPPING, RUN_FINISHED, RUN_STOPPED)
RUN_PREFIX = "history-"
ALL_TOKEN = "ALL"
TOUCHED_BY_LIMIT = 20
MSK = timezone(timedelta(hours=3))


@dataclass(frozen=True)
class Attempt:
    run: str                       # ``id`` прогона в API (без префикса)
    binding: dict | None           # ``{id, strategy, timeframe}``; ``None`` — прогон до 2.13.0 без связок
    start: datetime
    end: datetime
    state: str
    series: str | None
    holdout: bool
    accepted_at: str

    def payload(self) -> dict:
        return {"run": self.run, "binding": self.binding, "from": iso(self.start), "to": iso(self.end),
                "state": self.state, "series": self.series, "holdout": self.holdout}

    def overlaps(self, start: datetime, end: datetime) -> bool:
        return self.start < end and self.end > start


def iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def request_moment(text: object) -> datetime | None:
    """Граница из ``request`` прогона (``ГГГГ-ММ-ДД ЧЧ:ММ``, UTC) → время с поясом."""
    try:
        return datetime.strptime(str(text), "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def instrument_key(label: object) -> str:
    """Инструмент связки → ключ сравнения: код семейства или тикер; контракт ``BR-1.27`` — семейство ``BR``."""
    return str(label or "").split("-", 1)[0].strip().casefold()


def run_attempts(run, instrument: str, report_bindings: Callable[[object], list | None]) -> list[Attempt]:
    """Попытки одного прогона на инструменте; прогон не трогает (упал, отменён, прерван) — пусто."""
    if run.state not in TOUCHING:
        return []
    start, end = request_moment((run.request or {}).get("from")), request_moment((run.request or {}).get("to"))
    if start is None or end is None or end <= start:
        return []
    wanted = instrument_key(instrument)
    run_id = run.run_id.removeprefix(RUN_PREFIX)
    common = {"start": start, "end": end, "state": run.state, "series": getattr(run, "series", None),
              "holdout": getattr(run, "holdout", None) is not None, "accepted_at": run.accepted_at}
    rows = run.bindings or report_bindings(run)
    if rows:
        return [Attempt(run_id, {"id": str(row.get("id")), "strategy": str(row.get("strategy")),
                                 "timeframe": str(row.get("timeframe"))}, **common)
                for row in rows if isinstance(row, dict) and instrument_key(row.get("instrument")) == wanted]
    tokens = [str(item) for item in (run.request or {}).get("instruments") or ()]
    if any(token.upper() == ALL_TOKEN for token in tokens):
        return []           # «все инструменты» без связок: состав неизвестен
    return [Attempt(run_id, None, **common)] if any(instrument_key(token) == wanted for token in tokens) else []


def attempts(runs: Iterable, instrument: str, report_bindings: Callable[[object], list | None],
             exclude: str | None = None) -> list[Attempt]:
    """Попытки инструмента по всем прогонам, новые первыми; ``exclude`` — ``id`` прогона, который не в счёт."""
    found = [item for run in runs for item in run_attempts(run, instrument, report_bindings) if item.run != exclude]
    return sorted(found, key=lambda item: (item.accepted_at, item.run), reverse=True)


def touched(found: list[Attempt]) -> list[dict]:
    """Слитые пересекающиеся и смежные периоды попыток, по времени."""
    spans: list[dict] = []
    for item in sorted(found, key=lambda one: (one.start, one.end)):
        if spans and item.start <= spans[-1]["to"]:
            last = spans[-1]
            last["to"] = max(last["to"], item.end)
            last["runs"].add(item.run)
            last["attempts"] += 1
        else:
            spans.append({"from": item.start, "to": item.end, "runs": {item.run}, "attempts": 1})
    return [{"from": iso(span["from"]), "to": iso(span["to"]), "runs": len(span["runs"]),
             "attempts": span["attempts"]} for span in spans]


def untouched(spans: list[dict]) -> list[dict]:
    """Промежутки между тронутыми отрезками и открытые края."""
    if not spans:
        return [{"from": None, "to": None}]
    gaps = [{"from": None, "to": spans[0]["from"]}]
    gaps += [{"from": left["to"], "to": right["from"]} for left, right in zip(spans, spans[1:])]
    return gaps + [{"from": spans[-1]["to"], "to": None}]


def _msk_day(moment: datetime):
    return moment.astimezone(MSK).date()


def check(found: list[Attempt], start: datetime, end: datetime) -> dict:
    """Проверяемый период: сколько попыток и прогонов его захватили, сколько ровно его, чист ли он."""
    hit = [item for item in found if item.overlaps(start, end)]
    same = sum(_msk_day(item.start) == _msk_day(start) and _msk_day(item.end) == _msk_day(end) for item in hit)
    return {"from": iso(start), "to": iso(end), "runs": len({item.run for item in hit}), "attempts": len(hit),
            "same_period": same, "clean": not hit}


def holdout_mark(found: list[Attempt], start: datetime, end: datetime, now: datetime) -> dict:
    """Отметка отложенной проверки: чиста ли она и какие прогоны тронули период (до 20, новые первыми)."""
    runs: dict[str, dict] = {}
    for item in found:          # ``found`` — новые первыми
        if not item.overlaps(start, end):
            continue
        entry = runs.setdefault(item.run, {"run": item.run, "from": iso(item.start), "to": iso(item.end),
                                           "state": item.state, "bindings": []})
        if item.binding is not None and item.binding["id"] not in entry["bindings"]:
            entry["bindings"].append(item.binding["id"])
    touched_by = list(runs.values())
    return {"clean": not touched_by, "checked_at": iso(now), "touched_count": len(touched_by),
            "touched_by": touched_by[:TOUCHED_BY_LIMIT]}


def periods(runs: Iterable, instrument: str, report_bindings: Callable[[object], list | None],
            start: datetime | None = None, end: datetime | None = None) -> dict:
    """``HistoryPeriods`` без ``instrument`` и ``_links``: попытки, тронутые и нетронутые отрезки, проверка."""
    found = attempts(runs, instrument, report_bindings)
    spans = touched(found)
    return {"attempts": [item.payload() for item in found], "touched": spans, "untouched": untouched(spans),
            "check": None if start is None or end is None else check(found, start, end)}
