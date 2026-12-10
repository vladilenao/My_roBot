# Схемы payload событий шины

Форма каждого события закреплена здесь и проверяется тестом
`tests/unit/events/test_event_schemas.py`: код, документ и настоящие события обязаны
совпадать, иначе сборка падает. Причина — молчаливая рассогласованность, когда канал
читает поле, которого в событии уже нет.

Общая форма события:

```json
{
  "type": "signal",
  "instrument": "NG-10.26",
  "bar_time": "2026-09-26T19:00:00+00:00",
  "timeframe": "1h",
  "payload": {
    "side": "SELL",
    "quantity": 7,
    "entry": "130.5",
    "stop": "132",
    "targets": ["128", "126"],
    "expected_r": "1.50",
    "risk_amount": "250.00",
    "reward_amount": "375.00",
    "costs_amount": "14.00",
    "payoff_ratio": "1.44"
  }
}
```

- `type` — один из 23 типов каталога: 21 пользовательское уведомление и две служебные границы тика ([events.md](events.md)).
- `instrument` — короткое имя контракта; пустая строка, если событие не про контракт.
- `bar_time` — время закрытия бара в ISO8601 или `null`.
- `timeframe` — таймфрейм сигнала или пустая строка.
- `payload` — объект, описанный ниже; `Decimal` сериализуется строкой, `datetime` — ISO8601.

## Как читать схемы

Схема описывает только `payload` — оболочка события одинакова для всех типов.
`required` — поля, которые канал вправе читать всегда; остальные приходят по факту
и могут отсутствовать. `additionalProperties: false` означает, что поле, которого нет
в схеме, — ошибка отправителя, а не повод молча его игнорировать.

`Decimal` сериализуется строкой, поэтому `price`, `entry`, `stop`, `fee`, `expected_r`,
`risk_amount`, `reward_amount`, `costs_amount` и `payoff_ratio` в JSON имеют строковый
тип: так не теряются знаки и точность. `quantity`, `tick_count`
и `error_count` — числа, `filtered_out` и `completed` — булевы, `targets` — массив строк с ценами.

Блоки ниже перепечатывают `src/events/schema.py`: менять форму события нужно там, а
документ и тест подтянутся проверкой.

Необязательный `visual` — глубоко неизменяемый снимок версии 1 для Telegram:
[visual-snapshot.json](visual-snapshot.json), исполнимый контракт `src/events/visual.py`.
Он содержит исходный/актуальный планы, целые аллокации, подтверждённые исполнения
и переносы стопа, происхождение комиссий и до 80 доступных закрытых свечей.
`sequence` — устойчивый порядок фактов SQLite, `revision` — ревизия сделки;
ключи нужны для delivery-корреляции и пользователю не выводятся. Старые события
без `visual` сохраняют текстовое представление. Подробные истории ограничены
64 элементами с явными агрегатами ранних исполнений, не потерей общего результата.

## События анализа

### `startup_analysis`

