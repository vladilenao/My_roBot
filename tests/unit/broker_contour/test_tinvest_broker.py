"""``LiveBroker`` на адаптере Т-Инвест (add-tinvest-orders, refactor-broker-port): заявки, журнал заявок, восстановление по ключу, выходы лимитом."""

from __future__ import annotations

from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from src.broker.port import ExecutionStatus
from src.broker_contour.port import OrderFailure
from src.broker_contour.broker import ExitPolicy
from src.broker_contour.orders import CANCELLED, CANCELLING, OrderLedger, order_key
from src.broker_contour.prices import PriceCard, entry_limit, executed_lots, exit_limit, trade_lots
from src.broker_contour.tinvest.api import OrderReport
from src.broker_contour.tinvest.prices import fill_average, points_from_rub
from src.events.types import EventType
from src.trade_management.actions import CancelEntry, CloseTrade, EntryOrderType, MoveStop, OpenTrade, ReduceTrade
from src.trade_management.models import (CURRENT_ALGORITHM, CostSnapshot, ProfileSnapshot, TargetPlan, TradePlan)
from tests.unit.broker_contour.fake_api import NG, NG_META, NOW, Clock, FakeApi, live_broker

D = Decimal


def _plan(trade_id="trade-ng-1", side="BUY") -> TradePlan:
    sign = D(1) if side == "BUY" else D(-1)
    return TradePlan(
        trade_id, "future-ng-macd", NG, side, "signal-1", D("2.845"), D("2.845") - sign * D("0.033"),
        (TargetPlan("tp-1", D("2.845") + sign * D("0.066"), D("0.5"), D("0.066")),
         TargetPlan("tp-2", D("2.845") + sign * D("0.132"), D("0.5"), D("0.132"))),
        ProfileSnapshot("levels_rr", "1", {}), NOW, timeframe="15m", algorithm_version=CURRENT_ALGORITHM,
        cost_snapshot=CostSnapshot(D("12"), D("0")), entry_order_type=EntryOrderType.LIMIT, price_step=D("0.001"))


class Harness:
    def __init__(self, tmp_path, *, journal=None):
        self.api, self.clock, self.published = FakeApi(), Clock(), []
        self.journal = set() if journal is None else journal
        self.ledger = OrderLedger(tmp_path / "broker.sqlite3")
        self.broker = live_broker(self.api, self.ledger, contour="sandbox", policy=ExitPolicy(5, 15, 2, 60),
                                    publish=self.published.append, journal_has=self.journal.__contains__,
                                    clock=self.clock)
        self.broker.set_contracts({NG: NG_META})
        self.broker.set_names({NG: "NG-12.26"})

    def open(self, lots=2, trade_id="trade-ng-1"):
        self.broker.register_trade(_plan(trade_id))
        action = OpenTrade(f"{trade_id}:entry", trade_id, 0, "signal", lots, EntryOrderType.LIMIT, D("2.8457"))
        return action, self.broker.submit(action, self.clock())

    def drain(self):
        events = self.broker.drain_addressed_events()
        self.journal.update(event.execution_id for event in events)
        return events

    def kinds(self):
        return [event.get("kind") for event in self.published if event.type is EventType.BROKER_ORDER]

    def filled(self, lots=2, price="2.846"):
        action, _ = self.open(lots)
        key = order_key(action.command_id)
        self.broker.ingest(self.api.fill(key, lots, price))
        self.drain()
        return key


def test_rubles_to_points_and_rounding():
    card = PriceCard(NG, D("0.001"), D("8.08664"))
    assert points_from_rub(card, D("22731.54504")) == D("2.811")
    assert entry_limit(card, D("2.8457"), "BUY") == D("2.845")
    assert entry_limit(card, D("2.8451"), "SELL") == D("2.846")
    assert exit_limit(card, D("2.812"), "SELL", 5) == D("2.807")
    assert exit_limit(card, D("2.812"), "BUY", 5) == D("2.817")
    share = PriceCard("uid-sber", D("0.01"), D("0.1"), lot=10, future=False)
    assert trade_lots(share, [20, 10], 3) == [2, 1]
    assert trade_lots(share, [2, 1], 3) == [2, 1]


def test_fill_average_from_order_sum():
    """Сумма ``executed_order_price`` за все лоты или цена лота — по ориентиру ``initial_order_price``."""
    card = PriceCard(NG, D("0.001"), D("8.08664"))
    one = D("23004.13")                                       # 2.845 × 8086.64 за контракт
    assert fill_average(card, one, 1) == D("2.845")
    assert fill_average(card, one * 3, 3, one * 3, 3) == D("2.845")       # сумма за 3 лота
    assert fill_average(card, one, 3, one * 3, 3) == D("2.845")           # уже средняя цена лота
    assert fill_average(card, one * 2, 2, one * 3, 3) == D("2.845")       # исполнено 2 из 3
    share = PriceCard("uid-gazp", D("0.01"), D("0.1"), lot=10, future=False)
    assert fill_average(share, D("2963.00"), 1) == D("296.30")


def test_fill_without_trades_after_restart_uses_order_sum(tmp_path):
    """Песочница: stages пусты, сделки стрима потеряны за простой — остаток по сумме заявки."""
    from dataclasses import replace

    h = Harness(tmp_path)
    action, _ = h.open(lots=3)
    key = order_key(action.command_id)
    h.broker.ingest(h.api.fill(key, 1, "2.844"))       # одна сделка пришла до остановки
    h.drain()
    rub = D("8086.64")                                 # рублей за пункт
    report = replace(h.api.orders[key], status="fill", lots_executed=3, trades=(),
                     executed_rub=(D("2.844") + D("2.846") * 2) * rub, initial_rub=D("2.845") * 3 * rub)
    h.api.orders[key] = report
    h.broker.resync(h.clock())
    events = h.drain()
    assert [(e.filled_quantity, e.price) for e in events] == [(2, D("2.846"))]
    assert h.broker.trade_state("trade-ng-1").position == 3


