"""Native handshake forms with independent frontend and backend negotiation."""

from __future__ import annotations

import asyncio

import httpx
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.server.dependencies import get_http_request
from mcp import types
from mcp_types.version import LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, obtain_tokens, register_client

SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
}


@pytest.mark.parametrize("backend_version", [LATEST_HANDSHAKE_VERSION, LATEST_MODERN_VERSION])
async def test_handshake_forms_reach_each_concurrent_caller(run_server, backend_version):
    backend = FastMCP("forms")

    @backend.tool
    async def confirm(label: str, ctx: Context) -> str | types.InputRequiredResult:
        assert ctx.session.protocol_version == backend_version
        caps = ctx.session.client_capabilities
        assert caps.elicitation == types.ElicitationCapability(
            form=types.FormElicitationCapability()
        )
        assert caps.roots is None and caps.sampling is None
        headers = get_http_request().headers
        assert headers["authorization"] == "Bearer upstream-token"
        assert "x-front-only" not in headers
        if backend_version == LATEST_HANDSHAKE_VERSION:
            result = await ctx.session.elicit_form(label, SCHEMA, related_request_id=ctx.request_id)
        elif ctx.input_responses is None:
            ask = types.ElicitRequestFormParams(message=label, requested_schema=SCHEMA)
            return types.InputRequiredResult(
                input_requests={"confirm": types.ElicitRequest(params=ask)}, request_state=label
            )
        else:
            assert ctx.request_state == label
            result = ctx.input_responses["confirm"]
        assert isinstance(result, types.ElicitResult) and result.action == "accept"
        return result.content["answer"]

    upstream = run_server(backend.http_app(path="/mcp"))
    port = free_port()
    app = create_app(
        gateway_config(
            port,
            backends={
                "forms": {
                    "url": f"{upstream.base_url}/mcp",
                    "auth": {"type": "bearer", "token": "upstream-token"},
                }
            },
        )
    )
    # Pin the handshake variant to exercise real elicitation/create. Automatic
    # fallback negotiation is covered independently in test_protocol_eras.
    if backend_version == LATEST_HANDSHAKE_VERSION:
        app.state.backend_clients["forms"].mode = "legacy"
    base = run_server(app, port).base_url
    async with httpx.AsyncClient() as http:
        client_id = await register_client(http, base)
        token = (await obtain_tokens(http, base, client_id))["access_token"]

    both_forms_open = asyncio.Barrier(2)

    async def invoke(label: str):
        async def answer(message, response_type, params, context):
            assert message == label
            assert params.requested_schema == SCHEMA
            await asyncio.wait_for(both_forms_open.wait(), timeout=10)
            return {"answer": label}

        transport = StreamableHttpTransport(
            f"{base}/mcp", headers={"Authorization": f"Bearer {token}", "X-Front-Only": label}
        )
        async with Client(transport, mode="legacy", roots=[], elicitation_handler=answer) as client:
            result = await client.call_tool("forms_confirm", {"label": label}, timeout=15)
        assert result.content[0].text == label

    await asyncio.gather(invoke("first"), invoke("second"))
