Ветка `claude/add-binding-catalog-store-764670` от К0 (`9fef3c9`, основа `feature/finam-orders`), без upstream. Push и PR делает владелица. Каждый шаг — коммит на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`. Поведение торговли не меняется: существующие тесты не меняют ожидаемых значений.

## 1. Хранилище справочника

- [ ] 1.1 `src/catalog/store.py`: SQL таблиц `catalog_state`, `catalog_instruments`, `catalog_bindings`, `catalog_changes`; `CoreStateStore` создаёт их при открытии, `SCHEMA_VERSION = 2`, колонка `history_runs.catalog_json` — проверкой колонок.
- [ ] 1.2 `CatalogStore`: импорт снимка одной транзакцией (идемпотентно, журнал `import` + `create`), чтение состояния, инструментов, привязок, журнала; снимок активных привязок.
- [ ] 1.3 `StoredCatalogSource` с контрактом `CatalogSource` (запись или только чтение), `CatalogMissing`; `validate_catalog` в `validation.py` — проверка снимка из базы против профилей, ТФ, кластеров, `triple_screen`.
- [ ] 1.4 `compare_catalogs` — расхождение снимка конфигурации со справочником (инструменты и привязки, без учёта порядка).
- [ ] 1.5 `catalog_payload` / `catalog_from_payload` — снимок в JSON и обратно без потерь.

## 2. Процессы берут справочник из базы

- [ ] 2.1 `run.py`: снимок процесса `_CATALOG`/`_use_catalog`; робот — импорт после открытия `CoreStateStore`, загрузка из базы, предупреждение о расхождении, сводка справочника в `LiveCore` для `GET /api/v1/core`.
- [ ] 2.2 Контуры эмуляции и на брокере — справочник из `core.sqlite3` только на чтение; нет справочника — выход с кодом `2`.
- [ ] 2.3 Прогон истории: снимок справочника в `history_runs.catalog_json` при постановке, связки с `priority` и `clusters`; `launch.json` несёт снимок, процесс прогона торгует по нему; `HistoryRun.catalog_revision`.

## 3. API только для чтения

- [ ] 3.1 `ContourTrades.binding_trades` — открытые и ожидающие сделки по привязкам из журнала контура.
- [ ] 3.2 `src/bot/catalog_view.py` — сводка, инструменты, привязки с «где торгуется», журнал изменений; `_actions` пустые.
- [ ] 3.3 `export_api.py`: маршруты `/api/v1/catalog…`, `ETag` ревизии справочника, `problem+json`; `_links.catalog` в точке входа; `catalog` в `GET /api/v1/core`.
- [ ] 3.4 `docs/api/openapi.yaml` `2.16.0`: тег «Справочник», схемы, `Core.catalog`, `HistoryRun.catalog_revision`, связки с `priority`/`clusters`; `docs/api/README.md`.

## 4. Тесты

- [ ] 4.1 `tests/unit/catalog/`: миграция старой базы ядра (версия 1 → 2, данные целы), импорт (снимок из базы равен снимку конфигурации на вшитых дефолтах, все `active`, журнал), идемпотентность, откат при сбое, расхождение, проверка снимка из базы, JSON снимка.
- [ ] 4.2 API: список и карточки, фильтры, `404`/`400`, `ETag`, «где торгуется» по составу и журналам, журнал изменений, ответы по схемам OpenAPI.
- [ ] 4.3 История: снимок в `history_runs` и `launch.json`, процесс прогона берёт снимок из `launch.json`; `run.py` — справочник процессов.
- [ ] 4.4 Полный `pytest` и `ruff check src tests run.py` зелёные.

## 5. Регресс историей

- [ ] 5.1 Один и тот же прогон истории до change (`9fef3c9`) и после: `report.json`, `report.txt`, `trade_event.csv`, `trade_summary.csv` одинаковые без учёта времени и путей (отдельные копии кода и `data`, эмулятор 8100; 8101 и 8102 не трогать).

## 6. Ручные проверки (владелица)

- [ ] 6.1 Тестовый робот 8102 на ветке: первый старт импортирует справочник (строка в логе, `GET /api/v1/catalog` — 23 инструмента, 88 привязок `active`, ревизия `1`), повторный старт не импортирует.
- [ ] 6.2 Эмуляция и песочница стартуют и торгуют как до change; `GET /api/v1/catalog/bindings/{id}` показывает их в «где торгуется».
- [ ] 6.3 Правка `[strategies.*]` в `robot.toml` тестового робота → предупреждение в логе и `catalog.config_diverged = true` в `GET /api/v1/core`; торговля по справочнику.
