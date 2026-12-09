from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, patch

import json

import pandas as pd
import pytest

import run
from src.assembly import contour, services
from src.catalog import BindingCatalog
from src.bot.launch import Chosen, LaunchRequest, Resolution
from src.bot.run_session import HistoricalRunSession
from src.data.cache import DataExhaustion
from src.history.preflight import PreflightReport
from src.instruments import Instrument, normalize_instrument
from src.portfolio import ContractMeta
from src.scheduler.clock import HistoricalClock
from src.trade_journal.storage import Storage


def _fake_client():
    client = MagicMock()
    client.__enter__.return_value = client
    client.__exit__.return_value = False
    return client


@pytest.fixture
def fake_instrument():
    class Instr:
        ticker = "NGV6"
        instrument_type = "future"

    return Instr()


SELECTOR_NG = ("NG (Природный газ) — NG-10.26", "NGV6", "future", "NG-10.26")


def _frame_with_candle():
    return pd.DataFrame({
        "datetime": pd.date_range("2024-01-01", periods=2, freq="1min"),
        "open": [100.0, 100.0],
        "low": [99.0, 99.0],
        "high": [101.0, 101.0],
        "close": [100.5, 100.5],
    })


class TestSmokeCommands:
    def test_version_prints_package_version(self, capsys):
        assert run._run_smoke_command(["--version"])

        assert capsys.readouterr().out == f"{run.__version__}\n"

    def test_config_smoke_uses_bundled_default(self, monkeypatch, capsys):
        loaded = {}

        def load_config(defaults, config_file, bundled_file):
            loaded.update(defaults=defaults, config_file=config_file, bundled_file=bundled_file)

        monkeypatch.setattr("src.config_loader.load_config", load_config)

        assert run._run_smoke_command(["--config-smoke"])

        assert loaded["bundled_file"].name == "default.toml"
        assert loaded["config_file"].name == "missing-robot.toml"
        assert capsys.readouterr().out == ("Конфигурация по умолчанию загружена.\n"
                                           "Стартовый набор справочника загружен: инструментов 23, привязок 88, "
                                           "профилей 7.\n")

    def test_unrecognized_arguments_are_not_smoke_commands(self):
        assert not run._run_smoke_command(["--no-prompt"])


class TestLoadContractsMetadata:
    def test_sets_contracts_from_context_client(self, fake_instrument):
        """Метаданные должны браться через `client_context` (Services-фасад), а не `get_client`."""
        fake_client = _fake_client()
        with patch("src.api.client.client_context", return_value=fake_client) as ctx, patch(
            "src.api.instruments.load_futures_contracts",
            return_value={"NGV6": ContractMeta("NGV6", 0.001, 8.4, 100, 100)},
        ) as loader, patch("src.assembly.contracts.TINKOFF_TOKEN", "t"):
            contracts = contour._load_contracts_metadata([fake_instrument])

        ctx.assert_called_once_with()
        loader.assert_called_once_with(fake_client, tickers={"NGV6"})
        assert contracts["NGV6"].price_step == 0.001

    def test_selector_tuples_use_real_ticker(self):
        """`(display, ticker, type[, name])` из селектора → в запрос идёт реальный тикер (индекс 1)."""
        assert contour._instrument_ticker(SELECTOR_NG) == "NGV6"
        assert contour._instrument_ticker(("RTS", "RIU6", "future")) == "RIU6"
        assert contour._instrument_ticker(SELECTOR_NG[:1]) == "NG (Природный газ) — NG-10.26"
        assert contour._instrument_ticker(None) is None

    def test_empty_without_token(self, fake_instrument):
        with patch("src.assembly.contracts.TINKOFF_TOKEN", ""), patch("src.assembly.contracts.log") as log:
            assert contour._load_contracts_metadata([fake_instrument]) == {}
        log.warning.assert_called_once()

    def test_no_instruments_skips_source_entirely(self):
        with patch("src.assembly.contracts.TINKOFF_TOKEN", ""), patch("src.assembly.contracts.log") as log:
            assert contour._load_contracts_metadata([]) == {}
        log.warning.assert_not_called()

    def test_exception_falls_back_to_empty(self, fake_instrument):
        with patch("src.api.client.client_context", side_effect=RuntimeError("boom")), patch(
            "src.assembly.contracts.TINKOFF_TOKEN", "t"
        ):
            assert contour._load_contracts_metadata([fake_instrument]) == {}


    def test_share_and_future_metadata_are_merged(self):
        fake_client = _fake_client()
        with patch("src.api.client.client_context", return_value=fake_client), patch(
            "src.api.instruments.load_futures_contracts",
            return_value={"NGV6": ContractMeta("NGV6", 0.001, 8.4, 100, 100)},
        ) as futures, patch(
            "src.api.instruments.load_share_contracts",
            return_value={"SBER": ContractMeta("SBER", 0.01, 1.0, 0.0, 0.0)},
        ) as shares, patch("src.assembly.contracts.TINKOFF_TOKEN", "t"):
            contracts = contour._load_contracts_metadata(
                [SELECTOR_NG, ("Сбербанк", "SBER", "share", "SBER")]
            )

        futures.assert_called_once_with(fake_client, tickers={"NGV6"})
        shares.assert_called_once_with(fake_client, tickers={"SBER"})
        assert set(contracts) == {"NGV6", "SBER"}
        assert contracts["SBER"].price_step == 0.01
        assert contracts["SBER"].step_cost == 1.0
        assert contracts["SBER"].go_buy == 0.0

    def test_missing_metadata_is_reported(self, caplog):
        fake_client = _fake_client()
        with patch("src.api.client.client_context", return_value=fake_client), patch(
            "src.api.instruments.load_futures_contracts", return_value={}
        ), patch("src.api.instruments.load_share_contracts", return_value={}), patch(
            "src.assembly.contracts.TINKOFF_TOKEN", "t"
        ):
            contracts = contour._load_contracts_metadata(
                [SELECTOR_NG, ("Сбербанк", "SBER", "share", "SBER")]
            )

        assert contracts == {}
        assert "SBER" in caplog.text
        assert "NGV6" in caplog.text

    def test_one_failing_type_keeps_other_metadata(self):
        fake_client = _fake_client()
        with patch("src.api.client.client_context", return_value=fake_client), patch(
            "src.api.instruments.load_futures_contracts",
            return_value={"NGV6": ContractMeta("NGV6", 0.001, 8.4, 100, 100)},
        ), patch(
            "src.api.instruments.load_share_contracts",
            side_effect=RuntimeError("каталог акций недоступен"),
        ), patch("src.assembly.contracts.TINKOFF_TOKEN", "t"):
            contracts = contour._load_contracts_metadata(
                [SELECTOR_NG, ("Сбербанк", "SBER", "share", "SBER")]
            )

        assert set(contracts) == {"NGV6"}

    def test_history_source_is_used_instead_of_token(self):
        fake_client = _fake_client()
        provider = MagicMock()
        provider.client_context.return_value = fake_client
        with patch("src.api.instruments.load_share_contracts", return_value={}) as shares:
            contour._load_contracts_metadata(
                [("Сбербанк", "SBER", "share", "SBER")], client_provider=provider
            )

        shares.assert_called_once_with(fake_client, tickers={"SBER"})


