import sys

import pytest

from src.config_loader import ConfigError, app_dir, load_config


def _defaults():
    return {
        "timeframe": "1h",
        "sleep_seconds": 3600,
        "heartbeat_every_ticks": 60,
        "tick_poll_secs": 1,
        "tick_timeout_secs": 65,
        "instrument_type": "future",
        "ticker": "NGU6",
        "notifier_channels": ["console"],
        "notifier_console_events": ["decision"],
        "notifier_telegram_events": ["signal"],
    }


def test_app_dir_resolves_to_project_root_in_dev():
    from pathlib import Path

    import src.config_loader as loader

    assert app_dir() == Path(loader.__file__).resolve().parent.parent


def test_app_dir_uses_executable_folder_when_frozen(monkeypatch):
    from pathlib import Path

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", "/fake/app/robot-v1")
    assert app_dir() == Path("/fake/app")


def test_external_config_overrides_bundled_defaults(tmp_path):
    bundled = tmp_path / "default.toml"
    bundled.write_text("[robot]\ntimeframe = \"1h\"\n", encoding="utf-8")
    external = tmp_path / "robot.toml"
    external.write_text("[robot]\ntimeframe = \"5m\"\n", encoding="utf-8")

    cfg = load_config(_defaults(), config_file=external, bundled_file=bundled)
    assert cfg["timeframe"] == "5m"


def test_default_lookup_applies_robot_toml_after_bundled_defaults(tmp_path, monkeypatch):
    import src.config_loader as loader

    bundled = tmp_path / "default.toml"
    bundled.write_text("[robot]\ntimeframe = \"1h\"\n", encoding="utf-8")
    external = tmp_path / "robot.toml"
    external.write_text("[robot]\ntimeframe = \"5m\"\n", encoding="utf-8")
    monkeypatch.setattr(loader, "app_dir", lambda: tmp_path)
    monkeypatch.setattr(loader, "_root_dir", lambda: tmp_path)

    cfg = loader.load_config(_defaults())

    assert cfg["timeframe"] == "5m"


def test_bundled_default_used_when_no_external(tmp_path):
    bundled = tmp_path / "default.toml"
    bundled.write_text("[robot]\ntimeframe = \"5m\"\n", encoding="utf-8")
    missing = tmp_path / "no_such_robot.toml"

    cfg = load_config(_defaults(), config_file=missing, bundled_file=bundled)
    assert cfg["timeframe"] == "5m"


def test_missing_files_fall_back_to_defaults(tmp_path):
    missing = tmp_path / "no_such_file.toml"
    cfg = load_config(
        _defaults(), config_file=missing, bundled_file=missing
    )
    assert cfg == _defaults()


class TestRiskLimitsConfiguration:
    """Привязки и профили — справочник (add-binding-catalog-export): здесь остались только риск-лимиты;
    правила старых секций профилей — ``tests/unit/catalog/test_legacy_rules.py``."""

    def test_min_trade_risk_pct_cannot_exceed_the_portfolio_limit(self, tmp_path):
        cfg = _write(
            tmp_path,
            '[trading.risk_limits]\nportfolio_pct = 2.0\nmin_trade_risk_pct = 3.0\n',
        )
        with pytest.raises(ConfigError, match="min_trade_risk_pct"):
            load_config(_defaults(), config_file=cfg)

    def test_min_trade_risk_pct_may_be_zero(self, tmp_path):
        """Ноль — это осознанное «не проверять», а не запрещённое значение."""
        cfg = _write(
            tmp_path,
            '[trading.risk_limits]\nportfolio_pct = 2.0\nmin_trade_risk_pct = 0.0\n',
        )

        loaded = load_config(_defaults(), config_file=cfg)

        assert loaded["risk_limits"]["min_trade_risk_pct"] == 0.0

    def test_min_trade_risk_pct_must_be_non_negative(self, tmp_path):
        cfg = _write(
            tmp_path,
            '[trading.risk_limits]\nportfolio_pct = 2.0\nmin_trade_risk_pct = -0.5\n',
        )
        with pytest.raises(ConfigError, match="min_trade_risk_pct"):
            load_config(_defaults(), config_file=cfg)

    @pytest.mark.parametrize("key", ["commission", "slippage"])
    def test_costs_are_validated_as_non_negative_numbers(self, tmp_path, key):
        negative = _write(
            tmp_path / "negative", f'[trading.risk_limits]\n{key} = -1.0\n',
        )
        with pytest.raises(ConfigError, match=key):
            load_config(_defaults(), config_file=negative)

        zero = _write(tmp_path / "zero", f'[trading.risk_limits]\n{key} = 0.0\n')
        loaded = load_config(_defaults(), config_file=zero)
        assert loaded["risk_limits"][key] == 0.0

    def test_nonfinite_risk_value_is_rejected(self, tmp_path):
        cfg = _write(tmp_path, '[trading.risk_limits]\nportfolio_pct = nan\n')
        with pytest.raises(ConfigError, match="portfolio_pct"):
            load_config(_defaults(), config_file=cfg)


