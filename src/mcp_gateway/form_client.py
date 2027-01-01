"""Form elicitation on the gateway's upstream MCP connections."""

from __future__ import annotations

from typing import Any

from fastmcp import Context
from fastmcp.server.dependencies import FastMCPRequestContext, fastmcp_request_ctx
from mcp import types
from mcp.client.session import ClientRequestContext
from mcp_types.version import MODERN_PROTOCOL_VERSIONS


def _supports_form(request: FastMCPRequestContext | None) -> bool:
    capabilities = request.session.client_capabilities if request is not None else None
    elicitation = capabilities.elicitation if capabilities is not None else None
    # The original handshake-era elicitation: {} declaration means form support.
    if elicitation is None:
        return False
    return elicitation.form is not None or (
        request.protocol_version not in MODERN_PROTOCOL_VERSIONS and elicitation.url is None
    )


def front_supports_form(ctx: Context | None) -> bool:
    return _supports_form(ctx.request_context if ctx is not None else None)


def _has_form_channel(request: FastMCPRequestContext | None) -> bool:
    return (
        request is not None
        and request.protocol_version not in MODERN_PROTOCOL_VERSIONS
        and request.session.can_send_request
        and request.request_id is not None
        and _supports_form(request)
    )


def can_relay_handshake(ctx: Context | None) -> bool:
    """Whether a form can be sent on this caller's request stream."""
    return _has_form_channel(ctx.request_context if ctx is not None else None)


class FormRelay:
    """A single upstream session may elicit only for the tool it is executing."""

    def __init__(self, backend: str):
        self.backend = backend
        # Capture the front at connection time. The SDK receives callbacks in
        # a separate task, and a caller's tool lookup may open other sessions.
        self.request = fastmcp_request_ctx.get()
        self.call_active = False

    async def call_tool(self, call, *args: Any, **kwargs: Any):
        from mcp_gateway.approvals import browser_call

        if self.request is not fastmcp_request_ctx.get():
            raise RuntimeError("Upstream session belongs to a different gateway request")
        self.call_active = True
        result = None
        try:
            result = await browser_call(self.backend, call, *args, **kwargs)
            return result
        finally:
            # FastMCP drives a modern ask for a handshake caller *after* the
            # session call returns, using this same session's callback.
            self.call_active = isinstance(result, types.InputRequiredResult)

    async def elicit(
        self, context: ClientRequestContext, params: types.ElicitRequestParams
    ) -> types.ElicitResult | types.ErrorData:
        if not isinstance(params, types.ElicitRequestFormParams):
            return types.ErrorData(
                code=types.INVALID_PARAMS, message="Only form elicitation is supported"
            )
        request = self.request
        if not self.call_active or request is None:
            return types.ElicitResult(action="cancel")
        if _has_form_channel(request):
            result = await request.session.elicit_form(
                params.message, params.requested_schema, related_request_id=request.request_id
            )
            return types.ElicitResult(action=result.action, content=result.content)

        from mcp_gateway.approvals import browser_elicit

        return await browser_elicit(params)
