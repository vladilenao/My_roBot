"""Русское представление Telegram. Консольные шаблоны сюда не обращаются."""
from decimal import Decimal
from html import escape
from datetime import datetime, timedelta, timezone

from src.broker_contour.contours import CONTOUR_TITLES  # метки контуров на брокере — из их описаний
from src.events.types import EventType
from src.notifier.templates.events import ingestion_summary, next_event_label, schedule_summary
from src.notifier.templates.holds import data_reason
from src.notifier.templates.orders import order_line
from src.notifier.templates.console_view import number
from src.events.visual import breaks_of, utc
from src.trade_journal.reasons import REASON_LABELS

PHASES = {"PLANNED": "План создан", "ENTRY_PENDING": "В работе, ждёт подтверждения",
          "OPEN": "Открыта", "BUILDING": "Открыта · добор", "REDUCING": "Частично закрыта",
          "PARTIALLY_CLOSED": "Частично закрыта", "CLOSED": "Закрыта ✅", "CANCELLED": "Отменена",
          "REJECTED": "Вход отклонён", "ERROR": "Ошибка сопровождения"}
ROLES = {"OPEN": "Вход", "ADD": "Добор", "STOP": "СТОП", "TARGET": "Цель", "CLOSE": "Выход", "REDUCE": "Частичный выход"}
CONSTRAINTS = {"risk": "риск", "margin": "ГО", "max-quantity": "предел количества",
               "requested-quantity": "явный запрос", "profile": "профиль"}


def price(value, step=None):
    if value is None:
        return "неизвестно"
    value = Decimal(str(value))
    if step:
        precision = max(0, -Decimal(str(step)).normalize().as_tuple().exponent)
        return f"{value:.{precision}f}"
    return format(value, "f").rstrip("0").rstrip(".") if "." in format(value, "f") else format(value, "f")


def money(value, *, signed=False, units="RUB"):
    """Деньги до копеек с разрядами, как в карточке плана и консоли: «+15 349,17 ₽», «−1 735,65 ₽»."""
    if value is None:
        return "неизвестно"
    amount = number(value)
    if amount in {"−0", "0"}:
        amount = "0"
    elif signed and Decimal(str(value)) > 0:
        amount = "+" + amount
    return amount + (" ₽" if units == "RUB" else " в единицах цены")


def plural(number, forms):
    number = int(number)
    form = forms[2] if 11 <= number % 100 <= 14 else forms[0] if number % 10 == 1 else forms[1] if 2 <= number % 10 <= 4 else forms[2]
    return f"{number} {form}"


def quantity(number, unit="contract"):
    return plural(number, ("лот", "лота", "лотов") if unit == "lot" else ("контракт", "контракта", "контрактов"))


def chart_notes(visual, offset=0):
    """Обстоятельства неполноты графика: только те, что есть в снимке.

    Ночь, выходные и интервалы без сделок неполнотой не являются.
    """
    market = visual["market"]
    breaks = breaks_of(market, visual.get("timeframe"))
    notes = []
    if market.get("limited") and market["candles"]:
        start = utc(market["candles"][0]["time"]) + timedelta(hours=offset)
        notes.append(f"окно: {plural(len(market['candles']), ('свеча', 'свечи', 'свечей'))} с {start:%d.%m %H:%M}")
    missing = sum(item["kind"] == "missing" for item in breaks)
    if missing:
        notes.append(f"пропуски данных: {missing}")
    unavailable = sum(item["kind"] == "schedule_unavailable" for item in breaks)
    if unavailable:
        notes.append(f"расписание недоступно: {plural(unavailable, ('разрыв', 'разрыва', 'разрывов'))}")
    if market.get("history_limited") or market.get("stop_history_limited"):
        notes.append("неполная история исполнений")
    for candle in market.get("candles", ()):
        if candle.get("through"):
            start = utc(candle["time"]) + timedelta(hours=offset)
            through = utc(candle["through"]) + timedelta(hours=offset)
            notes.append(f"свеча {start:%H:%M} не закрыта: по {through:%H:%M}")
    return notes


