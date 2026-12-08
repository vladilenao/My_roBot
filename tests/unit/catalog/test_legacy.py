"""Перенос старых секций robot.toml в справочник (add-binding-catalog-export, design.md решение 5)."""

from dataclasses import asdict
from pathlib import Path

import pytest

import run
from src.catalog import CatalogError
from src.catalog.document import STARTER_FILENAME, document_catalog, starter_document
from src.catalog.legacy import LegacyConfig, legacy_document, legacy_sections, read_legacy
from src.catalog.store import CatalogStore, read_snapshot
from src.config_loader import LEGACY_KEY, app_dir, load_config
from src.decision.filters.triple_screen import TripleScreenParams
from src.strategies.contracts import Assignment
from tests.unit.catalog.support import STARTER

TIMEFRAMES = ("1m", "5m", "15m", "30m", "1h", "4h", "1d", "1w", "1M")
PROM = Path(__file__).parent / "fixtures" / "robot-v9-prom-format.toml"
ALL_SECTIONS = ["[strategies.share.*]", "[strategies.future.*]", "[strategies.filter.*]",
                "[trade_management.profiles.*]"]


@pytest.fixture(autouse=True)
def _own_catalog(monkeypatch):
    """``_prepare_catalog`` ставит снимок процесса — вернуть прежний после теста."""
    monkeypatch.setattr(run, "_CATALOG", None)


def _document(tmp_path, text: str):
    path = tmp_path / "robot.toml"
    path.write_text(text, encoding="utf-8")
    return legacy_document(path, starter=starter_document(), default_timeframe="1h", timeframes=TIMEFRAMES)


def _catalog(tmp_path, text: str):
    return document_catalog(_document(tmp_path, text), timeframes=TIMEFRAMES, where="robot.toml")


def _instrument(catalog, kind, key):
    return next(item for item in catalog.instruments if (item.instrument_type, item.key) == (kind, key))


# --- формат ПРОМ 9.0.0 ------------------------------------------------------------
def test_prom_format_migrates_exactly_what_it_traded():
    """Структура robot.toml ПРОМ 9.0.0: 23 инструмента, 85 привязок, профили и triple_screen из файла."""
    catalog = document_catalog(legacy_document(PROM, starter=starter_document(), default_timeframe="1h",
                                               timeframes=TIMEFRAMES), timeframes=TIMEFRAMES, where="robot.toml")
    assert (len(catalog.instruments), len(catalog.bindings()), len(catalog.profiles)) == (23, 85, 7)
    ids = {binding.id for binding in catalog.bindings()}
    # Новых привязок стартового набора на ПРОМ нет (решение владелицы 3): секции robot.toml заменяют вшитые.
    assert not ids & {"future-si-macd", "future-si-harmonic", "future-si-flat"}
    assert ids < {binding.id for binding in STARTER.bindings()}
    assert catalog.binding("future-ng-flat").clusters == "off"          # в стартовом наборе — shadow
    assert STARTER.binding("future-ng-flat").clusters == "shadow"
    raw = read_legacy(PROM)
    assert legacy_sections(raw) == ALL_SECTIONS
    assert catalog.management_profiles()["levels_rr"]["target_R"] == raw["trade_management"]["profiles"][
        "levels_rr"]["target_R"]
    assert catalog.triple_screens()["triple_screen"] == TripleScreenParams.from_config(
        raw["strategies"]["filter"]["triple_screen"])


def test_prom_format_loads_with_legacy_sections_recorded():
    """Конфигурация ПРОМ загружается новой версией: старые секции не проверяются, их имена запомнены."""
    config = load_config({}, bundled_file=app_dir() / "default.toml", config_file=PROM)
    path, sections = config[LEGACY_KEY]
    assert Path(path) == PROM and list(sections) == ALL_SECTIONS
    assert "share_strategies" not in config and "trade_management_profiles" not in config
    assert config["timeframe"] == "1h"


