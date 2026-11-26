"""Справочник инструментов и привязок (refactor-binding-catalog, этап К0).

Снимок ``BindingCatalog`` — неизменяемый: инструменты, их привязки ``Assignment``
и запросы к ним. Снимок строит источник ``CatalogSource``: сейчас из ``robot.toml``,
с К1 — из ``core.sqlite3``. Проверки привязок — ``src.catalog.validation``.
Потребители получают снимок при создании, точка сборки — ``run.py``.
"""

from src.catalog.model import BindingCatalog, CatalogInstrument, instrument_assignments
from src.catalog.source import TOML_REVISION, CatalogSource, TomlCatalogSource
from src.catalog.validation import CatalogError

__all__ = [
    "BindingCatalog",
    "CatalogError",
    "CatalogInstrument",
    "CatalogSource",
    "TOML_REVISION",
    "TomlCatalogSource",
    "instrument_assignments",
]