def timeframe_label(value):
    if not value:
        return ""
    return value[:-1] + {"m": "м", "h": "ч", "d": "д", "w": "н", "M": "мес"}.get(value[-1], value[-1])


def terminal(event):
    visual = event.get("visual")
    return bool(visual and visual["state"]["phase"] == "CLOSED" and visual["state"]["quantity"] == 0)


def event_role(event):
    visual = event.get("visual")
    if terminal(event):
        return "Итог"
    if event.type is EventType.STOP_MOVED:
        return "СТОП"
    if visual:
        key = visual["event_key"]
        fill = next((f for f in visual["fills"] if f["key"] == key), None)
        if fill:
            return ROLES.get(fill["role"], fill["role"])
    return {EventType.SIGNAL: "План", EventType.TRADE_OPENED: "Вход", EventType.POSITION_ADDED: "Добор",
            EventType.STOP_HIT: "СТОП", EventType.TARGET_HIT: "Цель", EventType.TRADE_CLOSED: "Выход",
            EventType.TRADE_CANCELLED: "Отмена заявки", EventType.ORDER_REJECTED: "Заявка отклонена"}.get(event.type, "Событие")


def _levels(data, step, unit, *, current=False):
    lines = []
    if "stop" in data:
        lines.append(f"СТОП: <code>{price(data['stop'], step)}</code>")
    for target in data.get("targets", ()):
        remaining = target["quantity"] - target.get("filled", 0) if current else target["quantity"]
        if remaining > 0:
            lines.append(f"ЦЕЛЬ{target['number']}: <code>{price(target['price'], step)}</code> — {quantity(remaining, unit)}")
    if not data.get("targets"):
        lines.append("Цели: нет")
    if data.get("trailing_quantity", 0):
        lines.append("Остаток сопровождается стопом")
    return lines


def _financial(financial, *, final=True):
    lines = []
    units = financial.get("units", "RAW")
    if financial.get("gross") is not None:
        lines.append("Результат до комиссии: <b>" + money(financial["gross"], signed=True, units=units) + "</b>")
    source = financial.get("fees_source", "unknown")
    known = financial.get("fees_known", False)
    if not known:
        lines.append("Комиссии: неполные данные")
    else:
        label = "Комиссии" if source == "broker" else "Комиссии (оценка)" if source == "configured" else "Комиссии (факты и оценки)"
        lines.append(label + ": <b>" + money(-Decimal(str(financial["fees"]))) + "</b>")
    if financial.get("net") is not None and known and units == "RUB":
        label = "Итог после комиссий" if final else "Получено после комиссий"
        if source != "broker":
            label += " (с оценкой)"
        lines.append(f"<b>{label}: {money(financial['net'], signed=True)}</b>")
    elif units == "RAW":
        lines.append("Рублёвый итог недоступен: нет денежного фактора")
    else:
        lines.append("Итог после комиссий неизвестен")
    return lines


def _plan_financial(plan):
    lines = []
    for field, label in (("risk_amount", "Риск до стопа"), ("costs_amount", "Расходы ≈"),
                         ("reward_amount", "Плановая прибыль до расходов"), ("net_reward_amount", "Плановая прибыль после расходов")):
        if plan.get(field) is not None:
            lines.append(f"{label}: <b>{money(plan[field])}</b>")
    if plan.get("reward_amount") is None and plan.get("fixed_reward_amount") is not None:
        lines.append("Фиксируемая часть до расходов: " + money(plan["fixed_reward_amount"]))
        lines.append("Полная плановая прибыль неизвестна")
    if plan.get("requested_quantity") is not None and plan["requested_quantity"] != plan["quantity"]:
        lines.append(f"Запрошено {plan['requested_quantity']}, выбрано {plan['quantity']}")
    if plan.get("limiting_constraint"):
        lines.append("Ограничение: " + escape(CONSTRAINTS.get(plan["limiting_constraint"], "условия допуска")))
    if plan.get("algorithm_version"):
        lines.append("Версия: " + escape(plan["algorithm_version"]))
    return lines


