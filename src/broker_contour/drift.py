"""Правило отключения на стороне процесса контура вида «счёт» (add-launch-guard, design.md решение 3).

Процесс сам ничего не выключает: раз в ``every_secs`` (и при первом опросе) он читает правила активных участников из
базы ядра, сделки привязок из своего журнала и считает правило общим расчётом статистики
(``src.trade_journal.stats.drift_check``) — так же, как API ядра. Сработавшее правило, о котором ещё не сообщали, —
одно сообщение в канал контура и отметка в ``broker.sqlite3`` (привязка + ``since``): после перезапуска процесса
сообщение не повторяется, заменённое правило (новый ``since``) сообщает заново.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from src.assembly.core_state import read_desired
from src.trade_journal.stats import DRIFT_TRIGGERED, drift_check, drift_place

log = logging.getLogger(__name__)


class DriftWatch:
    def __init__(self, *, core_db: Path, contour_id: str, journal: Path, store, title: str,
                 notify: Callable[..., None], clock: Callable[[], datetime], every_secs: float = 30.0) -> None:
        self._core_db = core_db
        self._contour_id = contour_id
        self._journal = journal
        self._store = store
        self._place = drift_place(title)
        self._notify = notify
        self._clock = clock
        self._every = every_secs
        self._last: datetime | None = None

    def tick(self) -> None:
        """Проверка не чаще раза в ``every_secs``; сбой чтения не мешает торговле — повтор на следующем опросе."""
        now = self._clock()
        if self._last is not None and (now - self._last).total_seconds() < self._every:
            return
        self._last = now
        try:
            self.check()
        except Exception as exc:  # noqa: BLE001 — правило только предупреждает: сбой не должен трогать торговлю
            log.warning("Правило отключения не проверено (%s)", type(exc).__name__)

    def check(self) -> list[str]:
        """Проверить правила и сообщить о новых срабатываниях; возвращает привязки, о которых сообщено сейчас."""
        from src.bot.trades_view import read_outcomes

        desired = read_desired(self._core_db, self._contour_id)
        rules = {member.key: member.drift for member in (desired.members if desired else ())
                 if member.active and member.drift is not None}
        if not rules:
            return []
        outcomes = read_outcomes(self._journal, list(rules))
        sent = []
        for binding, rule in rules.items():
            closed = () if outcomes is None else outcomes.closed.get(binding, ())
            result = drift_check(rule, closed, self._place)
            if result["state"] != DRIFT_TRIGGERED or self._store.drift_notified(binding, rule["since"]):
                continue
            self._notify(binding, text=result["text"], triggered_at=result["triggered_at"])
            self._store.mark_drift(binding, rule["since"], result["triggered_at"])
            sent.append(binding)
        return sent