Информационный обзор последней доступной сессии. `bar_time` — закрытие свечи,
`published_at` — отдельное время публикации UTC. Результаты содержат все привязки,
включая HOLD и причины неполного расчёта. Событие не является торговым допуском.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload startup_analysis",
  "type": "object",
  "required": ["published_at", "results", "available_bars", "required_bars", "coverage_complete", "reason"],
  "properties": {
    "published_at": {"type": "string"},
    "results": {"type": "array", "items": {
      "type": "object",
      "required": ["assignment_id", "strategy", "filter_profile", "outcome", "indicators", "reason"],
      "properties": {
        "assignment_id": {"type": "string"}, "strategy": {"type": "string"},
        "filter_profile": {"type": "string"}, "outcome": {"type": "string"},
        "indicators": {"type": "string"}, "reason": {"type": "string"}
      },
      "additionalProperties": false
    }},
    "available_bars": {"type": "number"}, "required_bars": {"type": "number"},
    "coverage_complete": {"type": "boolean"}, "reason": {"type": "string"}
  },
  "additionalProperties": false
}
```

### `market_data_status`

Состояние сессии и данных независимо от торгового тика. Все временные поля — UTC
ISO8601, границы баров означают закрытие. Неизвестная граница отсутствует, не равна
времени опроса. `session`: open/waiting_session/unknown; `data_state`:
warming_up/waiting_bar/delayed/coverage_blocked/current/rate_limited.

Необязательный `ingestion` — технический срез владельца live-входа:
`transport` (polling/stream), `epoch` (поколение stream или null), `fallback`
(stream настроен, но пара обслуживается polling), `data_hold`
(BOOTSTRAPPING/RECONCILING/READY/GAP_HOLD/CONFLICT_HOLD/INTEGRITY_HOLD),
границы `received_through`/`resolved_through`/`processed_through` (UTC ISO8601
открытия бара), `gap` (lower/upper/state active|parked/attempts/next_retry_at/reason
или null), `incident` (integrity-инцидент или null), `history_error`, `cutover`
(момент запуска, от которого проверяется непрерывность пары без обязательств)
и `pre_cutover_gaps` (пробелы прогрева до запуска без доказательства расписания).
Удержание не означает потерю данных или отсутствие сделок.

Необязательный `hold` — удержание пары структурно, без готовой фразы: `kind`
(`execution_barrier`/`integrity`/`conflict`/`gap`/`reconciling`) и его моменты как UTC
ISO8601 — `through` (закрытие бара, до которого не доказана базовая 1m), `minute`
(открытие изменённой исполненной минуты), `lower`/`upper` и `next_retry_at` (пропуск,
`state` active|parked). Фразу с временем собирает шаблон канала в своём поясе; `reason`
фразу удержания не дублирует. Нет удержания — `null`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload market_data_status",
  "type": "object",
  "required": ["session", "data_state", "observed_at", "reason"],
  "properties": {
    "session": {"type": "string"}, "phase": {"type": "string"}, "break_kind": {"type": "string"},
    "last_due": {"type": "object"}, "next_event": {"type": "object"}, "schedule": {"type": "object"},
    "data_state": {"type": "string"},
    "observed_at": {"type": "string"}, "reason": {"type": "string"},
    "received_bar": {"type": "string"}, "analyzed_bar": {"type": "string"},
    "analysis_mode": {"type": "string"}, "expected_bar": {"type": "string"},
    "publication_deadline": {"type": "string"}, "next_open": {"type": "string"},
    "available_bars": {"type": "number"}, "required_bars": {"type": "number"},
    "coverage_complete": {"type": "boolean"}, "ingestion": {"type": "object"},
    "hold": {"type": "object"}
  },
  "additionalProperties": false
}
```

Публикует бот по итогам тика: решение каждой стратегии, рекомендация, прошедшая допуск,
и отказ на допуске.

### `decision`

