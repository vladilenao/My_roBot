"""Кластерные бары в истории, предпроверка, отчёт и секция [cluster_bars] (add-cluster-bars-feed, design 7, 9, 10)."""

import json
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest

from src.api.emulator_client import EmulatorError, HistoricalClient
from src.clusters.settings import ClusterBarsSettings
from src.config_loader import ConfigError, load_config
from src.history.cluster_bars_check import check_cluster_bars, cluster_bar_targets, uncovered
from src.history.report import write_report
from src.strategies.contracts import Assignment
from tests.unit.clusters.bars_helpers import UID, bar_dict
from tests.unit.test_emulator_client import _Http
from tests.unit.test_history_report import _metrics, _storage_with_round_trip

START, END = datetime(2026, 3, 2), datetime(2026, 3, 31)


def _query(url):
    return {key: value[0] for key, value in parse_qs(urlparse(url).query).items()}


# ── клиент эмулятора ──
class _Pages(_Http):
    """Две страницы /cluster-bars по курсору и одна /coverage."""

    def __call__(self, url, timeout=None):
        self.calls.append((url, timeout))
        from tests.unit.test_emulator_client import _Response

        query = _query(url)
        if "/cluster-bars/coverage" in url:
            return _Response({"snapshot_generation": 42, "classifier_version": "bars-v1", "count": 2})
        if "cursor" not in query:
            return _Response({"snapshot_generation": 42, "classifier_version": "bars-v1",
                              "bars": [bar_dict()], "next_cursor": "c1"})
        return _Response({"snapshot_generation": 42, "classifier_version": "bars-v1",
                          "bars": [bar_dict(revision="final")], "next_cursor": None})


def test_client_reads_all_pages_on_snapshot():
    http = _Pages({})
    with patch("src.api.emulator_client.request.urlopen", http):
        client = HistoricalClient("http://emulator.test", snapshot_generation=42)
        rows = client.cluster_bars(instrument_id=UID, timeframe="5m", classifier_version="bars-v1",
                                   from_=START, to=END)
        coverage = client.cluster_bars_coverage(instrument_id=UID, timeframe="5m", classifier_version="bars-v1",
                                                from_=START, to=END)
    assert [row["revision"] for row in rows] == ["preliminary", "final"]
    assert coverage["count"] == 2
    first = _query(http.urls()[0])
    assert (first["instrument_id"], first["interval"], first["classifier_version"], first["snapshot_generation"]) \
        == (UID, "5m", "bars-v1", "42")
    assert _query(http.urls()[1])["cursor"] == "c1"


@pytest.mark.parametrize("answer, code", [
    ({"snapshot_generation": 41, "classifier_version": "bars-v1", "bars": []}, "SNAPSHOT_MISMATCH"),
    ({"snapshot_generation": 42, "classifier_version": "bars-v2", "bars": []}, "CLASSIFIER_MISMATCH"),
    ([], "INVALID_RESPONSE"),
])
def test_client_rejects_other_snapshot_or_version(answer, code):
    with patch("src.api.emulator_client.request.urlopen", _Http({"/cluster-bars": answer})):
        client = HistoricalClient("http://emulator.test", snapshot_generation=42)
        with pytest.raises(EmulatorError) as error:
            client.cluster_bars(instrument_id=UID, timeframe="5m", classifier_version="bars-v1")
    assert error.value.code == code


# ── предпроверка ──
TARGET_ARGS = dict(name="SBER", timeframe="5m", uid=UID, start=START, end=END)


def _target(**kwargs):
    from src.history.cluster_bars_check import ClusterBarTarget

    return ClusterBarTarget(**{**TARGET_ARGS, **kwargs})


def _coverage(**fields):
    data = {"cs_instruments": ["SBER"], "imported": [{"from": "2024-01-01 00:00:00", "to": "2026-12-10 09:55:00"}],
            "count": 4000, "final_through": "2026-04-01 00:00:00", "preliminary": 0, "quality_not_ok": 0,
            "labels_none": 0}
    data.update(fields)
    calls = []

    def coverage(**kwargs):
        calls.append(kwargs)
        if isinstance(data.get("raise"), Exception):
            raise data["raise"]
        return data
    coverage.calls = calls
    return coverage


def _check(coverage, targets=None):
    return check_cluster_bars(targets or [_target()], coverage, classifier_version="bars-v1", snapshot_generation=42)


def test_covered_period_passes_with_summary():
    coverage = _coverage()
    problems, notes, summary = _check(coverage)
    assert problems == () and notes == ()
    assert coverage.calls[0]["classifier_version"] == "bars-v1"
    assert summary["classifier_version"] == "bars-v1" and summary["snapshot_generation"] == 42
    assert summary["pairs"][0]["count"] == 4000


