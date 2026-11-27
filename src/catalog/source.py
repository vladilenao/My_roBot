"""Источник справочника привязок (refactor-binding-catalog, design.md решение 2).

``CatalogSource.load()`` строит снимок. Источник торговли — ``src.catalog.store.StoredCatalogSource`` из
``core.sqlite3``. Источника из конфигурации нет (add-binding-catalog-export): первый старт импортирует
стартовый набор или старые секции ``robot.toml`` (``src.catalog.document``, ``src.catalog.legacy``).
"""

from __future__ import annotations

from typing import Protocol

from src.catalog.model import BindingCatalog


class CatalogSource(Protocol):
    def load(self) -> BindingCatalog: ...
