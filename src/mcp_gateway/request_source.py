"""Address hints for logs only. Uvicorn still decides which proxies to trust."""

from __future__ import annotations

import re
from ipaddress import ip_address
from urllib.parse import unquote_to_bytes

from starlette.types import ASGIApp, Receive, Scope, Send
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from mcp_gateway.log_redaction import source_hints

_CF_HEADERS = {
    b"cf-connecting-ip": "cf-connecting-ip",
    b"cf-connecting-ipv6": "cf-connecting-ipv6",
    b"cf-pseudo-ipv4": "cf-pseudo-ipv4",
    b"true-client-ip": "true-client-ip",
}


def _address(raw: bytes) -> str | None:
    # IPv6 scope identifiers can contain arbitrary text. Never echo them.
    if len(raw) > 64 or b"%" in raw:
        return None
    try:
        value = raw.decode("ascii").strip(" \t")
        if value.startswith("[") and "]" in value:
            value, suffix = value[1:].split("]", 1)
            if suffix and not (suffix.startswith(":") and suffix[1:].isdigit()):
                return None
        elif value.count(":") == 1:
            value, port = value.split(":")
            if not port.isdigit():
                return None
        return str(ip_address(value))
    except ValueError:
        return None


def _location(name: bytes, raw: bytes) -> str | None:
    if len(raw) > 256:
        return None
    raw = raw.strip(b" \t")
    if name in (b"cf-ipcountry", b"cf-ipcontinent"):
        code = raw.upper()
        if re.fullmatch(rb"[A-Z]{2}", code) or (name == b"cf-ipcountry" and code == b"T1"):
            return code.decode("ascii")
    elif name == b"cf-region-code" and re.fullmatch(rb"[A-Za-z0-9-]{1,8}", raw):
        return raw.decode("ascii")
    elif name in (b"cf-ipcity", b"cf-region"):
        try:
            value = unquote_to_bytes(raw).decode("utf-8")
        except UnicodeDecodeError:
            return None
        # Quote multi-word names and reject control characters and log delimiters.
        if 0 < len(value) <= 80 and all(c.isalpha() or c in " .'-’" for c in value):
            return f'"{value}"'
    return None


def _hints(scope: Scope) -> str:
    forwarded = []
    fields = {}
    for name, raw in scope["headers"]:
        if name == b"x-forwarded-for" and len(forwarded) < 16:
            for part in raw.split(b",", 16):
                if address := _address(part):
                    forwarded.append(address)
                    if len(forwarded) == 16:
                        break
        elif name in _CF_HEADERS and (address := _address(raw)):
            fields.setdefault(_CF_HEADERS[name], address)
        elif name.startswith(b"cf-") and (location := _location(name, raw)):
            fields.setdefault(name.decode("ascii"), location)
    if not forwarded and not fields:
        return ""
    parts = []
    if peer := scope.get("client"):
        parts.append(f"peer={peer[0]}")
    if forwarded:
        parts.append(f"x-forwarded-for={','.join(forwarded)}")
    parts.extend(f"{name}={value}" for name, value in fields.items())
    return " [" + " ".join(parts) + "]"


class RequestSourceMiddleware:
    """Capture the socket peer before Uvicorn applies its proxy policy."""

    def __init__(self, app: ASGIApp, trusted_hosts: str):
        self.app = ProxyHeadersMiddleware(app, trusted_hosts=trusted_hosts)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        token = source_hints.set(_hints(scope))
        try:
            await self.app(scope, receive, send)
        finally:
            source_hints.reset(token)
