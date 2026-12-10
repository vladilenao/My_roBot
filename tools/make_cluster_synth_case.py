"""Синтетический снапшот-кейс CLUSTER_SYNTH_5m для стратегии cluster_reversal (add-cluster-reversal-strategy).

Свечи 5m с колонками ``cluster_*``, как их дописывает контур (add-cluster-bars-feed): проторговки и после них
разные развороты — long и short по DU/DD и SD/SU, экстремум после серии и последним баром серии, серия длиннее
максимума, ``NONE`` и ``quality = gap`` в серии, нет кластерного бара на экстремуме, узкий бар серии, падение
без проторговки. Данные детерминированы; запуск перезаписывает ``candles.csv`` кейса:

    .venv/bin/python tools/make_cluster_synth_case.py
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from tests.unit.strategies.cluster_frames import bar, bear, bull, flat, frame  # noqa: E402

CASE = ROOT / "tests" / "snapshot" / "data" / "CLUSTER_SYNTH_5m" / "candles.csv"


def long_series(rows, count, overrides=None, *, top=100.3):
    for index in range(count):
        rows.append(bear(top, poc_price=100.0 - 0.3 * index, event_id=f"ev-{len(rows)}",
                         **(overrides or {}).get(index, {})))
        top -= 0.3
    return top


def short_series(rows, count, overrides=None, *, bottom=99.7):
    for index in range(count):
        rows.append(bull(bottom, poc_price=100.0 + 0.3 * index, event_id=f"ev-{len(rows)}",
                         **(overrides or {}).get(index, {})))
        bottom += 0.3
    return bottom


def du(top, **kwargs):
    return bar(top - 0.4, top + 0.1, top - 1.3, top - 0.1, "DU2", poc=0.2, poc_price=top - 1.0, delta=40, peak=0.6,
               event_id="ev-du", **kwargs)


def dd(bottom, **kwargs):
    return bar(bottom + 0.4, bottom + 1.3, bottom - 0.1, bottom + 0.1, "DD2", poc=0.8, poc_price=bottom + 1.0,
               delta=-40, peak=0.4, event_id="ev-dd", **kwargs)


def build() -> list[dict]:
    rows = flat(70)
    # 1. long: серия 3 SD3 → DU2 (сигнал BUY)
    top = long_series(rows, 3)
    rows.append(du(top))
    rows += flat(30)
    # 2. long: серия DD3 + SD1 с дельтой вверху — экстремум последним баром серии (BUY, супер-бар)
    long_series(rows, 1, {0: {"label": "DD3"}})
    rows.append(bear(100.0, label="SD1", poc=0.2, poc_price=99.0, delta=120, peak=0.8, super_=True, event_id="ev-sd"))
    rows += flat(30)
    # 3. short: серия 3 SU3 → DD2 (SELL)
    bottom = short_series(rows, 3)
    rows.append(dd(bottom))
    rows += flat(30)
    # 4. short: серия 2 → SU1 с отрицательной дельтой внизу (SELL)
    bottom = short_series(rows, 2)
    rows.append(bar(bottom, bottom + 1.3, bottom - 0.1, bottom + 0.6, "SU1", poc=0.8, poc_price=bottom + 1.2,
                    delta=-80, peak=0.2, event_id="ev-su"))
    rows += flat(30)
    # 5. серия длиннее максимума (6 баров) → DU: сигнала нет
    top = long_series(rows, 6)
    rows.append(du(top))
    rows += flat(30)
    # 6. NONE (качество) посреди серии → DU: серия рвётся, сигнала нет
    top = long_series(rows, 3, {2: {"label": "NONE", "quality": "gap"}})
    rows.append(du(top))
    rows += flat(30)
    # 7. нет кластерного бара на экстремуме: пропуск cluster_bar_missing, сигнала нет
    top = long_series(rows, 3)
    rows.append(bar(top - 0.4, top + 0.1, top - 1.3, top - 0.1, state="missing"))
    rows += flat(30)
    # 8. SD с дельтой внизу бара после серии: сигнала нет
    top = long_series(rows, 3)
    rows.append(bar(top - 0.4, top + 0.1, top - 1.3, top - 0.9, "SD2", poc=0.7, poc_price=top - 0.9, delta=50,
                    peak=0.3))
    rows += flat(30)
    # 9. preliminary на последних барах и сигнал по ним (BUY)
    top = long_series(rows, 2, {1: {"state": "preliminary"}})
    rows.append(du(top, state="preliminary"))
    rows += flat(20)
    return rows


def main() -> None:
    data = frame(build())
    CASE.parent.mkdir(parents=True, exist_ok=True)
    data.to_csv(CASE, index=False)
    print(f"{CASE.relative_to(ROOT)}: {len(data)} свечей")


if __name__ == "__main__":
    main()
