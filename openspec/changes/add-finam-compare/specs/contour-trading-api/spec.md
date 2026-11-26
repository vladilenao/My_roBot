## ADDED Requirements

### Requirement: Расход счёта в итогах контура
Нормативный уровень: MUST. `GET /api/v1/finam/performance` ДОЛЖЕН содержать:
- `account_fees` — дневную брокерскую комиссию счёта за период (требование «Дневная брокерская комиссия «Счёта Финам»»):
  - `amount` — положительная строка;
  - `count`;
  - `last_at` — время последней операции или `null`;
  - `source: "broker"`;
- `net_after_account_fees` = `realized.net` − `account_fees.amount`.

Операция входит в период по своему времени, по тем же границам периода, что сделки. `curve`, `curve_now`, `realized` и `max_drawdown` НЕ ДОЛЖНЫ учитывать расход счёта. Нет `broker.sqlite3` или таблицы расходов — `amount = "0.00"`, `count = 0`.

У эмуляции, песочницы и «Счёта» этих полей НЕ ДОЛЖНО быть.

#### Scenario: Итоги дня с дневной комиссией
- **GIVEN** за торговый день у Финама одна закрытая сделка с нетто −279,86 и операция дневной комиссии 0,90 в 23:59:59 МСК
- **WHEN** приходит `GET /api/v1/finam/performance?period=day`
- **THEN** `realized.net = "-279.86"`, `account_fees.amount = "0.90"`, `net_after_account_fees = "-280.76"`

#### Scenario: У «Счёта» полей нет
- **WHEN** приходит `GET /api/v1/account/performance`
- **THEN** в ответе нет `account_fees` и `net_after_account_fees`
