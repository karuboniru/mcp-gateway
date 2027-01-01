"""Form approvals. A suspended proxy owns its upstream connection across rounds."""

from __future__ import annotations

import asyncio
import contextvars
import json
import secrets
import time
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal

from fastapi import HTTPException
from fastmcp.server.dependencies import get_access_token
from fastmcp.server.middleware import Middleware
from fastmcp.tools.base import InputRequiredToolResult, ToolResult
from jsonschema import Draft202012Validator
from mcp import types
from mcp_types.version import MODERN_PROTOCOL_VERSIONS
from pydantic import BaseModel, Field, TypeAdapter
from pydantic_core import SchemaError

from mcp_gateway.form_client import can_relay_handshake, front_supports_form

TTL = 600
MAX_PENDING = 64
MAX_ROUNDS = 8
BRIDGE_PREFIX = "gateway:form:"


class Decision(BaseModel):
    id: str
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, dict[str, Any]] = Field(default_factory=dict)


def _validate(schema: dict, values: dict) -> None:
    # Compile only the flat MCP vocabulary. Never resolve references or run
    # arbitrary regular expressions supplied by a remote server.
    props = schema.get("properties", {})
    if (
        schema.get("type") != "object"
        or not isinstance(props, dict)
        or values.keys() - props.keys()
    ):
        raise ValueError
    safe = {}
    for key, spec in props.items():
        kind = spec.get("type")
        if kind not in ("string", "boolean", "integer", "number", "array"):
            raise ValueError
        attributes = {
            k: spec[k]
            for k in (
                "type",
                "enum",
                "minimum",
                "maximum",
                "minLength",
                "maxLength",
                "minItems",
                "maxItems",
            )
            if k in spec
        }
        if "format" in spec:
            if spec["format"] not in ("email", "uri", "date", "date-time"):
                raise ValueError
            attributes["format"] = spec["format"]
        if "pattern" in spec and key in values:
            # Pydantic uses the linear-time Rust regex engine.
            TypeAdapter(Annotated[str, Field(pattern=spec["pattern"])]).validate_python(values[key])
        if "oneOf" in spec:
            attributes["enum"] = [choice["const"] for choice in spec["oneOf"]]
        if kind == "array":
            items = spec["items"]
            choices = items.get("enum")
            if choices is None:
                choices = [choice["const"] for choice in items["anyOf"]]
            attributes["items"] = {"type": "string", "enum": choices}
            attributes["uniqueItems"] = True
        safe[key] = attributes
    restricted = {"type": "object", "properties": safe, "required": schema.get("required", [])}
    if not Draft202012Validator(
        restricted, format_checker=Draft202012Validator.FORMAT_CHECKER
    ).is_valid(values):
        raise ValueError


@dataclass
class Invocation:
    store: Approvals
    owner: tuple[str, str]
    tool: str
    arguments: dict
    native: bool
    token: str = field(repr=False)
    backend: str = ""
    client: Any = None
    id: str = ""
    link: str = ""
    rounds: int = 0
    expires_at: float = 0
    forms: dict[str, types.ElicitRequestFormParams] = field(default_factory=dict)
    ready: asyncio.Event = field(default_factory=asyncio.Event)
    answer: asyncio.Future | None = None
    task: asyncio.Task | None = None
    timer: asyncio.TimerHandle | None = None

    def current(self) -> bool:
        return (
            (not self.expires_at or self.expires_at > time.time())
            and self.store.provider.storage.get_access_token(self.token) is not None
            and self.client is not None
            and self.store.clients.get(self.backend) is self.client
            and self.backend in self.store.provider.allowed_backends(*self.owner)
        )

    def notice(self) -> ToolResult:
        if self.native:
            return InputRequiredToolResult(
                types.InputRequiredResult(
                    input_requests={
                        k: types.ElicitRequest(params=v) for k, v in self.forms.items()
                    },
                    request_state=BRIDGE_PREFIX + self.link,
                )
            )
        base = self.store.provider.config.server.public_url
        return ToolResult(
            content=(
                "User input required. Show this link to the user. Wait for their decision. "
                "Do not repeat the original tool call. Retrieve the result within 10 minutes "
                f'with gateway_approval_result(approval_id="{self.id}").\n'
                f"{base}/ui/approval?id={self.link}"
            ),
            is_error=True,
        )

    async def ask(self, forms):
        if (
            not self.current()
            or self.rounds >= MAX_ROUNDS
            or not forms
            or (self.answer is not None and not self.answer.done())
        ):
            raise ValueError("Cannot request this approval")
        self.link = secrets.token_urlsafe(32)
        if not self.id:
            if len(self.store.pending) >= MAX_PENDING:
                raise ValueError("Too many pending approvals")
            self.id = self.link
            self.store.pending[self.id] = self
            self.expires_at = time.time() + TTL
            self.timer = asyncio.get_running_loop().call_later(TTL, self.store.drop, self.id)
        self.rounds += 1
        self.forms = forms
        self.answer = asyncio.get_running_loop().create_future()
        self.ready.set()
        responses = await self.answer
        if not self.current():
            raise ValueError("Access changed")
        return responses


