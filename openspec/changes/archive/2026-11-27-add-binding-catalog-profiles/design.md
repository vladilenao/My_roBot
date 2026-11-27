## Context

- План К0–К5 и решения — `openspec/changes/archive/2026-11-26-refactor-binding-catalog/design.md`; хранилище К1, правка К2, эмуляция К3 — соседние архивы `2026-11-26-add-binding-catalog-store`, `2026-11-26-add-binding-catalog-edit`, `2026-11-27-add-binding-catalog-emulation`.
- Профили управления сейчас: `[trade_management.profiles.<тип>]` в `default.toml` (у владелицы `robot.toml` их не переопределяет), слитые и проверенные `config_loader` (`_merge_management_tables`, `_validate_profile_parameters`, `_validate_stop_geometry`) в `TRADE_MANAGEMENT_PROFILES`: имя → параметры с ключом `type`; имя обязано равняться типу. Четыре типа — `levels_rr`, `atr_trend`, `ma_cloud`, `pattern_targets` (`PROFILE_CLASSES`).
- Фильтры: реестр `src.decision.filters.PROFILES` (`raw`, `basic_levels`, `triple_screen`); параметры только у `triple_screen` — `TripleScreenParams` из `[strategies.filter.triple_screen]` (`TRIPLE_SCREEN_PARAMS`), один набор на робот. Экземпляр `TripleScreenFilter` с поставщиком кадров старших ТФ регистрирует сборка контура.
- Где читаются: `TradeManager(profiles_config=…)` — снимок профиля в план нового входа (`build_profile_snapshot`); требования прогрева привязки (`binding_requirements`: ATR/MA профиля, ТФ и прогрев `triple_screen`) — бот, живой анализ, прогрев семейства истории, индикаторы; проверки снимка и привязки (`validate_catalog`, `validate_binding`); реестр фильтров.
- Открытая сделка ведётся снимком профиля из плана (`plan.profile`), профиль из конфигурации ей не нужен. Тип-зависимые правила кода сопровождения сейчас смотрят на имя (`plan.profile.name == "atr_trend"`, `PROFILE_CLASSES.get(plan.profile.name)`).
- Подхват ревизии: контур читает ревизию на границе тика (`CatalogFollower`), `ContourControl._apply_catalog` (эмуляция) и `BrokerControl._apply_catalog` (песочница, «счета») меняют привязки, сбрасывают кэши требований изменённых `id` и регистрируют прогрев; «счёт» пишет в канал по `update.changed`.

## Goals / Non-Goals

**Goals (К4):** профили управления и фильтры — именованные записи справочника с ревизиями и журналом; правка через API с теми же гарантиями, что у привязок (`If-Match`, `_actions`/`_disabled`, подтверждение для «счёта»); один источник параметров для всех потребителей — снимок справочника; подхват на ходу.

**Non-Goals (К4):** пороги кластерного фильтра (`[clusters]`), лимиты риска и издержки (`[trading.risk_limits]`), направления, внутридневная защита — остаются в конфигурации; удаление `[trade_management.profiles.*]`, `[strategies.filter.*]` и вшитых дефолтов — К5; новые типы профилей и фильтров (только новые экземпляры известных типов); применение новой версии к открытым сделкам; правка UI.

## Decisions

### 1. Профиль — вид, имя, тип, параметры

| Поле | Значение |
|---|---|
| `kind` | `management` — управление сделкой; `filter` — фильтр сигналов. Имена видов — разные пространства: привязка ссылается на `management` по полю `management`, на `filter` — по `filter`. |
| `name` | `^[a-z0-9][a-z0-9_.-]{1,63}$` (как `id` привязки; `levels_rr`, `triple_screen` проходят); уникально в виде навсегда, включая архив. |
| `type` | управление: `levels_rr`, `atr_trend`, `ma_cloud`, `pattern_targets`; фильтр: `raw`, `basic_levels`, `triple_screen`. **Основа, неизменна**: сменить тип — новый профиль. |
| `parameters` | объект параметров типа; у управления хранится и ключ `type` (как в конфигурации — код читает параметры одним словарём). |
| `status` | `active` / `archived`. |
| `revision` | ревизия профиля: `1` при создании, `+1` на каждую правку параметров или статуса. |