class TestHistoryMetadataWithoutToken:
    """Исторический режим не должен требовать `TINKOFF_TOKEN`."""

    def _provider(self, fake_client):
        provider = MagicMock()
        provider.client_context.return_value = fake_client
        return provider

    def test_futures_and_shares_load_with_no_token(self):
        fake_client = _fake_client()
        provider = self._provider(fake_client)
        with patch("src.assembly.contracts.TINKOFF_TOKEN", None), patch(
            "src.api.instruments.load_futures_contracts",
            return_value={"SiH5": ContractMeta("SiH5", 1.0, 1.0, 12345.67, 12345.67)},
        ) as futures, patch(
            "src.api.instruments.load_share_contracts",
            return_value={"SBER": ContractMeta("SBER", 0.01, 1.0, 0.0, 0.0)},
        ) as shares, patch(
            "src.assembly.contracts._token_client_context",
            side_effect=AssertionError("токен не должен быть нужен"),
        ):
            contracts = contour._load_contracts_metadata(
                [("Фьючерс", "SiH5", "future", "Si-6.25"),
                 ("Сбербанк", "SBER", "share", "SBER")],
                client_provider=provider,
            )

        futures.assert_called_once_with(fake_client, tickers={"SiH5"})
        shares.assert_called_once_with(fake_client, tickers={"SBER"})
        assert set(contracts) == {"SiH5", "SBER"}
        assert contracts["SiH5"].go_buy == 12345.67

    def test_entries_not_rejected_for_missing_metadata(self, caplog):
        fake_client = _fake_client()
        provider = self._provider(fake_client)
        with patch("src.assembly.contracts.TINKOFF_TOKEN", None), patch(
            "src.api.instruments.load_futures_contracts",
            return_value={"SiH5": ContractMeta("SiH5", 1.0, 1.0, 12345.67, 12345.67)},
        ), patch(
            "src.api.instruments.load_share_contracts",
            return_value={"SBER": ContractMeta("SBER", 0.01, 1.0, 0.0, 0.0)},
        ):
            contracts = contour._load_contracts_metadata(
                [("Фьючерс", "SiH5", "future", "Si-6.25"),
                 ("Сбербанк", "SBER", "share", "SBER")],
                client_provider=provider,
            )

        assert "no-contract-metadata" not in caplog.text
        assert "входы отклонятся" not in caplog.text
        assert set(contracts) == {"SiH5", "SBER"}

    def test_no_token_warning_absent_when_provider_available(self, caplog):
        fake_client = _fake_client()
        provider = self._provider(fake_client)
        with patch("src.assembly.contracts.TINKOFF_TOKEN", None), patch(
            "src.api.instruments.load_futures_contracts", return_value={}
        ), patch("src.api.instruments.load_share_contracts", return_value={}):
            contour._load_contracts_metadata(
                [("Фьючерс", "SiH5", "future", "Si-6.25")], client_provider=provider
            )

        assert "TINKOFF_TOKEN" not in caplog.text


