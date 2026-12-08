Ветка `feature/decision-trace` от `feature/binding-stats` (`77d5d9d`: архив П5, API 2.24.0), без upstream. Push и PR — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`.

## 0. Контракт

- [x] 0.1 proposal, design, дельты `strategy-contract`, `trade-journal`, `state-inspection`, `contour-trading-api`, `control-api`, `docs/api/openapi.yaml` `2.25.0` — согласованы с владелицей (решения 1 и 3 design), закоммичены; сессии П8 сообщены ветка и коммит.
  Утверждено владелицей 08.12.2026: один change, HOLD и «почти сигнал» не пишутся, пять судеб («Сессия» — внутри «Другое»). Ссылка `_links.trace` у карточек `…/trades`/`…/positions` вошла в коммит контракта (без неё не проходят схемы); новые маршруты до задач 2.2–2.3 — в `_PENDING_HANDLERS` теста контракта.

## 1. Трасса сигнала стратегии

- [x] 1.1 `src/strategies/contracts.py`: `SignalCondition`, `SignalEvidence`, поле `Decision.evidence`.
- [x] 1.2 Доказательство у `ma_cloud_rsi_macd` (подтверждения и их бары в окне 6), `macd_rsi_stoch` (суммы и свечи окна 5), `flat_triangle` (пять условий свечи), `harmonic_abcd` (точки фигуры, цель, бар подтверждения); HOLD — `evidence = None`.
- [x] 1.3 `src/strategies/evidence.py`: `signal_trace(evidence, decision, links)` → `CalculationTrace` `strategy.<имя>.signal`.
- [x] 1.4 `src/trade_management/manager.py`: `actions_for_signal` пишет трассу сигнала до допуска и `signal.admission` после (отказы без своей трассы, `in-position`, сделка); сбой записи итога решения не отменяет.

## 2. Расчёты и решения через API

- [x] 2.1 `src/bot/decision_trace.py`: чтение трасс журнала (только чтение, одна транзакция), шаги сигнала и сделки, виды и названия шагов, словарь правил, судьба сигнала (итог допуска; для сигналов до 2.25.0 — по шагам и сделке), очистка (тикеры, `signal_id`/`trade_id`, секреты), `s_…`.
- [x] 2.2 Ресурсы журнала: `…/{контур}/signals/{signal}`, `…/{контур}/trades/{trade}/trace` (`src/bot/trades_view.py`, `src/data/export_api.py`), `…/history/{run}/signals/{signal}`, `…/history/{run}/trades/{trade}/trace` (`src/assembly/history_runs.py`); `_links.trace` у карточек `…/trades` и `…/positions`.
- [x] 2.3 `GET /api/v1/catalog/bindings/{id}/signals` (`src/bot/binding_signals.py`, маршрут — `src/bot/catalog_view.py`, ступени и главный прогон — как `src/bot/binding_stats.py`): параметры, `counts`, причины пустой ступени, страница `earlier`; `_links.signals` у привязки.
- [x] 2.4 Секреты для очистки — тот же список, что `setup_logging(secrets=…)` в `run.py` (`redact` из `src/logging_setup.py`); `docs/api/README.md`; `docs/trade-management/signal-pipeline.md` — трасса сигнала и итог допуска на карте.

## 3. Тесты

- [x] 3.1 `tests/unit/strategies/`: доказательство каждой стратегии (условия, бары, `met`), HOLD без доказательства, детерминизм (`decide` дважды, две привязки); снапшоты `tests/snapshot/test_strategies.py` прежние.
- [x] 3.2 `tests/unit/trade_management/`: трасса сигнала раньше фильтра, итог допуска — после; отказ без своей трассы (`contract-expiring`) — `signal.admission`; две привязки — две трассы; HOLD — ни одной.
- [x] 3.3 `tests/unit/bot/test_decision_trace.py`: порядок шагов, виды, правила словами у всех алгоритмов робота, только настоящие округления, судьбы (все пять, `in-position`, отменённый вход), сигналы до 2.25.0 (`partial`), сделка с управлением.
- [x] 3.4 Очистка (`tests/unit/bot/test_decision_trace.py`; на журналах 8102 (только чтение, 08.12) — 1 700 расчётов эмуляции, песочницы, «Счёта» и «Счёта Финам» без тикеров фьючерсов и внутренних id, счёт скриптом): тикер в значении `instrument-id` и в формуле → короткое имя; `signal_id`/`trade_id` → `s_…`/`t_…`; поддельный секрет → `[скрыто]`; в ответе нет исходных значений и путей.
- [x] 3.5 API: схемы OpenAPI всех ответов, `400`/`404`/`503`, ключ управления, `_links.signals`/`_links.trace`, версия `2.25.0`.
- [x] 3.6 Полный `pytest` и `ruff check src tests run.py` зелёные (5024 passed, 08.12).

## 4. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать; полный робот на копиях баз не запускать. 8102 перезапускается на `feature/decision-trace` по слову владелицы. Запросы — скриптом с ключом управления из `.env` (ключ в вывод не печатать).

- [ ] 4.1 `GET /api/v1/catalog/bindings/future-br-macd/signals` (история, главный прогон): сигналы с судьбой, `counts` сходятся с `total`, старые сигналы — `recorded: partial`; расчёты первого сигнала по `_links.trace` — шаги по порядку, причина словами.
- [ ] 4.2 После перезапуска 8102 — новый сигнал эмуляции: `…/signals?stage=emulation` — `recorded: full`, первый шаг «Сигнал стратегии» с условиями и свечами (сверить свечи с графиком UI), судьба и итог допуска.
- [ ] 4.3 `?outcome=filter` и `?outcome=risk` на эмуляции; расчёты отсеянного фильтром сигнала — фильтр `rejected` с входными данными и правилом.
- [ ] 4.4 Сделка: `_links.trace` из `GET /api/v1/emulation/trades` — шаги сигнала, размер, стоп, управление по свечам; у песочницы и «Счёта Финам» — то же для своей сделки.
- [ ] 4.5 Отказы и ссылки: `?stage=mars`, `?stage=emulation&run=…`, `?limit=0` — `400`; чужой `s_…` — `404`; без ключа — `401`; `_links.signals` у привязки; `/openapi.yaml` — `2.25.0`.
- [ ] 4.6 В ответах нет тикеров фьючерсов (короткие имена), значений `.env` и путей; значения `.env` в логах робота за день проверки не найдены (счёт совпадений скриптом).
