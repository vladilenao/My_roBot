"""Команды справочника ``/api/v1/catalog`` (add-binding-catalog-edit, design.md решения 1–7, 9).

Разбор тела → проверки ``src/catalog/validation.py`` → запись ``CatalogStore`` одной транзакцией (``If-Match``,
ревизия, журнал; состав контуров — колбэком в той же транзакции) → пересборка снимка робота (``LiveCatalog``)
→ ответ видом ресурса из ``CatalogView`` с ``notices``.

«Можно ли» решают ``binding_rules``/``instrument_rules`` из ``catalog_view``: те же правила рисуют ``_actions``.
"""

from __future__ import annotations

from http import HTTPStatus
from typing import Any, Callable, Mapping

from src.bot import control_views as views
from src.bot.catalog_view import (ACTIVE, ARCHIVE, CATALOG_DRIVEN, DEACTIVATE, CatalogViewError, binding_href,
                                  confirm_text, in_use_reason, instrument_href, membership, path_parts, profile_href,
                                  profile_confirm_text)
from src.catalog.model import MANAGEMENT, BindingCatalog, CatalogProfile
from src.catalog.store import (ARCHIVED, CATALOG_CONFLICT, CATALOG_EXISTS, CATALOG_INVALID, CONFIRM_REQUIRED, DRAFT,
                               NOT_FOUND, CatalogConflict, CatalogMissing, CatalogRefused, profile_bindings)
from src.catalog.validation import (PROFILE_KINDS, CatalogError, check_binding_id, check_instrument, check_profile,
                                    check_profile_name, checked_timeframe, validate_binding)
from src.strategies.contracts import DEFAULT_FILTER_PROFILE

CREATE_FIELDS = {"id", "instrument", "strategy", "timeframe", "management", "filter", "priority", "clusters", "status",
                 "strategy_profile"}
SETTING_FIELDS = {"management": "management", "filter": "filter_profile", "priority": "priority",
                  "clusters": "clusters", "strategy_profile": "strategy_profile"}
# Настройки, которые можно обнулить (``null``): профиль стратегии у стратегии без параметров.
NULLABLE_SETTINGS = {"strategy_profile"}
BASE_FIELDS = {"instrument", "strategy", "timeframe", "id"}

STATUS_CODES = {NOT_FOUND: HTTPStatus.NOT_FOUND, CATALOG_INVALID: HTTPStatus.UNPROCESSABLE_ENTITY,
                CATALOG_EXISTS: HTTPStatus.CONFLICT, CATALOG_CONFLICT: HTTPStatus.CONFLICT,
                CONFIRM_REQUIRED: HTTPStatus.CONFLICT}


class InstrumentRejected(Exception):
    """Брокер не подтвердил инструмент: причина для пользователя, без текста запроса и секретов."""


class CoreNotReady(Exception):
    """Ядро ещё не готово к запросу брокеру."""


def _bad(detail: str) -> CatalogViewError:
    return CatalogViewError(HTTPStatus.BAD_REQUEST, "INVALID_REQUEST", detail)


def _object(body, allowed: set[str], *, required: tuple[str, ...] = ()) -> dict:
    if body is None:
        body = {}
    if not isinstance(body, dict):
        raise _bad("Тело команды — JSON-объект.")
    unknown = sorted(set(body) - allowed)
    if unknown:
        raise _bad(f"Неизвестные поля: {', '.join(unknown)}; допустимые: {', '.join(sorted(allowed)) or 'нет'}.")
    missing = [name for name in required if name not in body]
    if missing:
        raise _bad(f"Обязательные поля: {', '.join(missing)}.")
    return body


def _string(body: dict, key: str, *, optional: bool = True) -> str | None:
    value = body.get(key)
    if value is None and optional:
        return None
    if not isinstance(value, str) or not value.strip():
        raise _bad(f"{key} — непустая строка.")
    return value.strip()


def _priority(body: dict) -> int | None:
    value = body.get("priority")
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise _bad("priority — целое число.")
    return value


def _instrument_ref(body: dict) -> tuple[str, str] | None:
    value = body.get("instrument")
    if value is None:
        return None
    if not isinstance(value, dict) or set(value) != {"type", "key"}:
        raise _bad("instrument — объект {\"type\": \"share\" | \"future\", \"key\": \"SBER\"}.")
    try:
        key = check_instrument(value["type"], value["key"])
    except CatalogError as exc:
        raise CatalogRefused(CATALOG_INVALID, str(exc)) from None
    return value["type"], key


