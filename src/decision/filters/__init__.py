"""Реестр профилей фильтрации: имя профиля → экземпляр фильтра.

Новый профиль = новый класс + запись в ``PROFILES``; главный цикл робота
не меняется (фабричный выбор по имени инкапсулирован в ``SignalFilter``).
Данные-зависимые профили (``triple_screen``) регистрируются реальным
экземпляром при сборке контура; до этого запись остаётся ``None`` и профиль
недоступен.

Фильтры справочника (add-binding-catalog-profiles): ``install`` пересобирает реестр
на месте по фильтрам снимка — имя → экземпляр своего типа с параметрами профиля.
"""

from __future__ import annotations

from typing import Callable, Mapping

from src.decision.filters.base import ProfileFilter
from src.decision.filters.basic_levels import BasicLevelsFilter
from src.decision.filters.null import NullFilter

PROFILES: dict[str, ProfileFilter | None] = {
    "raw": NullFilter(),
    "basic_levels": BasicLevelsFilter(),
    "triple_screen": None,
}
# Фабрика ``triple_screen`` по параметрам: поставщик кадров старших ТФ даёт сборка контура.
_TRIPLE_SCREEN: dict[str, Callable] = {}


def profile_names() -> list[str]:
    """Отсортированный список доступных имён профилей фильтрации."""
    return sorted(PROFILES)


def install(filters: Mapping[str, tuple[str, Mapping]], *, triple_screen: Callable | None = None) -> None:
    """Реестр по фильтрам справочника: ``имя → (тип, параметры)``; словарь ``PROFILES`` меняется на месте —
    фасад ``SignalFilter`` держит тот же объект. ``triple_screen(params)`` — экземпляр фильтра Элдера;
    запоминается для следующих ревизий. Без фабрики фильтр ``triple_screen`` недоступен (``None``)."""
    from src.decision.filters.triple_screen import TripleScreenParams

    if triple_screen is not None:
        _TRIPLE_SCREEN["factory"] = triple_screen
    factory = _TRIPLE_SCREEN.get("factory")
    built: dict[str, ProfileFilter | None] = {}
    for name, (kind, parameters) in filters.items():
        if kind == "raw":
            built[name] = NullFilter()
        elif kind == "basic_levels":
            built[name] = BasicLevelsFilter()
        elif kind == "triple_screen":
            built[name] = None if factory is None else factory(TripleScreenParams.from_config(dict(parameters)))
    PROFILES.clear()
    PROFILES.update(built)