def test_first_start_on_prom_format(tmp_path, caplog):
    """Пустой справочник + старые секции → перенос один раз; повторный старт — «игнорируются»."""
    path = tmp_path / "core.sqlite3"
    legacy = LegacyConfig(PROM, tuple(ALL_SECTIONS))
    info = run._prepare_catalog(path, legacy=legacy)
    assert info["legacy_config"]["migrated"] is True
    assert info["legacy_config"]["sections"] == ALL_SECTIONS
    assert "перенесены в справочник" in info["legacy_config"]["message"]
    store = CatalogStore(path)
    assert store.state().import_source == PROM.name and store.state().revision == 1   # у ПРОМ — robot.toml
    snapshot = read_snapshot(path)
    assert (len(snapshot.instruments), len(snapshot.bindings())) == (23, 85)
    again = run._prepare_catalog(path, legacy=legacy)
    assert again["legacy_config"]["migrated"] is False and "игнорируются" in again["legacy_config"]["message"]
    assert store.state().revision == 1 and len(store.changes(limit=1000)) == 1 + 23 + 85 + 7


def test_first_start_without_legacy_takes_starter(tmp_path):
    path = tmp_path / "core.sqlite3"
    info = run._prepare_catalog(path, legacy=None)
    assert info == {"revision": 1, "edited": False, "legacy_config": None}
    assert CatalogStore(path).state().import_source == STARTER_FILENAME
    assert read_snapshot(path) == STARTER.__class__(STARTER.instruments, 1, STARTER.profiles)


def test_catalog_exists_legacy_sections_ignored(tmp_path):
    """Справочник есть — секции robot.toml не читаются (даже с ошибкой) и не роняют старт."""
    path = tmp_path / "core.sqlite3"
    run._prepare_catalog(path, legacy=None)
    broken = tmp_path / "robot.toml"
    broken.write_text('[strategies.share.SBER]\nbogus = 1\n', encoding="utf-8")
    info = run._prepare_catalog(path, legacy=LegacyConfig(broken, ("[strategies.share.*]",)))
    assert info["revision"] == 1
    assert info["legacy_config"] == {"sections": ["[strategies.share.*]"], "migrated": False,
                                     "message": info["legacy_config"]["message"]}
    assert CatalogStore(path).state().import_source == STARTER_FILENAME


def test_migration_error_stops_start(tmp_path):
    broken = tmp_path / "robot.toml"
    broken.write_text('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "flat_triangle", '
                      'management = "ghost" }]\n', encoding="utf-8")
    path = tmp_path / "core.sqlite3"
    with pytest.raises(CatalogError, match="не перенесены в справочник.*неизвестный management 'ghost'.*удалите"):
        run._prepare_catalog(path, legacy=LegacyConfig(broken, ("[strategies.share.*]",)))
    assert CatalogStore(path).state() is None


# --- правила 9.0.0 ------------------------------------------------------------------
def test_share_table_replaces_starter_shares_and_cascade(tmp_path):
    catalog = _catalog(tmp_path, '''
[strategies.share.SBER]
timeframe = "4h"
strategies = [
    { id = "a", name = "macd_rsi_stoch", management = "levels_rr", tf = "15m" },
    { id = "b", name = "macd_rsi_stoch", management = "levels_rr" },
]
[strategies.share.GAZP]
strategies = [{ id = "c", name = "macd_rsi_stoch", management = "levels_rr", filter = "raw", priority = 2, clusters = "shadow" }]
''')
    assert catalog.share == {
        "SBER": [Assignment("a", "macd_rsi_stoch", "levels_rr", timeframe="15m"),
                 Assignment("b", "macd_rsi_stoch", "levels_rr", timeframe="4h")],
        "GAZP": [Assignment("c", "macd_rsi_stoch", "levels_rr", "raw", 2, timeframe="1h", clusters="shadow")]}
    assert _instrument(catalog, "share", "SBER").timeframe == "4h"
    # Фьючерсов в файле нет — они из стартового набора.
    assert catalog.future == STARTER.future


