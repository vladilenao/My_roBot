## ADDED Requirements

### Requirement: Выгрузка и загрузка справочника
Нормативный уровень: MUST. Справочник ДОЛЖЕН выгружаться и загружаться под ключом управления (правила `binding-catalog`):

| Команда | Маршрут | Тело / ответ |
|---|---|---|
| выгрузить | `GET /api/v1/catalog/export` | ответ — файл выгрузки (`format`, `schema_version`, `revision`, `exported_at`, `robot_version`, `profiles`, `instruments`), `ETag` — ревизия, `Content-Disposition: attachment; filename="catalog-r<ревизия>-<ГГГГММДД>.json"` |
| проверить / применить | `POST /api/v1/catalog/import` | `{"catalog": <выгрузка>, "dry_run": true \| false, "confirm"?: bool}`; `dry_run` по умолчанию `true` |

Ответ загрузки (`200`, оба режима): `dry_run`, `applied`, `revision` (текущая при проверке, новая при применении), `document` (`schema_version`, `revision`, `exported_at`, `robot_version` файла), `summary` (`added`, `changed`, `archived`, `restored`, `unchanged`, `rejected`), `changes[]` (`entity` — `instrument` / `binding` / `management` / `filter`, `id`, `action` — `add` / `change` / `activate` / `deactivate` / `archive` / `restore`, `message`, `before`, `after`), `rejected[]` (`entity`, `id`, `code`, `reason`), `confirm` (текст подтверждения или `null`), `notices`, `_actions` (у проверки без отказов с изменениями — `apply`: `POST /api/v1/catalog/import`, `body: {"dry_run": false}`, при необходимости `confirm`), `_disabled` (`apply` с причиной). `ETag` — `revision` ответа.

- Применение ДОЛЖНО требовать `If-Match`: без него — `428 PRECONDITION_REQUIRED`, ревизия не совпала — `412 REVISION_CHANGED`.
- Есть отказы — `409 IMPORT_REJECTED` (`problem+json` с `rejected` и `summary`), ничего не записано.
- Нужно подтверждение, а `confirm` нет — `409 CONFIRM_REQUIRED` с текстом.
- Тело не объект, нет `catalog`, `dry_run`/`confirm` не логические — `400 INVALID_REQUEST`; файл не того формата, версии или формы — `422 CATALOG_INVALID` с путём к полю; справочник не загружен — `503 CATALOG_NOT_READY`.
- Сводка `GET /api/v1/catalog` ДОЛЖНА нести `_links.export` и `_links.import`, `_actions` — `export` (`GET`) и `import` (`POST`, `body: {"catalog": {}, "dry_run": true}`).

#### Scenario: Выгрузка
- **WHEN** приходит `GET /api/v1/catalog/export` на справочнике ревизии 40
- **THEN** ответ `200`, `ETag: "40"`, `Content-Disposition` с `catalog-r40-…json`, тело — `schema_version = 1`, все инструменты, привязки и профили любых статусов

#### Scenario: Проверка загрузки
- **WHEN** приходит `POST /api/v1/catalog/import` с выгрузкой 8102 и без `dry_run`
- **THEN** ответ `200`, `dry_run = true`, `applied = false`, план изменений, `ETag` текущей ревизии, справочник не изменился

#### Scenario: Применение без If-Match
- **WHEN** приходит `POST /api/v1/catalog/import` с `"dry_run": false` без `If-Match`
- **THEN** ответ `428 PRECONDITION_REQUIRED`, справочник не изменился

#### Scenario: Применение
- **GIVEN** проверка на ревизии 12 без отказов
- **WHEN** приходит применение с `If-Match: "12"`
- **THEN** ответ `200`, `applied = true`, `revision = 13`, `ETag: "13"`, в журнале — запись `import` «Загрузка справочника из файла: …»

## MODIFIED Requirements

### Requirement: Состояние ядра
Нормативный уровень: MUST. `GET /api/v1/core` с ключом управления ДОЛЖЕН возвращать:

- версию, pid и время старта ядра;
- состояние старта ядра `state`: `starting`, `ready`, `retrying` или `failed`; `error` — причина последней неудачи без секретов или `null`; `attempts` — число попыток; `next_retry_at` — время следующей попытки или `null`;
- время последнего удара пульса и `heartbeat_secs`;
- сводку рыночных данных:
  - `producer_id` и наибольший номер изменения ленты;
  - число живых пар и их число по состояниям готовности;
