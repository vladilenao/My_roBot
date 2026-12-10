"""Кластерный бар ClusterSource: модель, состояние и разбор (add-cluster-bars-feed).

Бар — объект ``ClusterBar`` контракта ClusterSource (OpenAPI ``cluster-source-read`` 1.1.0):
из потока ``cluster.bars`` (поле ``bar`` записи, SPEC-0018) и из ``GET /api/v1/cluster-bars``
эмулятора (без ``_links``). Смысл меток модулю не важен — бар возится и хранится как есть.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, fields
from datetime import datetime, timedelta
from enum import Enum
from typing import Mapping

from src.clusters.store import parse_utc

# Таймфреймы баров ClusterSource и их длительность.
TIMEFRAMES: Mapping[str, timedelta] = {
    "1m": timedelta(minutes=1),
    "5m": timedelta(minutes=5),
    "15m": timedelta(minutes=15),
    "1h": timedelta(hours=1),
}
REVISIONS = ("preliminary", "final")
NEED = "cluster_bars"
# Метки бара классификатора ``bars-v1`` (SPEC-0017): тип D/S, направление U/D, сила 1–3; ``NONE`` — бар без метки.
BAR_LABELS = tuple(f"{kind}{direction}{grade}" for kind in "DS" for direction in "UD" for grade in (1, 2, 3))


class ClusterBarState(str, Enum):
    """Что известно о баре: нет, предварительная ревизия, окончательная."""

    MISSING = "missing"
    PRELIMINARY = "preliminary"
    FINAL = "final"


@dataclass(frozen=True)
class ClusterBar:
    """Поля ``ClusterBar`` 1:1 и служебные: ключ хранения ClusterSource, ``event_id`` и момент записи."""

    secid: str
    uid: str | None
    source_ticker: str
    timeframe: str
    open_time: datetime
    revision: str
    quality: str
    quality_reasons: tuple[str, ...]
    classifier_version: str
    open: float
    high: float
    low: float
    close: float
    volume: int
    delta: int
    level_step: float
    poc_price: float | None
    poc_body_pos: float | None
    poc_bar_pos: float | None
    label: str
    kind: str | None
    direction: str | None
    grade: int | None
    none_reason: str | None
    gap_levels: int | None
    super: bool
    delta_effect: str | None
    delta_peak_pos: float | None
    event_id: str | None = None
    received_at: datetime | None = None

    @property
    def state(self) -> ClusterBarState:
        return ClusterBarState.FINAL if self.revision == "final" else ClusterBarState.PRELIMINARY

    @property
    def close_time(self) -> datetime:
        return self.open_time + TIMEFRAMES[self.timeframe]


# Поля бара, которые копируются из объекта контракта как есть (числа и строки).
BAR_FIELDS = tuple(f.name for f in fields(ClusterBar)
                   if f.name not in {"secid", "uid", "source_ticker", "timeframe", "open_time", "revision",
                                     "classifier_version", "quality_reasons", "event_id", "received_at"})


@dataclass(frozen=True)
class ClusterBarLookup:
    """Ответ порта на запрос одного бара: состояние, бар и как найден инструмент (``uid`` / ``secid``)."""

    state: ClusterBarState
    bar: ClusterBar | None = None
    matched_by: str | None = None


MISSING = ClusterBarLookup(ClusterBarState.MISSING)


class BarRejected(ValueError):
    """Запись или объект не похожи на бар контракта; текст — без содержимого записи."""


def _optional(value, kind):
    return None if value is None else kind(value)


def from_contract(data: Mapping, *, event_id: str | None = None,
                  received_at: datetime | None = None) -> ClusterBar:
    """Объект ``ClusterBar`` (поток или эмулятор) → модель; нарушение формы — ``BarRejected``."""
    if not isinstance(data, Mapping):
        raise BarRejected("бар не объект")
    try:
        secid = data["secid"]
        if not isinstance(secid, str) or not secid:
            raise BarRejected("у бара нет secid")
        timeframe = str(data["timeframe"])
        if timeframe not in TIMEFRAMES:
            raise BarRejected("неизвестный таймфрейм бара")
        revision = str(data["revision"])
        if revision not in REVISIONS:
            raise BarRejected("неизвестная ревизия бара")
        uid = data.get("uid") or None
        reasons = data.get("quality_reasons") or ()
        if not isinstance(reasons, (list, tuple)):
            raise BarRejected("quality_reasons не список")
        return ClusterBar(
            secid=secid, uid=None if uid is None else str(uid), source_ticker=str(data.get("instrument") or ""),
            timeframe=timeframe, open_time=parse_utc(str(data["open_time"])), revision=revision,
            quality=str(data["quality"]), quality_reasons=tuple(str(item) for item in reasons),
            classifier_version=str(data["classifier_version"]),
            open=float(data["open"]), high=float(data["high"]), low=float(data["low"]), close=float(data["close"]),
            volume=int(data["volume"]), delta=int(data["delta"]), level_step=float(data["level_step"]),
            poc_price=_optional(data.get("poc_price"), float), poc_body_pos=_optional(data.get("poc_body_pos"), float),
            poc_bar_pos=_optional(data.get("poc_bar_pos"), float), label=str(data["label"]),
            kind=_optional(data.get("kind"), str), direction=_optional(data.get("direction"), str),
            grade=_optional(data.get("grade"), int), none_reason=_optional(data.get("none_reason"), str),
            gap_levels=_optional(data.get("gap_levels"), int), super=bool(data.get("super")),
            delta_effect=_optional(data.get("delta_effect"), str),
            delta_peak_pos=_optional(data.get("delta_peak_pos"), float),
            event_id=event_id, received_at=received_at,
        )
    except BarRejected:
        raise
    except (KeyError, TypeError, ValueError) as exc:
        raise BarRejected(f"бар не по контракту ({type(exc).__name__})") from None


# Плоские поля записи потока, которые обязаны совпадать с полями ``bar`` (SPEC-0018 A-1).
_FLAT_KEYS = ("secid", "timeframe", "revision", "classifier_version")


def from_stream(fields_: Mapping[str, str], *, received_at: datetime | None = None) -> ClusterBar:
    """Запись ``cluster.bars`` → бар; расхождение плоских полей и ``bar`` — ``BarRejected``."""
    event_id = fields_.get("event_id")
    if not event_id:
        raise BarRejected("у записи нет event_id")
    try:
        data = json.loads(fields_.get("bar") or "")
    except (TypeError, ValueError):
        raise BarRejected("поле bar — не JSON") from None
    bar = from_contract(data, event_id=event_id, received_at=received_at)
    for key in _FLAT_KEYS:
        if key in fields_ and fields_[key] != getattr(bar, key):
            raise BarRejected(f"плоское поле {key} не совпадает с баром")
    if fields_.get("open_time") and parse_utc(fields_["open_time"]) != bar.open_time:
        raise BarRejected("плоское поле open_time не совпадает с баром")
    if fields_.get("uid") and fields_["uid"] != bar.uid:
        raise BarRejected("плоское поле uid не совпадает с баром")
    return bar


def is_bar_record(fields_: Mapping[str, str]) -> bool:
    return fields_.get("category") == "cluster_bar"
