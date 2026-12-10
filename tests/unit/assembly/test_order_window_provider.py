"""Расписание для повтора цели после «торги закрыты» (fix-target-retry-closed-market)."""

from __future__ import annotations

from datetime import date, datetime, timezone

from src.assembly.contour import _order_window_provider
from src.instruments import Instrument
from src.market_calendar import CalendarDay, SessionWindow, TradingCalendar

NOW = datetime(2026, 12, 7, 1, 0, tzinfo=timezone.utc)
OPENS = datetime(2026, 12, 7, 3, 50)
SI = Instrument("Si", "SiZ6", "future", uid="uid-si")


class Calendar:
    def __init__(self):
        self.asked = []

    def calendar_for(self, uid, now):
        self.asked.append(uid)
        window = SessionWindow(OPENS, datetime(2026, 12, 7, 3, 59, 59), "auction", "opening_auction")
        return TradingCalendar("tbank", "forts", (CalendarDay(date(2026, 12, 7), True, (window,), "v", NOW),))

    def exchange_for(self, uid):
        return "forts" if uid == "uid-old" else None


class Cache:
    def __init__(self):
        self.market_calendar = Calendar()

    def instrument_uid(self, instrument):
        return f"md-{instrument.uid}"


def test_order_window_by_instrument_key():
    cache, instruments = Cache(), []
    provider = _order_window_provider(cache, instruments)
    assert provider("uid-si", NOW) is None                      # инструмента ещё нет в составе
    instruments.append(SI)                                      # вошёл на ходу
    assert provider("uid-si", NOW) == OPENS
    assert provider("uid-old", NOW) == OPENS                    # прежний контракт: UID с известным режимом
    assert cache.market_calendar.asked == ["md-uid-si", "uid-old"]


def test_order_window_without_calendar():
    cache = Cache()
    cache.market_calendar = None
    assert _order_window_provider(cache, [SI])("uid-si", NOW) is None
