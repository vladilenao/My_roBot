"""Живая полоса: один мёртвый инструмент не останавливает остальные (fix-live-lane-backoff-overflow)."""

from datetime import timedelta
import threading

import pandas as pd

from src.data.cache import MarketDataCache
from src.data.ingestion import IngestionWorker
from src.data.ingestion_settings import MarketDataSettings
from src.data.market_store import MarketDataStore
from src.data.poller import LiveMarketDataPoller
from src.data.request_budget import RequestBudget
from src.instruments import Instrument
from src.scheduler.timing import MultiTimeframeScheduler

NOW = pd.Timestamp("2026-12-01 10:00:30")
DEAD = Instrument("NGX6", "NGX6", "future", "NG-11.26")
MAX_BACKOFF = 300


def share(name):
    return Instrument(name, name, "share", name, f"u-{name}")


class Lane:
    """Владелец входа с живой полосой на управляемых часах; ``broken`` — UID с ошибкой источника."""

    def __init__(self, tmp_path, *pairs):
        self.now, self.calls, self.broken = NOW, [], set()
        timeline = MultiTimeframeScheduler(["1m"], clock=lambda: self.now.to_pydatetime())
        store = MarketDataStore(tmp_path / "market.sqlite3")

        def loader(**kwargs):
            uid = kwargs["instrument_id"]
            self.calls.append(uid)
            if uid in self.broken:
                raise RuntimeError("UNAVAILABLE")
            stamp = self.now.floor("min") - timedelta(minutes=1)
            return pd.DataFrame({"datetime": [stamp], "open": [1.0], "high": [1.0], "low": [1.0], "close": [1.0],
                                 "volume": [1], "is_complete": [True]}), uid

        self.cache = MarketDataCache(loader, timeline, market_store=store,
                                     request_budget=RequestBudget(lambda: self.now, 0))
        self.worker = IngestionWorker(self.cache, settings=MarketDataSettings(recovery_backoff_max_secs=MAX_BACKOFF))
        self.ready, self.resolves = [], 0
        for item in pairs:
            self.cache.register_live_pair(item, item.uid, "1m")
            self.cache.mark_live_history(item.uid, "1m", done=True)

        def resolve(instrument):
            self.resolves += 1
            return None   # «Инструмент NGX6 не найден в каталоге»

        self.worker._resolve_uid = resolve

    def key(self, item):
        return self.cache._key(item, "1m")

    def handoff(self, item, epoch=1):
        self.worker.request_handoff(item.uid, "1m", epoch, acknowledged_at=self.now,
                                    on_ready=lambda uid, tf, epoch: self.ready.append(uid))

    def drain(self, limit=50):
        for _ in range(limit):
            if not self.worker.step(self.now):
                return
        raise AssertionError("живая полоса крутится без паузы")


def test_dead_instrument_retries_for_weeks_without_overflow(tmp_path):
    lane = Lane(tmp_path)
    lane.cache.request_live_history(DEAD, "1m", 1)
    for _ in range(1500):   # больше 1024: прежняя формула не переводила 2 ** 1024 в float
        lane.worker.step(lane.now)
        assert lane.worker._need_retry_at[lane.key(DEAD)] - lane.now <= timedelta(seconds=MAX_BACKOFF)
        lane.now += timedelta(seconds=MAX_BACKOFF + 1)
    assert lane.resolves == 1500


def test_dead_instrument_is_not_asked_before_its_pause_ends(tmp_path):
    lane = Lane(tmp_path)
    lane.cache.request_live_history(DEAD, "1m", 1)
    lane.worker._need_attempts[lane.key(DEAD)] = 5000
    for _ in range(10):
        lane.worker.step(lane.now)
    assert lane.resolves == 1


