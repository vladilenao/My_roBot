Ветка `feature/run-binding-stats` от `feature/binding-catalog` (`8f9d3c7`), без upstream. Push и PR — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`.

## 1. Общий расчёт

- [x] 1.1 `src/trade_journal/stats.py`: `TradeOutcome`, `trade_stats`, `TradeStats.summary()`/`detail()`; `MIN_TRADES = 30`; квантиль Стьюдента (таблица `df` 1–30 и Корниш — Фишер); формат строк (R и рубли — 2 знака, доли — 3).
- [x] 1.2 `src/bot/trades_view.py`: `read_outcomes(path)` — исходы закрытых сделок по `assignment_id` и число незакрытых по привязкам, тем же `_Snapshot`/`_Journal`/`trade_card`; ошибки — `TradesError JOURNAL_UNAVAILABLE`.

## 2. Прогон истории и API

- [x] 2.1 `src/assembly/history_runs.py`: `HistoryRuns.stats(run_id, binding_id=None)` — проверки прогона и отчёта, состав связок (отчёт → `HistoryRun.bindings` → журнал), `open_at_end`, кэш на 8 прогонов по `(run_id, mtime_ns, size)`; `_links.stats` у прогона и итога.
- [x] 2.2 `src/data/export_api.py`: маршруты `…/stats` и `…/stats/{binding_id}`; `src/bot/control_views.py` — адрес ресурса.
- [x] 2.3 `docs/api/openapi.yaml` `2.21.0`: `getHistoryRunStats`, `getHistoryBindingStats`, схемы `HistoryRunStats`, `HistoryBindingStats`, `TradeStats`, `TradeStatsCurvePoint`, `TradeStatsTrade`; `_links.stats`; `docs/api/README.md`.

## 3. Тесты

- [x] 3.1 `tests/unit/trade_journal/test_trade_stats.py`: сценарии `trade-stats` — пять сделок (интервал, профит-фактор, просадка, серия), одна сделка, без R, R = 0, мало данных (29/30), стороны, причины выхода, рубли и `fees_share`, кривая и сумма R, квантили Стьюдента против таблицы.
- [x] 3.2 `tests/unit/bot/test_run_binding_stats.py` — чтение журнала: исходы совпадают с `…/trades` (R, вид выхода), открытые не входят и считаются в `open_at_end`, нет журнала.
- [x] 3.3 `HistoryRuns.stats` и API: схемы OpenAPI, порядок связок, связка без сделок, журнал-только привязка (`binding = null`), `REPORT_NOT_READY` у идущего, `NOT_FOUND` у чужой связки и плохого `binding_id`, `JOURNAL_UNAVAILABLE`, ссылки `stats`, кэш.
- [x] 3.4 Полный `pytest` и `ruff check src tests run.py` зелёные (4735 passed, 04.12).

## 4. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать; полный робот на копиях баз не запускать. Проверено 08.12.2026 на 8102, запущенном владелицей на `feature/integration` (`52ee433`: Ф4 + К0–К5 + П1, контракт `2.22.0`), эмулятор 8100. Запросы — скриптом с ключом управления из `.env` (ключ в вывод не попадал).

- [x] 4.1 `GET /api/v1/history/20261127-101257/stats` (прогон К4 с черновиком `future-br-macd-wide`): шесть связок в порядке отчёта, у `future-br-ma` — 3 сделки, у черновика — 5, `low_sample = true`; остальные — 0 сделок.
  Проверено 08.12.2026: `200` за 0,015 с; шесть связок в порядке отчёта (`future-br-macd`, `-flat`, `-harmonic`, `-ma`, `-flat_triangle-1h`, `-macd-wide`), у всех `binding` из отчёта; `future-br-ma` — 3 сделки (`mean_r 0.91`, диапазон −3,88…+5,70), черновик `future-br-macd-wide` — 5 (`mean_r 0.56`, диапазон −1,16…+2,27, нетто 4 810,85 ₽), обе `low_sample = true`; остальные — 0 сделок, показатели в R `null`; `curve` и `closed_trades` в сводке нет.
- [x] 4.2 `GET …/stats/future-br-macd-wide`: `closed_trades` — те же 5 сделок, что в `trade_summary.csv` прогона (R, причины); сумма R = `total_r`; кривая из 6 точек.
  Проверено 08.12.2026: 5 сделок — те же, что в `trade_summary.csv` прогона (время выхода +3 ч МСК, R 2.41 / −0.48 / 0.98 / 0.98 / −1.11, нетто и «Финальная причина» совпадают; 3 сделки `future-br-ma` в CSV — тоже); сумма R = `total_r` = 2.78 = последняя точка кривой; кривая из 6 точек; `_links` — `self`, `collection`, `run`.
- [x] 4.3 `GET /api/v1/history/20261123-090711/stats` (BR, 314 сделок, в отчёте нет `bindings`): `future-br-macd` — 260 сделок, `low_sample = false`; `binding` — из связок постановки прогона, если они сохранены, иначе `null`; ответ меньше 2 с, повторный — быстрее.
  Проверено 08.12.2026: `future-br-macd` — 260 сделок, `low_sample = false`, `mean_r −0.09` (диапазон −0,22…+0,05), `fees_share 4.847` — комиссии в 4,8 раза больше заработка до комиссий; `future-br-ma` 42, `-harmonic` 8, `-flat` 4. Связок у прогона нет ни в отчёте, ни при постановке (прогон 23.11, до справочника) — `binding = null`. Первый ответ 0,93 с, повторный 0,014 с (кэш).
- [x] 4.4 Новый прогон BR с черновиком (копия торгующей привязки с другим профилем выхода): пока идёт — `404 REPORT_NOT_READY`; после — статистика основы и черновика рядом.
  Проверено 08.12.2026: черновик `future-br-macd-p1atr` — копия `future-br-macd` с управлением `atr_trend` (`201`, ревизия справочника 40 → 41), проверка прогона BR 20.05 10:00 — 29.05 19:00 `ok`, черновик в связках. Прогон `20261208-085204`: пока шёл — `…/stats` `404 REPORT_NOT_READY`; после — 6 связок, основа 6 сделок (`mean_r 0.20`, нетто 1 940,90 ₽), `future-br-ma` 2 (−608,42 ₽), черновик 0: при равном приоритете 10 основа занимает инструмент, у черновика 13 из 29 сигналов отклонены `instrument-busy` (`strategy_admissions` отчёта). Сумма нетто связок = итогу (1 332,48 ₽). Вторая попытка с приоритетом черновика 20 (ревизия 42), прогон `20261208-085523`: черновик 7 сделок (`mean_r −0.32`, диапазон −1,37…+0,73, прибыльных 0,286, просадка −2,65 R, нетто −3 893,73 ₽, выходы — 86 % стоп), основа 0; детали — 7 сделок как в CSV, сумма R −2,24 = `total_r` = конец кривой. Вывод на этом периоде: `atr_trend` хуже `levels_rr`, но обе попытки `low_sample`.
  Замечание: `binding.priority` и `clusters` в статистике пусты — связка берётся из `report.json`, где их нет; у связок постановки (`HistoryRun.bindings`) они есть. Для сравнения попыток с разным приоритетом стоит дополнять связку отчёта полями связки постановки — не исправлено, ждёт решения владелицы.
- [x] 4.5 `GET /api/v1/history/{id}/report` — `_links.stats`; у прогона `running` ссылки нет.
  Проверено 08.12.2026: у `20261127-101257` и новых прогонов `…/report` → `_links.stats`, у прогона — `report` и `stats`; у идущего `20261208-085204` ни `report`, ни `stats`; у `failed` прогона (без отчёта) ссылки нет, `…/stats` — `404 REPORT_NOT_READY`. Отказы: чужая связка — `404 NOT_FOUND` «Связки 'share-sber-macd' в прогоне … нет»; `id` не по правилу (`Bad`) — `404 NOT_FOUND`; нет прогона — `404 NOT_FOUND`; без ключа — `401`. `/openapi.yaml` — `2.22.0`.
- [x] 4.6 Значения `.env` в логах робота и прогонов за день проверки не найдены (счёт совпадений скриптом).
  Проверено 08.12.2026: 16 значений `.env` (и хост `CLOUDFLARE_URL`) в 40 файлах `data/` и логах за 6 ч (логи робота, контуров, обоих прогонов, отчёты, CSV) — 0 совпадений (счёт скриптом).
