"""«Расчёты и решения» сигнала и сделки по трассам журнала (add-decision-trace-api, ``state-inspection``).

Трассы (``calculations``) журнала контура или прогона читаются только на чтение, одной транзакцией на ответ —
тем же снимком, что у ``…/trades`` (``src.bot.trades_view``). Сигнал — трассы с его ``signal_id`` (кроме
управления сделкой по свечам), сделка — шаги её входного сигнала и все трассы с её ``trade_id``. Судьба сигнала —
по итогу допуска ``signal.admission``; у сигналов до 2.25.0 — по сделке и первому отклонённому шагу.

Наружу не выходят биржевые тикеры и UID (короткое имя контракта), внутренние ``signal_id``/``trade_id``
(``s_…``/``t_…``) и значения секретов (``[скрыто]`` — тем же списком, что маскирует лог). Модуль без HTTP.
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from http import HTTPStatus
from pathlib import Path
from typing import Callable

from src.bot import control_views as views
from src.logging_setup import redact
from src.strategies.evidence import condition_from_step, is_signal_algorithm
from src.trade_journal.reasons import REASON_LABELS
from src.trade_management.models import _REJECTION_MESSAGES

ADMISSION = "signal.admission"
NO_NAME = "контракт не указан"
FULL, PARTIAL = "full", "partial"
OUTCOMES = ("trade", "filter", "clusters", "risk", "other")
OUTCOME_TITLES = {"trade": "Сделка", "filter": "Отсеял фильтр", "clusters": "Не пустили кластеры",
                  "risk": "Не пустил риск", "other": "Другое"}
# Время закрытия бара в signal_id без зоны: прогон истории (``TradingBot``) пишет его по МСК, живые контуры
# (``LiveAnalysis``) — по UTC. Надёжнее — ``bar_close`` трассы сигнала стратегии (UTC), он берётся первым.
_MSK = timezone(timedelta(hours=3))

# Судьба по коду отказа (design, решение 6); прочие коды — ``other``.
_RISK_CODES = frozenset({
    "zero-quantity", "risk-budget", "margin-budget", "risk-or-margin-budget", "broker-margin", "risk-below-floor",
    "margin-committed-by-pending-orders", "risk-cost-ratio", "slippage-risk-ratio", "payoff-below-floor",
    "cost-exceeds-reward", "stop-bounds-conflict-risk", "entry-price-deviation", "risk-state-unknown",
    "risk-limit-rejects-entry", "risk-cap",
})
_RISK_ALGORITHMS = frozenset({"portfolio.position_sizing", "portfolio.entry-economics", "portfolio.admission",
                              "portfolio.current-entry-price"})

# Подписи причин, которых нет в словарях журнала и допуска.
_REASON_TEXTS = {
    "admitted": "вход принят",
    "in-position": "сигнал пришёл при открытой сделке привязки",
    "unknown": "судьба сигнала не записана: сигнал записан до версии 2.25.0",
    "entry-not-filled": "вход не исполнен: заявка снята",
    "signal": "сигнал стратегии",
    "entry-allowed": "вход разрешён",
    "filter-allowed": "фильтра нет: сигнал проходит",
    "trend-opposes-entry": "тренд против входа",
    "screen1-not-confirmed": "старший ТФ не подтвердил",
    "screen2-not-confirmed": "промежуточный ТФ не подтвердил",
    "screens-not-confirmed": "старшие ТФ не подтвердили",
    "planned": "стоп и цели построены",
    "actions-planned": "есть действия",
    "no-action": "без действий",
    "risk-and-exposure-within-limits": "размер в пределах лимитов",
    "current-entry-price-allowed": "цена входа в пределах",
    "entry-price-deviation": "цена ушла от планового входа дальше предела",
    "broker-history": "по последним исполнениям брокера",
    "commission_pct": "по ставке из настроек",
    "climax": "кульминация объёма",
    "initiative": "инициатива по направлению",
    "no_evidence": "признаков нет",
    "candles_missing": "нет минутных свечей",
    "contract_mismatch": "контракт данных не совпал",
    "data_degraded": "данные кластеров неполные",
    "no_sigma_history": "мало истории для оценки",
    "no_coverage": "нет данных кластеров",
    "intraday-carry": "перенос через перерыв",
    "management-timeframe-mismatch": "сигнал с другого ТФ: сделку не сопровождает",
    "opposite-signal-management": "встречный сигнал при открытой сделке",
    "within-portfolio-budget": "в пределах бюджета портфеля",
}

# Правила словами по алгоритму (design, решение 5); профиль и фильтр подставляются из описаний частей.
_RULES = {
    "filter.raw": "Без фильтра: сигнал стратегии проходит как есть.",
    "filter.basic_levels": "По тренду: покупка запрещена при нисходящем тренде, продажа — при восходящем; "
                           "во флэте сигнал проходит.",
    "filter.triple_screen": "Старшие ТФ: покупка — если гистограмма MACD старшего ТФ растёт, а стохастик "
                            "промежуточного ТФ в зоне перепроданности; продажа — зеркально.",
    "filter.cluster": "Кластеры: вход на кульминации объёма запрещается (режим enforce) или только отмечается "
                      "(режим shadow).",
    "session.intraday": "Внутридневной вход — только внутри разрешённой торговой сессии и не позже, чем за "
                        "отведённые минуты до её конца.",
    "contour.stop": "При остановке контура или инструмента новые входы и доборы запрещены.",
    "portfolio.instrument-busy": "На одном контракте (или фьючерсной семье) сделку ведёт одна привязка — та, "
                                 "что вошла первой.",
    "portfolio.opposite-exposure": "Вход в сторону, противоположную незакрытой сделке на том же контракте, "
                                   "запрещён.",
    "portfolio.admission": "Риск всех открытых позиций должен быть известен, иначе вход запрещён.",
    "portfolio.commission-estimate": "Комиссия за контракт = цена × стоимость шага / шаг цены × ставка, "
                                     "округление вверх до копейки.",
    "portfolio.current-entry-price": "Цена сейчас не должна уйти от планового входа в худшую сторону дальше "
                                     "предела в долях риска (R).",
    "portfolio.position_sizing": "Размер — наибольшее число лотов, при котором риск до стопа, гарантийное "
                                 "обеспечение и предел объёма укладываются в лимиты портфеля.",
    "portfolio.entry-economics": "Сделка выгодна: плановая прибыль больше издержек, риск не меньше минимума, "
                                 "риск к издержкам и запас проскальзывания — в пределах порогов.",
    "management.opposite-signal": "Встречный сигнал при открытой сделке — по правилам профиля выхода: выход, "
                                  "частичный выход или без действия.",
    "management.timeframe": "Сигнал сопровождает сделку только со своего ТФ.",
    "execution.source_absent_minute": "Минуты без свечи у источника: стоп, цели и переоценка в эту минуту не "
                                      "срабатывают.",
    "execution.late_candle": "Свеча пришла с опозданием: если она могла задеть стоп или цель, это отмечается, "
                             "а уже записанные исполнения не переигрываются.",
    "execution.slippage_guard": "Цена исполнения входа не должна уйти от сигнальной в худшую сторону дальше "
                                "допустимой доли.",
    "management.stop-boundary": "Новый стоп должен быть по правильную сторону от цены: у покупки — ниже, "
                                "у продажи — выше.",
    "portfolio.addition-sizing": "Размер добора — наибольшее число лотов, при котором риск до нового стопа, "
                                 "будущие издержки и резервы укладываются в бюджет счёта.",
    "portfolio.maximum_additional_quantity": "Наибольший добор в лотах, который ещё помещается в лимиты риска "
                                             "и обеспечения.",
    "portfolio.reservation": "Кандидаты на вход по приоритету по очереди занимают свободный риск и обеспечение; "
                             "кому не хватило — отказ.",
}
_INPUT_TITLES = {
    "signal": "Сигнал", "bar_close": "Закрытие свечи", "timeframe": "ТФ", "window": "Окно, свечей",
    "price": "Цена", "entry_price": "Цена входа", "entry_reference": "Вход от", "instrument": "Инструмент",
    "trend": "Тренд", "sma_fast": "MA быстрая", "sma_slow": "MA медленная", "rsi": "RSI", "macd_signal": "MACD сигнальная",
    "stoch_k": "Стохастик %K", "stoch_d": "Стохастик %D", "stoch_k_prev": "%K прошлой свечи",
    "stoch_d_prev": "%D прошлой свечи", "bb_lower": "Нижняя полоса", "bb_upper": "Верхняя полоса", "close": "Закрытие",
    "risk_budget": "Лимит риска", "budget_base": "База бюджета", "portfolio_pct": "Доля капитала на риск",
    "used_risk": "Занятый риск", "free_risk": "Свободный риск", "used_margin": "Занятое ГО",
    "requested_quantity": "Запрошено лотов", "selected_quantity": "Выбрано лотов",
    "limiting_constraint": "Что ограничило", "candidate_quantity": "Лотов", "risk_amount": "Риск сделки",
    "entry": "Вход", "stop": "Стоп", "market": "Рынок", "max_entry_deviation_r": "Предел отклонения входа, R",
    "commission_pct": "Ставка комиссии", "price_step": "Шаг цены", "step_cost": "Стоимость шага",
    "source_execution_at": "Исполнение-источник ставки", "current_side": "Сторона сделки",
    "quantity": "Лотов в позиции", "rejections": "Отказы", "planned": "План построен", "trade": "Сделка",
    # Фильтр «Старшие ТФ».
    "screen1": "Экран 1 (старший ТФ)", "screen2": "Экран 2 (промежуточный ТФ)", "tf_htf": "Старший ТФ",
    "tf_int": "Промежуточный ТФ", "macd_hist": "Гистограмма MACD", "overbought": "Перекупленность",
    "oversold": "Перепроданность", "screen1_bars": "Свечей экрана 1", "screen2_bars": "Свечей экрана 2",
    # Кластеры, сессия, план и издержки.
    "mode": "Режим", "evidence": "Признаки", "thresholds": "Пороги", "range_position": "Положение в диапазоне",
    "range_2h": "Диапазон за 2 ч", "pre_move_sigma": "Ход до сигнала, σ", "entry_sessions": "Сессии входа",
    "entry_cutoff": "Последний вход", "flatten_at": "Закрыть до", "trading_date": "Торговый день",
    "cap": "Предел стопа", "floor": "Минимум стопа", "targets": "Цели", "parameters": "Параметры профиля",
    "reward_amount": "Плановая прибыль", "costs_amount": "Издержки", "slippage_amount": "Запас проскальзывания",
    "payoff_ratio": "Прибыль к риску", "min_risk": "Минимальный риск", "min_net_payoff": "Порог чистой прибыли",
    "min_risk_cost_ratio": "Порог риска к издержкам", "max_slippage_r": "Предел проскальзывания, R",
    "signal_price": "Цена сигнала", "confirmed_stop": "Подтверждённый стоп", "market_close": "Закрытие свечи",
    "blocking_trades": "Мешающие сделки", "exposure_key": "Контракт или семья", "side": "Сторона",
}
_STEP_TITLES = {
    "filter.cluster": "Кластеры", "session.intraday": "Сессия", "contour.stop": "Остановка контура",
    "portfolio.instrument-busy": "Инструмент занят", "portfolio.opposite-exposure": "Встречная позиция",
    "portfolio.admission": "Риск портфеля", "portfolio.commission-estimate": "Комиссия",
    "portfolio.current-entry-price": "Цена входа сейчас", "portfolio.position_sizing": "Размер позиции",
    "portfolio.entry-economics": "Издержки и выгода", "management.opposite-signal": "Встречный сигнал",
    "management.timeframe": "Сигнал другого ТФ", "execution.source_absent_minute": "Нет минутной свечи",
    "execution.late_candle": "Поздняя свеча", "execution.slippage_guard": "Проскальзывание входа",
    "management.stop-boundary": "Граница стопа", "portfolio.addition-sizing": "Размер добора",
    "portfolio.maximum_additional_quantity": "Наибольший добор", "portfolio.reservation": "Резерв риска",
}
_PLAIN_KINDS = {
    "filter.cluster": "clusters", "portfolio.commission-estimate": "costs", "portfolio.current-entry-price": "price",
    "portfolio.position_sizing": "size", "portfolio.entry-economics": "economics",
    "portfolio.instrument-busy": "admission", "portfolio.opposite-exposure": "admission",
    "portfolio.admission": "admission", "portfolio.reservation": "size", "portfolio.addition-sizing": "size",
    "portfolio.maximum_additional_quantity": "size", "management.stop-boundary": "management",
}
_TICKER_UNITS = ("instrument-id", "instrument-ticker")

_ROWS = ("SELECT rowid, calculation_id, algorithm, algorithm_version, outcome, reason, signal_id, trade_id, "
         "created_at, input_json, steps_json, rounding_json, output_json FROM calculations ")


def signal_ref(signal_id: str) -> str:
    """Непрозрачный ``id`` сигнала: ``signal_id`` журнала содержит адрес контракта."""
    return "s_" + hashlib.sha256(signal_id.encode("utf-8")).hexdigest()[:16]


def reason_text(code: str | None) -> str:
    text = str(code or "")
    if text in _REASON_TEXTS:
        return _REASON_TEXTS[text]
    if text in _REJECTION_MESSAGES:
        return _REJECTION_MESSAGES[text]
    if text in REASON_LABELS or text.startswith("tp:"):
        from src.trade_journal.reasons import reason_label

        return reason_label(text)
    return text


def outcome_of(code: str | None, algorithm: str | None = None) -> str:
    """Судьба сигнала по коду отказа (или алгоритму отклонившего шага у сигналов до 2.25.0)."""
    if code == "cluster-climax" or algorithm == "filter.cluster":
        return "clusters"
    if code == "filter-rejected" or (algorithm or "").startswith("filter."):
        return "filter"
    if code in _RISK_CODES or algorithm in _RISK_ALGORITHMS:
        return "risk"
    return "other"


def step_kind(algorithm: str) -> str:
    if is_signal_algorithm(algorithm):
        return "signal"
    if algorithm in _PLAIN_KINDS:
        return _PLAIN_KINDS[algorithm]
    if algorithm.startswith("filter."):
        return "filter"
    if algorithm.startswith("profile.") and algorithm.endswith(".plan"):
        return "plan"
    if algorithm.startswith("profile.") or algorithm.startswith("management."):
        return "management"
    if algorithm.startswith(("session.", "contour.")):
        return "admission"
    return "other"


def step_title(algorithm: str) -> str:
    kind = step_kind(algorithm)
    middle = algorithm.split(".")[1] if algorithm.count(".") >= 2 else ""
    if kind == "signal":
        return "Сигнал стратегии" + _part_title("strategy", middle)
    if kind == "filter":
        return "Фильтр" + _part_title("filter", algorithm.split(".", 1)[1])
    if kind == "plan":
        return "Стоп и цели" + _part_title("profile", middle)
    if algorithm.startswith("profile.") and algorithm.endswith(".manage"):
        return "Управление сделкой" + _part_title("profile", middle)
    return _STEP_TITLES.get(algorithm, algorithm)


def step_rule(algorithm: str) -> str | None:
    if algorithm in _RULES:
        return _RULES[algorithm]
    kind = step_kind(algorithm)
    middle = algorithm.split(".")[1] if algorithm.count(".") >= 2 else ""
    if kind == "plan":
        return f"Профиль выхода{_part_title('profile', middle)} строит стоп и цели от сигнала и рынка; " \
               "без допустимого стопа плана нет."
    if algorithm.startswith("profile.") and algorithm.endswith(".manage"):
        return f"Профиль выхода{_part_title('profile', middle)} на новой свече: перенос стопа, частичный выход " \
               "или выход."
    return None


def _part_title(kind: str, name: str) -> str:
    """« «Название»» части из описаний робота; неизвестная часть — пусто."""
    try:
        if kind == "strategy":
            from src.strategies.registry import strategy_about

            title = strategy_about(name).title
        elif kind == "filter":
            from src.decision.filters import filter_about

            title = filter_about(name).title
        else:
            from src.trade_management.pipeline import PROFILE_CLASSES

            title = PROFILE_CLASSES[name].ABOUT.title
    except (KeyError, AttributeError, ValueError, ImportError):
        return ""
    return f" «{title}»"


# --- сигнал из signal_id -------------------------------------------------------
@dataclass(frozen=True)
class SignalKey:
    """Разбор ``{привязка}:{инструмент}:{ТФ}:{закрытие бара МСК}:{BUY|SELL}``."""

    assignment_id: str | None
    instrument_id: str | None
    timeframe: str | None
    at: datetime | None
    side: str | None


def parse_signal_id(signal_id: str, zone: timezone = timezone.utc) -> SignalKey:
    """``zone`` — пояс времени в ``signal_id``: МСК у журнала прогона истории, UTC у контуров."""
    parts = signal_id.split(":")
    if len(parts) < 7 or parts[-1] not in ("BUY", "SELL"):
        side = parts[-1] if parts and parts[-1] in ("BUY", "SELL") else None
        return SignalKey(None, None, None, None, side)
    try:
        moment = datetime.fromisoformat(":".join(parts[-4:-1]))
    except ValueError:
        moment = None
    if moment is not None:
        moment = (moment.replace(tzinfo=zone) if moment.tzinfo is None else moment).astimezone(timezone.utc)
    return SignalKey(":".join(parts[:-6]) or None, parts[-6], parts[-5], moment, parts[-1])


# --- трассы журнала ------------------------------------------------------------
@dataclass
class _Row:
    rowid: int
    calculation_id: str
    algorithm: str
    version: str
    outcome: str
    reason: str | None
    signal_id: str | None
    trade_id: str | None
    created_at: str
    inputs: dict = field(default_factory=dict)
    steps: list = field(default_factory=list)
    rounding: list = field(default_factory=list)
    result: dict = field(default_factory=dict)


def _row(record: tuple) -> _Row:
    return _Row(record[0], record[1], record[2], record[3], record[4], record[5], record[6], record[7], record[8],
                _loads(record[9], {}), _loads(record[10], []), _loads(record[11], []), _loads(record[12], {}))


def _loads(text, default):
    try:
        return json.loads(text) if text else default
    except (TypeError, ValueError):
        return default


def _signal_step(row: _Row) -> bool:
    """Трасса — шаг расчёта сигнала, а не управление сделкой по свечам или защита сделки."""
    if row.algorithm == ADMISSION:
        return False
    if row.algorithm.startswith("profile.") and row.algorithm.endswith(".manage"):
        return False
    return not (row.trade_id and row.algorithm.startswith(("session.", "contour.", "execution.")))


@dataclass
class _Trade:
    trade_id: str
    assignment_id: str
    instrument_id: str | None
    signal_id: str | None
    phase: str
    quantity: int
    filled: bool


@dataclass
class _Fate:
    code: str
    reason: str | None
    trade: _Trade | None
    recorded: str


class TraceReader:
    """Расчёты одного журнала: ``journal`` — ``_Journal`` снимка ``trades_view``, ``base`` — адрес ресурсов журнала
    (``/api/v1/emulation``, ``/api/v1/history/{run}``), ``stage``/``run`` — для ссылки на сигналы привязки."""

    def __init__(self, journal, *, base: str, stage: str, run: str | None = None,
                 strategies: Callable[[str], str | None] | None = None) -> None:
        self._journal = journal
        self._base = base
        self._stage = stage
        self._run = run
        self._strategies = strategies or (lambda assignment_id: None)
        self._zone = _MSK if stage == "history" else timezone.utc
        connection = journal._connection
        self._names: dict[str, str] = dict(journal._names)
        self._trades = {row[0]: _Trade(str(row[0]), str(row[1]), row[2], row[3], str(row[4]), int(row[5] or 0),
                                       bool(row[6]))
                        for row in connection.execute(
                            "SELECT t.trade_id, t.assignment_id, t.instrument_id, t.signal_id, t.phase, "
                            "COALESCE(p.quantity, 0), EXISTS(SELECT 1 FROM fills f JOIN orders o "
                            "ON o.order_id = f.order_id WHERE f.trade_id = t.trade_id AND "
                            "(o.action_type LIKE 'OPEN%' OR o.action_type LIKE 'ADD%')) "
                            "FROM trades t LEFT JOIN positions p ON p.trade_id = t.trade_id")}
        self._by_signal = {trade.signal_id: trade for trade in self._trades.values() if trade.signal_id}
        self._results: dict[str, str | None] | None = None

    # --- ресурсы -------------------------------------------------------------
    def signal(self, ref: str) -> dict | None:
        signal_id = self._resolve_signal(ref)
        if signal_id is None:
            return None
        rows = self._rows("WHERE signal_id = ?", (signal_id,))
        return self._trace(signal_id, rows, trade=None)

    def trade(self, ref: str) -> dict | None:
        from src.bot.trades_view import trade_ref

        trade = next((item for item in self._trades.values() if trade_ref(item.trade_id) == ref), None)
        if trade is None:
            return None
        signal_id = trade.signal_id or trade.trade_id
        rows = self._rows("WHERE signal_id = ? OR trade_id = ?", (signal_id, trade.trade_id))
        return self._trace(signal_id, rows, trade=trade)

    def signals(self, assignment_id: str) -> list[dict]:
        """Все сигналы привязки журнала с судьбой, новые первыми: ``{signal_id, at, side, price, fate, steps}``."""
        records = self._journal._connection.execute(
            "SELECT rowid, calculation_id, algorithm, algorithm_version, outcome, reason, signal_id, trade_id, "
            "created_at, CASE WHEN algorithm LIKE 'strategy.%.signal' THEN input_json END, NULL, NULL, NULL "
            "FROM calculations WHERE assignment_id = ? AND signal_id IS NOT NULL ORDER BY created_at, rowid",
            (assignment_id,)).fetchall()
        grouped: dict[str, list[_Row]] = {}
        for record in records:
            row = _row(record)
            grouped.setdefault(row.signal_id, []).append(row)
        result = []
        for signal_id, rows in grouped.items():
            key = parse_signal_id(signal_id, self._zone)
            if key.side is None:
                continue
            trade = self._by_signal.get(signal_id)
            steps = [row for row in rows if _signal_step(row)]
            # Сигнал — первая трасса с ним: управление чужой сделкой без своих шагов сигнала не делает.
            if not steps and trade is None and not any(row.algorithm == ADMISSION for row in rows):
                continue
            fate = self._fate(rows, trade)
            price = next((row.inputs.get("price", {}).get("value") for row in rows if is_signal_algorithm(row.algorithm)),
                         None)
            result.append({"signal_id": signal_id, "at": _bar_close(rows) or key.at, "side": key.side, "price": _decimal_text(price),
                           "fate": fate, "steps": len(steps)})
        result.sort(key=lambda item: (item["at"] or datetime.min.replace(tzinfo=timezone.utc), item["signal_id"]),
                    reverse=True)
        return result

    def summary(self, item: dict) -> dict:
        ref = signal_ref(item["signal_id"])
        return self.clean({"id": ref, "at": _iso(item["at"]), "side": item["side"], "price": item["price"],
                           "outcome": self._outcome_payload(item["fate"]), "recorded": item["fate"].recorded,
                           "steps": item["steps"],
                           "_links": views.links(trace=f"{self._base}/signals/{ref}")})

    # --- сборка --------------------------------------------------------------
    def _trace(self, signal_id: str, rows: list[_Row], trade: _Trade | None) -> dict:
        key = parse_signal_id(signal_id, self._zone)
        own = self._by_signal.get(signal_id)
        fate = self._fate([row for row in rows if row.signal_id == signal_id], own)
        signal_rows = [row for row in rows if row.signal_id == signal_id and _signal_step(row)]
        if trade is not None:
            extra = [row for row in rows if row.trade_id == trade.trade_id and row not in signal_rows
                     and row.algorithm != ADMISSION]
            shown = sorted(signal_rows + extra, key=lambda row: (row.created_at, row.rowid))
        else:
            shown = signal_rows
        assignment_id = key.assignment_id or (own.assignment_id if own else None) or (
            trade.assignment_id if trade else None)
        price = next((row.inputs.get("price", {}).get("value") for row in shown if is_signal_algorithm(row.algorithm)),
                     None)
        instrument_id = key.instrument_id or (own.instrument_id if own else None)
        binding = {"id": assignment_id, "strategy": self._strategies(assignment_id) if assignment_id else None,
                   "timeframe": key.timeframe}
        ref = signal_ref(signal_id)
        links = {"self": f"{self._base}/signals/{ref}" if trade is None else
                 f"{self._base}/trades/{_trade_ref(trade.trade_id)}/trace"}
        if assignment_id:
            links["binding"] = f"{views.CATALOG_BINDINGS}/{assignment_id}"
            query = f"?stage={self._stage}" + (f"&run={self._run}" if self._run else "")
            links["signals"] = f"{views.CATALOG_BINDINGS}/{assignment_id}/signals{query}"
        if fate.trade is not None and trade is None:
            links["trade"] = f"{self._base}/trades/{_trade_ref(fate.trade.trade_id)}/trace"
        if trade is not None:
            links["signal"] = f"{self._base}/signals/{ref}"
        payload = {
            "signal": {"id": ref, "at": _iso(_bar_close(rows) or key.at), "side": key.side, "price": _decimal_text(price),
                       "timeframe": key.timeframe, "strategy": binding["strategy"], "binding": binding,
                       "instrument": self._name(instrument_id)},
            "outcome": self._outcome_payload(fate),
            "recorded": fate.recorded,
            "steps": [self._step(index, row) for index, row in enumerate(shown, start=1)],
            "_links": views.links(**links),
        }
        return self.clean(payload)

    def _step(self, n: int, row: _Row) -> dict:
        step = {
            "n": n, "kind": step_kind(row.algorithm), "title": step_title(row.algorithm),
            "at": _iso_text(row.created_at), "algorithm": row.algorithm, "version": row.version,
            "status": "rejected" if row.outcome == "REJECTED" else "accepted",
            "reason": {"code": row.reason or "", "text": reason_text(row.reason)},
            "inputs": [_value(name, item) for name, item in row.inputs.items()],
            "rule": step_rule(row.algorithm),
            "formula": [{"formula": str(part.get("formula") or ""),
                         "operands": [_value(name, item) for name, item in (part.get("operands") or {}).items()],
                         "result": _value("result", part.get("result") or {})} for part in row.steps],
            "rounding": [{"rule": str(item.get("rule") or ""), "unrounded": _value("unrounded", item.get("unrounded") or {}),
                          "rounded": _value("rounded", item.get("rounded") or {})}
                         for item in row.rounding if _real_rounding(item)],
            "result": _value("result", row.result),
        }
        if step["kind"] == "signal" and row.steps:
            conditions = [condition_from_step(part) for part in row.steps[:-1]]
            step["conditions"] = [{**item, "values": [_value(name, value) for name, value in item["values"].items()]}
                                  for item in conditions if item is not None]
            step["rule"] = str(row.steps[-1].get("formula") or "") or None
        return step

    def _fate(self, rows: list[_Row], trade: _Trade | None) -> _Fate:
        admissions = [row for row in rows if row.algorithm == ADMISSION]
        has_signal = any(is_signal_algorithm(row.algorithm) for row in rows)
        recorded = FULL if admissions and has_signal else PARTIAL
        if admissions:
            last = admissions[-1]
            linked = self._trades.get(last.trade_id) if last.trade_id else None
            if last.reason == "admitted" and linked is not None:
                return self._trade_fate(linked, recorded)
            if last.reason == "in-position":
                return _Fate("other", "in-position", linked, recorded)
            if last.outcome == "REJECTED":
                return _Fate(outcome_of(last.reason), last.reason, None, recorded)
        if trade is not None:
            return self._trade_fate(trade, recorded)
        owned = next((row for row in rows if row.algorithm.startswith("management.") and row.trade_id), None)
        if owned is not None:
            return _Fate("other", "in-position", self._trades.get(owned.trade_id), recorded)
        rejected = next((row for row in rows if row.outcome == "REJECTED" and row.algorithm != ADMISSION), None)
        if rejected is not None:
            return _Fate(outcome_of(rejected.reason, rejected.algorithm), rejected.reason, None, recorded)
        return _Fate("other", "unknown", None, recorded)

    def _trade_fate(self, trade: _Trade, recorded: str) -> _Fate:
        if not trade.filled and trade.phase in ("CLOSED", "CANCELLED", "REJECTED", "ERROR"):
            return _Fate("other", "entry-not-filled", trade, recorded)
        return _Fate("trade", "admitted", trade, recorded)

    def _outcome_payload(self, fate: _Fate) -> dict:
        trade = None
        if fate.trade is not None:
            trade = {"id": _trade_ref(fate.trade.trade_id), "state": self._state(fate.trade),
                     "result_r": self._result_r(fate.trade)}
        return {"code": fate.code, "title": OUTCOME_TITLES[fate.code],
                "reason": None if fate.reason is None else {"code": fate.reason, "text": reason_text(fate.reason)},
                "trade": trade}

    @staticmethod
    def _state(trade: _Trade) -> str:
        if trade.phase in ("CANCELLED", "REJECTED", "ERROR") or (trade.phase == "CLOSED" and not trade.filled):
            return "cancelled"
        if trade.phase == "CLOSED":
            return "closed"
        return "open" if trade.quantity > 0 else "pending"

    def _result_r(self, trade: _Trade) -> str | None:
        if self._state(trade) != "closed":
            return None
        if self._results is None:
            self._results = {}
            for outcomes in self._journal.outcomes(None).values():
                for item in outcomes:
                    self._results[item.ref] = None if item.result_r is None else str(item.result_r)
        return self._results.get(_trade_ref(trade.trade_id))

    def _rows(self, where: str, params: tuple) -> list[_Row]:
        records = self._journal._connection.execute(_ROWS + where + " ORDER BY created_at, rowid", params).fetchall()
        return [_row(record) for record in records]

    def _resolve_signal(self, ref: str) -> str | None:
        for (signal_id,) in self._journal._connection.execute(
                "SELECT DISTINCT signal_id FROM calculations WHERE signal_id IS NOT NULL"):
            if signal_ref(signal_id) == ref:
                return signal_id
        return None

    def _name(self, instrument_id: str | None) -> str | None:
        return None if instrument_id is None else self._names.get(instrument_id)

    # --- очистка -------------------------------------------------------------
    def clean(self, payload):
        """Тикеры и UID → короткое имя, внутренние id → ``s_``/``t_``, секреты → ``[скрыто]``."""
        replacements: dict[str, str] = {}
        for trade in self._trades.values():
            replacements[trade.trade_id] = _trade_ref(trade.trade_id)
            if trade.signal_id:
                replacements.setdefault(trade.signal_id, signal_ref(trade.signal_id))
            if trade.instrument_id:
                replacements.setdefault(str(trade.instrument_id), self._names.get(str(trade.instrument_id)) or NO_NAME)
        for ticker, name in self._names.items():
            replacements.setdefault(ticker, name or NO_NAME)
        return _Cleaner(replacements, self._names).walk(payload)


class _Cleaner:
    def __init__(self, replacements: dict[str, str], names: dict[str, str]) -> None:
        self._exact = replacements
        self._names = names
        # Внутренние id (с двоеточиями) — подстрокой; тикеры и UID — целым словом, длинные первыми.
        keys = sorted((key for key in replacements if key and replacements[key] != key), key=len, reverse=True)
        self._pattern = re.compile("|".join(
            re.escape(key) if ":" in key else rf"(?<![\w-]){re.escape(key)}(?![\w-])" for key in keys)) if keys else None

    def walk(self, value):
        if isinstance(value, dict):
            if set(value) == {"name", "title", "value", "unit"} and value["unit"] in _TICKER_UNITS:
                return {**value, "value": self._ticker(value["value"])}
            if set(value) == {"name", "title", "value", "unit"} and value["unit"] == "trade-ids":
                return {**value, "value": [_trade_ref(str(item)) for item in value["value"] or ()]}
            return {self.text(str(key)): self.walk(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.walk(item) for item in value]
        if isinstance(value, str):
            return self.text(value)
        return value

    def _ticker(self, value) -> str:
        """Значение с единицей тикера: короткое имя, иначе заглушка — сам тикер наружу не выходит."""
        text = "" if value is None else str(value)
        return self._names.get(text) or NO_NAME

    def text(self, text: str) -> str:
        if self._pattern is not None:
            text = self._pattern.sub(lambda match: self._exact[match.group(0)], text)
        return redact(text)


# --- мелочи -------------------------------------------------------------------
def _trade_ref(trade_id: str) -> str:
    from src.bot.trades_view import trade_ref

    return trade_ref(trade_id)


def _value(name: str, item) -> dict:
    item = item if isinstance(item, dict) else {"value": item, "unit": ""}
    return {"name": name, "title": _INPUT_TITLES.get(name), "value": item.get("value"), "unit": str(item.get("unit") or "")}


def _real_rounding(item: dict) -> bool:
    rule = str(item.get("rule") or "")
    return rule != "no rounding" or (item.get("unrounded") or {}).get("value") != (item.get("rounded") or {}).get("value")


def _bar_close(rows: list[_Row]) -> datetime | None:
    """Закрытие сигнальной свечи из трассы сигнала стратегии (UTC); у сигналов до 2.25.0 её нет."""
    for row in rows:
        if is_signal_algorithm(row.algorithm):
            text = (row.inputs.get("bar_close") or {}).get("value")
            moment = _parse(text)
            if moment is not None:
                return moment
    return None


def _parse(text) -> datetime | None:
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def _decimal_text(value) -> str | None:
    if value is None:
        return None
    text = str(value)
    return text if re.fullmatch(r"-?[0-9]+(\.[0-9]+)?", text) else None


def _iso(moment: datetime | None) -> str | None:
    return None if moment is None else moment.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _iso_text(text: str | None) -> str | None:
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return _iso(moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc))


def journal_error(status: HTTPStatus, detail: str):
    from src.bot.trades_view import TradesError

    return TradesError(status, "NOT_FOUND", detail)


def read_trace(path: Path | None, *, base: str, stage: str, run: str | None, strategies, what: str, ref: str) -> dict:
    """Расчёты сигнала (``what = signal``) или сделки (``trade``) журнала; нет — ``TradesError 404``."""
    from src.bot.trades_view import _Snapshot

    import sqlite3

    from src.bot.trades_view import _unavailable

    with _Snapshot(path, lambda assignment_id, trade_id: {"id": assignment_id}) as journal:
        if journal is None:
            raise journal_error(HTTPStatus.NOT_FOUND, "Журнала нет: расчётов нет.")
        try:
            reader = TraceReader(journal, base=base, stage=stage, run=run, strategies=strategies)
            payload = reader.signal(ref) if what == "signal" else reader.trade(ref)
        except sqlite3.Error as exc:
            raise _unavailable(exc) from None
    if payload is None:
        raise journal_error(HTTPStatus.NOT_FOUND, f"{'Сигнала' if what == 'signal' else 'Сделки'} {ref!r} в журнале нет.")
    return payload