class TestPortfolioEconomicsConfiguration:
    @pytest.mark.parametrize("body,key", [
        ("trade_pct = 0", "trade_pct"),
        ("instrument_pct = 4", "instrument_pct"),
        ("groups = {}", "groups"),
        ("trade_pct = 2\ninstrument_pct = 4\nportfolio_pct = 6\ngroups = { energy = 4 }", "trade_pct"),
    ])
    def test_legacy_limits_require_explicit_migration(self, tmp_path, body, key):
        path = _write(tmp_path, "[trading.risk_limits]\n" + body + "\n")
        with pytest.raises(ConfigError, match=key) as error:
            load_config({}, config_file=path)
        assert str(path) in str(error.value)
        assert "portfolio_pct" in str(error.value)
        assert "автоматически не переносятся" in str(error.value)

    @pytest.mark.parametrize("value", ["0", "1", "2", "100"])
    def test_global_percentage_range(self, tmp_path, value):
        cfg = load_config({}, config_file=_write(tmp_path, f"[trading.risk_limits]\nportfolio_pct = {value}\n"))
        assert cfg["risk_limits"]["portfolio_pct"] == float(value)

    @pytest.mark.parametrize("value", ["-1", "101", "nan", "inf", "true", '"2"'])
    def test_invalid_global_percentage_names_key(self, tmp_path, value):
        with pytest.raises(ConfigError, match="portfolio_pct"):
            load_config({}, config_file=_write(tmp_path, f"[trading.risk_limits]\nportfolio_pct = {value}\n"))

    def test_missing_values_receive_positive_costs_and_global_defaults(self, tmp_path):
        cfg = load_config({}, config_file=_write(tmp_path, "[trading.risk_limits]\nmax_qty = 3\n"))
        risk = cfg["risk_limits"]
        assert (risk["portfolio_pct"], risk["commission"], risk["slippage"]) == (2, 1.5, 1)
        assert (risk["min_risk_cost_ratio"], risk["min_net_payoff"], risk["max_slippage_r"]) == (2, 1.5, 0.25)

    @pytest.mark.parametrize("key", ["min_risk_cost_ratio", "min_net_payoff", "max_slippage_r", "commission", "slippage"])
    @pytest.mark.parametrize("value", ["-1", "nan", "inf", "true"])
    def test_economics_values_are_finite_nonnegative_numbers(self, tmp_path, key, value):
        with pytest.raises(ConfigError, match=key):
            load_config({}, config_file=_write(tmp_path, f"[trading.risk_limits]\n{key} = {value}\n"))

    def test_explicit_zero_values_override_bundled_values(self, tmp_path):
        bundled = app_dir() / "default.toml"
        cfg = load_config({}, bundled_file=bundled, config_file=_write(
            tmp_path, "[trading.risk_limits]\ncommission = 0\nslippage = 0\n"
            "min_risk_cost_ratio = 0\nmin_net_payoff = 0\nmax_slippage_r = 0\n",
        ))
        risk = cfg["risk_limits"]
        assert all(risk[key] == 0 for key in ("commission", "slippage", "min_risk_cost_ratio", "min_net_payoff", "max_slippage_r"))
        assert risk["portfolio_pct"] == 2

    @pytest.mark.parametrize("key", ["liquidity_floor", "algorithm_version"])
    def test_unknown_economics_keys_are_not_ignored(self, tmp_path, key):
        with pytest.raises(ConfigError, match=key):
            load_config({}, config_file=_write(tmp_path, f"[trading.risk_limits]\n{key} = 1\n"))


