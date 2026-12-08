"""Статистика закрытых сделок одной привязки в R и рублях (add-run-binding-stats, спека trade-stats)."""

from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from src.trade_journal.stats import MIN_TRADES, TradeOutcome, t_quantile, trade_stats

UTC = timezone.utc
START = datetime(2026, 5, 20, 7, 0, tzinfo=UTC)


def _trade(index, r, *, side="long", gross="100", fees="10", risk="1000", mae="0.5", mfe="1.5",
           code="protective", kind="stop", label="стоп", closed=None):
    gross_d, fees_d = Decimal(gross), Decimal(fees)
    return TradeOutcome(
        ref=f"t_{index:04d}", instrument="BR-6.26", side=side,
        opened_at=START + timedelta(hours=index), closed_at=closed or START + timedelta(hours=index, minutes=30),
        result_r=None if r is None else Decimal(str(r)), mae_r=None if mae is None else Decimal(mae),
        mfe_r=None if mfe is None else Decimal(mfe), risk=None if risk is None else Decimal(risk),
        gross=gross_d, fees=fees_d, net=gross_d - fees_d, exit_kind=kind, exit_code=code, exit_label=label)


def _stats(rs, **kwargs):
    return trade_stats([_trade(index, r, **kwargs) for index, r in enumerate(rs)])


class TestRMetrics:
    def test_five_trades_scenario(self):
        """Сценарий «Пять сделок»: +2, −1, −1, +1.5, −1."""
        stats = _stats([2, -1, -1, 1.5, -1])
        summary = stats.summary()
        assert summary["trades"] == summary["trades_with_r"] == 5
        assert summary["total_r"] == "0.50" and summary["mean_r"] == "0.10"
        assert summary["mean_r_interval"] == {"low": "-1.78", "high": "1.98"}
        assert summary["win_rate"] == "0.400"
        assert summary["average_win_r"] == "1.75" and summary["average_loss_r"] == "-1.00"
        assert summary["profit_factor"] == "1.17"
        assert summary["max_drawdown"] == {"r": "-2.00", "at": "2026-05-20T09:30:00Z"}
        assert summary["longest_losing_streak"] == 2
        assert summary["low_sample"] is True and summary["min_trades"] == MIN_TRADES == 30

    def test_one_trade_has_no_interval(self):
        summary = _stats([1.2]).summary()
        assert summary["mean_r"] == "1.20" and summary["mean_r_interval"] is None
        assert summary["profit_factor"] is None and summary["average_loss_r"] is None

    def test_equal_results_give_point_interval(self):
        assert _stats([0.5, 0.5, 0.5]).summary()["mean_r_interval"] == {"low": "0.50", "high": "0.50"}

    def test_zero_r_is_neither_win_nor_loss(self):
        summary = _stats([0, 1, -1, 0]).summary()
        assert summary["win_rate"] == "0.250"
        assert summary["average_win_r"] == "1.00" and summary["average_loss_r"] == "-1.00"
        assert summary["longest_losing_streak"] == 1

    def test_no_trades(self):
        summary = trade_stats([]).summary()
        assert summary["trades"] == 0 and summary["low_sample"] is True
        assert summary["mean_r"] is None and summary["mean_r_interval"] is None and summary["win_rate"] is None
        assert summary["total_r"] == "0.00" and summary["max_drawdown"] == {"r": "0.00", "at": None}
        assert summary["longest_losing_streak"] == 0 and summary["exits"] == []
        assert summary["money"] == {"currency": "RUB", "gross": "0.00", "fees": "0.00", "net": "0.00",
                                    "fees_share": None, "average_fees_r": None}
        assert summary["sides"]["long"] == {"trades": 0, "trades_with_r": 0, "mean_r": None, "win_rate": None,
                                            "total_r": "0.00"}

    def test_drawdown_starts_from_zero(self):
        """Сразу в минус: падение от нуля, а не от первой точки."""
        assert _stats([-1, -0.5, 2]).summary()["max_drawdown"]["r"] == "-1.50"

    def test_order_by_close_time_not_input(self):
        late = _trade(0, -1, closed=START + timedelta(days=2))
        early = _trade(1, 2, closed=START + timedelta(days=1))
        detail = trade_stats([late, early]).detail()
        assert [point["r"] for point in detail["curve"]] == ["0.00", "2.00", "1.00"]
        assert [item["id"] for item in detail["closed_trades"]] == ["t_0001", "t_0000"]

    def test_averages_of_mae_and_mfe_skip_unknown(self):
        trades = [_trade(0, 1, mae="0.2", mfe="2.0"), _trade(1, -1, mae=None, mfe=None), _trade(2, 1, mae="0.6")]
        summary = trade_stats(trades).summary()
        assert summary["average_mae_r"] == "0.40" and summary["average_mfe_r"] == "1.75"


