"""Порт ClusterBarsView, колонки кадра и ожидание бара (add-cluster-bars-feed, design 4–8)."""

from datetime import datetime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from src.clusters.bars import ClusterBarState
from src.clusters.bars_store import ClusterBarStore
from src.clusters.bars_view import (
    COLUMNS, ClusterBarInputs, EmulatorClusterBarsView, NoClusterBarsView, StoreClusterBarsView, cluster_bar_pairs,
)
from src.part_about import StrategyAbout
from src.strategies.contracts import Assignment
from src.strategies.registry import strategy_names, strategy_needs
from tests.unit.clusters.bars_helpers import T0, UID, bar_dict, record

SBER = SimpleNamespace(ticker="SBER", instrument_type="share", uid=UID, short_name="SBER")
NEEDS = {"cluster_probe": {"cluster_bars"}}


def _needs(name):
    return NEEDS.get(name, set())


def _binding(strategy="cluster_probe", timeframe="5m"):
    return Assignment(id=f"share-sber-{strategy}", strategy=strategy, management="levels_rr", timeframe=timeframe)


def _store_view(tmp_path, records=(), received_at=T0 + timedelta(minutes=5, seconds=7)):
    """Бары записаны ядром через 7 с после закрытия первого бара."""
    store = ClusterBarStore(tmp_path / "cluster-bars.sqlite3")
    if records:
        store.write([(f"{n}-0", item) for n, item in enumerate(records, 1)], received_at=received_at)
    return StoreClusterBarsView(store, "bars-v1")


def _frame(start=T0, bars=4):
    return pd.DataFrame({"datetime": [(start + timedelta(minutes=5 * n)).replace(tzinfo=None) for n in range(bars)],
                         "open": 1.0, "high": 2.0, "low": 0.5, "close": 1.5, "volume": 10})


# ── порт ──
def test_store_view_states(tmp_path):
    view = _store_view(tmp_path, [record()])
    found = view.bar(SBER, "5m", T0)
    assert (found.state, found.bar.label, found.matched_by) == (ClusterBarState.PRELIMINARY, "DU1", "uid")
    assert view.bar(SBER, "5m", T0 + timedelta(minutes=5)).state is ClusterBarState.MISSING
    assert list(view.bars(SBER, "5m", T0, T0 + timedelta(hours=1))) == [T0]


def test_store_view_uses_uid_resolver(tmp_path):
    store = ClusterBarStore(tmp_path / "cluster-bars.sqlite3")
    store.write([("1-0", record())])
    no_card = SimpleNamespace(ticker="SBER", instrument_type="share", uid=None)
    view = StoreClusterBarsView(store, "bars-v1", uid_for=lambda instrument: UID)
    assert view.bar(no_card, "5m", T0).matched_by == "uid"


def test_no_view_is_always_missing():
    view = NoClusterBarsView()
    assert view.bar(SBER, "5m", T0).state is ClusterBarState.MISSING
    assert view.bars(SBER, "5m", T0, T0) == {} and view.last_read_at() is None


def test_last_read_at(tmp_path):
    view = _store_view(tmp_path)
    assert view.last_read_at() is None
    view._store.set_state("last_read_at", "2026-12-10T10:05:01.000000Z")
    assert view.last_read_at() == datetime.fromisoformat("2026-12-10T10:05:01+00:00")


# ── колонки кадра ──
def test_enrich_adds_columns_with_missing(tmp_path):
    view = _store_view(tmp_path, [record(), record(bar_dict(open_time=T0 + timedelta(minutes=10), label="SD2"))])
    inputs = ClusterBarInputs(view, wait_secs=20, needs=_needs)
    frame = _frame()
    enriched = inputs.enrich(SBER, _binding(), frame, T0 + timedelta(minutes=30))
    assert set(COLUMNS) <= set(enriched.columns)
    assert list(enriched["cluster_state"]) == ["preliminary", "missing", "preliminary", "missing"]
    assert list(enriched["cluster_label"]) == ["DU1", None, "SD2", None]
    assert "cluster_state" not in frame.columns  # кадр кэша не меняется


