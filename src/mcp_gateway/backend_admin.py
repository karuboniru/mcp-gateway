"""Operator-managed MCP servers. Keep file ownership separate from encrypted web records."""

from __future__ import annotations

import re
import secrets
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, StrictBool, ValidationError

from mcp_gateway.config import BackendConfig, GatewayConfig
from mcp_gateway.state import get_state
from mcp_gateway.storage import Storage
from mcp_gateway.web import _require_session

if TYPE_CHECKING:
    from mcp_gateway.gateway import _GatewayServer
    from mcp_gateway.state import GatewayState


class Toggle(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: StrictBool


def load_web_backends(config: GatewayConfig, storage: Storage) -> dict:
    records = storage.get_setting("web_backends") or {}
    for name, record in records.items():
        if name in config.backends:
            raise ValueError(f"Backend {name!r} is defined in both YAML and the web UI")
        backend = BackendConfig.model_validate(record["config"])
        backend._credential_key = record["credential_key"]
        config.backends[name] = backend
    return records


def _parse(body: dict, old: BackendConfig | None) -> BackendConfig:
    data = body.copy()
    data.pop("name", None)
    auth = data.get("auth", {})
    if not isinstance(auth, dict) or set(data) - BackendConfig.model_fields.keys():
        raise HTTPException(400, "Invalid backend fields")
    auth = auth.copy()
    data["auth"] = auth
    kind = auth.get("type", "none")
    fields = {
        "none": set(),
        "headers": {"headers"},
        "bearer": {"token"},
        "oauth": {"client_id", "client_secret", "scopes", "prefer_dcr"},
    }
    if not isinstance(kind, str) or kind not in fields or set(auth) - fields[kind] - {"type"}:
        raise HTTPException(400, "Invalid authentication fields")
    if old:
        changed_url = old.url != data.get("url")

        def preserve(target: dict, key: str, value: Any, changed: bool) -> None:
            if value and key not in target:
                if changed:
                    raise HTTPException(400, "Re-enter or clear credentials for a new target")
                target[key] = value

        preserve(data, "headers", old.headers, changed_url)
        if kind == old.auth.type:
            if kind == "oauth":
                preserve(
                    auth,
                    "client_secret",
                    old.auth.client_secret,
                    changed_url or auth.get("client_id") != old.auth.client_id,
                )
            if kind == "bearer":
                preserve(auth, "token", old.auth.token, changed_url)
            if kind == "headers":
                preserve(auth, "headers", old.auth.headers, changed_url)
    try:
        backend = BackendConfig.model_validate(data, strict=True)
        url = urlsplit(backend.url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or url.username is not None
            or url.port == 0
            or re.search(r"[\\?#\s\x00-\x1f]", backend.url)
        ):
            raise ValueError
        httpx.URL(backend.url)
    except (ValidationError, ValueError, httpx.InvalidURL) as exc:
        raise HTTPException(400, "Check the HTTP(S) URL and authentication fields") from exc
    if backend.auth.client_secret and not backend.auth.client_id:
        raise HTTPException(400, "OAuth client secret requires a client ID")
    if backend.auth.token and re.search(r"[\s\x00-\x1f]", backend.auth.token):
        raise HTTPException(400, "Invalid bearer token")
    for key, value in [*backend.headers.items(), *backend.auth.headers.items()]:
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]+", key)
            or key.lower() in {"host", "content-length", "transfer-encoding", "connection"}
            or not re.fullmatch(r"[ -~]+", value)
        ):
            raise HTTPException(400, "Invalid HTTP header")
    return backend


class BackendAdmin:
    def __init__(self, state: GatewayState, server: _GatewayServer, records: dict):
        self.state = state
        self.server = server
        self.records = records

    def status(self) -> list[dict]:
        entries = self.state.backend_manager.backend_status()
        for entry in entries:
            name = entry["name"]
            backend = self.state.config.backends[name]
            auth = backend.auth
            entry.update(
                source="web" if name in self.records else "yaml",
                header_names=list(backend.headers),
                auth={
                    "type": auth.type,
                    "client_id": auth.client_id,
                    "scopes": auth.scopes or [],
                    "prefer_dcr": auth.prefer_dcr,
                    "has_token": bool(auth.token),
                    "has_client_secret": bool(auth.client_secret),
                    "header_names": list(auth.headers),
                },
            )
        return entries

    def existing(self, name: str) -> BackendConfig:
        if name not in self.state.config.backends:
            raise HTTPException(404, "Backend not found")
        if name not in self.records:
            raise HTTPException(409, "Edit this backend in the YAML configuration")
        return self.state.config.backends[name]

    def apply(self, name: str, backend: BackendConfig | None) -> dict:
        # No await between staging, committing and swapping the mount. All web
        # edits execute on the single ASGI event loop.
        state = self.state
        manager = state.backend_manager
        old = state.config.backends.get(name)
        if manager.has_pending_connect(name):
            raise HTTPException(409, "Finish the current OAuth connection before editing")
        records = self.records.copy()
        retire = old._credential_key if old else None
        revoke = name if old and (not backend or backend.url != old.url) else None
        if backend:
            unchanged = old and (old.url, old.auth, old.headers) == (
                backend.url,
                backend.auth,
                backend.headers,
            )
            if unchanged:
                backend._credential_key = old._credential_key
                retire = None
            else:
                backend._credential_key = "web:" + secrets.token_hex(16)
            records[name] = {
                "config": backend.model_dump(),
                "credential_key": backend._credential_key,
            }
        else:
            del records[name]

        previous = state.backend_clients.get(name)
        manager.forget_provider(name)
        try:
            client = manager.build_client(name, backend) if backend and backend.enabled else None
            self.server.set_backend(name, client)
            state.storage.save_web_backends(records, retire=retire, revoke=revoke)
        except Exception:
            manager.forget_provider(name)
            self.server.set_backend(name, previous)
            raise
        self.records = records
        if backend:
            state.config.backends[name] = backend
        else:
            del state.config.backends[name]
        if client:
            state.backend_clients[name] = client
        else:
            state.backend_clients.pop(name, None)
        return {"ok": True}


def build_backend_router() -> APIRouter:
    router = APIRouter(prefix="/auth/api/backends")

    def admin(request: Request) -> BackendAdmin:
        _require_session(request)
        return get_state(request).backend_admin

    @router.get("")
    async def status(request: Request):
        return admin(request).status()

    @router.post("")
    async def create(request: Request, body: dict):
        registry = admin(request)
        name = body.get("name")
        if (
            not isinstance(name, str)
            or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,63}", name)
            or name == "gateway"
            or name.startswith("gateway_")
        ):
            raise HTTPException(400, "Use a unique backend name outside the gateway namespace")
        if name in registry.state.config.backends:
            raise HTTPException(409, "Backend name already exists")
        return registry.apply(name, _parse(body, None))

    @router.put("/{name}")
    async def edit(name: str, request: Request, body: dict):
        registry = admin(request)
        old = registry.existing(name)
        if body.get("name", name) != name:
            raise HTTPException(400, "The backend name cannot be changed")
        return registry.apply(name, _parse(body, old))

    @router.patch("/{name}")
    async def toggle(name: str, request: Request, body: Toggle):
        registry = admin(request)
        old = registry.existing(name)
        return registry.apply(name, old.model_copy(update={"enabled": body.enabled}))

    @router.delete("/{name}")
    async def delete(name: str, request: Request):
        registry = admin(request)
        registry.existing(name)
        return registry.apply(name, None)

    return router