class TestLowSample:
    @pytest.mark.parametrize(("count", "low"), [(12, True), (29, True), (30, False), (31, False)])
    def test_threshold(self, count, low):
        assert _stats([1] * count).summary()["low_sample"] is low

    def test_threshold_counts_only_trades_with_r(self):
        trades = [_trade(index, 1) for index in range(29)] + [_trade(29, None)]
        summary = trade_stats(trades).summary()
        assert summary["trades"] == 30 and summary["trades_with_r"] == 29 and summary["low_sample"] is True


class TestWithoutR:
    def test_trade_without_risk(self):
        """Сценарий «Сделка без риска»: в рублях и списке есть, в R — нет."""
        trades = [_trade(0, 1, gross="100"), _trade(1, None, gross="50", risk=None), _trade(2, -1, gross="-80"),
                  _trade(3, 2, gross="200")]
        stats = trade_stats(trades)
        summary = stats.summary()
        assert summary["trades"] == 4 and summary["trades_with_r"] == 3
        assert summary["mean_r"] == "0.67" and summary["total_r"] == "2.00"
        assert summary["money"]["net"] == "230.00"
        detail = stats.detail()
        assert len(detail["closed_trades"]) == 4 and detail["closed_trades"][1]["result_r"] is None

    def test_curve_scenario(self):
        """Сценарий «Кривая трёх сделок»: +1, нет риска, −0.5."""
        detail = trade_stats([_trade(0, 1), _trade(1, None, risk=None), _trade(2, -0.5)]).detail()
        assert [(point["n"], point["r"]) for point in detail["curve"]] == [(0, "0.00"), (1, "1.00"), (2, "0.50")]
        assert detail["curve"][0]["closed_at"] is None
        assert detail["curve"][2]["closed_at"] == "2026-05-20T09:30:00Z"

    def test_losing_streak_skips_trades_without_r(self):
        assert _stats([-1, None, -1, 1, -1]).summary()["longest_losing_streak"] == 2


class TestSidesAndExits:
    def test_sides(self):
        trades = [_trade(0, 2, side="long"), _trade(1, -1, side="short"), _trade(2, -1, side="long"),
                  _trade(3, 1, side="short"), _trade(4, None, side="short", risk=None)]
        sides = trade_stats(trades).summary()["sides"]
        assert sides["long"] == {"trades": 2, "trades_with_r": 2, "mean_r": "0.50", "win_rate": "0.500",
                                 "total_r": "1.00"}
        assert sides["short"] == {"trades": 3, "trades_with_r": 2, "mean_r": "0.00", "win_rate": "0.500",
                                  "total_r": "0.00"}

    def test_exit_reasons_scenario(self):
        """Сценарий «Причины выхода»: 6 стопом, 3 второй целью, 1 встречным сигналом."""
        trades = ([_trade(index, -1) for index in range(6)]
                  + [_trade(6 + index, 2, code="tp:tp-2", kind="target", label="TP2") for index in range(3)]
                  + [_trade(9, 0.3, code="raw-opposite-signal", kind="signal", label="встречный сигнал")])
        exits = trade_stats(trades).summary()["exits"]
        assert [(row["code"], row["kind"], row["trades"], row["share"]) for row in exits] == [
            ("protective", "stop", 6, "0.600"), ("tp:tp-2", "target", 3, "0.300"),
            ("raw-opposite-signal", "signal", 1, "0.100")]
        assert exits[1]["label"] == "TP2"

    def test_equal_counts_ordered_by_code(self):
        trades = [_trade(0, 1, code="tp:tp-2", kind="target"), _trade(1, -1, code="protective")]
        assert [row["code"] for row in trade_stats(trades).summary()["exits"]] == ["protective", "tp:tp-2"]


