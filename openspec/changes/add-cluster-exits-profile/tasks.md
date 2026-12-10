Ветка `claude/add-cluster-exits-profile-6191b7` от ветки КБ6 `claude/add-cluster-reversal-strategy-be177a` (`8442ccd`, содержит КБ5), без upstream. КБ5 и КБ6 не архивируются и не сливаются; `release/release-12` не трогается. Push, PR, слияние и архив — по слову владелицы. Коммиты на русском с зелёным полным `pytest` и чистым `ruff check src tests run.py`. ClusterSource, Redis и эмулятор в тестах — заглушки.

## 0. Контракт

- [ ] 0.1 proposal, design, дельты `trade-management`, `execution`, `cluster-bars`, `binding-catalog`, `control-api` — согласованы с владелицей (открытые вопросы design), закоммичены.

## 1. Команда закрытия и симулятор

- [ ] 1.1 `actions.py`: `CloseTrade.order_type` (`market`/`limit`), `limit_price`, проверки, payload без пустых полей, чтение старых команд.
- [ ] 1.2 `manager.py`: цена лимита в `orders.requested_price`; «закрытие в процессе» без лимитных (конец сессии, переход контракта, остановка контура); `rules.prioritize_management_actions` — только закрытия без лимита.
- [ ] 1.3 `journal_broker.py`: `market` — как прежнее закрытие; `limit` — ожидание, касание, приоритет стопа, снятие при закрытии сделки и заменой, восстановление из outbox; `reference_kind = limit-exit`.
- [ ] 1.4 Брокер контура: `CloseTrade` `limit` → `REJECT limit-exit-unsupported`; `market` — прежнее задание выхода.

## 2. Кластерные бары в сопровождении

- [ ] 2.1 `TradeManagementProfile.NEEDS`, `market_inputs(frame, parameters)`; менеджер: `configure_management_inputs`, дополнение кадра для профилей с `cluster_bars`, входы профиля в `market`.
- [ ] 2.2 `ClusterBarInputs`: `enrich_frame` для сопровождения, `pending_pair`; подключение крючка к менеджеру в `assembly/contour.py`.
- [ ] 2.3 `live_analysis.py`: ожидание пары с открытой кластерной сделкой (с привязками и без); история — без ожидания.
- [ ] 2.4 `history/warmup.py`: прогрев RSI профиля.

## 3. Профиль `cluster_exits`

- [ ] 3.1 `profiles/cluster_exits.py`: план (стоп за экстремумом, отказы), кластерный выход (пригодность, списки меток, `exit_require_super`), выход по RSI (пересечение, лимит/рынок), приоритет; `ABOUT`, `NEEDS`, `REQUIRED_STRATEGY_CAPABILITIES`, `PARAMETERS`.
- [ ] 3.2 Трасса `profile.cluster_exits.manage`/`plan` с причинами и входами; состояние профиля; подписи причин (`reasons.py`), класс выхода в сводке сделок.
- [ ] 3.3 Реестр профилей, `PROFILE_CLASSES`, `__init__`.

## 4. Справочник и API

- [ ] 4.1 Схема параметров: типы `boolean`, `labels`; `check_management_profile` для `cluster_exits` схемой; `MANAGEMENT_KEYS`/типы.
- [ ] 4.2 Стартовый профиль в `default-catalog.json`; одноразовый импорт новых типов профилей на существующей базе.
- [ ] 4.3 Отказ состава контура на брокере для `cluster_exits`.
- [ ] 4.4 Справочник частей: `parameters` и `needs` у профилей выхода; `openapi.yaml` 2.29.0, `docs/api/README.md`.

## 5. Тесты

- [ ] 5.1 Профиль: стоп long/short, отказы без ориентиров, каждая метка выхода обеих сторон, метки не своей стороны, `exit_require_super`, `NONE`/`quality`/`missing`, пересечение RSI и не-пересечение (long/short), `market_after_close`, приоритет кластерного выхода, трасса и состояние.
- [ ] 5.2 Симулятор: касание лимита, недостигнутый лимит, стоп важнее лимита, рынок при лимите, замена лимита, восстановление после рестарта.
- [ ] 5.3 Менеджер: лимит не блокирует конец сессии/переход/остановку; приоритет закрытий; дополнение кадра только для профиля с потребностью.
- [ ] 5.4 Живой цикл: ожидание пары с кластерной сделкой (с привязкой и без), без ожидания для прочих пар.
- [ ] 5.5 Справочник: схема, значения по умолчанию, неизвестная метка, импорт на базе КБ6, отказ контура на брокере, справочник частей.
- [ ] 5.6 Полный цикл в симуляторе: стоп-вход `cluster_reversal` → выход по метке; → выход лимитом RSI; → стоп.

## 6. Документация

- [ ] 6.1 `docs/trade-management/profiles.md` (пятый профиль, пример), `signal-pipeline.md` (кадр сопровождения), `docs/strategies/cluster-reversal.md`, `docs/api/README.md`, `CHANGELOG.md`.

## 7. Ручные проверки (после слияния КБ3/КБ4, на 8102)

- [ ] 7.1 Прогон истории Si 5m с `cluster_reversal` + `cluster_exits`: сделки закрываются по меткам, RSI и стопу; причины видны в журнале и трассе.
- [ ] 7.2 Эмуляция: ожидание пары с открытой кластерной сделкой видно в журнале, выход по метке — на open следующего бара.
