Поведение робота не меняется. Существующие тесты меняют подмену глобалов на передачу снимка, проверки не меняются.

## 1. Пакет `src/catalog/`

- [x] 1.1 `src/catalog/model.py`: `CatalogInstrument`, `BindingCatalog` (ревизия, инструменты, привязки) и запросы: `share`/`future` (копии), `bindings`, `binding`, `index`, `cards`, `assignments_for`, `timeframes_for`, `pairs`, `active_timeframes`, `clusters_enabled`, `cluster_mode`; `from_mappings` для тестов и сборки.
- [x] 1.2 `src/catalog/source.py`: порт `CatalogSource` и `TomlCatalogSource` (раскрытие таблиц, каскад ТФ, ревизия `TOML_REVISION = 0`).
- [x] 1.3 `src/catalog/validation.py`: `CatalogError`; форма таблиц и записей, уникальность `id`, `management` и `pattern_targets`, ТФ, иерархия `triple_screen` — тексты дословно из `config_loader`/`config`.

## 2. Слой конфигурации

- [x] 2.1 `config_loader`: проверки привязок — через `src.catalog.validation`, `CatalogError` → `ConfigError` с тем же текстом; `validate_triple_screen_hierarchy` — обёртка.
- [x] 2.2 `src/config.py`: `CATALOG_SOURCE` и `BINDING_CATALOG` вместо `SHARE_STRATEGIES`, `FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES`; fail-fast при импорте прежний.

## 3. Потребители получают снимок

- [x] 3.1 `assignments_for` (`trading_bot`), `instrument_assignments` (`preflight`) — одна реализация `src.catalog.model.instrument_assignments`. `assignment_index` (`broker_contour/control.py`) удалён — индекс даёт `BindingCatalog.index()`; `binding_catalog` (`broker_contour/bindings.py`) — обёртка над `binding_cards`.
- [x] 3.2 `src/assembly/services.py`, `feed.py`, `history.py`, `core.py` (`LiveCore`), `contracts.py`: ТФ, кластеры, пары паттернов — из переданного снимка.
- [x] 3.3 `src/assembly/contour.py`: `ContourSettings.catalog`, `build_demand`, `_build_runtime`, `family_warmup(catalog)`, связки отчёта истории.
- [x] 3.4 `src/broker_contour/process.py`: `BrokerContourSettings.catalog` → индекс `BrokerControl`; изменяемые словари стратегий остаются.
- [x] 3.5 `run.py`: снимок из `src.config` в одной функции `_catalog()`, передача в ядро, службы, контуры, управление и API.
- [x] 3.6 Проверка: `src/` (кроме слоя конфигурации) не импортирует `SHARE_STRATEGIES`, `FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES`, `BINDING_CATALOG` — тест по AST.

## 4. Тесты и сборка

- [x] 4.1 `tests/unit/catalog/`: снимок и запросы (в том числе равенство прежним правилам на дефолтах), источник TOML, проверки и тексты ошибок.
- [x] 4.2 Существующие тесты — на передачу снимка; полный `pytest` и `ruff check src tests run.py` зелёные.
  Сделано 26.11.2026: 4546 passed (до change — 4530, плюс 16 тестов `tests/unit/catalog/`), `ruff` чистый. В диффе тестов ожидаемые значения в `assert` не менялись — только сборка объектов (снимок вместо подмены глобалов, `catalog=` в конструкторах и подделках).
  Сверка вне тестов: снимок на вшитых дефолтах и на `robot.toml` основной копии совпадает с прежними `SHARE_STRATEGIES`/`FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES` и режимом кластеров (23 инструмента, 88 привязок, порядок тот же); тексты `ConfigError` на 11 испорченных конфигах (повтор `id`, неизвестный `management`, `pattern_targets`, ТФ записи и таблицы, лишний ключ, плоский список, режим кластеров, `triple_screen`, нет `id`) — те же, что до change.
- [x] 4.3 `run.spec`: пакет `src.catalog` в сборке (если пакеты перечисляются явно).
  Правка не нужна: `run.spec` перечисляет явно только `src.finam.proto` и `src.broker_contour.finam`; `src.catalog` импортируется из `src.config` статически и попадает в сборку анализом импортов.

## 5. Регресс историей

- [x] 5.1 Один и тот же прогон истории на коммите до change и после: `report.json` одинаковый (сделки, связки, итог) без учёта времени запуска и путей.
  Сделано 26.11.2026 по просьбе владелицы — не через тестового робота, а двумя отдельными процессами прогона `run.py --contour history` на копиях кода 4e95d97 (до) и 3c15a64 (после). У каждой копии своя папка `data`, нет `.env`, `robot.toml` основной копии; эмулятор истории — 8100. Ни 8101, ни 8102 и ни одна рабочая база не затронуты.
  Прогон: BR (автоматическая цепочка, переход BR-6.26 → BR-7.26), 20.05–10.06.2026, пауза 0. Обе версии завершились с кодом 0.
  - `report.json` (22 ключа) и `report.txt` — идентичны без учёта путей: 16 сделок, 38 исполнений, итог +5088,92 ₽, те же 4 связки BR.
  - `trade_event.csv` (136 строк) и `trade_summary.csv` (16) — идентичны.
  - `trades.sqlite3`: 22 таблицы, 5362 строки; расходятся только случайные идентификаторы (`uuid4().hex` у 5 из 75 заявок и связанных с ними исполнений и событий, `calculation_id`/`event_id` расчётов) и время записи; цены, объёмы, бары, входы и расчёты совпадают.
  Попытки с SBER (нет свечей 4h на начало периода) и NG (в эмуляторе нет карточки NG-5.26) обе версии отклонили одинаково на предпроверке.
