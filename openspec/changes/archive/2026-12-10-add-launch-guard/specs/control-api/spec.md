## ADDED Requirements

### Requirement: Правило отключения в API
Нормативный уровень: MUST. Контуры вида «счёт» (`account`, `finam`) ДОЛЖНЫ отдавать правило отключения привязки (`broker-contour`, «Правило отключения на счёте»; расчёт — `trade-stats`, «Правило «среднее после N сделок»») и принимать его в командах состава.

- **Команды.** `POST /api/v1/{account,finam}/bindings` и `PUT …/target` с `mode: on` и `bindings` ДОЛЖНЫ принимать необязательное поле `drift`: объект `{min_trades, run}` (оба необязательны; `min_trades` — целое 10…500, по умолчанию 30; `run` — `id` прогона истории) или `null`. Неверный тип, лишнее поле, порог вне границ — `400 INVALID_REQUEST`. `run`, который не завершённый прогон этой привязки, — `422 BINDINGS_REJECTED` с причиной по привязке, состав не меняется.
- **Новая в составе привязка** ДОЛЖНА получить правило из `drift`, без поля — правило по умолчанию; `"drift": null` — без правила.
- **Уже активная привязка.** Повтор добавления с полем `drift` ДОЛЖЕН заменить её правило (новый отсчёт и база) и ответить `200` без новой ревизии состава; без поля `drift` — без изменений, как раньше.
- **Ответ.** У участника состава (`GET …/bindings`, `members[]`) контура вида «счёт» ДОЛЖНО быть поле `drift` — `Drift` или `null`; у песочницы поля нет. `Drift`: `rule {min_trades}`, `since`, `baseline {run, from, to, trades_with_r, mean_r, mean_r_low, mean_r_high}` или `null`, `live {trades, trades_with_r, mean_r, last_closed_at}` или `null`, `state` (`no_baseline`, `collecting`, `ok`, `triggered` или `null`, если журнал не читается), `triggered_at`, `text` — фраза робота для людей. Числа R — строками с двумя знаками после точки.
- **Точка входа.** Сводки `account` и `finam` в `GET /api/v1` ДОЛЖНЫ содержать `drift_triggered` — сработавшие правила активных участников (`binding`, `triggered_at`), пустой список, если таких нет.
- Поля введены в версии контракта `2.27.0`.

#### Scenario: Запуск с правилом
- **GIVEN** `[contours.finam] orders = true`, у `future-br-macd` главный прогон с 260 сделками с R
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-br-macd"], "drift": {"min_trades": 40}}`
- **THEN** ответ `202`; в `GET /api/v1/finam/bindings` у участника `drift.rule.min_trades = 40`, `drift.baseline.run` — главный прогон, `drift.state = collecting`

#### Scenario: Без правила
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-br-macd"], "drift": null}`
- **THEN** ответ `202`, у участника `drift = null`

#### Scenario: Замена правила
- **GIVEN** `future-br-macd` активна в составе «Счёта Финам» с правилом от 01.12
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-br-macd"], "drift": {}}`
- **THEN** ответ `200`, ревизия состава прежняя, у участника новый `since` и база — текущий главный прогон

#### Scenario: Чужой прогон
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-br-macd"], "drift": {"run": "20261122-185948"}}`, а в этом прогоне привязки не было
- **THEN** ответ `422 BINDINGS_REJECTED` с причиной по `future-br-macd`, состав не меняется

#### Scenario: Порог вне границ
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-br-macd"], "drift": {"min_trades": 5}}`
- **THEN** ответ `400 INVALID_REQUEST`

#### Scenario: Сработавшее правило на «Обзоре»
- **GIVEN** правило `future-br-macd` на «Счёте Финам» сработало 05.02.2027
- **WHEN** приходит `GET /api/v1`
- **THEN** в сводке `finam` `drift_triggered = [{"binding": "future-br-macd", "triggered_at": "2027-02-05T…"}]`, в сводке `account` — `[]`

### Requirement: Версия контракта 2.27.0
Нормативный уровень: MUST. `docs/api/openapi.yaml` ДОЛЖЕН иметь `info.version = 2.27.0` и описывать поле `drift` команд состава контуров вида «счёт», `drift` участника состава и ступени статистики, `drift_triggered` сводок; `/openapi.yaml` робота — ту же версию.