- запросы к брокеру за последнюю минуту по сервисам: число, потолок, разбивку по полосам и паузу после ограничения;
- сводку справочника инструментов и привязок `catalog`: `revision` — ревизия справочника, `edited` — правился ли через API, `legacy_config` — старые секции привязок и профилей в `robot.toml` (`sections` — какие, `migrated` — перенесены на этом старте, `message` — что сделать) или `null`; `catalog = null`, пока справочник не загружен;
- состояние полос данных `lanes`: для каждой полосы `state` — `ok` или `stalled` (текущий шаг идёт дольше `market_data.lane_stall_timeout_secs`), `step_started_at` — начало текущего шага в UTC или `null` между шагами, `last_step_at` — время последнего завершённого шага в UTC или `null`.

До `ready` сводка рыночных данных ДОЛЖНА быть `null`, а запросы к брокеру и `lanes` — пустыми. Маршрут ДОЛЖЕН отвечать при любом состоянии ядра, в том числе когда поток полосы завис.

Ответ НЕ ДОЛЖЕН содержать секреты, адреса и токены. Маршрут ДОЛЖЕН подчиняться правилам доступа к управлению. Ключ экспорта рыночных данных ДОЛЖЕН получать `401`.

#### Scenario: Состояние ядра
- **WHEN** приходит `GET /api/v1/core` с ключом управления
- **THEN** ответ `200` с версией робота, временем удара не старше 5 секунд, числом пар по состояниям и запросами котировок за минуту

#### Scenario: Чужой ключ
- **WHEN** приходит `GET /api/v1/core` с ключом экспорта рыночных данных
- **THEN** ответ `401`

#### Scenario: Ядро повторяет старт
- **WHEN** старт ядра упал и приходит `GET /api/v1/core`
- **THEN** ответ `200` с `state = retrying`, типом ошибки в `error`, `attempts = 1`, `next_retry_at` и `market_data = null`

#### Scenario: Живая полоса зависла
- **WHEN** шаг живой полосы идёт дольше `lane_stall_timeout_secs` и приходит `GET /api/v1/core`
- **THEN** ответ `200` с `lanes.live.state = stalled` и `lanes.live.step_started_at`; остальные полосы — `ok`

#### Scenario: Справочник в состоянии ядра
- **GIVEN** справочник импортирован из стартового набора, в `robot.toml` старых секций нет
- **WHEN** приходит `GET /api/v1/core`
- **THEN** ответ содержит `catalog = {"revision": 1, "edited": false, "legacy_config": null}`

#### Scenario: Старые секции в robot.toml
- **GIVEN** справочник есть, в `robot.toml` — `[strategies.share.*]`
- **WHEN** приходит `GET /api/v1/core`
- **THEN** `catalog.legacy_config.sections = ["[strategies.share.*]"]`, `migrated = false`, `message` советует удалить секцию

