## Context

- **Источник в реальном времени** — SPEC-0018 ClusterSource (согласована 10.12, код в `claude/spec-0018-cluster-bars-stream-8c56db`, поток выключен флагом `bars.stream.enabled`). Redis Stream `cluster.bars`, конверт `cluster.events` (`category = event_type = cluster_bar`), плоские поля `ticker`, `secid`, `uid` (нет поля — `uid` неизвестен), `timeframe`, `open_time`, `revision`, `classifier_version`, `timestamp` (закрытие бара), `published_at` и поле `bar` — JSON объекта `ClusterBar` (OpenAPI `cluster-source-read` 1.1.0, вместе с `_links`). `event_id` детерминирован: sha256 от ключа бара, ревизии и версии классификатора. На бар — не больше одной записи каждой ревизии; `preliminary` — через 3–15 с после закрытия (цель p95 ≤ 10 с), `final` — через ~17–18 мин; бар, уже `final` к первой сборке (догон после простоя), получает только `final`; `preliminary` может прийти после `final` при догоне. Таймфреймы — `bars.timeframes` (`5m`, `15m`, `1h`; `1m` допустим контрактом). Бар без сделок не публикуется (как у свечей брокера); бар без `secid` не публикуется. Поток хранится 7 суток. Объём — ≈ 32 тыс. записей в сутки (56 инструментов × 3 ТФ × 2 ревизии).
- **Бары конкретных контрактов** — SPEC-0019 ClusterSource (Т-1, согласована 10.12, ветка `claude/spec-0019-contract-bars-24606e`, контракт 1.2.0, не слита). Фьючерс с хранилищами контрактов публикуется в `cluster.bars` **только из хранилищ контрактов**: `ticker` = `instrument` = `secid` = код контракта (`SiH7`), `uid` — UID этого контракта (сохраняется и у истёкших); `Si_CONTINUOUS` в поток больше не попадает, на один `uid` — одна запись ревизии (G-4). Хранилище контракта ведёт бары весь срок, пока контракт среди ближайших, поэтому бары есть у контракта робота и в окне ролла, и у следующего контракта для прогрева. Эмулятор (КБ4) импортирует ключи контрактов, робот спрашивает `GET /api/v1/cluster-bars?instrument_id=<uid контракта>`. Акции — как в SPEC-0018. Дни до 08.08.2026 — вне SPEC-0019.
- **Источник в истории** — эмулятор, КБ4 (`claude/cluster-bars-import-91b3f4`, `docs/cluster-bars-import-design.md`): `GET /api/v1/cluster-bars?instrument_id=<uid>&interval&classifier_version&from&to&snapshot_generation&limit&cursor` — бары `ClusterBar` без `_links` по возрастанию `open_time`, постранично; `GET /api/v1/cluster-bars/coverage` — `imported` (окна импорта), `first_bar`, `last_bar`, `count`, `final_through`, `preliminary`, `quality_not_ok`, `labels_none`, `trading_days`; `classifier_version` обязателен, версии не смешиваются. `POST /api/v1/market-import/sync` получил объект `cluster_bars` (`enabled`, `synchronized`, пары); недоступный ClusterSource синхронизацию не проваливает.
- **Образец у робота** — кластерный фильтр (`cluster-filter`): `ClusterEventsConsumer` (группа, сначала свои pending, `XACK` после записи, пересоздание пропавшей группы, растущая пауза до 60 с), `ClusterEventStore` (`cluster-events.sqlite3`, WAL, соединение на вызов, режим только чтения для процесса контура). Читатель Redis — ядро (`LiveCore.start_clusters`), контур открывает файл ядра только на чтение (`FeedMarketServices.cluster_gate`). История сейчас копирует боевое хранилище событий и догружает поток из **живого** Redis — для баров так нельзя (спецификация, разд. 6).
- **Где контур берёт данные** — порт `MarketServices` (`src/assembly/services.py`): ядро (`LiveCore`), процесс контура (`FeedMarketServices`), история (`HistoricalMarketServices`). Фильтры получают свои поставщики при сборке контура (`HtfFrameProvider` → `install_filters`).
- **Как считается стратегия** — `Strategy.compute(df)` → `decide(ta, timeframe)`; экземпляр один на пару (стратегия, ТФ) и обслуживает все инструменты, инструмента стратегия не знает. Живой цикл — `LiveAnalysis.step()` (`src/bot/live_analysis.py`): по каждой привязке и инструменту курсор последнего посчитанного бара; если вход ещё не готов (барьер минутного исполнения), курсор не двигается, цикл идёт к следующей паре и просыпается по `next_wakeup()` или изменению данных. История — `TradingBot._tick` → `_process` → `_analyze`.