#### Scenario: Версия
- **WHEN** приходит `GET /openapi.yaml`
- **THEN** `info.version = 2.27.0`, у `AccountBindingsAddRequest` есть свойство `drift`

## MODIFIED Requirements

### Requirement: Ресурс контура «Счёт»
Нормативный уровень: MUST. Контур «Счёт» ДОЛЖЕН быть ресурсом `/api/v1/account` под ключом управления, с проверкой `Host`, ответами `application/json`, ошибками `application/problem+json`, `_links` и `_actions`, по образцу ресурса `/api/v1/sandbox`:

| Маршрут | Что делает |
|---|---|
| `GET /api/v1/account` | состояние: общее, целевое, текущее с фактами допуска, запуск, процесс, состав |
| `GET /api/v1/account/target` | целевое состояние |
| `PUT /api/v1/account/target` | `{"mode": "on", "bindings": [...]}` — запуск; `{"mode": "no_entries"}` или `{"mode": "close_all", "confirm": true}` — остановка |
| `GET /api/v1/account/bindings` | состав «Счёта» и все привязки конфигурации с отметкой, где каждая торгует |
| `POST /api/v1/account/bindings` | `{"bindings": [...]}` — добавить в состав |
| `POST /api/v1/account/bindings/remove` | `{"bindings": [...], "mode": "no_entries"}` или `{"bindings": [...], "mode": "close_all", "confirm": true}` — убрать из состава |
| `POST /api/v1/account/guards/reset` | `{"guards": ["broker_rejects"]}` — снять предохранитель «отказы подряд» |
| `GET /api/v1/account/reconcile` | последний отчёт сверщика и `fee_probes` |
| `GET /api/v1/account/comparison` | сравнение трёх контуров по сигналам привязок «Счёта» |
| `GET /api/v1/account/log?lines=N` | хвост лога контура |
| `GET /api/v1/account/positions`, `/trades`, `/performance` | ресурсы торговли контура |

`current` ДОЛЖЕН содержать поля `current` песочницы (включая `guards`) и `admission`: `access_level` (`full_access` или `read_only`), `qualified_for_work_with`, `derivatives`, `tariff`, `limits`, `warnings`. В `bindings` у привязок конфигурации ДОЛЖНА быть отметка `account`, когда привязка в составе «Счёта».

**Состав.** Запуск с `bindings` и добавление привязки ДОЛЖНЫ принимать любую активную привязку справочника с проверками и кодами песочницы (неизвестная привязка, черновик, архив, нет инструмента, `412 REVISION_CHANGED`). Состав песочницы и отложенную проверку истории (`historical-mode`) робот НЕ ДОЛЖЕН требовать (add-launch-guard, решение 1). Команды состава принимают поле `drift` — правило отключения (требование «Правило отключения в API»). При `[contours.account] orders = false` команды состава ДОЛЖНЫ отвечать `409 ACCOUNT_READ_ONLY`.

**Подтверждение.** `PUT …/target` с `mode = close_all` и `POST …/bindings/remove` с `mode = close_all` без `confirm: true` ДОЛЖНЫ отвечать `409 CONFIRM_REQUIRED` без записи ревизии. Запуск, добавление привязки, `no_entries` и сброс предохранителя подтверждения НЕ ТРЕБУЮТ; `confirm` в их теле допустим и не влияет. `confirm` не логического типа — `400`.

**Остановка.** При `orders = false` оба режима остановки завершают процесс и НЕ ДОЛЖНЫ трогать позиции, заявки и стоп-заявки на счёте. При `orders = true` — как у песочницы: `no_entries` — сделки доживают со стопом у брокера, `close_all` — стоп снимается, сделки закрываются циклом выхода.

**Предохранители.** `POST …/guards/reset` — как у песочницы: «дневной убыток» командой не снимается (`409 GUARD_NOT_RESETTABLE`), без процесса — `409 NOT_RUNNING`.

