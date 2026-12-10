from dataclasses import asdict, dataclass
from decimal import Decimal
from enum import StrEnum


class EntryOrderType(StrEnum):
    MARKET = "market"
    LIMIT = "limit"
    # Стоп-заявка на вход (add-cluster-reversal-strategy): исполняется при достижении ``trigger_price``.
    STOP = "stop"


@dataclass(frozen=True)
class TradeAction:
    command_id: str
    trade_id: str
    state_revision: int
    reason: str

    def __post_init__(self) -> None:
        if not self.command_id or not self.trade_id:
            raise ValueError("command_id and trade_id are required")
        if self.state_revision < 0:
            raise ValueError("state_revision cannot be negative")
        if not self.reason:
            raise ValueError("reason is required")


@dataclass(frozen=True)
class OpenTrade(TradeAction):
    quantity: int
    order_type: EntryOrderType = EntryOrderType.MARKET
    limit_price: Decimal | None = None
    trigger_price: Decimal | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _validate_entry_order(self)


@dataclass(frozen=True)
class AddToTrade(TradeAction):
    quantity: int
    order_type: EntryOrderType = EntryOrderType.MARKET
    limit_price: Decimal | None = None
    requested_quantity: int | None = None
    limiting_constraint: str | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        _validate_entry_order(self)
        if self.requested_quantity is not None and (isinstance(self.requested_quantity, bool)
                or not isinstance(self.requested_quantity, int) or self.requested_quantity < 0):
            raise ValueError("requested_quantity must be a non-negative integer")


@dataclass(frozen=True)
class ReduceTrade(TradeAction):
    quantity: int
    target_id: str | None = None
    reference_price: Decimal | None = None


class ExitOrderType(StrEnum):
    """Способ закрытия сделки (add-cluster-exits-profile): не задан — прежнее закрытие."""

    MARKET = "market"
    LIMIT = "limit"


@dataclass(frozen=True)
class CloseTrade(TradeAction):
    reference_price: Decimal | None = None
    # ``market`` — рынок сразу; ``limit`` — лимит по ``limit_price``, ждёт исполнения; ``None`` — прежнее закрытие.
    order_type: ExitOrderType | None = None
    limit_price: Decimal | None = None

    def __post_init__(self) -> None:
        super().__post_init__()
        if self.order_type is not None:
            object.__setattr__(self, "order_type", ExitOrderType(self.order_type))
        if self.order_type is ExitOrderType.LIMIT:
            if not isinstance(self.limit_price, Decimal) or not self.limit_price.is_finite() or self.limit_price <= 0:
                raise ValueError("limit exit requires a finite positive limit_price")
        elif self.limit_price is not None:
            raise ValueError("only a limit exit carries a limit_price")

    @property
    def is_limit(self) -> bool:
        """Ожидающее лимитное закрытие: не «закрытие в процессе» и не вытесняет другие действия."""
        return self.order_type is ExitOrderType.LIMIT


@dataclass(frozen=True)
class MoveStop(TradeAction):
    stop_price: Decimal


@dataclass(frozen=True)
class CancelEntry(TradeAction):
    pass


def _validate_entry_order(action: OpenTrade | AddToTrade) -> None:
    kind = EntryOrderType(action.order_type)
    object.__setattr__(action, "order_type", kind)
    trigger = getattr(action, "trigger_price", None)
    if kind is EntryOrderType.STOP:
        if not isinstance(action, OpenTrade):
            raise ValueError("stop entry is only for opening a trade")
        if isinstance(action.quantity, bool) or not isinstance(action.quantity, int) or action.quantity <= 0:
            raise ValueError("stop entry requires positive integer quantity")
        if not isinstance(trigger, Decimal) or not trigger.is_finite() or trigger <= 0:
            raise ValueError("stop entry requires a finite positive trigger_price")
        if action.limit_price is not None:
            raise ValueError("stop entry cannot carry a limit_price")
        return
    if trigger is not None:
        raise ValueError("only a stop entry carries a trigger_price")
    if kind is EntryOrderType.LIMIT:
        if isinstance(action.quantity, bool) or not isinstance(action.quantity, int) or action.quantity <= 0:
            raise ValueError("limit entry requires positive integer quantity")
        if not isinstance(action.limit_price, Decimal) or not action.limit_price.is_finite() or action.limit_price <= 0:
            raise ValueError("limit entry requires a finite positive limit_price")
    elif action.limit_price is not None:
        raise ValueError("market entry cannot carry a limit_price")


def action_payload(action: TradeAction) -> dict[str, object]:
    data = asdict(action)
    data["type"] = type(action).__name__
    if isinstance(action, (OpenTrade, AddToTrade)) and action.order_type is EntryOrderType.MARKET:
        data.pop("order_type")
        data.pop("limit_price")
    if data.get("trigger_price", "") is None:
        data.pop("trigger_price")
    if isinstance(action, CloseTrade):
        if action.order_type is None:
            data.pop("order_type")
        if action.limit_price is None:
            data.pop("limit_price")
    if data.get("reference_price") is None:
        data.pop("reference_price", None)
    for key in ("requested_quantity", "limiting_constraint"):
        if data.get(key) is None:
            data.pop(key, None)
    return {key: str(value) if isinstance(value, Decimal) else value for key, value in data.items()}


def action_from_payload(payload: dict[str, object]) -> TradeAction:
    data = dict(payload)
    name = data.pop("type")
    for key in ("stop_price", "limit_price", "reference_price", "trigger_price"):
        if data.get(key) is not None:
            data[key] = Decimal(str(data[key]))
    constructors = {
        "OpenTrade": OpenTrade, "AddToTrade": AddToTrade, "ReduceTrade": ReduceTrade,
        "CloseTrade": CloseTrade, "MoveStop": MoveStop, "CancelEntry": CancelEntry,
    }
    if name not in constructors:
        raise ValueError(f"unknown action type {name!r}")
    return constructors[name](**data)
