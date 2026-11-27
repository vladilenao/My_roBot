"""Правила старых секций robot.toml при переносе в справочник (add-binding-catalog-export).

Перенесены из ``tests/unit/test_config_loader.py``: до К5 эти секции проверял загрузчик конфигурации, теперь —
разбор переноса (``src.catalog.legacy``) теми же правилами ``src.catalog.validation`` и с прежними текстами.
"""

import pytest

from src.catalog import CatalogError
from src.catalog.document import document_catalog, starter_document
from src.catalog.legacy import legacy_document
from src.catalog.validation import (check_management_profile, expand_tables, validate_global_ids,
                                    validate_triple_screen_hierarchy)
from src.decision.filters.triple_screen import TripleScreenParams
from src.strategies.contracts import Assignment
from tests.unit.catalog.support import STARTER

TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")


def _write(tmp_path, body: str):
    tmp_path.mkdir(parents=True, exist_ok=True)
    path = tmp_path / "robot.toml"
    path.write_text(body, encoding="utf-8")
    return path


def _migrate(path):
    """Перенос старых секций поверх стартового набора, с проверкой снимка."""
    document = legacy_document(path, starter=starter_document(), default_timeframe="1h", timeframes=TIMEFRAMES)
    return document_catalog(document, timeframes=TIMEFRAMES, where=path.name)


def _profiles(tmp_path, body: str) -> dict:
    return _migrate(_write(tmp_path, body)).management_profiles()


def test_starter_si_two_ma_cloud_bindings_on_5m():
    """Стартовый набор: сценарий сравнения на SI — две привязки ma_cloud_rsi_macd на 5m с фильтрами raw и
    triple_screen, затем macd, harmonic и flat (17.11)."""
    si = STARTER.future["SI"]
    assert si[:2] == [
        Assignment("future-si-ma-raw", "ma_cloud_rsi_macd", "ma_cloud", "raw", 10, timeframe="5m"),
        Assignment("future-si-ma-triple", "ma_cloud_rsi_macd", "ma_cloud", "triple_screen", 10, timeframe="5m"),
    ]
    assert [item.id for item in si[2:]] == ["future-si-macd", "future-si-harmonic", "future-si-flat"]