## Goals / Non-Goals

**Goals (КБ5):** контур и прогон истории видят кластерный бар каждого закрытого бара привязки — с честным «нет / preliminary / final» — одним интерфейсом; живой тик не стоит в ожидании бара; история берёт бары только у эмулятора по снимку.

**Non-Goals:**

- стратегия `cluster_reversal`, её параметры, трасса и причина `cluster_bar_missing` — КБ6; профиль `cluster_exits` и выходы по меткам — КБ7;
- проверка справочником, что ClusterSource строит бары для инструмента и ТФ привязки, — КБ6;
- показ баров в API робота и UI (ресурс, блок в `GET /api/v1/core`, поле `needs` в справочнике частей) — по решению владелицы (открытый вопрос 2);
- перевод кластерного фильтра `clusters-v1` в истории на эмулятор — он по-прежнему догружает `cluster.events` из живого Redis (открытый вопрос 4);
- склейка баров нескольких контрактов в один ряд — цепочку строит робот по своим контрактам, бары берутся по `uid` каждого.

## Decisions

### 1. Отдельная база `cluster-bars.sqlite3` рядом с `cluster-events.sqlite3`

Ядро хранит бары в новом файле в каталоге данных (там же, где `cluster-events.sqlite3`), не в нём:

- **Объём и срок разные.** Событий — сотни в день, хранятся бессрочно, история копирует файл целиком (`copy_store`). Баров — ≈ 32 тыс. в день, хранятся `retention_days`, история их не копирует. В одном файле чистка баров шла бы под тем же lock записи, что события, а копия для истории тащила бы сотни мегабайт баров.
- **Отказ одного не останавливает другое.** Два потока — два потребителя и две базы; так же решил ClusterSource (`_bars.sqlite3` отдельно от `_signals.sqlite3`).
- **Не рыночная база.** `market-data.sqlite3` — свечи брокера, лента `changes` и курсоры контуров; кластерный бар — внешний факт со своим ключом и ревизиями, в ленту `changes` его класть незачем: контур читает файл напрямую, как события кластеров (`add-contour-process`, D7).

Схема (`user_version = 1`), WAL, соединение на вызов, как `ClusterEventStore`:

```text
cluster_bar_revisions        — одна строка на ревизию бара, только добавление и чистка по сроку
  event_id            TEXT PRIMARY KEY      ключ идемпотентности (SPEC-0018 G-4)
  bar_key             TEXT NOT NULL         ключ инструмента у робота: 'uid:<uid>', без uid — 'secid:<secid>'
  secid               TEXT NOT NULL         тикер биржи дня бара (у фьючерса — код контракта)
  uid                 TEXT NULL             instrument_uid; NULL — ClusterSource его не знает
  source_ticker       TEXT NOT NULL         ключ хранения ClusterSource (SBER, SiH7; до SPEC-0019 — Si_CONTINUOUS); только для справки
  timeframe           TEXT NOT NULL
  open_time           TEXT NOT NULL         UTC 'YYYY-MM-DDTHH:MM:SS.ffffffZ'
  classifier_version  TEXT NOT NULL
  revision            TEXT NOT NULL         preliminary | final
  published_at        TEXT NOT NULL         Redis TIME у ClusterSource
  received_at         TEXT NOT NULL         момент записи в базу ядра
  quality, label, kind, direction, grade, none_reason, super, gap_levels,
  open, high, low, close, volume, delta, level_step,
  poc_price, poc_body_pos, poc_bar_pos, delta_effect, delta_peak_pos  — колонки ClusterBar
  quality_reasons     TEXT NOT NULL         JSON-массив
  UNIQUE (bar_key, timeframe, open_time, classifier_version, revision)
  INDEX (uid, timeframe, open_time), INDEX (secid, timeframe, open_time), INDEX (open_time)
consumer_state (key, value)  — last_stream_id, last_read_at, last_pruned_at
```

