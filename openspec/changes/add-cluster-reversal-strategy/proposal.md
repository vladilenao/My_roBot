## Why

Этап КБ6 плана «Кластерная стратегия разворота» (`~/obsidian notes/knowledge-base/trading-system-docs/backlog/cluster-reversal-plan.md`; спецификация — `docs/cluster-reversal-strategy.md` там же, разд. 1, 4, 7, 9). КБ5 (`add-cluster-bars-feed`) довёз до кадра стратегии метки каждого закрытого бара ClusterSource (колонки `cluster_*`), но стратегии, которая по ним решает, нет. Владелица проверила разметку `bars-v1` на экране UI (КБ2) — метки верны, можно строить вход.

Стратегия по уроку курса (стратегии 2 и 3 урока 19): после проторговки серия из 2–5 баров со смещённым объёмом, затем бар-экстремум с признаками остановки, вход стоп-заявкой по High (long) или Low (short) экстремума. Сейчас у робота нет ни детектора проторговки, ни класса спреда, ни входа стоп-заявкой, ни параметров стратегии в справочнике — всё это нужно, чтобы прогнать строгий и мягкий варианты на истории (цель этапа).

## What Changes

- **Детектор проторговки** в `market_structure` (`range.py`): самое длинное окно `range_min_bars`…`range_max_bars` перед серией с высотой ≤ `range_max_height_atr` × ATR(14), дрейфом закрытий ≤ `range_max_drift` × высоты и, если задано, ADX(14) < `range_adx_max`. Только по свечам брокера.
- **Класс спреда** (`market_structure/spread.py`): `High − Low` бара против медианы `spread_lookback_bars` предыдущих баров того же ряда — узкий / средний / широкий.
- **Стратегия `cluster_reversal`** (`src/strategies/cluster_reversal_strategy.py`), long и short зеркально: проторговка → серия из `series_min_bars`…`series_max_bars` баров по направлению с POC (`poc_bar_pos`) в нужной половине и не узким спредом → бар-экстремум (long: DU любой силы или SD с положительной дельтой, `delta_peak_pos ≥ delta_top_threshold`; short: DD любой силы или SU с отрицательной дельтой, `delta_peak_pos ≤ 1 − delta_top_threshold`) с минимумом (максимумом) серии. Оценка по трём желательным условиям и порог `min_score`. Бары без кластерного бара, с `quality ≠ ok` или меткой `NONE` в серию и в экстремум не входят. Признаки бара — из ClusterSource, все цены — из свечей брокера.
- **Вход стоп-заявкой.** Событие стратегии несёт условие входа: стоп-заявка от High (Low) экстремума со сдвигом `entry_offset_ticks` и сроком `entry_ttl_bars` баров. Новый тип входа `stop` в плане и команде, исполнение в свечном симуляторе (эмуляция и история). Контур на брокере стоп-входы пока не принимает: привязку с таким входом в него не включить.
- **Параметры стратегии в справочнике** — третий вид профиля `strategy` (как профили управления и фильтры: имя, тип = стратегия, параметры, ревизия, архив); привязка ссылается на него новым полем `strategy_profile`. Стартовый профиль `cluster_reversal` со значениями разд. 4.6 спецификации; проверки значений и связей между ними.
- **Потребность и проверки привязки:** `ABOUT.needs = {"cluster_bars"}`; привязку этой стратегии нельзя создать на ТФ, для которого ClusterSource не строит бары (`[cluster_bars] timeframes`), и включить в работу на инструменте, по которому бары в ядро не приходят; кластерный фильтр `clusters-v1` для неё только `off`.
- **Ожидание кластерного бара** берётся из параметра стратегии `cluster_bar_wait_secs` привязки (раньше — только `[cluster_bars] wait_secs`).
- **Доказательства и трасса:** в `Decision.evidence` — проторговка, каждый бар серии и экстремум с меткой, ревизией и `cluster_event_id`, оценка; ориентиры экстремума в `Decision.idea_references` (новая возможность `cluster_extreme` — для профиля `cluster_exits` КБ7). Нет кластерного бара на сигнальной свече при сложившихся проторговке и серии — трасса пропуска с причиной `cluster_bar_missing`; число таких пропусков — в отчёте прогона.
- **API робота 2.28.0:** профили вида `strategy`, поле привязки `strategy_profile`, в справочнике частей у стратегии — параметры (схема со значениями по умолчанию и границами), потребности и способ входа.

## Capabilities

### New Capabilities

- `cluster-reversal-strategy`: правила стратегии `cluster_reversal` — проторговка, серия, экстремум, оценка, вход, доказательство, пропуск без бара.

### Modified Capabilities

- `market-structure`: детектор проторговки и класс спреда.
- `strategy-contract`: условие входа в событии стратегии; параметры стратегии; доказательство `cluster_reversal` и решение-пропуск.
- `strategy-registry`: в описании стратегии — способ входа; возможность `cluster_extreme`.
- `binding-catalog`: вид профиля `strategy`, поле привязки `strategy_profile`, проверки привязки стратегии кластерных баров.
- `trade-management`: план входа стоп-заявкой со сроком.
- `execution`: исполнение стоп-входа в свечной симуляции; отказ стоп-входа брокером контура.
- `cluster-bars`: срок ожидания бара из параметров стратегии привязки.
- `configuration`: `[cluster_bars] timeframes`.
- `control-api`: профили `strategy`, поле `strategy_profile`, параметры стратегии в справочнике частей; версия 2.28.0.
- `historical-mode`: пропуски `cluster_bar_missing` в отчёте прогона.

## Impact

- Код: новые `src/market_structure/range.py`, `src/market_structure/spread.py`, `src/strategies/cluster_reversal_strategy.py`, `src/strategies/parameters.py` (схема параметров стратегии); `src/part_about.py` (`entry`, `cluster_extreme`), `src/strategies/contracts.py` (`EntryCondition`, `Decision.entry`, `Decision.skip`, `Assignment.strategy_profile`), `src/strategies/registry.py`, `names.py`; `src/catalog/*` (вид `strategy`, поле привязки, миграция `catalog_bindings`, проверки, стартовый набор, выгрузка), `default-catalog.json`; `src/bot/trading_bot.py`, `live_analysis.py`, `catalog_view.py`, `catalog_commands.py`, `src/history/warmup.py`, `src/bot/indicators_view.py`, `run.py` (экземпляр стратегии по параметрам привязки); `src/trade_management/actions.py`, `models.py`, `manager.py`, `profiles/base.py` (вход `stop`); `src/broker/journal_broker.py` (симуляция стоп-входа); `src/clusters/bars_view.py`, `settings.py` (срок ожидания, ТФ); `src/history/report.py`; версия API.
- Данные: `core.sqlite3` — колонка `catalog_bindings.strategy_profile` (NULL у прежних привязок) и профили вида `strategy`; `trades.sqlite3` — новые необязательные поля плана и команды входа (тип `stop`, цена срабатывания, срок), прежние записи читаются как раньше. Файл выгрузки справочника — `schema_version` 2 (версия 1 загружается).
- Торговля: прежние стратегии, их снапшоты и планы не меняются; вход `stop` — только у стратегий, которые его объявили.
- Зависимости: КБ5 (`add-cluster-bars-feed`, не архивирован) — эта ветка `claude/add-cluster-reversal-strategy-be177a` от его ветки; дельта `cluster-bars` опирается на требование КБ5, поэтому архивировать КБ6 — после КБ5. ClusterSource и эмулятор с барами нужны для ручных проверок, не для тестов.
- `release/release-12` не трогается.