def test_enrich_without_need_returns_same_frame(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path, [record()]), wait_secs=20, needs=_needs)
    frame = _frame()
    assert inputs.enrich(SBER, _binding("macd_rsi_stoch"), frame, T0 + timedelta(hours=1)) is frame


def test_enrich_no_lookahead(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path, [record()]), wait_secs=20, needs=_needs)
    early = inputs.enrich(SBER, _binding(), _frame(bars=1), T0 + timedelta(minutes=5, seconds=3))
    assert early["cluster_state"].iloc[0] == "missing"  # ещё не записан ядром
    arrived = inputs.enrich(SBER, _binding(), _frame(bars=1), T0 + timedelta(minutes=5, seconds=8))
    assert arrived["cluster_state"].iloc[0] == "preliminary"


def test_enrich_hides_bar_before_its_close():
    view = EmulatorClusterBarsView(_Provider([bar_dict(revision="final")]), "bars-v1", clock=_Clock(T0),
                                   start=T0, end=T0 + timedelta(days=1), depth=0)
    inputs = ClusterBarInputs(view, wait_secs=20, needs=_needs)
    assert inputs.enrich(SBER, _binding(), _frame(bars=1), T0 + timedelta(minutes=4))["cluster_state"].iloc[0] \
        == "missing"
    assert inputs.enrich(SBER, _binding(), _frame(bars=1), T0 + timedelta(minutes=5))["cluster_state"].iloc[0] \
        == "final"


def test_enrich_unsupported_timeframe_is_missing(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path, [record()]), wait_secs=20, needs=_needs)
    enriched = inputs.enrich(SBER, _binding(timeframe="4h"), _frame(bars=2), T0 + timedelta(days=1))
    assert set(enriched["cluster_state"]) == {"missing"}


def test_enrich_read_error_is_missing(caplog):
    class Broken(NoClusterBarsView):
        def bars(self, *args, **kwargs):
            raise OSError("disk")

    inputs = ClusterBarInputs(Broken(), wait_secs=20, needs=_needs)
    enriched = inputs.enrich(SBER, _binding(), _frame(bars=1), T0 + timedelta(hours=1))
    assert enriched["cluster_state"].iloc[0] == "missing"
    assert "OSError" in caplog.text


# ── ожидание ──
CLOSE = T0 + timedelta(minutes=5)


def test_pending_until_deadline(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path), wait_secs=20, needs=_needs)
    deadline = inputs.pending(SBER, _binding(), CLOSE.replace(tzinfo=None), CLOSE + timedelta(seconds=2))
    assert deadline == (CLOSE + timedelta(seconds=20)).replace(tzinfo=None)
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=20)) is None


def test_pending_stops_when_bar_arrives(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path, [record()]), wait_secs=20, needs=_needs)
    assert inputs.pending(SBER, _binding(), CLOSE, CLOSE + timedelta(seconds=8)) is None


@pytest.mark.parametrize("case", ["no_need", "no_stream", "zero_wait", "old_bar", "unsupported_tf"])
def test_pending_does_not_wait(tmp_path, case):
    view = NoClusterBarsView() if case == "no_stream" else _store_view(tmp_path)
    inputs = ClusterBarInputs(view, wait_secs=0 if case == "zero_wait" else 20, needs=_needs)
    binding = _binding("macd_rsi_stoch" if case == "no_need" else "cluster_probe",
                       timeframe="4h" if case == "unsupported_tf" else "5m")
    now = CLOSE + (timedelta(hours=1) if case == "old_bar" else timedelta(seconds=2))
    assert inputs.pending(SBER, binding, CLOSE, now) is None


# ── история ──
class _Client:
    def __init__(self, rows, calls):
        self.rows, self.calls = rows, calls

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def cluster_bars(self, **kwargs):
        self.calls.append(kwargs)
        return self.rows


class _Provider:
    def __init__(self, rows):
        self.rows, self.calls = rows, []

    def client_context(self, token=None):
        return _Client(self.rows, self.calls)


class _Clock:
    def __init__(self, now):
        self.moment = now

    def now(self):
        return self.moment