Исход анализа по контракту за тик. `outcome` — `signal_buy`, `signal_sell`, `no_signal`
или `filtered`; при `filtered` в `filtered_out` лежит `true`, а `side` — сторона,
которую отвергли. Показывается только консоли: пользователю не нужен шум по каждой
стратегии.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload decision",
  "type": "object",
  "required": [
    "outcome",
    "side"
  ],
  "properties": {
    "outcome": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "price": {
      "type": "string"
    },
    "strategy": {
      "type": "string"
    },
    "filter_profile": {
      "type": "string"
    },
    "filtered_out": {
      "type": "boolean"
    },
    "event_id": {
      "type": "string"
    },
    "analysis_mode": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `signal`

Рекомендация, прошедшая допуск. `targets` — массив строк с ценами целей по возрастанию
риска, `expected_r` — валовой плановый результат в долях риска, не статистическое матожидание. Денежные
поля считаются для фактически допущенного объёма: `risk_amount` — риск до стопа,
`reward_amount` — плановый доход по всем целям, `costs_amount` — круговые расходы,
`payoff_ratio` — `(reward_amount − costs_amount) / risk_amount`. У плана без целей
`expected_r`, `reward_amount` и `payoff_ratio` отсутствуют, а нулевые величины не подставляются.
У тренда неизвестен полный итог; `fixed_reward_amount`/`fixed_quantity` описывают только фиксируемую часть.
`net_reward_amount` — чистая полная плановая прибыль при известном результате. `algorithm_version` различает версии.
`quantity`/`selected_quantity` — допущенный объём, `requested_quantity` — явный запрос при наличии,
`limiting_constraint` — риск, ГО, предел количества, запрос или профиль. Денежная диагностика
показывает общий бюджет после допуска с резервом этого входа, не факт исполнения.
`event_id` связывает план с решением стратегии для единого консольного блока.
Консоль и Telegram.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload signal",
  "type": "object",
  "required": [
    "side",
    "quantity",
    "entry",
    "stop"
  ],
  "properties": {
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "entry": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "targets": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "expected_r": {
      "type": "string"
    },
    "strategy": {
      "type": "string"
    },
    "filter_profile": {
      "type": "string"
    },
    "trade_id": {
      "type": "string"
    },
    "event_id": {
      "type": "string"
    },
    "risk_amount": {
      "type": "string"
    },
    "reward_amount": {
      "type": "string"
    },
    "costs_amount": {
      "type": "string"
    },
    "payoff_ratio": {
      "type": "string"
    },
    "fixed_reward_amount": {
      "type": "string"
    },
    "fixed_quantity": {
      "type": "number"
    },
    "net_reward_amount": {
      "type": "string"
    },
    "algorithm_version": {
      "type": "string"
    },
    "budget_base": {
      "type": "string"
    },
    "portfolio_pct": {
      "type": "string"
    },
    "risk_budget": {
      "type": "string"
    },
    "open_risk": {
      "type": "string"
    },
    "pending_risk": {
      "type": "string"
    },
    "free_risk": {
      "type": "string"
    },
    "risk_excess": {
      "type": "string"
    },
    "risk_state": {
      "type": "string"
    },
    "unknown_reason": {
      "type": "string"
    },
    "requested_quantity": {
      "type": "number"
    },
    "selected_quantity": {
      "type": "number"
    },
    "limiting_constraint": {
      "type": "string"
    },
    "clusters": {
      "type": "object"
    },
    "visual": {
      "$ref": "visual-snapshot.json"
    }
  },
  "additionalProperties": false
}
```

### `rejected`

Сделка не допущена к исполнению. `reason` — причина из риск-менеджера, `code` — машинный
код, если риск-менеджер его вернул.
`event_id` связывает недопуск с исходным сигналом в консольном блоке.
Экономический отказ содержит R/C/S, payoff при известности, выбранный объём,
версию и применённый порог. `risk_state=unknown` и `unknown_reason` явно обозначают
неполные данные портфеля; неизвестный свободный бюджет не отправляется как ноль.
Необязательный `clusters` — вердикт кластерного фильтра входа того же сигнала
(`verdict`: `veto_strong`/`veto`/`confirm`/`neutral`/`unknown`, `reason`,
`message` — текст строки «Кластеры» в консоли); тот же ключ бывает у `signal`.
Недопуск боевого кластерного запрета имеет `code = cluster-climax`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload rejected",
  "type": "object",
  "required": [
    "reason"
  ],
  "properties": {
    "reason": {
      "type": "string"
    },
    "code": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "price": {
      "type": "string"
    },
    "strategy": {
      "type": "string"
    },
    "filter_profile": {
      "type": "string"
    },
    "event_id": {
      "type": "string"
    },
    "algorithm_version": {
      "type": "string"
    },
    "risk_amount": {
      "type": "string"
    },
    "costs_amount": {
      "type": "string"
    },
    "slippage_amount": {
      "type": "string"
    },
    "payoff_ratio": {
      "type": "string"
    },
    "threshold": {
      "type": "string"
    },
    "budget_base": {
      "type": "string"
    },
    "portfolio_pct": {
      "type": "string"
    },
    "risk_budget": {
      "type": "string"
    },
    "open_risk": {
      "type": "string"
    },
    "pending_risk": {
      "type": "string"
    },
    "free_risk": {
      "type": "string"
    },
    "risk_excess": {
      "type": "string"
    },
    "risk_state": {
      "type": "string"
    },
    "unknown_reason": {
      "type": "string"
    },
    "requested_quantity": {
      "type": "number"
    },
    "selected_quantity": {
      "type": "number"
    },
    "limiting_constraint": {
      "type": "string"
    },
    "clusters": {
      "type": "object"
    }
  },
  "additionalProperties": false
}
```

