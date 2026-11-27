"""Справочник процессов робота и снимок прогона истории (add-binding-catalog-store, design.md решения 2–6)."""

import io
import json
import logging
import sqlite3
from types import SimpleNamespace

import pytest

import run
from src.assembly.core_state import RUN_QUEUED, CoreStateStore
from src.assembly.history_runs import HistoryRuns, RUN_PREFIX, run_dir
from src.assembly.process import LAUNCH_FILE, contour_dir, write_launch
from src.catalog import BindingCatalog, CatalogError
from src.catalog.model import catalog_payload
from src.catalog.store import CatalogMissing, CatalogStore
from src.history.report import MarketDataSync
from src.strategies.contracts import Assignment
from tests.unit.assembly.test_history_runs import FakeProcess, _request

NG = Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", "triple_screen", 7, timeframe="1h",
                clusters="shadow")
SBER = Assignment("share-sber-flat", "flat_triangle", "levels_rr", timeframe="4h")
CATALOG = BindingCatalog.from_mappings({"SBER": [SBER]}, {"NG": [NG]})


# --- робот: импорт, снимок, сверка ------------------------------------------------------
def test_robot_imports_once_and_trades_the_stored_catalog(tmp_path, monkeypatch, caplog):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    monkeypatch.setattr(run, "BINDING_CATALOG", CATALOG)
    with caplog.at_level(logging.INFO, logger="run"):
        info = run._prepare_catalog(path)
    assert info == {"revision": 1, "config_diverged": False, "config_differences": [], "edited": False}
    assert run._catalog().revision == 1 and run._catalog().instruments == CATALOG.instruments
    assert "Справочник привязок импортирован из конфигурации в core.sqlite3: инструментов 2, привязок 2" in caplog.text

    # Правка конфигурации после импорта: торгует справочник, расхождение — предупреждение и признак.
    edited = BindingCatalog.from_mappings({"SBER": [Assignment("share-sber-flat", "flat_triangle", "levels_rr", "raw",
                                                               timeframe="4h")]}, {"NG": [NG]})
    monkeypatch.setattr(run, "BINDING_CATALOG", edited)
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="run"):
        info = run._prepare_catalog(path)
    assert info == {"revision": 1, "config_diverged": True,
                    "config_differences": [{"binding": "share-sber-flat", "change": "changed"}], "edited": False}
    assert run._catalog().binding("share-sber-flat").filter_profile == "basic_levels"
    assert "импортирован" not in caplog.text
    assert "[strategies.*] и профили конфигурации расходятся со справочником (1): share-sber-flat" in caplog.text
    assert len(CatalogStore(path).changes(limit=100)) == 1 + 2 + 2 + 7


def test_robot_refuses_catalog_with_unknown_profile(tmp_path, monkeypatch):
    path = tmp_path / "core.sqlite3"
    CatalogStore(path).import_catalog(
        BindingCatalog.from_mappings({"SBER": [Assignment("x", "flat_triangle", "gone", timeframe="1h")]}),
        source="robot.toml")
    with pytest.raises(CatalogError, match="core.sqlite3: привязка 'x' ссылается на неизвестный management 'gone'"):
        run._prepare_catalog(path)