Поля бара — колонками, а не JSON записи: строка ≈ 250 байт вместо ≈ 1,2 КБ, 14 суток ≈ 110 МБ. `_links` не хранятся. Колонки повторяют `ClusterBar` 1:1, чтобы порт отдавал тот же объект, что эмулятор.

### 2. Ревизии: обе хранятся, чтение — лучшая известная к моменту

Ключ бара у робота — `(uid, иначе secid) + timeframe + open_time + classifier_version` (контракт AsyncAPI 1.2.0, SPEC-0019 G-4). В базе ключ строки — `bar_key + timeframe + open_time + classifier_version + revision`, где `bar_key` — `uid`, а у бара без `uid` — `secid`. Ключ хранения ClusterSource (`ticker`) в ключ **не входит** и бары по нему не фильтруются: у фьючерса он с SPEC-0019 — код контракта (`SiH7`), раньше был `Si_CONTINUOUS`; запись того же контракта из старого непрерывного ряда и из хранилища контракта (другой `event_id`) — один бар, вторая отбрасывается по уникальности. `uid` и `secid` — колонки с индексами для поиска.

- `preliminary` и `final` одного бара — **две строки**. `final` не перезаписывает `preliminary`: решение, принятое по `preliminary`, остаётся объяснимым — в трассе КБ6 записываются `event_id`, ревизия и метка бара, и строку с этим `event_id` можно прочесть и после прихода `final`.
- Чтение берёт `final`, если она есть, иначе `preliminary`. С параметром `as_of` — только строки с `received_at ≤ as_of`: «что контур мог видеть в тот момент» (для разбора решений и тестов).
- `preliminary`, пришедшая после `final` (догон), записывается как факт, но `final` не вытесняет.
- Повтор доставки с тем же `event_id` — `INSERT OR IGNORE`, строка одна, запись подтверждается (`XACK`).
- Запись с неразборчивым `bar`, несовпадением плоских полей и `bar` или без `secid` пропускается (подтверждается, в лог — `WARNING` не чаще раза в минуту с числом пропущенных, без содержимого) — как пропуск у `ClusterEventStore.write`.
- Бары **всех** версий классификатора сохраняются; порт читает только `classifier_version` из настроек. Пришла другая версия — `WARNING` раз в сутки «ClusterSource публикует bars-v2, робот читает bars-v1».

### 3. Приём: тот же потребитель, свой поток и свой поток выполнения

`ClusterEventsConsumer` становится общим: хранилище с методами `write(entries, received_at)`, `set_state`, `state` и имя потока выполнения (`cluster-events` / `cluster-bars`) — параметры. Механика прежняя: `XGROUP CREATE cluster.bars robot-v1 0 MKSTREAM`, сначала свои pending с `0`, затем `>` с `BLOCK 5000`, `XACK` после фиксации пачки, `NOGROUP` → пересоздать группу, ошибка Redis — растущая пауза до 60 с, торговля не останавливается. Подключение — `[market_structure]` + `MARKET_STRUCTURE_REDIS_PASSWORD` (`core._cluster_redis`), пароль не выводится.

Чистка — в том же потоке выполнения, не чаще раза в час: удаляются ревизии с `open_time` старше `retention_days` суток. `last_read_at` пишется в `consumer_state` после каждого чтения — по нему порт отличает «ClusterSource или Redis молчит» от «бара нет».

Ядро запускает потребителя в `run_contour` рядом с `start_clusters`, **только при `[cluster_bars] enabled = true`**, и останавливает в `close()`. Не от потребностей привязок, как у фильтра: стратегии, которой нужны бары, в КБ5 нет, а копить бары до КБ6 полезно (эмуляция КБ6 начнётся с готовой историей недели); включение — решение владелицы, как `bars.stream.enabled` у ClusterSource.

