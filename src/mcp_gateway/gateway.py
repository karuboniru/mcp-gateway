"""The aggregating FastMCP server.

Each enabled backend is mounted as a live proxy under its configured name, so
its tools/resources/prompts and Skills appear namespaced (e.g. tool ``create_issue``
of backend ``github`` becomes ``github_create_issue``). Requests are forwarded to
the backend in real time with the gateway's own upstream credentials; a
backend that is down or not yet connected only removes its own tools from the
listing instead of breaking the whole gateway.
"""

from __future__ import annotations

import asyncio
import base64
import dataclasses
import functools
import logging
import time

from fastmcp import Client, FastMCP
from fastmcp.client.transports.base import TransportOptions
from fastmcp.exceptions import AuthorizationError
from fastmcp.server import create_proxy
from fastmcp.server.dependencies import fastmcp_request_ctx, get_access_token, get_http_request
from fastmcp.server.middleware import Middleware
from fastmcp.server.providers import Provider
from fastmcp.skills.extension import SkillsExtension
from fastmcp.tools.base import ToolResult
from mcp.types import DiscoverResult, Icon, ToolAnnotations

from mcp_gateway.approvals import Approvals
from mcp_gateway.config import GatewayConfig
from mcp_gateway.diagnostics import strip_query
from mcp_gateway.oauth_server import GatewayOAuthProvider
from mcp_gateway.tool_changes import ToolChanges
from mcp_gateway.upstream import BackendManager, NoForwardStreamableHttpTransport
from mcp_gateway.web import STATIC_DIR

logger = logging.getLogger(__name__)

# Single source of truth for the gateway's mark: ui/public/favicon.svg,
# copied verbatim into the built UI's static root by `npm run build` (see
# ui/index.html, which points its own <link rel="icon"> at the same file).
# Read it from there at runtime and re-encode as a data URI so MCP clients
# (e.g. connector pickers) get the identical icon via the initialize
# response's serverInfo.icons -- no second copy of the SVG to keep in sync.
_FAVICON_PATH = STATIC_DIR / "favicon.svg"


@functools.lru_cache(maxsize=1)
def _server_icons() -> list[Icon]:
    try:
        svg = _FAVICON_PATH.read_bytes()
    except OSError:
        # UI not built yet (e.g. local dev, tests) -- omit the icon rather
        # than failing gateway startup; see web.py's handling of the same
        # missing-build case for /ui/.
        logger.debug("Favicon not found at %s; MCP server will advertise no icon", _FAVICON_PATH)
        return []
    data_uri = "data:image/svg+xml;base64," + base64.b64encode(svg).decode("ascii")
    return [Icon(src=data_uri, mime_type="image/svg+xml")]


def _require_no_header_forwarding(name: str, client: Client) -> None:
    """Refuse to start unless `client` can't pass the caller's token upstream.

    FastMCP proxies forward the inbound request's headers (Authorization
    included) to the backend by default. That is token passthrough, which the
    MCP authorization spec explicitly forbids, and the single most important
    invariant in the gateway. ``NoForwardStreamableHttpTransport`` turns it
    off by overriding ``TransportOptions.forward_incoming_headers``; fail
    startup loudly if a backend client bypasses that transport, or if a future
    fastmcp release renames or removes the option -- either would re-enable
    passthrough (or break every backend call) with no error at startup.
    """
    transport = getattr(client, "transport", None)
    if not isinstance(transport, NoForwardStreamableHttpTransport):
        raise TypeError(
            f"Backend {name!r}: transport {type(transport).__name__} is not "
            "NoForwardStreamableHttpTransport; cannot guarantee the "
            "no-token-passthrough invariant."
        )
    if "forward_incoming_headers" not in {f.name for f in dataclasses.fields(TransportOptions)}:
        raise RuntimeError(
            "fastmcp's TransportOptions has no 'forward_incoming_headers' field; "
            "cannot guarantee the no-token-passthrough invariant. This likely "
            "means the installed fastmcp version changed its proxy transport API."
        )


def _caller() -> tuple[str, str]:
    token = get_access_token()
    if token is None or not token.subject or not token.client_id:
        raise AuthorizationError("A user and an OAuth client are required.")
    return token.subject, token.client_id


