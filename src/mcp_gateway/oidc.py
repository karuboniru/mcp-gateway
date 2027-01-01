"""External OpenID Connect sign-in for explicitly linked gateway accounts."""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, quote_plus, urlencode, urlsplit

import httpx
import jwt
from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, SecretStr

from mcp_gateway.state import get_state
from mcp_gateway.users import SESSION_COOKIE

CALLBACK_PATH = "/auth/oidc/callback"
ONBOARDING = "/ui/onboarding"
SETTING = "oidc"
FLOW_TTL = 600
MAX_FLOWS = 256
# RS256 is the default ID token signing algorithm in OIDC Core. ES256 is
# supported for clients registered with providers using elliptic-curve keys.
SIGNING_ALGS = ("RS256", "ES256")


class ProviderInput(BaseModel):
    issuer: str
    client_id: str
    client_secret: SecretStr


class LoginInput(BaseModel):
    return_to: str = "/ui/backends"


class OIDCError(ValueError):
    """A message safe to display in the browser."""


@dataclass
class Flow:
    revision: str
    verifier: str
    nonce: str
    browser: str
    session: str | None
    link_user: str | None
    return_to: str
    expires: float


def _http() -> httpx.AsyncClient:
    return httpx.AsyncClient(timeout=10, follow_redirects=False)


def _https_url(value: str) -> str:
    try:
        url = urlsplit(value)
        valid = url.scheme == "https" and url.hostname and url.username is None
        # Accessing .port also validates the syntax and range of an explicit port.
        valid = valid and url.port != 0
        # Validate against the HTTP client's URL parser as well before persisting
        # endpoints that will be used for browser redirects and token exchange.
        httpx.URL(value)
    except (ValueError, httpx.InvalidURL):
        valid = False
    if not valid or any(c.isspace() or ord(c) < 32 or c in "\\#" for c in value):
        raise OIDCError("Expected an HTTPS URL without credentials or a fragment.")
    return value


def _return_path(value: str) -> str:
    path = value.partition("?")[0]
    if (
        len(value) > 8192
        or not re.fullmatch(r"/ui(?:/[\w-]+)*/?", path, re.ASCII)
        or any(ord(c) < 32 or c in "\\#" for c in value)
    ):
        raise HTTPException(400, "Invalid sign-in return URL.")
    return value


def _callback(request: Request) -> str:
    return get_state(request).config.server.public_url + CALLBACK_PATH


def _local_names(request: Request) -> set[str]:
    return {u.username for u in get_state(request).config.auth.users}


def _local_user(request: Request) -> str:
    sessions = get_state(request).sessions
    cookie = request.cookies.get(SESSION_COOKIE)
    user = sessions.validate(cookie)
    if user is None:
        raise HTTPException(401, "Sign in with your local gateway credentials.")
    if user not in _local_names(request) or not sessions.is_local(cookie):
        raise HTTPException(403, "Sign in with your local gateway credentials.")
    return user


def _provider(request: Request) -> dict | None:
    return get_state(request).storage.get_setting(SETTING)


def _enabled(request: Request, provider: dict | None) -> bool:
    return bool(provider and _local_names(request).intersection(provider["links"]))


async def _discovery(issuer: str) -> dict:
    _https_url(issuer)
    if "?" in issuer:
        raise OIDCError("The issuer URL must not include a query.")
    url = issuer.removesuffix("/") + "/.well-known/openid-configuration"
    async with _http() as http:
        response = await http.get(url)
        response.raise_for_status()
        doc = response.json()
    if not isinstance(doc, dict) or doc.get("issuer") != issuer:
        raise OIDCError("Discovery must return the exact configured issuer URL.")
    metadata = {}
    for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not isinstance(doc.get(key), str):
            raise OIDCError(f"Discovery is missing {key}.")
        metadata[key] = _https_url(doc[key])
    methods = doc.get("token_endpoint_auth_methods_supported", ["client_secret_basic"])
    if not isinstance(methods, list):
        raise OIDCError("Invalid token endpoint authentication methods.")
    for method in ("client_secret_basic", "client_secret_post"):
        if method in methods:
            metadata["auth_method"] = method
            break
    else:
        raise OIDCError("The provider must support client secret authentication.")
    advertised = doc.get("id_token_signing_alg_values_supported", ["RS256"])
    metadata["algorithms"] = [
        a for a in SIGNING_ALGS if isinstance(advertised, list) and a in advertised
    ]
    if not metadata["algorithms"]:
        raise OIDCError("The provider must support RS256 or ES256 signed ID tokens.")
    return metadata