Остальные коды — как у песочницы (`202`, `409` `ALREADY_RUNNING`, `STOPPING`, `NOT_RUNNING`, `CORE_NOT_READY`, `CONTOUR_DIR_BUSY`, `412 REVISION_CHANGED`). `GET /api/v1` ДОЛЖЕН называть `account` среди ресурсов. OpenAPI ДОЛЖЕН описывать ресурс тегом «Счёт», версия 2.12.0.

#### Scenario: Запуск
- **GIVEN** ядро готово, заданы токен, номер счёта, бот и канал «Счёт»
- **WHEN** приходит `PUT /api/v1/account/target` с `{"mode": "on"}`
- **THEN** ответ `202` с `target.revision`, ядро запускает процесс `run.py --contour account` с прежним составом

#### Scenario: Запуск с привязкой из песочницы
- **GIVEN** `orders = true`, активная привязка `future-si-ma-raw` (в песочнице она или нет — неважно)
- **WHEN** приходит `PUT /api/v1/account/target` с `{"mode": "on", "bindings": ["future-si-ma-raw"]}`
- **THEN** ответ `202` без подтверждения, в составе «Счёта» одна привязка, ядро запускает процесс `run.py --contour account`

#### Scenario: Привязка не из песочницы
- **GIVEN** `orders = true`, активной привязки `future-br-ma` нет в составе песочницы
- **WHEN** приходит `POST /api/v1/account/bindings` с `{"bindings": ["future-br-ma"]}`
- **THEN** ответ `202`, привязка в составе «Счёта» с правилом отключения по умолчанию

#### Scenario: Черновик на счёт
- **GIVEN** `orders = true`, `future-br-ma-wide` — черновик справочника
- **WHEN** приходит `POST /api/v1/account/bindings` с `{"bindings": ["future-br-ma-wide"]}`
- **THEN** ответ `422 BINDINGS_REJECTED` с причиной про черновик, ревизия не меняется

#### Scenario: Состав до Р2
- **GIVEN** `orders = false`
- **WHEN** приходит `POST /api/v1/account/bindings` с `{"bindings": ["future-si-ma-raw"]}`
- **THEN** ответ `409 ACCOUNT_READ_ONLY`, ревизия не меняется

#### Scenario: close_all без подтверждения
- **GIVEN** контур «Счёт» работает
- **WHEN** приходит `PUT /api/v1/account/target` с `{"mode": "close_all"}` или `POST /api/v1/account/bindings/remove` с `{"bindings": ["future-si-ma-raw"], "mode": "close_all"}`
- **THEN** ответ `409 CONFIRM_REQUIRED`, ревизия не меняется, сделки не закрываются

#### Scenario: Снятие с no_entries
- **GIVEN** у привязки «Счёта» открытая сделка
- **WHEN** приходит `POST /api/v1/account/bindings/remove` с `{"bindings": ["future-si-ma-raw"], "mode": "no_entries"}`
- **THEN** ответ `202` без подтверждения, привязка `draining`, сделка доживает со стопом у брокера

#### Scenario: Факты допуска
- **GIVEN** контур «Счёт» стартовал с `orders = true` и полным доступом токена
- **WHEN** приходит `GET /api/v1/account`
- **THEN** `current.admission.access_level = full_access`, `current.capital.rub` равен рублям на счёте, `current.account` — последние четыре символа номера, `current.orders_enabled = true`

### Requirement: Ресурс контура «Счёт Финам»
Нормативный уровень: MUST. Контур `finam` ДОЛЖЕН быть ресурсом `/api/v1/finam` под ключом управления. Это тот же ресурс, что `/api/v1/account`, собранный точкой сборки со своими частями:

| Маршрут | Что делает |
|---|---|
| `GET /api/v1/finam` | состояние: общее, целевое, текущее с фактами допуска, запуск, процесс, состав |
| `GET`, `PUT /api/v1/finam/target` | целевое состояние; запуск и остановка, `close_all` — только с `confirm: true` |
| `GET /api/v1/finam/bindings` | состав и привязки конфигурации |
| `POST /api/v1/finam/bindings`, `…/bindings/remove` | состав при `orders = true`; иначе `409 ACCOUNT_READ_ONLY` |
| `POST /api/v1/finam/guards/reset` | сброс предохранителя «отказы брокера подряд» |
| `GET /api/v1/finam/reconcile` | последний отчёт сверщика, схема сверки песочницы (без `fee_probes`) |
| `GET /api/v1/finam/log?lines=N` | хвост лога контура |
| `GET /api/v1/finam/positions`, `/trades`, `/performance`, `/account` | ресурсы торговли контура; в позициях — стоп у брокера |