### 4. Порт `ClusterBarsView`

```python
class ClusterBarState(str, Enum):
    MISSING = "missing"            # бара нет (не пришёл, не публиковался, нет потока)
    PRELIMINARY = "preliminary"
    FINAL = "final"

@dataclass(frozen=True)
class ClusterBar:                  # поля ClusterBar 1:1 + служебные
    secid: str; uid: str | None; source_ticker: str
    timeframe: str; open_time: datetime  # aware UTC
    revision: str; quality: str; quality_reasons: tuple[str, ...]; classifier_version: str
    open: float; high: float; low: float; close: float; volume: int; delta: int; level_step: float
    poc_price: float | None; poc_body_pos: float | None; poc_bar_pos: float | None
    label: str; kind: str | None; direction: str | None; grade: int | None; none_reason: str | None
    gap_levels: int | None; super: bool; delta_effect: str | None; delta_peak_pos: float | None
    event_id: str | None           # у бара из потока; у бара эмулятора — None
    received_at: datetime | None   # у бара из потока

@dataclass(frozen=True)
class ClusterBarLookup:
    state: ClusterBarState
    bar: ClusterBar | None
    matched_by: str | None         # "uid" | "secid" | None

class ClusterBarsView(Protocol):
    classifier_version: str
    def bar(self, instrument, timeframe: str, open_time, *, as_of=None) -> ClusterBarLookup: ...
    def bars(self, instrument, timeframe: str, start, end, *, as_of=None) -> dict[datetime, ClusterBar]: ...
    def last_read_at(self) -> datetime | None: ...   # история — None
```

- **Поиск инструмента.** Робот знает `uid` инструмента — через тот же резолвер, что кластерный фильтр (`data_cache.pair_uid`: у live-выбора карточки без `uid`). Сначала строки с этим `uid` (`matched_by = "uid"`); не нашлось — строки с `secid = instrument.ticker` и `uid IS NULL` (`"secid"`). Строка с тем же `secid`, но **другим** `uid` не берётся: это другой выпуск (тикер повторился) — эмулятор так же не угадывает. Робот `uid` не знает — поиск только по `secid`. У фьючерса `ticker` — код контракта (`SiZ6`), как `secid` у ClusterSource.
- **`bars()`** — ряд лучших ревизий по `open_time` в `[start, end]` одним запросом (для серии и проторговки КБ6), ключ — `open_time`.
- **Реализации:**
  - `StoreClusterBarsView` — по `cluster-bars.sqlite3`. Ядро — на своей базе; процесс контура — на файле ядра в режиме только чтения (`mode=ro`); файла ещё нет — `missing` без ошибки (как `_or_empty` у событий).
  - `EmulatorClusterBarsView` — история (решение 7).
  - `NoClusterBarsView` — без секции/потока и для тестов: всегда `missing`.
- **Подключение.** `MarketServices` получает `cluster_bars(self) -> ClusterBarsView`: `LiveCore` и `FeedMarketServices` — база ядра (при `enabled = false` — `NoClusterBarsView`, файл не открывается), `HistoricalMarketServices` — эмулятор. `TradingContour.build()` берёт порт у служб, как `htf_provider` у кэша, и передаёт его в крючок привязки (решение 5). `TradingBot` о порте не знает.

### 5. Метки бара — колонками кадра стратегии

Стратегия не знает инструмента: экземпляр общий для пары (стратегия, ТФ), `decide(ta, timeframe)` получает только кадр. Варианты доставки бара в стратегию:

| Вариант | Почему нет / да |
|---|---|
| Порт в стратегию через фабрику, инструмент — новым аргументом `decide` | Меняет контракт `Strategy` для всех стратегий, стратегия становится не чистой (ходит в базу), снапшот-тесты по `candles.csv` для неё невозможны |
| Стратегия ждёт и читает сама | Ожидание в стратегии блокирует тик; повтор решения по тому же бару стратегия устроить не может — анализ ТФ идёт только по готовой свече |
| **Контур дописывает в кадр колонки бара (выбрано)** | Стратегия остаётся функцией кадра: одинаково в живом цикле, истории и снапшот-тестах (кейс — `candles.csv` с колонками `cluster_*`); `TradingBot` знает только общий крючок |

