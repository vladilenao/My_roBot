"""Правило отключения «среднее после N сделок» (add-launch-guard, ``trade-stats``): общий расчёт."""

from __future__ import annotations

from datetime import datetime, timezone

from src.trade_journal.stats import drift_baseline, drift_check, drift_place, drift_rule
from tests.unit.bot.test_binding_stats import _t

UTC = timezone.utc
SINCE = datetime(2026, 11, 2, tzinfo=UTC)
BASE = {"run": "20261123-090711", "from": None, "to": None, "trades_with_r": 260, "mean_r": "0.21",
        "mean_r_low": "-0.10", "mean_r_high": "0.52"}


def _rule(min_trades=3, baseline=BASE, since=SINCE):
    return drift_rule(min_trades, since, baseline)


def test_triggered_and_sticky():
    trades = [_t("f1", "-1", 3), _t("f2", "-1", 4), _t("f3", "0.5", 5), _t("f4", "3", 6)]
    first = drift_check(_rule(), trades[:3], "«Счёте Финам»")
    assert first["state"] == "triggered" and first["triggered_at"] == "2026-11-05T12:00:00Z"
    later = drift_check(_rule(), trades, "«Счёте Финам»")
    assert later["state"] == "triggered" and later["triggered_at"] == first["triggered_at"]
    assert later["live"] == {"trades": 4, "trades_with_r": 4, "mean_r": "0.38", "last_closed_at": "2026-11-06T12:00:00Z"}
    assert "на 3-й сделке на «Счёте Финам»" in later["text"] and "выключите" in later["text"]


def test_collecting_and_ok():
    collecting = drift_check(_rule(min_trades=30), [_t("f1", "-1", 3)])
    assert collecting["state"] == "collecting" and collecting["live"]["trades_with_r"] == 1
    assert "Набрано 1 из 30" in collecting["text"]
    ok = drift_check(_rule(), [_t("f1", "0.1", 3), _t("f2", "-0.4", 4), _t("f3", "0", 5)])
    assert ok["state"] == "ok" and ok["triggered_at"] is None


def test_strictly_below_low():
    """Среднее, равное нижней границе, — не срабатывание."""
    trades = [_t("f1", "-0.10", 3), _t("f2", "-0.10", 4), _t("f3", "-0.10", 5)]
    assert drift_check(_rule(), trades)["state"] == "ok"


def test_no_baseline():
    result = drift_check(_rule(baseline=None), [_t(f"f{i}", "-1", 3 + i) for i in range(5)])
    assert result["state"] == "no_baseline" and result["baseline"] is None and result["triggered_at"] is None


def test_trades_before_since_and_without_r_skipped():
    trades = [_t("old", "-5", 1), _t("f1", None, 3), _t("f2", "1", 4)]
    result = drift_check(_rule(), trades)
    assert result["live"]["trades"] == 2 and result["live"]["trades_with_r"] == 1
    assert result["state"] == "collecting"


def test_journal_unavailable():
    result = drift_check(_rule(), None)
    assert result["state"] is None and result["live"] is None and result["rule"] == {"min_trades": 3}


def test_baseline_from_run_trades():
    base = drift_baseline("20261123-090711", SINCE, None, [_t("h1", "1", 3), _t("h2", "-1", 4), _t("h3", "0.5", 5)])
    assert base["run"] == "20261123-090711" and base["trades_with_r"] == 3 and base["mean_r"] == "0.17"
    assert float(base["mean_r_low"]) < 0.17 < float(base["mean_r_high"])
    assert drift_baseline("x", None, None, [_t("h1", "1", 3)]) is None   # одна сделка — диапазона нет


def test_place():
    assert drift_place("Счёт Финам") == "«Счёте Финам»" and drift_place("Счёт") == "«Счёте»"