def test_robot_start_stops_on_catalog_error(tmp_path, monkeypatch):
    said = []
    monkeypatch.setattr(run, "ROBOT_CONTROL_TOKEN", "control-test-key")
    monkeypatch.setattr(run, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(run, "_say", said.append)
    monkeypatch.setattr(run, "_prepare_catalog", lambda path: (_ for _ in ()).throw(CatalogError("плохая привязка")))
    assert run._run_robot(tmp_path) == 2
    assert said == ["Робот не запущен: справочник привязок — плохая привязка"]


# --- процессы контуров -----------------------------------------------------------------
@pytest.fixture
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(run, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(run, "setup_logging", lambda **kw: None)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    write_launch(contour_dir(tmp_path, "emulation"), {"contour_id": "emulation", "kind": "emulation",
                                                      "instruments": [], "contracts": {}})
    return tmp_path


def test_contour_without_catalog_exits_with_2(data_dir, capsys):
    CoreStateStore(data_dir / "core.sqlite3")
    assert run.main(["--contour", "emulation"]) == 2
    assert "Справочник привязок не загружен: core.sqlite3: справочника инструментов и привязок нет" in \
        capsys.readouterr().out
    assert not (contour_dir(data_dir, "emulation") / "trades.sqlite3").exists()


def test_contour_reads_catalog_read_only(data_dir, monkeypatch):
    CatalogStore(data_dir / "core.sqlite3").import_catalog(CATALOG, source="robot.toml")
    seen = {}

    class Contour:
        def __init__(self, settings, services):
            seen["catalog"] = settings.catalog

        def build(self):
            raise RuntimeError("достаточно")

        def close(self):
            pass

    monkeypatch.setattr(run, "TradingContour", Contour)
    monkeypatch.setattr(run, "_contour_portfolio_pct", lambda kind: None)
    monkeypatch.setattr(run, "_contour_commission_pct", lambda kind: None)
    with pytest.raises(RuntimeError, match="достаточно"):
        run.main(["--contour", "emulation"])
    assert seen["catalog"].revision == 1 and seen["catalog"].instruments == CATALOG.instruments
    assert run._CATALOG is None                       # снимок — на время процесса


# --- прогон истории --------------------------------------------------------------------
def test_history_catalog_comes_from_launch_then_from_database(tmp_path):
    snapshot = BindingCatalog(CATALOG.instruments, 5)
    assert run._history_catalog({"catalog": catalog_payload(snapshot)}, tmp_path) == snapshot
    with pytest.raises(CatalogMissing):
        run._history_catalog({}, tmp_path)
    CatalogStore(tmp_path / "core.sqlite3").import_catalog(CATALOG, source="robot.toml")
    assert run._history_catalog({}, tmp_path).revision == 1
    broken = catalog_payload(BindingCatalog.from_mappings({"SBER": [Assignment("x", "a", "gone", timeframe="1h")]}))
    with pytest.raises(CatalogError, match="launch.json: привязка 'x'"):
        run._history_catalog({"catalog": broken}, tmp_path)


def _queue(tmp_path, catalog):
    FakeProcess.started = []
    store = CoreStateStore(tmp_path / "core.sqlite3")
    queue = HistoryRuns(store, tmp_path, max_runs=2, version="7.1.0", heartbeat_timeout=30,
                        share_strategies=catalog.share, future_strategies=catalog.future, provider_factory=object,
                        prepare=lambda provider: (MarketDataSync(status="synchronized", snapshot_generation=1), 1,
                                                  "импорт подтверждён"),
                        process_factory=FakeProcess, say=lambda text: None, catalog=catalog)
    return SimpleNamespace(queue=queue, store=store)


def test_run_fixes_catalog_snapshot_at_submit(tmp_path):
    stored = BindingCatalog(CATALOG.instruments, 3)
    runs = _queue(tmp_path, stored)
    status, payload = runs.queue.submit(_request("NG"))
    assert status == 202 and payload["state"] == RUN_QUEUED and payload["catalog_revision"] == 3
    assert payload["bindings"] == [{"id": "future-ng-macd", "instrument": "NG", "strategy": "macd_rsi_stoch",
                                    "timeframe": "1h", "filter": "triple_screen", "management": "levels_rr",
                                    "priority": 7, "clusters": "shadow"}]
    row = runs.store.history_run(RUN_PREFIX + payload["id"])
    # Снимок — весь справочник, а не только привязки прогона.
    assert row.catalog == catalog_payload(stored)

    runs.queue._fill()
    launch = json.loads((run_dir(tmp_path, RUN_PREFIX + payload["id"]) / LAUNCH_FILE).read_text(encoding="utf-8"))
    assert launch["catalog"] == catalog_payload(stored)


def test_run_of_previous_version_has_no_snapshot(tmp_path):
    runs = _queue(tmp_path, CATALOG)
    runs.store.add_history_run("history-20261024-091000", "20261024-091000",
                               {"from": "2026-09-01 10:00", "to": "2026-09-08 10:00", "pause": 0.0,
                                "instruments": ["NG"]})
    assert runs.queue.run("20261024-091000")["catalog_revision"] is None
    runs.queue._fill()
    launch = json.loads((run_dir(tmp_path, "history-20261024-091000") / LAUNCH_FILE).read_text(encoding="utf-8"))
    assert "catalog" not in launch


def test_history_process_trades_its_snapshot_not_the_current_catalog(tmp_path, monkeypatch):
    """Справочник изменился после постановки — процесс прогона торгует снимком из ``launch.json``."""
    CatalogStore(tmp_path / "core.sqlite3").import_catalog(BindingCatalog.from_mappings({"GAZP": [SBER]}),
                                                           source="robot.toml")
    with sqlite3.connect(tmp_path / "core.sqlite3") as conn:
        assert conn.execute("SELECT COUNT(*) FROM catalog_bindings").fetchone()[0] == 1
    seen = {}

    def fake_history(*args, **kwargs):
        seen["catalog"] = run._catalog()
        return 0

    name = "20261126-100000"
    directory = run_dir(tmp_path, RUN_PREFIX + name)
    directory.mkdir(parents=True)
    write_launch(directory, {"contour_id": RUN_PREFIX + name, "kind": "history", "from": "2026-09-01 10:00",
                             "to": "2026-09-02 10:00", "pause": 0, "instruments": ["NG"],
                             "market_data_sync": {}, "snapshot_generation": None,
                             "catalog": catalog_payload(BindingCatalog(CATALOG.instruments, 1))})
    monkeypatch.setattr(run, "runtime_dir", lambda: tmp_path)
    monkeypatch.setattr(run, "setup_logging", lambda **kw: None)
    monkeypatch.setattr(run, "_run_history", fake_history)
    monkeypatch.setattr(run, "CONTOURS_HEARTBEAT_SECS", 0.05)
    monkeypatch.setattr("signal.signal", lambda *args: None)
    monkeypatch.setattr("sys.stdin", io.StringIO(""))
    assert run.main(["--contour", "history", name]) == 0
    assert seen["catalog"].instruments == CATALOG.instruments


# --- правка справочника на ходу (add-binding-catalog-edit) ---------------------------------
def test_robot_catalog_commands_refresh_process_snapshot(tmp_path, monkeypatch):
    from src.bot import control_views as views
    from src.catalog.live import LiveCards

    path = tmp_path / "core.sqlite3"
    core_state = CoreStateStore(path)
    monkeypatch.setattr(run, "BINDING_CATALOG", CATALOG)
    try:
        info = run._prepare_catalog(path)
        live = run._live_catalog(path)
        cards = run._binding_cards()
        assert isinstance(cards, LiveCards) and cards["share-sber-flat"]["filter"] == "basic_levels"
        view = run._catalog_view(tmp_path, core_state, {}, lambda: info)
        assert view.commands is not None and view.confirm == {"account": "Счёт", "finam": "Счёт Финам"}
        live.on_change(lambda catalog: info.update(revision=catalog.revision, edited=True))
        status, payload, headers = view.commands.handle(
            "PATCH", views.CATALOG_BINDINGS + "/share-sber-flat", {"filter": "raw"}, 1)
        assert status == 200 and headers["ETag"] == '"2"'
        # Снимок процесса робота и карточки слоя API — новой ревизии; сводка ядра — тоже.
        assert run._catalog().revision == 2 and run._catalog().binding("share-sber-flat").filter_profile == "raw"
        assert cards["share-sber-flat"]["filter"] == "raw" and info["revision"] == 2 and info["edited"] is True
        # Новый ТФ: ядро соберёт его после перезапуска — ответ команды говорит об этом.
        status, payload, _ = view.commands.handle("POST", views.CATALOG_BINDINGS + "/share-sber-flat/copy",
                                                  {"timeframe": "1d", "status": "active"}, None)
        assert status == 201 and any("1d" in notice for notice in payload["notices"])
    finally:
        run._use_catalog(None)
        run._use_live(None)


def test_contour_follower_reads_store_readonly(tmp_path, monkeypatch):
    path = tmp_path / "core.sqlite3"
    CoreStateStore(path)
    CatalogStore(path).import_catalog(CATALOG, source="robot.toml")
    try:
        run._process_catalog(tmp_path)
        follower = run._catalog_follower(tmp_path, "sandbox")
        CatalogStore(path).update_binding("share-sber-flat", {"priority": 4}, validate=lambda assignment: None)
        update = follower.poll()
        assert update.catalog.revision == 2 and update.changed == {"share-sber-flat"}
    finally:
        run._use_catalog(None)