def test_not_imported_beginning_is_a_problem():
    problems, _, _ = _check(_coverage(imported=[{"from": "2026-03-10 00:00:00", "to": "2026-12-10 00:00:00"}]))
    assert problems == ("кластерные бары SBER 5m (bars-v1): не импортированы с 2026-03-02 00:00 по 2026-03-10 00:00",)


@pytest.mark.parametrize("fields", [{"count": 0}, {"cs_instruments": []}])
def test_no_bars_is_a_problem(fields):
    problems, _, _ = _check(_coverage(**fields))
    assert "кластерных баров нет" in problems[0]


def test_emulator_without_endpoint_is_a_problem():
    problems, _, summary = _check(_coverage(**{"raise": EmulatorError("NOT_FOUND", "нет", 404)}))
    assert problems == ("кластерные бары SBER 5m (bars-v1): эмулятор не отдал покрытие кластерных баров (NOT_FOUND)",)
    assert summary["pairs"] == []


def test_preliminary_tail_and_quality_are_notes():
    problems, notes, _ = _check(_coverage(final_through="2026-03-30 00:00:00", quality_not_ok=40, labels_none=400))
    assert problems == ()
    assert "после 2026-03-30 00:00 бары preliminary" in notes[0]
    assert "качество не ok — 40 (1%)" in notes[1] and "NONE — 400 (10%)" in notes[1]


def test_unsupported_timeframe_and_missing_uid():
    problems, _, _ = _check(_coverage(), [_target(timeframe="4h"), _target(uid=None)])
    assert "не строит бары таймфрейма 4h" in problems[0]
    assert "нет UID" in problems[1]


def test_no_targets_no_requests():
    coverage = _coverage()
    assert check_cluster_bars([], coverage, classifier_version="bars-v1") == ((), (), None)
    assert coverage.calls == []


def test_uncovered_tolerates_short_gaps():
    windows = [{"from": "2026-03-02 00:00:00", "to": "2026-03-10 00:00:00"},
               {"from": "2026-03-10 00:03:00", "to": "2026-03-31 00:00:00"}]
    from datetime import timedelta

    assert uncovered(windows, START, END, timedelta(minutes=5)) == []
    assert uncovered(windows, START, END, timedelta(minutes=1)) == [
        (datetime(2026, 3, 10), datetime(2026, 3, 10, 0, 3))]


def test_targets_fixed_and_chain():
    needs = {"cluster_probe": {"cluster_bars"}}.get
    probe = Assignment(id="future-si-probe", strategy="cluster_probe", management="levels_rr", timeframe="5m")
    plain = Assignment(id="share-sber-macd", strategy="macd_rsi_stoch", management="levels_rr", timeframe="1h")
    sber = SimpleNamespace(ticker="SBER", instrument_type="share", uid=UID, short_name="SBER")
    card = SimpleNamespace(ticker="SiH6", uid="uid-sih6", short_name="Si-3.26", family="SI")
    segment = SimpleNamespace(card=card, start=datetime(2026, 3, 2), end=datetime(2026, 3, 17))
    selection = SimpleNamespace(fixed=(sber,), families=("SI",), chains=((segment,),))
    shares = {"SBER": [plain]}
    futures = {"SI": [probe]}
    targets = cluster_bar_targets([sber], shares, futures, start=START, end=END, selection=selection,
                                  needs=lambda name: needs(name, set()))
    assert [(t.name, t.timeframe, t.uid, t.start, t.end) for t in targets] == [
        ("Si-3.26", "5m", "uid-sih6", datetime(2026, 3, 2), datetime(2026, 3, 17))]


# ── отчёт ──
def test_report_has_cluster_bars_block(tmp_path):
    summary = {"classifier_version": "bars-v1", "snapshot_generation": 42,
               "pairs": [{"instrument": "SBER", "timeframe": "5m", "count": 4000, "final_through": None,
                          "preliminary": 0, "quality_not_ok": 1, "labels_none": 2}]}
    txt, js = write_report(tmp_path, _metrics(cluster_bars=summary), _result(tmp_path))
    assert json.loads(js.read_text(encoding="utf-8"))["cluster_bars"] == summary
    assert "Кластерные бары: bars-v1" in txt.read_text(encoding="utf-8")


def test_report_without_cluster_bars(tmp_path):
    txt, js = write_report(tmp_path, _metrics(), _result(tmp_path))
    assert "cluster_bars" not in json.loads(js.read_text(encoding="utf-8"))
    assert "Кластерные бары" not in txt.read_text(encoding="utf-8")


def _result(tmp_path):
    from src.history.report import collect_result

    return collect_result(_storage_with_round_trip(tmp_path))


# ── настройки ──
def _load(tmp_path, text):
    path = tmp_path / "robot.toml"
    path.write_text(text, encoding="utf-8")
    return load_config({}, config_file=path)


def test_settings_defaults(tmp_path):
    settings = ClusterBarsSettings.from_config(_load(tmp_path, "").get("cluster_bars_params") or {})
    assert settings == ClusterBarsSettings(False, "cluster.bars", "robot-v1", "bars-v1", 20, 14)


