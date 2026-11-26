"""Справочник из конфигурации и граница: глобалы привязок читает только слой конфигурации."""

import ast
from pathlib import Path

import src.config as config
from src.catalog import BindingCatalog, TomlCatalogSource
from src.catalog.validation import expand_tables

ROOT = Path(__file__).resolve().parents[3]
REMOVED = {"SHARE_STRATEGIES", "FUTURE_STRATEGIES", "CLUSTERS_ENABLED", "ACTIVE_TIMEFRAMES"}
CONFIG_LAYER = {ROOT / "src" / "config.py", ROOT / "src" / "config_loader.py"}


def test_config_builds_snapshot_from_toml_source():
    assert isinstance(config.CATALOG_SOURCE, TomlCatalogSource)
    assert isinstance(config.BINDING_CATALOG, BindingCatalog)
    assert config.BINDING_CATALOG == config.CATALOG_SOURCE.load()
    assert config.BINDING_CATALOG.revision == 0
    assert not REMOVED & set(vars(config))


def test_snapshot_answers_like_former_globals():
    """Запросы снимка дают то же, что прежние глобалы ``src.config`` на той же конфигурации."""
    raw = config._CONFIG
    share = expand_tables(raw["share_strategies"], config.TIMEFRAME, tuple(config.TIMEFRAMES))
    future = expand_tables(raw["future_strategies"], config.TIMEFRAME, tuple(config.TIMEFRAMES))
    catalog = config.BINDING_CATALOG
    assert catalog.share == share and catalog.future == future
    assert list(catalog.share) == list(share) and list(catalog.future) == list(future)
    items = [item for source in (share, future) for assignments in source.values() for item in assignments]
    assert catalog.clusters_enabled == any(item.clusters != "off" for item in items)
    assert catalog.active_timeframes == frozenset(item.timeframe for item in items)
    assert catalog.index() == {item.id: (kind, key, item) for kind, source in (("share", share), ("future", future))
                               for key, assignments in source.items() for item in assignments}


def _module_names(path: Path) -> set[str]:
    """Имена, которые модуль берёт из ``src.config`` (в том числе внутри функций) или как атрибут ``config.X``."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom) and node.module == "src.config":
            names |= {alias.name for alias in node.names}
        elif isinstance(node, ast.Attribute) and node.attr in REMOVED | {"BINDING_CATALOG"}:
            names.add(node.attr)
        elif isinstance(node, ast.Name) and node.id in REMOVED:
            names.add(node.id)
    return names


def test_only_config_layer_and_assembly_point_read_bindings():
    sources = [path for path in (ROOT / "src").rglob("*.py") if path not in CONFIG_LAYER]
    offenders = {str(path.relative_to(ROOT)): sorted(_module_names(path) & (REMOVED | {"BINDING_CATALOG"}))
                 for path in sources}
    assert {path: names for path, names in offenders.items() if names} == {}
    # Точка сборки берёт снимок, но не прежние словари.
    assert not _module_names(ROOT / "run.py") & REMOVED
