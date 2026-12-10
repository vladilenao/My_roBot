"""Стартовый набор справочника и снимок с подменёнными профилями управления (add-binding-catalog-profiles,
add-binding-catalog-export): тесты берут привязки и профили стартового набора ``default-catalog.json``, а не
глобалы конфигурации — их больше нет."""

from __future__ import annotations

from src.catalog import BindingCatalog
from src.catalog.document import starter_catalog
from src.catalog.model import MANAGEMENT, CatalogProfile

# Стартовый набор: 23 инструмента, 88 привязок, 4 профиля управления и 3 фильтра (прежние вшитые дефолты).
STARTER: BindingCatalog = starter_catalog()
MANAGEMENT_PROFILES: dict = STARTER.management_profiles()
TRIPLE_SCREEN = STARTER.triple_screens()["triple_screen"]


def with_management(profiles: dict, *, base: BindingCatalog | None = None) -> tuple[CatalogProfile, ...]:
    """Профили снимка: профили стартового набора, у которых профили управления ``profiles`` (имя = тип) заменены."""
    base = base or STARTER
    kept = tuple(item for item in base.profile_list() if not (item.kind == MANAGEMENT and item.name in profiles))
    return (*kept, *(CatalogProfile(MANAGEMENT, name, str(values.get("type", name)),
                                    {**values, "type": str(values.get("type", name))})
                     for name, values in profiles.items()))
