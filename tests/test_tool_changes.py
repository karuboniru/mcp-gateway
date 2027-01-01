"""Catalog notifications are scoped to a user/client pair, across transports."""

from unittest.mock import AsyncMock, Mock

from mcp.server.subscriptions import InMemorySubscriptionBus, ToolsListChanged

from mcp_gateway.tool_changes import ToolChanges, _ScopedBus


async def test_scoped_tool_changes():
    first = ("alice", "editor")
    other_client = ("alice", "shell")
    other_user = ("bob", "editor")
    grants = {first: {"mail"}, other_client: {"mail"}, other_user: set()}
    changes = ToolChanges(lambda user, client: grants[user, client].copy(), lambda: caller)
    bus = _ScopedBus(InMemorySubscriptionBus(), changes)
    sessions = {}
    events = {}
    for caller in grants:
        sessions[caller] = AsyncMock()
        changes.register(sessions[caller])
        events[caller] = []
        bus.subscribe(events[caller].append)

    caller = first
    second = AsyncMock()
    changes.register(second)
    listener = Mock()
    unsubscribe = bus.subscribe(listener)
    unsubscribe()

    await changes.refresh()
    grants[first].add("papers")
    await changes.refresh()
    await changes.refresh()
    sessions[first].send_tool_list_changed.assert_awaited_once()
    second.send_tool_list_changed.assert_awaited_once()
    assert events[first] == [ToolsListChanged()]
    listener.assert_not_called()
    for key in (other_client, other_user):
        sessions[key].send_tool_list_changed.assert_not_awaited()
        assert not events[key]

    # Editing a visible mount affects both clients, even with unchanged grants.
    second.send_tool_list_changed.side_effect = ConnectionError()
    await changes.refresh("mail")
    assert len(events[first]) == 2
    sessions[other_client].send_tool_list_changed.assert_awaited_once()
    assert events[other_client] == [ToolsListChanged()]
    assert not events[other_user]

    # A deleted backend is no longer in the current grant.
    grants[first].remove("papers")
    await changes.refresh("papers")
    assert len(events[first]) == 3
    assert len(events[other_client]) == 1