def local_time(value, offset=0):
    moment = utc(value) + timedelta(hours=offset)
    return f"{moment:%d.%m %H:%M} UTC{offset:+g}"


def _history(visual, step, unit, offset):
    facts = []
    for fill in visual["fills"]:
        label = ROLES.get(fill["role"], fill["role"])
        facts.append((fill['time'], f"{escape(label)}: {quantity(fill['quantity'], unit)} × {price(fill['price'], step)} · {local_time(fill['time'], offset)}"))
    for stop in visual["stops"]:
        if stop["reason"] != "entry-protection":
            facts.append((stop["time"], f"СТОП перенесён: {price(stop.get('old'), step)} → {price(stop['new'], step)} · {local_time(stop['time'], offset)}"))
    lines = [text for _, text in sorted(facts, key=lambda item: utc(item[0]))]
    for group in visual["fill_groups"]:
        label = ROLES.get(group["role"], group["role"])
        lines.append(f"Ранние {escape(label)} (сводка {group['count']} исполнений): {quantity(group['quantity'], unit)} · "
                     f"средняя {price(group['price'], step)} · {local_time(group['start'], offset)} — {local_time(group['end'], offset)}")
    return lines


WHAT_LABELS = {"position": "позиция", "order": "заявки", "stop_order": "стоп-заявки"}
# Предохранители контура на брокере (add-account-guards).
GUARD_TITLES = {"daily_loss": "дневной убыток", "broker_rejects": "отказы брокера подряд"}
# Права токена «Счёта» в карточке старта (add-account-contour).
ACCESS_LABELS = {"read_only": "только чтение", "full_access": "полный доступ"}


def _money(value) -> str:
    amount = Decimal(str(value))
    text = f"{amount:,.0f}" if amount == amount.to_integral_value() else f"{amount:,.2f}"
    return text.replace(",", " ") + " ₽"


def catalog_change_text(event) -> str:
    """Правка привязки состава в справочнике (add-binding-catalog-edit): ревизия и изменённые поля."""
    before, after = event.get("revision_before"), event.get("revision_after")
    revision = f" — ревизия {before} → {after}" if before is not None and after is not None else \
        f" — ревизия справочника {event.get('catalog_revision')}"
    changes = "; ".join(str(item) for item in event.get("changes") or ()) or "настройки изменены"
    return f"Справочник: привязка {event.get('binding')}{revision}: {changes}"


