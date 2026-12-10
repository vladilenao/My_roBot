"""Выгрузка и загрузка справочника, стартовый набор (add-binding-catalog-export, design.md решения 1–4)."""

import copy
import json
import re
from pathlib import Path

import pytest

from src.assembly.core_state import CoreStateStore, Member
from src.bot import control_views as views
from src.catalog import CatalogError
from src.catalog.document import (FORMAT, STARTER_FILENAME, SCHEMA_VERSION, document_catalog, export_document,
                                  parse_document, starter_document, starter_path)
from src.catalog.load import LoadRules
from src.catalog.model import MANAGEMENT
from src.catalog.store import CatalogConflict, CatalogStore, LoadRefused, read_snapshot
from src.catalog.validation import check_profile, filter_names, strategy_names, validate_binding
from src.config import TIMEFRAMES
from tests.unit.bot.test_catalog_api import catalog_server, view  # noqa: F401 — фикстуры HTTP
from tests.unit.bot.test_launch_control import CONTROL_KEY, _call
from tests.unit.catalog.support import STARTER
from tests.unit.catalog.test_profiles import _refused, _run, env  # noqa: F401 — фикстура команд
from tests.unit.clusters.test_report import _check

ROOT = Path(__file__).resolve().parents[3]
IMPORT = views.CATALOG_IMPORT


def _rules():
    def validate(assignment, catalog):
        validate_binding(assignment, timeframes=tuple(TIMEFRAMES), profiles=catalog.management_profiles(),
                         triple_screen_multiplier=catalog.multipliers(), filters=frozenset(catalog.filter_profiles()))

    return LoadRules(timeframes=tuple(TIMEFRAMES), validate=validate)


def _starter_store(path) -> CatalogStore:
    CoreStateStore(path)
    store = CatalogStore(path)
    store.import_catalog(STARTER, source=STARTER_FILENAME)
    return store


def _content(store: CatalogStore) -> dict:
    """Содержимое справочника без ревизий, времён и порядка: «тот же справочник»."""
    document = store.export(robot_version="test")
    return {"profiles": {(item["kind"], item["name"]): {key: value for key, value in item.items() if key != "revision"}
                         for item in document["profiles"]},
            "instruments": {(item["type"], item["key"]): (item["timeframe"], item["status"])
                            for item in document["instruments"]},
            "bindings": {binding["id"]: {**{key: value for key, value in binding.items() if key != "revision"},
                                         "instrument": (item["type"], item["key"])}
                         for item in document["instruments"] for binding in item["bindings"]}}


def _profile_validate(kind):
    return lambda row, users: check_profile(kind, row.name, row.profile_type, row.parameters)


# --- стартовый набор ---------------------------------------------------------------
def test_starter_document_is_the_former_bundled_defaults():
    document = starter_document()
    assert starter_path() == ROOT / STARTER_FILENAME
    assert (len(document.instruments), len(document.bindings()), len(document.profiles)) == (23, 88, 7)
    assert {item.status for item in document.profiles} == {"active"}
    assert {binding.status for _, binding in document.bindings()} == {"active"}
    catalog = document_catalog(document, timeframes=tuple(TIMEFRAMES), where=STARTER_FILENAME)
    assert catalog == STARTER
    # Каждая привязка набора проходит проверку команд API: стратегия и фильтр — из реестров.
    for binding in catalog.bindings():
        validate_binding(binding, timeframes=tuple(TIMEFRAMES), profiles=catalog.management_profiles(),
                         triple_screen_multiplier=catalog.multipliers(), strategies=strategy_names(),
                         filters=filter_names())
    _check(json.loads(starter_path().read_text(encoding="utf-8")), {"$ref": "#/components/schemas/CatalogDocument"})


def test_run_spec_bundles_starter_for_every_platform():
    """Одна спецификация PyInstaller для macOS и Windows: файл — в корень сборки рядом с default.toml."""
    spec = (ROOT / "run.spec").read_text(encoding="utf-8")
    assert re.search(r"datas \+= \[\(os\.path\.join\(SPECPATH, 'default-catalog\.json'\), '\.'\)\]", spec)
    assert "sys.platform" not in spec.split("default-catalog.json")[0].rsplit("\n", 3)[-1]


