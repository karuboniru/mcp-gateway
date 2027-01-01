"""Browser consent and scoped management of an OAuth client's backend selection."""

from urllib.parse import parse_qs, urlparse

import httpx

from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config, pkce_pair, register_client


async def test_consent_and_client_link(run_server):
    port = free_port()
    config = gateway_config(
        port,
        {
            "mail": {"url": "https://mail.example.com/mcp"},
            "docs": {"url": "https://docs.example.com/mcp"},
            "off": {"url": "https://off.example.com/mcp", "enabled": False},
        },
    )
    app = create_app(config)
    provider = app.state.oauth_provider
    base = run_server(app, port).base_url
    async with httpx.AsyncClient(base_url=base) as http:
        client_id = await register_client(http, base)
        _, challenge = pkce_pair()
        params = {
            "client_id": client_id,
            "response_type": "code",
            "redirect_uri": "http://localhost:1234/callback",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }

        async def begin():
            r = await http.get("/authorize", params=params)
            return parse_qs(urlparse(r.headers["location"]).query)["txn"][0]

        txn = await begin()
        url = f"/auth/api/txn/{txn}"
        assert "backends" not in (await http.get(url)).json()
        login = {"username": "admin", "password": "pw"}
        assert (await http.post("/auth/api/login", json=login)).status_code == 200
        info = (await http.get(url)).json()
        assert set(info["selected_backends"]) == set(info["backends"]) == {"mail", "docs"}
        body = {"txn_id": txn, "approve": True, "selected_backends": ["off"]}
        assert (await http.post("/auth/api/consent", json=body)).status_code == 400
        body["selected_backends"] = ["mail"]
        assert (await http.post("/auth/api/consent", json=body)).status_code == 200
        assert provider.allowed_backends("admin", client_id) == {"mail"}

        link = provider.management_url("admin", client_id)
        assert (await http.get(link)).status_code == 200
        grant = parse_qs(urlparse(link).query)["grant"][0]
        api = "/auth/api/client"
        info = (await http.get(api, params={"grant": grant})).json()
        assert info["client_id"] == client_id
        assert info["selected_backends"] == ["mail"]
        other = provider.management_url("bob", client_id)
        wrong = parse_qs(urlparse(other).query)["grant"][0]
        for invalid in (wrong, grant[5:]):
            r = await http.post(api, json={"grant": invalid, "selected_backends": ["docs"]})
            assert r.status_code == 404
        update = {"grant": grant, "selected_backends": []}
        assert (await http.post(api, json=update)).status_code == 200
        assert provider.allowed_backends("admin", client_id) == set()
        txn = await begin()
        assert (await http.get(f"/auth/api/txn/{txn}")).json()["selected_backends"] == []
        body.update(txn_id=txn, approve=False)
        assert (await http.post("/auth/api/consent", json=body)).status_code == 200
        assert provider.allowed_backends("admin", client_id) == set()
        old = provider._links.encrypt_at_time(b'["admin","ignored"]', current_time=1)
        assert (await http.get(api, params={"grant": old.decode()})).status_code == 404
        await http.post("/auth/api/logout")
        assert (await http.post(api, json=update)).status_code == 401