class TestDirectionsConfiguration:
    def test_absent_section_allows_both_sides(self, tmp_path):
        cfg = load_config({}, config_file=_write(tmp_path, "[trading.risk_limits]\nportfolio_pct = 2\n"))
        assert cfg.get("directions") is None

    def test_partial_table_keeps_only_supplied_types(self, tmp_path):
        cfg = load_config({}, config_file=_write(tmp_path, "[trading.directions]\nshare = [\"long\"]\n"))
        assert cfg["directions"] == {"share": ["long"]}

    def test_future_and_share_explicit_list(self, tmp_path):
        cfg = load_config({}, config_file=_write(
            tmp_path, "[trading.directions]\nfuture = [\"long\", \"short\"]\nshare = [\"long\"]\n",
        ))
        assert cfg["directions"] == {"future": ["long", "short"], "share": ["long"]}

    @pytest.mark.parametrize("body,match", [
        ('share = ["szhort"]', "szhort"),
        ('share = ["LONG"]', "long"),
        ("share = []", "непустым"),
        ('share = "long"', "непустым"),
    ])
    def test_invalid_directions_raise_config_error_with_key(self, tmp_path, body, match):
        with pytest.raises(ConfigError, match=match) as error:
            load_config({}, config_file=_write(tmp_path, f"[trading.directions]\n{body}\n"))
        assert "trading.directions" in str(error.value)

    def test_duplicate_directions_are_deduplicated(self, tmp_path):
        cfg = load_config({}, config_file=_write(tmp_path, "[trading.directions]\nshare = [\"long\", \"long\"]\n"))
        assert cfg["directions"] == {"share": ["long"]}


def test_unknown_key_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[robot]\nbogus = 1\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_unknown_section_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[unknown]\nfoo = 1\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_invalid_legacy_notifier_channel_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannel = \"sms\"\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_unknown_channel_in_channels_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannels = [\"sms\"]\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_empty_channels_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannels = []\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_duplicate_channel_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannels = [\"console\", \"console\"]\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_legacy_channel_becomes_single_element_channels(tmp_path):
    legacy = tmp_path / "robot.toml"
    legacy.write_text("[notifier]\nchannel = \"telegram\"\n", encoding="utf-8")

    config = load_config(_defaults(), config_file=legacy)

    assert config["notifier_channels"] == ["telegram"]
    assert "notifier" not in config


def test_legacy_channel_and_channels_together_raise_config_error(tmp_path):
    both = tmp_path / "robot.toml"
    both.write_text(
        "[notifier]\nchannel = \"telegram\"\nchannels = [\"console\"]\n", encoding="utf-8"
    )

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=both)


def test_per_channel_events_are_parsed(tmp_path):
    ok = tmp_path / "robot.toml"
    ok.write_text(
        "[notifier]\nchannels = [\"console\", \"telegram\"]\n\n"
        "[notifier.console]\nevents = [\"decision\", \"signal\"]\n\n"
        "[notifier.telegram]\nevents = [\"trade_closed\"]\n",
        encoding="utf-8",
    )

    config = load_config(_defaults(), config_file=ok)

    assert config["notifier_channels"] == ["console", "telegram"]
    assert config["notifier_console_events"] == ["decision", "signal"]
    assert config["notifier_telegram_events"] == ["trade_closed"]