_active: contextvars.ContextVar[Invocation | None] = contextvars.ContextVar(
    "gateway_invocation", default=None
)


async def browser_elicit(params: types.ElicitRequestFormParams) -> types.ElicitResult:
    """Answer an inline handshake-era callback without replaying the tool."""
    invocation = _active.get()
    if invocation is None or not isinstance(params, types.ElicitRequestFormParams):
        return types.ElicitResult(action="cancel")
    return (await invocation.ask({"form": params}))["form"]


async def browser_call(backend: str, call, *args, **kwargs):
    invocation = _active.get()
    if invocation is None:
        return await call(*args, **kwargs)
    invocation.backend = backend
    invocation.client = invocation.store.clients.get(backend)
    result = await call(*args, **kwargs)
    if invocation.native:
        return result
    while isinstance(result, types.InputRequiredResult):
        requests = result.input_requests or {}
        if not requests or not all(
            isinstance(req, types.ElicitRequest)
            and isinstance(req.params, types.ElicitRequestFormParams)
            for req in requests.values()
        ):
            raise ValueError("Browser approval only supports form requests")
        kwargs["input_responses"] = await invocation.ask(
            {key: req.params for key, req in requests.items()}
        )
        kwargs["request_state"] = result.request_state
        kwargs["progress_callback"] = None
        result = await call(*args, **kwargs)
    return result


