## Context

- Привязки сейчас живут в `robot.toml`: `[strategies.share.<ТИКЕР>]` и `[strategies.future.<СЕМЕЙСТВО>]` с массивом `strategies` (23 инструмента, 88 привязок). `src/config.py` при импорте раскрывает их в `SHARE_STRATEGIES` и `FUTURE_STRATEGIES` (`dict[str, list[Assignment]]`) и выводит `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES`.
- Привязка (`Assignment`, `src/strategies/contracts.py`): `id`, стратегия, профиль управления, профиль фильтра, приоритет, ТФ, режим кластеров.
- Состав контуров уже хранится по `id` привязок (`contour_members` в `core.sqlite3`); контур на брокере собирает свои словари стратегий из индекса `id → привязка` (`BrokerControl`).
- UI — отдельный репозиторий `~/PycharmProjects/UI`; робот — только API.

## Решение владелицы 26.11.2026 и план К0–К5

Инструменты и привязки переезжают из `robot.toml` в справочник в `core.sqlite3`, редактируемый через API и UI.

| Этап | Что | Поведение робота |
|---|---|---|
| **К0** (этот change) | Порт справочника: снимок `BindingCatalog`, источник `CatalogSource`, единые проверки; потребители получают снимок конструкторами. Источник — TOML. | не меняется |
| К1 | Справочник в `core.sqlite3` + импорт из `[strategies.*]` при первом старте; чтение через API; раздел UI только для чтения. Источник `CatalogSource` — база. | не меняется |
| К2 | Правка через API: ревизии, `_actions`, подхват контурами на границе тика (новая ревизия → новый снимок → `BrokerControl` и бот перечитывают). | правка на ходу |
| К3 | Эмуляция автоматически = все активные привязки; статусы привязки черновик / активна / архив; состав всех контуров — по привязкам. | состав эмуляции из справочника |
| К4 | Профили управления и параметры фильтров — в справочнике. | — |
| К5 | Экспорт/импорт JSON; удаление `[strategies.*]` из `robot.toml` и вшитых дефолтов. | конфиг без привязок |

Решения, на которые опираются следующие этапы:

- **Основа привязки неизменна:** инструмент, стратегия, ТФ. Сменить основу — завести новую привязку (новый `id`) и архивировать старую.
- **Настройки — ревизиями:** профиль управления, фильтр, кластеры, приоритет. У снимка — номер ревизии справочника.
- **Удаление — только архивом.** Привязку с историей сделок нельзя стереть: журналы и состав контуров ссылаются на `id`.
- **Правка привязки, торгующей в реальном счёте,** — новой ревизией с явным подтверждением и сообщением в Telegram.
- **Эмуляция = все активные привязки** (К3); в реальных контурах состав по-прежнему выбирается.

## Goals / Non-Goals

**Goals (К0):** шов, через который К1 подменит источник с TOML на базу, а К2 даст контурам перечитывать справочник на ходу; одна реализация запросов и проверок; ни один модуль, кроме слоя загрузки конфигурации, не читает глобальные словари привязок.

**Non-Goals (К0):** база, API, UI, ревизии, статусы, перечитывание на ходу, профили управления в справочнике. Формат `robot.toml` и тексты ошибок не меняются.

## Decisions

### 1. Снимок `BindingCatalog` — неизменяемый, с запросами

```
BindingCatalog(revision, instruments: tuple[CatalogInstrument, ...])
CatalogInstrument(key, instrument_type, timeframe, bindings: tuple[Assignment, ...])
    key — тикер акции («SBER») или код семейства фьючерса («NG», «Si»)
    timeframe — ТФ по умолчанию из таблицы инструмента (None — глобальный TIMEFRAME)
```

Запросы:

- `share`, `future` — словари `ключ → list[Assignment]` в прежней форме, каждый раз новые: снимок нельзя испортить снаружи, а старые функции (`assignments_for`, `active_pairs`, `selection_bindings`, `binding_catalog`, `warmup_requirements`) принимают их без изменений;
- `bindings()`, `binding(id)`, `index()` (`id → (вид, ключ, привязка)`, бывший `assignment_index`), `cards()` (карточки для API);
- `assignments_for(instrument)` — акция по тикеру, фьючерс по семейству (одна реализация вместо трёх: `trading_bot.assignments_for`, `preflight.instrument_assignments`, `contracts._pattern_pairs`);
- `timeframes_for(instrument)`, `pairs(instruments)` — ТФ и пары привязок инструмента;
- `active_timeframes`, `clusters_enabled`, `cluster_mode()`.

Порядок инструментов и привязок — порядок конфигурации (как у прежних словарей). Ревизия в К0 — `TOML_REVISION = 0`.

Альтернатива — оставить глобальные словари и обернуть их функциями — отвергнута: К2 требует, чтобы потребитель держал свой снимок и менял его на границе тика, а глобал этого не даёт.