def test_telegram_request_timeout_is_parsed(tmp_path):
    ok = tmp_path / "robot.toml"
    ok.write_text(
        "[notifier]\nchannels = [\"telegram\"]\n\n"
        "[notifier.telegram]\nevents = [\"signal\"]\nrequest_timeout = 30\n",
        encoding="utf-8",
    )

    config = load_config(_defaults(), config_file=ok)

    assert config["notifier_telegram_request_timeout"] == 30


def test_request_timeout_in_console_subsection_raises(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text(
        "[notifier]\nchannels = [\"console\"]\n\n"
        "[notifier.console]\nevents = [\"signal\"]\nrequest_timeout = 30\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="request_timeout"):
        load_config(_defaults(), config_file=bad)


def test_nonpositive_request_timeout_raises(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text(
        "[notifier]\nchannels = [\"telegram\"]\n\n"
        "[notifier.telegram]\nevents = [\"signal\"]\nrequest_timeout = 0\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="request_timeout"):
        load_config(_defaults(), config_file=bad)


def test_max_transport_attempts_is_parsed(tmp_path):
    ok = tmp_path / "robot.toml"
    ok.write_text(
        "[notifier]\nchannels = [\"telegram\"]\n\n"
        "[notifier.telegram]\nevents = [\"signal\"]\nmax_transport_attempts = 3\n",
        encoding="utf-8",
    )

    config = load_config(_defaults(), config_file=ok)

    assert config["notifier_telegram_max_transport_attempts"] == 3


def test_max_transport_attempts_in_console_subsection_raises(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text(
        "[notifier]\nchannels = [\"console\"]\n\n"
        "[notifier.console]\nevents = [\"signal\"]\nmax_transport_attempts = 2\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="max_transport_attempts"):
        load_config(_defaults(), config_file=bad)


def test_zero_max_transport_attempts_raises(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text(
        "[notifier]\nchannels = [\"telegram\"]\n\n"
        "[notifier.telegram]\nevents = [\"signal\"]\nmax_transport_attempts = 0\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError, match="max_transport_attempts"):
        load_config(_defaults(), config_file=bad)


def test_unknown_event_type_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text(
        "[notifier]\nchannels = [\"console\"]\n\n[notifier.console]\nevents = [\"nope\"]\n",
        encoding="utf-8",
    )

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_missing_events_key_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannels = [\"console\"]\n\n[notifier.console]\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_unknown_notifier_subsection_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[notifier]\nchannels = [\"console\"]\n\n[notifier.sms]\nevents = [\"signal\"]\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


def test_wrong_type_raises_config_error(tmp_path):
    bad = tmp_path / "robot.toml"
    bad.write_text("[robot]\nsleep_seconds = \"fast\"\n", encoding="utf-8")

    with pytest.raises(ConfigError):
        load_config(_defaults(), config_file=bad)


class TestCatchUpBars:
    def test_key_optional_in_tick_section(self, tmp_path):
        cfg = load_config(_defaults(), config_file=_write(tmp_path, "[tick]\npoll_secs = 1\n"))
        assert "tick_catch_up_bars" not in cfg

    def test_valid_int_value(self, tmp_path):
        cfg = load_config(_defaults(), config_file=_write(tmp_path, "[tick]\ncatch_up_bars = 2\n"))
        assert cfg["tick_catch_up_bars"] == 2

    def test_wrong_type_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[tick]\ncatch_up_bars = \"2\"\n")
        with pytest.raises(ConfigError, match="tick_catch_up_bars"):
            load_config(_defaults(), config_file=cfg)

    def test_negative_value_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[tick]\ncatch_up_bars = -1\n")
        with pytest.raises(ConfigError, match="catch_up_bars"):
            load_config(_defaults(), config_file=cfg)

    def test_bool_value_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[tick]\ncatch_up_bars = true\n")
        with pytest.raises(ConfigError, match="catch_up_bars"):
            load_config(_defaults(), config_file=cfg)


class TestAnalysisDepth:
    def test_key_optional_in_robot_section(self, tmp_path):
        cfg = load_config(_defaults(), config_file=_write(tmp_path, "[robot]\ntimeframe = \"1h\"\n"))
        assert "analysis_depth" not in cfg

    def test_valid_value(self, tmp_path):
        cfg = load_config(_defaults(), config_file=_write(tmp_path, "[robot]\nanalysis_depth = 200\n"))
        assert cfg["analysis_depth"] == 200

    @pytest.mark.parametrize("value", ["30", "2000", "150.5", "true", "\"150\""])
    def test_invalid_value_rejected(self, tmp_path, value):
        cfg = _write(tmp_path, f"[robot]\nanalysis_depth = {value}\n")
        with pytest.raises(ConfigError, match="analysis_depth"):
            load_config(_defaults(), config_file=cfg)

    def test_default_is_150(self):
        from src import config
        assert config._DEFAULTS["analysis_depth"] == 150
        assert "analysis_depth = 150" in (config.Path(config.__file__).parents[1] / "default.toml").read_text()


class TestContractExpiryBlockDays:
    def test_key_optional_in_trading_section(self, tmp_path):
        cfg = load_config(_defaults(), config_file=_write(tmp_path, "[trading]\ninitial_deposit = 100000\n"))
        assert "contract_expiry_block_days" not in cfg

    def test_key_overrides_default(self, tmp_path):
        cfg = load_config(
            _defaults(), config_file=_write(tmp_path, "[trading]\ncontract_expiry_block_days = 5\n")
        )
        assert cfg["contract_expiry_block_days"] == 5

    def test_zero_is_allowed(self, tmp_path):
        cfg = load_config(
            _defaults(), config_file=_write(tmp_path, "[trading]\ncontract_expiry_block_days = 0\n")
        )
        assert cfg["contract_expiry_block_days"] == 0

    def test_wrong_type_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[trading]\ncontract_expiry_block_days = \"2\"\n")
        with pytest.raises(ConfigError, match="contract_expiry_block_days"):
            load_config(_defaults(), config_file=cfg)

    def test_negative_value_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[trading]\ncontract_expiry_block_days = -1\n")
        with pytest.raises(ConfigError, match="contract_expiry_block_days"):
            load_config(_defaults(), config_file=cfg)

    def test_bool_value_rejected(self, tmp_path):
        cfg = _write(tmp_path, "[trading]\ncontract_expiry_block_days = true\n")
        with pytest.raises(ConfigError, match="contract_expiry_block_days"):
            load_config(_defaults(), config_file=cfg)


class TestContractExpiryCloseBeforeEnd:
    def test_default_is_twenty_minutes(self):
        from src.config import _DEFAULTS
        assert _DEFAULTS["contract_expiry_close_before_end_min"] == 20

    def test_key_overrides_default(self, tmp_path):
        cfg = load_config(
            _defaults(), config_file=_write(tmp_path, "[trading]\ncontract_expiry_close_before_end_min = 45\n")
        )
        assert cfg["contract_expiry_close_before_end_min"] == 45

    @pytest.mark.parametrize("value", ["-1", "1.5", "true", "\"20\""])
    def test_invalid_value_rejected(self, tmp_path, value):
        cfg = _write(tmp_path, f"[trading]\ncontract_expiry_close_before_end_min = {value}\n")
        with pytest.raises(ConfigError, match="contract_expiry_close_before_end_min"):
            load_config(_defaults(), config_file=cfg)


def _write(tmp_path, body: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    cfg = tmp_path / "robot.toml"
    cfg.write_text(body, encoding="utf-8")
    return cfg


