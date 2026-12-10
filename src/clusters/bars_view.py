"""Порт ``ClusterBarsView`` и крючок привязки для кластерных баров (add-cluster-bars-feed, design 4–8).

Контур получает бары только через порт службы ``MarketServices.cluster_bars()``:
ядро и процесс контура — по ``cluster-bars.sqlite3`` ядра, история — по эмулятору
на снимке прогона. Стратегии бар доходит колонками ``cluster_*`` кадра
(``ClusterBarInputs.enrich``); живой цикл откладывает расчёт текущего бара до его
прихода (``ClusterBarInputs.pending``). ``TradingBot`` знает только общий крючок.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Callable, Iterable, Mapping, Protocol

import pandas as pd

from src.clusters.bars import (
    BAR_FIELDS, MISSING, NEED, TIMEFRAMES, BarRejected, ClusterBar, ClusterBarLookup, ClusterBarState, from_contract,
)
from src.logging_setup import get_logger

log = get_logger(__name__)
UidResolver = Callable[[object], "str | None"]
STATE_COLUMN = "cluster_state"
# Колонки кадра: состояние и поля бара с префиксом cluster_ (design 5).
_EXTRA = ("revision", "classifier_version", "event_id", "secid", "uid", "quality_reasons")
COLUMNS = (STATE_COLUMN, *(f"cluster_{name}" for name in (*_EXTRA, *BAR_FIELDS)))


def utc(value) -> datetime:
    """Момент как aware UTC: робот хранит время naive-UTC (normalize-timezone-naive), контракт — с поясом."""
    stamp = pd.Timestamp(value)
    stamp = stamp.tz_localize("UTC") if stamp.tzinfo is None else stamp.tz_convert("UTC")
    return stamp.to_pydatetime()


def card_uid(instrument) -> str | None:
    uid = getattr(instrument, "uid", None)
    return uid if isinstance(uid, str) and uid else None


class ClusterBarsView(Protocol):
    """Только чтение: бар по (инструмент, ТФ, открытие), ряд баров за отрезок, момент последнего чтения потока."""

    classifier_version: str

    def bar(self, instrument, timeframe: str, open_time, *, as_of=None) -> ClusterBarLookup: ...

    def bars(self, instrument, timeframe: str, start, end, *, as_of=None) -> dict[datetime, ClusterBar]: ...

    def last_read_at(self) -> datetime | None: ...


class NoClusterBarsView:
    """Потока нет: всегда ``missing``, файлы не открываются."""

    def __init__(self, classifier_version: str = "bars-v1") -> None:
        self.classifier_version = classifier_version
        self.streaming = False

    def bar(self, instrument, timeframe, open_time, *, as_of=None) -> ClusterBarLookup:
        return MISSING

    def bars(self, instrument, timeframe, start, end, *, as_of=None) -> dict[datetime, ClusterBar]:
        return {}

    def last_read_at(self) -> datetime | None:
        return None


class StoreClusterBarsView:
    """Порт по ``cluster-bars.sqlite3`` ядра: у ядра — своё хранилище, у процесса контура — файл ядра на чтение."""

    streaming = True

    def __init__(self, store, classifier_version: str, *, uid_for: UidResolver = card_uid) -> None:
        self._store = store
        self.classifier_version = classifier_version
        self._uid_for = uid_for

    def _select(self, instrument, timeframe, start, end, as_of):
        return self._store.select(
            uid=self._uid_for(instrument), secid=getattr(instrument, "ticker", None) or None, timeframe=timeframe,
            classifier_version=self.classifier_version, start=utc(start), end=utc(end),
            as_of=None if as_of is None else utc(as_of))

    def bar(self, instrument, timeframe, open_time, *, as_of=None) -> ClusterBarLookup:
        found = self._select(instrument, timeframe, open_time, open_time, as_of)
        if not found:
            return MISSING
        bar, matched_by = next(iter(found.values()))
        return ClusterBarLookup(bar.state, bar, matched_by)

    def bars(self, instrument, timeframe, start, end, *, as_of=None) -> dict[datetime, ClusterBar]:
        return {moment: bar for moment, (bar, _) in self._select(instrument, timeframe, start, end, as_of).items()}

    def last_read_at(self) -> datetime | None:
        from src.clusters.store import parse_utc

        value = self._store.state("last_read_at")
        return None if value is None else parse_utc(value)


class EmulatorClusterBarsView:
    """История (design 7): бары эмулятора на снимке прогона, пара грузится один раз, видимость — по часам прогона."""

    streaming = False

    def __init__(self, provider, classifier_version: str, *, clock, start, end, depth: int,
                 uid_for: UidResolver = card_uid) -> None:
        self._provider = provider
        self.classifier_version = classifier_version
        self._clock = clock
        # Границы прогона разбираются при первой загрузке: сборка служб не зависит от их вида.
        self._start = start
        self._end = end
        self._depth = max(int(depth), 0)
        self._uid_for = uid_for
        self._loaded: dict[tuple[str, str], dict[datetime, ClusterBar]] = {}

    def _pair(self, instrument, timeframe) -> dict[datetime, ClusterBar]:
        uid = self._uid_for(instrument)
        if not uid or timeframe not in TIMEFRAMES:
            return {}
        key = (uid, timeframe)
        if key not in self._loaded:
            lower = utc(self._start) - TIMEFRAMES[timeframe] * self._depth
            with self._provider.client_context() as client:
                rows = client.cluster_bars(instrument_id=uid, timeframe=timeframe,
                                           classifier_version=self.classifier_version, from_=lower,
                                           to=utc(self._end))
            bars: dict[datetime, ClusterBar] = {}
            skipped = 0
            for row in rows:
                try:
                    bar = from_contract(row)
                except BarRejected:
                    skipped += 1
                    continue
                bars[bar.open_time] = bar
            if skipped:
                log.warning("Кластерные бары эмулятора: пропущено %d баров не по контракту (%s)", skipped, timeframe)
            self._loaded[key] = bars
        return self._loaded[key]

    def _visible(self, bar: ClusterBar, as_of) -> bool:
        return bar.close_time <= utc(self._clock.now() if as_of is None else as_of)

    def bar(self, instrument, timeframe, open_time, *, as_of=None) -> ClusterBarLookup:
        bar = self._pair(instrument, timeframe).get(utc(open_time))
        if bar is None or not self._visible(bar, as_of):
            return MISSING
        return ClusterBarLookup(bar.state, bar, "uid")

    def bars(self, instrument, timeframe, start, end, *, as_of=None) -> dict[datetime, ClusterBar]:
        lower, upper = utc(start), utc(end)
        return {moment: bar for moment, bar in self._pair(instrument, timeframe).items()
                if lower <= moment <= upper and self._visible(bar, as_of)}

    def last_read_at(self) -> datetime | None:
        return None


def _needs_of(name: str) -> frozenset[str]:
    from src.strategies.registry import strategy_needs

    try:
        return strategy_needs(name)
    except (ValueError, AttributeError):  # неизвестная стратегия или класс без описания — потребностей нет
        return frozenset()


def needs_cluster_bars(binding, needs: Callable[[str], Iterable[str]] | None = None) -> bool:
    """Стратегия привязки объявила потребность ``cluster_bars``; ``needs`` — реестр стратегий по умолчанию."""
    return NEED in set((needs or _needs_of)(binding.strategy))


def cluster_bar_pairs(instruments, share_strategies: Mapping, future_strategies: Mapping,
                      needs: Callable[[str], Iterable[str]] | None = None) -> tuple[tuple[object, str], ...]:
    """Пары (инструмент, ТФ привязки), чьей стратегии нужны кластерные бары (design 8)."""
    from src.history.preflight import instrument_assignments

    pairs, seen = [], set()
    for instrument in instruments:
        for assignment in instrument_assignments(instrument, share_strategies, future_strategies):
            key = (getattr(instrument, "ticker", None), getattr(instrument, "uid", None), assignment.timeframe)
            if key not in seen and needs_cluster_bars(assignment, needs):
                seen.add(key)
                pairs.append((instrument, assignment.timeframe))
    return tuple(pairs)


def _cell(bar: ClusterBar | None, column: str):
    if column == STATE_COLUMN:
        return ClusterBarState.MISSING.value if bar is None else bar.state.value
    if bar is None:
        return None
    value = getattr(bar, column.removeprefix("cluster_"))
    return ",".join(value) if isinstance(value, tuple) else value


class ClusterBarInputs:
    """Крючок данных привязки (orchestration «Дополнительные данные привязки») для кластерных баров."""

    def __init__(self, view: ClusterBarsView, *, wait_secs: int,
                 needs: Callable[[str], Iterable[str]] | None = None) -> None:
        self.view = view
        self._wait = timedelta(seconds=wait_secs)
        self._needs = needs
        # Параметры стратегии привязки (add-cluster-reversal-strategy): срок ожидания ``cluster_bar_wait_secs``.
        self._parameters: Callable[[object], Mapping | None] = lambda binding: None
        # Сигнальные свечи без кластерного бара по привязкам (отчёт прогона) и серия таких свечей подряд (журнал).
        self.missing: dict[str, int] = {}
        self.missing_candidates: dict[str, int] = {}
        self._last_bar: dict[str, datetime] = {}
        self._streak: dict[str, int] = {}

    def bind_parameters(self, parameters: Callable[[object], Mapping | None]) -> None:
        """Источник параметров стратегии привязки — снимок справочника бота (подхватывает правку на ходу)."""
        self._parameters = parameters

    def wait_for(self, binding) -> timedelta:
        """Срок ожидания бара привязки: ``cluster_bar_wait_secs`` профиля стратегии, иначе ``[cluster_bars]``."""
        try:
            parameters = self._parameters(binding) or {}
        except Exception:  # noqa: BLE001 — сбой источника параметров не мешает ждать по настройке
            parameters = {}
        value = parameters.get("cluster_bar_wait_secs")
        return self._wait if value is None else timedelta(seconds=int(value))

    def note_candidate(self, binding) -> None:
        """Пропуск ``cluster_bar_missing`` при сложившейся серии (стратегия выдала ``skip``)."""
        self.missing_candidates[binding.id] = self.missing_candidates.get(binding.id, 0) + 1

    def _note_last(self, instrument, binding, moment: datetime, bar: ClusterBar | None) -> None:
        """Учёт сигнальной свечи: нет бара — счётчик и ``WARNING`` в начале серии, бар снова есть — ``INFO``."""
        if self._last_bar.get(binding.id) == moment:
            return
        self._last_bar[binding.id] = moment
        name = getattr(instrument, "short_name", None) or "контракт не указан"
        if bar is None:
            self.missing[binding.id] = self.missing.get(binding.id, 0) + 1
            self._streak[binding.id] = self._streak.get(binding.id, 0) + 1
            if self._streak[binding.id] == 1:
                log.warning("Кластерного бара нет: %s %s, привязка %s — входа по свече нет (cluster_bar_missing)",
                            name, binding.timeframe, binding.id)
        elif self._streak.get(binding.id):
            log.info("Кластерные бары снова есть: %s %s, привязка %s — свечей без бара подряд: %d", name,
                     binding.timeframe, binding.id, self._streak.pop(binding.id))

    def needed(self, binding) -> bool:
        return needs_cluster_bars(binding, self._needs)

    def enrich(self, instrument, binding, frame: pd.DataFrame, as_of) -> pd.DataFrame:
        """Копия кадра с колонками ``cluster_*`` по ``open_time`` свечи; без потребности — тот же кадр."""
        if not self.needed(binding) or frame is None or frame.empty or "datetime" not in frame.columns:
            return frame
        enriched, opens, matched = self._columns(instrument, binding.timeframe, frame, as_of)
        if opens:
            self._note_last(instrument, binding, opens[-1], matched[-1])
        return enriched

    def enrich_frame(self, instrument, timeframe: str, frame: pd.DataFrame, as_of) -> pd.DataFrame:
        """Кадр сопровождения сделки (add-cluster-exits-profile): те же колонки ``cluster_*`` и правила видимости."""
        if frame is None or frame.empty or "datetime" not in frame.columns:
            return frame
        return self._columns(instrument, timeframe, frame, as_of)[0]

    def _columns(self, instrument, timeframe: str, frame: pd.DataFrame, as_of):
        opens = [utc(value) for value in frame["datetime"]]
        bars: dict[datetime, ClusterBar] = {}
        if timeframe in TIMEFRAMES:
            try:
                bars = self.view.bars(instrument, timeframe, min(opens), max(opens), as_of=as_of)
            except Exception as exc:  # сбой чтения баров не ломает расчёт: стратегия видит «нет бара»
                log.warning("Кластерные бары не прочитаны (%s %s): %s", getattr(instrument, "ticker", "?"),
                            timeframe, type(exc).__name__)
                bars = {}
            horizon = utc(as_of)
            bars = {moment: bar for moment, bar in bars.items() if bar.close_time <= horizon}
        enriched = frame.copy()
        matched = [bars.get(moment) for moment in opens]
        for column in COLUMNS:
            enriched[column] = pd.Series([_cell(bar, column) for bar in matched], index=enriched.index, dtype=object)
        return enriched, opens, matched

    def pending(self, instrument, binding, close, now):
        """Срок ожидания бара текущей свечи или ``None`` — ждать нечего (design 6)."""
        if not self.needed(binding):
            return None
        return self._deadline(instrument, binding.timeframe, close, now, self.wait_for(binding))

    def pending_pair(self, instrument, timeframe: str, close, now):
        """Срок ожидания бара свечи для сопровождения открытой кластерной сделки пары (add-cluster-exits-profile).

        Срок — ``[cluster_bars] wait_secs``; бар есть, срок вышел или потока нет — ``None``.
        """
        return self._deadline(instrument, timeframe, close, now, self._wait)

    def _deadline(self, instrument, timeframe: str, close, now, wait: timedelta):
        if not getattr(self.view, "streaming", False) or timeframe not in TIMEFRAMES:
            return None
        if not wait:
            return None
        closed = utc(close)
        deadline = closed + wait
        if utc(now) >= deadline:
            return None
        try:
            state = self.view.bar(instrument, timeframe, closed - TIMEFRAMES[timeframe]).state
        except Exception as exc:  # не можем проверить — не ждём
            log.warning("Кластерный бар не проверен (%s %s): %s", getattr(instrument, "ticker", "?"), timeframe,
                        type(exc).__name__)
            return None
        if state is not ClusterBarState.MISSING:
            return None
        stamp = pd.Timestamp(close)
        return deadline if stamp.tzinfo is not None else deadline.replace(tzinfo=None)