class _GatewayServer(FastMCP):
    """FastMCP and its Skills extension both route through the providers registry.

    Keep the complete registry for mount registration and lifespan management.
    For each MCP request, expose only the selected mount objects. Checking before
    namespace routing also covers overlapping names, hashed tools, and cached
    proxy component metadata.
    """

    approvals: Approvals

    def __init__(self, *, auth: GatewayOAuthProvider, **kwargs):
        self._policy = auth
        self._mounts: dict[Provider, str] = {}
        super().__init__(auth=auth, **kwargs)
        self.tool_changes = ToolChanges(auth.allowed_backends, _caller)
        self.tool_changes.install(self._mcp_server)

    @property
    def providers(self) -> list[Provider]:
        if fastmcp_request_ctx.get() is None:
            return self._registered_providers
        allowed = self.selected_backends
        return [
            provider
            for provider in self._registered_providers
            if provider not in self._mounts or self._mounts[provider] in allowed
        ]

    @providers.setter
    def providers(self, providers: list[Provider]) -> None:
        self._registered_providers = providers

    def set_backend(self, name: str, client: Client | None) -> None:
        """Replace one proxy on the event loop without interrupting unrelated sessions."""
        old = next((p for p, key in self._mounts.items() if key == name), None)
        if client is not None:
            _require_no_header_forwarding(name, client)
            proxy = create_proxy(client, name=f"proxy-{name}", mask_error_details=True, skills=True)
            self.mount(proxy, namespace=name)
            self._mounts[self.providers[-1]] = name
        if old is not None:
            self._registered_providers.remove(old)
            del self._mounts[old]

    @property
    def selected_backends(self) -> set[str]:
        # A legacy MCP session can outlive many changes. The incoming HTTP
        # request owns this snapshot, including concurrent provider lookups.
        state = get_http_request().state
        if not hasattr(state, "gateway_selected_backends"):
            state.gateway_selected_backends = self._policy.allowed_backends(*_caller())
        return state.gateway_selected_backends


class BackendInstructionsMiddleware(Middleware):
    """Append the selected backends' server instructions.

    fastmcp forwards a proxied backend's instructions only when the proxy is
    the root server (``ProxyMetadataMiddleware``). Mounted under the gateway,
    that middleware never runs, and the gateway sets its own instructions
    anyway, so without this the guidance a backend ships for its model would
    be silently dropped. Each backend's text goes in its own section, headed by
    the namespace its tools were mounted under, since the text refers to the
    backend's un-prefixed tool names.

    Works for both protocol eras: ``initialize`` (handshake) and
    ``server/discover`` (sessionless ``2026-07-28``). Discover can arrive on
    every client connection, so results are cached for ``ttl`` seconds, and
    backends that couldn't be read (down, OAuth not connected yet, slow) are
    retried after only ``failure_ttl``. A backend never delays or fails the
    gateway's own handshake by more than ``timeout`` seconds.
    """

    def __init__(
        self,
        clients: dict[str, Client],
        server: _GatewayServer,
        *,
        ttl: float = 300.0,
        failure_ttl: float = 30.0,
        timeout: float = 5.0,
    ) -> None:
        self._clients = clients
        self._server = server
        self._ttl = ttl
        self._failure_ttl = failure_ttl
        self._timeout = timeout
        # client -> (instructions or None, monotonic expiry)
        self._cache: dict[Client, tuple[str | None, float]] = {}
        self._lock = asyncio.Lock()

    async def _read(self, name: str, client: Client) -> tuple[str | None, bool]:
        """Return ``(instructions, ok)`` read from a fresh session to the backend."""

        async def read() -> str | None:
            # A separate client instance: never touch the proxy's own sessions.
            fresh = client.new()
            async with fresh:
                return fresh.instructions

        try:
            return await asyncio.wait_for(read(), timeout=self._timeout), True
        except Exception as exc:  # noqa: BLE001 - one backend must not break initialize
            logger.debug(
                "Backend %s: could not read server instructions: %s: %s",
                name,
                type(exc).__name__,
                exc,
            )
            return None, False

    async def _backend_instructions(self) -> dict[str, str]:
        allowed = self._server.selected_backends
        async with self._lock:
            # A name can be retargeted while a discovery request is in flight.
            # Key cached instructions by the actual client, never just its name.
            clients = {n: c for n, c in self._clients.items() if n in allowed}
            now = time.monotonic()
            live = set(self._clients.values())
            self._cache = {c: v for c, v in self._cache.items() if c in live and v[1] > now}
            stale = [(n, c) for n, c in clients.items() if c not in self._cache]
            results = await asyncio.gather(*(self._read(n, c) for n, c in stale))
            for (_, client), (text, ok) in zip(stale, results, strict=True):
                ttl = self._ttl if ok else self._failure_ttl
                self._cache[client] = (text, time.monotonic() + ttl)
            return {
                name: text.strip()
                for name, client in clients.items()
                if (text := self._cache[client][0]) and text.strip()
            }

    async def _merged(self, base: str | None) -> str | None:
        sections = [
            f"## Backend `{name}` (its tools are exposed with the prefix `{name}_`)\n\n{text}"
            for name, text in (await self._backend_instructions()).items()
        ]
        if not sections:
            return base
        return "\n\n".join([base, *sections] if base else sections)

    async def on_initialize(self, context, call_next):
        result = await call_next(context)
        if result is None:
            return None
        request = fastmcp_request_ctx.get()
        if request is not None:
            # SDK 2.x creates a ServerSession per request. Only its underlying
            # Connection owns the standalone stream after initialize returns.
            self._server.tool_changes.register(request.session._connection)
        return result.model_copy(update={"instructions": await self._merged(result.instructions)})

    async def on_discover(self, context, call_next):
        result = await call_next(context)
        if not isinstance(result, DiscoverResult):
            return result
        return result.model_copy(update={"instructions": await self._merged(result.instructions)})