class CatalogCommands:
    """Команды справочника робота.

    ``live`` — ``LiveCatalog``; ``view`` — ``CatalogView`` (ответ и «где торгуется»); ``members_in(conn)`` —
    составы контуров тем же соединением транзакции; ``check_instrument(kind, key)`` — карточка брокера или
    ``InstrumentRejected``/``CoreNotReady``; ``notices(assignment)`` — что заработает после перезапуска робота.
    """

    def __init__(self, *, store, live, view, timeframes: tuple[str, ...], default_timeframe: str,
                 members_in: Callable[[Any], dict[str, tuple]],
                 profiles: Mapping[str, Mapping[str, Any]] | None = None, triple_screen_multiplier: int | None = None,
                 check_instrument: Callable[[str, str], dict] | None = None,
                 notices: Callable[[Any], list[str]] = lambda assignment: [],
                 strategies: frozenset[str] | None = None, filters: frozenset[str] | None = None,
                 activation: Callable[[Any, str, str], str | None] | None = None) -> None:
        self._store = store
        self._live = live
        self._view = view
        self._profiles = profiles
        self._timeframes = tuple(timeframes)
        self._multiplier = triple_screen_multiplier
        self._default_timeframe = default_timeframe
        self._members_in = members_in
        self._check_instrument = check_instrument
        self._notices = notices
        self._strategies = strategies
        self._filters = filters
        # Проверка перевода привязки в active по данным ядра (add-cluster-reversal-strategy): причина отказа или None.
        self._activation = activation
        view.commands = self

    # --- вход ------------------------------------------------------------------
    def handle(self, method: str, path: str, body, expected: int | None) -> tuple[int, dict, dict | None]:
        """Команда → ``(код, тело, заголовки)``; ошибки — ``CatalogViewError`` с кодом ``problem+json``."""
        parts = path_parts(path)
        try:
            route = self._route(method, parts)
            if route is None:
                raise CatalogViewError(HTTPStatus.NOT_FOUND, "NOT_FOUND", "Эндпоинт не найден.")
            return route(body, expected)
        except CatalogConflict as exc:
            raise CatalogViewError(HTTPStatus.PRECONDITION_FAILED, "REVISION_CHANGED", str(exc)) from None
        except CatalogRefused as exc:
            raise CatalogViewError(STATUS_CODES.get(exc.code, HTTPStatus.CONFLICT), exc.code, exc.detail) from None
        except CatalogMissing as exc:
            raise CatalogViewError(HTTPStatus.SERVICE_UNAVAILABLE, "CATALOG_NOT_READY", str(exc)) from None
        except CatalogError as exc:
            raise CatalogViewError(HTTPStatus.UNPROCESSABLE_ENTITY, CATALOG_INVALID, str(exc)) from None

    def _route(self, method: str, parts: list[str]):
        if method == "POST" and parts == ["import"]:
            return self.import_catalog
        if method == "POST" and parts == ["instruments"]:
            return self.add_instrument
        if parts[:1] == ["instruments"] and len(parts) in (3, 4):
            kind, key, verb = parts[1], parts[2], (parts[3] if len(parts) == 4 else None)
            if method == "PATCH" and verb is None:
                return lambda body, expected: self.set_timeframe(kind, key, body, expected)
            if method == "POST" and verb in ("archive", "restore"):
                return lambda body, expected: self.instrument_status(kind, key, verb, body, expected)
        if method == "POST" and parts == ["profiles"]:
            return self.create_profile
        if parts[:1] == ["profiles"] and len(parts) in (3, 4):
            kind, name, verb = parts[1], parts[2], (parts[3] if len(parts) == 4 else None)
            if method == "PATCH" and verb is None:
                return lambda body, expected: self.update_profile(kind, name, body, expected)
            if method == "POST" and verb == "copy":
                return lambda body, expected: self.copy_profile(kind, name, body, expected)
            if method == "POST" and verb in ("archive", "restore"):
                return lambda body, expected: self.profile_status(kind, name, verb, body, expected)
        if method == "POST" and parts == ["bindings"]:
            return self.create_binding
        if parts[:1] == ["bindings"] and len(parts) in (2, 3):
            binding_id, verb = parts[1], (parts[2] if len(parts) == 3 else None)
            if method == "PATCH" and verb is None:
                return lambda body, expected: self.update_binding(binding_id, body, expected)
            if method == "POST" and verb == "copy":
                return lambda body, expected: self.copy_binding(binding_id, body, expected)
            if method == "POST" and verb == "status":
                return lambda body, expected: self.binding_status(binding_id, body, expected)
            if method == "POST" and verb == "archive":
                return lambda body, expected: self.archive_binding(binding_id, body, expected)
        return None

    # --- ответы ------------------------------------------------------------------
    def _instrument_reply(self, status: int, kind: str, key: str, write, extra: dict | None = None):
        self._live.refresh()
        payload, revision = self._view.get(instrument_href(kind, key), {})
        headers = {**views.etag(revision), **({"Location": instrument_href(kind, key)}
                                               if status == HTTPStatus.CREATED else {})}
        return int(status), {**payload, **(extra or {}), "notices": []}, headers

    def _binding_reply(self, status: int, write, notices: list[str] | None = None):
        self._live.refresh()
        href = binding_href(write.item.binding_id)
        payload, revision = self._view.get(href, {})
        headers = {**views.etag(revision), **({"Location": href} if status == HTTPStatus.CREATED else {})}
        return int(status), {**payload, "notices": list(notices or ())}, headers

    def _validate(self, assignment, catalog: BindingCatalog | None = None) -> None:
        """Привязка целиком по профилям текущего снимка (add-binding-catalog-profiles); ``profiles``/``filters``/
        ``triple_screen_multiplier`` конструктора — подмена (тесты)."""
        catalog = catalog if catalog is not None else self._live.current()
        validate_binding(assignment, timeframes=self._timeframes, strategies=self._strategies,
                         profiles=catalog.management_profiles() if self._profiles is None else self._profiles,
                         triple_screen_multiplier=catalog.multipliers() if self._multiplier is None
                         else self._multiplier,
                         filters=frozenset(catalog.filter_profiles()) if self._filters is None else self._filters,
                         strategy_profiles={name: item[0] for name, item in catalog.strategy_profiles().items()})

    def _activate(self, assignment, instrument_type: str, key: str) -> None:
        """Перевод в active: данные, без которых привязка не может торговать (кластерные бары ядра)."""
        if self._activation is None:
            return
        reason = self._activation(assignment, instrument_type, key)
        if reason:
            raise CatalogRefused(CATALOG_INVALID, reason)

    def _default_strategy_profile(self, strategy: str | None) -> str | None:
        """Профиль стратегии по умолчанию: с именем стратегии, если у неё есть параметры и такой профиль есть."""
        from src.catalog.document import default_strategy_profile

        name = None if strategy is None else default_strategy_profile(strategy)
        if name is None:
            return None
        known = {item.name for item in self._store.profiles() if item.kind == "strategy"}
        return name if name in known else None

    def _notices_for(self, row) -> list[str]:
        return list(self._notices(row.assignment())) if row.status == ACTIVE else []

    def _row(self, binding_id: str):
        _, _, bindings = self._store.contents()
        found = next((item for item in bindings if item.binding_id == binding_id), None)
        if found is None:
            raise CatalogRefused(NOT_FOUND, f"Привязки {binding_id!r} нет в справочнике.")
        return found

    # --- инструменты ---------------------------------------------------------------
    def add_instrument(self, body, expected):
        body = _object(body, {"type", "key", "timeframe"}, required=("type", "key"))
        kind = body["type"]
        key = check_instrument(kind, body["key"])
        timeframe = body.get("timeframe")
        if timeframe is not None:
            if not isinstance(timeframe, str):
                raise _bad("timeframe — строка или null.")
            checked_timeframe(timeframe, f"timeframe инструмента {key!r}", self._timeframes)
        broker = None
        if self._check_instrument is not None:
            try:
                broker = self._check_instrument(kind, key)
            except CoreNotReady as exc:
                raise CatalogViewError(HTTPStatus.SERVICE_UNAVAILABLE, "CORE_NOT_READY", str(exc)) from None
            except InstrumentRejected as exc:
                raise CatalogViewError(HTTPStatus.UNPROCESSABLE_ENTITY, "INSTRUMENT_REJECTED", str(exc)) from None
        write = self._store.add_instrument(kind, key, timeframe, expected=expected)
        return self._instrument_reply(HTTPStatus.CREATED, kind, key, write, {"broker": broker})

    def set_timeframe(self, kind: str, key: str, body, expected):
        body = _object(body, {"timeframe"}, required=("timeframe",))
        timeframe = body["timeframe"]
        if timeframe is not None:
            if not isinstance(timeframe, str):
                raise _bad("timeframe — строка или null.")
            checked_timeframe(timeframe, f"timeframe инструмента {key!r}", self._timeframes)
        write = self._store.set_instrument_timeframe(kind, key, timeframe, expected=expected)
        return self._instrument_reply(HTTPStatus.OK, kind, key, write)

    def instrument_status(self, kind: str, key: str, verb: str, body, expected):
        _object(body, set())
        status = ARCHIVED if verb == "archive" else ACTIVE
        write = self._store.set_instrument_status(kind, key, status, expected=expected)
        return self._instrument_reply(HTTPStatus.OK, kind, key, write)

    # --- привязки ------------------------------------------------------------------
    def create_binding(self, body, expected, *, source=None):
        body = _object(body, CREATE_FIELDS, required=() if source is not None else ("instrument", "strategy",
                                                                                     "management"))
        instrument = _instrument_ref(body) or (None if source is None else (source.instrument_type,
                                                                            source.instrument_key))
        binding_id = body.get("id")
        if binding_id is not None:
            check_binding_id(binding_id)
        status = body.get("status", DRAFT)
        if status not in (DRAFT, ACTIVE):
            raise _bad("status новой привязки — draft или active.")

        def pick(key: str, field: str, default):
            if key in body:
                return _priority(body) if key == "priority" else _string(body, key)
            return getattr(source, field) if source is not None else default

        strategy = pick("strategy", "strategy", None)
        management = pick("management", "management", None)
        same_base = source is not None and instrument == (source.instrument_type, source.instrument_key) \
            and strategy == source.strategy
        if "strategy_profile" in body:
            strategy_profile = _string(body, "strategy_profile")
        elif source is not None and strategy == source.strategy:
            strategy_profile = source.strategy_profile
        else:
            strategy_profile = self._default_strategy_profile(strategy)
        timeframe = _string(body, "timeframe") if "timeframe" in body else \
            (source.timeframe if same_base or (source is not None and "instrument" not in body) else None)
        write = self._store.create_binding(
            instrument_type=instrument[0], key=instrument[1], strategy=strategy, timeframe=timeframe,
            management=management, filter_profile=pick("filter", "filter_profile", DEFAULT_FILTER_PROFILE),
            priority=pick("priority", "priority", 0), clusters=pick("clusters", "clusters", "off"), status=status,
            binding_id=binding_id, default_timeframe=self._default_timeframe, validate=self._validate,
            expected=expected, message=None if source is None else f"Копия привязки {source.binding_id}",
            strategy_profile=strategy_profile, activate=self._activate)
        return self._binding_reply(HTTPStatus.CREATED, write, self._notices_for(write.item))

    def copy_binding(self, binding_id: str, body, expected):
        return self.create_binding(body, expected, source=self._row(binding_id))

    def update_binding(self, binding_id: str, body, expected):
        body = _object(body, {*SETTING_FIELDS, *BASE_FIELDS, "confirm", "status"})
        base = sorted(set(body) & BASE_FIELDS)
        if base:
            raise CatalogRefused(CATALOG_INVALID, f"Основа привязки неизменна ({', '.join(base)}): скопируйте её "
                                                  "как новую — POST …/bindings/{id}/copy.")
        if "status" in body:
            raise _bad("Статус меняется командой POST …/bindings/{id}/status или …/archive.")
        confirm = body.get("confirm", False)
        if not isinstance(confirm, bool):
            raise _bad("confirm — true или false.")
        changes = {}
        for key, field in SETTING_FIELDS.items():
            if key in body:
                changes[field] = _priority(body) if key == "priority" else _string(
                    body, key, optional=key in NULLABLE_SETTINGS)
        if not changes:
            raise _bad(f"Нечего менять: передайте хотя бы одно из {', '.join(SETTING_FIELDS)}.")
        write = self._store.update_binding(binding_id, changes, validate=self._validate,
                                           guard=self._edit_guard(confirm), expected=expected)
        return self._binding_reply(HTTPStatus.OK, write, self._notices_for(write.item) if write.changed else [])

    def binding_status(self, binding_id: str, body, expected):
        body = _object(body, {"status"}, required=("status",))
        status = body["status"]
        if status not in (DRAFT, ACTIVE):
            raise _bad("status — draft или active; в архив — POST …/bindings/{id}/archive.")
        if status == DRAFT:
            self._refuse_in_use(binding_id, DEACTIVATE)
        write = self._store.set_binding_status(binding_id, status, validate=self._validate,
                                               guard=self._status_guard, expected=expected, activate=self._activate)
        return self._binding_reply(HTTPStatus.OK, write, self._notices_for(write.item) if write.changed else [])

    def archive_binding(self, binding_id: str, body, expected):
        _object(body, set())
        self._refuse_in_use(binding_id, ARCHIVE)
        write = self._store.set_binding_status(binding_id, ARCHIVED, guard=self._status_guard, expected=expected)
        return self._binding_reply(HTTPStatus.OK, write)

    # --- состав и сделки -------------------------------------------------------------
    def _refuse_in_use(self, binding_id: str, action: str) -> None:
        """До транзакции: незакрытые сделки по журналам контуров (другие файлы); состав — ещё и в транзакции."""
        row = self._row(binding_id)
        if row.status == ARCHIVED:
            return
        reason = in_use_reason(self._view.where([row])[binding_id], self._view.titles, action)
        if reason is not None:
            raise CatalogRefused(CATALOG_CONFLICT, reason)

    def _membership(self, conn, row) -> dict[str, str | None]:
        return {contour: membership(row, members, contour) for contour, members in self._members_in(conn).items()}

    def _status_guard(self, conn, row, action: str) -> None:
        """В транзакции записи: привязка не в составе ни одного контура."""
        members = [self._view.titles.get(contour, contour)
                   for contour, member in self._membership(conn, row).items()
                   if member == ACTIVE and contour not in CATALOG_DRIVEN]
        if members:
            raise CatalogRefused(CATALOG_CONFLICT, f"Привязка в составе контура: {', '.join(members)}. "
                                                   "Сначала уберите её из состава.")

    def _edit_guard(self, confirm: bool):
        def guard(conn, row, action: str) -> None:
            """В транзакции записи: привязка в составе контура вида «счёт» — нужна явная ``confirm``."""
            if confirm:
                return
            where = {contour: {"member": member} for contour, member in self._membership(conn, row).items()}
            text = confirm_text(where, self._view.confirm)
            if text is not None:
                raise CatalogRefused(CONFIRM_REQUIRED, text)

        return guard

    # --- загрузка файла (add-binding-catalog-export, design.md решение 2) ------------------------
    def import_catalog(self, body, expected):
        """Проверка (``dry_run``, по умолчанию) или применение файла выгрузки «как в файле», всё или ничего."""
        from src.catalog.document import parse_document
        from src.catalog.load import LoadRules
        from src.catalog.store import LoadRefused

        body = _object(body, {"catalog", "dry_run", "confirm"}, required=("catalog",))
        dry_run, confirm = body.get("dry_run", True), body.get("confirm", False)
        if not isinstance(dry_run, bool):
            raise _bad("dry_run — true или false.")
        if not isinstance(confirm, bool):
            raise _bad("confirm — true или false.")
        try:
            document = parse_document(body["catalog"])
        except CatalogError as exc:
            raise CatalogViewError(HTTPStatus.UNPROCESSABLE_ENTITY, CATALOG_INVALID, str(exc)) from None
        if not dry_run and expected is None:
            raise CatalogViewError(HTTPStatus.PRECONDITION_REQUIRED, "PRECONDITION_REQUIRED",
                                   "Применение загрузки — с If-Match: ревизия справочника из ответа проверки "
                                   "(ETag).")
        _, _, rows = self._store.contents()
        where = self._view.where([row for row in rows if row.status != ARCHIVED])

        def in_use(conn, row, action: str) -> str | None:
            reason = in_use_reason(where.get(row.binding_id, {}), self._view.titles, action)
            if reason is not None:
                return reason
            try:
                self._status_guard(conn, row, action)
            except CatalogRefused as exc:
                return exc.detail
            return None

        def accounts(conn, row) -> list[str]:
            members = self._members_in(conn)
            return [title for contour, title in self._view.confirm.items()
                    if membership(row, members.get(contour, ()), contour) == ACTIVE]

        rules = LoadRules(timeframes=self._timeframes, validate=lambda assignment, catalog: self._validate(
            assignment, catalog), in_use=in_use, accounts=accounts)
        try:
            result = self._store.load_document(document, rules=rules, expected=expected, apply=not dry_run,
                                               confirm=confirm)
        except LoadRefused as exc:
            text = self._load_confirm(exc.plan.confirm)
            detail = text if exc.code == CONFIRM_REQUIRED and text else exc.detail
            raise CatalogViewError(HTTPStatus.CONFLICT, exc.code, detail,
                                   {"plan": {"summary": exc.plan.summary(),
                                             "rejected": [item.payload() for item in exc.plan.rejected],
                                             "confirm": text}}) from None
        if result.applied:
            self._live.refresh()
        return self._load_reply(result, document, dry_run=dry_run)

    @staticmethod
    def _load_confirm(trading: Mapping[str, list[str]]) -> str | None:
        parts = [f"«{title}»: " + ", ".join(ids[:5]) + (" …" if len(ids) > 5 else "")
                 for title, ids in trading.items() if ids]
        if not parts:
            return None
        return ("Загрузка меняет настройки или профили привязок реального счёта — " + "; ".join(parts) + ": новые "
                "настройки подействуют на новые входы, открытые сделки — по своему плану. Повторите с confirm: true.")

    def _load_reply(self, result, document, *, dry_run: bool):
        plan = result.plan
        confirm = self._load_confirm(plan.confirm)
        notices: list[str] = []
        for change in plan.changes:
            if change.entity == "binding" and change.row.status == ACTIVE:
                for line in self._notices(change.row.assignment()):
                    if line not in notices:
                        notices.append(line)
        actions, disabled = [], []
        if dry_run:
            title = "Применить загрузку"
            if plan.rejected:
                disabled.append({"name": "apply", "title": title,
                                 "reason": f"Есть отказы ({len(plan.rejected)}): исправьте файл или справочник и "
                                           "проверьте снова."})
            elif not plan.changes:
                disabled.append({"name": "apply", "title": title, "reason": "Справочник уже совпадает с файлом."})
            else:
                action = {"name": "apply", "title": title, "method": "POST", "href": views.CATALOG_IMPORT,
                          "body": {"dry_run": False, **({"confirm": True} if confirm else {})}}
                if confirm:
                    action["confirm"] = confirm
                actions.append(action)
        payload = {"dry_run": dry_run, "applied": result.applied, "revision": result.revision,
                   "document": document.info(), "summary": plan.summary(),
                   "changes": [item.payload() for item in plan.changes],
                   "rejected": [item.payload() for item in plan.rejected], "confirm": confirm, "notices": notices,
                   "_links": views.links(self=views.CATALOG_IMPORT, catalog=views.CATALOG,
                                         export=views.CATALOG_EXPORT),
                   "_actions": actions, "_disabled": disabled}
        return int(HTTPStatus.OK), payload, views.etag(result.revision)

    # --- профили (add-binding-catalog-profiles, design.md решения 6–8) ------------------------
    def _profile_reply(self, status: int, kind: str, name: str, write):
        self._live.refresh()
        href = profile_href(kind, name)
        payload, revision = self._view.get(href, {})
        headers = {**views.etag(revision), **({"Location": href} if status == HTTPStatus.CREATED else {})}
        return int(status), {**payload, "notices": []}, headers

    def _profile_validate(self, kind: str):
        """Проверка профиля и неархивных привязок на нём с новым профилем: снимок текущей ревизии, где профиль
        заменён новым (``validation.py``)."""
        def validate(row, users) -> dict:
            parameters = check_profile(kind, row.name, row.profile_type, row.parameters)
            if users:
                catalog = self._live.current()
                profiles = tuple(item for item in catalog.profile_list() if (item.kind, item.name) != (kind, row.name))
                replaced = BindingCatalog(catalog.instruments, catalog.revision,
                                          (*profiles, CatalogProfile(kind, row.name, row.profile_type, parameters)))
                for user in users:
                    self._validate(user.assignment(), replaced)
            return parameters

        return validate

    @staticmethod
    def _kind(kind) -> str:
        if kind not in PROFILE_KINDS:
            raise CatalogRefused(NOT_FOUND, f"Вид профиля {kind!r}: management, filter или strategy.")
        return kind

    @staticmethod
    def _parameters(body: dict, *, merge: dict | None = None) -> dict:
        """``parameters`` тела: объект; при слиянии ключ — новое значение, ``null`` — убрать (действует дефолт)."""
        value = body.get("parameters")
        if value is None:
            return dict(merge or {})
        if not isinstance(value, dict):
            raise _bad("parameters — объект.")
        if "type" in value:
            raise CatalogRefused(CATALOG_INVALID, "Тип профиля неизменен: создайте новый профиль нужного типа.")
        result = dict(merge or {})
        for key, item in value.items():
            if item is None:
                result.pop(key, None)
            else:
                result[key] = item
        return result

    def create_profile(self, body, expected):
        body = _object(body, {"kind", "name", "type", "parameters"}, required=("kind", "name", "type"))
        kind = body["kind"]
        if kind not in PROFILE_KINDS:
            raise _bad("kind — management, filter или strategy.")
        name = check_profile_name(body["name"], kind)
        profile_type = _string(body, "type", optional=False)
        parameters = self._parameters(body)
        write = self._store.create_profile(kind, name, profile_type, parameters, validate=self._profile_validate(kind),
                                           expected=expected)
        return self._profile_reply(HTTPStatus.CREATED, kind, name, write)

    def copy_profile(self, kind: str, name: str, body, expected):
        body = _object(body, {"name", "parameters"}, required=("name",))
        kind = self._kind(kind)
        source = self._profile_row(kind, name)
        new_name = check_profile_name(body["name"], kind)
        parameters = self._parameters(body, merge={key: item for key, item in source.parameters.items()
                                                   if key != "type"})
        write = self._store.create_profile(kind, new_name, source.profile_type, parameters,
                                           validate=self._profile_validate(kind), expected=expected,
                                           message=f"Копия профиля {name}")
        return self._profile_reply(HTTPStatus.CREATED, kind, new_name, write)

    def update_profile(self, kind: str, name: str, body, expected):
        body = _object(body, {"parameters", "confirm", "type", "name", "kind"}, required=())
        kind = self._kind(kind)
        base = sorted(set(body) & {"type", "name", "kind"})
        if base:
            raise CatalogRefused(CATALOG_INVALID, f"Основа профиля неизменна ({', '.join(base)}): скопируйте его "
                                                  "как новый — POST …/profiles/{kind}/{name}/copy.")
        if "parameters" not in body:
            raise _bad("Нечего менять: передайте parameters.")
        confirm = body.get("confirm", False)
        if not isinstance(confirm, bool):
            raise _bad("confirm — true или false.")
        source = self._profile_row(kind, name)
        parameters = self._parameters(body, merge=dict(source.parameters))
        write = self._store.update_profile(kind, name, parameters, validate=self._profile_validate(kind),
                                           guard=self._profile_guard(kind, name, confirm), expected=expected)
        return self._profile_reply(HTTPStatus.OK, kind, name, write)

    def profile_status(self, kind: str, name: str, verb: str, body, expected):
        _object(body, set())
        kind = self._kind(kind)
        write = self._store.set_profile_status(kind, name, ARCHIVED if verb == "archive" else ACTIVE,
                                               expected=expected)
        return self._profile_reply(HTTPStatus.OK, kind, name, write)

    def _profile_row(self, kind: str, name: str):
        found = next((item for item in self._store.profiles() if (item.kind, item.name) == (kind, name)), None)
        if found is None:
            title = {MANAGEMENT: "Профиля управления", "strategy": "Профиля стратегии"}.get(kind, "Фильтра")
            raise CatalogRefused(NOT_FOUND, f"{title} {name!r} нет в справочнике.")
        return found

    def _profile_guard(self, kind: str, name: str, confirm: bool):
        def guard(conn, row, action: str) -> None:
            """В транзакции записи: профиль ведёт привязки в составе контура вида «счёт» — нужна ``confirm``."""
            if confirm:
                return
            members = self._members_in(conn)
            trading: dict[str, list[str]] = {}
            for binding in profile_bindings(conn, kind, name):
                binding_id = binding.binding_id
                for contour in self._view.confirm:
                    if membership(binding, members.get(contour, ()), contour) == ACTIVE:
                        trading.setdefault(contour, []).append(binding_id)
            text = profile_confirm_text(kind, name, trading, self._view.confirm)
            if text is not None:
                raise CatalogRefused(CONFIRM_REQUIRED, text)

        return guard
