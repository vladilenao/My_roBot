## ADDED Requirements

### Requirement: Справочник составных частей
Нормативный уровень: MUST. `GET /api/v1/catalog/parts` под ключом управления ДОЛЖЕН отдавать описания всех частей привязки из кода робота (`strategy-registry`, `signal-filter`, `cluster-filter`, `trade-management`); UI НЕ ДОЛЖЕН держать свой словарь стратегий и правил:

- `styles` — характеры стратегий: `name`, `title` (`trend` — «Тренд», `mean_reversion` — «Возврат к среднему», `pattern` — «Фигура»);
- `strategies` — по имени: `name`, `title`, `style`, `summary`, `details`, `window` (свечей или `null`), `indicators` (`key`, `title`, `params` — из конфигурации стратегии по умолчанию, как у графика индикаторов), `capabilities` (`name`, `title`), `exits` — каждый тип выхода с `available` и `reason` (`exit_refusal`);
- `filters` — типы в порядке `raw`, `basic_levels`, `triple_screen`: `type`, `title`, `summary`, `requires` (фраза или `null`), `defaults` — параметры по умолчанию (`{}` у типов без параметров);
- `clusters` — режимы в порядке `off`, `shadow`, `enforce`: `mode`, `title`, `summary`;
- `exits` — типы профилей выхода по имени: `type`, `title`, `summary`, `requires` (`name`, `title` нужных возможностей стратегии);
- `_links` — `self`, `options`, `catalog`.

`GET /api/v1/catalog` ДОЛЖЕН нести `_links.parts`. Ресурс введён в версии контракта `2.23.0`.

#### Scenario: Витрина стратегий
- **WHEN** приходит `GET /api/v1/catalog/parts`
- **THEN** ответ `200` с четырьмя стратегиями; у `flat_triangle` характер `mean_reversion`, индикаторы «Боллинджер 20/2», «RSI 14», «Стохастик 5/3/3», выход `pattern_targets` — `available = false` с причиной, остальные три выхода доступны; у `harmonic_abcd` все четыре выхода доступны, `capabilities` — `pattern_context`, `indicators` пуст, `window = null`

#### Scenario: Фильтры, кластеры и выходы
- **WHEN** приходит `GET /api/v1/catalog/parts`
- **THEN** `filters` — «Без фильтра», «По тренду», «Старшие ТФ» (у последнего `requires` и `defaults.multiplier = 5`); `clusters` — «Выключены», «В тени», «Решают»; у выхода `pattern_targets` в `requires` — `pattern_context`

### Requirement: Варианты конструктора привязки
Нормативный уровень: MUST. `GET /api/v1/catalog/parts/options` под ключом управления ДОЛЖЕН отдавать варианты шагов конструктора привязки с доступностью по правилам робота. Параметры необязательны: `strategy`, `timeframe`, `instrument` (`<тип>:<ключ>`), `filter`, `management`, `clusters`. Ответ:

- `choice` — заданные шаги (`null` — шаг не выбран), инструмент — `type` и `key` в виде справочника;
- `timeframes` — ТФ робота: `timeframe`, `available`, `reason` (при заданном `filter` — `filter_refusal` с параметрами этого фильтра);
- `filters` — активные фильтры справочника в порядке справочника: `name`, `type`, `title` типа, `available`, `reason` (при заданном `timeframe` — `filter_refusal`);
- `clusters` — режимы: `mode`, `title`, `available`, `reason`;
- `management` — активные профили управления справочника: `name`, `type`, `title` типа, `available`, `reason` (при заданной `strategy` — `exit_refusal`);
- `duplicates` — при заданных всех шести параметрах: неархивные привязки справочника на том же инструменте с той же стратегией, ТФ, фильтром, профилем управления и режимом кластеров (приоритет не сравнивается): `id`, `status`, `_links.self`; иначе пустой список.

Недоступный вариант ДОЛЖЕН оставаться в ответе с `available = false` и причиной. Доступность ДОЛЖНА выводиться теми же функциями, что отказ команд справочника (`binding-catalog`, «Проверки правки — те же, что у импорта»), и с тем же текстом причины. Неизвестные стратегия, ТФ, фильтр, профиль управления, режим кластеров, незнакомый параметр или `instrument` не по форме — `400 INVALID_REQUEST`. `ETag` — ревизия справочника; до импорта справочника — `503 CATALOG_NOT_READY`.

#### Scenario: Выход для стратегии без фигур
- **WHEN** приходит `GET /api/v1/catalog/parts/options?strategy=flat_triangle`
- **THEN** в `management` профиль `pattern_targets` с `available = false` и той же причиной, что отказ `add-binding` с этим составом; профили `levels_rr`, `atr_trend`, `ma_cloud` доступны

#### Scenario: Фильтр на дневном ТФ
- **WHEN** приходит `GET /api/v1/catalog/parts/options?timeframe=1d`
- **THEN** фильтр `triple_screen` (множитель 5) недоступен с причиной про старшие ТФ, `raw` и `basic_levels` доступны

#### Scenario: Такая связка уже есть
- **GIVEN** в справочнике активная привязка `share-sber-flat`: SBER, `flat_triangle`, `1h`, `basic_levels`, `levels_rr`, `off`
- **WHEN** приходит `GET /api/v1/catalog/parts/options?instrument=share:SBER&strategy=flat_triangle&timeframe=1h&filter=basic_levels&management=levels_rr&clusters=off`
- **THEN** в `duplicates` — `share-sber-flat` со статусом `active` и ссылкой на привязку

#### Scenario: Неизвестная стратегия
- **WHEN** приходит `GET /api/v1/catalog/parts/options?strategy=no_such`
- **THEN** `400 INVALID_REQUEST` с перечнем стратегий
