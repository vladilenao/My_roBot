"""Привязки конфигурации как участники состава контура на брокере (add-sandbox-contour).

Участник — ``id`` привязки из ``[strategies.*]``; карточка — инструмент,
стратегия, управление, фильтр и таймфрейм. Состав хранится в
``contour_members`` ``core.sqlite3`` с ключом ``id``.
"""

from __future__ import annotations

from src.assembly.core_state import Member
from src.catalog.model import binding_cards
from src.instruments.futures import FAMILIES, assignment_family, family_for


def binding_catalog(share_strategies: dict, future_strategies: dict) -> dict[str, dict]:
    """Все привязки конфигурации: ``id`` → карточка, в порядке конфигурации."""
    return binding_cards(share_strategies, future_strategies)


def binding_brief(card: dict) -> dict:
    """Привязка в ответе API (add-binding-profiles-api): стратегия, таймфрейм, фильтр и управление."""
    return {"id": card["id"], "strategy": card["strategy"], "timeframe": card["timeframe"],
            "filter": card["filter"], "management": card["management"]}


def instrument_bindings(card: dict, catalog: dict) -> list[dict]:
    """Привязки, по которым торгует участник эмуляции, — по правилам ``assignments_for`` торговли:
    акция — по тикеру, фьючерс — по семейству, а если по семейству привязок нет — по его коду.
    Семейства в карточке состава нет — по тикеру и короткому имени (fix-futures-family-assignments);
    не определилось — по двум буквам тикера."""
    ticker = str(card.get("ticker") or card.get("name") or "")
    if card.get("instrument_type") == "future":
        family = assignment_family(ticker, card.get("short_name") or card.get("name"), card.get("family"))
        kind, keys = "future", ((family, FAMILIES[family][0]) if family in FAMILIES else (ticker[:2].upper(),))
    else:
        kind, keys = "share", (ticker,)
    for key in keys:
        found = [item for item in catalog.values() if item["instrument_type"] == kind and item["instrument"] == key]
        if found:
            return found
    return []


def binding_member(card: dict, instrument: dict | None = None, contract: dict | None = None) -> Member:
    """Участник-привязка: карточка привязки и, если ядро определило, карточка инструмента и контракта
    (add-tinvest-orders). Поля карточки инструмента дописываются к карточке привязки."""
    return Member(card["id"], {**card, **(instrument or {})}, None, contract)


def resolved(member: Member) -> bool:
    """Инструмент привязки определён ядром: у карточки есть тикер, у фьючерса — и карточка контракта."""
    instrument = member.instrument or {}
    if not instrument.get("ticker"):
        return False
    return instrument.get("instrument_type") != "future" or bool(member.contract)


def unknown_bindings(ids, catalog, contour: str | None = None) -> list[tuple[str, str]]:
    """Отказы ``(id, причина)`` для привязок, которых нет среди активных; у карточек текущей ревизии справочника
    (``LiveCards``) — причина по статусу: черновик, архив, нет в справочнике (add-binding-catalog-edit).

    Стоп-вход и профиль с лимитом выхода — только на контуре с этими умениями (add-broker-stop-entry-and-exits);
    ``contour`` — номер контура на брокере, без него умений нет.
    """
    from src.broker_contour.contours import LIMIT_EXIT, STOP_ENTRY, live_contour, order_features

    why = getattr(catalog, "reason", None)
    refused = [(item, (why(item) if why is not None else None) or "Привязки нет в конфигурации.")
               for item in ids if item not in catalog]
    features = order_features(contour)
    spec = live_contour(contour) if contour else None
    title = (spec.name or spec.contour_id) if spec is not None else "на брокере"
    if STOP_ENTRY not in features:
        refused += [(item, stop_entry_refusal(title)) for item in ids if item in catalog and _stop_entry(catalog[item])]
    if LIMIT_EXIT not in features:
        management_type = getattr(catalog, "management_type", None) or (lambda name: name)
        refused += [(item, limit_exit_refusal(title)) for item in ids if item in catalog
                    and management_type(str(catalog[item].get("management"))) in LIMIT_EXIT_PROFILES]
    return refused


def stop_entry_refusal(title: str) -> str:
    """Отказ состава: у контура нет умения ``stop_entry``."""
    return f"Вход стоп-заявкой на контуре «{title}» пока не поддерживается."


def limit_exit_refusal(title: str) -> str:
    """Отказ состава: у контура нет умения ``limit_exit``."""
    return f"Лимит выхода по RSI на контуре «{title}» пока не поддерживается."


# Типы профилей выхода, которые ставят лимит выхода по цене команды (CloseTrade способом limit).
LIMIT_EXIT_PROFILES = frozenset({"cluster_exits"})


def _stop_entry(card) -> bool:
    from src.strategies.registry import strategy_entry

    try:
        return strategy_entry(str(card.get("strategy"))) == "stop"
    except (ValueError, AttributeError):
        return False


def emulation_traded(card: dict, emulation_members) -> bool:
    """Инструмент привязки сейчас в составе эмуляции: акция — по тикеру, фьючерс — по семейству."""
    for member in emulation_members:
        if not member.active:
            continue
        ticker = str(member.instrument.get("ticker") or "")
        if card["instrument_type"] == "share" and ticker.upper() == card["instrument"].upper():
            return True
        if card["instrument_type"] == "future":
            try:
                family = family_for(ticker, member.name)
            except ValueError:
                family = None
            if family is not None and family.upper() == card["instrument"].upper():
                return True
    return False
