"""Снимок справочника с подменёнными профилями управления (add-binding-catalog-profiles): тесты сборки контура
задают параметры профиля снимком, а не глобалом конфигурации."""

from __future__ import annotations

from src.catalog import BindingCatalog
from src.catalog.model import MANAGEMENT, CatalogProfile


def with_management(profiles: dict, *, base: BindingCatalog | None = None) -> tuple[CatalogProfile, ...]:
    """Профили снимка: профили конфигурации, у которых профили управления ``profiles`` (имя = тип) заменены."""
    base = base or BindingCatalog()
    kept = tuple(item for item in base.profile_list() if not (item.kind == MANAGEMENT and item.name in profiles))
    return (*kept, *(CatalogProfile(MANAGEMENT, name, str(values.get("type", name)),
                                    {**values, "type": str(values.get("type", name))})
                     for name, values in profiles.items()))
