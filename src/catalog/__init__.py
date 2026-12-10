"""Справочник инструментов и привязок (refactor-binding-catalog, этапы К0–К5).

Снимок ``BindingCatalog`` — неизменяемый: инструменты, их привязки ``Assignment``, активные профили и запросы
к ним. Источник торговли — справочник в ``core.sqlite3`` (``StoredCatalogSource``). Первый старт импортирует
стартовый набор ``default-catalog.json`` или старые секции ``robot.toml`` (``src.catalog.document``,
``src.catalog.legacy``); перенос между роботами — выгрузка и загрузка файла (``src.catalog.load``). Проверки —
``src.catalog.validation``. Потребители получают снимок при создании, точка сборки — ``run.py``.
"""

from src.catalog.model import BindingCatalog, CatalogInstrument, instrument_assignments
from src.catalog.source import CatalogSource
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
    "instrument_assignments",
]