### `heartbeat`

Пульс робота по окончании тика: сколько тиков отработано и сколько из них завершилось
ошибкой.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload heartbeat",
  "type": "object",
  "required": [
    "tick_count",
    "error_count"
  ],
  "properties": {
    "tick_count": {
      "type": "number"
    },
    "error_count": {
      "type": "number"
    }
  },
  "additionalProperties": false
}
```

### `error`

Ошибка операции. `operation` — человекочитаемое название операции с коротким именем
контракта, технические детали остаются в `bot_debug.log`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload error",
  "type": "object",
  "required": [
    "operation"
  ],
  "properties": {
    "operation": {
      "type": "string"
    },
    "message": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

## События брокера

Публикует брокер после подтверждённого исхода: только он знает PnL, баланс и
идентификатор заявки, поэтому события исполнения не идут из журнала состояния — иначе
строка задвоилась бы. У всех типов обязателен `trade_id`; пустой значит, что событие не
относится к сделке. Остальные поля приходят по факту: `order_id` и `execution_id` —
идентификаторы заявки и исполнения, `status` — состояние сделки у брокера, `quantity` и
`price` — объём и цена, `fee` — комиссия, `reason` — код отказа, `message` — текст для
пользователя, `broker_type` — исходный тип события брокера, `occurred_at` — время в
ISO8601.

### `order_accepted`

Брокер принял заявку. Далее придёт `trade_opened` или `order_rejected`.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload order_accepted",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `order_rejected`

Брокер отклонил операцию; уже открытая позиция от этого не становится закрытой.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload order_rejected",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

### `trade_opened`

В адресном runtime сообщение публикуется после применения execution редьюсером.
`quantity`/`price`/`fee` относятся к одному incremental fill; `fee_source` — broker,
configured либо unknown. `gross_pnl`, `net_pnl` и `fees_total` — накопленные суммы
сделки из подтверждённого журнала, `quantity_remaining` — фактический остаток.
Эти финансовые поля также доступны у добора, стопа, цели и выхода.
`fees_known=false` отмечает неизвестные исторические расходы; configured-комиссия
явно подписывается оценкой, broker-ноль остаётся известным нулём. `pnl_units`
различает RUB и RAW. Повтор execution не создаёт новое финансовое уведомление.

Основная часть сделки исполнена: усреднение и потери ещё возможны.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload trade_opened",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "gross_pnl": {"type": "string"},
    "net_pnl": {"type": "string"},
    "fees_total": {"type": "string"},
    "fees_known": {"type": "boolean"},
    "fee_source": {"type": "string"},
    "pnl_units": {"type": "string"},
    "quantity_remaining": {"type": "number"},
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

### `position_added`

Добавление к позиции по новому сигналу.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload position_added",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "gross_pnl": {"type": "string"},
    "net_pnl": {"type": "string"},
    "fees_total": {"type": "string"},
    "fees_known": {"type": "boolean"},
    "fee_source": {"type": "string"},
    "pnl_units": {"type": "string"},
    "quantity_remaining": {"type": "number"},
    "requested_quantity": {"type": "number"},
    "selected_quantity": {"type": "number"},
    "limiting_constraint": {"type": "string"},
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

### `stop_hit`

Сработала защита.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload stop_hit",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "gross_pnl": {"type": "string"},
    "net_pnl": {"type": "string"},
    "fees_total": {"type": "string"},
    "fees_known": {"type": "boolean"},
    "fee_source": {"type": "string"},
    "pnl_units": {"type": "string"},
    "quantity_remaining": {"type": "number"},
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

### `target_hit`

Закрыта часть позиции по цели. `target_number` — подтверждённый порядковый
номер цели из плана, а `quantity` — исполненный объём; одно не выводится из другого.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload target_hit",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "gross_pnl": {
      "type": "string"
    },
    "net_pnl": {
      "type": "string"
    },
    "fees_total": {
      "type": "string"
    },
    "fees_known": {
      "type": "boolean"
    },
    "fee_source": {
      "type": "string"
    },
    "pnl_units": {
      "type": "string"
    },
    "quantity_remaining": {
      "type": "number"
    },
    "target_number": {
      "type": "number"
    },
    "visual": {
      "$ref": "visual-snapshot.json"
    }
  },
  "additionalProperties": false
}
```