def test_profile_merges_by_keys_and_atr_pair(tmp_path):
    catalog = _catalog(tmp_path, '''
[trade_management.profiles.levels_rr]
target_R = [1.0, 3.0]
[trade_management.profiles.atr_trend]
tp1_R = 1.2
tp1_share = 0.5
''')
    profiles = catalog.management_profiles()
    assert profiles["levels_rr"] == {**STARTER.management_profiles()["levels_rr"], "target_R": [1.0, 3.0]}
    assert profiles["atr_trend"]["target_R"] == [1.2] and profiles["atr_trend"]["shares"] == [0.5]
    assert catalog.bindings() == STARTER.bindings()


def test_triple_screen_section_replaces_parameters(tmp_path):
    catalog = _catalog(tmp_path, "[strategies.filter.triple_screen]\nmultiplier = 4\n")
    assert catalog.triple_screens()["triple_screen"] == TripleScreenParams(multiplier=4)
    assert asdict(TripleScreenParams(multiplier=4))["macd_fast"] == 12


@pytest.mark.parametrize("text, message", [
    ('[strategies.share.SBER]\nstrategies = [{ id = "same", name = "macd_rsi_stoch", management = "levels_rr" }]\n'
     '[strategies.future.NG]\nstrategies = [{ id = "same", name = "macd_rsi_stoch", management = "levels_rr" }]\n',
     "id привязки должен быть глобально уникальным"),
    ('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "macd_rsi_stoch", management = "levels_rr", '
     'tf = "2h" }]\n', r"недопустимый таймфрейм '2h' \(tf привязки 'macd_rsi_stoch' для 'SBER'\)"),
    ('[strategies.share.SBER]\ntimeframe = "2h"\nstrategies = []\n',
     r"недопустимый таймфрейм '2h' \(timeframe тикера 'SBER'\)"),
    ('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "macd_rsi_stoch", management = "levels_rr", '
     'bogus = 1 }]\n', r"незнакомые ключи \['bogus'\]"),
    ('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "macd_rsi_stoch" }]\n',
     "требует непустой строковый ключ 'management'"),
    ('[strategies.share]\nSBER = ["macd_rsi_stoch"]\n', "плоский список более не поддерживается"),
    ('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "macd_rsi_stoch", management = "pattern_targets" }]\n',
     "pattern_targets несовместим со стратегией 'macd_rsi_stoch'"),
    ('[strategies.share.SBER]\nstrategies = [{ id = "a", name = "macd_rsi_stoch", management = "levels_rr", '
     'tf = "1d", filter = "triple_screen" }]\n', "привязка 'SBER'.*triple_screen"),
    ('[trade_management.profiles.levels_rr]\ntarget_R = [2.0, 1.0]\n', "target_R должен возрастать"),
    ('[trade_management.profiles.fancy]\ntype = "levels_rr"\n', "неизвестный профиль управления 'fancy'"),
    ('[trade_management.profiles.atr_trend]\ntp1_R = 1.0\ntarget_R = [1.0]\n', "конфликт target_R/shares"),
    ('[strategies.filter.other]\nx = 1\n', r"\[strategies.filter\] незнакомые секции \['other'\]"),
    ('[strategies.filter.triple_screen]\nmultiplier = "5"\n', "должны быть целыми числами"),
])
def test_old_error_texts(tmp_path, text, message):
    with pytest.raises(CatalogError, match=message):
        _catalog(tmp_path, text)


def test_harmonic_with_pattern_targets_is_fine(tmp_path):
    catalog = _catalog(tmp_path, '[strategies.share.SBER]\nstrategies = [{ id = "a", name = "harmonic_abcd", '
                                 'management = "pattern_targets" }]\n')
    assert catalog.binding("a").management == "pattern_targets"


def test_legacy_sections_names():
    assert legacy_sections({"robot": {}}) == []
    assert legacy_sections({"strategies": {"share": {}, "filter": {}}, "trade_management": {"profiles": {}}}) == [
        "[strategies.share.*]", "[strategies.filter.*]", "[trade_management.profiles.*]"]
    assert legacy_sections({"strategies": {"weird": 1}}) == ["[strategies.weird]"]
