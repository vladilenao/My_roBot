"""Ожидание данных привязки в живом цикле не держит тик (add-cluster-bars-feed, design 6; orchestration)."""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pandas as pd

from src.events import EventType
from src.trade_management.models import SignalAdmission
from tests.unit.test_live_analysis import frame, setup


class _Inputs:
    """Крючок привязки: SBER 1h ждёт «кластерный бар» до 2 минут после закрытия, пока он не «придёт»."""

    def __init__(self):
        self.arrived = False
        self.enriched = []

    def enrich(self, instrument, binding, frame_, as_of):
        self.enriched.append((instrument.ticker, binding.timeframe))
        return frame_.assign(cluster_state="final" if self.arrived else "missing")

    def pending(self, instrument, binding, close, now):
        if instrument.ticker != "SBER" or binding.timeframe != "1h" or self.arrived:
            return None
        deadline = pd.Timestamp(close) + timedelta(minutes=2)
        return None if pd.Timestamp(now) >= deadline else deadline.to_pydatetime()


def _decisions(events, start, ticker="SBER", timeframe="1h"):
    return [e for e in events[start:] if e.type is EventType.DECISION and e.instrument == ticker
            and e.timeframe == timeframe]


def test_pending_pair_waits_without_blocking_and_then_runs():
    manager = Mock()
    manager.management_obligations.return_value = ()
    manager.manage.return_value = ()
    manager.actions_for_signal.return_value = SignalAdmission()
    live, cache, data, events, clock = setup(now=datetime(2026, 10, 12, 10, 1), end="2026-10-12 06:00",
                                             cutover=datetime(2026, 10, 12, 6, 0), manager=manager)
    inputs = _Inputs()
    live.bot._binding_inputs = inputs
    live.bootstrap()
    for name in ("SBER", "GAZP"):
        data[name, "1h"] = frame("2026-10-12 09:00")
        data[name, "1m"] = frame("2026-10-12 09:59", "1m", count=300)
    clock[0] += timedelta(seconds=5)
    live.worker.run_until_idle()
    before = len(events)
    live.step()

    # SBER: старые бары посчитаны, текущий (закрытие 10:00) отложен; курсор на 09:00 (бар 08:00–09:00).
    assert [e.bar_time.hour for e in _decisions(events, before)] == [8, 9]
    deadline = datetime(2026, 10, 12, 10, 2)
    assert list(live.waits.values()) == [deadline]
    assert pd.Timestamp(live.next_wakeup()) <= pd.Timestamp(deadline)
    # GAZP в том же шаге посчитан до текущего бара.
    assert [e.bar_time.hour for e in _decisions(events, before, "GAZP")] == [8, 9, 10]
    assert ("SBER", "1h") in inputs.enriched

    inputs.arrived = True
    clock[0] += timedelta(seconds=5)
    live.step()
    assert [e.bar_time.hour for e in _decisions(events, before)] == [8, 9, 10]
    assert live.waits == {}


def test_deadline_passed_runs_without_bar():
    manager = Mock()
    manager.management_obligations.return_value = ()
    manager.manage.return_value = ()
    manager.actions_for_signal.return_value = SignalAdmission()
    live, cache, data, events, clock = setup(now=datetime(2026, 10, 12, 10, 1), end="2026-10-12 06:00",
                                             cutover=datetime(2026, 10, 12, 6, 0), manager=manager)
    inputs = _Inputs()
    live.bot._binding_inputs = inputs
    live.bootstrap()
    data["SBER", "1h"] = frame("2026-10-12 09:00")
    data["SBER", "1m"] = frame("2026-10-12 09:59", "1m", count=300)
    clock[0] += timedelta(minutes=2)  # срок ожидания прошёл
    live.worker.run_until_idle()
    before = len(events)
    live.step()
    assert [e.bar_time.hour for e in _decisions(events, before)][-1] == 10
    assert live.waits == {}


def test_without_hook_frames_are_unchanged():
    live, *_ = setup()
    assert live.bot._binding_inputs is None
    sample = frame("2026-10-12 09:00")
    assert live._binding_frame(None, None, sample) is sample
    assert live._binding_pending(None, None, datetime(2026, 10, 12, 10)) is None
