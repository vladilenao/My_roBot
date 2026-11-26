## MODIFIED Requirements

### Requirement: Ресурс справочника инструментов и привязок
Нормативный уровень: MUST. Справочник ДОЛЖЕН быть ресурсом `/api/v1/catalog` под ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog` | сводка: ревизия, когда и откуда импортирован, правился ли через API (`edited`), число инструментов и привязок по статусам, расхождение с конфигурацией |
| `GET /api/v1/catalog/instruments` | инструменты в порядке справочника с числом привязок по статусам; фильтры `type`, `status` |
| `GET /api/v1/catalog/instruments/{type}/{key}` | инструмент и все его привязки |
| `GET /api/v1/catalog/bindings` | привязки с «где торгуется»; фильтры `type`, `instrument`, `status`, `strategy` |
| `GET /api/v1/catalog/bindings/{id}` | привязка, «где торгуется» по контурам, последние изменения |
| `GET /api/v1/catalog/changes` | журнал изменений, новые первыми; `binding`, `limit` (1–1000, по умолчанию 100), `before` (номер записи) |

- **Привязка** в ответе: `id`, инструмент (`type`, `key`), `strategy`, `timeframe`, `filter`, `management`, `priority`, `clusters`, `status` (`draft`, `active`, `archived`), `revision` привязки, `catalog_revision` последнего изменения, времена создания и изменения.
- **«Где торгуется»:** `trades_in` — контуры, в составе которых привязка сейчас (эмуляция — по инструменту участника, песочница и контуры вида «счёт» — по `id` в составе); `open_trades` — число незакрытых сделок привязки во всех журналах контуров. В карточке `contours` — по каждому контуру робота: участие в составе (`active` / `removed` / `null`), `open` — сделки с позицией, `pending` — незакрытые сделки без позиции, `journal` — `ok` / `missing` / `unavailable`.
- **`ETag`** каждого ответа — ревизия справочника. Ответы НЕ ДОЛЖНЫ отдавать `304` по `If-None-Match`: «где торгуется» меняется без смены ревизии.
- **`_links`** — `self` и связанные ресурсы (инструмент привязки, его привязки, журнал изменений).
- **`_actions`** у сводки, инструментов и привязок — команды справочника, которые сервер примет сейчас (требование «Команды справочника»); **`_disabled`** — команды, которые сейчас запрещены, с причиной `reason`. Решение «можно ли» и ответ на команду ДОЛЖНЫ выводиться одной функцией.
- **Ошибки** — `application/problem+json`: нет инструмента или привязки — `404 NOT_FOUND`; неизвестный фильтр или значение — `400 INVALID_REQUEST`; справочник не загружен — `503 CATALOG_NOT_READY`.

#### Scenario: Сводка после импорта
- **GIVEN** справочник импортирован из вшитых дефолтов
- **WHEN** приходит `GET /api/v1/catalog`
- **THEN** ответ `200` с `revision = 1`, 23 инструментами и 88 привязками `active`, `edited = false`, заголовком `ETag: "1"`, в `_actions` — `add-instrument` и `add-binding`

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

## ADDED Requirements

### Requirement: Команды справочника
Нормативный уровень: MUST. Справочник ДОЛЖЕН меняться командами под ключом управления (правила `binding-catalog`):

| Команда | Маршрут | Тело |
|---|---|---|
| добавить инструмент | `POST /api/v1/catalog/instruments` | `type`, `key`, `timeframe?` |
| ТФ по умолчанию | `PATCH /api/v1/catalog/instruments/{type}/{key}` | `timeframe` (строка или `null`) |
| архивировать инструмент | `POST /api/v1/catalog/instruments/{type}/{key}/archive` | — |
| вернуть инструмент из архива | `POST /api/v1/catalog/instruments/{type}/{key}/restore` | — |
| создать привязку | `POST /api/v1/catalog/bindings` | `id?`, `instrument {type, key}`, `strategy`, `timeframe?`, `management`, `filter?`, `priority?`, `clusters?`, `status?` (`draft` по умолчанию или `active`) |
| скопировать как новую | `POST /api/v1/catalog/bindings/{id}/copy` | те же поля, необязательные |
| изменить настройки | `PATCH /api/v1/catalog/bindings/{id}` | `management?`, `filter?`, `priority?`, `clusters?`, `confirm?` |
| сменить статус | `POST /api/v1/catalog/bindings/{id}/status` | `status`: `draft` или `active` |
| архивировать привязку | `POST /api/v1/catalog/bindings/{id}/archive` | — |

- ТФ новой привязки по умолчанию — ТФ инструмента, затем общий `TIMEFRAME`; фильтр — `basic_levels`, приоритет — `0`, кластеры — `off`.
- **Добавление инструмента** ДОЛЖНО проверяться у брокера через клиент ядра (полоса интерактивных запросов): акция — тикер существует и торгуется (свечи доступны), фьючерс — у семейства есть действующий контракт. В ответе — карточка брокера `broker` (короткое имя, у фьючерса — ближайший контракт и дни до экспирации). Ядро не готово — `503 CORE_NOT_READY`; брокер не подтвердил — `422 INSTRUMENT_REJECTED` с причиной без текста запроса и секретов.
- **`If-Match`** — ревизия справочника; не совпала — `412 REVISION_CHANGED`. Без заголовка — без проверки.
- **Успех** — ресурс после команды (тот же вид, что у `GET`), `ETag` новой ревизии и `notices` — что заработает в полную силу только после перезапуска робота; создание — `201` с `Location`.
- **Ошибки** (`problem+json`): правило нарушено — `422 CATALOG_INVALID`; занятый `id` или ключ — `409 CATALOG_EXISTS`; переход запрещён сейчас — `409 CATALOG_CONFLICT` с причиной; нет ресурса — `404 NOT_FOUND`; неверное тело — `400 INVALID_REQUEST`.
- **Подтверждение:** правка настроек привязки, которая `active` в составе контура вида «счёт», без `"confirm": true` — `409 CONFIRM_REQUIRED`, справочник не меняется. `_actions.edit` такой привязки ДОЛЖЕН нести текст `confirm` и `body.confirm = true`.

#### Scenario: Создать черновик
- **WHEN** приходит `POST /api/v1/catalog/bindings` с `instrument = {share, SBER}`, `strategy = flat_triangle`, `management = levels_rr` и `If-Match: "1"`
- **THEN** ответ `201`, `Location: /api/v1/catalog/bindings/share-sber-flat_triangle-1h`, `status = draft`, `ETag: "2"`

#### Scenario: Подтверждение для «Счёта»
- **GIVEN** `future-si-levels` в составе «Счёта»
- **WHEN** приходит `PATCH /api/v1/catalog/bindings/future-si-levels` с `{"filter": "raw"}`
- **THEN** ответ `409 CONFIRM_REQUIRED`; с `{"filter": "raw", "confirm": true}` — `200` и новая ревизия

#### Scenario: Устаревшая ревизия
- **WHEN** приходит команда с `If-Match: "1"`, а ревизия справочника 2
- **THEN** ответ `412 REVISION_CHANGED`, справочник не меняется

### Requirement: Ревизия справочника в состоянии контуров
Нормативный уровень: MUST. `current` эмуляции, песочницы и контуров вида «счёт» ДОЛЖЕН содержать `catalog_revision` — ревизию справочника, которую процесс контура применил (из `status.json`); `null`, если процесс прежней версии её не пишет.

#### Scenario: Правка применена контуром
- **GIVEN** ревизия справочника 4, песочница работает
- **WHEN** принята правка и прошла граница тика
- **THEN** `GET /api/v1/sandbox` отдаёт `current.catalog_revision = 5`

### Requirement: Черновики в прогоне истории
Нормативный уровень: MUST. `POST /api/v1/history` и `POST /api/v1/history/preflight` ДОЛЖНЫ принимать необязательное поле `drafts` — список `id` привязок в статусе `draft`, которые прогон торгует наравне с `active`. Неизвестный `id` или привязка не в статусе `draft` — `422 BINDINGS_REJECTED` с причиной по каждой. Прогон ДОЛЖЕН отдавать `drafts` в `HistoryRun`.

#### Scenario: Прогон с черновиком
- **WHEN** приходит `POST /api/v1/history` с `instruments = ["SBER"]` и `drafts = ["share-sber-new"]`
- **THEN** ответ `202`, связки прогона содержат `share-sber-new`, `drafts = ["share-sber-new"]`

### Requirement: Черновик и архив вне состава контуров на брокере
Нормативный уровень: MUST. Добавление в состав песочницы или контура вида «счёт» привязки в статусе `draft` или `archived` ДОЛЖНО получать `422 BINDINGS_REJECTED` с причиной «Привязка — черновик» или «Привязка в архиве»; проверка ДОЛЖНА идти в одной транзакции с записью состава.

#### Scenario: Черновик в песочницу
- **WHEN** приходит `POST /api/v1/sandbox/bindings` с черновиком
- **THEN** ответ `422 BINDINGS_REJECTED`, состав не меняется
