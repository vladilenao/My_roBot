## ADDED Requirements

### Requirement: Таймфреймы кластерных баров
Нормативный уровень: MUST. Секция `[cluster_bars]` ДОЛЖНА принимать ключ `timeframes` — непустой список без повторов из ТФ контракта кластерных баров (`1m`, `5m`, `15m`, `1h`), по умолчанию `["5m", "15m", "1h"]` (ТФ, которые строит ClusterSource). Значение вне списка — `ConfigError` с ключом. Список ДОЛЖЕН определять, на какие ТФ справочник допускает привязки стратегий с потребностью `cluster_bars`, и действовать и при `enabled = false`.

#### Scenario: Неизвестный ТФ
- **WHEN** `[cluster_bars] timeframes = ["5m", "4h"]`
- **THEN** `ConfigError` про `cluster_bars.timeframes` и допустимые значения
