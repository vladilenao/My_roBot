## ADDED Requirements

### Requirement: Стартовый набор справочника в сборке
Нормативный уровень: MUST. Сборка PyInstaller для macOS и Windows (`run.spec`) ДОЛЖНА класть `default-catalog.json` в корень сборки рядом с `default.toml`; робот ДОЛЖЕН находить его в `sys._MEIPASS`, а в разработке — в корне проекта. Отсутствие файла ДОЛЖНО останавливать первый старт с пустым справочником понятной ошибкой.

#### Scenario: Файл в сборке
- **WHEN** проверяется `run.spec`
- **THEN** `datas` содержит `default-catalog.json` с назначением `.`

#### Scenario: Первый старт собранного робота
- **GIVEN** собранный робот без `core.sqlite3` и без `robot.toml`
- **WHEN** он стартует
- **THEN** справочник импортирован из вшитого `default-catalog.json`
