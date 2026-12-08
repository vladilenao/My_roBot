## ADDED Requirements

### Requirement: Статистика прогона истории
Нормативный уровень: MUST. Статистика завершённого прогона по связкам (`historical-mode`, «Статистика прогона по связкам»; показатели — `trade-stats`) ДОЛЖНА отдаваться под ключом управления:

| Маршрут | Ответ |
|---|---|
| `GET /api/v1/history/{run_id}/stats` | сводка по каждой связке прогона, без кривой и списка сделок |
| `GET /api/v1/history/{run_id}/stats/{binding_id}` | одна связка: сводка, `curve` и `closed_trades` |

- **Сводка** `HistoryRunStats`: `run` (`id` прогона), `min_trades`, `currency`, `items` — элементы `HistoryBindingStats` в порядке связок, `_links` (`self`, `run`, `report`).
- **Элемент** `HistoryBindingStats`: `id` связки, `binding` (`HistoryBinding` или `null`), `open_at_end`, показатели `TradeStats` и `_links.self` на свою связку. Детальный ответ — тот же элемент с `curve` и `closed_trades`.
- **Ссылки.** `HistoryRun._links.stats` ДОЛЖНА быть тогда же, когда `report`; `HistoryReport._links.stats` — всегда.
- **Отказы** (`application/problem+json`):
  - прогона нет или связки нет в прогоне — `404 NOT_FOUND`;
  - прогон не завершён или отчёт не записан — `404 REPORT_NOT_READY`;
  - журнал прогона не читается — `503 JOURNAL_UNAVAILABLE`, в лог — только тип исключения;
  - `binding_id` не по правилу `id` привязки — `404 NOT_FOUND`.
- Ответ НЕ ДОЛЖЕН содержать биржевые тикеры фьючерсов, пути к файлам и секреты: инструмент — короткое имя, сделка — непрозрачный `id`.
- Ресурсы введены в версии контракта `2.21.0`.

#### Scenario: Сводка завершённого прогона
- **GIVEN** прогон `20261127-101257` завершён, в отчёте шесть связок BR, сделки — у `future-br-ma` (3) и черновика `future-br-macd-wide` (5)
- **WHEN** приходит `GET /api/v1/history/20261127-101257/stats`
- **THEN** ответ `200`, в `items` шесть связок в порядке отчёта; у `future-br-macd-wide` `trades = 5`, `low_sample = true`, `_links.self.href = /api/v1/history/20261127-101257/stats/future-br-macd-wide`; полей `curve` и `closed_trades` в сводке нет

#### Scenario: Детали связки
- **WHEN** приходит `GET /api/v1/history/20261127-101257/stats/future-br-macd-wide`
- **THEN** ответ `200` со сводкой связки, `curve` из шести точек (ноль и пять сделок) и пятью сделками в `closed_trades`

#### Scenario: Прогон ещё идёт
- **WHEN** приходит `GET /api/v1/history/{id}/stats` у прогона `running`
- **THEN** ответ `404` с `code = REPORT_NOT_READY`, у прогона нет `_links.stats`

#### Scenario: Связки нет в прогоне
- **WHEN** приходит `GET /api/v1/history/{id}/stats/share-sber-macd` у прогона BR
- **THEN** ответ `404` с `code = NOT_FOUND`

#### Scenario: Ссылка из итога
- **WHEN** приходит `GET /api/v1/history/{id}/report` завершённого прогона
- **THEN** в `_links` есть `stats` на `/api/v1/history/{id}/stats`
