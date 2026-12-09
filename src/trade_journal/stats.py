"""Статистика закрытых сделок одной привязки в рисках и рублях (add-run-binding-stats, ``trade-stats``).

Общий расчёт: получает закрытые сделки одной привязки и не знает, откуда они —
журнал прогона истории (П1) или журнал контура (П5). Чтение журнала — забота
вызывающего (``src.bot.trades_view.read_outcomes``).

R сделки, MAE и MFE берутся уже округлёнными до сотых, как в CSV «Позиции» и
``…/trades`` контура: сумма R списка сделок равна ``total_r`` сводки. Сделка без
известного R входит в рубли, причины выхода и список, но не в показатели в R.

Числа наружу — строками, как деньги и ``result_r`` в API: R и рубли — две цифры
после точки, доли — три.
"""

from __future__ import annotations

import math
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from decimal import ROUND_HALF_UP, Decimal

#: Меньше стольких сделок с известным R — «мало данных» (``low_sample``): решает робот, не UI.
MIN_TRADES = 30
CURRENCY = "RUB"
#: Поля короткой сводки (add-binding-stats-api) — подмножество ``summary()``; к ним ``net`` из ``money``.
BRIEF_FIELDS = ("trades", "trades_with_r", "low_sample", "mean_r", "mean_r_interval", "win_rate", "profit_factor",
                "max_drawdown")

_ZERO = Decimal("0")
_CENT = Decimal("0.01")
_MILLI = Decimal("0.001")
_LONG, _SHORT = "long", "short"

# Квантили t(0,975; df) распределения Стьюдента для df = 1…30; выше — разложение Корниша — Фишера.
_T975 = (
    12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228,
    2.201, 2.179, 2.160, 2.145, 2.131, 2.120, 2.110, 2.101, 2.093, 2.086,
    2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048, 2.045, 2.042,
)
_Z975 = 1.959963984540054


@dataclass(frozen=True)
class TradeOutcome:
    """Закрытая сделка для статистики: без биржевого тикера, R уже округлены до сотых."""

    ref: str
    instrument: str | None
    side: str                  # long | short
    opened_at: datetime
    closed_at: datetime
    result_r: Decimal | None
    mae_r: Decimal | None
    mfe_r: Decimal | None
    risk: Decimal | None
    gross: Decimal
    fees: Decimal
    net: Decimal
    exit_kind: str
    exit_code: str
    exit_label: str


def t_quantile(df: int) -> float:
    """Квантиль ``t(0,975; df)``: таблица для 1–30, выше — Корниш — Фишер (погрешность меньше 0,001)."""
    if df < 1:
        raise ValueError("df >= 1")
    if df <= len(_T975):
        return _T975[df - 1]
    z = _Z975
    return z + (z ** 3 + z) / (4 * df) + (5 * z ** 5 + 16 * z ** 3 + 3 * z) / (96 * df ** 2)