**Крючок привязки** `BindingInputs` (общий, без слова «кластер» в `TradingBot`): `enrich(instrument, binding, frame, as_of) -> frame` и `pending(instrument, binding, close, now) -> datetime | None`. `TradingBot(binding_inputs=None)` вызывает `enrich` перед `strategy.compute` в обоих путях — живом (`LiveAnalysis._calculate`) и историческом (`_analyze`); `None` — кадр как есть. Контур собирает `ClusterBarInputs(view, settings, needs)`:

- `enrich` — только для привязок, чья стратегия объявила `cluster_bars` (решение 8); иначе кадр возвращается тем же объектом. Одним запросом `bars()` за окно кадра добавляются колонки `cluster_state` (`missing` / `preliminary` / `final`) и `cluster_<поле>` для каждого поля `ClusterBar` (`cluster_label`, `cluster_kind`, `cluster_direction`, `cluster_grade`, `cluster_super`, `cluster_gap_levels`, `cluster_delta`, `cluster_delta_effect`, `cluster_delta_peak_pos`, `cluster_poc_price`, `cluster_poc_body_pos`, `cluster_poc_bar_pos`, `cluster_quality`, `cluster_none_reason`, `cluster_revision`, `cluster_classifier_version`, `cluster_event_id`, …); у свечи без бара — `missing` и пустые значения. Сопоставление — по `open_time` свечи (сетка одна: UTC от эпохи, SPEC-0017 G-4). Кадр копируется — общий кадр кэша не меняется.
- **Без заглядывания вперёд:** колонки заполняются только для баров с `open_time + tf ≤ as_of`; `as_of` — «сейчас» таймлайна (в истории — виртуальные часы).
- Сопровождение и фильтры получают кадр без колонок; профилю `cluster_exits` (КБ7) крючок для кадров сопровождения добавит КБ7.

### 6. Ожидание бара — удержание пары в живом цикле, не тика

Кластерный бар приходит через 3–15 с после закрытия, свеча брокера — обычно раньше. Ждать внутри тика нельзя: цикл идёт по инструментам подряд, и 20 с ожидания одной пары задержали бы защиту и сопровождение всех остальных.

Решение — то же устройство, что барьер минутного исполнения: в `LiveAnalysis.step()` перед расчётом **текущего** бара привязки (`stamp` — последняя свеча и `current`) вызывается `binding_inputs.pending(instrument, binding, close, now)`. `ClusterBarInputs.pending` возвращает срок `close + wait_secs`, если стратегия привязки объявила `cluster_bars`, поток включён, бара `(инструмент, ТФ, close − tf)` ещё нет и срок не прошёл; иначе `None`. Пока срок есть:

- курсор привязки не двигается, расчёт пары откладывается (`break`, как при барьере исполнения); защита, сопровождение и другие пары идут в этом же шаге;
- срок попадает в `next_wakeup()` — цикл проснётся не позже него, а при опросе (`tick_poll_secs`) проверит бар раньше;
- пришёл бар или прошёл срок — расчёт идёт; не пришёл — стратегия видит `cluster_state = missing` у последней свечи (КБ6: вход не делается, причина `cluster_bar_missing`).

Старые бары (стартовый обзор, догон) не ждут: срок у них уже прошёл. Поток выключен — не ждём вовсе (бар не придёт). В истории `pending` не вызывается: бар эмулятора доступен на закрытии.

Срок ожидания отсчитывается **от закрытия свечи**, а не от момента тика: опоздание свечи брокера не продлевает ожидание. По умолчанию `wait_secs = 20` (SPEC-0018 G-6: ≤ 15 с всегда, запас ≥ 5 с). Если КБ6 сделает срок параметром стратегии (`cluster_bar_wait_secs`, спецификация п. 4.6), `pending` возьмёт его из параметров привязки, а значение секции останется умолчанием.

