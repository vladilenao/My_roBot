"""Порт кластерных баров у служб ядра, контура и истории (add-cluster-bars-feed, design 4, 7)."""

from datetime import datetime
from types import SimpleNamespace

from src.assembly import core as core_module
from src.assembly.history import HistoricalMarketServices
from src.clusters.bars_view import EmulatorClusterBarsView, NoClusterBarsView, StoreClusterBarsView
from src.clusters.settings import ClusterBarsSettings
from src.data.market_store import MarketDataStore
from tests.unit.assembly.test_feed_services import _core, _services
from tests.unit.clusters.test_store_consumer import FakeRedis

ON = ClusterBarsSettings(enabled=True)


def test_feed_services_read_core_file_only(tmp_path, monkeypatch):
    store = MarketDataStore(tmp_path / "market.sqlite3")
    services = _services(tmp_path, monkeypatch, store, _core(store))
    monkeypatch.setattr("src.config.CLUSTER_BARS_SETTINGS", ClusterBarsSettings())
    assert isinstance(services.cluster_bars(), NoClusterBarsView)
    monkeypatch.setattr("src.config.CLUSTER_BARS_SETTINGS", ON)
    view = services.cluster_bars()
    assert isinstance(view, StoreClusterBarsView) and view._store.read_only
    assert view._store.path == services.data_dir / "cluster-bars.sqlite3"
    assert not view._store.path.exists()


def test_core_starts_consumer_only_when_enabled(tmp_path, monkeypatch):
    redis = FakeRedis()
    monkeypatch.setattr(core_module, "_cluster_redis", lambda: redis)
    monkeypatch.setattr(core_module, "CLUSTER_BARS_SETTINGS", ClusterBarsSettings())
    view, consumer = core_module._live_cluster_bars(tmp_path, lambda instrument: None)
    assert isinstance(view, NoClusterBarsView) and consumer is None
    assert not (tmp_path / "cluster-bars.sqlite3").exists()

    monkeypatch.setattr(core_module, "CLUSTER_BARS_SETTINGS", ON)
    view, consumer = core_module._live_cluster_bars(tmp_path, lambda instrument: None)
    try:
        assert isinstance(view, StoreClusterBarsView) and not view._store.read_only
        assert (tmp_path / "cluster-bars.sqlite3").exists()
        assert consumer._stream == "cluster.bars" and consumer._thread_name == "cluster-bars"
    finally:
        consumer.stop()


def test_history_services_use_emulator(monkeypatch):
    services = HistoricalMarketServices.__new__(HistoricalMarketServices)
    services.clock = SimpleNamespace(start=datetime(2026, 3, 2), end=datetime(2026, 3, 31), now=lambda: None)
    services.client_provider = object()
    services.data_cache = SimpleNamespace(pair_uid=lambda instrument: "uid")
    view = services.cluster_bars()
    assert isinstance(view, EmulatorClusterBarsView) and view.classifier_version == "bars-v1"


def test_contour_builds_binding_inputs_from_services(tmp_path, monkeypatch):
    from src.assembly import contour as contour_module
    from src.catalog import BindingCatalog
    from src.clusters.bars_view import ClusterBarInputs

    monkeypatch.setattr(contour_module, "_build_runtime", lambda *args, **kwargs: SimpleNamespace(storage=None))
    # Общий реестр фильтров процесса не трогаем: его ставит сборка настоящего контура.
    monkeypatch.setattr(contour_module, "install_filters", lambda *args, **kwargs: None)
    view = NoClusterBarsView()
    services = SimpleNamespace(data_cache=SimpleNamespace(), timeline=None, cluster_gate=lambda state_dir: None,
                               cluster_bars=lambda: view)
    settings = contour_module.ContourSettings(kind="emulation", state_dir=tmp_path, channel_names=[], clock=None,
                                              session=None, client_provider=None, instruments=[],
                                              catalog=BindingCatalog(), bus=object())
    contour = contour_module.TradingContour(settings, services).build()
    assert isinstance(contour.binding_inputs, ClusterBarInputs) and contour.binding_inputs.view is view

    del services.cluster_bars
    assert contour_module.TradingContour(settings, services).build().binding_inputs is None