def test_settings_section(tmp_path):
    config = _load(tmp_path, '[cluster_bars]\nenabled = true\nclassifier_version = "bars-v2"\nwait_secs = 15\n')
    settings = ClusterBarsSettings.from_config(config["cluster_bars_params"])
    assert (settings.enabled, settings.classifier_version, settings.wait_secs) == (True, "bars-v2", 15)


def test_password_key_rejected_without_value(tmp_path):
    with pytest.raises(ConfigError) as error:
        _load(tmp_path, '[cluster_bars]\nredis_password = "fake-secret-value"\n')
    assert "[cluster_bars]" in str(error.value) and "fake-secret-value" not in str(error.value)


@pytest.mark.parametrize("text", ["wait_secs = 300", "retention_days = 0", 'consumer_group = "Robot V1"',
                                  'stream = ""', 'enabled = "yes"'])
def test_settings_constraints(tmp_path, text):
    with pytest.raises(ConfigError):
        _load(tmp_path, "[cluster_bars]\n" + text + "\n")


# ── сборка предпроверки прогона (run.py) ──
def _run_with_probe(monkeypatch):
    import run
    from src.catalog import BindingCatalog

    probe = Assignment(id="share-sber-probe", strategy="cluster_probe", management="levels_rr", timeframe="5m")
    monkeypatch.setattr(run, "_catalog", lambda: BindingCatalog.from_mappings({"SBER": [probe]}))
    monkeypatch.setattr("src.clusters.bars_view._needs_of",
                        lambda name: {"cluster_bars"} if name == "cluster_probe" else set())
    return run


class _Provider:
    snapshot_generation = 42

    def __init__(self, answer):
        self.answer, self.calls = answer, []

    def client_context(self, token=None):
        provider = self

        class _Client:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def cluster_bars_coverage(self, **kwargs):
                provider.calls.append(kwargs)
                if isinstance(provider.answer, Exception):
                    raise provider.answer
                return provider.answer

        return _Client()


def test_history_check_adds_cluster_problems_and_summary(monkeypatch):
    from src.history.preflight import PreflightReport

    run = _run_with_probe(monkeypatch)
    sber = SimpleNamespace(ticker="SBER", instrument_type="share", uid=UID, short_name="SBER")
    session = SimpleNamespace(start=START, end=END)
    report = PreflightReport(start=START, checked_pairs=2)

    provider = _Provider({"cs_instruments": [], "count": 0})
    checked = run._with_cluster_bars(report, [sber], None, session, provider)
    assert not checked.ok and "кластерных баров нет" in checked.problems[0]
    assert provider.calls[0]["from_"] == START and provider.calls[0]["classifier_version"] == "bars-v1"
    assert checked.cluster_bars["snapshot_generation"] == 42

    covered = _Provider({"cs_instruments": ["SBER"], "count": 10, "final_through": "2026-04-01 00:00:00",
                         "imported": [{"from": "2026-01-01 00:00:00", "to": "2026-04-01 00:00:00"}]})
    assert run._with_cluster_bars(report, [sber], None, session, covered).ok


def test_history_check_without_needs_is_unchanged(monkeypatch):
    import run
    from src.catalog import BindingCatalog
    from src.history.preflight import PreflightReport

    plain = Assignment(id="share-sber-macd", strategy="macd_rsi_stoch", management="levels_rr", timeframe="1h")
    monkeypatch.setattr(run, "_catalog", lambda: BindingCatalog.from_mappings({"SBER": [plain]}))
    report = PreflightReport(start=START)
    provider = _Provider({})
    sber = SimpleNamespace(ticker="SBER", instrument_type="share", uid=UID, short_name="SBER")
    assert run._with_cluster_bars(report, [sber], None, SimpleNamespace(start=START, end=END), provider) is report
    assert provider.calls == []


def test_targets_resolve_uid_of_share_without_card_uid():
    """КБ9: у акций истории в карточке нет UID — адрес даёт ``uid_for`` (эмулятор по тикеру)."""
    probe = Assignment(id="share-sber-probe", strategy="cluster_probe", management="levels_rr", timeframe="15m")
    sber = SimpleNamespace(ticker="SBER", instrument_type="share", uid=None, short_name=None)
    resolved = []

    def uid_for(instrument):
        resolved.append(instrument.ticker)
        return "uid-sber"

    targets = cluster_bar_targets([sber], {"SBER": [probe]}, {}, start=START, end=END,
                                  needs=lambda name: {"cluster_bars"}, uid_for=uid_for)
    assert [(t.name, t.timeframe, t.uid) for t in targets] == [("SBER", "15m", "uid-sber")]
    assert resolved == ["SBER"]
    assert cluster_bar_targets([sber], {"SBER": [probe]}, {}, start=START, end=END,
                               needs=lambda name: {"cluster_bars"})[0].uid is None
