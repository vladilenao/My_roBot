"""Схема параметров стратегии входа (add-cluster-reversal-strategy, ``strategy-contract``).

Стратегия МОЖЕТ объявить атрибут класса ``PARAMETERS`` — схему: у каждого параметра тип, значение по умолчанию,
границы, подпись и единица; плюс правила связей между параметрами. Значения хранятся в справочнике профилем вида
``strategy``. Проверка — одна функция ``StrategyParameters.normalize`` для справочника, API и тестов.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Callable, Mapping, Sequence

INTEGER, NUMBER, CHOICE, OPTIONAL_NUMBER = "integer", "number", "choice", "number_or_null"
# Профиль выхода cluster_exits (add-cluster-exits-profile): да/нет и список меток кластерного бара из ``choices``.
BOOLEAN, LABELS = "boolean", "labels"
KINDS = (INTEGER, NUMBER, CHOICE, OPTIONAL_NUMBER, BOOLEAN, LABELS)


@dataclass(frozen=True)
class ParameterSpec:
    """Параметр стратегии: тип, значение по умолчанию, границы (включительно, если не ``exclusive_min``)."""

    name: str
    kind: str
    default: Any
    title: str
    unit: str = ""
    minimum: float | None = None
    maximum: float | None = None
    exclusive_min: bool = False
    choices: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.kind not in KINDS:
            raise ValueError(f"неизвестный тип параметра {self.kind!r}")
        if self.kind == CHOICE and self.default not in self.choices:
            raise ValueError(f"значение по умолчанию {self.name} не из вариантов")
        if self.kind in (BOOLEAN, LABELS) and self.check(self.default) is not None:
            raise ValueError(f"значение по умолчанию {self.name} не проходит проверку")

    def check(self, value: Any) -> str | None:
        """Причина отказа значения или ``None``."""
        if self.kind == CHOICE:
            if value not in self.choices:
                return f"{self.name}: одно из {', '.join(self.choices)}"
            return None
        if self.kind == BOOLEAN:
            return None if isinstance(value, bool) else f"{self.name}: true или false"
        if self.kind == LABELS:
            if not isinstance(value, (list, tuple)) or any(not isinstance(item, str) for item in value):
                return f"{self.name}: список меток"
            unknown = [item for item in value if item not in self.choices]
            if unknown:
                return f"{self.name}: неизвестные метки {', '.join(unknown)}; допустимые: {', '.join(self.choices)}"
            if len(set(value)) != len(value):
                return f"{self.name}: метки не должны повторяться"
            return None
        if value is None:
            return None if self.kind == OPTIONAL_NUMBER else f"{self.name}: значение обязательно"
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return f"{self.name}: {'целое число' if self.kind == INTEGER else 'число'}"
        if self.kind == INTEGER and not isinstance(value, int):
            return f"{self.name}: целое число"
        if not math.isfinite(value):
            return f"{self.name}: конечное число"
        low, high = self.minimum, self.maximum
        too_low = low is not None and (value <= low if self.exclusive_min else value < low)
        too_high = high is not None and value > high
        if too_low or too_high:
            return f"{self.name}: {self.bounds()}"
        return None

    def bounds(self) -> str:
        low = "" if self.minimum is None else f"{'> ' if self.exclusive_min else ''}{_fmt(self.minimum)}"
        high = "" if self.maximum is None else _fmt(self.maximum)
        if low and high and not self.exclusive_min:
            return f"{low}…{high}"
        parts = [part for part in (low, f"<= {high}" if high else "") if part]
        if self.kind == OPTIONAL_NUMBER:
            parts.append("или null")
        return ", ".join(parts) or "любое"

    def payload(self) -> dict:
        """Описание для API справочника частей."""
        return {"name": self.name, "type": self.kind,
                "default": list(self.default) if self.kind == LABELS else self.default, "title": self.title, "unit": self.unit,
                "minimum": self.minimum, "maximum": self.maximum, "exclusive_minimum": self.exclusive_min,
                "choices": list(self.choices)}


def _fmt(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


@dataclass(frozen=True)
class StrategyParameters:
    """Схема параметров стратегии: параметры по порядку и правила связей (``rules(values) -> [причины]``)."""

    specs: tuple[ParameterSpec, ...]
    rules: Callable[[Mapping[str, Any]], Sequence[str]] | None = field(default=None, compare=False)

    def names(self) -> tuple[str, ...]:
        return tuple(spec.name for spec in self.specs)

    def defaults(self) -> dict[str, Any]:
        return {spec.name: spec.default for spec in self.specs}

    def problems(self, values: Mapping[str, Any]) -> list[str]:
        """Все причины отказа набора значений (незнакомые ключи, значения, связи)."""
        if not isinstance(values, Mapping):
            return ["параметры — объект"]
        unknown = sorted(set(values) - set(self.names()))
        if unknown:
            return [f"незнакомые параметры {unknown}; допустимые: {', '.join(self.names())}"]
        full = {**self.defaults(), **dict(values)}
        found = [reason for spec in self.specs if (reason := spec.check(full[spec.name])) is not None]
        if not found and self.rules is not None:
            found.extend(self.rules(full))
        return found

    def normalize(self, values: Mapping[str, Any] | None) -> dict[str, Any]:
        """Полный набор значений (недостающие — по умолчанию); нарушение — ``ValueError`` с причинами."""
        values = {} if values is None else values
        problems = self.problems(values)
        if problems:
            raise ValueError("; ".join(problems))
        full = {**self.defaults(), **dict(values)}
        # Целое, записанное как 3.0 в JSON, остаётся числом; число-параметр 2 приводится к float для единообразия.
        return {spec.name: (float(full[spec.name]) if spec.kind in (NUMBER, OPTIONAL_NUMBER)
                            and full[spec.name] is not None
                            else list(full[spec.name]) if spec.kind == LABELS else full[spec.name])
                for spec in self.specs}

    def payload(self) -> list[dict]:
        return [spec.payload() for spec in self.specs]
