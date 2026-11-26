## Why

Владелица решила 26.11.2026 перенести инструменты и привязки из `robot.toml` (`[strategies.share.*]`, `[strategies.future.*]`: 23 инструмента, 88 привязок) в справочник в `core.sqlite3`, который правится через API и UI. План — шесть этапов К0–К5 (design.md). Это К0.

Сейчас привязки — глобальные словари `SHARE_STRATEGIES` и `FUTURE_STRATEGIES`, которые `src/config.py` строит при импорте. Из них же — глобальные `CLUSTERS_ENABLED` и `ACTIVE_TIMEFRAMES`. Их напрямую читают ядро, службы контура, торговый контур, контур на брокере и `run.py`; поиск привязок инструмента повторён в трёх местах. Проверки привязок разбросаны по `config_loader.py` и `config.py`. Подменить источник на базу (К1) и перечитывать справочник на ходу (К2) при таком устройстве нельзя.

## What Changes

- **Справочник привязок — объект.** Пакет `src/catalog/`:
  - неизменяемый снимок `BindingCatalog`: инструменты (тикер акции или код семейства фьючерса, тип, ТФ по умолчанию) и их привязки `Assignment`, номер ревизии (в К0 — константа `0`, «из конфигурации»);
  - запросы, которые сейчас размазаны по коду: привязки инструмента, индекс по `id`, карточки привязок, активные ТФ, включены ли кластеры и общий режим кластеров, пары «инструмент × ТФ привязки»;
  - порт-источник `CatalogSource.load()` и его реализация `TomlCatalogSource` поверх загруженного `robot.toml`.
- **Проверки привязок — в одном модуле** `src/catalog/validation.py`: форма таблиц и записей, глобальная уникальность `id`, `management` из известных профилей, `pattern_targets` только с `harmonic_abcd`, таймфреймы, иерархия `triple_screen`. `config_loader` вызывает его; тексты `ConfigError` с файлом и ключом прежние. Тот же модуль позже проверит правку через API (К2).
- **Снимок передаётся конструкторами.** `LiveCore`, `FeedMarketServices`, `HistoricalMarketServices`, `ContourSettings`, `BrokerContourSettings` и функции сборки получают `BindingCatalog`; точка сборки — `run.py`. `src.config` даёт `BINDING_CATALOG` вместо `SHARE_STRATEGIES`, `FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES`; другие модули эти глобалы не читают. Изменяемые словари стратегий `BrokerControl` остаются: в К2 в них придёт перечитанный справочник.
- **Поведение робота не меняется**: те же привязки, тот же порядок, те же ТФ, кластеры, пары и тексты ошибок конфигурации.

## Capabilities

### New Capabilities

- `binding-catalog`: справочник инструментов и привязок — снимок, запросы, источник, проверки, передача потребителям.

### Modified Capabilities

- `configuration`: привязки из `[strategies.*]` доступны снимком справочника `BINDING_CATALOG`, а не словарями `SHARE_STRATEGIES`/`FUTURE_STRATEGIES`.

## Impact

- **Код.**
  - новый пакет `src/catalog/` (`model.py`, `source.py`, `validation.py`);
  - `src/config.py`, `src/config_loader.py` — сборка снимка и вызов проверок;
  - `src/assembly/{core,contour,contracts,feed,history,services}.py`, `src/broker_contour/{process,control}.py`, `src/bot/trading_bot.py`, `src/history/preflight.py`, `run.py` — получают снимок вместо глобалов;
  - `run.spec` — новый пакет.
- **Тесты:** новые `tests/unit/catalog/`; существующие меняют подмену глобалов на передачу снимка, проверки не меняются.
- **API, настройки, `robot.toml`, схема баз:** не меняются.
- **Регресс:** полный `pytest`; прогон истории до и после с одинаковым отчётом — у владелицы на тестовом роботе (порт 8102).
- **Ветка:** `claude/refactor-binding-catalog-eca8de` от `feature/finam-orders` (ещё не влита в `release/release-12`); push и PR делает владелица.
