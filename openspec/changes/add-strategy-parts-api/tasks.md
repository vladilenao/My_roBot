Ветка `claude/p3-strategy-parts-c275fc` от локальной `feature/integration` (`9fe7b11`: Ф4 + К0–К5 + П1, API 2.22.0), без upstream. Push и PR — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`.

## 1. Описания частей

- [x] 1.1 `src/part_about.py` (модуль без зависимостей — его берёт и `src/clusters/settings.py`): `StrategyAbout`, `PartAbout`, `STYLES` (характеры с подписями), `STRATEGY_CAPABILITIES`, `check_about`; `Strategy.ABOUT` в протоколе `src/strategies/contracts.py`; `src/strategies/registry.py`: проверка `ABOUT` в `register()`, `strategy_about`, `strategy_capabilities`, `strategy_window`, `default_config`.
- [x] 1.2 `ABOUT` четырёх стратегий — тексты из `design.md`, решение 4 (согласованы владелицей 08.12).
- [x] 1.3 `src/decision/filters`: `ABOUT` трёх фильтров, `FILTER_TYPES`, `filter_refusal`; проверка описаний при загрузке.
- [x] 1.4 `src/trade_management/profiles`: `ABOUT` четырёх профилей; реестр из классов (`required_strategy_capabilities` — из `REQUIRED_STRATEGY_CAPABILITIES`), `exit_refusal`; `validate_strategy_compatibility` — через него.
- [x] 1.5 `src/clusters/settings.py`: `CLUSTER_MODES_ABOUT` и проверка покрытия `MODES`.

## 2. Справочник и API

- [x] 2.1 `src/catalog/validation.py`: `_check_binding_fields` и `validate_triple_screen_hierarchy` — через `exit_refusal` / `filter_refusal`, `PATTERN_STRATEGIES` удалён; `FILTER_TYPES` / `MANAGEMENT_TYPES` сверены с реестрами.
- [x] 2.2 `src/catalog/parts.py`: сборка `parts` и `options` (варианты, причины, дубли); выбранные шаги — в `choice` (в ответе `clusters` и `management` — списки вариантов).
- [x] 2.3 `src/bot/catalog_view.py`: маршруты `parts`, `parts/options`, `_links.parts` у сводки; `src/bot/control_views.py` — адреса.
- [x] 2.4 `docs/api/openapi.yaml` `2.23.0`: `getCatalogParts`, `getCatalogPartOptions`, схемы `CatalogParts`, `CatalogPartOptions` и элементов; `_links.parts`; `docs/api/README.md`.

## 3. Тесты

- [x] 3.1 `tests/unit/strategies/test_strategy_about.py`: `register()` отказывает без `ABOUT`, с пустыми полями, неизвестным характером и возможностью; у всех стратегий полное описание, окна 6/5/1/нет.
- [x] 3.2 `tests/unit/catalog/test_strategy_parts.py`: описания фильтров, профилей выхода, режимов кластеров; `filter_refusal` (1h, 4h, 1d при множителе 5; множитель 4); `exit_refusal` (все пары стратегия × выход); реестр профилей из классов.
- [x] 3.3 Справочник: отказ `add-binding` и `copy` для `pattern_targets` у `flat_triangle` и `triple_screen` на `1d` — текст причины совпадает с `options`; обновлены тексты в `test_store.py`, `test_legacy.py`, `test_legacy_rules.py`, `test_edit_store.py`, `test_profiles.py`, `test_catalog_commands.py`; тестовым стратегиям (`test_registry.py`, `tests/integration/test_historical_run.py`) — `ABOUT`.
- [x] 3.4 `tests/unit/bot/test_strategy_parts_api.py` — API: схемы OpenAPI, `parts` (порядок, индикаторы, выходы), `options` (доступность, дубли, `400` на неизвестное, `503` до импорта), `_links.parts`, версия `2.23.0`.
- [x] 3.5 Полный `pytest` и `ruff check src tests run.py` зелёные (4940 passed, 08.12).

## 4. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать; полный робот на копиях баз не запускать. Запросы — скриптом с ключом управления из `.env` (ключ в вывод не печатать).

- [ ] 4.1 Перезапустить 8102 на ветке П3; `GET /openapi.yaml` — `2.23.0`, `GET /api/v1/catalog` — `_links.parts`.
- [ ] 4.2 `GET /api/v1/catalog/parts`: четыре стратегии с согласованными названиями, характером, фразами, индикаторами и окнами; у `flat_triangle`, `ma_cloud_rsi_macd`, `macd_rsi_stoch` выход «Цели фигуры» недоступен с причиной, у `harmonic_abcd` доступны все; три фильтра, три режима кластеров, четыре выхода с описаниями.
- [ ] 4.3 `GET …/parts/options?strategy=flat_triangle&timeframe=1d`: `pattern_targets` и `triple_screen` недоступны с причинами; остальные профили доступны.
- [ ] 4.4 `POST /api/v1/catalog/bindings` с `flat_triangle` + `pattern_targets` (черновик на BR) — `422 CATALOG_INVALID`, `detail` с той же причиной, что в 4.3; ревизия справочника не изменилась. То же для `copy` торгующей привязки с `management = pattern_targets`.
- [ ] 4.5 `options` с полным составом существующей привязки BR — она в `duplicates`; с другим профилем выхода — пусто.
- [ ] 4.6 Значения `.env` в логах 8102 за день проверки не найдены (счёт совпадений скриптом).
