"""Источник справочника привязок (refactor-binding-catalog, design.md решение 2).

``CatalogSource.load()`` строит снимок. Здесь — источник из уже загруженной конфигурации
``robot.toml`` (первый импорт и сверка); источник торговли из ``core.sqlite3`` с тем же
контрактом — ``src.catalog.store.StoredCatalogSource`` (add-binding-catalog-store).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from src.catalog.model import FUTURE, SHARE, BindingCatalog, CatalogProfile
from src.catalog.validation import expand_tables, validate_global_ids, validate_triple_screen_hierarchy

# Ревизия справочника из конфигурации: ревизий у TOML нет (появятся в К2).
TOML_REVISION = 0


class CatalogSource(Protocol):
    def load(self) -> BindingCatalog: ...


class TomlCatalogSource:
    """Снимок из таблиц ``[strategies.share.*]`` и ``[strategies.future.*]`` загруженной конфигурации.

    Конфигурация уже проверена по форме (``config_loader``); здесь — раскрытие записей
    с каскадом ТФ, уникальность ``id`` и иерархия ``triple_screen``. Ошибка — ``CatalogError``.
    """

    def __init__(self, config: Mapping[str, Any], *, default_timeframe: str, timeframes: Sequence[str],
                 triple_screen_multiplier: int, path: Path | str,
                 profiles: Sequence[CatalogProfile] | None = None) -> None:
        self._config = config
        self._profiles = None if profiles is None else tuple(profiles)
        self._default_timeframe = default_timeframe
        self._timeframes = tuple(timeframes)
        self._multiplier = triple_screen_multiplier
        self._path = path

    def load(self) -> BindingCatalog:
        tables = {kind: self._config.get(f"{kind}_strategies") or {} for kind in (SHARE, FUTURE)}
        share = expand_tables(tables[SHARE], self._default_timeframe, self._timeframes)
        # Фьючерсы: ключ — код базового актива; запись действует на любой контракт семейства.
        future = expand_tables(tables[FUTURE], self._default_timeframe, self._timeframes)
        validate_global_ids(share, future)
        validate_triple_screen_hierarchy({**share, **future}, self._multiplier, self._timeframes, self._path)
        defaults = {(kind, key): table.get("timeframe") for kind in (SHARE, FUTURE)
                    for key, table in tables[kind].items()}
        return BindingCatalog.from_mappings(share, future, revision=TOML_REVISION, timeframes=defaults,
                                            profiles=self._profiles)
