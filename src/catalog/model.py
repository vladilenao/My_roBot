"""Снимок справочника привязок и запросы к нему (refactor-binding-catalog, design.md решение 1)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

from src.strategies.contracts import Assignment

SHARE, FUTURE = "share", "future"
# Виды профилей справочника (add-binding-catalog-profiles): управление сделкой и фильтр сигналов.
MANAGEMENT, FILTER, STRATEGY = "management", "filter", "strategy"


def instrument_assignments(instrument, share_strategies: Mapping, future_strategies: Mapping):
    """Привязки инструмента: акция — по тикеру, фьючерс — по семейству, а если по семейству привязок
    нет — по его коду; семейство не определилось — по двум буквам тикера.

    Возвращает список из словаря как есть (без копии): бот контура на брокере держит
    свои изменяемые словари и ждёт тех же объектов.
    """
    if instrument.instrument_type == FUTURE:
        from src.instruments.futures import FAMILIES, assignment_family

        family = assignment_family(instrument.ticker, getattr(instrument, "short_name", None),
                                   getattr(instrument, "family", None))
        if family is not None:
            return future_strategies.get(family, future_strategies.get(FAMILIES[family][0], []))
        return future_strategies.get(instrument.ticker[:2].upper(), [])
    return share_strategies.get(instrument.ticker, [])


def binding_cards(share_strategies: Mapping, future_strategies: Mapping) -> dict[str, dict]:
    """Все привязки: ``id`` → карточка, в порядке конфигурации."""
    cards: dict[str, dict] = {}
    for instrument_type, strategies in ((SHARE, share_strategies), (FUTURE, future_strategies)):
        for instrument, assignments in strategies.items():
            for item in assignments:
                cards[item.id] = {"id": item.id, "instrument": instrument, "instrument_type": instrument_type,
                                  "strategy": str(item.strategy), "management": item.management,
                                  "filter": item.filter_profile, "timeframe": item.timeframe}
    return cards


@dataclass(frozen=True)
class CatalogInstrument:
    """Инструмент справочника: тикер акции или код семейства фьючерса, тип, ТФ по умолчанию, привязки."""

    key: str
    instrument_type: str
    timeframe: str | None = None
    bindings: tuple[Assignment, ...] = ()


@dataclass(frozen=True)
class CatalogProfile:
    """Профиль справочника (add-binding-catalog-profiles): вид, имя, тип, параметры, ревизия профиля.

    ``parameters`` профиля управления содержит и ``type`` — как в конфигурации: код читает параметры одним словарём.
    """

    kind: str
    name: str
    profile_type: str
    parameters: Mapping[str, Any] = field(default_factory=dict, hash=False)
    revision: int = 1

    @property
    def ref(self) -> str:
        return f"{self.kind}:{self.name}"

    def payload(self) -> dict:
        return {"kind": self.kind, "name": self.name, "type": self.profile_type,
                "parameters": _plain(self.parameters), "revision": self.revision}


def _plain(value):
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def profile_from_payload(payload: Mapping) -> CatalogProfile:
    return CatalogProfile(payload["kind"], payload["name"], payload["type"], dict(payload.get("parameters") or {}),
                          int(payload.get("revision", 1)))


@dataclass(frozen=True)
class BindingCatalog:
    """Неизменяемый снимок справочника: ревизия, инструменты в порядке справочника и активные профили.

    Словари ``share``/``future`` — каждый раз новые: снимок нельзя изменить снаружи. Профили всегда кортеж:
    профилей конфигурации нет (add-binding-catalog-export).
    """

    instruments: tuple[CatalogInstrument, ...] = ()
    revision: int = 0
    profiles: tuple[CatalogProfile, ...] = ()

    @classmethod
    def from_mappings(cls, share: Mapping[str, Sequence[Assignment]] | None = None,
                      future: Mapping[str, Sequence[Assignment]] | None = None, *, revision: int = 0,
                      timeframes: Mapping[tuple[str, str], str | None] | None = None,
                      profiles: Sequence[CatalogProfile] | None = None) -> "BindingCatalog":
        """Снимок из словарей ``ключ → привязки`` (сборка источником и тесты)."""
        timeframes = timeframes or {}
        instruments = tuple(
            CatalogInstrument(key, kind, timeframes.get((kind, key)), tuple(items))
            for kind, source in ((SHARE, share or {}), (FUTURE, future or {}))
            for key, items in source.items()
        )
        return cls(instruments, revision, tuple(profiles or ()))

    # --- профили (add-binding-catalog-profiles, design.md решение 4) -------------
    def profile_list(self) -> tuple[CatalogProfile, ...]:
        """Активные профили снимка."""
        return self.profiles

    def profile(self, kind: str, name: str) -> CatalogProfile | None:
        return next((item for item in self.profile_list() if item.kind == kind and item.name == name), None)

    def management_profiles(self) -> dict[str, dict]:
        """Профили управления: имя → параметры с ``type`` (форма прежнего ``TRADE_MANAGEMENT_PROFILES``)."""
        return {item.name: {**_plain(item.parameters), "type": item.profile_type}
                for item in self.profile_list() if item.kind == MANAGEMENT}

    def profile_versions(self) -> dict[str, int]:
        """Профиль управления → ревизия профиля (версия в плане сделки)."""
        return {item.name: item.revision for item in self.profile_list() if item.kind == MANAGEMENT}

    def filter_profiles(self) -> dict[str, tuple[str, dict]]:
        """Фильтры: имя → (тип, параметры)."""
        return {item.name: (item.profile_type, _plain(item.parameters))
                for item in self.profile_list() if item.kind == FILTER}

    def strategy_profiles(self) -> dict[str, tuple[str, dict, int]]:
        """Профили стратегий (add-cluster-reversal-strategy): имя → (стратегия, параметры, ревизия профиля)."""
        return {item.name: (item.profile_type, _plain(item.parameters), item.revision)
                for item in self.profile_list() if item.kind == STRATEGY}

    def strategy_parameters_for(self, binding: Assignment) -> dict | None:
        """Параметры стратегии привязки из её профиля; профиля нет или не указан — ``None``."""
        name = getattr(binding, "strategy_profile", None)
        found = None if name is None else self.strategy_profiles().get(name)
        return None if found is None else found[1]

    def triple_screens(self) -> dict:
        """Фильтры типа ``triple_screen``: имя → ``TripleScreenParams``."""
        from src.decision.filters.triple_screen import TripleScreenParams

        return {item.name: TripleScreenParams.from_config(dict(item.parameters))
                for item in self.profile_list() if item.kind == FILTER and item.profile_type == "triple_screen"}

    def multipliers(self) -> dict[str, int]:
        """Фильтр типа ``triple_screen`` → множитель ТФ (иерархия Элдера)."""
        return {name: params.multiplier for name, params in self.triple_screens().items()}

    def binding_profiles(self, binding: Assignment) -> tuple[CatalogProfile | None, CatalogProfile | None]:
        """Профиль управления и фильтр привязки в этом снимке."""
        return self.profile(MANAGEMENT, binding.management), self.profile(FILTER, binding.filter_profile)

    # --- привязки ---------------------------------------------------------------
    def _mapping(self, kind: str) -> dict[str, list[Assignment]]:
        return {item.key: list(item.bindings) for item in self.instruments if item.instrument_type == kind}

    @property
    def share(self) -> dict[str, list[Assignment]]:
        """Акции: тикер → привязки (новый словарь)."""
        return self._mapping(SHARE)

    @property
    def future(self) -> dict[str, list[Assignment]]:
        """Фьючерсы: код семейства → привязки (новый словарь)."""
        return self._mapping(FUTURE)

    @property
    def strategies(self) -> tuple[dict[str, list[Assignment]], dict[str, list[Assignment]]]:
        """Пара словарей ``(акции, фьючерсы)`` в форме, которую принимает бот."""
        return self.share, self.future

    def bindings(self) -> tuple[Assignment, ...]:
        """Все привязки в порядке конфигурации: сначала акции, затем фьючерсы."""
        return tuple(binding for item in self.instruments for binding in item.bindings)

    def binding(self, binding_id: str) -> Assignment | None:
        return next((item for item in self.bindings() if item.id == binding_id), None)

    def index(self) -> dict[str, tuple[str, str, Assignment]]:
        """``id`` привязки → (тип, ключ инструмента, привязка)."""
        return {binding.id: (item.instrument_type, item.key, binding)
                for item in self.instruments for binding in item.bindings}

    def cards(self) -> dict[str, dict]:
        """Карточки привязок для API: ``id`` → инструмент, тип, стратегия, управление, фильтр, ТФ."""
        return binding_cards(self.share, self.future)

    def assignments_for(self, instrument) -> list[Assignment]:
        """Привязки инструмента по правилам торговли (``instrument_assignments``)."""
        return list(instrument_assignments(instrument, self.share, self.future))

    def timeframes_for(self, instrument) -> set[str]:
        """ТФ привязок инструмента."""
        return {binding.timeframe for binding in self.assignments_for(instrument)}

    def pairs(self, instruments: Iterable) -> tuple[tuple[object, str], ...]:
        """Пары «инструмент × ТФ привязки» в порядке инструментов, ТФ — по алфавиту."""
        return tuple((instrument, timeframe) for instrument in instruments
                     for timeframe in sorted(self.timeframes_for(instrument)))

    # --- сводки -----------------------------------------------------------------
    @property
    def active_timeframes(self) -> frozenset[str]:
        """ТФ, задействованные привязками (ритм планировщика)."""
        return frozenset(binding.timeframe for binding in self.bindings())

    @property
    def clusters_enabled(self) -> bool:
        """Кластерный фильтр нужен хотя бы одной привязке."""
        return any(binding.clusters != "off" for binding in self.bindings())

    def cluster_mode(self) -> str:
        """Режим «Кластеров» по всем привязкам: один общий или ``mixed``."""
        modes = {binding.clusters for binding in self.bindings()}
        return modes.pop() if len(modes) == 1 else "mixed"


# --- снимок в JSON и обратно (add-binding-catalog-store) ----------------------
def binding_payload(binding: Assignment) -> dict:
    """Все поля привязки в JSON: снимок прогона истории, журнал справочника, ответы API."""
    return {"id": binding.id, "strategy": str(binding.strategy), "management": binding.management,
            "filter": binding.filter_profile, "priority": binding.priority, "timeframe": binding.timeframe,
            "clusters": binding.clusters, "strategy_profile": binding.strategy_profile}


def binding_from_payload(payload: Mapping) -> Assignment:
    return Assignment(payload["id"], payload["strategy"], payload["management"], payload["filter"],
                      int(payload["priority"]), timeframe=payload["timeframe"], clusters=payload["clusters"],
                      strategy_profile=payload.get("strategy_profile"))


def catalog_payload(catalog: BindingCatalog) -> dict:
    """Снимок целиком: ревизия, инструменты в порядке справочника, все поля привязок, профили."""
    payload = {"revision": catalog.revision,
               "instruments": [{"key": item.key, "instrument_type": item.instrument_type, "timeframe": item.timeframe,
                                "bindings": [binding_payload(binding) for binding in item.bindings]}
                               for item in catalog.instruments]}
    payload["profiles"] = [item.payload() for item in catalog.profiles]
    return payload


def catalog_from_payload(payload: Mapping) -> BindingCatalog:
    """Снимок из ``catalog_payload``: равен исходному, включая ревизию, порядок и профили; у снимка прогона до К4
    профилей нет — пустой кортеж (профили добавляет процесс прогона из базы)."""
    profiles = payload.get("profiles") or ()
    return BindingCatalog(tuple(
        CatalogInstrument(item["key"], item["instrument_type"], item.get("timeframe"),
                          tuple(binding_from_payload(binding) for binding in item["bindings"]))
        for item in payload["instruments"]), int(payload["revision"]),
        tuple(profile_from_payload(item) for item in profiles))