### 7. История: бары эмулятора по снимку

`HistoricalMarketServices.cluster_bars()` → `EmulatorClusterBarsView(provider, classifier_version, clock, start, end)`:

- первый запрос пары (UID, ТФ) загружает бары за `[начало прогона − запас, конец прогона]` через `HistoricalClient.cluster_bars()` — все страницы по `next_cursor`, с `snapshot_generation` провайдера (тот же номер, что у свечей) и `classifier_version`; дальше — из памяти. Запас — глубина расчёта (`ANALYSIS_DEPTH`) баров ТФ, как у свечей;
- ответ с другим `snapshot_generation` или `classifier_version` — `EmulatorError` (`SNAPSHOT_MISMATCH` / `CLASSIFIER_MISMATCH`), прогон падает с понятной причиной, как при расхождении снимка расписаний;
- бар виден, только если `open_time + tf ≤` виртуального «сейчас»; ожидания нет; ревизия — как в снимке (обычно `final`; поздние дни снимка могут быть `preliminary`, о чём предупреждает предпроверка);
- живой Redis и база ядра в истории **не открываются**;
- UID — у инструмента прогона: у фьючерса цепочки — UID контракта участка (эмулятор сопоставил бары с карточкой).

`HistoricalClient` получает `cluster_bars(instrument_id, timeframe, classifier_version, from_, to)` и `cluster_bars_coverage(...)` — по образцу `get_all_candles` и `coverage`.

### 8. Потребность стратегии — `ABOUT.needs`

Потребность объявляет класс стратегии в описании: `StrategyAbout.needs: frozenset[str]` — данные сверх свечей брокера; допустимые значения — `STRATEGY_NEEDS = {"cluster_bars": "кластерные бары ClusterSource"}`, неизвестное значение — отказ регистрации (как `capabilities`). `registry.strategy_needs(name)`.

Отличие от `capabilities`: возможности — что стратегия **даёт** профилю выхода (`pattern_context`), потребности — что ей **нужно** от данных. Отдельное поле, чтобы не смешивать проверки профилей и данных.

Пары с потребностью — `cluster_bar_pairs(instruments, share, future)`: (инструмент, ТФ привязки) у привязок, чья стратегия объявила `cluster_bars`. По ним: живой цикл ждёт бар (решение 6), история загружает бары, предпроверка смотрит покрытие (решение 9). Ядро в КБ5 потребности не использует (решение 3). В справочник частей (`GET /api/v1/catalog/parts`) поле не выводится — открытый вопрос 2.

### 9. Предпроверка истории и отчёт

Для каждой пары с потребностью (у цепочки — для контракта каждого участка на его участке) предпроверка — та же функция для процесса прогона и `POST /api/v1/history/preflight` (`_history_check`) — спрашивает `GET /api/v1/cluster-bars/coverage` на снимке прогона, `classifier_version` из настроек, `from`/`to` = период (участок):

| Ответ | Итог |
|---|---|
| Запрос не удался (эмулятор без КБ4 — `404`, другой отказ) | проблема: «кластерные бары: эмулятор не отдал покрытие (код)» |
| `cs_instruments` пуст или `count = 0` | проблема: «кластерных баров нет: <имя> <ТФ> (bars-v1)» |
| Период не внутри объединения `imported` | проблема: «кластерные бары не импортированы с … по …» |
| `final_through` раньше конца периода | заметка: «после … бары preliminary — живая торговля видела бы preliminary, история видит то, что в снимке» |
| `quality_not_ok`, `labels_none` > 0 | заметка с долями от `count` |

Проблема делает прогон невозможным — как неполные свечи: стратегия без баров не вошла бы ни разу, и прогон выглядел бы как «стратегия молчит». У пар без потребности покрытие не проверяется — нынешние прогоны не меняются. Запас прогрева до начала периода не проверяется: недостающие ранние бары затронут только первые сигналы (решение КБ6, если окажется важным).