def _id_subject(token: str, jwks: dict, provider: dict, nonce: str) -> str:
    header = jwt.get_unverified_header(token)
    alg = header.get("alg")
    allowed = provider["metadata"]["algorithms"]
    if alg not in allowed:
        raise OIDCError("Unsupported ID token signature algorithm.")
    keys = jwt.PyJWKSet.from_dict(jwks).keys
    candidates = [
        key
        for key in keys
        if key.algorithm_name == alg
        and key.public_key_use in (None, "sig")
        and (header.get("kid") is None or key.key_id == header["kid"])
    ]
    if len(candidates) != 1:
        raise OIDCError("The provider did not supply a unique matching signing key.")
    claims = jwt.decode(
        token,
        candidates[0],
        algorithms=allowed,
        issuer=provider["issuer"],
        audience=provider["client_id"],
        options={"require": ["iss", "sub", "aud", "exp", "iat", "nonce"]},
    )
    if claims["nonce"] != nonce:
        raise OIDCError("The provider returned an incorrect nonce.")
    multi_audience = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
    if (multi_audience or "azp" in claims) and claims.get("azp") != provider["client_id"]:
        raise OIDCError("The ID token was issued for a different client.")
    subject = claims["sub"]
    if not isinstance(subject, str) or not subject or len(subject) > 255 or not subject.isascii():
        raise OIDCError("The provider returned an invalid subject.")
    return subject


async def _exchange(provider: dict, flow: Flow, code: str, redirect_uri: str) -> str:
    metadata = provider["metadata"]
    data = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "code_verifier": flow.verifier,
    }
    auth = None
    if metadata["auth_method"] == "client_secret_basic":
        # RFC 6749 section 2.3.1 form-encodes both values before HTTP Basic.
        auth = httpx.BasicAuth(quote_plus(provider["client_id"]), quote_plus(provider["secret"]))
    else:
        data.update(client_id=provider["client_id"], client_secret=provider["secret"])
    async with _http() as http:
        response = await http.post(metadata["token_endpoint"], data=data, auth=auth)
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict) or not isinstance(payload.get("id_token"), str):
            raise OIDCError("The provider did not return an ID token.")
        response = await http.get(metadata["jwks_uri"])
        response.raise_for_status()
        jwks = response.json()
    if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
        raise OIDCError("The provider did not return a signing key set.")
    return _id_subject(payload["id_token"], jwks, provider, flow.nonce)