def build_gateway(
    config: GatewayConfig,
    provider: GatewayOAuthProvider,
    manager: BackendManager,
    clients: dict[str, Client],
) -> _GatewayServer:
    mcp = _GatewayServer(
        name="MCP Gateway",
        instructions=(
            "Aggregating gateway in front of multiple backend MCP servers. "
            "Tools are namespaced by backend name (e.g. github_create_issue). "
            "Use gateway_status to inspect the backends shared with this client. "
            "Use gateway_manage_backends to get a link for changing that selection. "
            "If a tool returns a browser approval link, show it to the user and wait. "
            "Use gateway_approval_result to collect the outcome without repeating the action."
        ),
        icons=_server_icons(),
        auth=provider,
        # Don't leak backend URLs, HTTP error bodies or internal exception
        # types to MCP clients; diagnose failures from the server logs
        # instead (run with --log-level debug for detail).
        mask_error_details=True,
    )

    # Status icon: simple circle with dot indicator
    _status_icon_svg = (
        '<svg viewBox="0 0 24 24" xmlns="http://www.w3.org/2000/svg">'
        '<circle cx="12" cy="12" r="11" stroke="currentColor" stroke-width="2" fill="none"/>'
        '<circle cx="12" cy="12" r="5" fill="currentColor"/>'
        '</svg>'
    )
    _status_icon_data_uri = (
        "data:image/svg+xml;base64," +
        base64.b64encode(_status_icon_svg.encode("utf-8")).decode("ascii")
    )

    @mcp.tool(
        name="gateway_status",
        annotations=ToolAnnotations(
            title="Gateway Status",
            read_only_hint=True,
            open_world_hint=False
        ),
        icons=[Icon(src=_status_icon_data_uri, mime_type="image/svg+xml")]
    )
    def gateway_status() -> list[dict]:
        """List this client's selected backends and their connection state."""
        logger.debug("gateway_status tool invoked")
        allowed = mcp.selected_backends
        return [status for status in manager.backend_status() if status["name"] in allowed]

    @mcp.tool(
        name="gateway_manage_backends",
        annotations=ToolAnnotations(
            title="Manage Backend Access", read_only_hint=True, open_world_hint=False
        ),
    )
    def gateway_manage_backends() -> str:
        """Get the URL where the signed-in user can change which backends this client can use."""
        return provider.management_url(*_caller())

    mcp.approvals = Approvals(provider, clients, _caller)
    mcp.add_middleware(mcp.approvals)

    @mcp.tool(
        name="gateway_approval_result",
        output_schema=None,
        annotations=ToolAnnotations(read_only_hint=True, open_world_hint=False),
    )
    async def gateway_approval_result(approval_id: str) -> ToolResult:
        """Retrieve an earlier browser approval's result or next link without repeating the action."""
        return await mcp.approvals.collect(approval_id)

    # Register before startup even when the first backend will be added via the UI.
    mcp.add_extension(SkillsExtension())
    for name, client in clients.items():
        mcp.set_backend(name, client)
        logger.info("Mounted backend %s (%s)", name, strip_query(config.backends[name].url))
    mcp.add_middleware(BackendInstructionsMiddleware(clients, mcp))
    return mcp
