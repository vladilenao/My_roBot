Ветка `claude/add-cluster-reversal-strategy-be177a` от ветки КБ5 `claude/add-cluster-bars-feed-e87f02` (`cf474b8`), без upstream. КБ5 не архивируется и не сливается; `release/release-12` не трогается. Push, PR, слияние и архив — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`. ClusterSource, Redis и эмулятор в тестах — заглушки.

## 0. Контракт

- [x] 0.1 proposal, design, дельты `cluster-reversal-strategy`, `market-structure`, `strategy-contract`, `strategy-registry`, `binding-catalog`, `trade-management`, `execution`, `cluster-bars`, `configuration`, `control-api`, `historical-mode` — согласованы с владелицей (открытые вопросы design), закоммичены.
  Согласовано владелицей 10.12.2026 без правок: открытые вопросы — по рекомендациям design (стоп-вход в этом change; зеркало short по спецификации — DD любой силы или SU с отрицательной дельтой внизу; серия длиннее максимума — без сигнала; спред экстремума не проверяется; трасса пропуска только при сложившейся серии; проверка инструмента по базе ядра; `entry_ttl_bars = 1`).

## 1. Рыночная структура

- [x] 1.1 `src/market_structure/range.py`: `RangeParams`, `RangeWindow`, `find_range` (самое длинное окно, высота/ATR, дрейф, ADX).
- [x] 1.2 `src/market_structure/spread.py`: `SpreadClass`, `spread_classes` (медиана предыдущих баров, неизвестный класс).

## 2. Контракт стратегии и параметры

- [x] 2.1 `src/strategies/parameters.py`: схема параметров (типы, границы, выбор, `null`), проверка и дополнение значениями по умолчанию, правила связей.
- [x] 2.2 `src/strategies/contracts.py`: `EntryCondition`, `Decision.entry`, `SignalSkip`, `Decision.skip`, `Assignment.strategy_profile`; `src/part_about.py`: `StrategyAbout.entry`, возможность `cluster_extreme`.
- [x] 2.3 Реестр: `strategy_parameters(name)`, `get_strategy(name, config, parameters)`; ключ экземпляра (стратегия, ТФ, профиль, ревизия) в `TradingBot`, `LiveAnalysis`, `history/warmup.py`, `bot/indicators_view.py`, `run.py`, требованиях допуска.

## 3. Стратегия `cluster_reversal`

- [x] 3.1 `src/strategies/cluster_reversal_strategy.py`: пригодность бара, серия, экстремум (long/short), минимум/максимум серии, проторговка, спред, оценка, `min_score`; колонки `cr_*`; `required_history`.
- [x] 3.2 Решение: ориентир, `entry` (стоп, сдвиг, срок), `idea_references`, доказательство (`range`, `series_*`, `extreme`, `score`), пропуск `cluster_bar_missing`.
- [x] 3.3 `ABOUT` (`needs`, `entry = stop`, `cluster_extreme`, окна нет), `PARAMETERS` с умолчаниями design 6; `names.py`.

## 4. Справочник

- [x] 4.1 Вид профиля `strategy` в `validation.py` (проверка схемой), `model.py`, `store.py` (колонка `catalog_bindings.strategy_profile`, миграция, проверка ссылки в транзакции записи, архив профиля со ссылками).
- [x] 4.2 Проверки привязки: обязательный/пустой `strategy_profile`, ТФ из `[cluster_bars] timeframes`, `clusters = off`, бары инструмента в базе ядра при активации; отказ состава контура на брокере для входа `stop`.
- [x] 4.3 Стартовый набор: профиль `cluster_reversal` в `default-catalog.json`; одноразовый импорт профилей `strategy` на базе без них.
- [x] 4.4 Выгрузка/загрузка: `schema_version = 2`, чтение версии 1.
- [x] 4.5 Подхват ревизии: правка профиля стратегии делает привязку изменённой, кэши сбрасываются; подтверждение для «Счёта».

## 5. Вход стоп-заявкой

- [x] 5.1 `EntryOrderType.STOP`, `OpenTrade.trigger_price`, `TradePlan.entry_expires_at`; сериализация в outbox и плане, чтение старых записей.
- [x] 5.2 Менеджер: цена срабатывания по шагу до планирования, тип и срок в плане, срок входа из плана, проверка отклонения только за ценой срабатывания.
- [x] 5.3 Симулятор `journal_broker.py`: стоп-вход (open/high, срок, консервативный стоп, цели не на баре исполнения); брокер контура отклоняет `stop`.

## 6. Кластерные бары, трасса, отчёт

- [x] 6.1 `ClusterBarInputs.pending`: срок из `cluster_bar_wait_secs` профиля привязки по снимку; `[cluster_bars] timeframes` в настройках.
- [x] 6.2 Пропуск: бот передаёт HOLD со `skip` менеджеру, трасса `rejected` / `cluster_bar_missing`; счётчики пропусков и журнал живого контура.
- [x] 6.3 `report.json`/`report.txt`: `missing_decisions`, `missing_candidates`.

## 7. API 2.28.0

- [x] 7.1 Профили `strategy` в ресурсе и командах профилей; `strategy_profile` в привязках; `entry`, `needs`, `parameters` в справочнике частей; варианты конструктора; версия API и CHANGELOG.

## 8. Тесты

- [x] 8.1 `tests/unit/market_structure/`: проторговка (самое длинное окно, высота, дрейф, ADX и `null`, край ряда, нулевая высота), спред (классы, мало истории, медиана 0, бар не входит в свою медиану).
- [x] 8.2 `tests/unit/strategies/test_cluster_reversal.py`: long и short по каждой ветке экстремума (DU/DD, SD/SU с дельтой вверху/внизу и не там, дельта 0), экстремум после серии и последним баром, длина серии (мин, макс, длиннее), POC не в той половине, узкий и неизвестный спред, `spread_applies_to`, минимум серии, нет проторговки, оценка и `min_score`, `NONE`, `quality ≠ ok`, `missing` в серии и на сигнальной свече (пропуск и без пропуска), доказательство и ориентиры, детерминизм.
- [x] 8.3 Параметры: умолчания, границы, связи, незнакомый ключ; справочник (вид `strategy`, ссылки, импорт, миграция колонки, выгрузка v2/v1, ТФ, `clusters`, активация без баров, черновик, состав «Счёта»).
- [x] 8.4 Стоп-вход: менеджер (цена по шагу, срок, отклонение, рестарт), симулятор (касание, гэп, срок, активация не на сигнальной свече, стоп в баре исполнения), брокер контура (`limit-entry-required`); прежние снапшоты планов и исполнения без изменений.
- [x] 8.5 Снапшоты: `cluster_reversal` в раннере (`STRATEGY_CONFIGS`, эталон в `helper.py`), кейс `CLUSTER_SYNTH_5m` (генератор `tools/make_cluster_synth_case.py`; 5 сигналов, пропуск без бара, серия длиннее максимума, `NONE`/`gap`, SD с дельтой внизу). Реальный кейс Si 5m не сделан: API ClusterSource на 8103 требует ключ доступа — добавить в КБ9 по слову владелицы.
- [x] 8.6 API: справочник частей, профили `strategy`, `strategy_profile` привязки.
- [x] 8.7 Полный `pytest` и `ruff check src tests run.py` зелёные.

## 9. Документация

- [x] 9.1 `docs/strategies/cluster-reversal.md` (правила, параметры, доказательство), `ARCHITECTURE.md` (стратегии, `market_structure`, параметры стратегий), `docs/trade-management/signal-pipeline.md` (стоп-вход), `docs/json-schemas.md` (`plan_json`: `stop`, `entry_expires_at`), `docs/api/README.md` и `openapi.yaml` (2.28.0), CHANGELOG. Таблиц справочника в `docs/database.md` нет — не добавлялись.

## 9б. Найдено в КБ9

- [x] 9б.1 `_strategy_map()` (`src/assembly/contour.py`) не знал `cluster_reversal`: бот контура и истории молча пропускал привязку (`assignment.strategy in self._strategy_map`), предпроверка фьючерса цепочкой контрактов падала `KeyError` (500). Стратегия добавлена в карту; тест `tests/unit/assembly/test_strategy_map.py` требует, чтобы карта покрывала весь реестр стратегий (11.12.2026, ветка КБ9).

## 10. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать. Нужны КБ3 и КБ4 (ClusterSource с потоком и эмулятор с барами) — по слову владелицы.

- [ ] 10.1 Прогон истории Si 5m за месяц с черновиком на `cluster_reversal` (`min_score = 0`) и на копии `cluster_reversal_strict` (`min_score = 2`): сигналы есть, доказательства читаются, вход — стоп-заявкой по High/Low экстремума, отчёт — с пропусками.
- [ ] 10.2 Несколько сигналов из 10.1 сверены глазами с метками на экране «Кластеры» UI.
- [ ] 10.3 Эмуляция с активной привязкой (после включения потока): ожидание бара по `cluster_bar_wait_secs`, пропуск при остановленном ClusterSource.