RUB_PER_POINT = D("8086.64")


def _filled_by_sum(h, key, lots, price):
    """``GetOrderState`` песочницы: заявка исполнена, ``stages`` пусты — только сумма ``executed_order_price``."""
    from dataclasses import replace

    report = replace(h.api.orders[key], status="fill", lots_executed=lots, trades=(),
                     executed_rub=D(price) * lots * RUB_PER_POINT, initial_rub=D("2.845") * lots * RUB_PER_POINT)
    h.api.orders[key] = report
    return report


def _stream_fill(h, key, lots, price, trade_id="exch-stream-1"):
    """Событие стрима «исполнена» со сделкой биржи на все лоты."""
    from dataclasses import replace

    from src.broker_contour.tinvest.api import BrokerTrade

    return replace(h.api.orders[key], status="fill", lots_executed=lots, executed_rub=None,
                   trades=(BrokerTrade(trade_id, D(price), lots, NOW),))


def _entry_lots(events):
    return sum(e.filled_quantity for e in events if e.status in (ExecutionStatus.FILL, ExecutionStatus.PARTIAL))


@pytest.mark.parametrize("drained_between", [True, False], ids=["synthetic-emitted", "synthetic-pending"])
def test_order_state_before_stream_counts_fill_once(tmp_path, drained_between):
    """Инцидент 02.11 (SiZ6, 10 лотов): GetOrderState без сделок раньше сделки стрима — исполнение одно."""
    h = Harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    _filled_by_sum(h, key, 10, "2.846")
    h.broker.service(h.clock())                         # досверка: исполнение по сумме заявки
    events = h.drain() if drained_between else []
    h.broker.ingest(_stream_fill(h, key, 10, "2.846"))  # сделка стрима пришла после
    events += h.drain()

    assert _entry_lots(events) == 10 and len(events) == 1
    assert events[0].status is ExecutionStatus.FILL and events[0].order_id == action.command_id
    # Проведено то, что пришло первым к выдаче: исполнение по сумме или сделка биржи.
    assert events[0].execution_id.startswith("tinvest-order:" if drained_between else "tinvest:")
    row = h.ledger.get(key)
    assert row.lots_executed == 10 and row.average == D("2.846") and row.state == "filled"
    assert sum(e.lots for e in h.ledger.executions(key)) == 10
    assert h.broker.trade_state("trade-ng-1").position == 10
    assert h.ledger.pending_executions() == [] or h.drain() == []