### 2. Источник — порт `CatalogSource`

`CatalogSource.load() -> BindingCatalog`. В К0 одна реализация — `TomlCatalogSource(config, default_timeframe, timeframes, triple_screen_multiplier, path)` поверх уже загруженного и проверенного по форме `robot.toml`. В К1 появится источник из `core.sqlite3` с тем же контрактом.

`src.config` при импорте строит `CATALOG_SOURCE` и `BINDING_CATALOG = CATALOG_SOURCE.load()` — fail-fast на плохих привязках остаётся при импорте, как сейчас.

### 3. Проверки — один модуль `src/catalog/validation.py`

Перенесены без изменения текстов:

- форма таблицы инструмента и записи привязки (бывшие `_validate_strategies`, `_validate_strategy_entry`);
- уникальность `id`, `management` из известных профилей, `pattern_targets` только с `harmonic_abcd` (бывшая часть `_validate_combined_config`);
- раскрытие записей с каскадом ТФ и проверкой ТФ (бывшие `_to_assignments`, `_checked_timeframe`, `_validate_global_assignment_ids` из `config.py`);
- иерархия `triple_screen` (бывшая `validate_triple_screen_hierarchy`).

Модуль бросает `CatalogError(ValueError)` — он не знает `ConfigError` и не зависит от `config_loader` (иначе цикл импорта). `config_loader` и `config` переводят `CatalogError` в `ConfigError` с тем же текстом; `validate_triple_screen_hierarchy` остаётся в `config_loader` тонкой обёрткой. API К2 будет переводить `CatalogError` в ответ 422.

### 4. Передача снимка конструкторами, сборка — `run.py`

| Потребитель | Получает |
|---|---|
| `LiveCore(state_dir, client_provider, *, catalog)` | ТФ полос и планировщика, кластерный фильтр и отчёт, пары паттернов |
| `FeedMarketServices(..., catalog)`, `HistoricalMarketServices(..., catalog)` | ТФ планировщика, включены ли кластеры |
| `ContourSettings.catalog` | привязки бота (если контуру не переданы свои `strategies`), пары паттернов спроса, ТФ участков цепочки, прогрев семейства, связки отчёта истории |
| `BrokerContourSettings.catalog` | индекс `id → привязка` для `BrokerControl` |
| `_timeframes(catalog)`, `build_demand(..., catalog)`, `_pattern_pairs(..., catalog)`, `family_warmup(catalog)` | соответствующий запрос |

`run.py` берёт `BINDING_CATALOG` из `src.config` один раз в функции `_catalog()` и передаёт дальше. Модули `src/` (кроме `src/config.py`) не импортируют `BINDING_CATALOG`.

`BrokerControl` по-прежнему получает изменяемую пару словарей стратегий и индекс; в К2 индекс придёт из перечитанного снимка.

Слой API и управления (`LaunchControl`, `HistoryRuns`, `SandboxControl`, `AccountControl`, `IndicatorsView`, `ContourTrades`, сравнения, `resolve_emulation`/`resolve_history`) уже получал словари привязок аргументами конструктора — в К0 он получает их из снимка (`catalog.share`, `catalog.future`, `catalog.cards()`) без смены сигнатур. В К2 ему нужен не снимок, а поставщик текущего снимка (новая ревизия на ходу) — сигнатуры меняются там один раз.

### 5. Совместимых имён в `src.config` не остаётся

`SHARE_STRATEGIES`, `FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES` удаляются: всех потребителей можно перевести в К0, а оставленный глобал снова стал бы обходным путём мимо снимка. Тесты, подменявшие глобалы, передают снимок (`BindingCatalog.from_mappings(share, future)`).

### 6. Имена словарей в других спеках

Спеки `orchestration`, `strategy-contract`, `harmonic-abcd-strategy` называют словари привязок `SHARE_STRATEGIES`/`FUTURE_STRATEGIES`. Это словари привязок акций и фьючерсов, которые бот получает аргументами (`share_strategies`, `future_strategies`) — теперь из снимка. Требования по смыслу не меняются; формулировки обновит К1 вместе со справочником в базе.

## Risks / Trade-offs

- **Тихая смена поведения при переводе потребителей** → запросы снимка повторяют прежний код дословно; тесты на равенство запросов прежним функциям на текущих дефолтах; полный `pytest`; прогон истории до и после у владелицы.
- **Копии словарей на каждый `share`/`future`** → 88 привязок, вызовы на сборке и в API, не в тике бота (бот держит свою пару словарей).

## Migration Plan

Нет: формат конфигурации и баз прежний. Откат — откат коммитов.

## Регресс историей (у владелицы)

Тестовый робот (порт 8102), не ПРОМ 8101. Один и тот же прогон истории (инструменты, период, пауза 0) на коммите до change и после; сравнить `report.json` прогонов без учёта времени запуска и путей: сделки, связки, итог — одинаковые.