class TestRuntimeComposition:
    def test_prepared_minute_retries_same_packet_after_commit_failure(self):
        event = SimpleNamespace(trade_id="trade-1", event_id="event-1")
        broker = MagicMock()
        broker.drain_addressed_events.return_value = [event]
        broker.drain_events.return_value = []
        manager = MagicMock()
        manager.consume.side_effect = [RuntimeError("temporary storage error"), None]
        storage = MagicMock()
        storage.load_trades.return_value = ()
        storage.execution_bar_boundaries.return_value = {}
        cache = MagicMock()
        cache.frame_for.return_value = _frame_with_candle()
        with patch("src.assembly.contour.trading_enabled", return_value=True), patch(
            "src.trade_journal.storage.Storage", return_value=storage
        ), patch("src.broker.create_addressable_journal_broker", return_value=broker), patch(
            "src.trade_management.manager.TradeManager", return_value=manager
        ), patch("src.assembly.contour._load_contracts_metadata", return_value={}), patch(
            "src.assembly.contour.print_contract_metadata"
        ), patch("src.assembly.contour._risk_limits"):
            runtime = contour._build_runtime([SELECTOR_NG], cache, MagicMock(), run.runtime_dir(), catalog=BindingCatalog())

        assert runtime.post_tick({"1m"}) is False
        assert runtime.post_tick({"1m"}) is True
        broker.track_bar.assert_called_once()
        assert manager.consume.call_count == 2
        assert manager.consume.call_args_list[0].args[0] is event
        assert manager.consume.call_args_list[1].args[0] is event
        cache.mark_processed.assert_called_once()

    def test_simulator_exception_does_not_continue_from_mutated_memory(self):
        broker = MagicMock()
        broker.track_bar.side_effect = RuntimeError("partial in-memory state")
        storage = MagicMock()
        storage.load_trades.return_value = ()
        storage.execution_bar_boundaries.return_value = {}
        cache = MagicMock()
        cache.frame_for.return_value = _frame_with_candle()
        with patch("src.assembly.contour.trading_enabled", return_value=True), patch(
            "src.trade_journal.storage.Storage", return_value=storage
        ), patch("src.broker.create_addressable_journal_broker", return_value=broker), patch(
            "src.trade_management.manager.TradeManager", return_value=MagicMock()
        ), patch("src.assembly.contour._load_contracts_metadata", return_value={}), patch(
            "src.assembly.contour.print_contract_metadata"
        ), patch("src.assembly.contour._risk_limits"):
            runtime = contour._build_runtime([SELECTOR_NG], cache, MagicMock(), run.runtime_dir(), catalog=BindingCatalog())

        with pytest.raises(contour._UnsafeExecutionState):
            runtime.post_tick(("1m",))
        cache.mark_processed.assert_not_called()
        broker.drain_addressed_events.assert_not_called()

    def test_notify_only_never_initializes_storage_or_broker(self):
        with patch("src.assembly.contour.trading_enabled", return_value=False), patch(
            "src.trade_journal.storage.Storage"
        ) as storage, patch("src.broker.create_addressable_journal_broker") as broker:
            runtime = contour._build_runtime([], MagicMock(), MagicMock(), run.runtime_dir(), catalog=BindingCatalog())

        assert runtime.trade_manager is None
        assert runtime.post_tick is None
        assert not hasattr(runtime, "execution")
        storage.assert_not_called()
        broker.assert_not_called()

    def test_simulation_uses_sqlite_and_addressed_broker_without_legacy_adapter(self):
        broker = MagicMock()
        broker.drain_events.return_value = []
        manager = MagicMock()
        storage = MagicMock()
        bus = MagicMock()
        storage.load_trades.return_value = ()
        with patch("src.assembly.contour.trading_enabled", return_value=True), patch(
            "src.trade_journal.storage.Storage", return_value=storage
        ) as storage_cls, patch(
            "src.broker.create_addressable_journal_broker", return_value=broker
        ) as broker_factory, patch(
            "src.trade_management.manager.TradeManager", return_value=manager
        ) as manager_cls, patch("src.assembly.contour._load_contracts_metadata", return_value={}), patch(
            "src.assembly.contour.print_contract_metadata"
        ), patch("src.assembly.contour._risk_limits") as limits:
            runtime = contour._build_runtime([], MagicMock(), bus, run.runtime_dir(), catalog=BindingCatalog())

        storage_cls.assert_called_once_with(
            run.runtime_dir() / contour.DATABASE_FILE,
            journal_path=run.runtime_dir() / contour.JOURNAL_FILE,
            positions_path=run.runtime_dir() / contour.POSITIONS_FILE,
            audit_path=run.runtime_dir() / contour.AUDIT_FILE,
            audit_max_bytes=contour.AUDIT_MAX_BYTES,
            audit_backup_count=contour.AUDIT_BACKUP_COUNT,
            initial_deposit=str(contour.INITIAL_DEPOSIT),
            clock=None,
            export_interval=None,
            csv_on_flush_only=False,
        )
        broker_factory.assert_called_once_with(
            contour.INITIAL_DEPOSIT, contour.CLEARING_TIMES, contract_names={}
        )
        manager_cls.assert_called_once_with(
            storage,
            broker,
            initial_balance=contour.Decimal(str(contour.INITIAL_DEPOSIT)),
            capital_provider=None,
            budget_observer=ANY,
            execution_observer=ANY,
            profiles_config=BindingCatalog().management_profiles(),
            profile_versions=BindingCatalog().profile_versions(),
            risk_limits=limits.return_value,
            max_qty=contour.RISK_LIMITS.get("max_qty"),
            commission=contour.RISK_LIMITS.get("commission"),
            commission_pct=contour.RISK_LIMITS.get("commission_pct"),
            commission_rate=None,                 # ставка инструмента — только у контура на брокере
            slippage=contour.RISK_LIMITS.get("slippage"),
            slippage_tolerance=contour.RISK_LIMITS.get("slippage_tolerance"),
            min_trade_risk_pct=contour.RISK_LIMITS.get("min_trade_risk_pct"),
            portfolio_pct=contour.RISK_LIMITS.get("portfolio_pct", 2),
            min_risk_cost_ratio=contour.RISK_LIMITS.get("min_risk_cost_ratio", 2),
            min_net_payoff=contour.RISK_LIMITS.get("min_net_payoff", 1.5),
            max_slippage_r=contour.RISK_LIMITS.get("max_slippage_r", 0.25),
            max_entry_deviation_r=contour.RISK_LIMITS.get("max_entry_deviation_r", 0.25),
            live_market_provider=None,
            contract_expiry_block_days=run.CONTRACT_EXPIRY_BLOCK_DAYS,
            contract_expiry_close_before_end_min=run.CONTRACT_EXPIRY_CLOSE_BEFORE_END_MIN,
            direction_limits=contour.TRADING_DIRECTIONS,
            clock=None,
            signal_filter=ANY,
            cluster_gate=None,
            intraday_settings=contour.INTRADAY_SETTINGS,
            session_calendar=ANY,
        )
        manager.restore.assert_called_once_with()
        limits.assert_called_once_with()
        assert runtime.trade_manager is manager
        assert not hasattr(runtime, "risk_manager")
        assert not hasattr(runtime, "execution")

        callbacks = manager_cls.call_args.kwargs
        callbacks["budget_observer"]({"risk_state": "unknown", "unknown_reason": "нет подтверждённого стопа"})
        alert = bus.publish.call_args.args[0]
        assert alert.type is contour.EventType.RISK_LIMIT_HIT and alert.get("risk_scope") == "portfolio"
        assert "trade_id" not in alert.payload
        callbacks["execution_observer"](SimpleNamespace(trade_id="trade", timestamp=datetime(2026, 1, 1), filled_quantity=2,
            price=contour.Decimal(100), fee=contour.Decimal(0), fee_source="broker", reason="entry", execution_id="exec", status="fill"),
            {"action_type": "OPEN", "instrument_id": "SBER", "side": "BUY", "gross_pnl": contour.Decimal(0), "net_pnl": contour.Decimal(0),
             "fees_total": contour.Decimal(0), "fees_known": True, "pnl_units": "RUB", "quantity_remaining": 2})
        fact = bus.publish.call_args.args[0]
        assert fact.type is contour.EventType.TRADE_OPENED and fact.get("fee_source") == "broker"
        assert fact.get("fee") == 0 and fact.get("quantity_remaining") == 2
        assert fact.get("side") == "BUY"

    def test_build_runtime_normalizes_selector_tuples_before_consumers(self):
        broker = MagicMock()
        broker.drain_events.return_value = []
        broker.drain_addressed_events.return_value = []
        manager = MagicMock()
        storage = MagicMock()
        storage.load_trades.return_value = ()
        storage.execution_bar_boundaries.return_value = {}
        cache = MagicMock()
        cache.frame_for.return_value = _frame_with_candle()
        with patch("src.assembly.contour.trading_enabled", return_value=True), patch(
            "src.trade_journal.storage.Storage", return_value=storage
        ), patch(
            "src.broker.create_addressable_journal_broker", return_value=broker
        ), patch(
            "src.trade_management.manager.TradeManager", return_value=manager
        ), patch("src.assembly.contour._load_contracts_metadata", return_value={}), patch(
            "src.assembly.contour.print_contract_metadata"
        ), patch("src.assembly.contour._risk_limits"):
            runtime = contour._build_runtime([SELECTOR_NG], cache, MagicMock(), run.runtime_dir(), catalog=BindingCatalog())

        storage.set_names.assert_called_once_with({"NGV6": "NG-10.26"})
        broker.set_names.assert_called_once_with({"NGV6": "NG-10.26"})

        runtime.post_tick(("1m",))

        instrument = cache.frame_for.call_args.args[0]
        assert isinstance(instrument, Instrument)
        assert instrument.ticker == "NGV6"
        assert instrument.short_name == "NG-10.26"
        broker.track_bar.assert_called_once()


    def test_closed_market_tick_without_bars_completes_and_keeps_clearing_behaviour(self):
        # Задача 5.4 календаря: в перерыв/после закрытия свежих 1m нет, но
        # post_tick отрабатывает. Адресный брокер не ведёт CSV-клиринг
        # (journal=None, снят в a317d9c) — календарь это не меняет.
        broker = MagicMock()
        broker.drain_addressed_events.return_value = []
        broker.drain_events.return_value = [MagicMock()]
        broker.run_clearing_if_due.return_value = True
        manager = MagicMock()
        storage = MagicMock()
        storage.load_trades.return_value = ()
        storage.execution_bar_boundaries.return_value = {}
        cache = MagicMock()
        cache.frame_for.return_value = pd.DataFrame()
        bus = MagicMock()
        with patch("src.assembly.contour.trading_enabled", return_value=True), patch(
            "src.trade_journal.storage.Storage", return_value=storage
        ), patch(
            "src.broker.create_addressable_journal_broker", return_value=broker
        ), patch(
            "src.trade_management.manager.TradeManager", return_value=manager
        ), patch("src.assembly.contour._load_contracts_metadata", return_value={}), patch(
            "src.assembly.contour.print_contract_metadata"
        ), patch("src.assembly.contour._risk_limits"), patch("src.assembly.contour._broker_event", side_effect=lambda event: event):
            runtime = contour._build_runtime([SELECTOR_NG], cache, bus, run.runtime_dir(), catalog=BindingCatalog())
            assert runtime.post_tick(("1m",)) is True

        broker.track_bar.assert_not_called()
        broker.run_clearing_if_due.assert_not_called()


