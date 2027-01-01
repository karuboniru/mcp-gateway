"""Browser-managed backends and their effect on active MCP clients."""

from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from fastmcp import Client, FastMCP
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, obtain_tokens, register_client

BACKENDS = "/auth/api/backends"
URL = "https://upstream.example.com/mcp"


async def login(http):
    response = await http.post("/auth/api/login", json={"username": "admin", "password": "pw"})
    assert response.status_code == 200, response.text


def assert_ok(response):
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True}


async def backend_list(http):
    response = await http.get(BACKENDS)
    assert response.status_code == 200, response.text
    return {entry["name"]: entry for entry in response.json()}


async def test_backend_crud_requires_login_and_rejects_invalid_changes(run_server):
    port = free_port()
    app = create_app(gateway_config(port, {"pinned": {"url": URL, "enabled": False}}))
    base = run_server(app, port).base_url
    body = {"name": "pinned", "url": URL, "enabled": True, "auth": {"type": "none"}}
    mutations = [
        ("POST", BACKENDS, body),
        ("PUT", f"{BACKENDS}/pinned", body),
        ("PATCH", f"{BACKENDS}/pinned", {"enabled": True}),
        ("DELETE", f"{BACKENDS}/pinned", None),
    ]
    async with httpx.AsyncClient(base_url=base) as http:
        assert (await http.get(BACKENDS)).status_code == 401
        for method, path, payload in mutations:
            assert (await http.request(method, path, json=payload)).status_code == 401
        await login(http)
        for method, path, payload in mutations:
            assert (await http.request(method, path, json=payload)).status_code == 409

        valid = {**body, "name": "managed"}
        denied = await http.post(BACKENDS, json=valid, headers={"Origin": "https://other.example"})
        assert denied.status_code == 403
        for invalid in (
            {**valid, "name": "bad name!"},
            {**valid, "url": "file:///tmp/mcp"},
            {**valid, "auth": {"type": "unknown"}},
            {**valid, "auth": {"type": "bearer"}},
            {**valid, "auth": {"type": "headers"}},
        ):
            response = await http.post(BACKENDS, json=invalid)
            assert 400 <= response.status_code < 500, response.text
        entries = await backend_list(http)
        assert set(entries) == {"pinned"}
        assert entries["pinned"]["source"] == "yaml"
        assert entries["pinned"]["enabled"] is False


async def test_backend_credentials_are_hidden_and_persist_across_restart(run_server, tmp_path):
    db_path = tmp_path / "gateway.db"

    def start_gateway():
        port = free_port()
        config = gateway_config(port)
        config.storage.path = str(db_path)
        return run_server(create_app(config), port)

    bearer = {"type": "bearer", "token": "persisted-bearer-secret"}
    headers = {"type": "headers", "headers": {"X-API-Key": "persisted-api-key"}}
    oauth = {"type": "oauth", "client_id": "static-id", "scopes": ["read"], "prefer_dcr": True}
    client_secret = "persisted-client-secret"
    extra_headers = {"X-Extra": "persisted-extra-header"}
    secrets = [
        bearer["token"],
        headers["headers"]["X-API-Key"],
        client_secret,
        *extra_headers.values(),
    ]
    body = {"url": URL, "enabled": False}
    first = start_gateway()
    async with httpx.AsyncClient(base_url=first.base_url) as http:
        await login(http)
        for name, auth in (
            ("bearer", bearer),
            ("headers", headers),
            ("oauth", {**oauth, "client_secret": client_secret}),
        ):
            payload = {**body, "name": name, "auth": auth, "headers": extra_headers}
            assert_ok(await http.post(BACKENDS, json=payload))
    first.stop()
    database_bytes = db_path.read_bytes()
    for secret in secrets:
        assert secret.encode() not in database_bytes

    second = start_gateway()
    async with httpx.AsyncClient(base_url=second.base_url) as http:
        await login(http)
        for name in ("bearer", "headers"):
            payload = {**body, "name": name, "auth": {"type": name}}
            assert_ok(await http.put(f"{BACKENDS}/{name}", json=payload))
        edit = {**body, "name": "oauth", "auth": oauth}
        assert_ok(await http.put(f"{BACKENDS}/oauth", json=edit))

        entries = await backend_list(http)
        assert set(entries) == {"bearer", "headers", "oauth"}
        for entry in entries.values():
            assert entry["source"] == "web"
            assert entry["enabled"] is False
            assert {name.lower() for name in entry["header_names"]} == {"x-extra"}
        assert entries["bearer"]["auth"]["has_token"] is True
        auth_header_names = entries["headers"]["auth"]["header_names"]
        assert {name.lower() for name in auth_header_names} == {"x-api-key"}
        assert entries["oauth"]["auth"] == {
            **oauth,
            "has_token": False,
            "has_client_secret": True,
            "header_names": [],
        }
        assert all(secret not in str(entries) for secret in secrets)

        moved = {**edit, "url": "https://different.example.com/mcp"}
        response = await http.put(f"{BACKENDS}/oauth", json=moved)
        assert 400 <= response.status_code < 500, response.text
        assert (await backend_list(http))["oauth"]["url"] == URL
        cleared = {**moved, "auth": {**oauth, "client_secret": None}, "headers": {}}
        assert_ok(await http.put(f"{BACKENDS}/oauth", json=cleared))
        updated = (await backend_list(http))["oauth"]
        assert updated["url"] == moved["url"]
        assert updated["auth"]["has_client_secret"] is False
        assert updated["header_names"] == []


