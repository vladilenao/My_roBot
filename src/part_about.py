"""Описания составных частей привязки для людей (add-strategy-parts-api).

Описание живёт атрибутом ``ABOUT`` в классе самой части — стратегии входа, фильтра, профиля выхода; режимы
кластеров — рядом с ``MODES``. Здесь только формы описаний и перечни, общие для всех частей. Модуль без
зависимостей: его импортируют лёгкие модули (``src.clusters.settings``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Mapping

# Характер стратегии входа: имя → подпись.
STYLES: Mapping[str, str] = {
    "trend": "Тренд",
    "mean_reversion": "Возврат к среднему",
    "pattern": "Фигура",
}

# Возможность стратегии — данные в сигнале сверх направления и цены, на которые опираются другие части.
STRATEGY_CAPABILITIES: Mapping[str, str] = {
    "pattern_context": "ориентиры фигуры A, B, C, D",
    "cluster_extreme": "ориентиры бара-экстремума: High, Low, время",
}

# Способ входа стратегии (add-cluster-reversal-strategy): лимит по цене события или стоп-заявка от ориентира.
ENTRY_KINDS: Mapping[str, str] = {
    "limit": "по цене сигнала",
    "stop": "стоп-заявкой от ориентира",
}

# Потребность стратегии (add-cluster-bars-feed) — данные сверх свечей брокера, которые нужны ей самой.
STRATEGY_NEEDS: Mapping[str, str] = {
    "cluster_bars": "кластерные бары ClusterSource",
}


@dataclass(frozen=True)
class PartAbout:
    """Название и одна-две фразы о части; ``requires`` — требование к привязке одной фразой."""

    title: str
    summary: str
    requires: str | None = None

    def problems(self) -> list[str]:
        found = [key for key in ("title", "summary") if not _text(getattr(self, key))]
        if self.requires is not None and not _text(self.requires):
            found.append("requires")
        return [f"пустое поле {key}" for key in found]


@dataclass(frozen=True)
class StrategyAbout:
    """Описание стратегии входа: название, характер, что делает, когда работает, окно и возможности.

    ``window`` — окно подтверждения в свечах: ``None`` — ``strategy_window`` конфигурации, ``0`` — окна нет.
    """

    title: str
    style: str
    summary: str
    details: str
    window: int | None = None
    capabilities: frozenset[str] = field(default_factory=frozenset)
    # Данные сверх свечей, нужные стратегии (``STRATEGY_NEEDS``); не путать с ``capabilities``.
    needs: frozenset[str] = field(default_factory=frozenset)
    # Способ входа (``ENTRY_KINDS``): ``stop`` — стратегия кладёт в событие условие стоп-входа.
    entry: str = "limit"

    def problems(self) -> list[str]:
        found = [f"пустое поле {key}" for key in ("title", "summary", "details") if not _text(getattr(self, key))]
        if self.style not in STYLES:
            found.append(f"неизвестный характер {self.style!r}; допустимые: {', '.join(STYLES)}")
        if self.window is not None and (isinstance(self.window, bool) or not isinstance(self.window, int)
                                        or self.window < 0):
            found.append(f"окно {self.window!r} — целое число >= 0 или None")
        unknown = sorted(set(self.capabilities) - set(STRATEGY_CAPABILITIES))
        if unknown:
            found.append(f"неизвестные возможности {unknown}; допустимые: {', '.join(STRATEGY_CAPABILITIES)}")
        if self.entry not in ENTRY_KINDS:
            found.append(f"неизвестный способ входа {self.entry!r}; допустимые: {', '.join(ENTRY_KINDS)}")
        unknown_needs = sorted(set(self.needs) - set(STRATEGY_NEEDS))
        if unknown_needs:
            found.append(f"неизвестные потребности {unknown_needs}; допустимые: {', '.join(STRATEGY_NEEDS)}")
        return found


def check_about(owner: str, about: object, kind: type) -> None:
    """``ValueError``, если у части ``owner`` нет описания вида ``kind`` или оно неполное."""
    if not isinstance(about, kind):
        raise ValueError(f"У части {owner!r} нет описания ABOUT ({kind.__name__})")
    problems = about.problems()
    if problems:
        raise ValueError(f"Описание части {owner!r} неполное: {'; '.join(problems)}")


def check_abouts(owners: Mapping[str, object], kind: type = PartAbout) -> None:
    for owner, about in owners.items():
        check_about(owner, about, kind)


def capability_titles(names: Iterable[str]) -> str:
    """Подписи возможностей через запятую, в порядке перечня."""
    return ", ".join(STRATEGY_CAPABILITIES[name] for name in STRATEGY_CAPABILITIES if name in set(names))


def _text(value: object) -> bool:
    return isinstance(value, str) and bool(value.strip())