class TestInstrumentNames:
    def test_share_named_by_ticker(self):
        names = contour._instrument_names(
            [normalize_instrument(("SBER", "SBER", "share")), normalize_instrument(("GAZP", "GAZP", "share"))]
        )

        assert names == {"SBER": "SBER", "GAZP": "GAZP"}

    def test_future_keeps_contract_name(self):
        instruments = [
            normalize_instrument(("NG (Природный газ) — NG-9.26", "NGV6", "future", "NG-9.26")),
            normalize_instrument(("NG (Природный газ) — NG-10.26", "NGV7", "future")),
        ]

        assert contour._instrument_names(instruments) == {"NGV6": "NG-9.26"}


SHIFTED_START = datetime(2024, 1, 3, 4, 2)
SELECTOR_SBER = ("Сбербанк", "SBER", "share")


def _preflight_report(*, start, ok=True, shift_to=None):
    return PreflightReport(
        problems=() if ok else ("SBER 1m: свечи не покрывают конец диапазона",),
        notes=() if shift_to is None else ("начало диапазона сдвинуто",),
        start=shift_to or start,
        shift_to=shift_to,
        checked_pairs=2,
        detail=["SBER 1m: пусто", "SBER 1h: пусто"],
    )


class TestHistoryStartShift:
    """Проверка границ может перенести начало: прогон собирается заново."""

    START = datetime(2024, 1, 1, 0, 0)
    END = datetime(2024, 1, 5, 0, 0)

    def _launch(self, tmp_path, report):
        session = MagicMock(start=self.START, end=self.END)
        with (
            patch.object(run, "setup_logging"),
            patch.object(run, "_resolve_request",
                         return_value=Resolution([SELECTOR_SBER], [Chosen("SBER", "SBER", "share")], [])) as selector,
            patch.object(run, "active_pairs", return_value=[("SBER", "1m")]),
            patch.object(run, "_warmup_bars", return_value=41),
            patch.object(run, "run_preflight", return_value=report),
            patch.object(contour, "build_channels") as channels,
        ):
            code, shifted, instruments = run._launch(
                state_dir=tmp_path / "state",
                client_provider=MagicMock(),
                clock=MagicMock(),
                session=session,
                channel_names=[],
                history=True,
                launch=LaunchRequest("history", "api", ("SBER",), start=self.START, end=self.END, pause=0.0),
            )
        return code, shifted, instruments, selector, channels

    def test_launch_hands_shift_back_without_starting_bot(self, tmp_path):
        code, shifted, instruments, _selector, channels = self._launch(
            tmp_path, _preflight_report(start=self.START, shift_to=SHIFTED_START)
        )

        assert (code, shifted) == (3, SHIFTED_START)
        assert [item.ticker for item in instruments] == ["SBER"]
        channels.assert_not_called()

    def test_launch_reuses_instruments_of_previous_attempt(self, tmp_path):
        ready = [normalize_instrument(SELECTOR_SBER)]

        with (
            patch.object(run, "setup_logging"),
            patch.object(run, "_resolve_request") as selector,
            patch.object(run, "active_pairs", return_value=[("SBER", "1m")]),
            patch.object(run, "_warmup_bars", return_value=41),
            patch.object(
                run, "run_preflight",
                return_value=_preflight_report(start=self.START, ok=False),
            ),
            patch.object(contour, "build_channels") as channels,
        ):
            code, shifted, instruments = run._launch(
                state_dir=tmp_path / "state",
                client_provider=MagicMock(),
                clock=MagicMock(),
                session=MagicMock(start=self.START, end=self.END),
                channel_names=[],
                history=True,
                instruments=ready,
            )

        selector.assert_not_called()
        channels.assert_not_called()
        assert (code, shifted, instruments) == (2, None, ready)


