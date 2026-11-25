Ветка `feature/finam-orders` от `origin/release/release-12`, без upstream. Push и PR делает владелец. Каждый шаг — коммит с зелёным полным `pytest` и чистым `ruff check src tests run.py`. Существующие тесты проверок не меняют. Баги проверки чинятся в этой ветке и записываются сюда. Робот с `orders = true` против счёта в разработке не запускается.

## 0. Согласование

- [ ] 0.1 Владелец согласовал proposal и design, ответы на открытые вопросы 1–3.

## 1. Адаптер Финама: заявки

- [ ] 1.1 `finam/orders.py`: ключ `rb…` (≤ 20) из ключа журнала; одна таблица статусов Финама (её же берёт снимок `account.py`); разбор `OrderState` → отчёт порта (лоты акций, номер); разбор отказа → `OrderFailure` (`{34}`, `[145]`, `{60}`, `ALREADY_EXISTS`, `NOT_FOUND`, лимит, обрыв).
- [ ] 1.2 `finam/port.py` — `FinamPort`: `post_limit`, `post_market`, `cancel`, `order_state` (номер → `GetOrder` с проверкой номера; ключ → `GetOrders`), сделки из `Trades` по `order_id`.
- [ ] 1.3 Стоп: `post_stop` (`STOP`, `LAST_DOWN`/`LAST_UP`, `DAY` + `VALID_BEFORE_GOOD_TILL_CANCEL`), `cancel_stop`, `poll_stops` (один `GetOrders`, `GetOrder` по номеру с ловушкой сработавшего стопа и проверкой инструмента и стороны, поиск по ключу).
- [ ] 1.4 Поток: `SubscribeOrders` → отчёты без ключа и сделок; пустые сообщения и стопы → `None`.
- [ ] 1.5 Рынок и обеспечение: `last_price` (`LastQuote`), `price_band` → `None`, `instrument_uid` по каталогу, `futures_margin` и `max_lots` по `GetAssetParams` и `available_cash`.
- [ ] 1.6 `finam/fees.py` — `FinamFees`: `Trades.commission` после клиринга, раз в 30 мин, горизонт 7 дней.
- [ ] 1.7 `transport.py`: заглушка `marketdata`, стрим `orders.SubscribeOrders`, без повтора по лимиту у `PlaceOrder` и `CancelOrder`.

## 2. Сборка

- [ ] 2.1 `FinamSession` — `TradingSession`: `capital`, `short_name`, `trading` → `TradingLink`.
- [ ] 2.2 `contours.py`: `FINAM_CONTOUR.trading = True`; конфиг принимает `[contours.finam] orders = true`; `default.toml` — комментарии.
- [ ] 2.3 `run.py`: `portfolio_pct` и `commission_pct` контура по описанию.
- [ ] 2.4 API: одна привязка — один живой контур в `AccountControl` под общим замком состава; `/api/v1/finam` с командами при `orders = true`, `comparison` — `404`; OpenAPI.

## 3. Автотесты

- [ ] 3.1 Контрактный набор порта (`tests/unit/broker_contour/contract/`) — площадка Финама рядом с Т-Инвест: все сценарии набора проходят на обеих.
- [ ] 3.2 Сценарии Финама (`tests/unit/broker_contour/finam/`):
  - вход и исполнение, частичное исполнение;
  - отказы `{34}`, `[145]`, `{60}` → виды и счётчик отказов; `RESOURCE_EXHAUSTED` на `PlaceOrder` — без паузы транспорта;
  - обрыв ответа на постановку → поиск по ключу в тот же день, повтор → `ALREADY_EXISTS` без второй заявки;
  - рестарт на другой день → восстановление по номеру, `GetOrders` без вчерашних;
  - срабатывание стопа → `GetOrder` по номеру стопа отдаёт порождённую заявку → выход проведён;
  - перевыставление выхода и аварийный рынок;
  - `close_all` снимает стоп;
  - отложенная комиссия: оценка → поправка из `Trades.commission`;
  - объём входа по `available_cash` и ГО.
- [ ] 3.3 Одна привязка — один живой контур: отказ API в обе стороны, одновременные команды.
- [ ] 3.4 Маскирование: ключ, номер счёта, JWT и секрет не попадают в лог, отчёты и ошибки адаптера.
- [ ] 3.5 Полный `pytest`, `ruff check src tests run.py`.

## 4. UI (`/Users/vladilenaosipova/PycharmProjects/UI`, ветка от `feature/ui-finam-contour`)

- [ ] 4.1 Страница «Счёт Финам» при `orders = true`: диалог состава, `no_entries`, `close_all` с подтверждением — как у «Счёта».
- [ ] 4.2 Стоп у брокера в позициях.
- [ ] 4.3 `npm run check`, `npm run build`.

## 5. Ручная проверка владельцем на тестовом роботе 8102

Инструкция — `regress.md`. Пункты:

- [ ] 5.1 Вход и выход 1 лотом.
- [ ] 5.2 Стоп у брокера ставится и снимается.
- [ ] 5.3 Рестарт с открытой позицией: стоп не задваивается.
- [ ] 5.4 Срабатывание стопа проводится.
- [ ] 5.5 Комиссия уточняется на следующий день.
- [ ] 5.6 «Счёт» и «Песочница» работают как прежде.
- [ ] 5.7 UI.
