Ветка `claude/add-cluster-bars-feed-e87f02` от `feature/strategies-all` (`791c1fe`), без upstream. Push, PR, слияние и архив — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`. Redis и эмулятор в тестах — заглушки.

## 0. Контракт

- [x] 0.1 proposal, design, дельты `cluster-bars`, `historical-mode`, `configuration`, `strategy-contract`, `orchestration` — согласованы с владелицей (открытые вопросы design), закоммичены.
  Согласовано владелицей 10.12.2026 без правок: открытые вопросы — по рекомендациям design (потребитель по флагу `enabled`, API не меняется, хранение 14 суток, `clusters-v1` в истории — отдельно).

## 1. Настройки и потребность стратегии

- [x] 1.1 `ClusterBarsSettings` (`src/clusters/settings.py`), секция `[cluster_bars]` в `src/config_loader.py` и `src/config.py` (`CLUSTER_BARS_SETTINGS`), закомментированный образец в `default.toml`.
- [x] 1.2 `StrategyAbout.needs`, `STRATEGY_NEEDS` (`src/part_about.py`), `registry.strategy_needs`; `cluster_bar_pairs(instruments, share, future)`.

## 2. Приём в ядре

- [x] 2.1 `src/clusters/bars.py`: `ClusterBar`, `ClusterBarState`, `ClusterBarLookup`, разбор записи потока (сверка плоских полей с `bar`) и объекта эмулятора.
- [x] 2.2 `src/clusters/bars_store.py`: `cluster-bars.sqlite3` (схема, WAL, только чтение для контура), `write` по `event_id`, лучшая ревизия и ряд с `as_of`, поиск `uid` → `secid`, чистка по сроку, состояние потребителя.
- [x] 2.3 `src/clusters/consumer.py`: общий потребитель (хранилище и имя потока выполнения — параметры), чистка раз в час у потока баров.
- [x] 2.4 `LiveCore`: `start_cluster_bars()` при `enabled`, остановка в `close()`.

## 3. Порт и контур

- [x] 3.1 `src/clusters/bars_view.py`: `ClusterBarsView`, `StoreClusterBarsView`, `NoClusterBarsView`, `ClusterBarInputs` (`enrich`, `pending`).
- [x] 3.2 `MarketServices.cluster_bars()` у `LiveCore`, `FeedMarketServices` (файл ядра только на чтение), `HistoricalMarketServices`; `TradingContour.build()` собирает крючок.
- [x] 3.3 `TradingBot(binding_inputs=…)`: `enrich` перед `compute` в `_analyze` и `LiveAnalysis._calculate`; `pending` в `LiveAnalysis.step()` (курсор стоит, срок — в `next_wakeup()`).

## 4. История

- [x] 4.1 `HistoricalClient.cluster_bars()` (все страницы, сверка снимка и версии) и `cluster_bars_coverage()`.
- [x] 4.2 `EmulatorClusterBarsView`: загрузка пары один раз на прогон с запасом глубины, видимость по виртуальным часам.
- [x] 4.3 Предпроверка кластерных баров в `run_preflight` / `run_chain_preflight` (через `_history_check` в `run.py`): проблемы и заметки по `/coverage`.
- [x] 4.4 Блок `cluster_bars` в `report.json` и строки в `report.txt`.

## 5. Тесты

- [x] 5.1 `tests/unit/clusters/` (`test_bars_store.py`, `test_bars_view.py`, `test_bars_history.py`, `test_bars_services.py`, `test_bars_live_wait.py`): настройки (дефолты, незнакомый ключ без значения, диапазоны); хранилище (идемпотентность, две ревизии, `final` поверх, поздний `preliminary`, `as_of`, `uid`/`secid`/чужой `uid`, другая версия, плохие записи, чистка, только чтение без файла); потребитель (pending → `>`, `XACK` после записи, ошибка записи без `XACK`, `NOGROUP`).
- [x] 5.2 Порт и крючок: колонки кадра, `missing`, без заглядывания вперёд, кадр кэша не меняется, привязка без потребности — тот же кадр; `pending` (срок от закрытия, бар пришёл, срок прошёл, поток выключен, старый бар).
- [x] 5.3 Живой цикл: отложенная пара не держит другую, курсор стоит, `next_wakeup` ≤ срока, после бара расчёт идёт (тестовая стратегия с `needs`).
- [x] 5.4 История: клиент (страницы, параметры, `SNAPSHOT_MISMATCH`, `CLASSIFIER_MISMATCH`), вид эмулятора (видимость по часам, одна загрузка), предпроверка (нет покрытия, не импортировано, `final_through`, `404`, пары без потребности — без запросов, цепочка), отчёт.
- [x] 5.5 Регистрация: `needs` у нынешних стратегий пусто, неизвестная потребность — отказ; снапшоты стратегий прежние.
- [x] 5.6 Полный `pytest` и `ruff check src tests run.py` зелёные (5185 passed, 10.12; после SPEC-0019 — 5187 passed).

- [x] 5.7 SPEC-0019 ClusterSource (контракт 1.2.0, бары фьючерсов по контрактам): ключ хранилища — `uid`, иначе `secid` (`bar_key`), ключ хранения ClusterSource не учитывается; тесты `test_one_row_per_uid_whatever_the_storage_ticker`, `test_contract_bars_by_uid_not_by_ticker`; design, спека `cluster-bars`, `docs/database.md`.

## 6. Документация

- [x] 6.1 `docs/architecture/core-contours.md` (база `cluster-bars.sqlite3`, кто читает и пишет), `ARCHITECTURE.md` (модули `clusters`), `docs/historical-mode.md` (бары эмулятора, предпроверка), `docs/database.md` (схема).

## 6б. Найдено в КБ9

- [x] 6б.1 Предпроверка истории отказывала акциям: «у инструмента нет UID — бары эмулятора не найти» (карточка акции из справочника без UID). `cluster_bar_targets` получил `uid_for`, `run._with_cluster_bars` находит UID у эмулятора по тикеру (`resolve_instrument_id`, как загрузка свечей; рабочий инструмент — по свечам до конца периода прогона, а не до системного «сейчас»); тест `test_targets_resolve_uid_of_share_without_card_uid` (11.12.2026, ветка КБ9).

## 7. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать. Нужны слитые КБ3 (ClusterSource с `bars.stream.enabled = true`) и КБ4 (эмулятор с импортом баров) — по слову владелицы.

- [x] 7.1 `[cluster_bars] enabled = true` на 8102: за час в `cluster-bars.sqlite3` — бар на каждый закрытый бар инструментов ClusterSource по каждому ТФ; задержка `received_at − закрытие` у `preliminary` ≤ 15 с (счёт скриптом); через ~20 мин — `final` тех же баров, `preliminary` на месте.
  - КБ9, 11.12.2026 (8102 на ветке КБ9, группа `robot-dev`, 71 инструмент ClusterSource): за 07:06–08:06 МСК задержка `received_at − закрытие` у `preliminary` p50 8,7–10,4 с, p95 11,6–12,1 с, максимум 12,2 с по 5m/15m/1h (ClusterSource публикует за ~11–12 с). Исключение — один 5m-бар 07:05: принят через 166 с, окно перезапуска ядра (поток читается только после старта эмуляции, прогрев ~2,5 мин). `final` приходит через 16–19 мин, `preliminary` остаётся (1001 пара), метка `preliminary`→`final` не менялась ни у одного бара. За час у 58 из 71 инструмента 12 баров 5m, у остальных 7–11 — интервалы без сделок, ClusterSource баров не строит.
- [ ] 7.2 Остановка Redis на 3 минуты: робот торгует, после восстановления бары дочитаны без дублей.
  - КБ9: не выполнялась — тот же Redis читает ПРОМ-робот (8101); остановка — только по решению владелицы.
- [x] 7.3 Прогон истории с тестовой привязкой, которой нужны бары (до КБ6 — проверочная стратегия только в тестах; проверка на живом прогоне — вместе с КБ6): предпроверка показывает покрытие, отчёт — версию классификатора.
  - КБ9, 11.12.2026: предпроверка показывает покрытие кластерными барами (`count`, `final_through`, `NONE`), прогон `20261211-072842` (SBER 15m `cluster_reversal`) — `report.json` `cluster_bars.classifier_version = bars-v1`, пары и пропуски по привязке. Найдены и исправлены два дефекта: 6б.1 (здесь) и 9б.1 (КБ6).