def test_historical_preflight_calendar_loads_once_before_returning_expectation():
    from src.history.preflight import Pair

    unknown = SimpleNamespace(phase=SimpleNamespace(value="unknown"))
    known = SimpleNamespace(phase=SimpleNamespace(value="closed"))
    calendar = MagicMock()
    calendar.expectation.side_effect = [unknown, known]

    result = run._historical_calendar_expectation(calendar)(
        Pair("NG", "future", "1m", "uid-1", "NG-1.25"), datetime(2026, 10, 13, 12)
    )

    assert result is known
    calendar.service.assert_called_once_with(datetime(2026, 10, 13, 12))


class TestRunHistoryRetry:
    """Повтор исторического прогона: один раз, в той же папке, с теми же инструментами и снимком."""

    START = datetime(2024, 1, 1, 0, 0)
    END = datetime(2024, 1, 5, 0, 0)

    def _run(self, tmp_path):
        self.provider = MagicMock()
        self.sync = run.MarketDataSync(status="synchronized", snapshot_generation=42)
        with (
            patch.object(run, "HistoricalClock"),
            patch.object(run, "build_run_session"),
            patch.object(services, "_timeframes", return_value={"1m"}),
            patch.object(run, "smallest_period", return_value=timedelta(minutes=1)),
        ):
            return run._run_history(self.START, self.END, 0.0, None, state_dir=tmp_path,
                                    provider=self.provider, market_data_sync=self.sync)

    def test_rejected_attempt_is_cleared_and_range_rerun_in_same_folder(self, tmp_path):
        calls = []
        for name in ("launch.json", "status.json", "console.log", "bot_debug.log", "bot_debug.log.1"):
            (tmp_path / name).write_text("keep", encoding="utf-8")

        def launch(**kwargs):
            calls.append(kwargs)
            if len(calls) == 1:
                (tmp_path / "trades.sqlite3").write_text("first attempt", encoding="utf-8")
                (tmp_path / "telegram-diagnostics").mkdir()
                return 3, SHIFTED_START, ["ready"]
            return 0, None, ["ready"]

        with patch.object(run, "_launch", side_effect=launch):
            code = self._run(tmp_path)

        assert code == 0
        assert [call["state_dir"] for call in calls] == [tmp_path, tmp_path]
        assert calls[0]["instruments"] is None and calls[1]["instruments"] == ["ready"]
        assert calls[0]["client_provider"] is calls[1]["client_provider"] is self.provider
        assert calls[0]["market_data_sync"] is calls[1]["market_data_sync"] is self.sync
        assert sorted(item.name for item in tmp_path.iterdir()) == [
            "bot_debug.log", "bot_debug.log.1", "console.log", "launch.json", "status.json"]
        self.provider.prepare_snapshot.assert_not_called()

    def test_plain_run_is_not_repeated(self, tmp_path):
        with patch.object(run, "_launch", return_value=(2, None, ["ready"])) as launcher:
            code = self._run(tmp_path)

        assert code == 2
        assert launcher.call_count == 1

    def test_endless_shift_stops_after_one_retry(self, tmp_path):
        with patch.object(run, "_launch", return_value=(3, SHIFTED_START, ["ready"])) as launcher:
            code = self._run(tmp_path)

        assert code == 3
        assert launcher.call_count == 2