Встроенных особых профилей нет: импортированные `levels_rr` … — обычные записи, их можно править и архивировать по общим правилам.

Альтернатива — только параметры встроенных (одно имя на тип) — отвергнута владелицей: правка `levels_rr` задела бы сразу все его привязки, включая «Счёт»; именованная копия проверяется черновиком привязки в истории (К2) до переключения.

### 2. Хранение и журнал

```
catalog_profiles(profile_kind, name, profile_type, parameters_json, status, position, revision,
                 catalog_revision, created_at, updated_at, PRIMARY KEY(profile_kind, name))
```

- Порядок — `position` (импорт — порядок конфигурации, новый — последним в виде).
- Журнал `catalog_changes`: `entity` ∈ `catalog, instrument, binding, management, filter`; `entity_id` — имя профиля; `before`/`after` — `{kind, name, type, parameters, status, revision}`; `message` — «Ревизия 1 → 2: target_R [1.0, 2.0] → [1.0, 3.0]».
- Ограничение `CHECK(entity IN …)` в SQLite не меняется на месте: `ensure_schema` перестраивает `catalog_changes` (новая таблица, копия строк, замена) одной транзакцией, если в её схеме нет `'management'`. Схема базы ядра — `4`.
- Пишет только робот (`CatalogStore`), контуры читают на чтение.

### 3. Импорт и сверка

- `TomlCatalogSource` строит профили из уже слитой и проверенной конфигурации: `trade_management_profiles` (порядок слоя: `default.toml`, затем новые из `robot.toml`), фильтры `raw`, `basic_levels` (параметров нет) и `triple_screen` (все поля `TripleScreenParams`, включая дефолты — UI видит действующие значения).
- `import_catalog`: новая база — инструменты, привязки и профили одной транзакцией в ревизии `1`; справочник есть, а профилей нет (база К1–К3) — профили отдельной транзакцией, ревизия `+1`, журнал `import` справочника («Импорт профилей из конфигурации robot.toml») и `create` каждого профиля с источником `config`. Профили есть — ничего.
- Сверка на старте (`compare_catalogs`) сравнивает и профили: `{"profile": "management:levels_rr", "change": "added" | "removed" | "changed"}` по типу и параметрам. Уровень предупреждения — как у привязок: `WARNING`, после правок через API — `INFO`. `edited` — есть ли записи журнала с источником `api` (профили тоже).

### 4. Снимок

`BindingCatalog(instruments, revision, profiles=None)`, `CatalogProfile(kind, name, type, parameters, revision)` — только `active` профили. Запросы:

- `management_profiles()` — имя → параметры (с `type`), прежняя форма `TRADE_MANAGEMENT_PROFILES`;
- `profile_versions()` — имя профиля управления → ревизия;
- `filter_profiles()` — имя → `(тип, параметры)`;
- `triple_screens()` — имя фильтра типа `triple_screen` → `TripleScreenParams`;
- `profile(kind, name)`.

`profiles=None` — снимок без профилей (тесты, `launch.json` до К4, база без таблицы): запросы отвечают профилями конфигурации (`src.config.CATALOG_PROFILES`, ленивый импорт). Это единственное место, где модуль справочника читает профили конфигурации; К5 его уберёт.

`catalog_payload` пишет профили (снимок прогона истории); `catalog_from_payload` без них — `profiles=None`.

### 5. Проверки — `validation.py`

- `check_management_profile(name, type, parameters, path)` — бывшие `_validate_profile_parameters`, `_validate_shares`, `_validate_stop_geometry` из `config_loader`, тексты прежние (`[trade_management.profiles.<имя>] …`); вместо «`type` должен быть `<имя>`» — «`type` должен быть `<тип>`». Нормализация прежняя (`min_be_r` по умолчанию). `config_loader` переводит `CatalogError` в `ConfigError`; имя в конфигурации по-прежнему равно типу.
- `check_filter_profile(name, type, parameters)` — `raw`/`basic_levels` без параметров; `triple_screen` — `TripleScreenParams` (незнакомые ключи, `multiplier ≥ 2`, порядок MACD и порогов); возвращает все поля.
- Привязка (`_check_binding_fields`, `validate_binding`, `validate_catalog`): `management` — активный профиль управления снимка, `filter` — активный фильтр; `pattern_targets` — по **типу** профиля; иерархия `triple_screen` — множитель фильтра привязки (фильтр типа `triple_screen` с любым именем).
- Правка профиля: проверка нового профиля, затем каждой неархивной привязки, которая на него ссылается, с новым профилем (например, `multiplier = 8` у фильтра 15m-привязки, выводящий старший ТФ за `1M`, — `422` с `id` привязки).
- Хранилище в транзакции записи привязки (создание, копия, правка, активация) проверяет, что профили привязки есть и `active` (`CATALOG_INVALID` «Профиль управления levels_rr_old в архиве») — архивирование профиля между чтением и записью не проскочит.

