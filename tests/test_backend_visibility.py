"""Backend selection applies to MCP discovery and live requests in both protocol eras."""

from __future__ import annotations

import asyncio
from contextlib import nullcontext
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.skills import Skill, SkillsClientExtension
from fastmcp.skills.provider import SkillCatalogProvider
from mcp.shared.exceptions import MCPError
from mcp.shared.subscriptions import ToolsListChanged
from mcp_types import ServerNotification, ToolListChangedNotification

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, obtain_tokens, register_client


def backend(name: str, requests: list[str]):
    server = FastMCP(name, instructions=f"Instructions for {name}.")

    @server.tool
    def identify() -> str:
        return name

    @server.prompt
    def greeting() -> str:
        return name

    @server.resource("doc://manual")
    def manual() -> str:
        return name

    @server.resource("doc://pages/{page}")
    def page_content(page: str) -> str:
        return f"{name}/{page}"

    server.add_provider(
        SkillCatalogProvider(
            [Skill(name="guide", description="Usage guide", instructions=f"Use {name}.")]
        )
    )
    app = server.http_app(path="/mcp")

    async def record(scope, receive, send):
        if scope["type"] == "http":
            requests.append(scope["method"])
        await app(scope, receive, send)

    return record


@pytest.mark.parametrize("mode", ["auto", "legacy"])
async def test_backend_access_changes_during_an_mcp_connection(run_server, mode):
    private_requests: list[str] = []
    shared = run_server(backend("teams", []))
    private = run_server(backend("teams_ops", private_requests))
    port = free_port()
    app = create_app(
        gateway_config(
            port,
            backends={
                "teams": {"url": f"{shared.base_url}/mcp"},
                "teams_ops": {"url": f"{private.base_url}/mcp"},
            },
        )
    )
    base = run_server(app, port).base_url
    async with httpx.AsyncClient() as http:
        client_id = await register_client(http, base)
        tokens = await obtain_tokens(http, base, client_id)
        cookies = http.cookies

    tools_changed = asyncio.Event()

    async def on_message(message: ServerNotification | Exception) -> None:
        if isinstance(message, ToolListChangedNotification):
            tools_changed.set()

    client = Client(
        StreamableHttpTransport(
            f"{base}/mcp", headers={"Authorization": f"Bearer {tokens['access_token']}"}
        ),
        mode=mode,
        extensions=[SkillsClientExtension()] if mode == "auto" else [],
        message_handler=on_message,
    )
    skill = "skill://teams_ops/guide/SKILL.md"
    management_tools = {"gateway_approval_result", "gateway_status", "gateway_manage_backends"}
    storage = app.state.storage
    storage.set_allowed_backends("admin", client_id, ["teams_ops"])
    async with client:
        if mode == "legacy":
            assert client.initialize_result is not None
            tools = client.initialize_result.capabilities.tools
            assert tools is not None and tools.list_changed is True
        assert "Instructions for teams_ops." in client.instructions
        assert "Instructions for teams." not in client.instructions
        assert {t.name for t in await client.list_tools()} == management_tools | {
            "teams_ops_identify"
        }
        assert (await client.call_tool("teams_ops_identify", {})).content[0].text == "teams_ops"
        assert {p.name for p in await client.list_prompts()} == {"teams_ops_greeting"}
        assert "doc://teams_ops/manual" in {str(r.uri) for r in await client.list_resources()}
        assert "doc://teams_ops/pages/{page}" in {
            t.uri_template for t in await client.list_resource_templates()
        }
        if mode == "auto":
            assert [s.uri for s in await client.list_skills()] == [skill]
            assert (await client.get_skill(skill)).uri == skill

        link = (await client.call_tool("gateway_manage_backends", {})).content[0].text
        grant = parse_qs(urlsplit(link).query)["grant"][0]
        assert not tools_changed.is_set()
        stream = client.listen(tools_list_changed=True) if mode == "auto" else nullcontext()
        async with stream as subscription:
            async with httpx.AsyncClient(base_url=base, cookies=cookies) as browser:
                response = await browser.post(
                    "/auth/api/client", json={"grant": grant, "selected_backends": ["teams"]}
                )
                assert response.status_code == 200
            if mode == "legacy":
                await asyncio.wait_for(tools_changed.wait(), timeout=5)
            else:
                event = await asyncio.wait_for(anext(aiter(subscription)), timeout=5)
                assert isinstance(event, ToolsListChanged)
        previous_requests = len(private_requests)
        # These direct operations reuse known identifiers and warmed metadata.
        with pytest.raises(ToolError, match="Unknown tool"):
            await client.call_tool("teams_ops_identify", {})
        with pytest.raises(MCPError, match="Unknown prompt"):
            await client.get_prompt("teams_ops_greeting")
        for uri in ("doc://teams_ops/manual", "doc://teams_ops/pages/one", skill):
            with pytest.raises(MCPError, match="Resource not found"):
                await client.read_resource(uri)
        if mode == "auto":
            with pytest.raises(MCPError, match="Unknown skill"):
                await client.get_skill(skill)
            assert [s.uri for s in await client.list_skills()] == ["skill://teams/guide/SKILL.md"]
        assert {t.name for t in await client.list_tools()} == management_tools | {"teams_identify"}
        assert {p.name for p in await client.list_prompts()} == {"teams_greeting"}
        assert all("teams_ops" not in str(r.uri) for r in await client.list_resources())
        assert all(
            "teams_ops" not in t.uri_template for t in await client.list_resource_templates()
        )
        status = await client.call_tool("gateway_status", {})
        assert [item["name"] for item in status.structured_content["result"]] == ["teams"]
        assert len(private_requests) == previous_requests

        storage.set_allowed_backends("admin", client_id, [])
        assert {t.name for t in await client.list_tools()} == management_tools
        link = (await client.call_tool("gateway_manage_backends", {})).content[0].text
        assert link.startswith(f"{base}/ui/client?")
        grant = parse_qs(urlsplit(link).query)["grant"][0]
        assert app.state.oauth_provider.management_client("admin", grant) == client_id
