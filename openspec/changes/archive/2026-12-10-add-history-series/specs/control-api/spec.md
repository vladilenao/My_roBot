## ADDED Requirements

### Requirement: Прогон выбранных привязок в API
Нормативный уровень: MUST. `POST /api/v1/history` и `POST /api/v1/history/preflight` ДОЛЖНЫ принимать необязательное поле `bindings` — список `id` привязок справочника, которые прогон торгует одни (`historical-mode`, «Прогон только выбранных привязок»).

- `bindings` вместе с `instruments` или `drafts`, пустой список, не строки — `400 INVALID_REQUEST`.
- Привязки нет, в архиве, инструмент в архиве, две привязки одного инструмента, справочник не загружен — `422 BINDINGS_REJECTED` с `rejections[{binding, reason}]`.
- В `HistoryRun.request` и `HistoryPreflight.request` ДОЛЖНЫ быть `bindings` и `instruments`, которые робот вывел из привязок; `HistoryRun.drafts` — черновики среди `bindings`; `bindings` прогона — только выбранные связки.
- Поле введено в версии контракта `2.26.0`.

#### Scenario: Прогон одного черновика
- **WHEN** приходит `POST /api/v1/history` с `{"from": "2025-01-01 00:00", "to": "2026-01-01 00:00", "bindings": ["future-br-macd-wide"]}`
- **THEN** ответ `202`, `request.instruments = ["BR"]`, `request.bindings = ["future-br-macd-wide"]`, `bindings` — одна связка, `drafts = ["future-br-macd-wide"]`

#### Scenario: Состав двумя способами
- **WHEN** приходит `POST /api/v1/history` с `instruments` и `bindings`
- **THEN** ответ `400 INVALID_REQUEST`, прогон не поставлен

### Requirement: Серия прогонов истории в API
Нормативный уровень: MUST. Серия (`historical-mode`, «Серия прогонов») ДОЛЖНА управляться под ключом управления:

| Маршрут | Ответ |
|---|---|
| `POST /api/v1/history/series` | `202` + `Location` — `HistorySeries` с прогонами `queued` |
| `GET /api/v1/history/series` | `HistorySeriesList` — серии, новые первыми, `limit` (1…200, по умолчанию 20) |
| `GET /api/v1/history/series/{series_id}` | `HistorySeries` |
| `POST /api/v1/history/series/{series_id}/stop` | `202` — `HistorySeries` после стопа |

- **Тело постановки:** `from`, `to`, `pause` — как у прогона; `bindings` — 1…20 `id` (вариант — одна привязка); `title` — необязательная подпись до 80 знаков. Другие поля (в том числе `instruments`, `drafts`, `holdout`) — `400 INVALID_REQUEST`. Неверные варианты — `422 BINDINGS_REJECTED` с `rejections[{binding, reason}]` по каждому неверному, ничего не поставлено.
- **`HistorySeries`:** `id` (`series-ГГГГММДД-ЧЧММСС`, при совпадении — `-2`, …), `title`, `request` (`from`, `to`, `pause`, `bindings`), `accepted_at`, `state` (`active`, `finished`, `partial`, `failed`), `counts` (`total` и число прогонов по состояниям `HistoryRunState`), `runs` — прогоны в порядке вариантов: `id`, `binding` (`HistoryBinding`), `state`, `reason`, `queue_position`, `progress.fraction` или `null`, `_links` (`self`, `stats` — когда есть отчёт); `_links` — `self`, `collection`; `_actions` — `stop`, пока серия `active`.
- **Стоп:** серии нет — `404 NOT_FOUND`; ни одного ждущего или идущего — `409 NOT_RUNNING`.
- **`HistoryRun`** ДОЛЖЕН нести `series` — `id` серии или `null` — и `_links.series` у прогона серии.
- `ETag` и `304` у ресурсов серии нет. Ресурсы введены в версии контракта `2.26.0`.

#### Scenario: Серия из трёх черновиков
- **WHEN** приходит `POST /api/v1/history/series` с периодом 2025 года и тремя черновиками BR
- **THEN** ответ `202`, `Location: /api/v1/history/series/series-20261208-153000`, `state = active`, три прогона `queued` по порядку, у каждого `series = "series-20261208-153000"`

