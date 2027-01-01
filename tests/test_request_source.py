"""Exercise real Uvicorn access records with the gateway CLI's proxy stack."""

import asyncio
import logging

import httpx
import pytest
from starlette.requests import Request
from starlette.responses import PlainTextResponse

from mcp_gateway.log_redaction import log_source
from mcp_gateway.request_source import RequestSourceMiddleware


@pytest.mark.parametrize("trusted", [True, False])
async def test_forwarded_addresses_in_access_log(run_server, caplog, monkeypatch, trusted):
    async def echo(scope, receive, send):
        if scope["type"] == "lifespan":
            return
        request = Request(scope)
        await asyncio.sleep(0.01)
        await PlainTextResponse(log_source(request.client.host))(scope, receive, send)

    proxy = RequestSourceMiddleware(echo, "127.0.0.1" if trusted else "192.0.2.99")
    server = run_server(proxy, proxy_headers=False)
    monkeypatch.setattr(logging.getLogger("uvicorn.access"), "handlers", [caplog.handler])
    caplog.set_level(logging.INFO, logger="uvicorn.access")
    async with httpx.AsyncClient(base_url=server.base_url) as client:
        forwarded, plain, malformed, cf, country = await asyncio.gather(
            client.get(
                "/via?code=secret",
                headers=[
                    ("X-Forwarded-For", "192.0.2.10:123, [2001:db8::1]:443"),
                    ("X-Forwarded-For", "198.51.100.9"),
                    ("CF-Connecting-IP", "192.0.2.10"),
                    ("CF-Connecting-IPv6", "2001:db8::10"),
                    ("CF-Pseudo-IPv4", "240.0.0.10"),
                    ("True-Client-IP", "192.0.2.10"),
                    ("CF-IPCountry", "fr"),
                    ("CF-IPContinent", "EU"),
                    ("CF-Region-Code", "IDF"),
                    ("CF-Region", "%C3%8Ele-de-France"),
                    ("CF-IPCity", "Le%20V%C3%A9sinet"),
                    ("Authorization", "Bearer secret"),
                ],
            ),
            client.get("/direct"),
            client.get(
                "/invalid",
                headers={
                    "X-Forwarded-For": "bad-secret",
                    "CF-Connecting-IP": "fe80::1%secret",
                    "True-Client-IP": "not-an-ip",
                    "CF-IPCountry": "FR secret",
                    "CF-IPCity": "Paris%0Asecret",
                    "CF-Region": "name=secret",
                },
            ),
            client.get("/cf", headers={"CF-Connecting-IP": "2001:db8::5"}),
            client.get("/country", headers={"CF-IPCountry": "T1"}),
        )
    effective = "198.51.100.9" if trusted else "127.0.0.1"
    hints = (
        " [peer=127.0.0.1 x-forwarded-for=192.0.2.10,2001:db8::1,198.51.100.9"
        " cf-connecting-ip=192.0.2.10 cf-connecting-ipv6=2001:db8::10"
        " cf-pseudo-ipv4=240.0.0.10 true-client-ip=192.0.2.10"
        ' cf-ipcountry=FR cf-ipcontinent=EU cf-region-code=IDF cf-region="Île-de-France"'
        ' cf-ipcity="Le Vésinet"]'
    )
    assert forwarded.text == effective + hints
    assert plain.text == "127.0.0.1"
    assert malformed.text == ("unknown" if trusted else "127.0.0.1")
    assert cf.text == "127.0.0.1 [peer=127.0.0.1 cf-connecting-ip=2001:db8::5]"
    lines = [r.getMessage() for r in caplog.records if r.name == "uvicorn.access"]
    assert country.text == "127.0.0.1 [peer=127.0.0.1 cf-ipcountry=T1]"
    assert any("cf-ipcountry=T1]" in line and "/country" in line for line in lines)
    assert len(lines) == 5
    assert all("secret" not in line for line in lines)
    assert any(
        line.startswith(effective + ":") and hints + ' - "GET /via HTTP/' in line for line in lines
    )
    assert all("[" not in line for line in lines if "/direct" in line or "/invalid" in line)
    assert any("cf-connecting-ip=2001:db8::5]" in line and "/cf" in line for line in lines)