def test_frozen_build_reads_starter_from_meipass(tmp_path, monkeypatch):
    import sys

    (tmp_path / STARTER_FILENAME).write_text(starter_path().read_text(encoding="utf-8"), encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path), raising=False)
    assert starter_path() == tmp_path / STARTER_FILENAME
    monkeypatch.setattr(sys, "_MEIPASS", str(tmp_path / "none"), raising=False)
    with pytest.raises(CatalogError, match="не вшит в сборку"):
        from src.catalog.document import read_document

        read_document(starter_path())


# --- выгрузка ------------------------------------------------------------------------
def test_export_document_shape_and_no_secrets(env, monkeypatch):  # noqa: F811 — фикстура команд из test_profiles
    monkeypatch.setenv("TINKOFF_TOKEN", "fake-secret-token-for-test")
    payload, revision = env.view.get(views.CATALOG_EXPORT, {})
    _check(payload, {"$ref": "#/components/schemas/CatalogDocument"})
    assert (payload["format"], payload["schema_version"], payload["revision"]) == (FORMAT, SCHEMA_VERSION, revision)
    assert [item["key"] for item in payload["instruments"]] == ["SBER", "NG", "BR", "Si"]
    assert [(item["kind"], item["name"]) for item in payload["profiles"]][:2] == [(MANAGEMENT, "levels_rr"),
                                                                                  (MANAGEMENT, "atr_trend")]
    assert all("type" not in item["parameters"] for item in payload["profiles"])
    assert "fake-secret-token-for-test" not in json.dumps(payload, ensure_ascii=False)
    assert parse_document(payload).revision == revision


def test_http_export_route_offers_a_file(catalog_server):  # noqa: F811
    status, payload, headers = _call(catalog_server, "GET", views.CATALOG_EXPORT, CONTROL_KEY)
    assert status == 200 and headers["ETag"] == '"1"'
    assert re.fullmatch(r'attachment; filename="catalog-r1-\d{8}\.json"', headers["Content-Disposition"])
    _check(payload, {"$ref": "#/components/schemas/CatalogDocument"})
    status, payload, _ = _call(catalog_server, "GET", views.CATALOG, CONTROL_KEY)
    assert payload["_links"]["export"] == {"href": views.CATALOG_EXPORT}
    assert payload["_links"]["import"] == {"href": IMPORT}


# --- выгрузка → загрузка -----------------------------------------------------------------
def test_round_trip_gives_the_same_catalog(tmp_path):
    """Черновик, архивная привязка, копия профиля, архивный инструмент — на получателе тот же справочник."""
    source = _starter_store(tmp_path / "a" / "core.sqlite3")
    source.create_profile(MANAGEMENT, "levels_rr_wide", "levels_rr",
                          {**STARTER.management_profiles()["levels_rr"], "target_R": [1.5, 3.0]},
                          validate=_profile_validate(MANAGEMENT))
    source.create_binding(instrument_type="share", key="SBER", strategy="flat_triangle", timeframe="4h",
                          management="levels_rr_wide", filter_profile="raw", priority=3, clusters="off",
                          status="draft", binding_id="share-sber-wide", default_timeframe="1h",
                          validate=lambda assignment: None)
    source.update_binding("share-sber-flat", {"priority": 7, "clusters": "shadow"}, validate=lambda assignment: None)
    for binding in [row.binding_id for row in source.contents()[2] if row.instrument_key == "TCSG"]:
        source.set_binding_status(binding, "archived")
    source.set_instrument_status("share", "TCSG", "archived")
    source.set_binding_status("future-ng-ma", "draft")
    exported = source.export(robot_version="test")

    target = _starter_store(tmp_path / "b" / "core.sqlite3")
    result = target.load_document(parse_document(exported), rules=_rules(), expected=1, apply=True)
    assert result.applied and result.revision == 2 and not result.plan.rejected
    assert _content(target) == _content(source)
    summary = result.plan.summary()
    assert (summary["added"], summary["archived"]) == (2, 1 + len([1 for item in STARTER.share["TCSG"]]))
    # Повторная загрузка того же файла — пустой план, ревизии нет.
    again = target.load_document(parse_document(exported), rules=_rules(), expected=2, apply=True)
    assert not again.applied and again.revision == 2 and again.plan.changes == []
    # Снимок торговли получателя проходит проверку и совпадает с источником.
    assert read_snapshot(target.path).bindings() == read_snapshot(source.path).bindings()