### `trade_closed`

Выход из позиции. Полное закрытие определяется подтверждённым CLOSED/нулевым остатком,
а не только типом события: REDUCE может оставить открытую часть.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload trade_closed",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "gross_pnl": {"type": "string"},
    "net_pnl": {"type": "string"},
    "fees_total": {"type": "string"},
    "fees_known": {"type": "boolean"},
    "fee_source": {"type": "string"},
    "pnl_units": {"type": "string"},
    "quantity_remaining": {"type": "number"},
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

### `trade_cancelled`

Операция отменена. Отмена незаполненного остатка входа не отменяет исполненную позицию.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload trade_cancelled",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "visual": {"$ref": "visual-snapshot.json"}
  },
  "additionalProperties": false
}
```

## События защиты и риска

### `protection_armed`

Защитные ордера выставлены.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload protection_armed",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `stop_moved`

Защитный стоп перенесён.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload stop_moved",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "previous_stop": {
      "type": "string"
    },
    "quantity_remaining": {
      "type": "number"
    },
    "pnl_at_stop": {
      "type": "string"
    },
    "pnl_units": {
      "type": "string"
    },
    "visual": {
      "$ref": "visual-snapshot.json"
    }
  },
  "additionalProperties": false
}
```

### `reservation_changed`

Изменилась резервация риска и маржи под сделку.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload reservation_changed",
  "type": "object",
  "required": [
    "trade_id"
  ],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `risk_limit_hit`

