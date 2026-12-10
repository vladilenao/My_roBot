"""Ресурсы /api/v1/catalog/parts и …/parts/options (add-strategy-parts-api)."""

from __future__ import annotations

import pytest

from src.bot import control_views as views
from src.bot.catalog_view import CatalogView, CatalogViewError
from src.catalog.store import CatalogStore
from tests.unit.bot.test_catalog_api import _get, catalog_server, view  # noqa: F401 — фикстуры
from tests.unit.bot.test_catalog_commands import SBER_FLAT, _refused, env  # noqa: F401 — фикстура
from tests.unit.bot.test_launch_control import CONTROL_KEY, _call, _problem
from tests.unit.clusters.test_report import _check

SBER_FULL = dict(instrument="share:SBER", strategy="flat_triangle", timeframe="1h", filter="basic_levels",
                 management="levels_rr", clusters="off")


def _bad(view, path, **query):  # noqa: F811
    with pytest.raises(CatalogViewError) as caught:
        _get(view, path, **query)
    return caught.value


def test_parts_and_summary_link(view):  # noqa: F811
    parts, revision = _get(view, views.CATALOG_PARTS)
    assert revision == 1
    names = [item["name"] for item in parts["strategies"]]
    assert names == sorted(names) and {"flat_triangle", "harmonic_abcd", "ma_cloud_rsi_macd",
                                       "macd_rsi_stoch"} <= set(names)
    assert parts["_links"] == {"self": {"href": views.CATALOG_PARTS}, "options": {"href": views.CATALOG_PART_OPTIONS},
                               "catalog": {"href": views.CATALOG}}
    assert _get(view, views.CATALOG)[0]["_links"]["parts"] == {"href": views.CATALOG_PARTS}
    assert _bad(view, views.CATALOG_PARTS, x="1").code == "INVALID_REQUEST"


def test_options_rules_and_choice(view):  # noqa: F811
    options, _ = _get(view, views.CATALOG_PART_OPTIONS, strategy="flat_triangle", timeframe="1d")
    assert options["choice"] == {"strategy": "flat_triangle", "timeframe": "1d", "instrument": None, "filter": None,
                                 "management": None, "clusters": None}
    refused = {item["name"]: item["reason"] for key in ("management", "filters") for item in options[key]
               if not item["available"]}
    assert set(refused) == {"pattern_targets", "cluster_exits", "triple_screen"}
    assert options["_links"]["self"]["href"] == views.CATALOG_PART_OPTIONS + "?strategy=flat_triangle&timeframe=1d"


def test_options_duplicates(view):  # noqa: F811
    options, _ = _get(view, views.CATALOG_PART_OPTIONS, **{**SBER_FULL, "instrument": "share:sber"})
    assert options["choice"]["instrument"] == {"type": "share", "key": "SBER"}
    assert options["duplicates"] == [{"id": "share-sber-flat", "status": "active",
                                      "_links": {"self": {"href": views.CATALOG_BINDINGS + "/share-sber-flat"}}}]
    other, _ = _get(view, views.CATALOG_PART_OPTIONS, **{**SBER_FULL, "management": "atr_trend"})
    assert other["duplicates"] == []


@pytest.mark.parametrize("query, words", [
    ({"strategy": "no_such"}, "flat_triangle"), ({"timeframe": "2h"}, "1h"), ({"clusters": "on"}, "shadow"),
    ({"filter": "no_such"}, "basic_levels"), ({"management": "no_such"}, "levels_rr"),
    ({"instrument": "bond:X"}, "share:SBER"), ({"instrument": "future:ZZZ"}, "семейство"), ({"bogus": "1"}, "bogus")])
def test_options_refuse_unknown(view, query, words):  # noqa: F811
    error = _bad(view, views.CATALOG_PART_OPTIONS, **query)
    assert error.code == "INVALID_REQUEST" and words in error.detail


def test_parts_need_catalog(tmp_path):
    empty = CatalogView(store=CatalogStore(tmp_path / "core.sqlite3"), trading={}, members=lambda contour: ())
    for path in (views.CATALOG_PARTS, views.CATALOG_PART_OPTIONS):
        assert _bad(empty, path).code == "CATALOG_NOT_READY"


def test_commands_refuse_with_option_reason(env):  # noqa: F811
    """add-binding и copy отказывают тем же текстом, что недоступный вариант конструктора."""
    options, _ = _get(env.view, views.CATALOG_PART_OPTIONS, strategy="flat_triangle", timeframe="1d")
    reasons = {item["name"]: item["reason"] for key in ("management", "filters") for item in options[key]}
    revision = env.store.contents()[0].revision
    error = _refused(env, "POST", views.CATALOG_BINDINGS, {
        "instrument": {"type": "share", "key": "SBER"}, "strategy": "flat_triangle", "management": "pattern_targets",
        "status": "draft"})
    assert error.code == "CATALOG_INVALID" and error.detail.endswith(": " + reasons["pattern_targets"])
    error = _refused(env, "POST", SBER_FLAT + "/copy", {"management": "pattern_targets", "id": "share-sber-flat-pt"})
    assert error.code == "CATALOG_INVALID" and error.detail.endswith(": " + reasons["pattern_targets"])
    error = _refused(env, "POST", SBER_FLAT + "/copy", {"timeframe": "1d", "filter": "triple_screen",
                                                        "id": "share-sber-flat-1d"})
    assert error.code == "CATALOG_INVALID" and error.detail.endswith(": " + reasons["triple_screen"])
    assert env.store.contents()[0].revision == revision


def test_http_schemas(catalog_server):  # noqa: F811
    routes = {views.CATALOG_PARTS: "CatalogParts",
              views.CATALOG_PART_OPTIONS + "?strategy=flat_triangle&timeframe=1d": "CatalogPartOptions",
              views.CATALOG_PART_OPTIONS + "?instrument=share:SBER&strategy=flat_triangle&timeframe=1h"
              "&filter=basic_levels&management=levels_rr&clusters=off": "CatalogPartOptions"}
    for path, schema in routes.items():
        status, payload, headers = _call(catalog_server, "GET", path, CONTROL_KEY)
        assert status == 200 and headers["ETag"] == '"1"', path
        _check(payload, {"$ref": f"#/components/schemas/{schema}"}, path)
    status, payload, headers = _call(catalog_server, "GET", views.CATALOG_PART_OPTIONS + "?strategy=x", CONTROL_KEY)
    _problem(400, payload, headers, "INVALID_REQUEST")
