"""End-to-end form elicitation through the gateway's MCP and browser interfaces."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from fastmcp import FastMCP
from mcp_types.version import LATEST_MODERN_VERSION
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, obtain_tokens, register_client

TOOL_NAME = "modern_echo"
ARGUMENTS = {"text": "a test message"}
FORM_KEY = "approval"
FORM_MESSAGE = "Approve this tool call?"
FORM_SCHEMA = {
    "type": "object",
    "properties": {"choice": {"type": "string", "enum": ["ALLOW_ONCE", "DENY"]}},
    "required": ["choice"],
}
FORM_REQUEST = {
    "method": "elicitation/create",
    "params": {"mode": "form", "message": FORM_MESSAGE, "requestedSchema": FORM_SCHEMA},
}
REQUEST_STATE = "opaque-backend-state"
SECOND_REQUEST_STATE = "opaque-second-state"
SECOND_FORM_MESSAGE = "Confirm this tool call again?"
MULTI_ROUND_ARGUMENTS = {"text": "two approvals"}
ACCEPTED_CONTENT = {"choice": "ALLOW_ONCE"}
APPROVAL_API = "/auth/api/approval"


def make_backend(calls: list[tuple[str | None, dict]]):
    backend = FastMCP(name="modern-backend")

    @backend.tool
    def echo(text: str) -> str:
        return text

    app = backend.http_app(path="/mcp")

    class FormToolMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            if request.headers.get("mcp-method") != "tools/call":
                return await call_next(request)

            body = await request.json()
            params = body["params"]
            calls.append((request.headers.get("mcp-protocol-version"), params))
            state = params.get("requestState")
            if state is None:
                result = {
                    "resultType": "input_required",
                    "requestState": REQUEST_STATE,
                    "inputRequests": {FORM_KEY: FORM_REQUEST},
                }
            elif state == REQUEST_STATE and params["arguments"] == MULTI_ROUND_ARGUMENTS:
                result = {
                    "resultType": "input_required",
                    "requestState": SECOND_REQUEST_STATE,
                    "inputRequests": {
                        FORM_KEY: {
                            **FORM_REQUEST,
                            "params": {**FORM_REQUEST["params"], "message": SECOND_FORM_MESSAGE},
                        }
                    },
                }
            else:
                action = params["inputResponses"][FORM_KEY]["action"]
                result = {
                    "resultType": "complete",
                    "content": [{"type": "text", "text": f"Backend received {action}"}],
                }
            return JSONResponse({"jsonrpc": "2.0", "id": body["id"], "result": result})

    app.add_middleware(FormToolMiddleware)
    return app


@pytest.fixture
async def form_stack(run_server):
    calls: list[tuple[str | None, dict]] = []
    backend = run_server(make_backend(calls))
    port = free_port()
    config = gateway_config(
        port,
        backends={"modern": {"url": f"{backend.base_url}/mcp", "auth": {"type": "none"}}},
        users=[{"username": "admin", "password": "pw"}, {"username": "other", "password": "pw"}],
    )
    base = run_server(create_app(config), port).base_url
    async with httpx.AsyncClient() as http:
        client_id = await register_client(http, base)
        token = (await obtain_tokens(http, base, client_id))["access_token"]
    return base, client_id, token, calls


async def call_tool(
    http: httpx.AsyncClient,
    token: str,
    *,
    form_capable: bool = False,
    tool: str = TOOL_NAME,
    arguments: dict | None = None,
    **continuation,
) -> dict:
    headers = {
        "Accept": "application/json, text/event-stream",
        "Authorization": f"Bearer {token}",
        "MCP-Protocol-Version": LATEST_MODERN_VERSION,
        "Mcp-Method": "tools/call",
        "Mcp-Name": tool,
    }
    capabilities = {"elicitation": {"form": {}}} if form_capable else {}
    body = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {
            "name": tool,
            "arguments": ARGUMENTS if arguments is None else arguments,
            "_meta": {
                "io.modelcontextprotocol/protocolVersion": LATEST_MODERN_VERSION,
                "io.modelcontextprotocol/clientCapabilities": capabilities,
            },
            **continuation,
        },
    }
    response = await http.post("/mcp", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert "result" in response.json(), response.text
    return response.json()["result"]


def approval_notice(result: dict) -> tuple[str, str]:
    assert result.get("resultType") != "input_required"
    text = "\n".join(item["text"] for item in result["content"] if item["type"] == "text")
    link = re.search(r"/ui/approval\?id=[A-Za-z0-9_-]+", text)
    result_id = re.search(r'gateway_approval_result\(approval_id="([A-Za-z0-9_-]+)"\)', text)
    assert link and result_id, text
    return parse_qs(urlparse(link[0]).query)["id"][0], result_id[1]


async def collect_result(http: httpx.AsyncClient, token: str, result_id: str) -> dict:
    return await call_tool(
        http, token, tool="gateway_approval_result", arguments={"approval_id": result_id}
    )


async def login_browser(browser: httpx.AsyncClient, username: str = "admin") -> None:
    response = await browser.post("/auth/api/login", json={"username": username, "password": "pw"})
    assert response.status_code == 200, response.text


def assert_backend_relay(calls: list[tuple[str | None, dict]], expected_response: dict) -> None:
    assert [version for version, _ in calls] == [LATEST_MODERN_VERSION] * 2
    first, resumed = (params for _, params in calls)
    for params in (first, resumed):
        assert params["name"] == "echo"
        assert params["arguments"] == ARGUMENTS
    capabilities = first["_meta"]["io.modelcontextprotocol/clientCapabilities"]
    assert "form" in capabilities["elicitation"]
    assert "requestState" not in first
    assert resumed["requestState"] == REQUEST_STATE
    assert resumed["inputResponses"] == {FORM_KEY: expected_response}


async def test_native_form_round_trip(form_stack):
    base, _, token, calls = form_stack
    answer = {"action": "accept", "content": ACCEPTED_CONTENT}
    async with httpx.AsyncClient(base_url=base) as http:
        pending = await call_tool(http, token, form_capable=True)
        assert pending["resultType"] == "input_required"
        assert pending["inputRequests"] == {FORM_KEY: FORM_REQUEST}

        result = await call_tool(
            http,
            token,
            form_capable=True,
            requestState=pending["requestState"],
            inputResponses={FORM_KEY: answer},
        )

    assert result["content"][0]["text"] == "Backend received accept"
    assert_backend_relay(calls, answer)


async def test_browser_form_round_trip_requires_the_requesting_user(form_stack):
    base, client_id, token, calls = form_stack
    answer = {"action": "accept", "content": ACCEPTED_CONTENT}
    async with (
        httpx.AsyncClient(base_url=base) as mcp,
        httpx.AsyncClient(base_url=base) as browser,
    ):
        pending_id, result_id = approval_notice(await call_tool(mcp, token))
        assert approval_notice(await call_tool(mcp, token)) == (pending_id, result_id)
        assert len(calls) == 1

        query = {"id": pending_id}
        submission = {"id": pending_id, "action": "accept", "content": {FORM_KEY: ACCEPTED_CONTENT}}
        assert (await browser.get(APPROVAL_API, params=query)).status_code == 401
        assert (await browser.post(APPROVAL_API, json=submission)).status_code == 401

        await login_browser(browser, "other")
        assert (await browser.get(APPROVAL_API, params=query)).status_code == 404
        assert (await browser.post(APPROVAL_API, json=submission)).status_code == 404

        await login_browser(browser)
        response = await browser.get(APPROVAL_API, params=query)
        assert response.status_code == 200, response.text
        details = response.json()
        assert details["client_id"] == client_id
        assert details["client_name"] == "pytest client"
        assert details["backend"] == "modern"
        assert details["tool"] == TOOL_NAME
        assert details["arguments"] == ARGUMENTS
        assert details["result_id"] == result_id
        assert details["forms"] == [
            {"key": FORM_KEY, "message": FORM_MESSAGE, "requestedSchema": FORM_SCHEMA}
        ]
        assert details["expires_at"]

        invalid = {**submission, "content": {FORM_KEY: {"choice": "INVALID"}}}
        assert (await browser.post(APPROVAL_API, json=invalid)).status_code == 422
        assert (await browser.get(APPROVAL_API, params=query)).status_code == 200
        assert len(calls) == 1

        response = await browser.post(APPROVAL_API, json=submission)
        assert response.status_code == 200, response.text
        assert response.json() == {"ok": True}
        assert (await browser.post(APPROVAL_API, json=submission)).status_code == 409
        result = await collect_result(mcp, token, result_id)

        # A distinct OAuth client for the same user has its own result scope.
        other_client_id = await register_client(mcp, base)
        assert other_client_id != client_id
        other_token = (await obtain_tokens(mcp, base, other_client_id))["access_token"]
        denied = await collect_result(mcp, other_token, result_id)
        assert denied["isError"]
        assert "Approval unavailable" in denied["content"][0]["text"]
        assert await collect_result(mcp, token, result_id) == result

    assert result["content"][0]["text"] == "Backend received accept"
    assert_backend_relay(calls, answer)


@pytest.mark.parametrize("action", ["decline", "cancel"])
async def test_browser_form_relays_negative_decision(form_stack, action):
    base, _, token, calls = form_stack
    async with httpx.AsyncClient(base_url=base) as http:
        await login_browser(http)
        pending_id, result_id = approval_notice(await call_tool(http, token))
        response = await http.post(APPROVAL_API, json={"id": pending_id, "action": action})
        assert response.status_code == 200, response.text
        result = await collect_result(http, token, result_id)

    assert result["content"][0]["text"] == f"Backend received {action}"
    assert_backend_relay(calls, {"action": action})


async def test_browser_form_rotates_the_link_on_each_round(form_stack):
    base, _, token, calls = form_stack
    async with httpx.AsyncClient(base_url=base) as http:
        await login_browser(http)
        pending = await call_tool(http, token, arguments=MULTI_ROUND_ARGUMENTS)
        first_id, result_id = approval_notice(pending)
        submission = {"id": first_id, "action": "accept", "content": {FORM_KEY: ACCEPTED_CONTENT}}
        response = await http.post(APPROVAL_API, json=submission)
        assert response.status_code == 200, response.text

        second_id, second_result_id = approval_notice(await collect_result(http, token, result_id))
        assert second_result_id == result_id
        assert second_id != first_id
        assert (await http.get(APPROVAL_API, params={"id": first_id})).status_code == 404
        assert (await http.post(APPROVAL_API, json=submission)).status_code == 404

        response = await http.get(APPROVAL_API, params={"id": second_id})
        assert response.status_code == 200, response.text
        details = response.json()
        assert details["result_id"] == result_id
        assert details["forms"][0]["message"] == SECOND_FORM_MESSAGE

        final_content = {"choice": "DENY"}
        response = await http.post(
            APPROVAL_API, json={**submission, "id": second_id, "content": {FORM_KEY: final_content}}
        )
        assert response.status_code == 200, response.text
        result = await collect_result(http, token, result_id)

    assert result["content"][0]["text"] == "Backend received accept"
    assert [version for version, _ in calls] == [LATEST_MODERN_VERSION] * 3
    first, second, third = (params for _, params in calls)
    assert [params["arguments"] for params in (first, second, third)] == [MULTI_ROUND_ARGUMENTS] * 3
    assert "requestState" not in first
    assert second["requestState"] == REQUEST_STATE
    assert second["inputResponses"] == {FORM_KEY: {"action": "accept", "content": ACCEPTED_CONTENT}}
    assert third["requestState"] == SECOND_REQUEST_STATE
    assert third["inputResponses"] == {FORM_KEY: {"action": "accept", "content": final_content}}


async def test_removing_backend_access_cancels_pending_form(form_stack):
    base, _, token, calls = form_stack
    async with httpx.AsyncClient(base_url=base) as http:
        await login_browser(http)
        key, result_id = approval_notice(await call_tool(http, token))
        info = await call_tool(http, token, tool="gateway_manage_backends", arguments={})
        grant = parse_qs(urlparse(info["content"][0]["text"]).query)["grant"][0]
        for selected in ([], ["modern"]):
            response = await http.post(
                "/auth/api/client",
                json={
                    "grant": grant,
                    "selected_backends": selected,
                },
            )
            assert response.is_success
        assert (await http.get(APPROVAL_API, params={"id": key})).status_code == 404
        assert (await collect_result(http, token, result_id))["isError"]
        assert len(calls) == 1


async def test_legacy_caller_without_forms_uses_browser(form_stack):
    from fastmcp import Client
    from fastmcp.client.transports import StreamableHttpTransport

    base, _, token, calls = form_stack
    transport = StreamableHttpTransport(f"{base}/mcp", headers={"Authorization": f"Bearer {token}"})
    async with Client(transport, mode="legacy") as client:
        pending = await client.call_tool(TOOL_NAME, ARGUMENTS, raise_on_error=False)
        key, result_id = approval_notice(
            {"content": [item.model_dump() for item in pending.content]}
        )
    async with httpx.AsyncClient(base_url=base) as http:
        await login_browser(http)
        assert (await http.post(APPROVAL_API, json={"id": key, "action": "decline"})).is_success
        result = await collect_result(http, token, result_id)
        assert result["content"][0]["text"] == "Backend received decline"
    assert_backend_relay(calls, {"action": "decline"})


async def test_timeout_drops_browser_request_without_approval(form_stack, monkeypatch):
    import asyncio

    from mcp_gateway import approvals

    base, _, token, calls = form_stack
    async with httpx.AsyncClient(base_url=base) as http:
        await login_browser(http)
        monkeypatch.setattr(approvals, "TTL", 0.1)
        key, result_id = approval_notice(await call_tool(http, token))
        await asyncio.sleep(0.25)
        assert (
            await http.post(
                APPROVAL_API,
                json={"id": key, "action": "accept", "content": {FORM_KEY: ACCEPTED_CONTENT}},
            )
        ).status_code == 404
        assert (await collect_result(http, token, result_id))["isError"]
        assert len(calls) == 1