class TestFinishHistoryReportsCheckedHorizon:
    """Границы проверенного горизонта доезжают из сессии в отчёт прогона."""

    def _session(self, exhaustion):
        clock = HistoricalClock(
            datetime(2026, 9, 25, 12, 0),
            datetime(2026, 10, 10, 12, 0),
            timedelta(minutes=1),
            0.0,
            sleeper=lambda secs: None,
        )
        session = HistoricalRunSession(clock)
        for _ in range(5):
            clock.advance()
        session.mark_data_exhausted(exhaustion)
        return session

    def _finish(self, tmp_path, session):
        cache = MagicMock(
            missed_bars=7, gaps=1, longest_gap=pd.Timedelta(hours=6)
        )
        timeline = MagicMock()
        timeline.now.return_value = pd.Timestamp("2026-09-25 12:05")
        state_dir = tmp_path / "run-1"

        contour._finish_history(
            Storage(tmp_path / "trades.sqlite3", initial_deposit="100000"),
            session,
            cache,
            timeline,
            state_dir,
        )
        payload = json.loads((state_dir / "report.json").read_text(encoding="utf-8"))
        text = (state_dir / "report.txt").read_text(encoding="utf-8")
        return payload, text

    def test_deferred_journal_projections_are_written_before_report(self, tmp_path):
        storage = Storage(
            tmp_path / "trades.sqlite3", initial_deposit="100000",
            journal_path=tmp_path / "trade_event.csv", positions_path=tmp_path / "trade_summary.csv",
            export_interval=3600, csv_on_flush_only=True,
        )
        with storage.transaction() as connection:
            connection.execute("UPDATE account SET balance = '99000'")
        assert storage._csv_pending
        cache = MagicMock(missed_bars=0, gaps=0, longest_gap=None)
        timeline = MagicMock()
        timeline.now.return_value = pd.Timestamp("2026-09-25 12:05")

        contour._finish_history(storage, self._session(None), cache, timeline, tmp_path / "run-1")

        assert not storage._csv_pending
        required, exported = storage.connection.execute(
            "SELECT required_revision, exported_revision FROM export_state"
        ).fetchone()
        assert exported == required
        storage.close()

    def test_limited_horizon_is_reported_as_limited(self, tmp_path):
        session = self._session(
            DataExhaustion(
                at=pd.Timestamp("2026-09-25 12:05"),
                horizon_start=pd.Timestamp("2026-09-25 12:05"),
                horizon_end=pd.Timestamp("2026-10-02 12:05"),
                range_end=pd.Timestamp("2026-10-10 12:00"),
                horizon_limited=True,
            )
        )

        payload, text = self._finish(tmp_path, session)

        assert payload["covered"] is False
        assert payload["crashed"] is False
        assert payload["checked_horizon"] == {
            "start": "2026-09-25 12:05",
            "end": "2026-10-02 12:05",
            "limited": True,
        }
        assert "Проверенный горизонт: 2026-09-25 12:05 — 2026-10-02 12:05" in text
        assert "ограничен семью сутками" in text
        assert "следующий бар не найден в проверенном горизонте" in payload["stop_reason"]

    def test_full_remainder_is_reported_as_checked(self, tmp_path):
        session = self._session(
            DataExhaustion(
                at=pd.Timestamp("2026-09-25 12:05"),
                horizon_start=pd.Timestamp("2026-09-25 12:05"),
                horizon_end=pd.Timestamp("2026-10-10 12:00"),
                range_end=pd.Timestamp("2026-10-10 12:00"),
                horizon_limited=False,
            )
        )

        payload, text = self._finish(tmp_path, session)

        assert payload["checked_horizon"]["limited"] is False
        assert "проверен весь остаток диапазона" in payload["stop_reason"]
        assert "ограничен семью сутками" not in text


def test_execution_boundaries_translate_legacy_ticker_to_live_uid():
    boundary = datetime(2026, 10, 8, 11, 20)
    aliases = {"EDZ6": "uid-ed", "uid-ed": "uid-ed"}

    assert contour._canonical_execution_boundaries(
        {"EDZ6": (boundary, True)}, aliases) == {"uid-ed": (boundary, True)}


def test_live_loop_does_not_swallow_unsafe_execution_state():
    from src.bot.trading_bot import TradingBot

    bot = SimpleNamespace(
        _run=SimpleNamespace(should_stop=lambda: False),
        _data_cache=SimpleNamespace(data_generation=0),
        _timeline=MagicMock(),
        _report_error=MagicMock(),
        _tick_poll_secs=1,
    )
    live = MagicMock()
    live.step.side_effect = contour._UnsafeExecutionState("unsafe")

    with patch("src.bot.live_analysis.LiveAnalysis", return_value=live), pytest.raises(contour._UnsafeExecutionState):
        TradingBot._loop_live(bot)

    bot._report_error.assert_not_called()


class TestHistoryLogSettings:
    def test_live_uses_logging_section(self):
        settings = run._log_settings(False, None)

        assert settings == {"level": run.LOGGING_LEVEL, "max_bytes": run.LOGGING_MAX_BYTES,
                            "backup_count": run.LOGGING_BACKUP_COUNT}

    def test_history_uses_historical_logging_and_market_clock(self, monkeypatch):
        window = (datetime(2025, 8, 7, 11), datetime(2025, 8, 7, 15))
        monkeypatch.setitem(run.HISTORICAL_LOGGING, "debug_from", window[0])
        monkeypatch.setitem(run.HISTORICAL_LOGGING, "debug_to", window[1])
        clock = HistoricalClock(datetime(2025, 8, 7), datetime(2025, 8, 8), timedelta(minutes=1), 0)

        settings = run._log_settings(True, clock)

        assert settings["level"] == run.HISTORICAL_LOGGING["level"]
        assert settings["max_bytes"] == run.HISTORICAL_LOGGING["max_bytes"]
        assert settings["debug_window"] == window
        assert settings["clock"]() == datetime(2025, 8, 7)

    def test_history_without_window(self, monkeypatch):
        monkeypatch.setitem(run.HISTORICAL_LOGGING, "debug_from", None)
        monkeypatch.setitem(run.HISTORICAL_LOGGING, "debug_to", None)

        assert run._log_settings(True, None)["debug_window"] is None