Диагностика общего портфельного бюджета после факта либо переоценки. При
`risk_scope=portfolio` отдельная сделка не требуется: `trade_id` необязателен и
не заменяется фиктивным ID. Показаны B/общий процент/лимит/open risk/pending/free/excess;
`risk_state=unknown` сопровождается причиной вместо выдуманного свободного остатка.
Сообщение сообщает о запрете новых входов/доборов, не об автоматической продаже.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload risk_limit_hit",
  "type": "object",
  "required": [],
  "properties": {
    "trade_id": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "quantity": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "stop": {
      "type": "string"
    },
    "take_profit": {
      "type": "string"
    },
    "pnl": {
      "type": "string"
    },
    "fee": {
      "type": "string"
    },
    "order_id": {
      "type": "string"
    },
    "execution_id": {
      "type": "string"
    },
    "status": {
      "type": "string"
    },
    "reason": {
      "type": "string"
    },
    "occurred_at": {
      "type": "string"
    },
    "risk_scope": {"type": "string"},
    "budget_base": {"type": "string"},
    "portfolio_pct": {"type": "string"},
    "risk_budget": {"type": "string"},
    "open_risk": {"type": "string"},
    "pending_risk": {"type": "string"},
    "free_risk": {"type": "string"},
    "risk_excess": {"type": "string"},
    "risk_state": {"type": "string"},
    "unknown_reason": {"type": "string"},
    "requested_quantity": {"type": "number"},
    "selected_quantity": {"type": "number"},
    "limiting_constraint": {"type": "string"}
  },
  "additionalProperties": false
}
```

## Контур на брокере

### `broker_account`

Событие контура на брокере (add-sandbox-contour): контур «Песочница» и «Счёт»
(`contour = account`, add-account-contour). `kind`: `started` — допуск пройден
(у «Счёта» ещё `access_level` — `read_only` или `full_access` — и `warnings` —
предупреждения допуска, не мешающие старту на чтение); `refused` — контур не
стартует, `reason` — причина отказа допуска (add-account-contour); `reconcile_alarm` — сверщик нашёл
расхождение или его состав изменился; `reconcile_cleared` — расхождений больше
нет; `stopped` — штатный выход (`broker_stops` — сколько стоп-заявок осталось у
брокера, add-broker-protection); `guard_tripped` — сработал предохранитель
(`guard`: `daily_loss` или `broker_rejects`, `guard_detail` — убыток, лимит и
капитал на начало дня или число отказов и причины, `since`, `until`);
`guard_cleared` — предохранитель снят (`reason`: `new-day` или `command`),
add-account-guards. `account` — только последние четыре символа
номера счёта. Деньги — десятичные строки. Инструменты — короткие имена.
Доставляется в канал своего контура, каналам эмуляции не отправляется.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload broker_account",
  "type": "object",
  "required": [
    "kind",
    "contour",
    "account",
    "event_id"
  ],
  "properties": {
    "kind": {
      "type": "string"
    },
    "contour": {
      "type": "string"
    },
    "account": {
      "type": "string"
    },
    "event_id": {
      "type": "string"
    },
    "rub": {
      "type": "string"
    },
    "liquid_portfolio": {
      "type": "string"
    },
    "holdings": {
      "type": "array",
      "items": {
        "type": "object",
        "required": [
          "name",
          "lots"
        ],
        "properties": {
          "name": {
            "type": "string"
          },
          "lots": {
            "type": "number"
          }
        },
        "additionalProperties": false
      }
    },
    "orders": {
      "type": "number"
    },
    "stop_orders": {
      "type": "number"
    },
    "bindings": {
      "type": "number"
    },
    "generation": {
      "type": "number"
    },
    "mismatches": {
      "type": "array",
      "items": {
        "type": "object",
        "required": [
          "instrument",
          "what",
          "account",
          "journal"
        ],
        "properties": {
          "instrument": {
            "type": "string"
          },
          "what": {
            "type": "string"
          },
          "account": {
            "type": "number"
          },
          "journal": {
            "type": "number"
          }
        },
        "additionalProperties": false
      }
    },
    "frozen": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "unfrozen": {
      "type": "array",
      "items": {
        "type": "string"
      }
    },
    "reason": {
      "type": "string"
    },
    "orders_enabled": {
      "type": "boolean"
    },
    "open_positions": {
      "type": "number"
    },
    "broker_stops": {
      "type": "number"
    },
    "guard": {
      "type": "string"
    },
    "guard_detail": {
      "type": "object"
    },
    "since": {
      "type": "string"
    },
    "until": {
      "type": "string"
    },
    "access_level": {
      "type": "string"
    },
    "warnings": {
      "type": "array",
      "items": {
        "type": "string"
      }
    }
  },
  "additionalProperties": false
}
```

### `broker_order`

