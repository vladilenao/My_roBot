"""Построитель кадров с колонками ``cluster_*`` для тестов стратегии ``cluster_reversal``.

Фон — проторговка: плоские свечи с ``NONE`` (доджи) в кластерных колонках, чтобы фон не складывался в серию.
"""

from __future__ import annotations

import pandas as pd

START = pd.Timestamp("2026-11-02 07:00:00")
STEP = pd.Timedelta(minutes=5)

CLUSTER_KEYS = ("state", "label", "kind", "direction", "grade", "super", "gap_levels", "quality", "none_reason",
                "revision", "event_id", "classifier_version", "poc_price", "poc_body_pos", "poc_bar_pos", "delta",
                "delta_effect", "delta_peak_pos")


def bar(o, h, low, c, label="NONE", *, poc=None, poc_price=None, delta=None, peak=None, super_=False,
        state="final", quality="ok", revision=None, event_id=None):
    """Свеча брокера и её кластерный бар; ``state = missing`` — кластерного бара нет."""
    row = {"open": o, "high": h, "low": low, "close": c, "volume": 100}
    if state == "missing":
        row.update({f"cluster_{key}": None for key in CLUSTER_KEYS})
        row["cluster_state"] = "missing"
        return row
    kind = direction = grade = None
    if label != "NONE":
        kind, direction, grade = label[0], label[1], int(label[2])
    row.update({
        "cluster_state": state, "cluster_label": label, "cluster_kind": kind, "cluster_direction": direction,
        "cluster_grade": grade, "cluster_super": super_, "cluster_gap_levels": None, "cluster_quality": quality,
        "cluster_none_reason": "doji" if label == "NONE" else None, "cluster_revision": revision or state,
        "cluster_event_id": event_id, "cluster_classifier_version": "bars-v1",
        "cluster_poc_price": poc_price, "cluster_poc_body_pos": None, "cluster_poc_bar_pos": poc,
        "cluster_delta": delta, "cluster_delta_effect": None, "cluster_delta_peak_pos": peak,
    })
    return row


def flat(count, base=100.0):
    """Проторговка: спред 0.9, вершины и закрытия чередуются вокруг ``base`` (ADX определён)."""
    rows = []
    for index in range(count):
        close = base + (0.2 if index % 2 else -0.2)
        top, bottom = (base + 0.4, base - 0.5) if index % 2 else (base + 0.5, base - 0.4)
        rows.append(bar(base, top, bottom, close))
    return rows


def bear(top, *, label="SD3", poc=0.3, poc_price=None, **kwargs):
    """Медвежий бар серии: открытие у ``top``, спред 1.1."""
    return bar(top, top + 0.2, top - 0.9, top - 0.6, label, poc=poc,
               poc_price=top - 0.6 if poc_price is None else poc_price, **kwargs)


def bull(bottom, *, label="SU3", poc=0.7, poc_price=None, **kwargs):
    """Бычий бар серии: открытие у ``bottom``, спред 1.1."""
    return bar(bottom, bottom + 0.9, bottom - 0.2, bottom + 0.6, label, poc=poc,
               poc_price=bottom + 0.6 if poc_price is None else poc_price, **kwargs)


def frame(rows) -> pd.DataFrame:
    data = pd.DataFrame(rows)
    data.insert(0, "datetime", [START + STEP * index for index in range(len(data))])
    return data


def long_setup(extreme=None, *, series=3, background=60):
    """Проторговка, ``series`` медвежьих баров и экстремум (по умолчанию DU2 ниже серии)."""
    rows = flat(background)
    top = 100.3
    for index in range(series):
        rows.append(bear(top, poc_price=100.0 - 0.3 * index, event_id=f"ev-s{index + 1}"))
        top -= 0.3
    rows.append(extreme if extreme is not None else bar(top - 0.4, top + 0.1, top - 1.3, top - 0.1, "DU2", poc=0.2,
                                                        poc_price=top - 1.0, delta=40, peak=0.6, event_id="ev-x"))
    return frame(rows)


def short_setup(extreme=None, *, series=3, background=60):
    rows = flat(background)
    bottom = 99.7
    for index in range(series):
        rows.append(bull(bottom, poc_price=100.0 + 0.3 * index, event_id=f"ev-s{index + 1}"))
        bottom += 0.3
    rows.append(extreme if extreme is not None else bar(bottom + 0.4, bottom + 1.3, bottom - 0.1, bottom + 0.1, "DD2",
                                                        poc=0.8, poc_price=bottom + 1.0, delta=-40, peak=0.4,
                                                        event_id="ev-x"))
    return frame(rows)