class TestTradeManagementProfiles:
    def test_unknown_profile_key_is_rejected(self, tmp_path):
        with pytest.raises(CatalogError, match="unexpected"):
            _profiles(tmp_path, '[trade_management.profiles.levels_rr]\ntype = "levels_rr"\n'
                                'target_R = [1.0, 2.0]\nshares = [0.5, 0.5]\nunexpected = 1\n')

    def test_duplicate_ids_are_rejected(self, tmp_path):
        with pytest.raises(CatalogError, match="глобально уникальным"):
            _migrate(_write(tmp_path, '[strategies.share.SBER]\n'
                                      'strategies = [{ id = "duplicate", name = "flat_triangle", management = "levels_rr" }]\n'
                                      '[strategies.future.NG]\n'
                                      'strategies = [{ id = "duplicate", name = "macd_rsi_stoch", management = "levels_rr" }]\n'))

    @pytest.mark.parametrize("profile", ["levels_rr", "atr_trend", "ma_cloud", "pattern_targets"])
    def test_stop_geometry_is_accepted_by_every_profile(self, tmp_path, profile):
        body = {
            "levels_rr": 'target_R = [1.0, 2.0]\nshares = [0.5, 0.5]\n',
            "atr_trend": 'atr_period = 14\ninitial_k = 2.0\ntrail_k = 2.0\ntp1_R = 1.0\ntp1_share = 0.5\n',
            "ma_cloud": 'ma_fast_period = 10\nma_slow_period = 40\n',
            "pattern_targets": 'fractions_to_D = [0.5, 1.0]\nshares = [0.5, 0.5]\n',
        }[profile]
        if profile == "atr_trend":   # старая пара tp1 вместо лестницы стартового набора
            body = body.replace("tp1_R = 1.0\ntp1_share = 0.5\n", "target_R = [1.0]\nshares = [0.5]\n")
        loaded = _profiles(tmp_path, f'[trade_management.profiles.{profile}]\ntype = "{profile}"\n{body}'
                                     'min_stop_atr = 1.5\nmin_stop_ticks = 12\nstop_beyond_bar = 1.0\nmax_stop_atr = 6.0\n')
        assert loaded[profile]["min_stop_ticks"] == 12

    def test_profile_without_geometry_keeps_only_its_own_keys(self):
        """Отсутствие геометрии — не ошибка: правило берёт дефолты, а не выдумывает ключи."""
        checked = check_management_profile("levels_rr", "levels_rr",
                                           {"type": "levels_rr", "target_R": [1.0, 2.0], "shares": [0.5, 0.5]},
                                           "robot.toml")
        assert "min_stop_atr" not in checked

    def test_unknown_geometry_key_names_the_key(self, tmp_path):
        with pytest.raises(CatalogError, match="min_stop_atr_multiplier") as error:
            _profiles(tmp_path, '[trade_management.profiles.levels_rr]\ntype = "levels_rr"\n'
                                'target_R = [1.0, 2.0]\nshares = [0.5, 0.5]\nmin_stop_atr_multiplier = 1.5\n')
        assert "levels_rr" in str(error.value) and "robot.toml" in str(error.value)

    @pytest.mark.parametrize("body,match", [
        ('min_stop_atr = -0.1\n', "min_stop_atr"),
        ('min_stop_ticks = 1.5\n', "min_stop_ticks"),
        ('min_stop_ticks = -2\n', "min_stop_ticks"),
        ('stop_beyond_bar = -1\n', "stop_beyond_bar"),
        ('max_stop_atr = -3\n', "max_stop_atr"),
        ('min_stop_atr = 4.0\nmax_stop_atr = 3.0\n', "max_stop_atr"),
    ])
    def test_stop_geometry_bounds_are_validated(self, tmp_path, body, match):
        with pytest.raises(CatalogError, match=match):
            _profiles(tmp_path, '[trade_management.profiles.levels_rr]\ntype = "levels_rr"\n'
                                'target_R = [1.0, 2.0]\nshares = [0.5, 0.5]\n' + body)

    def test_nonfinite_profile_value_is_rejected(self, tmp_path):
        with pytest.raises(CatalogError, match="initial_k"):
            _profiles(tmp_path, '[trade_management.profiles.atr_trend]\ntype = "atr_trend"\natr_period = 14\n'
                                'initial_k = nan\ntrail_k = 2.0\ntp1_R = 1.0\ntp1_share = 0.5\n')

    def test_target_shares_and_warmup_are_validated(self, tmp_path):
        with pytest.raises(CatalogError, match="shares"):
            _profiles(tmp_path, '[trade_management.profiles.levels_rr]\ntype = "levels_rr"\n'
                                'target_R = [1.0, 2.0]\nshares = [0.75, 0.75]\n')
        with pytest.raises(CatalogError, match="прогрева"):
            _profiles(tmp_path, '[trade_management.profiles.ma_cloud]\ntype = "ma_cloud"\n'
                                'ma_fast_period = 40\nma_slow_period = 10\n')

    def test_pattern_profile_requires_compatible_strategy(self, tmp_path):
        with pytest.raises(CatalogError, match="несовместим"):
            _migrate(_write(tmp_path, '[strategies.share.SBER]\n'
                                      'strategies = [{ id = "sber-pattern", name = "flat_triangle", management = "pattern_targets" }]\n'))

    def test_legacy_atr_pair_overrides_bundled_ladder(self, tmp_path):
        profiles = _profiles(tmp_path, '[trade_management.profiles.atr_trend]\ntp1_R = 1.2\ntp1_share = 0.5\n')
        profile = profiles["atr_trend"]
        assert profile["target_R"] == [1.2] and profile["shares"] == [0.5]
        assert "tp1_R" not in profile and "tp1_share" not in profile
        assert profile["atr_period"] == 14 and "ma_cloud" in profiles

    @pytest.mark.parametrize("body,key", [
        ("tp1_R = 1", "tp1_share"),
        ("tp1_share = 0.5", "tp1_R"),
        ("target_R = [1, 2]\ntp1_R = 1\ntp1_share = 0.5", "конфликт"),
        ("shares = [0.25, 0.25]\ntp1_share = 0.5", "конфликт"),
        ("target_R = [1, 2]\nshares = [0.5, 0.5]", "shares"),
        ("target_R = [2, 1]\nshares = [0.25, 0.25]", "target_R"),
        ("target_R = [1, 2]\nshares = [0.5]", "shares"),
        ("target_R = [true, 2]\nshares = [0.25, 0.25]", "target_R"),
        ("target_R = [1, 2]\nshares = [nan, 0.25]", "shares"),
    ])
    def test_invalid_ladder_forms_fail(self, tmp_path, body, key):
        with pytest.raises(CatalogError, match=key):
            _profiles(tmp_path, '[trade_management.profiles.atr_trend]\ntype = "atr_trend"\natr_period = 14\n'
                      + body + "\n")

    @pytest.mark.parametrize("profile", ["levels_rr", "pattern_targets"])
    @pytest.mark.parametrize("value", ["0", "1.5", "-1", "nan", "true"])
    def test_be_threshold_is_nonnegative_and_can_be_disabled(self, tmp_path, profile, value):
        body = f"[trade_management.profiles.{profile}]\nmin_be_r = {value}\n"
        if value in {"0", "1.5"}:
            assert _profiles(tmp_path, body)[profile]["min_be_r"] == float(value)
        else:
            with pytest.raises(CatalogError, match="min_be_r"):
                _profiles(tmp_path, body)


