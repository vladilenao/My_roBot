"""Справочник инструментов и привязок (refactor-binding-catalog, этап К0).

Снимок ``BindingCatalog`` — неизменяемый: инструменты, их привязки ``Assignment``
и запросы к ним. Снимок строит источник ``CatalogSource``: торговля — из справочника в ``core.sqlite3``
(``StoredCatalogSource``, add-binding-catalog-store), ``robot.toml`` (``TomlCatalogSource``) —
только первый импорт и сверка. Проверки привязок — ``src.catalog.validation``.
Потребители получают снимок при создании, точка сборки — ``run.py``.
"""

from src.catalog.model import BindingCatalog, CatalogInstrument, instrument_assignments
from src.catalog.source import TOML_REVISION, CatalogSource, TomlCatalogSource
from src.catalog.store import CatalogMissing, CatalogStore, StoredCatalogSource
from src.catalog.validation import CatalogError

__all__ = [
    "BindingCatalog",
    "CatalogError",
    "CatalogMissing",
    "CatalogStore",
    "CatalogInstrument",
    "CatalogSource",
    "StoredCatalogSource",
    "TOML_REVISION",
    "TomlCatalogSource",
    "instrument_assignments",
]
