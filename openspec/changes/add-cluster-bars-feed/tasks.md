Ветка `claude/add-cluster-bars-feed-e87f02` от `feature/strategies-all` (`791c1fe`), без upstream. Push, PR, слияние и архив — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`. Redis и эмулятор в тестах — заглушки.

## 0. Контракт

- [ ] 0.1 proposal, design, дельты `cluster-bars`, `historical-mode`, `configuration`, `strategy-contract`, `orchestration` — согласованы с владелицей (открытые вопросы design), закоммичены.

## 1. Настройки и потребность стратегии

- [ ] 1.1 `ClusterBarsSettings` (`src/clusters/settings.py`), секция `[cluster_bars]` в `src/config_loader.py` и `src/config.py` (`CLUSTER_BARS_SETTINGS`), закомментированный образец в `default.toml`.
- [ ] 1.2 `StrategyAbout.needs`, `STRATEGY_NEEDS` (`src/part_about.py`), `registry.strategy_needs`; `cluster_bar_pairs(instruments, share, future)`.

## 2. Приём в ядре

- [ ] 2.1 `src/clusters/bars.py`: `ClusterBar`, `ClusterBarState`, `ClusterBarLookup`, разбор записи потока (сверка плоских полей с `bar`) и объекта эмулятора.
- [ ] 2.2 `src/clusters/bars_store.py`: `cluster-bars.sqlite3` (схема, WAL, только чтение для контура), `write` по `event_id`, лучшая ревизия и ряд с `as_of`, поиск `uid` → `secid`, чистка по сроку, состояние потребителя.
- [ ] 2.3 `src/clusters/consumer.py`: общий потребитель (хранилище и имя потока выполнения — параметры), чистка раз в час у потока баров.
- [ ] 2.4 `LiveCore`: `start_cluster_bars()` при `enabled`, остановка в `close()`.

## 3. Порт и контур

- [ ] 3.1 `src/clusters/bars_view.py`: `ClusterBarsView`, `StoreClusterBarsView`, `NoClusterBarsView`, `ClusterBarInputs` (`enrich`, `pending`).
- [ ] 3.2 `MarketServices.cluster_bars()` у `LiveCore`, `FeedMarketServices` (файл ядра только на чтение), `HistoricalMarketServices`; `TradingContour.build()` собирает крючок.
- [ ] 3.3 `TradingBot(binding_inputs=…)`: `enrich` перед `compute` в `_analyze` и `LiveAnalysis._calculate`; `pending` в `LiveAnalysis.step()` (курсор стоит, срок — в `next_wakeup()`).

## 4. История

- [ ] 4.1 `HistoricalClient.cluster_bars()` (все страницы, сверка снимка и версии) и `cluster_bars_coverage()`.
- [ ] 4.2 `EmulatorClusterBarsView`: загрузка пары один раз на прогон с запасом глубины, видимость по виртуальным часам.
- [ ] 4.3 Предпроверка кластерных баров в `run_preflight` / `run_chain_preflight` (через `_history_check` в `run.py`): проблемы и заметки по `/coverage`.
- [ ] 4.4 Блок `cluster_bars` в `report.json` и строки в `report.txt`.

## 5. Тесты

- [ ] 5.1 `tests/unit/clusters/`: настройки (дефолты, незнакомый ключ без значения, диапазоны); хранилище (идемпотентность, две ревизии, `final` поверх, поздний `preliminary`, `as_of`, `uid`/`secid`/чужой `uid`, другая версия, плохие записи, чистка, только чтение без файла); потребитель (pending → `>`, `XACK` после записи, ошибка записи без `XACK`, `NOGROUP`).
- [ ] 5.2 Порт и крючок: колонки кадра, `missing`, без заглядывания вперёд, кадр кэша не меняется, привязка без потребности — тот же кадр; `pending` (срок от закрытия, бар пришёл, срок прошёл, поток выключен, старый бар).
- [ ] 5.3 Живой цикл: отложенная пара не держит другую, курсор стоит, `next_wakeup` ≤ срока, после бара расчёт идёт (тестовая стратегия с `needs`).
- [ ] 5.4 История: клиент (страницы, параметры, `SNAPSHOT_MISMATCH`, `CLASSIFIER_MISMATCH`), вид эмулятора (видимость по часам, одна загрузка), предпроверка (нет покрытия, не импортировано, `final_through`, `404`, пары без потребности — без запросов, цепочка), отчёт.
- [ ] 5.5 Регистрация: `needs` у нынешних стратегий пусто, неизвестная потребность — отказ; снапшоты стратегий прежние.
- [ ] 5.6 Полный `pytest` и `ruff check src tests run.py` зелёные.

## 6. Документация

- [ ] 6.1 `docs/architecture/core-contours.md` (база `cluster-bars.sqlite3`, кто читает и пишет), `ARCHITECTURE.md` (модули `clusters`), `docs/historical-mode.md` (бары эмулятора, предпроверка), `docs/database.md` (схема).

## 7. Ручные проверки (владелица, тестовый робот 8102)

ПРОМ 8101 не трогать. Нужны слитые КБ3 (ClusterSource с `bars.stream.enabled = true`) и КБ4 (эмулятор с импортом баров) — по слову владелицы.

- [ ] 7.1 `[cluster_bars] enabled = true` на 8102: за час в `cluster-bars.sqlite3` — бар на каждый закрытый бар инструментов ClusterSource по каждому ТФ; задержка `received_at − закрытие` у `preliminary` ≤ 15 с (счёт скриптом); через ~20 мин — `final` тех же баров, `preliminary` на месте.
- [ ] 7.2 Остановка Redis на 3 минуты: робот торгует, после восстановления бары дочитаны без дублей.
- [ ] 7.3 Прогон истории с тестовой привязкой, которой нужны бары (до КБ6 — проверочная стратегия только в тестах; проверка на живом прогоне — вместе с КБ6): предпроверка показывает покрытие, отчёт — версию классификатора.