async def test_live_backend_changes_apply_to_client_access(run_server, gateway):
    first_label = "first upstream"
    second_label = "second upstream"

    def start_upstream(label):
        upstream = FastMCP(label)

        @upstream.tool
        def identify() -> str:
            return label

        return f"{run_server(upstream.http_app(path='/mcp')).base_url}/mcp"

    server, app = gateway
    base = server.base_url
    body = {
        "name": "live",
        "url": start_upstream(first_label),
        "enabled": True,
        "auth": {"type": "none"},
    }
    path = f"{BACKENDS}/live"
    tool = "live_identify"

    async def authorize(http):
        client_id = await register_client(http, base)
        tokens = await obtain_tokens(http, base, client_id)
        return Client(
            StreamableHttpTransport(
                f"{base}/mcp",
                headers={"Authorization": f"Bearer {tokens['access_token']}"},
            )
        )

    async with httpx.AsyncClient(base_url=base, timeout=30) as http:
        existing_client = await authorize(http)
        async with existing_client:
            assert_ok(await http.post(BACKENDS, json=body))
            assert app.state.oauth_provider.allowed_backends("admin", "legacy") == set()
            assert tool not in {item.name for item in await existing_client.list_tools()}

        client = await authorize(http)
        async with client:
            assert tool in {item.name for item in await client.list_tools()}
            assert (await client.call_tool(tool, {})).content[0].text == first_label

            body["url"] = start_upstream(second_label)
            assert_ok(await http.put(path, json=body))
            # A different target must be explicitly approved by the user.
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(tool, {})
            link = (await client.call_tool("gateway_manage_backends", {})).content[0].text
            grant = parse_qs(urlsplit(link).query)["grant"][0]
            assert_ok(
                await http.post(
                    "/auth/api/client", json={"grant": grant, "selected_backends": ["live"]}
                )
            )
            assert (await client.call_tool(tool, {})).content[0].text == second_label

            assert_ok(await http.patch(path, json={"enabled": False}))
            assert tool not in {item.name for item in await client.list_tools()}
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(tool, {})
            assert_ok(await http.patch(path, json={"enabled": True}))
            assert (await client.call_tool(tool, {})).content[0].text == second_label

            assert_ok(await http.delete(path))
            assert "live" not in await backend_list(http)
            assert_ok(await http.post(BACKENDS, json=body))
            assert tool not in {item.name for item in await client.list_tools()}
            with pytest.raises(ToolError, match="Unknown tool"):
                await client.call_tool(tool, {})
            link = (await client.call_tool("gateway_manage_backends", {})).content[0].text
            grant = parse_qs(urlsplit(link).query)["grant"][0]
            selection = await http.get("/auth/api/client", params={"grant": grant})
            assert selection.status_code == 200, selection.text
            assert selection.json()["backends"] == ["live"]
            assert selection.json()["selected_backends"] == []
