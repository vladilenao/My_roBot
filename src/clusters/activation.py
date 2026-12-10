"""Проверка перевода привязки в работу по кластерным барам ядра (add-cluster-reversal-strategy, design 7).

Привязку стратегии с потребностью ``cluster_bars`` нельзя активировать на инструменте, по которому бары в ядро
не приходят: стратегия без баров не войдёт ни разу. Черновик (прогоны истории) эта проверка не задевает — там
покрытие проверяет предпроверка по эмулятору.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from src.clusters.bars import NEED

RECENT = timedelta(days=3)
STREAM_OFF = ("поток кластерных баров выключен ([cluster_bars] enabled = false): привязку можно держать "
              "черновиком для прогонов истории")


def _family(secid: str) -> str | None:
    from src.instruments.futures import assignment_family

    return assignment_family(secid)


def coverage_refusal(assignment, instrument_type: str, key: str, *, enabled: bool,
                     recent_secids: Callable[[str, datetime], set[str]], now: datetime | None = None,
                     needs: Callable[[str], frozenset[str]] | None = None) -> str | None:
    """Причина отказа активации или ``None``: бары инструмента и ТФ привязки за последние 3 суток."""
    if needs is None:
        from src.strategies.registry import strategy_needs as needs
    try:
        if NEED not in needs(str(assignment.strategy)):
            return None
    except ValueError:
        return None
    if not enabled:
        return STREAM_OFF
    since = (now or datetime.now(timezone.utc)) - RECENT
    secids = recent_secids(assignment.timeframe, since)
    if instrument_type == "share":
        found = key.upper() in {item.upper() for item in secids}
    else:
        found = any((_family(item) or "").upper() == key.upper() for item in secids)
    if found:
        return None
    return f"По {key} {assignment.timeframe} кластерные бары в ядро не приходят (за 3 суток нет ни одного)"


def store_activation(path: Path, settings) -> Callable[[object, str, str], str | None]:
    """Проверка активации по базе кластерных баров ядра ``path``."""
    from src.clusters.bars_store import ClusterBarStore

    def recent(timeframe: str, since: datetime) -> set[str]:
        if not Path(path).exists():
            return set()
        store = ClusterBarStore(path, read_only=True, classifier_version=settings.classifier_version)
        return store.recent_secids(timeframe=timeframe, classifier_version=settings.classifier_version, since=since)

    def check(assignment, instrument_type: str, key: str) -> str | None:
        return coverage_refusal(assignment, instrument_type, key, enabled=settings.enabled, recent_secids=recent)

    return check