class TradeStats:
    """Статистика сделок одной привязки: ``summary()`` — сводка, ``detail()`` — с кривой и сделками."""

    def __init__(self, outcomes: Iterable[TradeOutcome]) -> None:
        self.trades = sorted(outcomes, key=lambda item: (item.closed_at, item.ref))
        self._with_r = [item for item in self.trades if item.result_r is not None]

    # --- сводка -------------------------------------------------------------
    def summary(self) -> dict:
        rs = [item.result_r for item in self._with_r]
        winners = [r for r in rs if r > 0]
        losers = [r for r in rs if r < 0]
        drawdown, bottom = self._drawdown()
        mean = _mean(rs)
        return {
            "trades": len(self.trades),
            "trades_with_r": len(rs),
            "min_trades": MIN_TRADES,
            "low_sample": len(rs) < MIN_TRADES,
            "mean_r": _r(mean),
            "mean_r_interval": _interval(rs, mean),
            "total_r": _r(sum(rs, _ZERO)),
            "win_rate": _share(len(winners), len(rs)),
            "average_win_r": _r(_mean(winners)),
            "average_loss_r": _r(_mean(losers)),
            "profit_factor": _r(sum(winners, _ZERO) / -sum(losers, _ZERO)) if losers else None,
            "max_drawdown": {"r": _r(drawdown), "at": _iso(bottom)},
            "longest_losing_streak": _streak(rs),
            "average_mae_r": _r(_mean([item.mae_r for item in self._with_r if item.mae_r is not None])),
            "average_mfe_r": _r(_mean([item.mfe_r for item in self._with_r if item.mfe_r is not None])),
            "sides": {"long": self._side(_LONG), "short": self._side(_SHORT)},
            "exits": self._exits(),
            "money": self._money(),
        }

    def detail(self) -> dict:
        """Сводка, кривая накопленного R по сделкам и сделки в порядке закрытия."""
        return {**self.summary(), "curve": self.curve(), "closed_trades": [_trade(item) for item in self.trades]}

    def brief(self) -> dict:
        """Короткая сводка для списков (add-binding-stats-api): пять главных цифр и «мало данных»."""
        summary = self.summary()
        return {**{key: summary[key] for key in BRIEF_FIELDS}, "net": summary["money"]["net"]}

    def curve(self) -> list[dict]:
        """Кривая накопленного R: ноль, затем точка на каждую сделку с R."""
        return [{"n": index, "closed_at": _iso(at), "r": _r(total)} for index, (at, total) in enumerate(self._points())]

    # --- части --------------------------------------------------------------
    def _side(self, side: str) -> dict:
        own = [item for item in self.trades if item.side == side]
        rs = [item.result_r for item in own if item.result_r is not None]
        return {"trades": len(own), "trades_with_r": len(rs), "mean_r": _r(_mean(rs)),
                "win_rate": _share(sum(1 for r in rs if r > 0), len(rs)), "total_r": _r(sum(rs, _ZERO))}

    def _exits(self) -> list[dict]:
        groups: dict[str, list[TradeOutcome]] = {}
        for item in self.trades:
            groups.setdefault(item.exit_code, []).append(item)
        rows = [{"code": code, "kind": items[-1].exit_kind, "label": items[-1].exit_label,
                 "trades": len(items), "share": _share(len(items), len(self.trades))}
                for code, items in groups.items()]
        rows.sort(key=lambda row: (-row["trades"], row["code"]))
        return rows

    def _money(self) -> dict:
        gross = sum((item.gross for item in self.trades), _ZERO)
        fees = sum((item.fees for item in self.trades), _ZERO)
        net = sum((item.net for item in self.trades), _ZERO)
        fee_rs = [item.fees / item.risk for item in self.trades if item.risk is not None and item.risk > 0]
        return {"currency": CURRENCY, "gross": _money(gross), "fees": _money(fees), "net": _money(net),
                "fees_share": _ratio_share(fees, gross) if gross > 0 else None,
                "average_fees_r": _r(_mean(fee_rs))}

    def _points(self) -> list[tuple[datetime | None, Decimal]]:
        points: list[tuple[datetime | None, Decimal]] = [(None, _ZERO)]
        for item in self._with_r:
            points.append((item.closed_at, points[-1][1] + item.result_r))
        return points

    def _drawdown(self) -> tuple[Decimal, datetime | None]:
        peak, worst, bottom = _ZERO, _ZERO, None
        for at, total in self._points():
            peak = max(peak, total)
            if total - peak < worst:
                worst, bottom = total - peak, at
        return worst, bottom


def trade_stats(outcomes: Iterable[TradeOutcome]) -> TradeStats:
    """Статистика закрытых сделок одной привязки."""
    return TradeStats(outcomes)


def within(outcomes: Iterable[TradeOutcome], lower: datetime | None, upper: datetime | None) -> list[TradeOutcome]:
    """Сделки, закрытые в ``[lower, upper)``; ``None`` — без границы (add-binding-stats-api)."""
    return [item for item in outcomes
            if (lower is None or item.closed_at >= lower) and (upper is None or item.closed_at < upper)]


# --- расчёт -------------------------------------------------------------------
def _mean(values: list[Decimal]) -> Decimal | None:
    return sum(values, _ZERO) / len(values) if values else None


def _interval(rs: list[Decimal], mean: Decimal | None) -> dict | None:
    """95 % доверительный интервал среднего по Стьюденту; ``None`` при n < 2."""
    n = len(rs)
    if mean is None or n < 2:
        return None
    variance = sum(((r - mean) ** 2 for r in rs), _ZERO) / (n - 1)
    half = Decimal(repr(t_quantile(n - 1) * math.sqrt(float(variance)) / math.sqrt(n)))
    return {"low": _r(mean - half), "high": _r(mean + half)}


def _streak(rs: list[Decimal]) -> int:
    best = current = 0
    for r in rs:
        current = current + 1 if r < 0 else 0
        best = max(best, current)
    return best


# --- формат -------------------------------------------------------------------
def _r(value: Decimal | None) -> str | None:
    return None if value is None else format(value.quantize(_CENT, rounding=ROUND_HALF_UP), "f")


_money = _r


def _ratio_share(part: Decimal, whole: Decimal) -> str:
    return format((part / whole).quantize(_MILLI, rounding=ROUND_HALF_UP), "f")


def _share(part: int, whole: int) -> str | None:
    return _ratio_share(Decimal(part), Decimal(whole)) if whole else None


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.isoformat().replace("+00:00", "Z")


def _trade(item: TradeOutcome) -> dict:
    return {"id": item.ref, "instrument": item.instrument, "side": item.side,
            "opened_at": _iso(item.opened_at), "closed_at": _iso(item.closed_at),
            "result_r": _r(item.result_r), "mae_r": _r(item.mae_r), "mfe_r": _r(item.mfe_r),
            "gross": _money(item.gross), "fees": _money(item.fees), "net": _money(item.net),
            "exit": {"kind": item.exit_kind, "code": item.exit_code, "label": item.exit_label}}