def test_dry_run_changes_nothing(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    document = store.export(robot_version="test")
    document["instruments"][0]["bindings"][0]["priority"] = 99
    del document["instruments"][0]["bindings"][1]
    before, journal = _content(store), len(store.changes(limit=1000))
    result = store.load_document(parse_document(document), rules=_rules())
    assert not result.applied and result.revision == 1
    assert [(item.action, item.ref) for item in result.plan.changes] == [
        ("change", "share-sber-macd-4h-triple"), ("archive", "share-sber-macd-4h-levels")]
    assert _content(store) == before and len(store.changes(limit=1000)) == journal and store.state().revision == 1


def test_apply_writes_one_revision_and_journal(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    document = store.export(robot_version="9.9.9")
    document["instruments"][0]["bindings"][0]["priority"] = 99
    document["instruments"][0]["bindings"].append({**document["instruments"][0]["bindings"][0],
                                                    "id": "share-sber-new", "status": "draft"})
    with pytest.raises(CatalogConflict):
        store.load_document(parse_document(document), rules=_rules(), expected=7, apply=True)
    result = store.load_document(parse_document(document), rules=_rules(), expected=1, apply=True)
    assert result.applied and result.revision == 2
    changes = store.changes(limit=3)
    assert changes[0]["action"] == "import" and changes[0]["entity"] == "catalog"
    assert changes[0]["message"] == "Загрузка справочника из файла: добавлено 1, изменено 1, в архив 0, из архива 0"
    assert changes[0]["after"]["document"]["robot_version"] == "9.9.9" and changes[0]["source"] == "api"
    assert {item["entity_id"] for item in changes[1:]} == {"share-sber-new", "share-sber-macd-4h-triple"}
    assert all(item["message"].endswith("(загрузка из файла)") for item in changes[1:])
    new = next(row for row in store.contents()[2] if row.binding_id == "share-sber-new")
    assert (new.status, new.revision, new.position) == ("draft", 1, 4)


# --- отказы ---------------------------------------------------------------------------------
def _refusals(store, document):
    plan = store.load_document(parse_document(document), rules=_rules()).plan
    return {item.ref: item.reason for item in plan.rejected}


def test_rule_refusals_are_listed_and_nothing_is_applied(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    store.set_binding_status("share-gazp-flat", "archived")
    document = store.export(robot_version="test")
    bindings = {binding["id"]: binding for item in document["instruments"] for binding in item["bindings"]}
    bindings["share-sber-flat"]["timeframe"] = "4h"                      # основа
    bindings["share-gazp-flat"]["status"] = "active"                     # из архива
    profiles = {(item["kind"], item["name"]): item for item in document["profiles"]}
    profiles[("management", "ma_cloud")]["type"] = "levels_rr"           # тип профиля
    profiles[("filter", "raw")]["status"] = "archived"                   # архив профиля с привязками
    refusals = _refusals(store, document)
    assert "Основа привязки неизменна (ТФ: у робота 1h, в файле 4h)" in refusals["share-sber-flat"]
    assert "не возвращается" in refusals["share-gazp-flat"]
    assert "Тип профиля неизменен" in refusals["ma_cloud"]
    assert refusals["raw"].startswith("На фильтр raw ссылаются привязки")
    with pytest.raises(LoadRefused) as caught:
        store.load_document(parse_document(document), rules=_rules(), expected=2, apply=True)
    assert caught.value.code == "IMPORT_REJECTED" and len(caught.value.plan.rejected) == len(refusals)
    assert store.state().revision == 2


def test_binding_on_missing_profile_and_unknown_strategy(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    document = store.export(robot_version="test")
    first = document["instruments"][0]["bindings"][0]
    first["management"] = "ghost"
    document["instruments"][0]["bindings"].append({**first, "id": "share-sber-x", "management": "levels_rr",
                                                    "strategy": "no_such_strategy", "status": "draft"})
    refusals = store.load_document(parse_document(document), rules=LoadRules(
        timeframes=tuple(TIMEFRAMES), validate=lambda assignment, catalog: validate_binding(
            assignment, timeframes=tuple(TIMEFRAMES), profiles=catalog.management_profiles(),
            triple_screen_multiplier=catalog.multipliers(), filters=frozenset(catalog.filter_profiles())))).plan
    reasons = {item.ref: item.reason for item in refusals.rejected}
    assert "'ghost' нет ни в файле, ни в справочнике" in reasons[first["id"]]
    assert "неизвестная стратегия 'no_such_strategy'" in reasons["share-sber-x"]


def test_new_instrument_key_must_be_canonical(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    document = store.export(robot_version="test")
    document["instruments"].append({"type": "future", "key": "Mx", "timeframe": None, "status": "active",
                                    "bindings": [{**document["instruments"][0]["bindings"][0], "id": "future-mx"}]})
    refusals = _refusals(store, document)
    assert "ключ инструмента" in refusals["future:Mx"] or "неизвестно" in refusals["future:Mx"]
    assert refusals["future-mx"] == "Инструмент future:Mx в файле отклонён."


@pytest.mark.parametrize("change, message", [
    (lambda doc: doc.update(format="other"), "format — ожидается 'my-robot.binding-catalog'"),
    (lambda doc: doc.update(schema_version=2), "формата версии 2 не поддерживается"),
    (lambda doc: doc.update(extra=1), r"файл — незнакомые ключи \['extra'\]"),
    (lambda doc: doc["instruments"][0]["bindings"][0].update(priority="x"), r"instruments\[0\]\.bindings\[0\]\.priority"),
    (lambda doc: doc["instruments"][1]["bindings"].append(doc["instruments"][0]["bindings"][0]), "повторяется"),
    (lambda doc: doc["profiles"].append(doc["profiles"][0]), "профиль management:levels_rr повторяется"),
    (lambda doc: doc["profiles"][0]["parameters"].update(type="x"), "тип профиля — в поле type"),
])
def test_malformed_file_is_refused_whole(change, message):
    document = copy.deepcopy(json.loads(starter_path().read_text(encoding="utf-8")))
    change(document)
    with pytest.raises(CatalogError, match=message):
        parse_document(document)


# --- команда API ------------------------------------------------------------------------------
def _exported(robot) -> dict:
    payload, _ = robot.view.get(views.CATALOG_EXPORT, {})
    return copy.deepcopy(payload)


def test_command_check_then_apply(env):  # noqa: F811 — фикстура команд из test_profiles
    document = _exported(env)
    document["instruments"][0]["bindings"][0]["priority"] = 9
    status, payload, headers = _run(env, "POST", IMPORT, {"catalog": document})
    _check(payload, {"$ref": "#/components/schemas/CatalogImportResult"})
    assert status == 200 and payload["dry_run"] is True and payload["applied"] is False and headers["ETag"] == '"1"'
    assert payload["summary"]["changed"] == 1 and payload["changes"][0]["message"] == "Ревизия 1 → 2: приоритет 5 → 9"
    [apply] = payload["_actions"]
    assert (apply["name"], apply["method"], apply["href"], apply["body"]) == ("apply", "POST", IMPORT,
                                                                              {"dry_run": False})
    error = _refused(env, "POST", IMPORT, {"catalog": document, "dry_run": False})
    assert (error.status, error.code) == (428, "PRECONDITION_REQUIRED")
    error = _refused(env, "POST", IMPORT, {"catalog": document, "dry_run": False}, expected=5)
    assert (error.status, error.code) == (412, "REVISION_CHANGED")
    status, payload, headers = _run(env, "POST", IMPORT, {"catalog": document, "dry_run": False}, expected=1)
    assert status == 200 and payload["applied"] is True and headers["ETag"] == '"2"' and payload["_actions"] == []
    assert env.live.current().binding("share-sber-flat").priority == 9
    # Тот же файл ещё раз — изменений нет, кнопка применения недоступна.
    status, payload, _ = _run(env, "POST", IMPORT, {"catalog": document})
    assert payload["summary"]["changed"] == 0 and payload["_disabled"][0]["name"] == "apply"


def test_command_refuses_open_trades_and_composition(env):  # noqa: F811 — фикстура команд из test_profiles
    """BR открыта в эмуляции, SBER — в составе песочницы: их нет в файле — в архив нельзя, применение — 409."""
    env.core.record_bindings("sandbox", "sandbox", add=[Member("share-sber-flat", {"id": "share-sber-flat"})])
    document = _exported(env)
    document["instruments"] = [item for item in document["instruments"] if item["key"] not in ("BR", "SBER")]
    status, payload, _ = _run(env, "POST", IMPORT, {"catalog": document})
    reasons = {item["id"]: item["reason"] for item in payload["rejected"]}
    assert "незакрытые сделки: Эмуляция — 1" in reasons["future-br-macd"]
    assert "в составе контура: Песочница" in reasons["share-sber-flat"]
    assert reasons["future:BR"].startswith("У инструмента есть привязки не в архиве")
    assert payload["_disabled"][0]["reason"].startswith("Есть отказы")
    error = _refused(env, "POST", IMPORT, {"catalog": document, "dry_run": False}, expected=1)
    assert (error.status, error.code) == (409, "IMPORT_REJECTED")
    assert {item["id"] for item in error.extra["plan"]["rejected"]} == set(reasons)
    assert env.store.state().revision == 1


def test_command_confirm_for_account_binding(env):  # noqa: F811 — фикстура команд из test_profiles
    env.core.record_bindings("account", "account", add=[Member("future-si-levels", {"id": "future-si-levels"})])
    document = _exported(env)
    si = next(item for item in document["instruments"] if item["key"] == "Si")
    si["bindings"][0]["filter"] = "basic_levels"
    status, payload, _ = _run(env, "POST", IMPORT, {"catalog": document})
    assert "«Счёт»: future-si-levels" in payload["confirm"]
    assert payload["_actions"][0]["body"] == {"dry_run": False, "confirm": True}
    error = _refused(env, "POST", IMPORT, {"catalog": document, "dry_run": False}, expected=1)
    assert (error.status, error.code) == (409, "CONFIRM_REQUIRED") and "future-si-levels" in error.detail
    assert env.store.state().revision == 1
    status, payload, _ = _run(env, "POST", IMPORT, {"catalog": document, "dry_run": False, "confirm": True},
                              expected=1)
    assert payload["applied"] is True and payload["revision"] == 2


def test_command_confirm_for_profile_of_account_binding(env):  # noqa: F811 — фикстура команд из test_profiles
    env.core.record_bindings("account", "account", add=[Member("future-si-levels", {"id": "future-si-levels"})])
    document = _exported(env)
    levels = next(item for item in document["profiles"] if item["name"] == "levels_rr")
    levels["parameters"]["max_adds"] = 1
    status, payload, _ = _run(env, "POST", IMPORT, {"catalog": document})
    assert payload["changes"][0]["entity"] == "management" and "«Счёт»: future-si-levels" in payload["confirm"]


@pytest.mark.parametrize("body, status, code", [
    ([], 400, "INVALID_REQUEST"),
    ({}, 400, "INVALID_REQUEST"),
    ({"catalog": {}, "dry_run": "yes"}, 400, "INVALID_REQUEST"),
    ({"catalog": {}, "extra": 1}, 400, "INVALID_REQUEST"),
    ({"catalog": {"format": "x"}}, 422, "CATALOG_INVALID"),
])
def test_command_bad_bodies(env, body, status, code):  # noqa: F811 — фикстура команд из test_profiles
    error = _refused(env, "POST", IMPORT, body)
    assert (error.status, error.code) == (status, code)


def test_summary_offers_export_and_import(env):  # noqa: F811 — фикстура команд из test_profiles
    payload, _ = env.view.get(views.CATALOG, {})
    names = {item["name"]: item for item in payload["_actions"]}
    assert names["export"]["href"] == views.CATALOG_EXPORT and names["export"]["method"] == "GET"
    assert names["import"]["body"] == {"catalog": {}, "dry_run": True}


def test_export_reads_rows_of_every_status(tmp_path):
    store = _starter_store(tmp_path / "core.sqlite3")
    store.set_binding_status("share-sber-flat", "draft")
    state, instruments, bindings = store.contents()
    document = export_document(state, instruments, bindings, store.profiles(), robot_version="x",
                               exported_at="2026-11-27T00:00:00Z")
    statuses = {binding["id"]: binding["status"] for item in document["instruments"] for binding in item["bindings"]}
    assert statuses["share-sber-flat"] == "draft" and document["exported_at"] == "2026-11-27T00:00:00Z"
