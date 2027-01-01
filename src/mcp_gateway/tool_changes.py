"""Route catalog invalidations to the connections whose access changed."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from weakref import WeakKeyDictionary

from mcp.server.connection import Connection
from mcp.server.subscriptions import ListenHandler, ServerEvent, SubscriptionBus, ToolsListChanged
from mcp.types import SubscriptionsListenRequestParams

logger = logging.getLogger(__name__)
Caller = tuple[str, str]


@dataclass
class _View:
    caller: Caller
    backends: set[str]


class ToolChanges:
    def __init__(self, allowed: Callable[[str, str], set[str]], caller: Callable[[], Caller]):
        self.allowed = allowed
        self.caller = caller
        # Keep neither the request (including credentials) nor the connection alive.
        self.connections: WeakKeyDictionary[Connection, _View] = WeakKeyDictionary()
        self.listeners: dict[Callable[[ServerEvent], None], _View] = {}

    def register(self, connection: Connection) -> None:
        caller = self.caller()
        self.connections[connection] = _View(caller, self.allowed(*caller))

    def install(self, server) -> None:
        # Keep FastMCP's normal events, SDK filters, limits and subscription IDs.
        # Its global publish() cannot scope a browser edit to a single client.
        if server.subscriptions is not None:
            bus = _ScopedBus(server.subscriptions, self)
            server.add_request_handler(
                "subscriptions/listen", SubscriptionsListenRequestParams, ListenHandler(bus)
            )

    async def refresh(self, backend: str | None = None) -> None:
        """After commit, compare grants and include edits to still-visible mounts."""
        current: dict[Caller, set[str]] = {}

        def changed(view: _View) -> bool:
            if view.caller not in current:
                current[view.caller] = self.allowed(*view.caller)
            previous, view.backends = view.backends, current[view.caller]
            return previous != view.backends or backend in view.backends

        targets = [conn for conn, view in self.connections.items() if changed(view)]
        for listener, view in list(self.listeners.items()):
            if changed(view):
                listener(ToolsListChanged())
        if targets:
            await asyncio.gather(*(_notify(conn) for conn in targets))


async def _notify(connection: Connection) -> None:
    try:
        async with asyncio.timeout(1):
            await connection.send_tool_list_changed()
    except Exception:
        # A stale or stalled stream must not fail a committed browser edit.
        logger.debug("Could not deliver tool list change", exc_info=True)


class _ScopedBus:
    def __init__(self, bus: SubscriptionBus, changes: ToolChanges):
        self.bus = bus
        self.changes = changes

    async def publish(self, event: ServerEvent) -> None:
        await self.bus.publish(event)

    def subscribe(self, listener: Callable[[ServerEvent], None]) -> Callable[[], None]:
        caller = self.changes.caller()
        self.changes.listeners[listener] = _View(caller, self.changes.allowed(*caller))
        remove = self.bus.subscribe(listener)

        def unsubscribe() -> None:
            self.changes.listeners.pop(listener, None)
            remove()

        return unsubscribe
