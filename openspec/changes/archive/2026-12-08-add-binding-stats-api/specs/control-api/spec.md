## ADDED Requirements

### Requirement: Статистика привязки и стратегии в API
Нормативный уровень: MUST. Статистика по ступеням (`trade-stats`, «Статистика привязки по ступеням», «Сводка по стратегии») ДОЛЖНА отдаваться ресурсом справочника под ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog/bindings/{id}/stats` | `BindingStats` — паспорт привязки |
| `GET /api/v1/catalog/strategies/{name}/stats` | `StrategyStats` — сводка стратегии для витрины |

- **Параметры:** `from`, `to` — период по времени закрытия сделки (ISO 8601 с поясом, как у `…/trades` контура), оба необязательны; у привязки ещё `run` — `id` прогона истории, который показать вместо главного.
- **`BindingStats`:** `binding` — карточка привязки, как в `GET /api/v1/catalog/bindings` (с «где торгуется», `_actions`, `_disabled`); `window` — `{from, to}` запроса (`null` — без границы); `min_trades`; `currency`; `stages` — ступени `StageStats` по порядку; `runs` — прогоны привязки `BindingRun`; `_links` — `self`, `binding`, `strategy` (сводка стратегии привязки), `catalog`.
- **`StageStats`:** `stage`, `title`, `status`, `reason` (`{code, text}` или `null`), `period` (`{from, to}` или `null`), `run`, `member`, `open_trades`, `stats` (`TradeStats` или `null`), `curve` (точки `{n, closed_at, r}` или `null`), у сводки стратегии — ещё `bindings`; `_links`: у истории — `stats` на статистику показанного прогона по этой привязке, у контура — `trades` и `performance` контура.
- **`BindingRun`:** `id`, `state`, `period`, `finished_at`, `main`, `selected`, `binding` (`HistoryBinding` или `null`), `open_at_end`, `brief` (`TradeStatsBrief` или `null`), `_links` — `stats` (`…/history/{run}/stats/{binding}`) и `run`.
- **`StrategyStats`:** `strategy` (`name`, `title`, `style` — как в `…/catalog/parts`), `window`, `min_trades`, `currency`, `stages`, `bindings` — привязки стратегии: `id`, `instrument`, `timeframe`, `filter`, `management`, `status`, `stages` (`{stage, status, run, brief}`), `_links.stats` на паспорт; `_links` — `self`, `parts`, `bindings` (привязки стратегии в справочнике).
- **Ссылки:** привязка справочника (`CatalogBinding`) ДОЛЖНА нести `_links.stats`, стратегия в `GET /api/v1/catalog/parts` — `_links.stats`.
- **Отказы** (`application/problem+json`): привязки или стратегии нет — `404 NOT_FOUND`; `run` не из прогонов привязки — `404 NOT_FOUND`; неизвестный параметр, плохое время, `from` не раньше `to` — `400 INVALID_REQUEST`; справочник не загружен — `503 CATALOG_NOT_READY`. Нечитаемый журнал НЕ ДОЛЖЕН отказывать всему ответу — только его ступень `unavailable`.
- **`ETag`** — ревизия справочника; `304` не отдаётся: цифры меняются без смены ревизии.
- Ответ НЕ ДОЛЖЕН содержать биржевые тикеры фьючерсов, пути к файлам и секреты.
- Ресурсы введены в версии контракта `2.24.0`.

#### Scenario: Паспорт привязки
- **GIVEN** у `future-br-macd` сделки в прогонах истории, эмуляции, песочнице, на «Счёте» и «Счёте Финам»
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd/stats`
- **THEN** ответ `200`, в `stages` пять ступеней по порядку с `status = ok`, у «Истории» `run` — главный прогон и `_links.stats` на `/api/v1/history/{run}/stats/future-br-macd`; в `runs` все прогоны привязки, новые первыми, ровно у одного `main = true`

#### Scenario: Черновик без контуров
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd-p1atr/stats`
- **THEN** ответ `200`; ступени контуров `empty` с `reason.code = NOT_IN_CONTOUR`, а не ошибка

#### Scenario: Период и выбранный прогон
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd/stats?from=2026-11-01T00:00:00Z&run=20261208-085523`
- **THEN** все ступени — по сделкам, закрытым с 1 ноября; «История» показывает `20261208-085523` (`selected = true`); `window.from = 2026-11-01T00:00:00Z`

#### Scenario: Плохие параметры
- **WHEN** приходит `…/stats?from=вчера`, `…/stats?from=2026-12-01T00:00:00Z&to=2026-11-01T00:00:00Z` или `…/stats?bogus=1`
- **THEN** ответ `400 INVALID_REQUEST`; `…/stats?run=20991231-000000` — `404 NOT_FOUND`

#### Scenario: Сводка стратегии
- **WHEN** приходит `GET /api/v1/catalog/strategies/macd_rsi_stoch/stats`
- **THEN** ответ `200` со ступенями по сделкам всех привязок стратегии и списком её привязок с короткими цифрами по ступеням; `GET /api/v1/catalog/strategies/no_such/stats` — `404 NOT_FOUND`

#### Scenario: Ссылки
- **WHEN** приходят `GET /api/v1/catalog/bindings/future-br-macd` и `GET /api/v1/catalog/parts`
- **THEN** у привязки `_links.stats.href = /api/v1/catalog/bindings/future-br-macd/stats`, у стратегии `macd_rsi_stoch` — `/api/v1/catalog/strategies/macd_rsi_stoch/stats`
