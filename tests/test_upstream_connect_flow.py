"""_drive_interactive_reauth (see mcp_gateway.upstream) forces the MCP SDK's
interactive OAuth authorization-code flow to run, instead of waiting for a
real 401 from the upstream server.

That's necessary because start_connect used to just ping the backend and
wait for the SDK's redirect_handler to fire off the back of a 401 response.
Two things can each independently make that ping succeed without ever
hitting a 401 -- leaving the interactive flow's authorize_url unresolved
until the whole connect attempt times out:

- a still-valid (or proactively-refreshed) stored access token
- a backend that, like GitHub's Copilot MCP server, answers basic protocol
  methods (initialize/ping) unauthenticated and only enforces auth on tool
  calls

``_drive_interactive_reauth`` wraps the provider in ``_ForcedChallengeAuth``,
a thin ``httpx2.Auth`` that relays request/response pairs between the
provider's own generator and a real ``httpx2.AsyncClient``, substituting a
synthetic 401 for the probe's response unless the backend really did
challenge. httpx2 itself then owns generator lifecycle, redirects, timeouts
and response reads -- exactly the things a hand-rolled driver would have to
get right on its own.

The first two tests simulate the second case above: every real request the
mock backend sees succeeds (never a 401), so the fix under test must be the
one forcing the interactive path itself, not merely clearing the stored
token. The rest pin httpx2's own behavior through the wrapper: closing the
generator on error/cancellation releases the lock ``async_auth_flow`` holds
for its whole body, redirects are followed through discovery/registration/
token endpoints, and the generator's very last step -- replaying the
original probe with the freshly-issued token -- is never sent for real.
"""

from __future__ import annotations

import asyncio
import time
from contextlib import nullcontext
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import httpx2
import pytest
from mcp.shared.auth import (
    AuthorizationCodeResult,
    OAuthClientInformationFull,
    OAuthClientMetadata,
    OAuthToken,
)
from pydantic import AnyUrl

from mcp_gateway import upstream
from mcp_gateway.storage import Storage
from mcp_gateway.upstream import (
    DbTokenStorage,
    JsonTokenOAuthClientProvider,
    _drive_interactive_reauth,
)

SERVER_URL = "https://mcp.example.test/mcp/"
REDIRECT_URI = "http://localhost/oauth/callback"


def make_provider(storage: Storage, redirect_handler, callback_handler) -> JsonTokenOAuthClientProvider:
    return JsonTokenOAuthClientProvider(
        server_url=SERVER_URL,
        client_metadata=OAuthClientMetadata(
            redirect_uris=[AnyUrl(REDIRECT_URI)],
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            token_endpoint_auth_method="none",
        ),
        storage=DbTokenStorage(storage, "test-backend"),
        redirect_handler=redirect_handler,
        callback_handler=callback_handler,
    )


@pytest.fixture
def storage(tmp_path):
    s = Storage(tmp_path / "t.db", "test-passphrase")
    yield s
    s.close()


def make_mock_backend_handler(mcp_path_calls: list[str] | None = None):
    """A backend that never 401s anything -- discovery/registration/token
    endpoints behave normally, but nothing here ever challenges auth.

    ``mcp_path_calls`` (if given) records every request to ``/mcp/`` --
    that's the initial probe, sent for real before being judged non-401 and
    overridden. ``_drive_interactive_reauth`` must not hit it a second time
    to replay the generator's final step.
    """

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/.well-known/"):
            return httpx2.Response(404)
        if request.url.path == "/register":
            info = OAuthClientInformationFull(
                client_id="dcr-client-id",
                redirect_uris=[AnyUrl(REDIRECT_URI)],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            )
            return httpx2.Response(201, json=info.model_dump(mode="json"))
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": "at-from-interactive-flow",
                    "refresh_token": "rt-from-interactive-flow",
                    "expires_in": 3600,
                    "token_type": "bearer",
                },
            )
        if request.url.path == "/mcp/":
            if mcp_path_calls is not None:
                mcp_path_calls.append(request.method)
            return httpx2.Response(200)
        raise AssertionError(f"unexpected request in test: {request.method} {request.url}")

    return handler


_mock_backend_handler = make_mock_backend_handler()