def _query(path: str, key: str, value: str) -> str:
    base, _, query = path.partition("?")
    params = [(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k != key]
    return base + "?" + urlencode([*params, (key, value)])


def build_oidc_router() -> APIRouter:
    router = APIRouter()
    # The gateway runs one worker. Each flow has its own browser cookie, so
    # tabs can authorize concurrently. Consume a flow before the first await.
    flows: dict[str, Flow] = {}

    @router.get("/auth/api/oidc")
    async def info(request: Request):
        provider = _provider(request)
        result = {"enabled": _enabled(request, provider), "callback_url": _callback(request)}
        sessions = get_state(request).sessions
        cookie = request.cookies.get(SESSION_COOKIE)
        user = sessions.validate(cookie)
        if user in _local_names(request):
            result.update(
                provider={k: provider[k] for k in ("issuer", "client_id")} if provider else None,
                linked=bool(provider and user in provider["links"]),
                local_session=sessions.is_local(cookie),
            )
        return result

    @router.post("/auth/api/oidc/provider")
    async def save_provider(body: ProviderInput, request: Request):
        user = _local_user(request)
        old = _provider(request)
        secret = body.client_secret.get_secret_value()
        if not body.client_id.strip() or not secret:
            raise HTTPException(400, "A client ID and client secret are required.")
        try:
            metadata = await _discovery(body.issuer)
        except OIDCError as exc:
            raise HTTPException(400, str(exc)) from exc
        except (httpx.HTTPError, ValueError) as exc:
            raise HTTPException(502, "Could not read the provider discovery document.") from exc
        if user != _local_user(request):
            raise HTTPException(403, "Your sign-in session changed.")
        current = _provider(request)
        if (old or {}).get("revision") != (current or {}).get("revision"):
            raise HTTPException(409, "Provider settings changed. Reload and try again.")
        links = {}
        if current and (body.issuer, body.client_id) == (current["issuer"], current["client_id"]):
            links = current["links"]
        get_state(request).storage.set_setting(
            SETTING,
            {
                "issuer": body.issuer,
                "client_id": body.client_id,
                "secret": secret,
                "metadata": metadata,
                "revision": secrets.token_urlsafe(24),
                "links": links,
            },
        )
        return {"ok": True}

    @router.delete("/auth/api/oidc/provider")
    async def remove_provider(request: Request):
        _local_user(request)
        get_state(request).storage.set_setting(SETTING, None)
        return {"ok": True}

    @router.delete("/auth/api/oidc/link")
    async def unlink(request: Request):
        user = _local_user(request)
        provider = _provider(request)
        if provider:
            provider["links"].pop(user, None)
            # Also invalidate any unfinished link for this account.
            provider["revision"] = secrets.token_urlsafe(24)
            get_state(request).storage.set_setting(SETTING, provider)
        return {"ok": True}

    def start(request: Request, response: Response, link_user: str | None, return_to: str):
        provider = _provider(request)
        if not provider or (link_user is None and not _enabled(request, provider)):
            raise HTTPException(409, "External sign-in is not configured.")
        now = time.monotonic()
        for key in [key for key, f in flows.items() if f.expires <= now]:
            del flows[key]
        if len(flows) >= MAX_FLOWS:
            raise HTTPException(503, "Too many sign-in requests. Try again later.")
        state = secrets.token_urlsafe(32)
        flow = Flow(
            provider["revision"],
            secrets.token_urlsafe(48),
            secrets.token_urlsafe(32),
            secrets.token_urlsafe(32),
            request.cookies.get(SESSION_COOKIE),
            link_user,
            return_to,
            now + FLOW_TTL,
        )
        challenge = base64.urlsafe_b64encode(hashlib.sha256(flow.verifier.encode()).digest())
        url = httpx.URL(provider["metadata"]["authorization_endpoint"]).copy_merge_params(
            {
                "client_id": provider["client_id"],
                "scope": "openid",
                "response_type": "code",
                "redirect_uri": _callback(request),
                "state": state,
                "nonce": flow.nonce,
                "code_challenge": challenge.rstrip(b"=").decode(),
                "code_challenge_method": "S256",
            }
        )
        flows[state] = flow
        response.set_cookie(
            "oidc_" + state,
            flow.browser,
            max_age=FLOW_TTL,
            httponly=True,
            secure=_callback(request).startswith("https://"),
            samesite="lax",
            path=CALLBACK_PATH,
        )
        return {"authorize_url": str(url)}

    @router.post("/auth/api/oidc/link")
    async def link(request: Request, response: Response):
        return start(request, response, _local_user(request), ONBOARDING)

    @router.post("/auth/api/oidc/login")
    async def login(body: LoginInput, request: Request, response: Response):
        ip = request.client.host if request.client else "unknown"
        if not get_state(request).login_limiter.allow(ip):
            raise HTTPException(429, "Too many sign-in attempts. Try again later.")
        return start(request, response, None, _return_path(body.return_to))

    @router.get(CALLBACK_PATH)
    async def callback(request: Request):
        params = request.query_params
        key = params.get("state", "")
        flow = flows.get(key)
        cookie = "oidc_" + key
        if (
            flow is None
            or flow.expires <= time.monotonic()
            or request.cookies.get(cookie) != flow.browser
        ):
            raise HTTPException(400, "Unknown or expired sign-in request.")
        del flows[key]

        def active_provider() -> dict:
            provider = _provider(request)
            if (
                not provider
                or provider["revision"] != flow.revision
                or flow.expires <= time.monotonic()
            ):
                raise OIDCError("Sign-in settings changed or the request expired. Try again.")
            if request.cookies.get(SESSION_COOKIE) != flow.session:
                raise OIDCError("Your sign-in session changed. Try again.")
            if flow.link_user:
                sessions = get_state(request).sessions
                if (
                    sessions.validate(flow.session) != flow.link_user
                    or not sessions.is_local(flow.session)
                    or flow.link_user not in _local_names(request)
                ):
                    raise OIDCError("Sign in locally to link your external account.")
            return provider

        username = None
        try:
            provider = active_provider()
            if params.get("error") or not params.get("code"):
                raise OIDCError("The provider did not authorize the request.")
            if "iss" in params and params["iss"] != provider["issuer"]:
                raise OIDCError("The provider returned an incorrect issuer.")
            subject = await _exchange(provider, flow, params["code"], _callback(request))
            # Re-read after network I/O. Removals and other callbacks may have
            # completed while we were waiting for the provider.
            provider = active_provider()
            links = provider["links"]
            owner = next((u for u, sub in links.items() if sub == subject), None)
            if flow.link_user:
                if owner is not None and owner != flow.link_user:
                    raise OIDCError("This external account is already linked.")
                if flow.link_user in links and links[flow.link_user] != subject:
                    raise OIDCError("Unlink your current external account first.")
                links[flow.link_user] = subject
                get_state(request).storage.set_setting(SETTING, provider)
                location = _query(ONBOARDING, "linked", "1")
            else:
                if owner is None or owner not in _local_names(request):
                    raise OIDCError("This external account is not linked to a gateway account.")
                username = owner
                location = flow.return_to
        except (OIDCError, httpx.HTTPError, jwt.PyJWTError, ValueError, TypeError) as exc:
            message = (
                str(exc) if isinstance(exc, OIDCError) else "Could not verify external sign-in."
            )
            location = _query(flow.return_to, "error" if flow.link_user else "oidc_error", message)
        response = RedirectResponse(
            location, status_code=303, headers={"Cache-Control": "no-store"}
        )
        response.delete_cookie(cookie, path=CALLBACK_PATH)
        if username:
            app = get_state(request)
            response.set_cookie(
                SESSION_COOKIE,
                app.sessions.create(username, method="oidc"),
                max_age=app.config.auth.login_session_expiry_seconds,
                httponly=True,
                secure=app.config.server.public_url.startswith("https://"),
                samesite="lax",
                path="/",
            )
        return response

    return router