def test_stream_before_order_state_counts_fill_once(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    h.broker.ingest(_stream_fill(h, key, 10, "2.846"))
    _filled_by_sum(h, key, 10, "2.846")
    h.broker.resync(h.clock())                          # досверка по ключу после сделки стрима
    events = h.drain()

    assert [(e.execution_id, e.filled_quantity) for e in events] == [("tinvest:exch-stream-1", 10)]
    assert h.ledger.get(key).lots_executed == 10
    assert h.broker.trade_state("trade-ng-1").position == 10


def test_partial_cancel_by_sum_then_late_trade_not_counted_twice(tmp_path):
    """Снятая после 4 из 10 заявка: исполнение по сумме на 4, поздняя сделка стрима на те же 4 — лишняя."""
    from dataclasses import replace

    h = Harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    report = _filled_by_sum(h, key, 4, "2.846")
    h.api.orders[key] = replace(report, status="cancelled")
    h.broker.service(h.clock())
    events = h.drain()
    late = replace(_stream_fill(h, key, 4, "2.846"), status="partial")
    h.broker.ingest(late)
    events += h.drain()

    assert _entry_lots(events) == 4
    assert h.ledger.get(key).lots_executed == 4 and h.broker.trade_state("trade-ng-1").position == 4


def test_ledger_with_fill_counted_twice_is_settled_before_emit(tmp_path):
    """База тестового робота 02.11: обе записи по 10 лотов не проведены — после рестарта проводится одна."""
    from src.broker_contour.orders import LedgerExecution

    first = Harness(tmp_path)
    action, _ = first.open(lots=10)
    key = order_key(action.command_id)
    broker_id = first.ledger.get(key).broker_order_id
    first.ledger.add_execution(LedgerExecution(f"tinvest-order:{broker_id}:10", key, 10, D("2.846"), NOW))
    first.ledger.add_execution(LedgerExecution("tinvest:exch-stream-1", key, 10, D("2.846"), NOW))
    first.ledger.update(key, state="filled", lots_executed=20, average=D("2.846"))
    first.ledger.close()

    h = Harness(tmp_path)                               # новый процесс на той же базе
    h.broker.register_trade(_plan())
    events = h.drain()

    assert [(e.execution_id, e.filled_quantity) for e in events] == [("tinvest:exch-stream-1", 10)]
    assert events[0].order_id == action.command_id
    assert h.ledger.get(key).lots_executed == 10
    assert h.ledger.pending_executions() == [] or h.drain() == []


def test_entry_accepted_then_partial_and_full_fill(tmp_path):
    h = Harness(tmp_path)
    action, answer = h.open()
    # order_id события — заявка журнала сделок (её id — command_id), а не номер брокера.
    assert answer.status is ExecutionStatus.ACK and answer.order_id == action.command_id
    post = h.api.posts()[0]
    assert post[2] == order_key(action.command_id) and post[5] == D("2.845") and post[4] == 2
    assert h.kinds() == ["sent"] and any(e.type is EventType.ORDER_ACCEPTED for e in h.published)
    key = order_key(action.command_id)
    h.broker.ingest(h.api.fill(key, 1, "2.845"))
    first = h.drain()
    assert [(e.status, e.filled_quantity, e.price) for e in first] == [(ExecutionStatus.PARTIAL, 1, D("2.845"))]
    h.broker.ingest(h.api.fill(key, 1, "2.847"))
    second = h.drain()
    assert second[0].status is ExecutionStatus.FILL and second[0].execution_id.startswith("tinvest:")
    assert h.broker.trade_state("trade-ng-1").position == 2
    # Повтор стрима и stages той же сделки биржи — без нового исполнения.
    h.broker.ingest(h.api.orders[key])
    assert h.drain() == []


def test_repeated_submit_does_not_post_again(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.open()
    again = h.broker.submit(action, h.clock())
    assert again.status is ExecutionStatus.ACK and len(h.api.posts()) == 1


def test_market_entry_and_out_of_band_rejected_without_post(tmp_path):
    h = Harness(tmp_path)
    h.broker.register_trade(_plan())
    market = OpenTrade("m", "trade-ng-1", 0, "signal", 1)
    assert h.broker.submit(market, NOW).reason == "limit-entry-required"
    h.api.band = (D("2.9"), D("3.5"))
    answer = h.broker.submit(OpenTrade("e", "trade-ng-1", 0, "signal", 1, EntryOrderType.LIMIT, D("2.845")), NOW)
    assert answer.reason == "price-out-of-band" and h.api.posts() == []


def test_lost_answer_found_by_key_after_restart(tmp_path):
    h = Harness(tmp_path)
    h.api.failures.append("accepted-lost")
    action, answer = h.open()
    assert answer.status is ExecutionStatus.ACK and answer.reason == "broker-unknown"
    assert h.kinds() == ["sent", "unknown"]
    # Новый процесс: тот же журнал заявок, поиск по ключу до первого тика.
    restarted = live_broker(h.api, OrderLedger(tmp_path / "broker.sqlite3"), contour="sandbox",
                              publish=h.published.append, clock=h.clock)
    restarted.set_contracts({NG: NG_META})
    restarted.register_trade(_plan())
    restarted.recover(h.clock())
    assert len(h.api.posts()) == 1 and h.kinds()[-1] == "found"
    assert restarted.submit(action, h.clock()).status is ExecutionStatus.ACK and len(h.api.posts()) == 1


def test_not_found_resent_with_same_key_or_cancelled_when_stale(tmp_path):
    h = Harness(tmp_path)
    h.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    action, _ = h.open()
    h.broker.service(h.clock.advance(15))
    keys = [call[2] for call in h.api.posts()]
    assert keys == [order_key(action.command_id)] * 2 and h.kinds()[-1] == "resent"

    other = Harness(tmp_path / "stale")
    other.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    other.open()
    other.broker.service(other.clock.advance(3601))
    events = other.drain()
    assert [(e.status, e.reason) for e in events] == [(ExecutionStatus.CANCEL, "entry-undelivered")]
    assert len(other.api.posts()) == 1


def _late(h, action, lots=2):
    """Брокер зарегистрировал заявку уже после потерянного ответа — как MOEX 01.12 в песочнице."""
    key = order_key(action.command_id)
    h.api.orders[key] = OrderReport("broker-order-late", key, "new", lots, 0, NG)
    return key


def test_order_registered_after_empty_lookup_is_not_sent_again(tmp_path):
    h = Harness(tmp_path)
    h.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    action, answer = h.open()
    assert answer.reason == "broker-unknown"
    h.broker.service(h.clock.advance(1))                    # брокер ещё обрабатывает: по ключу пусто
    assert len(h.api.posts()) == 1 and h.kinds() == ["sent", "unknown"]
    key = _late(h, action)
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == 1 and h.kinds()[-1] == "found"
    h.broker.ingest(h.api.fill(key, 2, "2.845"))
    h.drain()
    assert h.broker.trade_state("trade-ng-1").position == 2


def test_second_lost_answer_waits_again(tmp_path):
    h = Harness(tmp_path)
    h.api.failures += [OrderFailure("unknown", "UNAVAILABLE"), OrderFailure("unknown", "UNAVAILABLE")]
    action, _ = h.open()
    h.broker.service(h.clock.advance(14))
    assert len(h.api.posts()) == 1
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == 2                          # повтор, ответ снова потерян
    h.broker.service(h.clock.advance(14))
    assert len(h.api.posts()) == 2                          # отсчёт — от последней отправки
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == 3
    assert {call[2] for call in h.api.posts()} == {order_key(action.command_id)}


def test_cancelled_entry_is_not_undelivered_while_broker_may_register_it(tmp_path):
    h = Harness(tmp_path)
    h.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    action, _ = h.open()
    h.broker.submit(CancelEntry("cancel-1", "trade-ng-1", 1, "entry-timeout"), h.clock())
    h.broker.service(h.clock.advance(1))
    assert h.ledger.get(order_key(action.command_id)).state == "unknown" and not h.drain()
    _late(h, action)
    h.broker.service(h.clock.advance(1))                    # нашлась — снимается, а не бросается
    assert ("cancel", "broker-order-late") in h.api.calls and len(h.api.posts()) == 1

    other = Harness(tmp_path / "gone")
    other.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    other.open()
    other.broker.submit(CancelEntry("cancel-1", "trade-ng-1", 1, "entry-timeout"), other.clock())
    other.broker.service(other.clock.advance(15))
    events = other.drain()                                  # итог входа и итог команды снятия
    assert {event.status for event in events} == {ExecutionStatus.CANCEL} and len(other.api.posts()) == 1


def test_lost_exit_is_not_sent_twice(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.service(h.clock())                             # цели стоят
    h.broker.submit(CloseTrade("close-1", "trade-ng-1", 2, "signal-exit"), h.clock())
    for order_id in [call[1] for call in h.api.calls if call[0] == "cancel"]:
        h.broker.ingest(h.api.cancelled(h.api.key_of(order_id)))
    h.api.failures.append(OrderFailure("unknown", "UNAVAILABLE"))
    before = len(h.api.posts())
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == before + 1                 # выход ушёл, ответ потерян
    lost = h.api.posts()[-1]
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == before + 1
    h.api.orders[lost[2]] = OrderReport("broker-order-late", lost[2], "new", lost[4], 0, NG)
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == before + 1 and h.ledger.get(lost[2]).state == "accepted"


def test_duplicate_key_is_looked_up(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.open()
    h.ledger.update(order_key(action.command_id), state="unknown")
    h.broker.service(h.clock.advance(1))
    assert h.ledger.get(order_key(action.command_id)).state == "accepted"


@pytest.mark.parametrize("failure,reason", [(OrderFailure("rate_limited", "RESOURCE_EXHAUSTED"), "rate-limited"),
                                            (OrderFailure("rejected", "INVALID_ARGUMENT", "30042"), "broker:30042")])
def test_entry_rejected(tmp_path, failure, reason):
    h = Harness(tmp_path)
    h.api.failures.append(failure)
    _, answer = h.open()
    assert answer.status is ExecutionStatus.REJECT and answer.reason == reason
    assert h.drain() == []


def test_cancel_entry_with_fill_before_confirmation(tmp_path):
    h = Harness(tmp_path)
    action, _ = h.open()
    key = order_key(action.command_id)
    answer = h.broker.submit(CancelEntry("cancel-1", "trade-ng-1", 1, "entry-timeout"), h.clock())
    assert answer.status is ExecutionStatus.ACK and h.ledger.get(key).state == CANCELLING
    h.broker.ingest(h.api.fill(key, 1, "2.845"))
    h.broker.ingest(h.api.cancelled(key))
    events = h.drain()
    assert [(e.status, e.command_id) for e in events] == [
        (ExecutionStatus.PARTIAL, action.command_id), (ExecutionStatus.CANCEL, action.command_id),
        (ExecutionStatus.CANCEL, "cancel-1")]
    assert events[1].reason == "entry-timeout" and h.broker.trade_state("trade-ng-1").position == 1


def test_targets_placed_after_entry_and_filled_by_limit(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.service(h.clock())
    targets = h.api.posts("limit")[1:]
    assert [(call[3], call[4], call[5]) for call in targets] == [("SELL", 1, D("2.912")), ("SELL", 1, D("2.978"))]
    first = targets[0][2]
    h.broker.ingest(h.api.fill(first, 1, "2.912"))
    event = h.drain()[0]
    assert event.command_id.startswith("trade-ng-1:pv:tp:tp-1:") and event.status is ExecutionStatus.FILL
    assert h.broker.trade_state("trade-ng-1").position == 1
    # Брокер снял вторую цель в конце дня — после открытия она ставится заново.
    second = targets[1][2]
    h.broker.ingest(h.api.cancelled(second))
    h.broker.service(h.clock.advance(60))
    assert h.api.posts("limit")[-1][5] == D("2.978") and h.api.posts("limit")[-1][2] != second


def test_stop_limit_requote_and_emergency_market(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.service(h.clock())
    target_keys = [call[2] for call in h.api.posts("limit")[1:]]
    h.broker.track_bar(NOW + timedelta(minutes=5), {NG: (2.83, 2.80, 2.84, 2.81)})
    assert {call[1] for call in h.api.calls if call[0] == "cancel"} >= {h.api.orders[k].broker_order_id
                                                                         for k in target_keys}
    for key in target_keys:
        h.broker.ingest(h.api.cancelled(key))
    h.broker.service(h.clock.advance(1))
    stop = h.api.posts("limit")[-1]
    assert (stop[3], stop[4], stop[5]) == ("SELL", 2, D("2.808"))     # стоп 2.813 − 5 шагов
    # Не исполнился за 15 с — снятие и новый лимит от последней цены.
    h.api.prices[NG] = D("2.790")
    h.broker.service(h.clock.advance(16))
    h.broker.ingest(h.api.cancelled(stop[2]))
    h.broker.service(h.clock.advance(1))
    assert h.api.posts("limit")[-1][5] == D("2.785") and "requoted" in h.kinds()
    for _ in range(2):
        last = h.api.posts()[-1][2]
        h.broker.service(h.clock.advance(16))
        h.broker.ingest(h.api.cancelled(last))
        h.broker.service(h.clock.advance(1))
    market = h.api.posts("market")
    assert len(market) == 1 and market[0][4] == 2 and "emergency_market" in h.kinds()
    h.broker.ingest(h.api.fill(market[0][2], 2, "2.780"))
    event = h.drain()[0]
    assert ":pv:stop:" in event.command_id and event.reference_price == D("2.813")
    assert h.broker.trade_state("trade-ng-1").position == 0 and not h.broker.busy()


def test_signal_close_cancels_targets_and_exits_by_limit(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.broker.service(h.clock())
    answer = h.broker.submit(CloseTrade("close-1", "trade-ng-1", 2, "signal-exit"), h.clock())
    assert answer.status is ExecutionStatus.ACK
    for key in [call[2] for call in h.api.posts("limit")[1:3]]:
        h.broker.ingest(h.api.cancelled(key))
    h.broker.service(h.clock.advance(1))
    exit_post = h.api.posts("limit")[-1]
    assert (exit_post[3], exit_post[4], exit_post[5]) == ("SELL", 2, D("2.845"))   # 2.850 − 5 шагов
    h.broker.ingest(h.api.fill(exit_post[2], 2, "2.846"))
    events = h.drain()
    assert [(e.command_id, e.status) for e in events] == [("close-1", ExecutionStatus.FILL)]


def _opened_without_targets(h, lots=10):
    """Сделка как у ``ma-raw``: без целей, выходы — сигналами и стопом."""
    from dataclasses import replace

    h.broker.register_trade(replace(_plan(), targets=()))
    action = OpenTrade("trade-ng-1:entry", "trade-ng-1", 0, "signal", lots, EntryOrderType.LIMIT, D("2.8457"))
    h.broker.submit(action, h.clock())
    h.broker.ingest(h.api.fill(order_key(action.command_id), lots, "2.846"))
    h.drain()
    h.broker.service(h.clock())


@pytest.mark.parametrize("exit_by", ["reduce", "stop"])
def test_filled_exit_not_sent_again_before_its_fill_is_drained(tmp_path, exit_by):
    """Инцидент 02.11 (Si): выход исполнился сразу, а представление сделки ещё не знало об этом —
    следующее обслуживание отправляло такую же заявку, и брокер исполнял обе."""
    h = Harness(tmp_path)
    _opened_without_targets(h)
    posts = len(h.api.posts())
    if exit_by == "reduce":
        h.broker.submit(ReduceTrade("reduce-1", "trade-ng-1", 1, "partial-exit", 1), h.clock())
        lots = 1
    else:
        h.broker.track_bar(NOW + timedelta(minutes=5), {NG: (2.83, 2.80, 2.84, 2.81)})
        lots = 10
    exits = h.api.posts()[posts:]
    assert [call[4] for call in exits] == [lots]
    h.broker.ingest(h.api.fill(exits[0][2], lots, "2.812"))     # стрим: исполнена, очередь ещё не разобрана
    h.broker.service(h.clock.advance(0.2))
    h.broker.service(h.clock.advance(0.2))
    assert len(h.api.posts()) == posts + 1
    events = h.drain()
    assert sum(e.filled_quantity for e in events) == lots
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == posts + 1
    assert h.broker.trade_state("trade-ng-1").position == 10 - lots


def _stop_posts(h):
    return [call for call in h.api.posts("limit") if call[3] == "SELL" and call[4] == 2]


@pytest.mark.parametrize("restarted", [False, True], ids=["same-process", "after-restart"])
def test_stop_not_checked_on_minutes_before_entry(tmp_path, restarted):
    """03.11 (Si): после рестарта контур прогнал минуты с 08:32, и стоп новой сделки (вход 16:40)
    «сработал» по минуте 14:04 — за 2,5 часа до входа."""
    from types import SimpleNamespace

    h = Harness(tmp_path)
    action, _ = h.open()
    entered = NOW + timedelta(hours=2)
    h.broker.ingest(h.api.fill(order_key(action.command_id), 2, "2.846", at=entered))
    h.drain()
    if restarted:
        h.ledger.close()
        h = Harness(tmp_path, journal=h.journal)                     # новый процесс на той же базе
        view = h.broker.trade_state("trade-ng-1")
        assert view is None
        state = SimpleNamespace(quantity=2, average_price=D("2.846"), target_prices={}, confirmed_stop=D("2.812"))
        h.broker.resume_trade(SimpleNamespace(plan=_plan(), state=state, entry_quantity=2, target_filled={},
                                              pending_increases=(), pending_exits=()))
        assert h.drain() == []                                       # разбор очереди при старте: вход уже в журнале
    h.broker.track_bar(NOW + timedelta(minutes=5), {NG: (2.83, 2.80, 2.84, 2.81)})      # до входа, low ниже стопа
    assert _stop_posts(h) == [] and h.broker.trade_state("trade-ng-1").position == 2
    h.broker.track_bar(entered.replace(second=0), {NG: (2.83, 2.80, 2.84, 2.81)})       # минута входа — проверяется
    for call in [call for call in h.api.posts("limit") if call[3] == "SELL" and call[4] == 1]:    # снятие целей
        h.broker.ingest(h.api.cancelled(call[2]))
    h.broker.service(h.clock.advance(1))
    assert len(_stop_posts(h)) == 1


def test_reduce_uses_free_lots_and_move_stop(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    stop = h.broker.submit(MoveStop("move-1", "trade-ng-1", 1, "breakeven", D("2.846")), h.clock())
    assert stop.status is ExecutionStatus.ACK and stop.reason == "breakeven"
    assert h.broker.trade_state("trade-ng-1").confirmed_stop == D("2.846")
    h.broker.submit(ReduceTrade("reduce-1", "trade-ng-1", 2, "partial", 1), h.clock())
    assert h.api.posts("limit")[-1][4] == 1
    assert h.broker.submit(ReduceTrade("t", "trade-ng-1", 2, "x", 1, target_id="tp-1"), NOW).reason == \
        "targets-at-broker"


def test_exit_rejected_alarm_once_and_retry_after_minute(tmp_path):
    h = Harness(tmp_path)
    h.filled()
    h.api.failures.append(OrderFailure("rejected", "FAILED_PRECONDITION", "30079", "торги закрыты"))
    h.broker.submit(CloseTrade("close-1", "trade-ng-1", 2, "session"), h.clock())
    assert h.kinds().count("exit_rejected") == 1
    posts = len(h.api.posts())
    h.broker.service(h.clock.advance(30))
    assert len(h.api.posts()) == posts
    h.broker.service(h.clock.advance(31))
    assert len(h.api.posts()) == posts + 1 and h.kinds().count("exit_rejected") == 1


def _closed() -> OrderFailure:
    return OrderFailure("market_closed", "INVALID_ARGUMENT", "30079", "Instrument is not available for trading")


def test_target_waits_for_session_after_market_closed(tmp_path):
    """fix-target-retry-closed-market: брокер снял цели ночью — ставим их заново в начале окна торгов, без тревоги."""
    h = Harness(tmp_path)
    opens = NOW + timedelta(hours=2, minutes=50)
    asked = []
    h.broker.set_order_window(lambda key, now: asked.append(key) or opens.replace(tzinfo=None))
    h.filled()
    h.api.failures += [_closed(), _closed()]
    h.broker.service(h.clock())
    posts = len(h.api.posts())
    assert asked == [NG, NG] and "exit_rejected" not in h.kinds()
    for _ in range(170):                                  # до открытия — ни одной новой заявки
        h.broker.service(h.clock.advance(60))
    assert len(h.api.posts()) == posts and h.clock() == opens   # ждём ещё 10 с запаса
    h.broker.service(h.clock.advance(60))
    assert len(h.api.posts()) == posts + 2 and "exit_rejected" not in h.kinds()
    assert [call[5] for call in h.api.posts()[-2:]] == [D("2.912"), D("2.978")]


def test_target_closed_without_schedule_retries_every_five_minutes(tmp_path):
    h = Harness(tmp_path)
    h.broker.set_order_window(lambda key, now: (_ for _ in ()).throw(RuntimeError("нет базы")))
    h.filled()
    h.api.failures += [_closed(), _closed(), _closed()]
    h.broker.service(h.clock())
    posts = len(h.api.posts())
    h.broker.service(h.clock.advance(299))
    assert len(h.api.posts()) == posts
    h.broker.service(h.clock.advance(1))
    assert len(h.api.posts()) == posts + 2 and "exit_rejected" not in h.kinds()


def test_target_schedule_wait_capped(tmp_path):
    """Ошибка расписания задерживает цель не дольше шести часов."""
    h = Harness(tmp_path)
    h.broker.set_order_window(lambda key, now: now + timedelta(days=3))
    h.filled()
    h.api.failures += [_closed(), _closed()]
    h.broker.service(h.clock())
    posts = len(h.api.posts())
    h.broker.service(h.clock.advance(6 * 3600 - 1))
    assert len(h.api.posts()) == posts
    h.broker.service(h.clock.advance(2))
    assert len(h.api.posts()) == posts + 2


def test_target_reject_alarm_again_after_placed(tmp_path):
    """Тревога об отказе цели — о первом отказе после каждой успешной постановки, ночной «торги закрыты» не в счёт."""
    h = Harness(tmp_path)
    rejected = OrderFailure("rejected", "INVALID_ARGUMENT", "30042", "недостаточно средств")
    h.filled()
    h.api.failures += [_closed(), rejected]
    h.broker.service(h.clock())
    assert h.kinds().count("exit_rejected") == 1
    first = h.api.posts("limit")[1][2]
    h.broker.service(h.clock.advance(301))           # обе цели встали
    targets = [call[2] for call in h.api.posts("limit")[-2:]]
    assert first not in targets
    for key in targets:                               # брокер снял их в конце дня
        h.broker.ingest(h.api.cancelled(key))
    h.api.failures += [rejected]
    h.broker.service(h.clock.advance(1))
    assert h.kinds().count("exit_rejected") == 2


def test_consumed_execution_not_emitted_again(tmp_path):
    h = Harness(tmp_path)
    key = h.filled()
    assert h.ledger.pending_executions() and h.drain() == []
    assert h.ledger.pending_executions() == []
    assert h.ledger.get(key).state == "filled"


def test_margin_from_futures_margin_replaces_core_card(tmp_path):
    h = Harness(tmp_path)
    assert h.broker.refresh_margins(NOW) == [NG]
    assert h.broker.contract_for(NG).go_buy == pytest.approx(6228.44)
    assert h.broker.refresh_margins(NOW + timedelta(hours=1)) == []


def _margin_calls(h):
    return [call for call in h.api.calls if call[0] == "margin"]


def test_margin_refusal_retries_after_pause_not_every_step(tmp_path):
    """Финам 03.12: ГО BR-12.26 отклонялось, и контур спрашивал снова на каждом шаге — дважды в секунду."""
    h = Harness(tmp_path)
    h.api.margin_failures.append(OrderFailure("rejected", "INVALID_ARGUMENT"))
    assert h.broker.refresh_margins(NOW) == []
    for seconds in (1, 2, 60, 299):
        assert h.broker.refresh_margins(NOW + timedelta(seconds=seconds)) == []
    assert len(_margin_calls(h)) == 1                          # за 5 минут — один запрос
    assert h.broker.refresh_margins(NOW + timedelta(minutes=5)) == [NG]
    assert h.broker.contract_for(NG).go_buy == pytest.approx(6228.44)
    assert len(_margin_calls(h)) == 2


def test_margin_retry_pause_not_longer_than_refresh_period(tmp_path):
    h = Harness(tmp_path)
    h.broker = live_broker(h.api, h.ledger, contour="sandbox", clock=h.clock, margin_every=timedelta(minutes=2))
    h.broker.set_contracts({NG: NG_META})
    h.api.margin_failures.append(OrderFailure("unavailable", "UNAVAILABLE"))
    assert h.broker.refresh_margins(NOW) == []
    assert h.broker.refresh_margins(NOW + timedelta(minutes=2)) == [NG]


def test_expired_contract_margin_not_requested(tmp_path):
    """Карточка истёкшего контракта остаётся у контура, но ГО по ней брокера не спрашивают."""
    from dataclasses import replace

    h = Harness(tmp_path)
    h.broker.set_contracts({NG: replace(NG_META, expiration_date=datetime(2026, 10, 30, 9, 0))})
    assert h.broker.refresh_margins(NOW) == []
    assert _margin_calls(h) == []
    assert h.broker.contract_for(NG) is not None


def test_sell_side_entry_and_cancel_without_live_orders(tmp_path):
    h = Harness(tmp_path)
    h.broker.register_trade(_plan("short-1", side="SELL"))
    answer = h.broker.submit(OpenTrade("s", "short-1", 0, "signal", 1, EntryOrderType.LIMIT, D("2.8451")), NOW)
    assert answer.status is ExecutionStatus.ACK and h.api.posts()[-1][5] == D("2.846")
    h.broker.ingest(h.api.cancelled(order_key("s")))
    assert [e.reason for e in h.drain()] == ["broker-cancelled"]
    assert h.ledger.get(order_key("s")).state == CANCELLED
    assert h.broker.submit(CancelEntry("c", "short-1", 1, "entry-timeout"), NOW).status is ExecutionStatus.CANCEL


def test_broker_has_everything_trade_manager_and_bar_loop_call(tmp_path):
    """Сборка: методы, которые зовут TradeManager (через getattr тоже) и исполнение по барам контура."""
    broker = Harness(tmp_path).broker
    for name in ("submit", "register_trade", "resume_trade", "trade_state", "has_recovery_guard_close",
                 "contract_for", "set_contracts", "set_names", "track_bar", "drain_addressed_events", "drain_events"):
        assert callable(getattr(broker, name)), name


def test_trading_bot_strategy_cache_grows_with_added_binding():
    from src.bot.trading_bot import TradingBot
    from src.strategies.contracts import Assignment

    future: dict = {}
    built = []
    bot = TradingBot(instruments=[], bus=None, strategy_map={"macd_rsi_stoch": {}}, data_cache=None, timeline=None,
                     strategy_factory=lambda name, config: built.append(name) or object(),
                     share_strategies={}, future_strategies=future)
    assert bot._strategy_cache == {}
    future["NG"] = [Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", timeframe="15m")]
    assert set(bot._strategy_cache) == {("macd_rsi_stoch", "15m")} and built == ["macd_rsi_stoch"]
    assert bot._strategy_cache and built == ["macd_rsi_stoch"], "уже построенная стратегия не пересоздаётся"


# --- песочница 11.11: исполнение в штуках вместо лотов -------------------------
def test_executed_lots_from_shares():
    share = PriceCard("uid-gazp", D("0.01"), D("0.1"), lot=10, future=False)
    assert executed_lots(share, 100, 10) == 10        # штуки: больше заявленного и кратно лоту
    assert executed_lots(share, 10, 10) == 10
    assert executed_lots(share, 7, 10) == 7
    assert executed_lots(share, 15, 10) == 15         # не кратно лоту — число брокера как есть
    assert executed_lots(PriceCard(NG, D("0.001"), D("8.08664")), 20, 10) == 20   # лот 1


def _share_harness(tmp_path):
    from src.portfolio import ContractMeta

    h = Harness(tmp_path)
    h.broker.set_contracts({NG: ContractMeta(NG, 0.01, 0.1, 0, 0)})     # акция, лот 10 (как GAZP)
    return h


def test_order_state_in_shares_after_stream_trade_does_not_divide_by_zero(tmp_path):
    """Песочница 11.11, GAZP: сделка стрима провела 10 лотов, затем ``GetOrderState`` без ``stages``
    отдал ``lots_executed=100`` (штуки) — досверка делила на нулевой остаток каждую секунду."""
    from dataclasses import replace

    h = _share_harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    h.broker.ingest(_stream_fill(h, key, 10, "116.82"))
    assert _entry_lots(h.drain()) == 10
    h.api.orders[key] = replace(h.api.orders[key], status="fill", lots_executed=100, trades=(),
                                executed_rub=D("11682.00"), initial_rub=D("11682.00"), executed_fee=D("5.84"))
    h.broker.resync(h.clock())
    h.broker.service(h.clock.advance(1))
    assert h.drain() == []                                      # лишнего исполнения нет
    assert [e.lots for e in h.ledger.executions(key)] == [10]
    row = h.ledger.get(key)
    assert row.lots_executed == 10 and row.state == "filled"
    assert h.broker.trade_state("trade-ng-1").position == 10


def test_order_state_in_shares_without_trades_books_lots(tmp_path):
    """Без сделок стрима остаток проводится по сумме заявки — в лотах, по цене штуки."""
    from dataclasses import replace

    h = _share_harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    h.api.orders[key] = replace(h.api.orders[key], status="fill", lots_executed=100, trades=(),
                                executed_rub=D("11682.00"), initial_rub=D("11682.00"))
    h.broker.resync(h.clock())
    events = h.drain()
    assert [(e.filled_quantity, e.price) for e in events] == [(10, D("116.82"))]
    assert h.ledger.get(key).lots_executed == 10


def test_order_state_over_order_lots_is_ignored_without_resync(tmp_path):
    """Брокер исполнил больше лотов заявки, и это не штуки: исполнения нет, досверка не зацикливается."""
    from dataclasses import replace

    h = _share_harness(tmp_path)
    action, _ = h.open(lots=10)
    key = order_key(action.command_id)
    h.broker.ingest(_stream_fill(h, key, 10, "116.82"))
    h.drain()
    over = replace(h.api.orders[key], status="fill", lots_executed=15, trades=(),
                   executed_rub=D("1752.30"), initial_rub=D("1168.20"))
    h.api.orders[key] = over
    h.broker.ingest(over)                                       # стрим: «исполнена» с лишними лотами
    for _ in range(3):
        h.broker.service(h.clock.advance(1))
    assert h.drain() == [] and [e.lots for e in h.ledger.executions(key)] == [10]
    assert not [call for call in h.api.calls if call[0] == "state"]      # досверки по лишним лотам нет


def test_entry_lots_limit_asks_broker_only_on_account(tmp_path):
    """«Счёт» спрашивает ``GetMaxLots`` по цене заявки; песочница — нет (fix 30042, 18.11)."""
    sandbox = Harness(tmp_path)
    assert sandbox.broker.entry_lots_limit(NG, "SELL", D("2.8451")) is None
    assert not [call for call in sandbox.api.calls if call[0] == "max-lots"]

    api, clock = FakeApi(), Clock()
    broker = live_broker(api, OrderLedger(tmp_path / "account.sqlite3"), contour="account", clock=clock,
                           margin=True)
    broker.set_contracts({NG: NG_META})
    api.max_lots_answer = 2
    assert broker.entry_lots_limit(NG, "SELL", D("2.8451")) == 2
    assert api.calls[-1] == ("max-lots", NG, "SELL", D("2.846"))   # цена заявки: продажа вверх на сетку
    api.max_lots_answer = OrderFailure("unknown", "DEADLINE_EXCEEDED")
    assert broker.entry_lots_limit(NG, "BUY", D("2.845")) is None   # сбой не запрещает вход


def test_api_max_lots_takes_larger_of_cash_and_margin_for_side():
    """Ответ счёта …7029 18.11 по BR: без плеча 0, с плечом 2 — лимит 2; запрос с ценой заявки."""
    from t_tech.invest import schemas as s

    from src.broker_contour.tinvest.api import TInvestApi

    class Gateway:
        def __init__(self):
            self.requests = []

        def call(self, method, **kwargs):
            self.requests.append((method, kwargs["request"]))
            return s.GetMaxLotsResponse(buy_limits=s.BuyLimitsView(buy_max_lots=0),
                                        buy_margin_limits=s.BuyLimitsView(buy_max_lots=3),
                                        sell_limits=s.SellLimitsView(sell_max_lots=0),
                                        sell_margin_limits=s.SellLimitsView(sell_max_lots=2))

    gateway = Gateway()
    api = TInvestApi(gateway, "acc-0000")
    assert api.max_lots("uid-br", "SELL", D("92.85")) == 2
    assert api.max_lots("uid-br", "BUY", D("92.85")) == 3
    method, request = gateway.requests[0]
    assert method == "orders.get_max_lots" and request.instrument_id == "uid-br" and request.account_id == "acc-0000"
    assert request.price.units == 92 and request.price.nano == 850000000



def test_api_post_stop_with_expiry_is_good_till_date():
    """Стоп-вход (add-broker-stop-entry-and-exits): ``GOOD_TILL_DATE`` со сроком; без срока — «до отмены»."""
    from t_tech.invest import schemas as s

    from src.broker_contour.tinvest.api import TInvestApi

    class Gateway:
        def __init__(self):
            self.calls = []

        def call(self, method, **kwargs):
            self.calls.append((method, kwargs))
            return SimpleNamespace(stop_order_id="stop-1")

    from types import SimpleNamespace

    gateway = Gateway()
    api = TInvestApi(gateway, "acc-0000")
    expires = NOW + timedelta(minutes=20)
    assert api.post_stop("uid-si", "BUY", 2, D("102.0"), "key-1", expires_at=expires) == "stop-1"
    method, kwargs = gateway.calls[0]
    assert method == "stop_orders.post_stop_order"
    assert kwargs["expiration_type"] is s.StopOrderExpirationType.STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_DATE
    assert kwargs["expire_date"] == expires and kwargs["direction"] is s.StopOrderDirection.STOP_ORDER_DIRECTION_BUY
    assert kwargs["stop_order_type"] is s.StopOrderType.STOP_ORDER_TYPE_STOP_LOSS
    api.post_stop("uid-si", "SELL", 2, D("99.0"), "key-2")
    _, kwargs = gateway.calls[1]
    assert kwargs["expiration_type"] is s.StopOrderExpirationType.STOP_ORDER_EXPIRATION_TYPE_GOOD_TILL_CANCEL
    assert "expire_date" not in kwargs
