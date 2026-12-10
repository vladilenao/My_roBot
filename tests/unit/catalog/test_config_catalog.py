"""Конфигурация без привязок и профилей (add-binding-catalog-export): граница справочника."""

import ast
import tomllib
from pathlib import Path

import pytest

import src.config as config
from src.config_loader import ConfigError, LEGACY_KEY, app_dir, load_config

ROOT = Path(__file__).resolve().parents[3]
FORMER = {"SHARE_STRATEGIES", "FUTURE_STRATEGIES", "CLUSTERS_ENABLED", "ACTIVE_TIMEFRAMES"}
REMOVED = FORMER | {"BINDING_CATALOG", "CATALOG_SOURCE", "CATALOG_PROFILES", "TRADE_MANAGEMENT_PROFILES",
                    "TRIPLE_SCREEN_PARAMS"}


def test_config_has_no_catalog_globals():
    assert not REMOVED & set(vars(config))
    assert config.LEGACY_CONFIG is None or config.LEGACY_CONFIG.sections


def test_bundled_default_has_no_legacy_sections():
    data = tomllib.loads((ROOT / "default.toml").read_text(encoding="utf-8"))
    assert "strategies" not in data and "trade_management" not in data
    assert LEGACY_KEY not in load_config({}, bundled_file=app_dir() / "default.toml",
                                         config_file=app_dir() / "missing.toml")


def test_legacy_sections_do_not_fail_loading(tmp_path):
    path = tmp_path / "robot.toml"
    path.write_text('[robot]\ntimeframe = "15m"\n[strategies.share.SBER]\nbogus = 1\n'
                    '[trade_management.profiles.levels_rr]\ntarget_R = "x"\n', encoding="utf-8")
    loaded = load_config({}, bundled_file=app_dir() / "default.toml", config_file=path)
    assert loaded["timeframe"] == "15m"
    assert loaded[LEGACY_KEY] == (path, ("[strategies.share.*]", "[trade_management.profiles.*]"))


def test_unknown_section_still_fails(tmp_path):
    path = tmp_path / "robot.toml"
    path.write_text("[strategy]\nx = 1\n", encoding="utf-8")
    with pytest.raises(ConfigError, match=r"незнакомая секция \[strategy\]"):
        load_config({}, bundled_file=app_dir() / "default.toml", config_file=path)


def _module_names(path: Path) -> set[str]:
    """Имена, которые модуль берёт из ``src.config`` (в том числе внутри функций) или как атрибут ``config.X``."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module == "src.config":
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute) and node.attr in REMOVED and isinstance(node.value, ast.Name) \
                and node.value.id in ("config", "src"):
            names.add(node.attr)
        elif isinstance(node, ast.Name) and node.id in FORMER:
            names.add(node.id)
    return names


def test_no_module_reads_removed_globals():
    sources = [*(ROOT / "src").rglob("*.py"), ROOT / "run.py"]
    offenders = {str(path.relative_to(ROOT)): sorted(_module_names(path) & REMOVED) for path in sources}
    assert {path: names for path, names in offenders.items() if names} == {}