def test_binding_resolver_picks_nearest_family_contract(monkeypatch):
    """add-tinvest-orders: привязка NG без явного контракта получает ближайший контракт семейства."""
    from contextlib import contextmanager

    from src.api import instruments as api_instruments
    from src.assembly import contracts as assembly_contracts
    from src.instruments import selector
    from src.portfolio import ContractMeta

    now = datetime.now()
    futures = [("NG (Природный газ) — NG-11.26", "NGX6", "future", "NG-11.26", now + timedelta(days=26)),
               ("NG (Природный газ) — NG-12.26", "NGZ6", "future", "NG-12.26", now + timedelta(days=56))]
    monkeypatch.setattr(selector, "active_futures_with_expiry", lambda client, market_now=None: futures)
    monkeypatch.setattr(api_instruments, "find_working_instrument_with_name",
                        lambda client, ticker, kind, market_now=None: ("uid-" + ticker, None))
    monkeypatch.setattr(assembly_contracts, "_load_contracts_metadata", lambda instruments, **_: {
        "NGX6": ContractMeta("uid-NGX6", 0.001, 8.07, 6000, 6100, expiration_date=now + timedelta(days=26))})

    @contextmanager
    def client_context():
        yield object()

    core = SimpleNamespace(client_provider=SimpleNamespace(client_context=client_context), request_budget=None)
    [(instrument, contracts)] = run._binding_resolver(core)([{"id": "future-ng-macd", "instrument": "NG",
                                                              "instrument_type": "future"}])

    assert instrument["ticker"] == "NGX6" and instrument["short_name"] == "NG-11.26"
    assert contracts["NGX6"]["go_buy"] == 6000


def test_binding_resolver_asks_catalog_once_and_margin_once_per_contract(monkeypatch):
    """05.11: 19 привязок по 6 контрактам — 57 запросов каталога и 19 маржи, квота брокера ~20 в минуту
    (fix-sandbox-restart-safety). Пакетом — один каталог и маржа по разу на контракт."""
    from contextlib import contextmanager

    from src.assembly import contracts as assembly_contracts
    from src.bot import launch
    from src.portfolio import ContractMeta

    calls = []

    class Instruments:
        def futures(self, **kwargs):
            calls.append(("futures", kwargs.get("instrument_status")))
            return SimpleNamespace(instruments=[])

        def get_futures_margin(self, *, instrument_id):
            calls.append(("margin", instrument_id))
            return None

    raw = SimpleNamespace(instruments=Instruments())

    def resolve_emulation(tokens, client, *, future_strategies, **_):
        client.instruments.futures(instrument_status=1)          # ближайший контракт семейства
        client.instruments.futures(instrument_status=1)          # проверка тикера
        family = next(iter(future_strategies))
        return SimpleNamespace(instruments=[(family, family + "Z6", "future", family + "-12.26")], rejections=())

    def load(instruments, *, client_provider, **_):
        with client_provider.client_context() as client:
            client.instruments.futures(instrument_status=1)
            ticker = instruments[0].ticker
            client.instruments.get_futures_margin(instrument_id="uid-" + ticker)
        return {ticker: ContractMeta(ticker, 0.01, 8.0, 100, 100)}

    monkeypatch.setattr(launch, "resolve_emulation", resolve_emulation)
    monkeypatch.setattr(assembly_contracts, "_load_contracts_metadata", load)

    @contextmanager
    def client_context():
        yield raw

    core = SimpleNamespace(client_provider=SimpleNamespace(client_context=client_context), request_budget=None)
    cards = [{"id": f"future-{family.lower()}-{n}", "instrument": family, "instrument_type": "future"}
             for family in ("BR", "ED", "NG") for n in range(3)]

    results = run._binding_resolver(core)(cards)

    assert [payload["ticker"] for payload, _ in results] == ["BRZ6"] * 3 + ["EDZ6"] * 3 + ["NGZ6"] * 3
    assert calls.count(("futures", 1)) == 1
    assert sorted(call for call in calls if call[0] == "margin") == [("margin", "uid-BRZ6"), ("margin", "uid-EDZ6"),
                                                                       ("margin", "uid-NGZ6")]