#### Scenario: Стоп серии
- **GIVEN** у серии один прогон идёт, два ждут
- **WHEN** приходит `POST /api/v1/history/series/{id}/stop`
- **THEN** ответ `202`; ждущие — `cancelled` с причиной «серия остановлена», идущий — `stopping`

### Requirement: Отложенная проверка в API
Нормативный уровень: MUST. `POST /api/v1/history` и `POST /api/v1/history/preflight` ДОЛЖНЫ принимать `holdout: true` (`historical-mode`, «Отложенная проверка»).

- `holdout` без `bindings` или с несколькими привязками, не логическое значение — `400 INVALID_REQUEST`.
- **`HistoryRun.holdout`** — `HoldoutMark` или `null` (прогон не отложенная проверка): `clean`, `checked_at`, `touched_count`, `touched_by[]` (до 20, новые первыми: `run`, `from`, `to`, `state`, `bindings` — `id` привязок прогона на этом инструменте). `request.holdout` — как в теле.
- **`HistoryPreflight.holdout`** — та же отметка без записи, если в теле `holdout: true`; иначе `null`.
- Поле введено в версии контракта `2.26.0`.

#### Scenario: Отложенная проверка на тронутом периоде
- **GIVEN** у BR завершён прогон `20261123-090711` на 2026 год
- **WHEN** приходит `POST /api/v1/history` с `bindings = ["future-br-macd"]`, `holdout: true` на 1-е полугодие 2026
- **THEN** ответ `202`, `holdout.clean = false`, в `touched_by` — `20261123-090711`

#### Scenario: Отложенная проверка нескольких привязок
- **WHEN** приходит `POST /api/v1/history` с `holdout: true` и двумя привязками
- **THEN** ответ `400 INVALID_REQUEST`

### Requirement: Периоды инструмента в API
Нормативный уровень: MUST. `GET /api/v1/history/periods?instrument=…` под ключом управления ДОЛЖЕН отдавать `HistoryPeriods` — тронутость периодов инструмента (`historical-mode`, «Тронутый период инструмента»):

- **Параметры:** `instrument` — обязателен: код семейства фьючерса или тикер акции (без учёта регистра); `from`, `to` — необязательный проверяемый период, оба вместе, `ГГГГ-ММ-ДД ЧЧ:ММ` (UTC) или ISO 8601 с поясом.
- **Ответ:** `instrument`; `attempts` — попытки, новые первыми (`run`, `binding` — `{id, strategy, timeframe}` или `null`, `from`, `to`, `state`, `series`, `holdout`); `touched` — тронутые отрезки по времени (`from`, `to`, `runs`, `attempts`); `untouched` — нетронутые промежутки (`from` первого и `to` последнего — `null`); `check` — с `from`/`to`: `from`, `to`, `runs`, `attempts`, `same_period`, `clean`, иначе `null`; `_links` — `self`, `history`.
- Нет попыток — пустые `attempts` и `touched`, `untouched = [{from: null, to: null}]`.
- **Отказы:** нет `instrument`, неизвестный параметр, плохое время, один из `from`/`to`, `from` не раньше `to` — `400 INVALID_REQUEST`. Неизвестный инструмент — не ошибка (попыток нет).
- `ETag` и `304` нет. Ресурс введён в версии контракта `2.26.0`.

#### Scenario: Попытки BR
- **WHEN** приходит `GET /api/v1/history/periods?instrument=BR&from=2026-05-20%2000:00&to=2026-05-29%2000:00`
- **THEN** ответ `200`, в `attempts` — попытки прогонов BR, `check.clean = false`, `check.same_period` — попытки с днями 20.05–29.05, упавшие прогоны не считаются

### Requirement: Версия контракта 2.26.0
Нормативный уровень: MUST. `docs/api/openapi.yaml` ДОЛЖЕН иметь `info.version = 2.26.0` и описывать поля `bindings` и `holdout` прогона и проверки, `series` и `holdout` у `HistoryRun` и `BindingRun`, ресурсы серии и периодов; `/openapi.yaml` робота — ту же версию.

#### Scenario: Версия
- **WHEN** приходит `GET /openapi.yaml`
- **THEN** `info.version = 2.26.0`, есть пути `/api/v1/history/series` и `/api/v1/history/periods`
