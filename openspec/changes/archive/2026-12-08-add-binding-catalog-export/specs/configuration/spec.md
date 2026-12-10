## ADDED Requirements

### Requirement: Устаревшие секции привязок и профилей
Нормативный уровень: MUST. Конфигурация НЕ ДОЛЖНА задавать инструменты, привязки, профили управления и фильтры: их источник — справочник в `core.sqlite3` (`binding-catalog`). Вшитый `default.toml` НЕ ДОЛЖЕН содержать `[strategies.*]` и `[trade_management.*]`. Загрузчик, встретив в `robot.toml` секцию `[strategies]` или `[trade_management]` с любыми подсекциями, НЕ ДОЛЖЕН её проверять и НЕ ДОЛЖЕН завершаться `ConfigError`: он ДОЛЖЕН запомнить файл и найденные секции (`[strategies.share.*]`, `[strategies.future.*]`, `[strategies.filter.*]`, `[trade_management.profiles.*]`) в `src.config.LEGACY_CONFIG` для переноса и предупреждения. Остальные незнакомые секции по-прежнему ДОЛЖНЫ отклоняться.

Модули НЕ ДОЛЖНЫ импортировать из `src.config` `BINDING_CATALOG`, `CATALOG_SOURCE`, `CATALOG_PROFILES`, `TRADE_MANAGEMENT_PROFILES`, `TRIPLE_SCREEN_PARAMS`: этих констант нет.

#### Scenario: Конфигурация ПРОМ 9.0.0
- **WHEN** загружается `robot.toml` с `[strategies.share.SBER]`, `[strategies.future.NG]`, `[strategies.filter.triple_screen]` и `[trade_management.profiles.levels_rr]`
- **THEN** загрузка проходит, `LEGACY_CONFIG.sections` — четыре секции, остальные ключи файла применены

#### Scenario: Ошибка внутри старой секции
- **WHEN** в `[strategies.share.SBER]` записан незнакомый ключ
- **THEN** загрузка конфигурации проходит; ошибку покажет только перенос при пустом справочнике

#### Scenario: Незнакомая секция
- **WHEN** в `robot.toml` есть секция `[strategy]`
- **THEN** `ConfigError` «незнакомая секция [strategy]», как раньше

### Requirement: Глобальный таймфрейм и параметры цикла
Нормативный уровень: MUST. Система ДОЛЖНА предоставлять `SLEEP_SECONDS` и `TIMEFRAME` — глобальный ТФ по умолчанию: ТФ новой привязки без ТФ инструмента и ТФ записи старых секций без `tf` и `timeframe` при переносе. Привязки, активные ТФ и признак кластеров ДОЛЖНЫ давать запросы снимка справочника (`binding-catalog`), который точка сборки берёт из `core.sqlite3`. Глобальные `SIGNAL_WINDOW`, `STRATEGY_ASSIGNMENTS`, `SHARE_STRATEGIES`, `FUTURE_STRATEGIES`, `CLUSTERS_ENABLED`, `ACTIVE_TIMEFRAMES` и `BINDING_CATALOG` ДОЛЖНЫ отсутствовать.

#### Scenario: Чтение параметров
- **WHEN** модуль импортирует параметры
- **THEN** возвращаются значения из `robot.toml` (или вшитые дефолты); `SIGNAL_WINDOW`, `STRATEGY_ASSIGNMENTS`, `SHARE_STRATEGIES`, `FUTURE_STRATEGIES` и `BINDING_CATALOG` отсутствуют

#### Scenario: Привязка добавлена в robot.toml
- **GIVEN** справочник есть
- **WHEN** владелица добавила `[strategies.share.SBER]` в `robot.toml` и перезапустила робота
- **THEN** робот торгует справочником; в логе и в `catalog.legacy_config` `GET /api/v1/core` — что секция игнорируется и её нужно удалить


## REMOVED Requirements

### Requirement: Секция конфигурации профиля triple_screen
**Reason**: параметры фильтра `triple_screen` — у профилей вида `filter` справочника (К4), секция больше не читается.
**Migration**: при пустом справочнике `[strategies.filter.triple_screen]` переносится в фильтр `triple_screen` (`binding-catalog`, «Перенос старых секций конфигурации»); правка — `PATCH /api/v1/catalog/profiles/filter/{name}`.

### Requirement: Валидация иерархии таймфреймов triple_screen
**Reason**: иерархия проверяется по множителю фильтра привязки в справочнике (`binding-catalog`, «Проверки профилей и привязок на них»).
**Migration**: нет действий.

### Requirement: Профили конфигурации — источник импорта справочника
**Reason**: `[trade_management.profiles.*]` и `[strategies.filter.*]` удалены из конфигурации (К5).
**Migration**: стартовый набор `default-catalog.json` или перенос старых секций при пустом справочнике; затем правка через API.

### Requirement: Параметры стратегии
**Reason**: привязки больше не задаются в конфигурации (`[strategies.share.*]`, `[strategies.future.*]`, `BINDING_CATALOG` удалены, К5).
**Migration**: требование «Глобальный таймфрейм и параметры цикла»; привязки — справочник (`binding-catalog`), старые секции переносятся при пустом справочнике.