def render_broker_account(event) -> str:
    """Сообщение контура на брокере (add-sandbox-contour): старт, сверка, остановка."""
    title = CONTOUR_TITLES.get(event.get("contour"), escape(str(event.get("contour"))).upper())
    kind = event.get("kind")
    account = escape(str(event.get("account")))
    if kind == "started":
        lines = [f"<b>{title} · Контур запущен</b>", f"Счёт {account}"]
        if event.get("rub") is not None:
            money = "Рубли: " + _money(event.get("rub"))
            if event.get("liquid_portfolio") is not None:
                money += " · ликвидный портфель " + _money(event.get("liquid_portfolio"))
            lines.append(money)
        holdings = event.get("holdings") or ()
        lines.append(f"Позиций: {len(holdings)} · заявок: {event.get('orders', 0)} · "
                     f"стоп-заявок: {event.get('stop_orders', 0)}")
        lines.extend(escape(f"  {item['name']}: {item['lots']} лот.") for item in holdings)
        lines.append(f"Привязок в составе: {event.get('bindings', 0)} · ревизия {event.get('generation', '—')}")
        if event.get("orders_enabled") is not None:
            lines.append("Режим: заявки к брокеру" if event.get("orders_enabled") else "Режим: только чтение счёта")
        if event.get("access_level"):
            lines.append("Токен: " + ACCESS_LABELS.get(event.get("access_level"), escape(str(event.get("access_level")))))
        lines.extend("⚠ " + escape(str(item)) for item in event.get("warnings") or ())
    elif kind == "refused":
        # Отказ допуска (add-account-contour): не сверка — ни расхождений, ни совета про заморозку.
        lines = [f"<b>{title} · ТРЕВОГА · Контур не стартует</b>"]
        if account and account != "…":
            lines.append(f"Счёт {account}")
        lines.append(escape(str(event.get("reason") or "причина не указана")))
        lines.append("Исправьте причину и запустите контур снова: PUT …/target {\"mode\": \"on\"}.")
    elif kind == "reconcile_alarm":
        lines = [f"<b>{title} · ТРЕВОГА · Сверка счёта</b>", f"Счёт {account}"]
        if event.get("reason"):
            lines.append(escape(event.get("reason")))
        for item in event.get("mismatches") or ():
            lines.append(escape(f"{item['instrument']}: {WHAT_LABELS.get(item['what'], item['what'])} — "
                                f"на счёте {item['account']}, по журналу {item['journal']}"))
        if event.get("frozen"):
            lines.append("Заморожены: " + escape(", ".join(event.get("frozen"))))
        lines.append("Снять заморозку: выровнять счёт и дождаться следующей сверки.")
    elif kind == "execution_hold":
        lines = [f"<b>{title} · ТРЕВОГА · Исполнение стоит</b>"]
        lines.extend(escape(f"{item['name']}: минутки не исполняются {item['minutes']} мин") for item in event.get("holds") or ())
        lines.append("Пока исполнение стоит, стоп по инструменту не проверяется. Подробности в bot_debug.log контура.")
    elif kind == "execution_resumed":
        lines = [f"<b>{title} · Исполнение возобновлено</b>"]
        lines.extend(escape(f"{item['name']}: после {item['minutes']} мин удержания") for item in event.get("holds") or ())
    elif kind == "guard_tripped":
        guard, detail = event.get("guard"), event.get("guard_detail") or {}
        lines = [f"<b>{title} · ТРЕВОГА · Предохранитель: {GUARD_TITLES.get(guard, escape(str(guard)))}</b>"]
        if guard == "daily_loss":
            lines.append(f"Убыток дня {_money(detail.get('loss', 0))} при лимите {_money(detail.get('limit', 0))} "
                         f"(капитал на начало дня {_money(detail.get('start_capital', 0))})")
            if detail.get("partial_day"):
                lines.append("Контур поднялся посреди дня: капитал — на момент подъёма.")
            if detail.get("missing_prices"):
                lines.append("Нет последней цены: " + escape(", ".join(detail["missing_prices"])))
            lines.append("Новые входы и доборы запрещены до 19:00 МСК. Позиции сопровождаются, стопы у брокера.")
        else:
            lines.append(f"Отказов брокера подряд: {detail.get('count', 0)}")
            lines.extend(escape(f"  {reason}") for reason in detail.get("reasons") or ())
            lines.append("Новые входы и доборы запрещены. Выходы и стопы работают.")
            resource = event.get("contour") or "sandbox"     # путь ресурса API = номер контура на брокере
            lines.append(f"Снять: разобраться с причиной и отправить POST /api/v1/{resource}/guards/reset.")
    elif kind == "guard_cleared":
        guard = event.get("guard")
        why = "новый торговый день" if event.get("reason") == "new-day" else "командой сброса"
        lines = [f"<b>{title} · Предохранитель снят: {GUARD_TITLES.get(guard, escape(str(guard)))}</b>",
                 f"Причина: {why}. Новые входы разрешены."]
    elif kind == "drift":
        lines = [f"<b>{title} · ⚠️ Правило отключения: {escape(str(event.get('binding')))}</b>",
                 escape(str(event.get("text") or "")),
                 "Робот ничего не выключает. Снять привязку — в составе контура или в паспорте."]
    elif kind == "catalog_changed":
        lines = [f"<b>{title} · Правка привязки</b>", escape(catalog_change_text(event)),
                 "Действует на новые входы; открытые сделки идут по своему плану."]
    elif kind == "reconcile_cleared":
        lines = [f"<b>{title} · Расхождение устранено</b>", f"Счёт {account} совпадает с журналом контура."]
        if event.get("unfrozen"):
            lines.append("Разморожены: " + escape(", ".join(event.get("unfrozen"))))
    else:
        lines = [f"<b>{title} · Контур остановлен</b>", f"Счёт {account}"]
        if event.get("reason"):
            lines.append("Причина: " + escape(event.get("reason")))
        if event.get("open_positions"):
            stops = event.get("broker_stops")
            if stops is None:
                lines.append(f"Открытых позиций на счёте: {event.get('open_positions')} — "
                             "стоп без контура не проверяется")
            elif stops >= event.get("open_positions"):
                lines.append(f"Открытых позиций на счёте: {event.get('open_positions')} · "
                             f"стоп-заявок у брокера: {stops} — позиции защищены без контура")
            else:
                lines.append(f"Открытых позиций на счёте: {event.get('open_positions')} · "
                             f"стоп-заявок у брокера: {stops} — ⚠️ не у всех позиций стоп у брокера")
    return "\n".join(lines)