def test_emulator_view_loads_once_and_hides_future():
    provider = _Provider([bar_dict(revision="final"), bar_dict(open_time=T0 + timedelta(minutes=5), revision="final")])
    clock = _Clock(T0.replace(tzinfo=None) + timedelta(minutes=5))
    view = EmulatorClusterBarsView(provider, "bars-v1", clock=clock, start=T0, end=T0 + timedelta(days=1), depth=10)
    assert view.bar(SBER, "5m", T0).state is ClusterBarState.FINAL
    assert view.bar(SBER, "5m", T0 + timedelta(minutes=5)).state is ClusterBarState.MISSING
    clock.moment += timedelta(minutes=5)
    assert len(view.bars(SBER, "5m", T0, T0 + timedelta(hours=1))) == 2
    assert len(provider.calls) == 1
    call = provider.calls[0]
    assert (call["instrument_id"], call["timeframe"], call["classifier_version"]) == (UID, "5m", "bars-v1")
    assert call["from_"] == T0 - timedelta(minutes=50)
    assert view.last_read_at() is None


def test_emulator_view_without_uid_is_missing():
    provider = _Provider([bar_dict()])
    view = EmulatorClusterBarsView(provider, "bars-v1", clock=_Clock(T0 + timedelta(days=1)), start=T0,
                                   end=T0 + timedelta(days=1), depth=0)
    assert view.bar(SimpleNamespace(ticker="SBER", uid=None), "5m", T0).state is ClusterBarState.MISSING
    assert provider.calls == []


# ── потребность стратегии ──
def test_current_strategies_need_nothing():
    # Кластерные бары нужны только cluster_reversal (add-cluster-reversal-strategy).
    assert all(strategy_needs(name) == frozenset() for name in strategy_names() if name != "cluster_reversal")
    assert strategy_needs("cluster_reversal") == frozenset({"cluster_bars"})


def test_unknown_need_is_rejected():
    about = StrategyAbout(title="t", style="trend", summary="s", details="d", needs=frozenset({"order_book"}))
    assert any("неизвестные потребности" in problem for problem in about.problems())
    assert StrategyAbout(title="t", style="trend", summary="s", details="d",
                         needs=frozenset({"cluster_bars"})).problems() == []


def test_cluster_bar_pairs_only_for_needing_bindings():
    shares = {"SBER": [_binding(), _binding("macd_rsi_stoch", "15m")]}
    assert cluster_bar_pairs([SBER], shares, {}, needs=_needs) == ((SBER, "5m"),)


# ── кадр сопровождения и ожидание пары (add-cluster-exits-profile, КБ7) ──
def test_enrich_frame_for_management_ignores_binding_needs(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path, [record()]), wait_secs=20, needs=lambda name: set())
    early = inputs.enrich_frame(SBER, "5m", _frame(bars=1), T0 + timedelta(minutes=5, seconds=3))
    assert early["cluster_state"].iloc[0] == "missing"            # бар ещё не записан ядром
    arrived = inputs.enrich_frame(SBER, "5m", _frame(bars=2), T0 + timedelta(minutes=10))
    assert list(arrived["cluster_state"]) == ["preliminary", "missing"]
    assert list(arrived["cluster_label"]) == ["DU1", None]
    assert inputs.missing == {}                                   # счётчики пропусков привязок не трогаются


def test_pending_pair_waits_for_management_bar(tmp_path):
    inputs = ClusterBarInputs(_store_view(tmp_path), wait_secs=20, needs=lambda name: set())
    assert inputs.pending_pair(SBER, "5m", CLOSE, CLOSE + timedelta(seconds=2)) == CLOSE + timedelta(seconds=20)
    assert inputs.pending_pair(SBER, "5m", CLOSE, CLOSE + timedelta(seconds=20)) is None
    (tmp_path / "arrived").mkdir()
    arrived = ClusterBarInputs(_store_view(tmp_path / "arrived", [record()]), wait_secs=20)
    assert arrived.pending_pair(SBER, "5m", CLOSE, CLOSE + timedelta(seconds=8)) is None
    assert ClusterBarInputs(NoClusterBarsView(), wait_secs=20).pending_pair(
        SBER, "5m", CLOSE, CLOSE + timedelta(seconds=2)) is None