class TestHybridStrategyAssignments:
    def test_string_entry_is_rejected(self, tmp_path):
        with pytest.raises(CatalogError, match="id и management"):
            _migrate(_write(tmp_path, '[strategies.share.SBER]\nstrategies = ["flat_triangle"]\n'))

    def test_inline_table_with_filter_passes_through(self, tmp_path):
        catalog = _migrate(_write(tmp_path, '[strategies.future.ED]\nstrategies = [{ id = "ed-flat", '
                                            'name = "flat_triangle", management = "levels_rr", filter = "raw" }]\n'))
        assert catalog.future == {"ED": [Assignment("ed-flat", "flat_triangle", "levels_rr", "raw", timeframe="1h")]}

    def test_inline_table_without_name_raises(self, tmp_path):
        with pytest.raises(CatalogError, match="name"):
            _migrate(_write(tmp_path, '[strategies.share.SBER]\nstrategies = [{ filter = "raw" }]\n'))

    def test_inline_tf_and_ticker_timeframe(self, tmp_path):
        catalog = _migrate(_write(tmp_path, '[strategies.share.SBER]\ntimeframe = "15m"\nstrategies = [\n'
                                            '  { id = "sber-macd", name = "macd_rsi_stoch", management = "levels_rr", tf = "4h" },\n'
                                            '  { id = "sber-flat", name = "flat_triangle", management = "levels_rr" },\n]\n'))
        assert [item.timeframe for item in catalog.share["SBER"]] == ["4h", "15m"]
        assert catalog.instruments[0].timeframe == "15m"

    @pytest.mark.parametrize("body", [
        '[strategies.share.SBER]\nstrategies = [{ name = "macd_rsi_stoch", window = 3 }]\n',
        '[strategies.share]\nSBER = ["macd_rsi_stoch"]\n',
        '[strategies.share.SBER]\nstrategies = [42]\n',
        '[strategies.share.SBER]\n',
    ])
    def test_malformed_tables_raise(self, tmp_path, body):
        with pytest.raises(CatalogError):
            _migrate(_write(tmp_path, body))


def _table(strategies, timeframe=None):
    return {"strategies": strategies, "timeframe": timeframe}


def _expand(raw):
    return expand_tables(raw, "1h", TIMEFRAMES)