### 6. Команды API

| Команда | Маршрут | Тело | Ответ |
|---|---|---|---|
| создать | `POST /api/v1/catalog/profiles` | `kind`, `name`, `type`, `parameters?` | `201` + `Location`, карточка |
| скопировать как новый | `POST …/profiles/{kind}/{name}/copy` | `name`, `parameters?` | `201` + `Location`, карточка нового |
| изменить параметры | `PATCH …/profiles/{kind}/{name}` | `parameters`, `confirm?` | `200`, карточка |
| в архив | `POST …/profiles/{kind}/{name}/archive` | `{}` | `200`, карточка |
| вернуть | `POST …/profiles/{kind}/{name}/restore` | `{}` | `200`, карточка |

- `parameters` в `PATCH` и `copy` — слияние с текущими: ключ — новое значение, `null` — убрать ключ (действует дефолт кода); `type` в `parameters` и в теле `PATCH` — `422` «Тип профиля неизменен: скопируйте…». Создание без `parameters` — `{}`: проверка типа решит, хватает ли (у `levels_rr` нужен `target_R` — `422`; у `triple_screen` — дефолты `TripleScreenParams`). Новый профиль на основе существующего — `copy`.
- `If-Match`, `412 REVISION_CHANGED`, `problem+json`, ответ — ресурс как у `GET` + `notices` + `ETag`, команда без изменений — `200` без новой ревизии: как у привязок (К2).
- Ошибки: `404 NOT_FOUND`, `409 CATALOG_EXISTS` (имя занято, и архивом), `409 CATALOG_CONFLICT` (архив профиля с привязками, правка архивного), `409 CONFIRM_REQUIRED`, `422 CATALOG_INVALID`.

### 7. Архив

- Профиль в архив — только если на него не ссылается ни одна привязка `draft`/`active` (архивные не держат: их сделки закрыты, правка невозможна). Отказ — `409 CATALOG_CONFLICT` «На профиль ссылаются привязки (N): …. Сначала переключите или архивируйте их». Проверка — в транзакции записи.
- Архивный профиль нельзя указать в привязке и править; `restore` возвращает в `active`; `copy` — можно.
- Открытые сделки архивирование не задевает: они ведутся снимком плана.

### 8. Подтверждение для «счёта»

Правка параметров (`PATCH`) профиля, которым ведётся хотя бы одна привязка `active` в составе контура вида «счёт», без `"confirm": true` — `409 CONFIRM_REQUIRED` «Профиль levels_rr ведёт привязки «Счёт»: future-si-levels, …: новые параметры подействуют на новые входы реального счёта, открытые сделки — по своему плану. Повторите с confirm: true». Проверка в транзакции (состав тем же соединением, как в К2). `_actions.edit` такого профиля несёт `confirm` и `body.confirm = true`. Создание, копия, архив и возврат подтверждения не требуют: ни одна торгующая привязка от них не меняется.

### 9. Подхват ревизии

- **Что изменилось.** `diff_catalogs` к изменённым привязкам добавляет те, чей профиль управления или фильтр в новом снимке другой (тип, параметры или ревизия профиля). Дальше работает механизм К2: `replace_assignments`/`rebind` получают эти `id` как изменённые — кэши требований сбрасываются, прогрев регистрируется заново, у «счёта» — сообщение в канал.
- **Применение в контуре** — `_Roster.reprofile(catalog)` до замены привязок: `TradeManager.set_profiles(management_profiles, profile_versions)`, профили бота для требований прогрева, реестр фильтров заново по `filter_profiles()` (тот же поставщик старших ТФ). Вызывают `ContourControl._apply_catalog` и `BrokerControl._apply_catalog` на каждой новой ревизии.
- **Сообщение в канал** («счёт»): «Справочник: привязка future-si-levels — ревизия справочника 12: профиль управления levels_rr версия 1 → 2: target_R [1.0, 2.0] → [1.0, 3.0]. Действует на новые входы…» — строки из журнала профилей между ревизиями (`read_changes` читает и сущности профилей).
- **Робот.** `LiveCatalog.refresh()` после команды профиля; индикаторы и проверки берут профили текущего снимка.
- **Прогон истории** торгует профилями снимка постановки (`launch.json`).
- Перезапуск робота не нужен: ядро профилями не пользуется (ТФ полос — ТФ привязок; старшие ТФ `triple_screen` контур запрашивает прогревом).

