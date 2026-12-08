## ADDED Requirements

### Requirement: Ресурс профилей справочника
Нормативный уровень: MUST. Профили управления и фильтры справочника ДОЛЖНЫ быть ресурсами под `/api/v1/catalog` с ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog/profiles` | профили в порядке справочника (управление, затем фильтры), любых статусов; фильтры `kind`, `type`, `status` |
| `GET /api/v1/catalog/profiles/{kind}/{name}` | профиль, привязки на нём (любых статусов, с `trades_in`), последние 20 записей журнала профиля |

- **Профиль** в ответе: `kind` (`management` / `filter`), `name`, `type`, `parameters` (без ключа `type`; у `raw`, `basic_levels` — `{}`), `status`, `revision` профиля, `catalog_revision` последнего изменения, времена, `counts` — привязки на профиле по статусам, `trades_in` — контуры, в составе которых сейчас хотя бы одна его привязка.
- **`_actions`**: active — `edit` (у профиля привязок «счёта» — с текстом `confirm` и `body.confirm = true`), `copy`, `archive`; archived — `restore`, `copy`. **`_disabled`** — `archive` с причиной, если на профиль ссылаются привязки `draft`/`active`.
- Сводка `GET /api/v1/catalog` ДОЛЖНА нести `profiles` — счётчики по видам и статусам, `_links.profiles` и `_actions.add-profile`; привязка — `_links.management` и `_links.filter` на ресурсы своих профилей; список привязок — фильтры `management` и `filter`; журнал — `?profile=management:levels_rr`; `config.differences` — и профили.
- `ETag`, ошибки `problem+json` и `404`/`400`/`503` — как у остальных ресурсов справочника.

#### Scenario: Профили после импорта
- **WHEN** приходит `GET /api/v1/catalog/profiles` на справочнике, импортированном из вшитых дефолтов
- **THEN** 4 профиля `management` и 3 `filter`, все `active` и `revision = 1`, параметры — как в `default.toml`

#### Scenario: Профиль с привязками
- **WHEN** приходит `GET /api/v1/catalog/profiles/management/levels_rr`
- **THEN** в `bindings` — все привязки `levels_rr`, `archive` — в `_disabled` «На профиль управления levels_rr ссылаются привязки (N): …»

### Requirement: Команды профилей справочника
Нормативный уровень: MUST. Профили ДОЛЖНЫ меняться командами под ключом управления (правила `binding-catalog`):

| Команда | Маршрут | Тело |
|---|---|---|
| создать | `POST /api/v1/catalog/profiles` | `kind`, `name`, `type`, `parameters?` |
| скопировать как новый | `POST /api/v1/catalog/profiles/{kind}/{name}/copy` | `name`, `parameters?` |
| изменить параметры | `PATCH /api/v1/catalog/profiles/{kind}/{name}` | `parameters`, `confirm?` |
| в архив | `POST /api/v1/catalog/profiles/{kind}/{name}/archive` | — |
| вернуть из архива | `POST /api/v1/catalog/profiles/{kind}/{name}/restore` | — |

- `parameters` в `PATCH` и `copy` ДОЛЖНЫ сливаться с текущими: ключ — новое значение, `null` — убрать ключ. `type`, `name`, `kind` в `PATCH` и `type` в `parameters` — `422 CATALOG_INVALID` с подсказкой скопировать как новый.
- `If-Match`, `412 REVISION_CHANGED`, ответ — ресурс как у `GET` с `ETag` новой ревизии и `notices`, создание — `201` с `Location`; команда без изменений — `200` без новой ревизии.
- Ошибки: имя занято (и архивом) — `409 CATALOG_EXISTS`; архив профиля с привязками, правка архивного — `409 CATALOG_CONFLICT`; профиль привязки «счёта» без `confirm` — `409 CONFIRM_REQUIRED`; параметры или привязки профиля не проходят проверку — `422 CATALOG_INVALID`; нет профиля или неизвестный вид — `404 NOT_FOUND`.

#### Scenario: Копия с новыми целями
- **WHEN** приходит `POST /api/v1/catalog/profiles/management/levels_rr/copy` с `{"name": "levels_rr_wide", "parameters": {"target_R": [1.5, 3.0]}}` и `If-Match: "2"`
- **THEN** ответ `201`, `Location: /api/v1/catalog/profiles/management/levels_rr_wide`, `ETag: "3"`, параметры исходного с новыми целями, журнал «Копия профиля levels_rr»

#### Scenario: Убрать параметр
- **WHEN** приходит `PATCH …/profiles/management/levels_rr` с `{"parameters": {"max_adds": null}}`
- **THEN** у профиля нет `max_adds`, действует значение по умолчанию типа, `revision` профиля +1
