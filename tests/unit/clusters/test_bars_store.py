"""Хранилище кластерных баров и потребитель cluster.bars (add-cluster-bars-feed, design 1–3)."""

from datetime import timedelta

import pytest

from src.clusters.bars import ClusterBarState, from_stream
from src.clusters.bars_store import ClusterBarStore
from src.clusters.consumer import ClusterEventsConsumer
from tests.unit.clusters.bars_helpers import T0, UID, bar_dict, record
from tests.unit.clusters.test_store_consumer import FakeRedis


def _store(tmp_path, **kwargs):
    return ClusterBarStore(tmp_path / "cluster-bars.sqlite3", **kwargs)


def _select(store, *, uid=UID, secid="SBER", start=T0, end=T0, as_of=None, version="bars-v1"):
    return store.select(uid=uid, secid=secid, timeframe="5m", classifier_version=version,
                        start=start, end=end, as_of=as_of)


def test_record_parses_like_contract():
    bar = from_stream(record())
    assert (bar.secid, bar.uid, bar.timeframe, bar.open_time, bar.revision) == ("SBER", UID, "5m", T0, "preliminary")
    assert (bar.label, bar.kind, bar.direction, bar.grade, bar.super) == ("DU1", "D", "U", 1, True)
    assert bar.close_time == T0 + timedelta(minutes=5)


def test_repeat_delivery_is_one_row(tmp_path):
    store = _store(tmp_path)
    assert store.write([("1-0", record())], received_at=T0 + timedelta(seconds=7)) == 1
    assert store.write([("1-0", record())], received_at=T0 + timedelta(seconds=9)) == 0
    assert store.count() == 1


def test_final_keeps_preliminary(tmp_path):
    store = _store(tmp_path)
    prelim = record(bar_dict(revision="preliminary", label="DU2"))
    final = record(bar_dict(revision="final", label="DU1"))
    store.write([("1-0", prelim)], received_at=T0 + timedelta(minutes=5, seconds=7))
    store.write([("2-0", final)], received_at=T0 + timedelta(minutes=23))
    assert store.count() == 2
    bar, matched = _select(store)[T0]
    assert (bar.revision, bar.label, matched) == ("final", "DU1", "uid")
    # Что контур видел в 10:05:20 — preliminary с её event_id.
    earlier, _ = _select(store, as_of=T0 + timedelta(minutes=5, seconds=20))[T0]
    assert (earlier.revision, earlier.label, earlier.event_id) == ("preliminary", "DU2", prelim["event_id"])
    assert earlier.state is ClusterBarState.PRELIMINARY


def test_late_preliminary_does_not_displace_final(tmp_path):
    store = _store(tmp_path)
    store.write([("1-0", record(bar_dict(revision="final", label="SD1")))], received_at=T0 + timedelta(minutes=20))
    store.write([("2-0", record(bar_dict(revision="preliminary", label="DU2")))], received_at=T0 + timedelta(minutes=21))
    bar, _ = _select(store)[T0]
    assert (bar.revision, bar.label) == ("final", "SD1")


def test_secid_fallback_only_for_bars_without_uid(tmp_path):
    store = _store(tmp_path)
    store.write([("1-0", record(bar_dict(uid=None)))])
    store.write([("2-0", record(bar_dict(open_time=T0 + timedelta(minutes=5), uid="uid-other")))])
    found = _select(store, end=T0 + timedelta(minutes=5))
    assert list(found) == [T0]
    assert found[T0][1] == "secid"
    # Робот uid не знает — только по secid, любой бар.
    assert len(_select(store, uid=None, end=T0 + timedelta(minutes=5))) == 2


def test_other_version_stored_but_not_read(tmp_path, caplog):
    store = _store(tmp_path, classifier_version="bars-v1")
    store.write([("1-0", record(bar_dict(version="bars-v2")))])
    assert store.count() == 1
    assert _select(store) == {}
    assert _select(store, version="bars-v2")
    assert "bars-v2" in caplog.text


@pytest.mark.parametrize("change", [
    {"bar": "not json"},
    {"secid": "GAZP"},
    {"revision": "final"},
    {"open_time": "2026-12-10T10:05:00Z"},
    {"uid": "uid-other"},
    {"bar": '{"secid": null}'},
])
def test_bad_records_are_skipped_without_content(tmp_path, caplog, change):
    store = _store(tmp_path)
    assert store.write([("1-0", record(**change)), ("2-0", record(bar_dict(secid="GAZP", uid=None)))]) == 1
    assert "пропущено 1" in caplog.text
    assert "not json" not in caplog.text


