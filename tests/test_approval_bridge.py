"""Bridge legacy upstream callbacks to browser and modern MCP clients."""

import httpx
import pytest
from fastmcp import Context, FastMCP

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, obtain_tokens, register_client
from tests.test_form_relay import (
    ACCEPTED_CONTENT,
    APPROVAL_API,
    FORM_SCHEMA,
    approval_notice,
    call_tool,
)


@pytest.fixture
async def bridge(run_server):
    upstream = FastMCP("legacy")

    @upstream.tool
    async def confirm(text: str, ctx: Context) -> str:
        reply = await ctx.session.elicit_form(text, FORM_SCHEMA, related_request_id=ctx.request_id)
        return reply.action

    backend = run_server(upstream.http_app(path="/mcp"))
    port = free_port()
    app = create_app(
        gateway_config(
            port, backends={"legacy": {"url": f"{backend.base_url}/mcp", "auth": {"type": "none"}}}
        )
    )
    app.state.backend_clients["legacy"].mode = "legacy"
    base = run_server(app, port).base_url
    async with httpx.AsyncClient(base_url=base) as http:
        client_id = await register_client(http, base)
        token = (await obtain_tokens(http, base, client_id))["access_token"]
        yield http, token


async def test_legacy_upstream_browser(bridge):
    http, token = bridge
    key, _ = approval_notice(await call_tool(http, token, tool="legacy_confirm"))
    submission = {"id": key, "action": "accept", "content": {"form": ACCEPTED_CONTENT}}
    assert (await http.post(APPROVAL_API, json=submission)).is_success
    result = await call_tool(
        http, token, tool="gateway_approval_result", arguments={"approval_id": key}
    )
    assert result["content"][0]["text"] == "accept"


async def test_legacy_upstream_modern_caller(bridge):
    http, token = bridge
    first = await call_tool(http, token, tool="legacy_confirm", form_capable=True)
    assert first["resultType"] == "input_required"
    assert first["inputRequests"]["form"]["params"]["requestedSchema"] == FORM_SCHEMA
    continuation = {
        "requestState": first["requestState"],
        "form_capable": True,
        "inputResponses": {"form": {"action": "accept", "content": ACCEPTED_CONTENT}},
    }
    result = await call_tool(http, token, tool="legacy_confirm", **continuation)
    assert result["content"][0]["text"] == "accept"
    replay = await call_tool(http, token, tool="legacy_confirm", **continuation)
    assert replay["isError"]
