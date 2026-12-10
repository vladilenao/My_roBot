# Стратегия «Кластерный разворот» (`cluster_reversal`)

Этап КБ6 плана «Кластерная стратегия разворота», change `add-cluster-reversal-strategy`. Методика — урок 19
продвинутого курса (стратегии 2 и 3) и спецификация владелицы `docs/cluster-reversal-strategy.md` (база знаний),
разд. 4.

Стратегия только **входит**: стоп и выходы ведёт профиль управления привязки. Свой профиль — `cluster_exits`
(КБ7, [profiles.md](../trade-management/profiles.md#5-cluster_exits--стоп-за-экстремумом-выход-по-кластерной-метке-и-rsi)):
стоп за экстремумом, выход по кластерной метке по рынку после закрытия бара, выход по RSI лимитом по High/Low
бара пересечения. Подходит и любой существующий профиль, например `atr_trend`.

## Что откуда берётся

| Что | Источник |
|---|---|
| Метка бара (`DU1`…`SD3`, `NONE`), направление, тип, супер-бар, POC, дельта и её место | кластерный бар ClusterSource — колонки `cluster_*` кадра (КБ5) |
| High, Low, спред, проторговка, ATR(14), ADX(14), ориентир входа | свечи брокера |

Бар без кластерного бара, с `quality ≠ ok` или с меткой `NONE` — **непригодный**: он не может быть ни баром
серии, ни экстремумом.

## Правило (long; short — зеркально)

1. **Проторговка** — самое длинное окно `range_min_bars`…`range_max_bars` свечей прямо перед серией, у которого
   высота `max(High) − min(Low)` не больше `range_max_height_atr` × ATR(14), дрейф закрытий
   `|Close последней − Close первой|` не больше `range_max_drift` × высоты и, если задан `range_adx_max`,
   ADX(14) ниже порога. ATR и ADX — на последней свече окна. Модуль — `src/market_structure/range.py`.
2. **Серия** — `series_min_bars`…`series_max_bars` медвежьих (по метке) баров подряд, у каждого POC в баре
   `poc_bar_pos ≤ series_poc_max_pos` и спред не узкий. Ряд длиннее максимума сигнала **не даёт**.
3. **Спред** — `High − Low` против медианы `spread_lookback_bars` предыдущих свечей: узкий меньше
   `spread_narrow_ratio` × медианы, широкий больше `spread_wide_ratio` × медианы
   (`src/market_structure/spread.py`). Где проверяется — `spread_applies_to`: `series` (по умолчанию),
   `series_and_extremum`, `none`.
4. **Экстремум** — сигнальная свеча: **DU** любой силы или **SD** с положительной дельтой и
   `delta_peak_pos ≥ delta_top_threshold`. Его Low (свеча брокера) — не выше минимума серии. Если экстремум
   сам подходит как бар серии (SD с POC внизу), он **последний бар серии**.
5. **Оценка** — по баллу за: POC опускается от бара к бару по всей серии; все бары серии тормозные (SD);
   экстремум — супер-бар. Сигнал — при оценке не ниже `min_score`.
6. **Вход** — buy-stop от High экстремума + `entry_offset_ticks` шагов цены; заявка живёт `entry_ttl_bars`
   свечей после закрытия экстремума. Цену заявки по шагу цены считает менеджер сделок.

| | long | short |
|---|---|---|
| Серия | медвежьи бары, POC в нижней половине | бычьи бары, `poc_bar_pos ≥ 1 − series_poc_max_pos` |
| Экстремум | DU любой силы или SD с дельтой > 0 вверху | DD любой силы или SU с дельтой < 0 внизу (`delta_peak_pos ≤ 1 − delta_top_threshold`) |
| Крайняя цена | Low экстремума ≤ минимума серии | High экстремума ≥ максимума серии |
| Вход | buy-stop от High | sell-stop от Low |

## Параметры

Хранятся в справочнике робота профилем вида `strategy` (тип `cluster_reversal`); привязка ссылается на профиль
полем `strategy_profile`. Строгий и мягкий варианты — две копии профиля. Стартовый профиль `cluster_reversal`:

| Параметр | По умолчанию | Допустимо |
|---|---|---|
| `range_min_bars` / `range_max_bars` | 4 / 12 | 2…50 / `range_min_bars`…100 |
| `range_max_height_atr` | 2.0 | > 0, ≤ 20 |
| `range_max_drift` | 0.5 | 0…1 |
| `range_adx_max` | `null` (не проверять) | `null` или 1…100 |
| `series_min_bars` / `series_max_bars` | 2 / 5 | 2…10 / `series_min_bars`…10 |
| `series_poc_max_pos` | 0.5 | > 0, ≤ 1 |
| `delta_top_threshold` | 0.5 | 0…1 |
| `spread_lookback_bars` | 50 | 5…500 |
| `spread_narrow_ratio` / `spread_wide_ratio` | 0.7 / 1.3 | > 0, narrow < wide ≤ 10 |
| `spread_applies_to` | `series` | `series`, `series_and_extremum`, `none` |
| `min_score` | 0 | 0…3 |
| `entry_offset_ticks` | 0 | 0…100 |
| `entry_ttl_bars` | 1 | 1…20 |
| `cluster_bar_wait_secs` | 20 | 0…120 — сколько живой цикл ждёт кластерный бар после закрытия свечи |

## Привязка

- ТФ — только из `[cluster_bars] timeframes` (по умолчанию 5m, 15m, 1h: их строит ClusterSource).
- Кластерный фильтр `clusters` — только `off`: кластеры уже учтены стратегией.
- Активировать привязку можно, если в базе кластерных баров ядра за последние 3 суток есть бары её инструмента и
  ТФ; черновик для прогонов истории — без этой проверки (там покрытие проверяет предпроверка эмулятора).
- В контур на брокере (Т-Инвест, Финам) привязку не включить: стоп-вход на брокере пока не поддержан. Торгует в
  эмуляции и истории.

## Доказательство и трасса

На сигнале в `Decision.evidence` — условия `range`, `series_1`…`series_n`, `extreme`, `score`: у каждого бара
серии и экстремума метка, ревизия (`preliminary`/`final`) и `cluster_event_id` — по нему строку бара можно
прочесть в `cluster-bars.sqlite3` и после прихода ревизии `final`. Ориентиры для профиля выхода —
`Decision.idea_references` (возможность `cluster_extreme`): `extreme_high`, `extreme_low`, `extreme_time`,
`series_high`, `series_low`, `entry_level`, `valid_until`, `score`, `cluster_event_id`.

Если у сигнальной свечи нет кластерного бара, а проторговка и серия перед ней сложились, решение — HOLD с
пропуском `cluster_bar_missing`: менеджер пишет трассу `strategy.cluster_reversal.signal` с итогом `REJECTED`.
Каждая сигнальная свеча без бара считается: в `report.json` прогона — `cluster_bars.bindings[].missing_decisions`
и `missing_candidates`, в живом контуре — `WARNING` в начале серии пропусков и `INFO`, когда бары снова есть.

## Тесты

`tests/unit/strategies/test_cluster_reversal.py`, `tests/unit/market_structure/test_range_spread.py`, снапшот-кейс
`tests/snapshot/data/CLUSTER_SYNTH_5m` (генератор — `tools/make_cluster_synth_case.py`).