### Requirement: Ресурс справочника инструментов и привязок
Нормативный уровень: MUST. Справочник ДОЛЖЕН быть ресурсом `/api/v1/catalog` под ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog` | сводка: ревизия, когда и откуда импортирован, правился ли через API (`edited`), число инструментов и привязок по статусам, старые секции `robot.toml` (`legacy_config`) |
| `GET /api/v1/catalog/instruments` | инструменты в порядке справочника с числом привязок по статусам; фильтры `type`, `status` |
| `GET /api/v1/catalog/instruments/{type}/{key}` | инструмент и все его привязки |
| `GET /api/v1/catalog/bindings` | привязки с «где торгуется»; фильтры `type`, `instrument`, `status`, `strategy` |
| `GET /api/v1/catalog/bindings/{id}` | привязка, «где торгуется» по контурам, последние изменения |
| `GET /api/v1/catalog/changes` | журнал изменений, новые первыми; `binding`, `limit` (1–1000, по умолчанию 100), `before` (номер записи) |
| `GET /api/v1/catalog/export` | выгрузка справочника (требование «Выгрузка и загрузка справочника») |

- **Привязка** в ответе: `id`, инструмент (`type`, `key`), `strategy`, `timeframe`, `filter`, `management`, `priority`, `clusters`, `status` (`draft`, `active`, `archived`), `revision` привязки, `catalog_revision` последнего изменения, времена создания и изменения.
- **«Где торгуется»:** `trades_in` — контуры, в составе которых привязка сейчас (эмуляция — по инструменту участника, песочница и контуры вида «счёт» — по `id` в составе); `open_trades` — число незакрытых сделок привязки во всех журналах контуров. В карточке `contours` — по каждому контуру робота: участие в составе (`active` / `removed` / `null`), `open` — сделки с позицией, `pending` — незакрытые сделки без позиции, `journal` — `ok` / `missing` / `unavailable`.
- **`ETag`** каждого ответа — ревизия справочника. Ответы НЕ ДОЛЖНЫ отдавать `304` по `If-None-Match`: «где торгуется» меняется без смены ревизии.
- **`_links`** — `self` и связанные ресурсы (инструмент привязки, его привязки, журнал изменений; у сводки — ещё `export` и `import`).
- **`_actions`** у сводки, инструментов и привязок — команды справочника, которые сервер примет сейчас (требование «Команды справочника»; у сводки — ещё `export` и `import`); **`_disabled`** — команды, которые сейчас запрещены, с причиной `reason`. Решение «можно ли» и ответ на команду ДОЛЖНЫ выводиться одной функцией.
- **Ошибки** — `application/problem+json`: нет инструмента или привязки — `404 NOT_FOUND`; неизвестный фильтр или значение — `400 INVALID_REQUEST`; справочник не загружен — `503 CATALOG_NOT_READY`.

#### Scenario: Сводка после импорта
- **GIVEN** справочник импортирован из стартового набора
- **WHEN** приходит `GET /api/v1/catalog`
- **THEN** ответ `200` с `revision = 1`, `import_source = default-catalog.json`, 23 инструментами и 88 привязками `active`, `edited = false`, `legacy_config = null`, заголовком `ETag: "1"`, в `_actions` — `add-instrument`, `add-binding`, `export` и `import`

#### Scenario: Где торгуется привязка
- **GIVEN** `share-sber-flat` в составе песочницы, SBER — в составе эмуляции, в журнале эмуляции открыта сделка по этой привязке
- **WHEN** приходит `GET /api/v1/catalog/bindings/share-sber-flat`
- **THEN** `trades_in = ["emulation", "sandbox"]`, `open_trades = 1`, в `contours` у эмуляции `open = 1`, у песочницы `member = "active"`, `open = 0`; `archive` и `deactivate` — в `_disabled` с причиной, `edit` и `copy` — в `_actions`

#### Scenario: Неизвестная привязка
- **WHEN** приходит `GET /api/v1/catalog/bindings/no-such`
- **THEN** ответ `404` с кодом `NOT_FOUND` в `problem+json`

#### Scenario: Фильтр по статусу
- **WHEN** приходит `GET /api/v1/catalog/bindings?status=draft`
- **THEN** в ответе только черновики; `status=bogus` — `400 INVALID_REQUEST`

#### Scenario: Журнал импорта
- **WHEN** приходит `GET /api/v1/catalog/changes?binding=share-sber-flat`
- **THEN** одна запись `create` с источником `config`, ревизией `1` и полным состоянием привязки в `after`

### Requirement: Ресурс профилей справочника
Нормативный уровень: MUST. Профили управления и фильтры справочника ДОЛЖНЫ быть ресурсами под `/api/v1/catalog` с ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog/profiles` | профили в порядке справочника (управление, затем фильтры), любых статусов; фильтры `kind`, `type`, `status` |
| `GET /api/v1/catalog/profiles/{kind}/{name}` | профиль, привязки на нём (любых статусов, с `trades_in`), последние 20 записей журнала профиля |

- **Профиль** в ответе: `kind` (`management` / `filter`), `name`, `type`, `parameters` (без ключа `type`; у `raw`, `basic_levels` — `{}`), `status`, `revision` профиля, `catalog_revision` последнего изменения, времена, `counts` — привязки на профиле по статусам, `trades_in` — контуры, в составе которых сейчас хотя бы одна его привязка.
- **`_actions`**: active — `edit` (у профиля привязок «счёта» — с текстом `confirm` и `body.confirm = true`), `copy`, `archive`; archived — `restore`, `copy`. **`_disabled`** — `archive` с причиной, если на профиль ссылаются привязки `draft`/`active`.
- Сводка `GET /api/v1/catalog` ДОЛЖНА нести `profiles` — счётчики по видам и статусам, `_links.profiles` и `_actions.add-profile`; привязка — `_links.management` и `_links.filter` на ресурсы своих профилей; список привязок — фильтры `management` и `filter`; журнал — `?profile=management:levels_rr`.
- `ETag`, ошибки `problem+json` и `404`/`400`/`503` — как у остальных ресурсов справочника.

#### Scenario: Профили после импорта
- **WHEN** приходит `GET /api/v1/catalog/profiles` на справочнике, импортированном из стартового набора
- **THEN** 4 профиля `management` и 3 `filter`, все `active` и `revision = 1`, параметры — как в `default-catalog.json`

#### Scenario: Профиль с привязками
- **WHEN** приходит `GET /api/v1/catalog/profiles/management/levels_rr`
- **THEN** в `bindings` — все привязки `levels_rr`, `archive` — в `_disabled` «На профиль управления levels_rr ссылаются привязки (N): …»