### 10. Тип вместо имени в коде сопровождения

`ProfileSnapshot.kind` — тип профиля: `parameters["type"]`, иначе имя (планы до К4: имя = тип). `PROFILE_CLASSES`, `atr_trend`-остаток под трейлинг, `ma_cloud`-сессионная защита, правила `levels_rr`/`atr_trend` версии алгоритма — по `kind`. `build_profile_snapshot(name, parameters, version)` выбирает класс по типу; `version` — ревизия профиля (`"1"` для планов без справочника). Имя в плане — имя профиля справочника: в журнале сделки видно, каким профилем и какой версией она открыта.

### 11. Реестр фильтров

`src.decision.filters.install(filters, triple_screen=factory)` пересобирает `PROFILES` на месте (фасад `SignalFilter` держит тот же словарь): имя профиля → `NullFilter` / `BasicLevelsFilter` / `factory(TripleScreenParams)`; `factory` запоминается для следующих ревизий. Без вызова (тесты, процессы без контура) — прежние три имени. Проверка фильтра привязки — по фильтрам снимка, не по реестру.

### 12. Ресурс API

- `GET /api/v1/catalog/profiles?kind=&type=&status=` — `items` карточек; `GET …/profiles/{kind}/{name}` — карточка + `bindings` (id, статус, инструмент) и `changes` (последние 20).
- Карточка: `kind, name, type, parameters, status, revision, catalog_revision, created_at, updated_at, counts {draft, active, archived}` (привязки по статусам), `trades_in` (контуры, где торгует хотя бы одна привязка профиля), `_links {self, bindings, changes}`, `_actions`/`_disabled`: active — `edit` (+`confirm`), `copy`, `archive` (или `_disabled` с причиной); archived — `restore`, `copy`.
- Сводка: `profiles: {management: {active, archived}, filter: {…}}`, `_links.profiles`, `_actions.add-profile`.
- Привязка: `_links.management`, `_links.filter` — ресурсы её профилей.
- Журнал: `GET …/changes?profile=management:levels_rr`.

## Risks / Trade-offs

- **Тихая смена поведения при переводе потребителей на снимок** → импортированные параметры равны действующим (тест равенства `management_profiles()` и `TRADE_MANAGEMENT_PROFILES`, `triple_screens()["triple_screen"]` и `TRIPLE_SCREEN_PARAMS`); полный `pytest`; регресс историей у владелицы.
- **Правка профиля задевает много привязок сразу** → карточка показывает `counts`/`trades_in`, правка «счёта» — с подтверждением; именованная копия + черновик в истории — путь без риска.
- **Множитель `triple_screen` меняет старшие ТФ** → проверка всех привязок фильтра; контур прогревает новые ТФ, как у новой привязки.
- **Откат на К3** → К3 проверяет привязки профилями конфигурации: привязка на именованном профиле (`levels_rr_wide`) не пройдёт проверку снимка, робот К3 не стартует. Перед откатом — переключить привязки на импортированные профили.
- **Перестройка `catalog_changes`** → одна транзакция, строки копируются как есть; тест на базу К3.

## Migration Plan

Первый старт К4: `ensure_schema` создаёт `catalog_profiles`, перестраивает `catalog_changes`, схема `4`; ядро импортирует профили отдельной ревизией. Поведение торговли прежнее. Контуры прежней версии (подхваченные) новую ревизию применяют как обычную (профилей не знают) — до их перезапуска правка профилей на них не действует.

## Ручные проверки (у владелицы)

Тестовый робот 8102, не ПРОМ 8101; полный робот на копиях баз не запускать. Сценарии — `tasks.md`, раздел 6.
