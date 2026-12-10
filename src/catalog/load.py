"""Загрузка файла справочника «как в файле» (add-binding-catalog-export, design.md решения 2–3).

План строится по строкам справочника в транзакции записи — одинаково для проверки и применения:
запись файла без пары у робота — ``add``; пара — ``change`` и/или переход статуса; неархивная запись робота
без пары в файле — ``archive``. Отказы — те же правила, что у команд справочника К2–К4; затем проверки
итогового состояния. Применение пишет план, только если отказов нет (всё или ничего).

Номера ревизий и времена файла не переносятся: добавленная запись — ревизия ``1``, изменённая — ``+1``.
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any, Callable, Mapping

from src.catalog.document import CatalogDocument
from src.catalog.model import FILTER, FUTURE, MANAGEMENT, SHARE, STRATEGY, BindingCatalog, CatalogInstrument
from src.catalog.validation import (CatalogError, check_binding_id, check_instrument, check_profile,
                                    check_profile_name, checked_timeframe, validate_catalog)

ADD, CHANGE, ACTIVATE, DEACTIVATE, ARCHIVE, RESTORE = "add", "change", "activate", "deactivate", "archive", "restore"
DRAFT, ACTIVE, ARCHIVED = "draft", "active", "archived"
INSTRUMENT, BINDING = "instrument", "binding"
PROFILE_TITLES = {MANAGEMENT: "профиль управления", FILTER: "фильтр", STRATEGY: "профиль стратегии"}
SETTING_TITLES = {"management": "управление", "filter_profile": "фильтр", "priority": "приоритет",
                  "clusters": "кластеры", "strategy_profile": "параметры стратегии"}
STATUS_TITLES = {DRAFT: "черновик", ACTIVE: "активна", ARCHIVED: "в архиве"}
NOT_FOUND, CATALOG_INVALID, CATALOG_CONFLICT = "NOT_FOUND", "CATALOG_INVALID", "CATALOG_CONFLICT"


@dataclass
class LoadChange:
    """Изменение плана: что, с чем, как писать (``row`` — строка после, ``log`` — действие журнала)."""

    entity: str
    ref: str
    action: str
    before: dict | None
    after: dict
    message: str
    row: Any = field(repr=False)
    log: str = "update"

    def payload(self) -> dict:
        return {"entity": self.entity, "id": self.ref, "action": self.action, "message": self.message,
                "before": self.before, "after": self.after}


@dataclass(frozen=True)
class LoadRejection:
    entity: str
    ref: str
    code: str
    reason: str

    def payload(self) -> dict:
        return {"entity": self.entity, "id": self.ref, "code": self.code, "reason": self.reason}


@dataclass
class LoadPlan:
    changes: list[LoadChange]
    rejected: list[LoadRejection]
    unchanged: int
    # Контур вида «счёт» → привязки, чьи настройки или профиль меняются (нужно подтверждение).
    confirm: dict[str, list[str]] = field(default_factory=dict)

    def summary(self) -> dict:
        count = lambda *actions: sum(item.action in actions for item in self.changes)  # noqa: E731
        return {"added": count(ADD), "changed": count(CHANGE, ACTIVATE, DEACTIVATE), "archived": count(ARCHIVE),
                "restored": count(RESTORE), "unchanged": self.unchanged, "rejected": len(self.rejected)}


@dataclass
class LoadRules:
    """Правила загрузки, которые знает слой API: проверка привязки по итоговому справочнику, «в работе ли»
    привязка (состав контуров в транзакции, сделки по журналам контуров) и где она торгует на реальном счёте."""

    timeframes: tuple[str, ...]
    validate: Callable[[Any, BindingCatalog], None]
    in_use: Callable[[Any, Any, str], str | None] = lambda conn, row, action: None
    accounts: Callable[[Any, Any], list[str]] = lambda conn, row: []


def _setting_changes(before, after) -> list[str]:
    return [f"{SETTING_TITLES[name]} {getattr(before, name)} → {getattr(after, name)}"
            for name in SETTING_TITLES if getattr(before, name) != getattr(after, name)]


def _parameter_changes(before: Mapping, after: Mapping) -> list[str]:
    from src.catalog.store import parameter_changes

    return parameter_changes(before, after)


def plan_load(conn, document: CatalogDocument, *, rules: LoadRules, now: str, revision: int) -> LoadPlan:
    """План загрузки ``document`` по текущим строкам справочника (то же соединение транзакции)."""
    from src.catalog.store import (_BINDINGS, _INSTRUMENTS, PROFILE_COLUMNS, StoredBinding, StoredInstrument,
                                   StoredProfile, _binding, _instrument, _profile_rows)

    profiles = {(row.kind, row.name): row for row in (_profile_rows(conn) or [])}
    instruments = {(row.instrument_type, row.key): row for row in map(_instrument, conn.execute(_INSTRUMENTS))}
    bindings = {row.binding_id: row for row in map(_binding, conn.execute(_BINDINGS))}
    changes: list[LoadChange] = []
    rejected: list[LoadRejection] = []
    unchanged = 0
    final_profiles = dict(profiles)
    final_instruments = dict(instruments)
    final_bindings = dict(bindings)
    touched_profiles: set[tuple[str, str]] = set()
    touched_bindings: set[str] = set()
    confirm: dict[str, list[str]] = {}

    def reject(entity: str, ref: str, code: str, reason: str) -> None:
        rejected.append(LoadRejection(entity, ref, code, reason))

    # --- профили ---------------------------------------------------------------
    listed: set[tuple[str, str]] = set()
    for item in document.profiles:
        key = (item.kind, item.name)
        listed.add(key)
        title = PROFILE_TITLES[item.kind]
        current = profiles.get(key)
        if current is not None and current.profile_type != item.profile_type:
            reject(item.kind, item.name, CATALOG_INVALID,
                   f"Тип профиля неизменен: у робота {current.profile_type}, в файле {item.profile_type}. Заведите "
                   "профиль с другим именем.")
            continue
        try:
            check_profile_name(item.name, item.kind)
            parameters = check_profile(item.kind, item.name, item.profile_type, dict(item.parameters), "файл")
        except CatalogError as exc:
            reject(item.kind, item.name, CATALOG_INVALID, str(exc))
            continue
        if current is None:
            row = StoredProfile(item.kind, item.name, item.profile_type, parameters, item.status, -1, 1, revision,
                                now, now)
            changes.append(LoadChange(item.kind, item.name, ADD, None, row.journal(),
                                      f"Загружен {title} {item.name}" + (" (в архиве)" if item.status == ARCHIVED
                                                                         else ""), row, "create"))
            final_profiles[key] = row
            touched_profiles.add(key)
            continue
        edited, moved = parameters != current.parameters, item.status != current.status
        if not edited and not moved:
            unchanged += 1
            continue
        if edited and current.status == ARCHIVED and item.status == ARCHIVED:
            reject(item.kind, item.name, CATALOG_CONFLICT,
                   f"{title.capitalize()} {item.name} в архиве: правка невозможна — верните его в файле или "
                   "скопируйте как новый.")
            continue
        row = replace(current, parameters=parameters, status=item.status, revision=current.revision + 1,
                      catalog_revision=revision, updated_at=now)
        parts = _parameter_changes(current.parameters, parameters) if edited else []
        action = (ARCHIVE if item.status == ARCHIVED else RESTORE) if moved else CHANGE
        if moved:
            parts.insert(0, f"{title} в архиве" if item.status == ARCHIVED else f"{title} возвращён из архива")
        changes.append(LoadChange(item.kind, item.name, action, current.journal(), row.journal(),
                                  f"Ревизия {current.revision} → {row.revision}: " + "; ".join(parts), row,
                                  "status" if moved else "update"))
        final_profiles[key] = row
        touched_profiles.add(key)
    for key, current in profiles.items():
        if key not in listed and current.status == ACTIVE:
            row = replace(current, status=ARCHIVED, revision=current.revision + 1, catalog_revision=revision,
                          updated_at=now)
            title = PROFILE_TITLES[current.kind]
            changes.append(LoadChange(current.kind, current.name, ARCHIVE, current.journal(), row.journal(),
                                      f"{title.capitalize()} в архиве: его нет в файле", row, "status"))
            final_profiles[key] = row
            touched_profiles.add(key)

    # --- инструменты -----------------------------------------------------------
    listed_instruments: set[tuple[str, str]] = set()
    refused_instruments: set[tuple[str, str]] = set()
    for item in document.instruments:
        key = (item.instrument_type, item.key)
        listed_instruments.add(key)
        try:
            # Ключ нового инструмента — в виде справочника; уже известный робот принимает как есть.
            if key not in instruments:
                canonical = check_instrument(item.instrument_type, item.key)
                if canonical != item.key:
                    raise CatalogError(f"ключ инструмента в справочнике — {canonical!r}, в файле {item.key!r}")
            if item.timeframe is not None:
                checked_timeframe(item.timeframe, f"timeframe инструмента {item.key!r}", rules.timeframes)
        except CatalogError as exc:
            reject(INSTRUMENT, item.ref, CATALOG_INVALID, str(exc).replace("robot.toml: ", ""))
            refused_instruments.add(key)
            continue
        current = instruments.get(key)
        if current is None:
            row = StoredInstrument(item.instrument_type, item.key, item.timeframe, item.status, -1, revision, now, now)
            changes.append(LoadChange(INSTRUMENT, item.ref, ADD, None, row.payload(),
                                      f"Загружен инструмент {item.ref}", row, "create"))
            final_instruments[key] = row
            continue
        edited, moved = item.timeframe != current.timeframe, item.status != current.status
        if not edited and not moved:
            unchanged += 1
            continue
        row = replace(current, timeframe=item.timeframe, status=item.status, catalog_revision=revision,
                      updated_at=now)
        parts = [f"ТФ по умолчанию {current.timeframe or '—'} → {item.timeframe or '—'}"] if edited else []
        if moved:
            parts.insert(0, "Инструмент в архиве" if item.status == ARCHIVED else "Инструмент возвращён из архива")
        changes.append(LoadChange(INSTRUMENT, item.ref, (ARCHIVE if item.status == ARCHIVED else RESTORE) if moved
                                  else CHANGE, current.payload(), row.payload(), "; ".join(parts), row,
                                  "status" if moved else "update"))
        final_instruments[key] = row
    for key, current in instruments.items():
        if key not in listed_instruments and current.status == ACTIVE:
            row = replace(current, status=ARCHIVED, catalog_revision=revision, updated_at=now)
            changes.append(LoadChange(INSTRUMENT, current.ref, ARCHIVE, current.payload(), row.payload(),
                                      "Инструмент в архиве: его нет в файле", row, "status"))
            final_instruments[key] = row

    # --- привязки --------------------------------------------------------------
    listed_bindings: set[str] = set()
    for instrument, item in document.bindings():
        listed_bindings.add(item.binding_id)
        current = bindings.get(item.binding_id)
        if (instrument.instrument_type, instrument.key) in refused_instruments:
            reject(BINDING, item.binding_id, CATALOG_INVALID, f"Инструмент {instrument.ref} в файле отклонён.")
            continue
        try:
            check_binding_id(item.binding_id)
            checked_timeframe(item.timeframe, f"ТФ привязки {item.binding_id!r}", rules.timeframes)
        except CatalogError as exc:
            reject(BINDING, item.binding_id, CATALOG_INVALID, str(exc).replace("robot.toml: ", ""))
            continue
        target = StoredBinding(item.binding_id, instrument.instrument_type, instrument.key, item.strategy,
                               item.timeframe, item.management, item.filter_profile, item.priority, item.clusters,
                               item.status, -1, 1, revision, now, now, item.strategy_profile)
        if current is None:
            changes.append(LoadChange(BINDING, item.binding_id, ADD, None, target.journal(),
                                      "Привязка загружена из файла: " + STATUS_TITLES[item.status], target,
                                      "create"))
            final_bindings[item.binding_id] = target
            touched_bindings.add(item.binding_id)
            continue
        base = [f"{title}: у робота {old}, в файле {new}" for title, old, new in (
            ("инструмент", f"{current.instrument_type}:{current.instrument_key}", instrument.ref),
            ("стратегия", current.strategy, item.strategy), ("ТФ", current.timeframe, item.timeframe)) if old != new]
        if base:
            reject(BINDING, item.binding_id, CATALOG_INVALID,
                   f"Основа привязки неизменна ({'; '.join(base)}). Заведите в файле новую привязку с другим id, "
                   "а эту оставьте или архивируйте.")
            continue
        updated = replace(current, management=item.management, filter_profile=item.filter_profile,
                          priority=item.priority, clusters=item.clusters, status=item.status,
                          strategy_profile=item.strategy_profile)
        settings, moved = _setting_changes(current, updated), item.status != current.status
        if not settings and not moved:
            unchanged += 1
            continue
        if current.status == ARCHIVED:
            reject(BINDING, item.binding_id, CATALOG_CONFLICT,
                   f"Привязка {item.binding_id!r} в архиве: " + ("не возвращается — заведите новую с другим id."
                                                                if moved else "правка невозможна."))
            continue
        action = CHANGE
        if moved:
            action = ARCHIVE if item.status == ARCHIVED else ACTIVATE if item.status == ACTIVE else DEACTIVATE
            if action in (ARCHIVE, DEACTIVATE):
                reason = rules.in_use(conn, current, ARCHIVE if action == ARCHIVE else DEACTIVATE)
                if reason is not None:
                    reject(BINDING, item.binding_id, CATALOG_CONFLICT, reason)
                    continue
        if settings and current.status == ACTIVE:
            for contour in rules.accounts(conn, current):
                plan_confirm = confirm.setdefault(contour, [])
                if item.binding_id not in plan_confirm:
                    plan_confirm.append(item.binding_id)
        row = replace(updated, revision=current.revision + 1, catalog_revision=revision, updated_at=now)
        parts = list(settings)
        if moved:
            parts.insert(0, f"статус {STATUS_TITLES[current.status]} → {STATUS_TITLES[item.status]}")
        changes.append(LoadChange(BINDING, item.binding_id, action, current.journal(), row.journal(),
                                  f"Ревизия {current.revision} → {row.revision}: " + "; ".join(parts), row,
                                  "status" if moved else "update"))
        final_bindings[item.binding_id] = row
        touched_bindings.add(item.binding_id)
    for binding_id, current in bindings.items():
        if binding_id in listed_bindings or current.status == ARCHIVED:
            continue
        reason = rules.in_use(conn, current, ARCHIVE)
        if reason is not None:
            reject(BINDING, binding_id, CATALOG_CONFLICT, f"Её нет в файле, но в архив нельзя: {reason}")
            continue
        row = replace(current, status=ARCHIVED, revision=current.revision + 1, catalog_revision=revision,
                      updated_at=now)
        changes.append(LoadChange(BINDING, binding_id, ARCHIVE, current.journal(), row.journal(),
                                  "Привязка в архиве: её нет в файле", row, "status"))
        final_bindings[binding_id] = row
        touched_bindings.add(binding_id)

    # Профили «счёта»: правка параметров профиля, который ведёт привязки в составе контура вида «счёт».
    for change in changes:
        if change.entity in PROFILE_COLUMNS and change.action == CHANGE:
            column = PROFILE_COLUMNS[change.entity]
            for row in bindings.values():
                if getattr(row, column) == change.ref and row.status == ACTIVE:
                    for contour in rules.accounts(conn, row):
                        plan_confirm = confirm.setdefault(contour, [])
                        if row.binding_id not in plan_confirm:
                            plan_confirm.append(row.binding_id)

    _check_final(changes, rejected, rules, final_instruments, final_bindings, final_profiles, touched_profiles,
                 touched_bindings)
    return LoadPlan(changes, rejected, unchanged, confirm)



def _check_final(changes, rejected, rules, instruments, bindings, profiles, touched_profiles, touched_bindings
                 ) -> None:
    """Итоговое состояние: архив инструмента и профиля без живых привязок, привязки на активных инструментах и
    профилях, ``validate_binding`` по итоговым профилям, снимок торговли — ``validate_catalog``."""
    from src.catalog.model import CatalogProfile
    from src.catalog.store import (PROFILE_COLUMNS, binding_profile_refs, instrument_archive_refusal,
                                   profile_archive_refusal)

    refused = {(item.entity, item.ref) for item in rejected}
    moved = {(item.entity, item.ref): item for item in changes}
    live = [row for row in bindings.values() if row.status != ARCHIVED]

    def reject(entity: str, ref: str, code: str, reason: str) -> None:
        if (entity, ref) not in refused:
            refused.add((entity, ref))
            rejected.append(LoadRejection(entity, ref, code, reason))

    for key, item in instruments.items():
        if item.status != ARCHIVED:
            continue
        users = [row.binding_id for row in live if (row.instrument_type, row.instrument_key) == key]
        if not users:
            continue
        ref = f"{key[0]}:{key[1]}"
        if (INSTRUMENT, ref) in moved:
            reject(INSTRUMENT, ref, CATALOG_CONFLICT, instrument_archive_refusal(users))
        else:
            for binding_id in users:
                reject(BINDING, binding_id, CATALOG_CONFLICT, f"Инструмент {ref} в архиве: сначала верните его.")
    for (kind, name), item in profiles.items():
        if item.status != ARCHIVED:
            continue
        column = PROFILE_COLUMNS[kind]
        users = [row.binding_id for row in live if getattr(row, column) == name]
        if users and (kind, name) in moved:
            reject(kind, name, CATALOG_CONFLICT, profile_archive_refusal(kind, name, users))
    for row in live:
        for kind, name in binding_profile_refs(row):
            found = profiles.get((kind, name))
            title = PROFILE_TITLES[kind].capitalize()
            if found is None:
                reject(BINDING, row.binding_id, CATALOG_INVALID, f"{title} {name!r} нет ни в файле, ни в справочнике.")
            elif found.status != ACTIVE and (kind, name) not in moved:
                reject(BINDING, row.binding_id, CATALOG_INVALID,
                       f"{title} {name} в архиве: выберите активный или верните его.")
    active_profiles = tuple(CatalogProfile(item.kind, item.name, item.profile_type, dict(item.parameters),
                                           item.revision) for item in profiles.values() if item.status == ACTIVE)
    order = sorted(instruments.values(), key=lambda item: ((SHARE, FUTURE).index(item.instrument_type),
                                                           item.position if item.position >= 0 else 10 ** 6))
    grouped: dict[tuple[str, str], list] = {}
    for row in bindings.values():
        grouped.setdefault((row.instrument_type, row.instrument_key), []).append(row)
    final = BindingCatalog(tuple(
        CatalogInstrument(item.key, item.instrument_type, item.timeframe,
                          tuple(row.assignment() for row in grouped.get((item.instrument_type, item.key), ())
                                if row.status == ACTIVE))
        for item in order if item.status == ACTIVE), 0, active_profiles)
    touched_names = {kind: {name for found, name in touched_profiles if found == kind} for kind in PROFILE_COLUMNS}
    for row in live:
        if (BINDING, row.binding_id) in refused:
            continue
        if row.binding_id not in touched_bindings and not any(
                name in touched_names[kind] for kind, name in binding_profile_refs(row)):
            continue
        try:
            rules.validate(row.assignment(), final)
        except CatalogError as exc:
            reject(BINDING, row.binding_id, CATALOG_INVALID, str(exc).replace("справочник: ", ""))
    if rejected:
        return
    try:
        validate_catalog(final, timeframes=rules.timeframes, path="файл")
    except CatalogError as exc:
        reject("catalog", "catalog", CATALOG_INVALID, str(exc))