def render_broker_order(event) -> str:
    title = CONTOUR_TITLES.get(event.get("contour"), escape(str(event.get("contour"))).upper())
    instrument = escape(event.instrument or "контракт не указан")
    return f"<b>{title} · {instrument}</b>\n{escape(order_line(event))}"


def render(event, *, root=False, tz_offset_hours=0):
    if event.type is EventType.BROKER_ACCOUNT:
        return render_broker_account(event)
    if event.type is EventType.BROKER_ORDER:
        return render_broker_order(event)
    visual = event.get("visual")
    instrument = escape(event.instrument or "контракт не указан")
    if event.type in {EventType.STARTUP_ANALYSIS, EventType.MARKET_DATA_STATUS}:
        def dated(value):
            if value is None:
                return "неизвестно"
            stamp = value if isinstance(value, datetime) else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if stamp.tzinfo is None:
                stamp = stamp.replace(tzinfo=timezone.utc)
            zone = "МСК" if tz_offset_hours == 3 else "UTC" if tz_offset_hours == 0 else f"UTC{tz_offset_hours:+g}"
            return stamp.astimezone(timezone(timedelta(hours=tz_offset_hours))).strftime("%d.%m.%Y %H:%M:%S") + " " + zone
        if event.type is EventType.STARTUP_ANALYSIS:
            lines = [f"<b>{instrument} · Стартовый обзор · {escape(event.timeframe)}</b>",
                     "Свеча закрылась: " + dated(event.bar_time),
                     "Опубликовано: " + dated(event.get("published_at")),
                     "Информационный результат, не принятая сделка",
                     f"Прогрев: {event.get('available_bars')}/{event.get('required_bars')}"]
            labels = {"HOLD": "Нет сигнала", "BUY": "Покупка (обзор)", "SELL": "Продажа (обзор)", "FILTERED": "Отклонено фильтром"}
            for row in event.get("results", ()):
                lines.append(escape(f"{row['strategy']} / {row['filter_profile']}: " + (row["reason"] or labels.get(row["outcome"], row["outcome"]))))
                if row["indicators"]:
                    lines.append(escape(row["indicators"]))
        else:
            labels = {"warming_up": "Прогрев", "waiting_bar": "Ожидание свечи", "delayed": "Задержка данных",
                      "coverage_blocked": "Неполное покрытие", "current": "Данные актуальны", "rate_limited": "Ожидание лимита API"}
            status = labels.get(event.get("data_state"), event.get("data_state"))
            if event.get("session") == "waiting_session":
                status = "Рынок закрыт, ожидаем возобновления торгов · " + status
            lines = [f"<b>{instrument} · {escape(event.timeframe)} · {escape(status)}</b>",
                     "Наблюдение: " + dated(event.get("observed_at")),
                     "Полученная свеча: " + dated(event.get("received_bar")),
                     "Последний анализ: " + dated(event.get("analyzed_bar")),
                     "Ожидаемый интервал: " + dated(event.get("expected_bar"))]
            if event.get("next_open"):
                lines.append("Следующее открытие: " + dated(event.get("next_open")))
            phase = {"trading": "Торги", "break": "Перерыв", "closed": "Рынок закрыт", "unknown": "Расписание неизвестно"}.get(event.get("phase"))
            if phase:
                lines.append("Фаза рынка: " + phase)
            break_kind = {"clearing": "Клиринг", "auction": "Аукцион", "intersession": "Межсессионный перерыв"}.get(event.get("break_kind"))
            if break_kind:
                lines.append("Причина перерыва: " + break_kind)
            next_event = event.get("next_event") or {}
            if next_event.get("at"):
                lines.append("Следующее событие: " + escape(next_event_label(next_event.get("kind"))) + " · " + dated(next_event["at"]))
            schedule_line = schedule_summary(event.get("schedule"))
            if schedule_line:
                lines.append("Расписание: " + escape(schedule_line))
            summary = ingestion_summary(event.get("ingestion"))
            if summary:
                lines.append(escape(summary))
        reason = data_reason(event, dated) if event.type is EventType.MARKET_DATA_STATUS else event.get("reason")
        if reason:
            lines.append("Причина: " + escape(reason))
        return "\n".join(lines)
    if not visual:
        role = event_role(event)
        side = "ПОКУПКА" if event.get("side") == "BUY" else "ПРОДАЖА" if event.get("side") == "SELL" else ""
        lines = [f"<b>{instrument} · {escape(role)} {side}</b>"]
        if event.type is EventType.SIGNAL:
            lines += ["В работе, ждёт подтверждения", f"Вход: {price(event.get('entry'))} · {quantity(event.get('quantity', 0))}",
                      f"СТОП: {price(event.get('stop'))}"]
            lines += [f"ЦЕЛЬ{i}: {price(target)} · объём неизвестен" for i, target in enumerate(event.get("targets", ()), 1)]
            lines += _plan_financial(event.payload)
        else:
            if event.get("price") is not None:
                lines.append(f"Исполнено: {quantity(event.get('quantity', 0))} по {price(event.get('price'))}")
            if event.get("gross_pnl") is not None:
                lines += _financial({"gross": event.get("gross_pnl"), "net": event.get("net_pnl"),
                                     "fees": event.get("fees_total"), "fees_known": event.get("fees_known", False),
                                     "fees_source": event.get("fee_source", "unknown"), "units": event.get("pnl_units", "RAW")})
        return "\n".join(lines)
    plan, state = visual["plan"], visual["state"]
    step, unit = visual.get("price_step"), visual["unit"]
    side = "ПОКУПКА" if visual["side"] == "BUY" else "ПРОДАЖА"
    role = event_role(event)
    lines = [f"<b>{instrument} · {side} · {timeframe_label(visual['timeframe'])}</b>"]
    if root or event.type is EventType.SIGNAL:
        status = PHASES.get(state['phase'], 'Статус неизвестен')
        entered = sum(f['quantity'] for f in visual['fills'] if f['role'] == 'OPEN') + sum(g['quantity'] for g in visual['fill_groups'] if g['role'] == 'OPEN')
        if state['phase'] in {'OPEN', 'BUILDING'} and 0 < entered < plan['quantity']:
            status += " · вход исполнен частично"
        lines += [f"<b>{status}</b>", "", "Первоначальный план:",
                  f"Вход: <code>{price(plan['entry'], step)}</code> · <b>{quantity(plan['quantity'], unit)}</b>"]
        if root and state["phase"] != "ENTRY_PENDING":
            lines.insert(2, "Текущий остаток: " + quantity(state["quantity"], unit))
            if state.get("stop") is not None and state["quantity"]:
                lines.insert(3, "Действующий СТОП: " + price(state["stop"], step))
            if state["phase"] == "CLOSED":
                lines[3:3] = _financial(visual["financial"])
        lines += _levels(plan, step, unit)
        if event.type is EventType.SIGNAL and not root:
            lines += [""] + _plan_financial(plan)
        if state["phase"] != "ENTRY_PENDING":
            lines += ["", "Текущий остаток: " + quantity(state["quantity"], unit)]
            if state.get("average_entry") is not None:
                lines.append("Средняя входа: " + price(state["average_entry"], step))
            if state.get("stop") is not None and state["quantity"]:
                lines.append("Действующий СТОП: " + price(state["stop"], step))
            history = [(f["time"], ROLES.get(f["role"], f["role"])) for f in visual["fills"] if f["role"] not in {"OPEN", "ADD"}]
            history += [(s["time"], "СТОП перенесён") for s in visual["stops"] if s["reason"] != "entry-protection"]
            roles = [role for _, role in sorted(history, key=lambda item: utc(item[0]))]
            if roles:
                lines.append("История: " + " → ".join(escape(r) for r in roles[-5:]))
        if state["phase"] == "CLOSED" and not root:
            lines += [""] + _financial(visual["financial"])
    elif role == "Итог":
        lines += ["<b>Сделка закрыта · остаток 0</b>", ""] + _financial(visual["financial"])
        lines += ["", "Как прошла сделка:"] + _history(visual, step, unit, tz_offset_hours)
    elif event.type is EventType.STOP_MOVED:
        stop = next((s for s in visual["stops"] if s["key"] == visual["event_key"]), None)
        lines += ["<b>СТОП перенесён и подтверждён</b>", ""]
        if stop:
            lines += ["Прежний СТОП: " + price(stop.get("old"), step), "Новый СТОП: <b>" + price(stop["new"], step) + "</b>"]
            if stop["reason"] == "cost-aware-break-even":
                lines.append("Новый СТОП учитывает уже полученную прибыль по целям и расходы всей сделки.")
        lines.append("Остаток: " + quantity(state["quantity"], unit))
        lines += _levels({"targets": state["targets"]}, step, unit, current=True)
        lines.append("Прежний уровень на графике — серый пунктир.")
    elif event.type in {EventType.TRADE_CANCELLED, EventType.ORDER_REJECTED}:
        lines += [f"<b>{escape(role)}</b>", "Статус сделки: " + PHASES.get(state["phase"], "неизвестен"),
                  "Остаток: " + quantity(state["quantity"], unit)]
        if state["quantity"]:
            lines.append("Открытая позиция сохранена; отмена/отказ относится к заявке.")
    else:
        fill = next((f for f in visual["fills"] if f["key"] == visual["event_key"]), None)
        partial = event.type in {EventType.TRADE_OPENED, EventType.POSITION_ADDED} and event.get("status") == "partial"
        if fill and fill["role"].startswith("ЦЕЛЬ"):
            target = next((t for t in state["targets"] if "ЦЕЛЬ" + str(t["number"]) == fill["role"]), None)
            partial = bool(target and target.get("filled", 0) < target["quantity"])
        lines += [f"<b>{escape(role)} · {'частично исполнена' if partial else 'подтверждено'}</b>"]
        if fill:
            verb = "Куплено" if fill["side"] == "BUY" else "Продано"
            lines.append(f"{verb}: {quantity(fill['quantity'], unit)} по <code>{price(fill['price'], step)}</code>")
            if fill["role"] == "REDUCE" and REASON_LABELS.get(fill.get("reason") or ""):
                # Только русская подпись: сырой код причины пользователю не показывается.
                lines.append("Причина: " + escape(REASON_LABELS[fill["reason"]]))
        if state.get("average_entry") is not None:
            lines.append("Средняя входа: " + price(state["average_entry"], step))
        lines += ["Остаток: " + quantity(state["quantity"], unit)] + _levels(state, step, unit, current=True)
        lines += [""] + _financial(visual["financial"], final=False)
    notes = chart_notes(visual, tz_offset_hours)
    if notes:
        lines.append("<i>График: " + "; ".join(notes) + ("; пропуски не дорисованы." if visual["market"]["gaps"] else ".") + "</i>")
    return "\n".join(lines)
