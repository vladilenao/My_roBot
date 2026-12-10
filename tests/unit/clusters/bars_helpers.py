"""Синтетические кластерные бары ClusterSource для тестов add-cluster-bars-feed (значения выдуманы)."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone

UTC = timezone.utc
T0 = datetime(2026, 12, 10, 10, 0, tzinfo=UTC)
UID = "uid-sber-test"


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def bar_dict(open_time: datetime = T0, *, secid: str = "SBER", uid: str | None = UID, timeframe: str = "5m",
             revision: str = "preliminary", label: str = "DU1", version: str = "bars-v1", **extra) -> dict:
    """Объект ``ClusterBar`` контракта ClusterSource 1.1.0 (без ``_links``)."""
    data = {
        "instrument": secid, "secid": secid, "uid": uid, "timeframe": timeframe, "open_time": iso(open_time),
        "revision": revision, "quality": "ok", "quality_reasons": [], "classifier_version": version,
        "open": 300.0, "high": 301.5, "low": 299.5, "close": 301.0, "volume": 1200, "delta": 150,
        "level_step": 0.1, "poc_price": 299.8, "poc_body_pos": -0.2, "poc_bar_pos": 0.15, "label": label,
        "kind": None if label == "NONE" else label[0], "direction": None if label == "NONE" else label[1],
        "grade": None if label == "NONE" else int(label[2]), "none_reason": "doji" if label == "NONE" else None,
        "gap_levels": 2, "super": True, "delta_effect": "strengthens", "delta_peak_pos": 0.8,
    }
    data.update(extra)
    return data


def event_id(data: dict) -> str:
    key = (f"cluster_source/1/cluster_bar/cluster_bar/{data['instrument']}/{data['timeframe']}/"
           f"{data['open_time']}/{data['revision']}/{data['classifier_version']}")
    return hashlib.sha256(key.encode()).hexdigest()


def record(data: dict | None = None, **overrides) -> dict[str, str]:
    """Запись потока ``cluster.bars``: плоские поля и JSON бара (поля Redis — строки)."""
    data = data or bar_dict()
    fields = {
        "schema_version": "1", "event_id": event_id(data), "source": "cluster_source", "category": "cluster_bar",
        "event_type": "cluster_bar", "ticker": data["instrument"], "secid": data["secid"],
        "timeframe": data["timeframe"], "open_time": data["open_time"], "revision": data["revision"],
        "classifier_version": data["classifier_version"], "timestamp": data["open_time"],
        "published_at": data["open_time"], "bar": json.dumps({**data, "_links": {"self": {"href": "/x"}}}),
    }
    if data.get("uid"):
        fields["uid"] = data["uid"]
    fields.update(overrides)
    return fields