class TestHistoryPreflight:
    """Проверка без очереди идёт теми же шагами, что процесс прогона (add-history-preflight-api)."""

    START = datetime(2024, 1, 1, 0, 0)
    END = datetime(2024, 1, 5, 0, 0)
    REQUEST = LaunchRequest("history", "api", ("SBER",), start=START, end=END, pause=0.0)

    def _resolution(self):
        return Resolution([SELECTOR_SBER], [Chosen("SBER", "SBER", "share")], [])

    def _patches(self, report):
        return (
            patch.object(run, "setup_logging"),
            patch.object(run, "_resolve_request", return_value=self._resolution()),
            patch.object(run, "active_pairs", return_value=[("SBER", "1m")]),
            patch.object(run, "_warmup_bars", return_value=41),
            patch.object(run, "run_preflight", **({"side_effect": report} if isinstance(report, list)
                                                  else {"return_value": report})),
            patch.object(contour, "build_channels"),
        )

    def _check(self, report):
        p = self._patches(report)
        with p[0], p[1], p[2], p[3], p[4] as preflight, p[5]:
            outcome = run._history_preflight(self.REQUEST, MagicMock())
        return outcome, preflight

    def test_reason_is_the_reason_of_refused_run(self, tmp_path):
        report = _preflight_report(start=self.START, ok=False)
        progress = MagicMock()
        p = self._patches(report)
        with p[0], p[1], p[2], p[3], p[4], p[5]:
            code, _, _ = run._launch(state_dir=tmp_path / "state", client_provider=MagicMock(),
                                     clock=MagicMock(), session=MagicMock(start=self.START, end=self.END),
                                     channel_names=[], launch=self.REQUEST, progress=progress)
        outcome, _ = self._check(report)
        assert code == 2 and not outcome.ok
        progress.fail.assert_called_once_with(outcome.reason)
        assert outcome.problems() == list(report.problems)

    def test_ok_check_has_bindings_and_writes_nothing(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        outcome, preflight = self._check(_preflight_report(start=self.START))
        assert outcome.ok and outcome.reason is None and outcome.start == self.START
        assert [row["instrument"] for row in outcome.bindings] == ["SBER"] * len(run._catalog().share.get("SBER", []))
        assert preflight.call_count == 1 and list(tmp_path.iterdir()) == []

    def test_shifted_start_is_checked_again_like_run(self):
        shifted = _preflight_report(start=self.START, shift_to=SHIFTED_START)
        outcome, preflight = self._check([shifted, _preflight_report(start=SHIFTED_START)])
        assert outcome.ok and outcome.start == SHIFTED_START
        assert [call.kwargs["start"] for call in preflight.call_args_list] == [self.START, SHIFTED_START]
        assert outcome.all_notes()[0] == "начало диапазона сдвинуто"

    def test_second_shift_is_service_code(self):
        shifted = _preflight_report(start=self.START, shift_to=SHIFTED_START)
        again = _preflight_report(start=SHIFTED_START, shift_to=SHIFTED_START + timedelta(hours=1))
        outcome, preflight = self._check([shifted, again])
        assert outcome.exit_code == 3 and outcome.reason == "процесс прогона завершился с кодом 3"
        assert preflight.call_count == 2

    def test_rejections_of_emulator(self):
        from src.bot.launch import Rejection

        rejected = Resolution([], [], [Rejection("NG-03.20", "Контракт не найден.")])
        with patch.object(run, "_resolve_request", return_value=rejected), \
                patch.object(run, "run_preflight") as preflight:
            outcome = run._history_preflight(self.REQUEST, MagicMock())
        assert outcome.reason == "NG-03.20: Контракт не найден." and not preflight.called

    def test_unavailable_emulator_raises_before_resolution(self):
        from src.api.emulator_client import EmulatorError

        provider = MagicMock()
        provider.client_context.return_value.__enter__.return_value.ping.side_effect = EmulatorError(
            "SOURCE_UNAVAILABLE", "Эмулятор недоступен: Connection refused")
        with patch.object(run, "_resolve_request") as resolve, pytest.raises(EmulatorError):
            run._history_preflight(self.REQUEST, provider)
        resolve.assert_not_called()


def _catalog_broker(monkeypatch):
    """Брокер для состава эмуляции из справочника: NG — два контракта, TCSG не подтверждается."""
    from contextlib import contextmanager

    from src.api import instruments as api_instruments
    from src.assembly import contracts as assembly_contracts
    from src.instruments import selector
    from src.portfolio import ContractMeta

    now = datetime.now()
    futures = [("NG (Природный газ) — NG-11.26", "NGX6", "future", "NG-11.26", now + timedelta(days=1)),
               ("NG (Природный газ) — NG-12.26", "NGZ6", "future", "NG-12.26", now + timedelta(days=30))]
    monkeypatch.setattr(selector, "active_futures_with_expiry", lambda client, market_now=None: futures)

    def validate(client, ticker, kind, market_now=None):
        if ticker == "TCSG":
            raise ValueError("нет свечей")
        return ("uid-" + ticker, None)

    monkeypatch.setattr(api_instruments, "find_working_instrument_with_name", validate)
    monkeypatch.setattr(assembly_contracts, "_load_contracts_metadata", lambda instruments, **_: {
        item.ticker: ContractMeta("uid-" + item.ticker, 0.001, 8.07, 6000, 6100) for item in instruments})

    @contextmanager
    def client_context():
        yield object()

    return SimpleNamespace(client_provider=SimpleNamespace(client_context=client_context), request_budget=None)


def _k3_catalog():
    from src.catalog.model import BindingCatalog
    from src.strategies.contracts import Assignment

    flat = Assignment("share-sber-flat", "flat_triangle", "levels_rr", timeframe="1h")
    tcsg = Assignment("share-tcsg-flat", "flat_triangle", "levels_rr", timeframe="1h")
    macd = Assignment("future-ng-macd", "macd_rsi_stoch", "levels_rr", timeframe="15m")
    return BindingCatalog.from_mappings({"SBER": [flat], "TCSG": [tcsg]}, {"NG": [macd]}, revision=3)


def test_catalog_resolver_maps_refs_to_members(monkeypatch):
    """add-binding-catalog-emulation: инструменты справочника → участники с контрактом; отказ — причина."""
    from src.assembly.emulation_catalog import Resolved

    core = _catalog_broker(monkeypatch)
    monkeypatch.setattr(run, "_catalog", _k3_catalog)
    results = run._catalog_resolver(core)([("share", "SBER"), ("share", "TCSG"), ("future", "NG")])
    assert isinstance(results[("share", "SBER")], Resolved) and results[("share", "SBER")].member.key == "SBER"
    ng = results[("future", "NG")]
    assert ng.member.key == "NGZ6" and ng.member.name == "NG-12.26" and ng.member.contract["NGZ6"]["go_buy"] == 6000
    assert "Брокер не подтвердил" in results[("share", "TCSG")]


def test_catalog_launch_skips_excluded_and_keeps_unresolved(monkeypatch):
    from src.assembly.core_state import Exclusion
    from src.bot.launch import ALL, MODE_EMULATION, SOURCE_API, LaunchRequest

    core = _catalog_broker(monkeypatch)
    monkeypatch.setattr(run, "_catalog", _k3_catalog)
    noted = {}
    composer = SimpleNamespace(exclusions=lambda: (Exclusion("future", "NG"),), note_unresolved=noted.update)
    request = LaunchRequest(MODE_EMULATION, SOURCE_API, (ALL,))
    resolution = run._catalog_launch(request, core.client_provider, None, None, composer)
    assert resolution.ok and [item.name for item in resolution.chosen] == ["SBER"]
    assert list(noted) == [("share", "TCSG")]
    nothing = SimpleNamespace(exclusions=lambda: (Exclusion("future", "NG"), Exclusion("share", "SBER"),
                                                  Exclusion("share", "TCSG")), note_unresolved=noted.update)
    refused = run._catalog_launch(request, core.client_provider, None, None, nothing)
    assert not refused.ok and "нет активных привязок" in refused.rejections[0].reason
