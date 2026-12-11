"""Предпроверка кластерных баров прогона по покрытию эмулятора (add-cluster-bars-feed, design 9).

Для каждой пары «инструмент × ТФ привязки», чьей стратегии нужны кластерные бары,
спрашивается ``GET /api/v1/cluster-bars/coverage`` на снимке прогона: нет покрытия,
нет баров или период вне импортированных окон — проблема (прогон невозможен);
``final_through`` раньше конца, плохое качество и метки ``NONE`` — заметки.
Пары без потребности не проверяются.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Callable, Iterable, Mapping

import pandas as pd

from src.clusters.bars import TIMEFRAMES
from src.clusters.bars_view import cluster_bar_pairs
from src.data.timeutil import to_naive


@dataclass(frozen=True)
class ClusterBarTarget:
    """Что проверить: имя для людей, ТФ, UID пары и период (у цепочки — участок контракта)."""

    name: str
    timeframe: str
    uid: str | None
    start: datetime
    end: datetime


def _name(instrument) -> str:
    short = getattr(instrument, "short_name", None)
    if short:
        return str(short)
    return str(instrument.ticker) if getattr(instrument, "instrument_type", "") == "share" else "контракт не указан"


def cluster_bar_targets(instruments, share_strategies: Mapping, future_strategies: Mapping, *, start, end,
                        selection=None, needs: Callable[[str], Iterable[str]] | None = None,
                        uid_for: Callable[[object], str | None] | None = None) -> list[ClusterBarTarget]:
    """Пары с потребностью: фиксированные инструменты — на весь период, контракты цепочки — на свои участки.

    ``uid_for`` — UID фиксированного инструмента без UID в карточке (акции истории: карточка из справочника без
    UID, адрес у эмулятора находится по тикеру, КБ9); без него такой инструмент остаётся без UID.
    """
    kwargs = {} if needs is None else {"needs": needs}
    lower, upper = to_naive(start).to_pydatetime(), to_naive(end).to_pydatetime()
    fixed = selection.fixed if selection is not None and getattr(selection, "families", ()) else instruments

    def uid(instrument) -> str | None:
        value = getattr(instrument, "uid", None)
        return value if value or uid_for is None else uid_for(instrument)

    targets = [ClusterBarTarget(_name(instrument), timeframe, uid(instrument), lower, upper)
               for instrument, timeframe in cluster_bar_pairs(fixed, share_strategies, future_strategies, **kwargs)]
    if selection is not None and getattr(selection, "families", ()):
        for chain in selection.chains:
            for segment in chain:
                card = segment.card
                contract = SimpleNamespace(ticker=card.ticker, instrument_type="future", uid=card.uid,
                                           short_name=card.short_name, family=getattr(card, "family", None))
                for _, timeframe in cluster_bar_pairs([contract], share_strategies, future_strategies, **kwargs):
                    targets.append(ClusterBarTarget(_name(contract), timeframe, card.uid,
                                                    to_naive(segment.start).to_pydatetime(),
                                                    to_naive(segment.end).to_pydatetime()))
    return targets


def _moment(value) -> datetime | None:
    if not value:
        return None
    try:
        return to_naive(pd.Timestamp(value)).to_pydatetime()
    except (TypeError, ValueError):
        return None


def uncovered(windows, start: datetime, end: datetime, tolerance: timedelta) -> list[tuple[datetime, datetime]]:
    """Отрезки ``[start, end]``, не покрытые окнами импорта; разрывы короче ``tolerance`` не считаются."""
    spans = sorted((lo, hi) for lo, hi in ((_moment(w.get("from")), _moment(w.get("to")))
                                           for w in windows or () if isinstance(w, Mapping))
                   if lo is not None and hi is not None and hi >= lo)
    gaps, cursor = [], start
    for lo, hi in spans:
        if hi < cursor:
            continue
        if lo > cursor and lo - cursor > tolerance:
            gaps.append((cursor, min(lo, end)))
        cursor = max(cursor, hi)
        if cursor >= end:
            break
    if end - cursor > tolerance:
        gaps.append((cursor, end))
    return [(lo, hi) for lo, hi in gaps if lo < end]


def _stamp(value: datetime) -> str:
    return f"{value:%Y-%m-%d %H:%M}"


def check_cluster_bars(targets: Iterable[ClusterBarTarget], coverage, *, classifier_version: str,
                       snapshot_generation: int | None = None):
    """Проверить покрытие: ``(проблемы, заметки, сводка для отчёта или None)``.

    ``coverage(instrument_id, timeframe, classifier_version, start, end)`` — ответ ``/cluster-bars/coverage``.
    """
    targets = list(targets)
    if not targets:
        return (), (), None
    problems, notes, pairs = [], [], []
    for target in targets:
        label = f"кластерные бары {target.name} {target.timeframe} ({classifier_version})"
        if target.timeframe not in TIMEFRAMES:
            problems.append(f"{label}: ClusterSource не строит бары таймфрейма {target.timeframe}")
            continue
        if not target.uid:
            problems.append(f"{label}: у инструмента нет UID — бары эмулятора не найти")
            continue
        try:
            data = coverage(instrument_id=target.uid, timeframe=target.timeframe,
                            classifier_version=classifier_version, start=target.start, end=target.end)
        except Exception as exc:  # noqa: BLE001 — причина уходит в отчёт проверки
            code = getattr(exc, "code", None) or type(exc).__name__
            problems.append(f"{label}: эмулятор не отдал покрытие кластерных баров ({code})")
            continue
        count = int(data.get("count") or 0)
        final_through = _moment(data.get("final_through"))
        pairs.append({"instrument": target.name, "timeframe": target.timeframe, "count": count,
                      "final_through": None if final_through is None else final_through.isoformat() + "Z",
                      "preliminary": int(data.get("preliminary") or 0),
                      "quality_not_ok": int(data.get("quality_not_ok") or 0),
                      "labels_none": int(data.get("labels_none") or 0)})
        if not data.get("cs_instruments") or count == 0:
            problems.append(f"{label}: кластерных баров нет за {_stamp(target.start)} — {_stamp(target.end)}")
            continue
        period = TIMEFRAMES[target.timeframe]
        last_open = max(target.start, target.end - period)
        gaps = uncovered(data.get("imported"), target.start, last_open, period)
        if gaps:
            spans = ", ".join(f"с {_stamp(lo)} по {_stamp(hi)}" for lo, hi in gaps)
            problems.append(f"{label}: не импортированы {spans}")
            continue
        if final_through is None or final_through < last_open:
            since = "весь период" if final_through is None or final_through <= target.start \
                else f"после {_stamp(final_through)}"
            notes.append(f"{label}: {since} бары preliminary — живая торговля видела бы preliminary, "
                         "прогон видит то, что в снимке")
        bad = int(data.get("quality_not_ok") or 0)
        empty = int(data.get("labels_none") or 0)
        if bad or empty:
            notes.append(f"{label}: баров {count}, качество не ok — {bad} ({bad / count:.0%}), "
                         f"метка NONE — {empty} ({empty / count:.0%})")
    summary = {"classifier_version": classifier_version, "snapshot_generation": snapshot_generation,
               "pairs": pairs}
    return tuple(problems), tuple(notes), summary