async def test_drive_interactive_reauth_completes_without_a_real_401(storage, monkeypatch):
    captured: dict[str, str] = {}

    async def redirect_handler(authorization_url: str) -> None:
        captured["url"] = authorization_url
        captured["state"] = parse_qs(urlparse(authorization_url).query)["state"][0]

    async def callback_handler() -> AuthorizationCodeResult:
        return AuthorizationCodeResult(code="auth-code-123", state=captured["state"])

    provider = make_provider(storage, redirect_handler, callback_handler)

    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(_mock_backend_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    await _drive_interactive_reauth(provider)

    # The redirect handler was actually invoked -- the interactive path ran
    # end to end despite nothing ever 401ing.
    assert "url" in captured
    assert captured["url"].startswith("https://mcp.example.test/authorize")

    assert provider.context.current_tokens is not None
    assert provider.context.current_tokens.access_token == "at-from-interactive-flow"

    stored = await provider.context.storage.get_tokens()
    assert stored is not None
    assert stored.access_token == "at-from-interactive-flow"


async def test_drive_interactive_reauth_does_not_short_circuit_on_a_valid_stored_token(
    storage, monkeypatch
):
    """A stored, still-valid token must not short-circuit the interactive
    flow -- start_connect's whole point is to let the admin re-authorize
    on demand (e.g. after revoking access upstream)."""
    token_storage = DbTokenStorage(storage, "test-backend")
    await token_storage.set_tokens(
        OAuthToken.model_validate(
            {"access_token": "stale-but-unexpired", "token_type": "bearer", "expires_in": 3600}
        )
    )

    redirected = {"called": False}
    captured_url: dict[str, str] = {}

    async def redirect_handler(authorization_url: str) -> None:
        redirected["called"] = True
        captured_url["url"] = authorization_url

    async def callback_handler() -> AuthorizationCodeResult:
        state = parse_qs(urlparse(captured_url["url"]).query)["state"][0]
        return AuthorizationCodeResult(code="auth-code-456", state=state)

    provider = make_provider(storage, redirect_handler, callback_handler)

    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(_mock_backend_handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    await _drive_interactive_reauth(provider)

    assert redirected["called"] is True
    assert provider.context.current_tokens.access_token == "at-from-interactive-flow"


async def test_drive_interactive_reauth_does_not_replay_the_probe(storage, monkeypatch):
    """Once the token exchange has completed, the generator's one remaining
    step -- re-yielding the original probe with the new Authorization header
    -- must not be sent for real a second time."""
    captured: dict[str, str] = {}

    async def redirect_handler(authorization_url: str) -> None:
        captured["url"] = authorization_url

    async def callback_handler() -> AuthorizationCodeResult:
        state = parse_qs(urlparse(captured["url"]).query)["state"][0]
        return AuthorizationCodeResult(code="auth-code-789", state=state)

    provider = make_provider(storage, redirect_handler, callback_handler)

    mcp_path_calls: list[str] = []
    handler = make_mock_backend_handler(mcp_path_calls)
    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    await _drive_interactive_reauth(provider)

    # Exactly one hit: the real, initial probe attempt (judged non-401 and
    # overridden with a synthetic 401). The final replay is skipped.
    assert mcp_path_calls == ["GET"]


async def test_drive_interactive_reauth_releases_lock_on_failure(storage, monkeypatch):
    """A network failure partway through must not leave the provider's
    context lock held -- async_auth_flow holds it for its entire body, and a
    hand-rolled driver that doesn't close the generator on the way out wedges
    every later connect attempt and every proactive token refresh."""

    def boom(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("network down", request=request)

    provider = make_provider(storage, redirect_handler=None, callback_handler=None)

    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(boom)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    with pytest.raises(httpx2.ConnectError):
        await _drive_interactive_reauth(provider)

    assert not provider.context.lock.locked()


async def test_drive_interactive_reauth_releases_lock_on_cancellation(storage, monkeypatch):
    """Cancelling the driving task (start_connect does this for a stale or
    timed-out flow) must also release the lock, not just a raised
    exception."""
    started = asyncio.Event()

    async def slow_get(*args, **kwargs):
        started.set()
        await asyncio.sleep(10)
        raise AssertionError("should have been cancelled first")

    provider = make_provider(storage, redirect_handler=None, callback_handler=None)

    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        client = real_async_client(*args, **kwargs)
        monkeypatch.setattr(client, "send", slow_get)
        return client

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    task = asyncio.ensure_future(_drive_interactive_reauth(provider))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert not provider.context.lock.locked()


async def test_drive_interactive_reauth_follows_redirects(storage, monkeypatch):
    """discovery/registration/token requests must follow redirects, matching
    the SDK's own client (create_mcp_http_client always sets
    follow_redirects=True) -- otherwise a 30x anywhere in that chain breaks
    the flow.

    DCR's registration request is the one under test here: it 307s once
    before the real registration endpoint answers.
    """
    captured: dict[str, str] = {}

    async def redirect_handler(authorization_url: str) -> None:
        captured["url"] = authorization_url

    async def callback_handler() -> AuthorizationCodeResult:
        state = parse_qs(urlparse(captured["url"]).query)["state"][0]
        return AuthorizationCodeResult(code="auth-code-redirected", state=state)

    provider = make_provider(storage, redirect_handler, callback_handler)

    def handler(request: httpx2.Request) -> httpx2.Response:
        if request.url.path.startswith("/.well-known/"):
            return httpx2.Response(404)
        if request.url.path == "/register":
            return httpx2.Response(307, headers={"location": "/register-final"})
        if request.url.path == "/register-final":
            info = OAuthClientInformationFull(
                client_id="dcr-client-id",
                redirect_uris=[AnyUrl(REDIRECT_URI)],
                grant_types=["authorization_code", "refresh_token"],
                response_types=["code"],
                token_endpoint_auth_method="none",
            )
            return httpx2.Response(201, json=info.model_dump(mode="json"))
        if request.url.path == "/token":
            return httpx2.Response(
                200,
                json={
                    "access_token": "at-after-redirect",
                    "expires_in": 3600,
                    "token_type": "bearer",
                },
            )
        if request.url.path == "/mcp/":
            return httpx2.Response(200)
        raise AssertionError(f"unexpected request in test: {request.method} {request.url}")

    real_async_client = httpx2.AsyncClient

    def fake_async_client(*args, **kwargs):
        kwargs["transport"] = httpx2.MockTransport(handler)
        return real_async_client(*args, **kwargs)

    monkeypatch.setattr(upstream.httpx2, "AsyncClient", fake_async_client)

    await _drive_interactive_reauth(provider)

    assert provider.context.current_tokens.access_token == "at-after-redirect"


@pytest.mark.parametrize(
    ("metadata_issuer", "callback_issuer", "error"),
    [
        ("https://accounts.google.com", "https://accounts.google.com", None),
        ("https://accounts.google.com/tenant", None, "metadata issuer mismatch"),
        ("https://accounts.google.com", "https://accounts.google.com/", "response iss mismatch"),
        ("https://accounts.google.com", None, "missing iss"),
    ],
)
async def test_google_calendar_discovery(
    storage, monkeypatch, metadata_issuer, callback_issuer, error
):
    """Calendar's PRM adds a slash that Google's own issuer and callback omit."""
    from mcp.client.auth import OAuthFlowError

    server = "https://calendarmcp.googleapis.com/mcp/v1"
    issuer = "https://accounts.google.com"
    token_url = "https://oauth2.googleapis.com/token"
    scope = "https://www.googleapis.com/auth/calendar.readonly"
    state = None
    exchanges = []

    async def redirect(url):
        nonlocal state
        assert url.startswith(issuer + "/o/oauth2/v2/auth?")
        params = parse_qs(urlparse(url).query)
        assert params["client_id"] == ["calendar-client"]
        assert params["scope"] == [scope]
        state = params["state"][0]

    async def callback():
        return AuthorizationCodeResult(code="test-code", state=state, iss=callback_issuer)

    def handler(request):
        url = str(request.url)
        if url == server:
            if request.headers.get("authorization") == "Bearer refreshed":
                return httpx2.Response(200)
            return httpx2.Response(401)
        if url == "https://calendarmcp.googleapis.com/.well-known/oauth-protected-resource/mcp/v1":
            return httpx2.Response(200, json={
                "resource": server, "authorization_servers": [issuer + "/"],
                "scopes_supported": ["https://www.googleapis.com/auth/calendar", scope],
            })
        if url == issuer + "/.well-known/oauth-authorization-server":
            return httpx2.Response(404)
        if url == issuer + "/.well-known/openid-configuration":
            return httpx2.Response(200, json={
                "issuer": metadata_issuer,
                "authorization_endpoint": issuer + "/o/oauth2/v2/auth",
                "token_endpoint": token_url,
                "response_types_supported": ["code"],
                "code_challenge_methods_supported": ["S256"],
                "authorization_response_iss_parameter_supported": True,
            })
        assert url == token_url
        exchanges.append(url)
        fields = parse_qs(request.content.decode())
        if fields["grant_type"] == ["refresh_token"]:
            assert fields["refresh_token"] == ["mock-refresh"]
            return httpx2.Response(200, json={
                "access_token": "refreshed", "token_type": "Bearer", "expires_in": 3600,
            })
        assert fields["grant_type"] == ["authorization_code"]
        return httpx2.Response(200, json={
            "access_token": "mock-token", "refresh_token": "mock-refresh",
            "token_type": "Bearer", "expires_in": 3600,
        })

    from tests.conftest import gateway_config

    config = gateway_config(8000, {"calendar": {
        "url": server,
        "auth": {"type": "oauth", "client_id": "calendar-client",
                 "client_secret": "mock-secret", "scopes": [scope]},
    }})

    def new_provider():
        manager = upstream.BackendManager(config, storage)
        provider = manager._build_oauth_provider("calendar", config.backends["calendar"])
        provider.context.redirect_handler = redirect
        provider.context.callback_handler = callback
        return provider

    real_client = httpx2.AsyncClient
    monkeypatch.setattr(
        upstream.httpx2, "AsyncClient",
        lambda **kw: real_client(transport=httpx2.MockTransport(handler), **kw),
    )
    if error:
        provider = new_provider()
        with pytest.raises(OAuthFlowError, match=error):
            await _drive_interactive_reauth(provider)
        assert not exchanges
        return

    manager = upstream.BackendManager(config, storage)
    monkeypatch.setattr(upstream, "probe_backend", AsyncMock())
    url = await manager.start_connect("calendar", nullcontext())
    await redirect(url)
    params = parse_qs(urlparse(url).query)
    assert params["access_type"] == ["offline"]
    assert params["prompt"] == ["consent"]
    assert params["code_challenge_method"] == ["S256"]
    assert manager.deliver_callback("test-code", state, callback_issuer) == "calendar"
    assert await manager.wait_connect_result("calendar") is None
    assert exchanges == [token_url]
    assert storage.get_upstream("calendar", "auth_metadata")["auth_server_url"] == issuer
    provider = manager._build_oauth_provider("calendar", config.backends["calendar"])
    assert provider._select_authorization_server(["https://other.example/"]) == "https://other.example/"
    assert provider._select_authorization_server([issuer + "/tenant/"]) == issuer + "/tenant/"
    stored = storage.get_upstream("calendar", "tokens")
    stored["expires_at"] = time.time() - 60
    storage.save_upstream("calendar", "tokens", stored)
    restarted = new_provider()
    await restarted._initialize()
    assert restarted.context.auth_server_url == issuer
    async with httpx2.AsyncClient(auth=restarted) as client:
        assert (await client.get(server)).status_code == 200
    assert exchanges == [token_url, token_url]
    renewed = storage.get_upstream("calendar", "tokens")
    assert renewed["refresh_token"] == "mock-refresh"
    assert renewed["expires_at"] > time.time()
    status = manager.backend_status()[0]
    assert status["expires_at"] == renewed["expires_at"]
    assert status["has_refresh_token"] is True
    assert "refresh_token" not in status and "access_token" not in status


async def test_replace_during_discovery_releases_waiter_and_rolls_back_on_failure(
    storage, monkeypatch
):
    from tests.conftest import gateway_config

    config = gateway_config(8000, {"up": {"url": SERVER_URL, "auth": {"type": "oauth"}}})
    manager = upstream.BackendManager(config, storage)
    client = manager.build_client("up", config.backends["up"])
    started = asyncio.Event()
    stopped = asyncio.Event()

    async def discover(provider):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    monkeypatch.setattr(upstream, "_drive_interactive_reauth", discover)
    waiting = asyncio.create_task(manager.start_connect("up", client))
    await asyncio.wait_for(started.wait(), 2)
    provider = manager._oauth_providers["up"]
    with pytest.raises(OSError), manager.replacing_provider("up"):
        manager.build_client("up", config.backends["up"])
        raise OSError("Failed to save")
    assert manager._oauth_providers["up"] is provider
    assert not waiting.done()

    with manager.replacing_provider("up"):
        manager.build_client("up", config.backends["up"])
    with pytest.raises(upstream.ConnectSuperseded):
        await asyncio.wait_for(waiting, 2)
    await asyncio.wait_for(stopped.wait(), 2)
    assert not manager._flows_by_backend


async def test_cancel_during_token_exchange_does_not_detach_replacement(storage, monkeypatch):
    from tests.conftest import gateway_config

    config = gateway_config(8000, {"up": {"url": SERVER_URL, "auth": {"type": "oauth"}}})
    manager = upstream.BackendManager(config, storage)
    client = manager.build_client("up", config.backends["up"])
    exchanging = asyncio.Event()
    states = iter(["first", "second"])

    async def authorize(provider):
        await provider.context.redirect_handler(f"https://idp.example/?state={next(states)}")
        await provider.context.callback_handler()
        exchanging.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(upstream, "_drive_interactive_reauth", authorize)
    assert await manager.start_connect("up", client) == "https://idp.example/?state=first"
    assert manager.deliver_callback("code", "first") == "up"
    waiter = asyncio.create_task(manager.wait_connect_result("up"))
    await asyncio.wait_for(exchanging.wait(), 2)
    manager.cancel_connect("up")
    try:
        assert "state=second" in await manager.start_connect("up", client)
        assert "cancelled" in await asyncio.wait_for(waiter, 2)
        assert manager.deliver_callback("stale", "first") is None
        assert manager.deliver_callback("new", "second") == "up"
    finally:
        manager.cancel_connect("up")