- **Чтение.** При `orders = false` команды состава и `PUT …/target` с `bindings` ДОЛЖНЫ отвечать `409 ACCOUNT_READ_ONLY` с текстом про `[contours.finam] orders = false`.
- **Состав.** При `orders = true` принимается любая активная привязка справочника (как у «Счёта»), без условия песочницы; привязка может торговать и в другом живом контуре (требование «Одна привязка в нескольких живых контурах»). Команды состава принимают поле `drift` (требование «Правило отключения в API»).
- **Маршруты.** Ресурс сам объявляет свои маршруты. Сравнения у «Счёта Финам» нет до Ф4 — `404`.
- **Факты допуска в `current.admission`** — `access_level`, `limits`, `warnings` (схема `FinamAdmission`). Полей Т-Инвест `qualified_for_work_with`, `derivatives`, `tariff` у Финама нет.
- **`GET /api/v1`** ДОЛЖЕН называть `finam` среди ресурсов и давать сводку `finam`.
- **Поле `broker`** — в сводке и `GET` ресурса `account` и `finam`: `tinvest` или `finam`.
- **Поле `orders`** — в `GET` ресурса `account` и `finam`: включены ли заявки настройкой `[contours.<номер>] orders`, в том числе у остановленного контура.
- **`account_link`** ДОЛЖЕН допускать `maintenance` — брокер в плановом окне обслуживания.
- **Прежние ресурсы.** Пути, поля, схемы и коды ресурсов `/api/v1/sandbox` и `/api/v1/account` НЕ ДОЛЖНЫ меняться, кроме добавленных `broker` и `orders`.
- **OpenAPI** ДОЛЖЕН описывать ресурс тегом «Счёт Финам»; изменения только добавляют.

#### Scenario: Сводка в точке входа
- **WHEN** приходит `GET /api/v1` с ключом управления
- **THEN** в `_links` есть `finam` → `/api/v1/finam`, в ответе — сводка `finam` с `broker: finam`, у сводки `account` — `broker: tinvest`

#### Scenario: Состав только на чтение
- **GIVEN** `[contours.finam] orders = false`
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-si-ma-raw"]}`
- **THEN** ответ `409 ACCOUNT_READ_ONLY`, ревизия не меняется

#### Scenario: Состав с заявками
- **GIVEN** `[contours.finam] orders = true`, активная привязка `future-si-ma-raw`, в песочнице её нет
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-si-ma-raw"]}`
- **THEN** ответ `202`, привязка в составе «Счёта Финам»

#### Scenario: Сравнения у Финама нет
- **WHEN** приходит `GET /api/v1/finam/comparison`
- **THEN** ответ `404`

#### Scenario: Запуск
- **GIVEN** ядро готово, заданы секрет и номер счёта Финама, бот и канал Финама
- **WHEN** приходит `PUT /api/v1/finam/target` с `{"mode": "on"}`
- **THEN** ответ `202` с `target.revision`, ядро запускает процесс `run.py --contour finam`

#### Scenario: Пути «Счёта» прежние
- **WHEN** приходят прежние запросы к `/api/v1/account/*` и `/api/v1/sandbox/*`
- **THEN** ответы те же, что до изменения, плюс поле `broker` у «Счёта»

### Requirement: Одна привязка в нескольких живых контурах
Нормативный уровень: MUST. Состав контура вида «счёт» (`account`, `finam`) ДОЛЖЕН принимать активную привязку справочника независимо от того, торгует ли она в другом живом контуре: у каждого контура свой счёт, журнал и бюджет риска. Каталог `GET …/bindings` НЕ ДОЛЖЕН отмечать в `trades_in` другие живые контуры.

#### Scenario: Привязка уже на «Счёте»
- **GIVEN** `future-si-ma-raw` активна в составе «Счёта»
- **WHEN** приходит `POST /api/v1/finam/bindings` с `{"bindings": ["future-si-ma-raw"]}`
- **THEN** ответ `202`, привязка торгует в обоих контурах
