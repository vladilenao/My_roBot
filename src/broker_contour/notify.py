"""Уведомления контура на брокере: события ``broker_account`` в свою шину и свой канал.

С заявками (add-tinvest-orders) канал контура получает и торговые события своего
контура — сигнал, карточку сделки с меткой контура, ``order_accepted`` и
``broker_order``; списки ``[notifier.telegram] events`` эмуляции на него не влияют.
"""

from __future__ import annotations

import uuid
from pathlib import Path

from src.broker_contour.contours import CONTOUR_TITLES
from src.broker_contour.port import AccountSnapshot
from src.events.bus import EventBus
from src.events.event import Event
from src.events.types import TRADING_EVENT_TYPES, EventType

DELIVERY_FILE = "telegram_delivery.sqlite3"

BROKER_TYPES = frozenset({EventType.BROKER_ACCOUNT, EventType.BROKER_ORDER})
TRADING_TYPES = BROKER_TYPES | TRADING_EVENT_TYPES | {EventType.ORDER_ACCEPTED}
CONSOLE_TRADING_TYPES = TRADING_TYPES | {EventType.REJECTED, EventType.RISK_LIMIT_HIT, EventType.ERROR}


def build_channels(*, bot_token: str, channel_id: str, directory: Path, cloudflare_url: str | None,
                   tz_offset_hours: float, request_timeout: float, max_transport_attempts: int,
                   contour: str = "sandbox", orders: bool = False) -> list:
    """Консоль процесса и Telegram-канал контура: ``broker_account``, с заявками — и торговые события."""
    from src.notifier.console import ConsoleChannel
    from src.notifier.telegram import TelegramChannel

    types = TRADING_TYPES if orders else {EventType.BROKER_ACCOUNT}
    return [
        ConsoleChannel(supported_types=CONSOLE_TRADING_TYPES if orders else types),
        TelegramChannel(bot_token=bot_token, channel_id=channel_id, cloudflare_url=cloudflare_url,
                        tz_offset_hours=tz_offset_hours, supported_types=types, request_timeout=request_timeout,
                        max_transport_attempts=max_transport_attempts, delivery_path=Path(directory) / DELIVERY_FILE,
                        title=CONTOUR_TITLES.get(contour)),
    ]


class BrokerNotifier:
    def __init__(self, bus: EventBus, *, contour: str, account_tail: str = "…"):
        self._bus = bus
        self._contour = contour
        self.account_tail = account_tail

    def _publish(self, kind: str, **fields) -> None:
        self._bus.publish(Event.broker_account(kind, contour=self._contour, account=self.account_tail,
                                               event_id=str(uuid.uuid4()), **fields))

    def started(self, snapshot: AccountSnapshot, *, bindings: int, generation: int | None,
                orders_enabled: bool | None = None, access_level: str | None = None,
                warnings: list | None = None) -> None:
        extra = {} if access_level is None else {"access_level": access_level, "warnings": list(warnings or ())}
        self._publish("started", rub=snapshot.rub, liquid_portfolio=snapshot.liquid_portfolio,
                      holdings=[{"name": name, "lots": lots} for name, lots in snapshot.holdings],
                      orders=len(snapshot.orders), stop_orders=len(snapshot.stop_orders), bindings=bindings,
                      generation=generation, orders_enabled=orders_enabled, **extra)

    def alarm(self, items, frozen, *, reason: str | None = None) -> None:
        self._publish("reconcile_alarm", mismatches=list(items), frozen=list(frozen), reason=reason)

    def refused(self, reason: str) -> None:
        """Контур не стартует (add-account-contour): тревога отказа допуска, без сверки и заморозок."""
        self._publish("refused", reason=reason)

    def cleared(self, unfrozen) -> None:
        self._publish("reconcile_cleared", unfrozen=list(unfrozen))

    def execution_hold(self, items) -> None:
        """Исполнение 1m инструмента со сделками стоит дольше порога (fix-sandbox-restart-safety)."""
        self._publish("execution_hold", holds=list(items))

    def execution_resumed(self, items) -> None:
        self._publish("execution_resumed", holds=list(items))

    def guard_tripped(self, guard: str, detail: dict, *, since: str | None, until: str | None) -> None:
        """Сработал предохранитель (add-account-guards): тревога в канал контура."""
        self._publish("guard_tripped", guard=guard, guard_detail=dict(detail), since=since, until=until)

    def drift_triggered(self, binding: str, *, text: str, triggered_at: str | None) -> None:
        """Сработало правило отключения привязки (add-launch-guard): только предупреждение, выключает оператор."""
        self._publish("drift", binding=binding, text=text, triggered_at=triggered_at)

    def guard_cleared(self, guard: str, why: str) -> None:
        self._publish("guard_cleared", guard=guard, reason=why)

    def catalog_changed(self, binding: str, *, before: int | None, after: int | None, changes: list[str],
                        catalog_revision: int) -> None:
        """Привязка состава изменилась в новой ревизии справочника (add-binding-catalog-edit): что и как."""
        self._publish("catalog_changed", binding=binding, revision_before=before, revision_after=after,
                      changes=list(changes), catalog_revision=catalog_revision)

    def stopped(self, reason: str, *, open_positions: int | None = None, broker_stops: int | None = None) -> None:
        self._publish("stopped", reason=reason, open_positions=open_positions, broker_stops=broker_stops)