# --- правило отключения (add-launch-guard) -----------------------------------
#: Порог правила «среднее после N сделок»: по умолчанию — «мало данных» П1, границы — команды запуска.
DRIFT_MIN_TRADES, DRIFT_LOWEST, DRIFT_HIGHEST = MIN_TRADES, 10, 500
DRIFT_NO_BASELINE, DRIFT_COLLECTING, DRIFT_OK, DRIFT_TRIGGERED = "no_baseline", "collecting", "ok", "triggered"


def drift_baseline(run_id: str, start: datetime | None, end: datetime | None,
                   outcomes: Iterable[TradeOutcome]) -> dict | None:
    """База правила из сделок привязки в прогоне истории: числа на момент запуска; меньше двух сделок с R —
    ``None`` (диапазона среднего нет)."""
    summary = trade_stats(outcomes).summary()
    interval = summary["mean_r_interval"]
    if interval is None:
        return None
    return {"run": run_id, "from": _iso(start), "to": _iso(end), "trades_with_r": summary["trades_with_r"],
            "mean_r": summary["mean_r"], "mean_r_low": interval["low"], "mean_r_high": interval["high"]}


def drift_rule(min_trades: int, since: datetime, baseline: dict | None) -> dict:
    """Правило, как его хранит участник состава (``contour_members.drift_json``)."""
    return {"min_trades": min_trades, "since": _iso(since), "baseline": baseline}


def drift_place(title: str) -> str:
    """Где торгует, для текста правила: «Счёт Финам» → «на «Счёте Финам»»."""
    return "«" + (title.replace("Счёт", "Счёте", 1) if title.startswith("Счёт") else title) + "»"


def drift_check(rule: dict, outcomes: Iterable[TradeOutcome] | None, title: str = "счёте") -> dict:
    """Правило «среднее после N сделок» по сделкам привязки в журнале контура (``trade-stats``).

    ``outcomes`` — закрытые сделки привязки (любые: берутся закрытые не раньше ``since``), ``None`` — журнал не
    читается. ``title`` — где торгует, для текста («на «Счёте Финам»»). Ответ — схема ``Drift`` API."""
    min_trades, baseline = int(rule["min_trades"]), rule.get("baseline")
    since = datetime.fromisoformat(str(rule["since"]).replace("Z", "+00:00"))
    view = {"rule": {"min_trades": min_trades}, "since": rule["since"], "baseline": baseline}
    if outcomes is None:
        return {**view, "live": None, "state": None, "triggered_at": None,
                "text": "Журнал контура не читается: правило отключения сейчас не проверить."}
    trades = sorted((item for item in outcomes if item.closed_at >= since), key=lambda item: (item.closed_at, item.ref))
    rs = [item for item in trades if item.result_r is not None]
    mean = _mean([item.result_r for item in rs])
    live = {"trades": len(trades), "trades_with_r": len(rs), "mean_r": _r(mean),
            "last_closed_at": _iso(trades[-1].closed_at) if trades else None}
    triggered_at, fired = None, 0
    if baseline is None:
        state = DRIFT_NO_BASELINE
    elif len(rs) < min_trades:
        state = DRIFT_COLLECTING
    else:
        low, total = Decimal(baseline["mean_r_low"]), _ZERO
        for index, item in enumerate(rs, start=1):
            total += item.result_r
            if index >= min_trades and total / index < low:
                triggered_at, fired = item.closed_at, index
                break
        state = DRIFT_OK if triggered_at is None else DRIFT_TRIGGERED
    return {**view, "live": live, "state": state, "triggered_at": _iso(triggered_at),
            "text": _drift_text(state, min_trades, live, baseline, title, fired)}


def _drift_text(state: str, min_trades: int, live: dict, baseline: dict | None, title: str, fired: int) -> str:
    def r(value: str | None) -> str:
        return "—" if value is None else value.replace(".", ",").replace("-", "−") + "R"

    if state == DRIFT_NO_BASELINE:
        return ("Сравнивать не с чем: у привязки не было завершённого прогона истории хотя бы с двумя сделками. "
                "Правило не сработает.")
    floor = f"история даже при невезении давала не меньше {r(baseline['mean_r_low'])} на сделку"
    if state == DRIFT_COLLECTING:
        return (f"Набрано {live['trades_with_r']} из {min_trades} сделок на {title}; после {min_trades} средний "
                f"результат сравнится с историей: {floor}.")
    if state == DRIFT_OK:
        return (f"После {live['trades_with_r']} сделок на {title} средний результат {r(live['mean_r'])} на сделку — "
                f"не хуже истории ({floor}).")
    return (f"Правило отключения сработало на {fired}-й сделке на {title}: средний результат опустился ниже "
            f"истории ({floor}). Сейчас {r(live['mean_r'])} на сделку за {live['trades_with_r']} сделок. "
            f"Связка торгует дальше — выключите её, если согласны.")