class TestExpandTables:
    """Каскад записи старой секции в типизированные Assignment (``src.catalog.validation.expand_tables``)."""

    def test_explicit_entry_preserves_identity_and_default_priority(self):
        assert _expand({"SBER": _table([{"id": "share-flat", "name": "flat_triangle", "management": "levels_rr"}])}) == {
            "SBER": [Assignment(id="share-flat", strategy="flat_triangle", management="levels_rr",
                                filter_profile="basic_levels", timeframe="1h")]}

    def test_duplicate_names_with_distinct_profiles(self):
        result = _expand({"SBER": _table([
            {"id": "sber-macd-raw", "name": "macd_rsi_stoch", "management": "levels_rr", "filter": "raw"},
            {"id": "sber-macd-basic", "name": "macd_rsi_stoch", "management": "levels_rr"}])})
        assert [a.filter_profile for a in result["SBER"]] == ["raw", "basic_levels"]

    def test_duplicate_assignment_id_is_rejected_across_instruments(self):
        with pytest.raises(CatalogError, match="повторяющийся id"):
            _expand({"SBER": _table([{"id": "shared", "name": "macd_rsi_stoch", "management": "levels_rr"}]),
                     "ED": _table([{"id": "shared", "name": "flat_triangle", "management": "levels_rr"}])})

    def test_duplicate_assignment_id_across_sources_is_rejected(self):
        share = _expand({"SBER": _table([{"id": "shared", "name": "macd_rsi_stoch", "management": "levels_rr"}])})
        future = _expand({"ED": _table([{"id": "shared", "name": "flat_triangle", "management": "levels_rr"}])})
        with pytest.raises(CatalogError, match="глобально уникальным"):
            validate_global_ids(share, future)

    def test_cascade(self):
        assert _expand({"SBER": _table([{"id": "a", "name": "macd_rsi_stoch", "management": "levels_rr", "tf": "15m"}],
                                       timeframe="1h")})["SBER"][0].timeframe == "15m"
        assert _expand({"SBER": _table([{"id": "a", "name": "flat_triangle", "management": "levels_rr"}],
                                       timeframe="5m")})["SBER"][0].timeframe == "5m"

    @pytest.mark.parametrize("kwargs", [{"tf": "2h"}, {}])
    def test_invalid_timeframes_raise(self, kwargs):
        table = _table([{"id": "a", "name": "macd_rsi_stoch", "management": "levels_rr", **kwargs}],
                       timeframe=None if kwargs else "2h")
        with pytest.raises(CatalogError, match="2h"):
            _expand({"SBER": table})


class TestTripleScreenSection:
    def test_section_parsed(self, tmp_path):
        screen = _migrate(_write(tmp_path, '[strategies.filter.triple_screen]\nmultiplier = 3\noversold = 25\n'
                                           'macd_fast = 5\n')).triple_screens()["triple_screen"]
        assert screen == TripleScreenParams(multiplier=3, oversold=25, macd_fast=5)

    def test_empty_section_means_defaults(self, tmp_path):
        screen = _migrate(_write(tmp_path, "[strategies.filter.triple_screen]\n")).triple_screens()["triple_screen"]
        assert screen == TripleScreenParams()

    @pytest.mark.parametrize("body,match", [
        ("window = 5\n", "window"),
        ("multiplier = 5.0\n", "целыми числами"),
        ("multiplier = true\n", "целыми числами"),
        ("oversold = 90\noverbought = 20\n", "oversold"),
        ("multiplier = 1\n", "множитель"),
    ])
    def test_invalid_values_rejected(self, tmp_path, body, match):
        with pytest.raises(CatalogError, match=match):
            _migrate(_write(tmp_path, "[strategies.filter.triple_screen]\n" + body))

    def test_unknown_filter_subsection_rejected(self, tmp_path):
        with pytest.raises(CatalogError, match="triple_screen"):
            _migrate(_write(tmp_path, "[strategies.filter]\nbogus = { x = 1 }\n"))


class TestTripleScreenHierarchy:
    @staticmethod
    def _binding(timeframe):
        return {"SBER": [Assignment(id="sber-macd", strategy="macd_rsi_stoch", management="levels_rr",
                                    filter_profile="triple_screen", timeframe=timeframe)]}

    def test_compatible_tf_passes(self):
        validate_triple_screen_hierarchy(self._binding("5m"), multiplier=5,
                                         ladder=("1m", "5m", "15m", "30m", "1h", "4h"), path="robot.toml")

    def test_incompatible_tf_raises(self):
        with pytest.raises(CatalogError, match="несовместима с профилем triple_screen"):
            validate_triple_screen_hierarchy(self._binding("1M"), multiplier=5, ladder=TIMEFRAMES, path="robot.toml")

    def test_migration_flow(self, tmp_path):
        """Привязка {filter = triple_screen, tf = 5m} проходит перенос; tf = 1M отсекается."""
        entry = ('[strategies.share.SBER]\nstrategies = [{ id = "sber-macd", name = "macd_rsi_stoch", '
                 'management = "levels_rr", filter = "triple_screen", tf = "%s" }]\n')
        result = _migrate(_write(tmp_path / "ok", entry % "5m")).binding("sber-macd")
        assert (result.strategy, result.filter_profile, result.timeframe) == ("macd_rsi_stoch", "triple_screen", "5m")
        with pytest.raises(CatalogError, match="несовместима с профилем triple_screen"):
            _migrate(_write(tmp_path / "bad", entry % "1M"))
