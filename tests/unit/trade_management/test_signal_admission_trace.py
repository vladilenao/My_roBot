"""Трасса сигнала стратегии и итог допуска в журнале (add-decision-trace-api, ``trade-journal``)."""

from dataclasses import replace

from src.market_context.models import TrendDirection
from src.strategies.contracts import SignalType
from src.strategies.evidence import SignalCondition, SignalEvidence, values
from src.trade_journal.storage import Storage

from tests.unit.trade_management.test_entry_filter_admission import _admit, _decision, _manager

EVIDENCE = SignalEvidence(rule="Покупка: три подтверждения", window=6,
                          conditions=(SignalCondition("rsi", "RSI пересёк 50", True, "2026-10-31T10:00:00Z",
                                                      values(rsi=(55.0, "index"))),),
                          values=values(price=(100.0, "price")))


def _rows(storage):
    return storage.connection.execute(
        "SELECT algorithm, outcome, reason, assignment_id, signal_id, trade_id FROM calculations "
        "WHERE signal_id IS NOT NULL ORDER BY created_at, rowid").fetchall()


def _signal(signal_type=SignalType.BUY):
    return replace(_decision(signal_type), evidence=EVIDENCE, strategy_name="macd_rsi_stoch")


class TestSignalTrace:
    def test_signal_trace_first_admission_last_on_trade(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            admission = _admit(_manager(storage), _signal(), TrendDirection.UP)
            rows = _rows(storage)
        assert admission.plan is not None
        assert rows[0][:5] == ("strategy.macd_rsi_stoch.signal", "ACCEPTED", "signal", "future-ng-macd", "signal-BUY")
        assert [row[0] for row in rows].index("filter.basic_levels") > 0
        assert rows[-1] == ("signal.admission", "ACCEPTED", "admitted", "future-ng-macd", "signal-BUY",
                            admission.plan.trade_id)

    def test_filter_rejection_is_the_admission_reason(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            _admit(_manager(storage), _signal(), TrendDirection.DOWN)
            rows = _rows(storage)
        assert rows[-1][:3] == ("signal.admission", "REJECTED", "filter-rejected")
        assert rows[-1][5] is None

    def test_rejection_without_own_trace_gets_admission(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            manager = _manager(storage)
            manager._contract_expiring = lambda *args: True
            admission = _admit(manager, _signal(), TrendDirection.UP)
            rows = _rows(storage)
        assert [item.code for item in admission.rejections] == ["contract-expiring"]
        assert [row[:3] for row in rows] == [("strategy.macd_rsi_stoch.signal", "ACCEPTED", "signal"),
                                             ("signal.admission", "REJECTED", "contract-expiring")]

    def test_two_bindings_two_traces(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            manager = _manager(storage)
            manager._contract_expiring = lambda *args: True
            for binding in ("future-ng-macd", "future-ng-macd-2"):
                signal = replace(_signal(), event_id=f"{binding}:NGX6:15m:2026-10-31T13:00:00:BUY")
                manager.actions_for_signal(_binding(binding),
                                           signal, *_rest())
            rows = _rows(storage)
        assert sorted(row[3] for row in rows if row[0].startswith("strategy.")) == ["future-ng-macd",
                                                                                   "future-ng-macd-2"]

    def test_hold_writes_nothing(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            _admit(_manager(storage), _signal(SignalType.HOLD), TrendDirection.UP)
            assert _rows(storage) == []

    def test_signal_of_own_trade_is_in_position(self, tmp_path):
        with Storage(tmp_path / "trades.sqlite3") as storage:
            manager = _manager(storage)
            opening = _admit(manager, _signal(), TrendDirection.UP)
            again = replace(_signal(), event_id="signal-BUY-2")
            _admit(manager, again, TrendDirection.UP)
            last = _rows(storage)[-1]
        assert last[:3] == ("signal.admission", "ACCEPTED", "in-position")
        assert last[5] == opening.plan.trade_id


def _binding(binding_id):
    from types import SimpleNamespace

    return SimpleNamespace(id=binding_id, strategy="macd_rsi_stoch", management="levels_rr",
                           filter_profile="basic_levels", priority=0, timeframe="15m")


def _rest():
    from tests.unit.trade_management.test_entry_filter_admission import _context
    from tests.unit.trade_management.test_signal_pipeline import INSTRUMENT, _frame

    return INSTRUMENT, _frame([100.0] * 25), _context(TrendDirection.UP)
