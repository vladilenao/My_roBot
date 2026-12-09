"""Ресурс API контура вида «счёт»: ``/api/v1/account`` («Счёт») и ``/api/v1/finam`` («Счёт Финам»).

Тот же ресурс, что у песочницы (add-account-contour), кроме: в ``current`` —
факты допуска; при ``orders = false`` команды состава отвечают ``409 ACCOUNT_READ_ONLY``
(enable-live-trading); ``close_all`` — остановка и снятие привязки — только с
``confirm: true``. В состав принимается любая активная привязка справочника, состав песочницы не нужен;
у участника — правило отключения ``drift`` (add-launch-guard). Свои части экземпляра (add-finam-contour, решение 13) передаёт точка
сборки: базовый путь, заголовок, брокер, секция конфига, дополнения сверки (у «Счёта» —
разведка комиссий), есть ли сравнение. Веток по номеру контура здесь нет.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timezone
from http import HTTPStatus
from pathlib import Path

from src.assembly.core_state import CLOSE_ALL, STOP_MODES
from src.bot import control_views as views
from src.bot.launch_control import BadCommand
from src.bot.sandbox_control import MODES, SandboxControl, _ids
from src.trade_journal.stats import (DRIFT_HIGHEST, DRIFT_LOWEST, DRIFT_MIN_TRADES, DRIFT_TRIGGERED, drift_check,
                                     drift_place, drift_rule)

_UNREADABLE = object()
#: Поля ``drift`` в теле нет: новым привязкам — правило по умолчанию, активным — без изменений (add-launch-guard).
NO_DRIFT = object()


def _drift(body: dict):
    """Поле ``drift`` тела: ``NO_DRIFT``, ``None`` или ``{"min_trades": N, "run": id}`` с проверкой."""
    if "drift" not in body:
        return NO_DRIFT
    value = body["drift"]
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) - {"min_trades", "run"}:
        raise BadCommand("INVALID_REQUEST", "drift — null или {\"min_trades\": N, \"run\": \"id прогона\"}.")
    count = value.get("min_trades", DRIFT_MIN_TRADES)
    if isinstance(count, bool) or not isinstance(count, int) or not DRIFT_LOWEST <= count <= DRIFT_HIGHEST:
        raise BadCommand("INVALID_REQUEST", f"drift.min_trades — целое от {DRIFT_LOWEST} до {DRIFT_HIGHEST}.")
    run = value.get("run")
    if run is not None and (not isinstance(run, str) or not run.strip()):
        raise BadCommand("INVALID_REQUEST", "drift.run — id прогона истории.")
    return {"min_trades": count, "run": None if run is None else run.strip()}


def _confirm(body: dict) -> bool:
    confirm = body.get("confirm", False)
    if not isinstance(confirm, bool):
        raise BadCommand("INVALID_REQUEST", "confirm — true или false.")
    return confirm


def parse_account_target(body) -> tuple[str, tuple[str, ...] | None, bool, object]:
    """Тело ``PUT /api/v1/account/target`` → ``(режим, привязки, подтверждение, drift)``; привязки и ``drift`` —
    только у ``on``, ``drift`` — только вместе с ``bindings``."""
    if not isinstance(body, dict) or body.get("mode") not in MODES:
        raise BadCommand("INVALID_REQUEST", "Тело — {\"mode\": \"on\", \"bindings\": [...]}, {\"mode\": \"no_entries\"} "
                                            "или {\"mode\": \"close_all\", \"confirm\": true}.")
    unknown = set(body) - {"mode", "bindings", "confirm", "drift"}
    if unknown:
        raise BadCommand("INVALID_REQUEST", f"Неизвестные поля: {', '.join(sorted(unknown))}.")
    confirm = _confirm(body)
    if body["mode"] != views.MODE_ON:
        if "bindings" in body or "drift" in body:
            raise BadCommand("INVALID_REQUEST", "bindings и drift передаются только с mode = on.")
        return body["mode"], None, confirm, NO_DRIFT
    if "drift" in body and "bindings" not in body:
        raise BadCommand("INVALID_REQUEST", "drift передаётся только вместе с bindings.")
    return (views.MODE_ON, (_ids(body["bindings"], required=False) if "bindings" in body else None), confirm,
            _drift(body))


def parse_account_bindings(body, *, remove: bool) -> tuple[tuple[str, ...], str, bool, object]:
    """Тело ``POST /api/v1/account/bindings[/remove]`` → ``(привязки, режим снятия, подтверждение, drift)``."""
    allowed = {"bindings", "mode", "confirm"} if remove else {"bindings", "confirm", "drift"}
    if not isinstance(body, dict) or "bindings" not in body or set(body) - allowed:
        raise BadCommand("INVALID_REQUEST", "Тело — {\"bindings\": [...]}" +
                         (", \"mode\": \"no_entries\" | \"close_all\", \"confirm\": true" if remove
                          else ", \"drift\": {...} | null") + ".")
    mode = body.get("mode", "no_entries")
    if mode not in STOP_MODES:
        raise BadCommand("INVALID_REQUEST", "mode — no_entries или close_all.")
    return _ids(body["bindings"], required=True), mode, _confirm(body), (NO_DRIFT if remove else _drift(body))


class AccountControl(SandboxControl):
    TITLE = "Счёт"
    BASE = views.ACCOUNT
    TRADES_IN = "account"

    def __init__(self, *, orders_enabled: bool = False, base: str | None = None, title: str | None = None,
                 provider: str | None = None, section: str | None = None,
                 reconcile_extras: Callable[[Path], dict] | None = None, comparison: bool = True, guards: bool = True,
                 drift_base: Callable[[str, str | None], tuple[dict | None, str | None]] | None = None,
                 trades=None, clock: Callable[[], datetime] | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.orders_enabled = orders_enabled
        # База правила отключения при запуске (``BindingStats.drift_baseline``) и журнал контура (``ContourTrades``).
        self._drift_base = drift_base or (lambda binding, run: (None, None))
        self._trades = trades
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        if base is not None:
            self.BASE = base
        if title is not None:
            self.TITLE = title
        self.TRADES_IN = self.kind
        self.provider = provider                     # брокер адаптера: tinvest · finam
        self.section = section or self.kind          # секция [contours.<номер>] в тексте «только чтение»
        self._reconcile_extras = reconcile_extras    # у «Счёта» — разведка комиссий (точка сборки)
        self.comparison = comparison and orders_enabled   # сравнение с песочницей и эмуляцией — с заявками
        self.guards = guards                              # сброс предохранителя «отказы подряд»

    def _links(self) -> dict:
        extra = {"comparison": self.BASE + "/comparison"} if self.comparison else {}
        return views.links(self=self.BASE, target=self.BASE + "/target", bindings=self.BASE + "/bindings",
                           reconcile=self.BASE + "/reconcile", log=self.BASE + "/log", **extra,
                           **views.trading_links(self.BASE))

    def _action_list(self, names) -> list[dict]:
        allowed = ("start", "stop", "stop-close-all") + (("add-bindings", "guards-reset") if self.orders_enabled else ())
        return views.account_action_list([name for name in names if name in allowed], self.BASE, self.TITLE)

    @staticmethod
    def _current(status) -> dict | None:
        current = SandboxControl._current(status)
        if current is not None:
            current["admission"] = status.get("admission")
        return current

    def _member_view(self, member, status, running: bool) -> dict:
        view = super()._member_view(member, status, running)
        view["_actions"] = (views.account_binding_actions(member.key, member.active, self.BASE)
                            if self.orders_enabled else [])
        return view

    def view(self) -> dict:
        # ``orders`` — заявки включены настройкой (add-finam-orders): виден и у остановленного контура.
        return {**super().view(), "broker": self.provider, "orders": self.orders_enabled}

    def summary(self) -> dict:
        return {**super().summary(), "broker": self.provider, "drift_triggered": self.drift_triggered()}

    # --- правило отключения (add-launch-guard) ---------------------------------
    def _rules(self, active_only: bool = False) -> dict[str, dict]:
        desired = self._desired()
        return {member.key: member.drift for member in (desired.members if desired else ())
                if member.drift is not None and (member.active or not active_only)}

    def _live(self, rules: dict) -> object:
        """Сделки привязок с правилом из журнала контура: ``JournalOutcomes``, ``None`` — журнала нет,
        ``_UNREADABLE`` — не читается."""
        from src.bot.trades_view import TradesError

        if not rules or self._trades is None:
            return None
        try:
            return self._trades.outcomes(list(rules))
        except TradesError:
            return _UNREADABLE

    def _check(self, rule: dict, live, binding: str) -> dict:
        outcomes = None if live is _UNREADABLE else (() if live is None else live.closed.get(binding, ()))
        return drift_check(rule, outcomes, drift_place(self.TITLE))

    def drift_triggered(self) -> list[dict]:
        """Сработавшие правила активных участников для «Обзора»; журнал не читается — пусто."""
        rules = self._rules(active_only=True)
        live = self._live(rules)
        if live is _UNREADABLE:
            return []
        found = []
        for binding, rule in rules.items():
            check = self._check(rule, live, binding)
            if check["state"] == DRIFT_TRIGGERED:
                found.append({"binding": binding, "triggered_at": check["triggered_at"]})
        return found

    def _drift_rules(self, ids, request) -> tuple[dict[str, dict | None], list[tuple[str, str]]]:
        """Правила для привязок команды: база — заданный прогон или главный; отказы — за чужой прогон."""
        if request is None:
            return {item: None for item in ids}, []
        spec = {"min_trades": DRIFT_MIN_TRADES, "run": None} if request is NO_DRIFT else request
        since = self._clock()
        rules, refused = {}, []
        for item in ids:
            baseline, reason = self._drift_base(item, spec["run"])
            if reason is not None:
                refused.append((item, reason))
            else:
                rules[item] = drift_rule(spec["min_trades"], since, baseline)
        return rules, refused

    def bindings(self) -> dict:
        payload = super().bindings()
        rules = self._rules()
        live = self._live(rules)
        for item in payload["members"]:
            rule = rules.get(item["id"])
            item["drift"] = None if rule is None else self._check(rule, live, item["id"])
        payload["_links"] = views.links(self=self.BASE + "/bindings", account=self.BASE)
        payload["_actions"] = (views.account_action_list(("add-bindings",), self.BASE, self.TITLE)
                               if self.orders_enabled else [])
        return payload

    def reconcile(self) -> dict | None:
        report = super().reconcile()
        if report is None or self._reconcile_extras is None:
            return report
        return {**report, **self._reconcile_extras(self.directory)}

    def routes(self) -> set[tuple[str, str]]:
        """Команды ресурса: запуск и состав всегда (ответ решает ресурс), сброс предохранителя — если он есть."""
        found = {("PUT", self.BASE + "/target"), ("POST", self.BASE + "/bindings"),
                 ("POST", self.BASE + "/bindings/remove")}
        if self.guards:
            found.add(("POST", self.BASE + "/guards/reset"))
        return found

    # --- команды --------------------------------------------------------------
    def _read_only(self) -> tuple[int, dict]:
        return self._problem(HTTPStatus.CONFLICT, "ACCOUNT_READ_ONLY",
                             f"Заявки на счёте выключены ([contours.{self.section}] orders = false): состав не меняется.")

    def _not_confirmed(self) -> tuple[int, dict]:
        return self._problem(HTTPStatus.CONFLICT, "CONFIRM_REQUIRED",
                             "close_all на настоящем счёте — только с \"confirm\": true.")

    def _prepared(self, ids, request) -> tuple[tuple[int, dict] | None, dict]:
        """Общая проверка привязок (неизвестная, черновик, архив), затем правила отключения; песочница не нужна
        (add-launch-guard, решение 1). Одна привязка может торговать в нескольких живых контурах."""
        rejected = self._rejected(ids)
        if rejected is not None:
            return rejected, {}
        rules, refused = self._drift_rules(ids, request)
        return (self._rejected((), refused) if refused else None), rules

    def put_account_target(self, mode: str, bindings, confirm: bool, expected: int | None,
                           drift=NO_DRIFT) -> tuple[int, dict]:
        if mode == CLOSE_ALL and not confirm:
            return self._not_confirmed()
        rules = None
        if bindings is not None:
            if not self.orders_enabled:
                return self._read_only()
            refused = self._start_refused()
            if refused is None:
                refused, rules = self._prepared(bindings, drift)
            if refused is not None:
                return refused
        return self.put_target(mode, bindings, expected, drift=rules, replace_drift=isinstance(drift, dict))

    def change_account_bindings(self, ids, *, remove: bool, mode: str, confirm: bool,
                                expected: int | None, drift=NO_DRIFT) -> tuple[int, dict]:
        if not self.orders_enabled:
            return self._read_only()
        if remove and mode == CLOSE_ALL and not confirm:
            return self._not_confirmed()
        rules = None
        if not remove:
            refused, rules = self._prepared(ids, drift)
            if refused is not None:
                return refused
        return self.change_bindings(ids, remove=remove, mode=mode, expected=expected, drift=rules,
                                    replace_drift=isinstance(drift, dict))