def test_stream_handoff_and_fresh_poll_go_on_next_to_dead_instrument(tmp_path):
    streamed, polled = share("SBER"), share("GAZP")
    lane = Lane(tmp_path, streamed, polled)
    lane.cache.request_live_history(DEAD, "1m", 1)
    lane.worker._need_attempts[lane.key(DEAD)] = 5000
    lane.worker.set_stream_pairs({(streamed.uid, "1m")})
    lane.handoff(streamed)   # повторная подписка после обрыва потока
    lane.drain()
    assert lane.ready == [streamed.uid]
    assert polled.uid in lane.calls


def test_error_in_one_need_does_not_block_the_next(tmp_path, monkeypatch):
    bad, good = share("BAD"), share("GOOD")
    lane = Lane(tmp_path)
    for item in (bad, good):
        lane.cache.request_live_history(item, "1m", 1)
    register = lane.cache.register_live_pair

    def failing(instrument, *args):
        if instrument is bad:
            raise RuntimeError("database is locked")
        return register(instrument, *args)

    monkeypatch.setattr(lane.cache, "register_live_pair", failing)
    lane.drain()
    assert [key for key, _, _ in lane.cache.live_needs()] == [lane.key(bad)]
    assert lane.worker._need_retry_at[lane.key(bad)] > lane.now
    assert lane.worker.startup_complete()   # неудачная попытка не держит старт


def test_failed_handoff_waits_for_its_own_retry(tmp_path):
    bad, good = share("BAD"), share("GOOD")
    lane = Lane(tmp_path, bad, good)
    lane.worker.set_stream_pairs({(bad.uid, "1m"), (good.uid, "1m")})
    lane.broken.add(bad.uid)
    lane.handoff(bad)
    lane.handoff(good)
    lane.drain()
    assert lane.ready == [good.uid]
    assert lane.calls.count(bad.uid) == 1   # без быстрых повторов подряд
    lane.broken.clear()
    lane.now += timedelta(seconds=2)
    lane.drain()
    assert lane.ready == [good.uid, bad.uid]


def test_new_stream_epoch_does_not_inherit_old_pause(tmp_path):
    item = share("SBER")
    lane = Lane(tmp_path, item)
    lane.worker.set_stream_pairs({(item.uid, "1m")})
    lane.worker._handoff_attempts[item.uid, "1m"] = 5000
    lane.broken.add(item.uid)
    lane.worker._handoffs[item.uid, "1m"] = (1, NOW.floor("min"), lambda *_: None, None)
    lane.drain()
    lane.broken.clear()
    lane.worker.cancel_handoff(item.uid, "1m")   # обрыв потока
    lane.handoff(item, epoch=2)
    lane.drain()
    assert lane.ready == [item.uid]


def test_calendar_error_of_one_pair_keeps_fresh_poll_of_others(tmp_path, monkeypatch):
    bad, good = share("BAD"), share("GOOD")
    lane = Lane(tmp_path, bad, good)
    expected = lane.cache.expected_live_open

    def failing(key, now):
        if key == lane.key(bad):
            raise ValueError("расписание не разобрано")
        return expected(key, now)

    monkeypatch.setattr(lane.cache, "expected_live_open", failing)
    lane.drain()
    assert lane.calls == [good.uid]


class FailingPauseWorker:
    def __init__(self):
        self.steps, self.enough = 0, threading.Event()

    def step(self):
        self.steps += 1
        if self.steps >= 3:
            self.enough.set()
        return False

    def next_wakeup_delay(self):
        raise ValueError("расписание не разобрано")


def test_live_lane_thread_survives_calendar_pause_error():
    worker = FailingPauseWorker()
    poller = LiveMarketDataPoller.__new__(LiveMarketDataPoller)
    poller._worker, poller._poll_seconds = worker, 0.001
    poller._stopped, poller._wake = threading.Event(), threading.Event()

    class Watchdog:
        def begin(self, name): ...
        def end(self, name): ...

    poller.watchdog = Watchdog()
    thread = threading.Thread(target=poller._run_live_worker, daemon=True)
    thread.start()
    try:
        assert worker.enough.wait(2)
    finally:
        poller._stopped.set()
        poller._wake.set()
        thread.join(2)
