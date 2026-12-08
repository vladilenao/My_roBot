Ветка `feature/binding-stats` от `feature/strategy-parts` (`16e85a9`: Ф4 + К0–К5 + П1 + П3, API 2.23.0), без upstream. Push и PR — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`.

## 1. Расчёт и чтение

- [x] 1.1 `src/trade_journal/stats.py`: `TradeStats.brief()` (короткая сводка), `TradeStats.curve()` (кривая без сделок), `within(outcomes, lower, upper)` — отбор по `closed_at` в `[from, to)`.
- [x] 1.2 `src/bot/trades_view.py`: `read_outcomes(path, assignments=None)` и `_Journal.outcomes(assignments)` — карточки только нужных привязок; `ContourTrades.outcomes(assignments)`.
- [x] 1.3 `src/assembly/history_runs.py`: прогоны привязок — указатель «прогон → привязки» по `(mtime, size)` журнала (`journal_assignments` — один запрос `DISTINCT assignment_id`, без карточек), исходы прогонов привязки (`binding_runs`), прогоны в очереди и в работе с привязкой; кэш исходов — 32 прогона.

## 2. Ступени и API

- [x] 2.1 `src/bot/binding_stats.py`: ступени привязки (история — главный или заданный прогон, контуры — по журналам), причины пустой ступени, период, `runs`; сводка по стратегии; разбор `from`/`to`/`run`.
- [x] 2.2 `src/bot/catalog_view.py`: маршруты `bindings/{id}/stats`, `strategies/{name}/stats`; `_links.stats` у привязки и у стратегии `parts` (`src/catalog/parts.py`); `src/bot/control_views.py` — адреса; `run.py` — справочнику прогоны истории.
- [x] 2.3 `docs/api/openapi.yaml` `2.24.0`: `getBindingStats`, `getStrategyStats`, схемы `BindingStats`, `StrategyStats`, `StageStats`, `StageReason`, `BindingRun`, `StrategyBindingStats`, `TradeStatsBrief`; `_links.stats`; `docs/api/README.md`.

## 3. Тесты

- [x] 3.1 `tests/unit/trade_journal/test_trade_stats.py`: `brief` совпадает с `summary`, `curve`, `within` (границы `[from, to)`).
- [x] 3.2 `tests/unit/bot/test_run_binding_stats.py` / новый `tests/unit/bot/test_binding_stats.py`: исходы только своей привязки совпадают с `…/trades`; указатель прогонов без связок в отчёте; кэш.
- [x] 3.3 `tests/unit/bot/test_binding_stats.py` — ступени: пять ступеней, главный прогон (больше сделок с R, при равенстве новее; нечитаемый не главный), `run`, причины `NO_RUNS`, `RUN_ACTIVE`, `NO_JOURNAL`, `NOT_IN_CONTOUR`, `NO_TRADES`, `NO_TRADES_IN_PERIOD`, `JOURNAL_UNAVAILABLE` (только своя ступень), период, цифры «Истории» = П1 `…/stats/{binding}`; стратегия: сделки привязок вместе, `bindings`, `NO_BINDINGS`, неизвестная стратегия.
- [x] 3.4 API: схемы OpenAPI обоих ответов, `400`/`404`/`503`, ключ управления, `_links.stats` у привязки и стратегии `parts`, тикеров и путей в ответе нет, версия `2.24.0`.
- [x] 3.5 Полный `pytest` и `ruff check src tests run.py` зелёные (4979 passed, 08.12).

## 4. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать; полный робот на копиях баз не запускать. 8102 перезапускается на `feature/binding-stats` по слову владелицы. Запросы — скриптом с ключом управления из `.env` (ключ в вывод не печатать).

- [ ] 4.1 `GET /api/v1/catalog/bindings/future-br-macd/stats`: пять ступеней по порядку, все `ok`; «История» — главный прогон `20261123-090711` (260 сделок, а не сумма с `20261122-185948` на том же периоде), цифры совпадают с `GET /api/v1/history/20261123-090711/stats/future-br-macd`; в `runs` все прогоны с `future-br-macd`, новые первыми, один `main`; у контуров число сделок совпадает с журналами (эмуляция, песочница, «Счёт», «Счёт Финам»), сумма R — последняя точка кривой ступени; первый ответ после старта — до 3 с (читаются журналы всех прогонов привязки), повторный — меньше 0,5 с.
- [ ] 4.2 Тот же запрос с `?run=20261208-085523` и с `?from=<20.11.2026>`: с `run` «История» показывает этот прогон (`selected`), `main` остаётся у `20261123-090711`; у основы в нём 0 сделок (инструмент занял черновик с приоритетом 20) — `NO_TRADES`; с периодом — у контуров меньше сделок, у «Истории» `NO_TRADES_IN_PERIOD` и `period = null` (все прогоны раньше).
- [ ] 4.3 Черновик `future-br-macd-p1atr`: «История» `ok` (главный — прогон с 7 сделками), контуры `empty` с `NOT_IN_CONTOUR`; привязка «Счёта Финам» с открытой сделкой без закрытых (если есть) — `NO_TRADES`, `open_trades ≥ 1`.
- [ ] 4.4 `GET /api/v1/catalog/strategies/macd_rsi_stoch/stats`: по ступеням — сделки всех привязок стратегии (сверить число с суммой по привязкам из ответа), `bindings`; список привязок с короткими цифрами; `…/strategies/no_such/stats` — `404`; ответ меньше 3 с.
- [ ] 4.5 Ссылки и отказы: `_links.stats` у `GET /api/v1/catalog/bindings/future-br-macd` и у стратегий `GET /api/v1/catalog/parts`; `?from=вчера` и `?bogus=1` — `400`; без ключа — `401`; `/openapi.yaml` — `2.24.0`.
- [ ] 4.6 Значения `.env` в логах робота за день проверки не найдены (счёт совпадений скриптом).