class Approvals(Middleware):
    def __init__(self, provider, clients, caller):
        self.provider = provider
        self.clients = clients
        self.caller = caller
        self.pending: dict[str, Invocation] = {}

    def drop(self, key):
        item = self.pending.pop(key, None)
        if item:
            item.timer.cancel()
            item.task.cancel()

    async def close(self):
        tasks = [item.task for item in self.pending.values()]
        for key in list(self.pending):
            self.drop(key)
        await asyncio.gather(*tasks, return_exceptions=True)

    def prune(self, owner):
        for key, item in list(self.pending.items()):
            if item.owner == owner and not item.current():
                self.drop(key)

    def invalidate(self, backend):
        for key, item in list(self.pending.items()):
            if item.backend == backend:
                self.drop(key)

    async def resume_native(self, owner, message, link):
        # A legacy server waits on its original connection. Resume that exact
        # task when a modern client answers the gateway's synthetic form.
        item = next((p for p in self.pending.values() if p.link == link and p.native), None)
        answers = message.input_responses or {}
        if (
            not item
            or item.owner != owner
            or not item.current()
            or item.tool != message.name
            or json.dumps(item.arguments, sort_keys=True)
            != json.dumps(message.arguments or {}, sort_keys=True)
            or item.answer.done()
            or answers.keys() != item.forms.keys()
            or not all(isinstance(v, types.ElicitResult) for v in answers.values())
        ):
            return ToolResult(content="Invalid or expired form continuation.", is_error=True)
        item.ready.clear()
        item.answer.set_result(answers)
        await item.ready.wait()
        if item.task.done():
            self.drop(item.id)
            return item.task.result()
        return item.notice()

    async def on_call_tool(self, context, call_next):
        message = context.message
        if message.name in {"gateway_status", "gateway_manage_backends", "gateway_approval_result"}:
            return await call_next(context)
        owner = self.caller()
        arguments = message.arguments or {}
        ctx = context.fastmcp_context
        modern = ctx.request_context.protocol_version in MODERN_PROTOCOL_VERSIONS
        native = front_supports_form(ctx) if modern else can_relay_handshake(ctx)
        if native and modern and (message.request_state or "").startswith(BRIDGE_PREFIX):
            return await self.resume_native(
                owner, message, message.request_state[len(BRIDGE_PREFIX) :]
            )
        for item in list(self.pending.values()):
            if (
                not item.native
                and item.owner == owner
                and item.tool == message.name
                and item.arguments == arguments
                and item.current()
                and not item.task.done()
            ):
                return item.notice()

        # Browser replies enter only through decide(). Native continuations
        # stay on FastMCP's sealed request-state path.
        if not native and (
            message.input_responses is not None or message.request_state is not None
        ):
            return ToolResult(content="Unexpected client continuation.", is_error=True)
        item = Invocation(self, owner, message.name, arguments, native, get_access_token().token)

        async def run():
            token = _active.set(item)
            try:
                return await call_next(context)
            finally:
                _active.reset(token)
                item.ready.set()

        item.task = asyncio.create_task(run())
        try:
            await item.ready.wait()
            if not item.id:
                return await item.task
            item.task.add_done_callback(lambda t: None if t.cancelled() else t.exception())
            return item.notice()
        except BaseException:
            self.drop(item.id)
            item.task.cancel()
            await asyncio.gather(item.task, return_exceptions=True)
            raise

    def lookup(self, user, key):
        item = next((p for p in self.pending.values() if p.link == key), None)
        if (
            not item
            or item.native
            or item.owner[0] != user
            or item.expires_at <= time.time()
            or not item.current()
        ):
            raise HTTPException(404, "Approval unavailable or expired")
        if item.answer.done() or item.task.done():
            raise HTTPException(409, "This approval is no longer pending")
        return item

    def details(self, user, key):
        item = self.lookup(user, key)
        client_id = item.owner[1]
        record = self.provider.storage.get_client(client_id) or {}
        return {
            "client_id": client_id,
            "client_name": record.get("client_name"),
            "tool": item.tool,
            "arguments": item.arguments,
            "backend": item.backend,
            "expires_at": item.expires_at,
            "result_id": item.id,
            "forms": [
                {"key": key, "message": form.message, "requestedSchema": form.requested_schema}
                for key, form in item.forms.items()
            ],
        }

    def decide(self, user, decision: Decision):
        item = self.lookup(user, decision.id)
        accepting = decision.action == "accept"
        try:
            if accepting and decision.content.keys() != item.forms.keys():
                raise ValueError
            if not accepting and decision.content:
                raise ValueError
            answers = {}
            for key, form in item.forms.items():
                if accepting:
                    _validate(form.requested_schema, decision.content[key])
                answers[key] = types.ElicitResult(
                    action=decision.action, content=decision.content.get(key)
                )
        except (ValueError, TypeError, AttributeError, KeyError, SchemaError):
            raise HTTPException(422, "Invalid form response") from None
        item.ready.clear()
        item.answer.set_result(answers)

    async def collect(self, key: str) -> ToolResult:
        item = self.pending.get(key)
        if not item or item.native or item.owner != self.caller() or not item.current():
            return ToolResult(content="Approval unavailable or expired.", is_error=True)
        if not item.task.done() and item.answer.done():
            # Wake on a new round as well as terminal success or failure.
            try:
                await asyncio.wait_for(item.ready.wait(), timeout=2)
            except TimeoutError:
                pass
            if not item.current() or key not in self.pending:
                return ToolResult(content="Approval unavailable or expired.", is_error=True)
        if not item.task.done():
            if item.answer.done():
                return ToolResult(content="Still processing. Check again shortly.")
            return item.notice()
        if item.task.cancelled() or item.task.exception() is not None:
            return ToolResult(
                content="Upstream call failed. Check its status before retrying.", is_error=True
            )
        return item.task.result()