Заявка контура на брокере (add-tinvest-orders): то, чего нет у эмуляции.
`kind`: `sent` — заявка отправлена; `unknown` — ответ брокера потерян, заявка
будет найдена по ключу; `found` — найдена по ключу; `resent` — по ключу пусто,
отправлена снова тем же ключом; `cancelling` — отмена отправлена; `requoted` —
лимит выхода перевыставлен (`attempt` — номер попытки); `exit_rejected` —
брокер отклонил выход или заявку цели; `emergency_market` — лимит выхода не
исполнился, выход по рынку. Стоп у брокера (add-broker-protection): `stop_placed` —
стоп-заявка активна (`replaced` — пересоздана на новый объём или цену, `reason` —
`entry`, `add`, `target`, `reduce`, `move`, `restart`); `stop_triggered` — стоп
сработал у брокера (`exchange_order` — последние четыре символа порождённой
заявки); `stop_failed` — стоп не принят, контур выходит; `stop_removed` — стоп
снят перед выходом контура; `stop_duplicate_cancelled` — снята лишняя стоп-заявка,
чей ответ на постановку был потерян (fix-stop-key-duplicate). Стоп-вход и лимит выхода
(add-broker-stop-entry-and-exits): `sent` с `order_type = stop` — стоп-заявка входа поставлена (`until` —
срок, время МСК); `entry_level_passed` — уровень входа уже пройден, вход по рынку (`last` — последняя цена);
`entry_stop_triggered` — стоп-вход сработал (`exchange_order` — последние четыре символа порождённой заявки);
`entry_stop_expired` — стоп-заявка входа истекла у брокера; `cancelled` — стоп-заявка входа снята.
`order` — вид заявки: `entry`, `add`, `target`, `stop`, `exit`, `emergency`, `broker_stop` (стоп-заявка у
брокера и порождённая ею заявка), `exit_limit` (лимит выхода по цене команды `CloseTrade` способом `limit`). `broker_order` — только последние четыре символа номера заявки или
стоп-заявки брокера; номер счёта и ключ не публикуются. Цена — десятичная
строка в пунктах. Строка дописывается в карточку своей сделки в канале контура.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload broker_order",
  "type": "object",
  "required": [
    "kind",
    "contour",
    "trade_id",
    "event_id"
  ],
  "properties": {
    "kind": {
      "type": "string"
    },
    "contour": {
      "type": "string"
    },
    "trade_id": {
      "type": "string"
    },
    "event_id": {
      "type": "string"
    },
    "order": {
      "type": "string"
    },
    "order_type": {
      "type": "string"
    },
    "side": {
      "type": "string"
    },
    "lots": {
      "type": "number"
    },
    "price": {
      "type": "string"
    },
    "broker_order": {
      "type": "string"
    },
    "state": {
      "type": "string"
    },
    "attempt": {
      "type": "number"
    },
    "reason": {
      "type": "string"
    },
    "replaced": {
      "type": "boolean"
    },
    "exchange_order": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

## Служебные события

Служебные события не относятся к конкретной сделке: у них пустой `trade_id`.

### `clearing_done`

Сверка счёта завершена, расхождений нет.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload clearing_done",
  "type": "object",
  "required": [],
  "properties": {
    "balance": {
      "type": "string"
    },
    "positions": {
      "type": "number"
    }
  },
  "additionalProperties": false
}
```

### `rate_limited`

Исчерпан лимит запросов к брокеру. Пользователю не показывается.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload rate_limited",
  "type": "object",
  "required": [],
  "properties": {
    "source": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `tick_started`

Служебная граница начала обработки тика. Пользователю не показывается.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload tick_started",
  "type": "object",
  "required": [
    "tick_id"
  ],
  "properties": {
    "tick_id": {
      "type": "string"
    }
  },
  "additionalProperties": false
}
```

### `tick_finished`

Служебная граница завершения тика. `completed` отличает штатную обработку от раннего выхода или сбоя. Пользователю не показывается.

```json
{
  "$schema": "https://json-schema.org/draft/2020-12/schema",
  "title": "payload tick_finished",
  "type": "object",
  "required": [
    "tick_id",
    "completed"
  ],
  "properties": {
    "tick_id": {
      "type": "string"
    },
    "completed": {
      "type": "boolean"
    }
  },
  "additionalProperties": false
}
```