`report.json` получает блок `cluster_bars`: `classifier_version`, `snapshot_generation`, по паре — `count`, `final_through`, `preliminary`, `quality_not_ok`, `labels_none`; в `report.txt` — строка на пару. Через API отчёта (`GET /api/v1/history/{run}/report`) блок не отдаётся — API не меняется.

### 10. Настройки `[cluster_bars]`

| Ключ | Тип | По умолчанию | Зачем |
|---|---|---|---|
| `enabled` | bool | `false` | ядро читает поток; без него — ни Redis, ни файла |
| `stream` | непустая строка | `cluster.bars` | имя потока |
| `consumer_group` | `^[a-z0-9][a-z0-9-]{0,62}$` | `robot-v1` | группа ядра |
| `classifier_version` | непустая строка | `bars-v1` | какую версию читает порт в контуре и истории |
| `wait_secs` | целое 0…120 | 20 | ожидание бара после закрытия свечи |
| `retention_days` | целое 1…90 | 14 | сколько суток хранить бары в базе ядра |

Хост, порт и пароль Redis — только из `[market_structure]` и `MARKET_STRUCTURE_REDIS_PASSWORD`; незнакомый ключ — `ConfigError` без значения. `classifier_version` используется и при `enabled = false` (история).

## Risks / Trade-offs

- **Колонки `cluster_*` в кадре** — новая договорённость для стратегий, а не только порт. Плюс — чистая стратегия и снапшоты; минус — бар доступен стратегии только по свечам окна. Для КБ6 хватает (серия и проторговка — внутри окна расчёта); профилю выхода КБ7 нужен свой крючок.
- **Отложенный расчёт пары до 20 с.** Сигнал по такой привязке появляется на 3–15 с позже закрытия свечи; это заложено спецификацией (`cluster_bar_wait_secs`). Других пар задержка не касается.
- **Live видит `preliminary`, история — `final`.** Расхождение эмуляции и истории по одним дням ожидаемо и измеряется в КБ9, не устраняется (спецификация, разд. 6).
- **Ролл фьючерсов (Т-1).** Закрывается SPEC-0019: бары идут по контрактам, у контракта робота они есть и в окне ролла, у следующего — для прогрева. Пока SPEC-0019 не слита и не включена, ClusterSource ведёт непрерывный ряд, и в дни расхождения ролла у контракта робота баров нет (`missing` в живом, меньший `count` в предпроверке). Условие SPEC-0019 — опережение ролла робота (`contract_expiry_block_days`) короче цикла контракта (BR/NG ≈ 28 дней); дни до 08.08.2026 — без баров контрактов.
- **Объём базы ядра** ≈ 110 МБ на 14 суток при 56 инструментах ClusterSource; бары хранятся по всем инструментам потока, а не только нужным привязкам — фильтр по потребностям сломался бы при добавлении привязки на ходу (прошлое из потока уже не вернуть).

## Migration Plan

Новый файл и новая секция; существующие базы и настройки не меняются. Включение на тестовом роботе 8102 — после слияния КБ3 и включения `bars.stream.enabled` в ClusterSource, по слову владелицы. Откат — `enabled = false` (файл можно удалить).

## Open Questions

1. **Включать ли потребителя по потребностям, а не флагом.** Рекомендация — флаг `enabled` (решение 3); после КБ6 можно добавить «включён, если есть привязка с потребностью или флаг».
2. **Показ в API.** Нужен ли в КБ5 блок `cluster_bars` в `GET /api/v1/core` (`enabled`, `last_read_at`, баров за сутки, задержка последнего `preliminary`) и поле `needs` в справочнике частей? Рекомендация — нет: проверка КБ5 — скриптом по базе; API вместе с КБ6/КБ8 (`2.28.0`).
3. **Срок хранения** 14 суток — достаточно для профиля выхода КБ7 (сделки живут дни) и разбора решений; больше — только если понадобится для отчётов эмуляции.
4. **Кластерный фильтр `clusters-v1` в истории** продолжает читать живой Redis (`catch_up`). Перевести на эмулятор — отдельный change, когда эмулятор будет хранить `cluster.events` (сейчас не хранит).
