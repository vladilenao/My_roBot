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

ПРОМ 8101 не трогать; полный робот на копиях баз не запускать. Робот 8102 сейчас на `feature/finam-compare` — для проверки его нужно перевести на эту ветку (или проверить на копии папки прогонов без торговли, см. 4.1).

- [ ] 4.1 `GET /api/v1/history/20261127-101257/stats` (прогон К4 с черновиком `future-br-macd-wide`): шесть связок в порядке отчёта, у `future-br-ma` — 3 сделки, у черновика — 5, `low_sample = true`; остальные — 0 сделок.
- [ ] 4.2 `GET …/stats/future-br-macd-wide`: `closed_trades` — те же 5 сделок, что в `trade_summary.csv` прогона (R, причины); сумма R = `total_r`; кривая из 6 точек.
- [ ] 4.3 `GET /api/v1/history/20261123-090711/stats` (BR, 314 сделок, в отчёте нет `bindings`): `future-br-macd` — 260 сделок, `low_sample = false`; `binding` — из связок постановки прогона, если они сохранены, иначе `null`; ответ меньше 2 с, повторный — быстрее.
- [ ] 4.4 Новый прогон BR с черновиком (копия торгующей привязки с другим профилем выхода): пока идёт — `404 REPORT_NOT_READY`; после — статистика основы и черновика рядом.
- [ ] 4.5 `GET /api/v1/history/{id}/report` — `_links.stats`; у прогона `running` ссылки нет.
- [ ] 4.6 Значения `.env` в логах робота и прогонов за день проверки не найдены (счёт совпадений скриптом).
