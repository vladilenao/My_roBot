## ADDED Requirements

### Requirement: Расчёты и решения в API
Нормативный уровень: MUST. «Расчёты и решения» (`state-inspection`) ДОЛЖНЫ отдаваться под ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/catalog/bindings/{id}/signals` | `BindingSignals` — сигналы привязки на ступени с судьбой |
| `GET /api/v1/{emulation,sandbox,account,finam}/signals/{signal}` | `SignalTrace` сигнала журнала контура |
| `GET /api/v1/{emulation,sandbox,account,finam}/trades/{trade}/trace` | `SignalTrace` сделки журнала контура |
| `GET /api/v1/history/{run_id}/signals/{signal}` | `SignalTrace` сигнала прогона |
| `GET /api/v1/history/{run_id}/trades/{trade}/trace` | `SignalTrace` сделки прогона |

Маршруты контуров — только у контуров, которые есть у робота (как `…/trades`).

- **Параметры `…/signals` привязки:** `stage` — `history` (по умолчанию), `emulation`, `sandbox` или контур вида «счёт» робота; `run` — только у истории, прогон вместо главного (главный — по правилу `trade-stats` «Ступень «История» — главный прогон»); `from`, `to` — по времени сигнальной свечи `[from, to)`, ISO 8601 с поясом; `outcome` — одна судьба (`trade`, `filter`, `clusters`, `risk`, `other`); `limit` — 1…500, по умолчанию 50.
- **`BindingSignals`:** `binding` (`id`, `strategy`, `timeframe`), `stage`, `title`, `status` (`ok`, `empty`, `unavailable`), `reason` (`{code, text}` или `null`; коды `NO_RUNS`, `RUN_ACTIVE`, `NO_JOURNAL`, `NOT_IN_CONTOUR`, `NO_SIGNALS`, `NO_SIGNALS_IN_PERIOD`, `JOURNAL_UNAVAILABLE`), `run`, `window` (`{from, to}` запроса), `counts` (`total` и число сигналов каждой судьбы за окно — без учёта `outcome` и `limit`), `items` — новые первыми (`SignalSummary`: `id`, `at`, `side`, `price`, `outcome`, `recorded`, `steps`, `_links.trace`), `_links` — `self`, `earlier` (если есть старше), `binding`, `stats` (статистика привязки).
- **`SignalTrace`:** `signal` (`id`, `at`, `side`, `price`, `timeframe`, `strategy`, `binding`, `instrument` — короткое имя), `outcome` (`code`, `title`, `reason`, `trade` — `{id, state, result_r}` или `null`), `recorded` (`full` / `partial`), `steps` — шаги по порядку (`TraceStep`), `_links` — `self`, `binding`, `signals` (сигналы привязки на этой ступени), `trade` (расчёты сделки, если она есть).
- **Ссылки:** привязка справочника (`CatalogBinding`) ДОЛЖНА нести `_links.signals`; карточки `…/trades` и `…/positions` контуров — `_links.trace`.
- **Отказы** (`application/problem+json`): привязки нет, `run` не из прогонов привязки, нет прогона, журнала, сигнала или сделки — `404 NOT_FOUND`; неизвестный параметр, неизвестная ступень, `run` у контура, плохое время, `from` не раньше `to`, плохой `outcome` или `limit` — `400 INVALID_REQUEST`; справочник не загружен — `503 CATALOG_NOT_READY`; журнал не читается — у списка ступень `unavailable`, у расчётов — `503 JOURNAL_UNAVAILABLE`.
- `ETag` и `304` у этих ресурсов нет.
- Ответы НЕ ДОЛЖНЫ содержать биржевые тикеры фьючерсов, внутренние `signal_id`/`trade_id`, пути к файлам и секреты.
- Ресурсы введены в версии контракта `2.25.0`.

#### Scenario: Сигналы привязки на истории
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd/signals`
- **THEN** ответ `200`, `stage = history`, `run` — главный прогон привязки, `items` — до 50 последних сигналов с судьбой, `counts.total` — все сигналы прогона, сумма судеб равна `total`

#### Scenario: Отсеянные фильтром на эмуляции
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd/signals?stage=emulation&outcome=filter`
- **THEN** в `items` только сигналы с `outcome.code = filter`, а `counts` — по всем сигналам окна

#### Scenario: Расчёты сигнала
- **WHEN** приходит `GET {items[0]._links.trace.href}` из списка
- **THEN** ответ `200` `SignalTrace` с тем же `signal.id` и судьбой, шаги по порядку; у сигнала с `recorded = full` первый шаг `kind = signal` с условиями стратегии

#### Scenario: Плохие параметры
- **WHEN** приходит `…/signals?stage=mars`, `…/signals?stage=emulation&run=20261123-090711`, `…/signals?limit=0` или `…/signals?bogus=1`
- **THEN** ответ `400 INVALID_REQUEST`; `…/signals?run=20991231-000000` — `404 NOT_FOUND`

#### Scenario: Ссылки
- **WHEN** приходит `GET /api/v1/catalog/bindings/future-br-macd`
- **THEN** у привязки `_links.signals.href = /api/v1/catalog/bindings/future-br-macd/signals`