class TestMoney:
    def test_fees_took_a_third(self):
        """Сценарий «Комиссии съели треть»: gross 3000, fees 1000."""
        trades = [_trade(0, 1, gross="2000", fees="600", risk="2000"), _trade(1, 1, gross="1000", fees="400",
                                                                             risk="1000")]
        money = trade_stats(trades).summary()["money"]
        assert money == {"currency": "RUB", "gross": "3000.00", "fees": "1000.00", "net": "2000.00",
                         "fees_share": "0.333", "average_fees_r": "0.35"}

    def test_loss_before_fees_has_no_share(self):
        """Сценарий «Убыток до комиссий»: gross −500, fees 200."""
        money = trade_stats([_trade(0, -1, gross="-500", fees="200")]).summary()["money"]
        assert money["net"] == "-700.00" and money["fees_share"] is None

    def test_average_fees_r_skips_unknown_risk(self):
        trades = [_trade(0, 1, fees="50", risk="1000"), _trade(1, None, fees="80", risk=None)]
        assert trade_stats(trades).summary()["money"]["average_fees_r"] == "0.05"


class TestDetail:
    def test_sum_of_trades_equals_total_and_curve_end(self):
        rs = [0.37, -1.02, 1.11, 2.49, -0.33, -1.0, 0.07]
        detail = _stats(rs).detail()
        total = sum(Decimal(item["result_r"]) for item in detail["closed_trades"])
        assert format(total, "f") == detail["total_r"] == detail["curve"][-1]["r"] == "1.69"
        assert len(detail["curve"]) == len(rs) + 1

    def test_trade_fields(self):
        item = _stats([1.5]).detail()["closed_trades"][0]
        assert item == {"id": "t_0000", "instrument": "BR-6.26", "side": "long",
                        "opened_at": "2026-05-20T07:00:00Z", "closed_at": "2026-05-20T07:30:00Z",
                        "result_r": "1.50", "mae_r": "0.50", "mfe_r": "1.50", "gross": "100.00", "fees": "10.00",
                        "net": "90.00", "exit": {"kind": "stop", "code": "protective", "label": "стоп"}}

    def test_summary_has_no_curve_or_trades(self):
        summary = _stats([1]).summary()
        assert "curve" not in summary and "closed_trades" not in summary


class TestStudent:
    @pytest.mark.parametrize(("df", "expected"), [(1, 12.706), (4, 2.776), (29, 2.045), (30, 2.042), (40, 2.021),
                                                  (60, 2.000), (120, 1.980), (1000, 1.962)])
    def test_quantiles_match_table(self, df, expected):
        assert t_quantile(df) == pytest.approx(expected, abs=0.001)

    def test_no_jump_after_table(self):
        assert t_quantile(30) - t_quantile(31) == pytest.approx(0.002, abs=0.001)

    def test_df_below_one_rejected(self):
        with pytest.raises(ValueError):
            t_quantile(0)


class TestBriefAndWindow:
    """Короткая сводка и период (add-binding-stats-api)."""

    def test_brief_is_summary_subset(self):
        stats = _stats([2, -1, None, 1.5, -1])
        summary, brief = stats.summary(), stats.brief()
        assert set(brief) == {"trades", "trades_with_r", "low_sample", "mean_r", "mean_r_interval", "win_rate",
                              "profit_factor", "max_drawdown", "net"}
        assert all(brief[key] == summary[key] for key in brief if key != "net")
        assert brief["net"] == summary["money"]["net"]

    def test_curve_without_trades_list(self):
        stats = _stats([1, None, -0.5])
        assert stats.curve() == stats.detail()["curve"]
        assert [point["r"] for point in stats.curve()] == ["0.00", "1.00", "0.50"]
        assert trade_stats([]).curve() == [{"n": 0, "closed_at": None, "r": "0.00"}]

    def test_within_is_half_open(self):
        from src.trade_journal.stats import within

        trades = [_trade(index, 1) for index in range(4)]   # закрыты в 07:30, 08:30, 09:30, 10:30
        lower, upper = trades[1].closed_at, trades[3].closed_at
        assert [item.ref for item in within(trades, lower, upper)] == ["t_0001", "t_0002"]
        assert within(trades, None, None) == trades
        assert [item.ref for item in within(trades, None, lower)] == ["t_0000"]