def test_other_categories_are_ignored(tmp_path):
    store = _store(tmp_path)
    assert store.write([("1-0", {"category": "signal", "event_id": "x"})]) == 0
    assert store.state("last_stream_id") == "1-0"


def test_prune_by_retention(tmp_path):
    store = _store(tmp_path)
    store.write([("1-0", record(bar_dict(open_time=T0 - timedelta(days=20)))), ("2-0", record())])
    assert store.prune(retention_days=14, now=T0) == 1
    assert store.count() == 1


def test_read_only_without_file(tmp_path):
    store = ClusterBarStore(tmp_path / "missing.sqlite3", read_only=True)
    assert _select(store) == {}
    assert store.state("last_read_at") is None
    assert not (tmp_path / "missing.sqlite3").exists()


def test_read_only_reads_core_file(tmp_path):
    _store(tmp_path).write([("1-0", record())])
    reader = ClusterBarStore(tmp_path / "cluster-bars.sqlite3", read_only=True)
    assert T0 in _select(reader)


def test_consumer_acks_after_write_and_reads_pending_first(tmp_path):
    store = _store(tmp_path)
    redis = FakeRedis([("1-0", record()), ("2-0", record(bar_dict(revision="final")))])
    consumer = ClusterEventsConsumer(store, redis, stream="cluster.bars", group="robot-v1", thread_name="cluster-bars")
    assert consumer.step() == 0  # свои pending пусты → дальше новые
    assert consumer.step() == 2
    assert redis.acked == ["1-0", "2-0"]
    assert store.state("last_read_at") is not None


def test_consumer_does_not_ack_when_write_fails(tmp_path):
    class Broken:
        def write(self, entries, received_at=None):
            raise OSError("disk")

        def set_state(self, key, value):
            pass

    redis = FakeRedis([("1-0", record())])
    consumer = ClusterEventsConsumer(Broken(), redis, stream="cluster.bars", group="robot-v1")
    consumer.step()
    with pytest.raises(OSError):
        consumer.step()
    assert redis.acked == []


def test_consumer_maintenance_runs_hourly(tmp_path):
    calls = []
    consumer = ClusterEventsConsumer(_store(tmp_path), FakeRedis(), stream="cluster.bars", group="robot-v1",
                                     maintenance=lambda: calls.append(1), maintenance_secs=3600)
    assert consumer.maintain() is True
    assert consumer.maintain() is False
    assert calls == [1]


# ── SPEC-0019: бары фьючерсов по конкретным контрактам (ClusterSource 1.2.0) ──
def _contract(secid, uid, *, instrument=None, revision="preliminary", label="DU1", open_time=T0):
    return record(bar_dict(open_time=open_time, secid=secid, uid=uid, revision=revision, label=label,
                           instrument=instrument or secid))


def test_one_row_per_uid_whatever_the_storage_ticker(tmp_path):
    """Бар контракта из непрерывного ряда (до SPEC-0019) и из хранилища контракта — один бар робота."""
    store = _store(tmp_path)
    old = _contract("SiH7", "uid-sih7", instrument="Si_CONTINUOUS")
    new = _contract("SiH7", "uid-sih7")
    assert old["event_id"] != new["event_id"]
    assert store.write([("1-0", old), ("2-0", new)]) == 1
    assert store.write([("3-0", _contract("SiH7", "uid-sih7", revision="final"))]) == 1
    assert store.count() == 2


def test_contract_bars_by_uid_not_by_ticker(tmp_path):
    """Робот на SiH7 и прогрев SiM7 в окне ролла: у каждого контракта свои бары по своему uid."""
    store = _store(tmp_path)
    store.write([("1-0", _contract("SiH7", "uid-sih7", label="DU1")),
                 ("2-0", _contract("SiM7", "uid-sim7", label="SD2"))])
    near = _select(store, uid="uid-sih7", secid="SiH7")
    following = _select(store, uid="uid-sim7", secid="SiM7")
    assert (near[T0][0].label, near[T0][1]) == ("DU1", "uid")
    assert (following[T0][0].label, following[T0][0].source_ticker) == ("SD2", "SiM7")
