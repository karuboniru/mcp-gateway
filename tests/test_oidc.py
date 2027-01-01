"""OIDC onboarding and sign-in against an in-process identity provider."""

from __future__ import annotations

import base64
import hashlib
import time
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa

from mcp_gateway import oidc
from mcp_gateway.app import create_app
from tests.conftest import free_port, gateway_config

API = "/auth/api/oidc"
ISSUER = "https://identity.example/tenant/"
CONFIG = {"issuer": ISSUER, "client_id": "gateway", "client_secret": "secret"}


class IdentityProvider:
    def __init__(self):
        self.alg = "RS256"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.subject = "stable-account-id"
        self.authorizations = {}
        self.claims = {}
        self.discovery_issuer = ISSUER

    def request(self, request):
        if request.url.path == "/tenant/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": self.discovery_issuer,
                    "authorization_endpoint": ISSUER + "authorize",
                    "token_endpoint": ISSUER + "token",
                    "jwks_uri": ISSUER + "keys",
                    "id_token_signing_alg_values_supported": [self.alg],
                },
            )
        if request.url.path == "/tenant/keys":
            return httpx.Response(
                200,
                json={
                    "keys": [
                        {
                            **jwt.get_algorithm_by_name(self.alg).to_jwk(
                                self.key.public_key(), as_dict=True
                            ),
                            "kid": "active",
                            "alg": self.alg,
                            "use": "sig",
                        }
                    ]
                },
            )
        assert request.url.path == "/tenant/token"
        assert (
            request.headers["authorization"]
            == "Basic " + base64.b64encode(b"gateway:secret").decode()
        )
        body = parse_qs(request.content.decode())
        flow = self.authorizations.pop(body["code"][0])
        assert body["redirect_uri"] == flow["redirect_uri"]
        assert body["grant_type"] == ["authorization_code"]
        digest = hashlib.sha256(body["code_verifier"][0].encode()).digest()
        assert flow["code_challenge"] == [base64.urlsafe_b64encode(digest).decode().rstrip("=")]
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": ISSUER,
                "sub": self.subject,
                "iat": now,
                "exp": now + 60,
                "aud": "gateway",
                "nonce": flow["nonce"][0],
                **self.claims,
            },
            self.key,
            algorithm=self.alg,
            headers={"kid": "active"},
        )
        return httpx.Response(200, json={"id_token": token, "access_token": "unused"})

    def start(self, client, action="link", return_to="/ui/backends"):
        result = client.post(API + "/" + action, json={"return_to": return_to})
        assert result.status_code == 200, result.text
        url = urlsplit(result.json()["authorize_url"])
        assert url.netloc == "identity.example"
        params = parse_qs(url.query)
        assert params["scope"] == ["openid"]
        assert params["response_type"] == ["code"]
        assert params["code_challenge_method"] == ["S256"]
        state = params["state"][0]
        self.authorizations[state] = params
        return {"code": state, "state": state}

    def complete(self, client, params):
        return client.get(oidc.CALLBACK_PATH, params=params, follow_redirects=False)


@pytest.fixture
def site(monkeypatch, run_server):
    idp = IdentityProvider()
    monkeypatch.setattr(
        oidc, "_http", lambda: httpx.AsyncClient(transport=httpx.MockTransport(idp.request))
    )
    port = free_port()
    config = gateway_config(
        port,
        users=[
            {"username": "admin", "password": "pw"},
            {"username": "second", "password": "pw2"},
        ],
    )
    server = run_server(create_app(config), port)
    with httpx.Client(base_url=server.base_url) as browser:
        yield browser, idp


def local_login(client, username="admin", password="pw"):
    response = client.post("/auth/api/login", json={"username": username, "password": password})
    assert response.status_code == 200


def setup_provider(client):
    local_login(client)
    assert client.post(API + "/provider", json=CONFIG).status_code == 200


def link(client, idp):
    result = idp.complete(client, idp.start(client))
    assert result.headers["location"] == "/ui/onboarding?linked=1"


@pytest.mark.parametrize(
    ("alg", "curve"),
    [("ES256", ec.SECP256R1), ("ES384", ec.SECP384R1), ("ES512", ec.SECP521R1)],
)
def test_ecdsa_link_and_sign_in(site, alg, curve):
    client, idp = site
    idp.alg = alg
    idp.key = ec.generate_private_key(curve())
    setup_provider(client)
    link(client, idp)
    client.post("/auth/api/logout")
    result = idp.complete(client, idp.start(client, "login"))
    assert result.headers["location"] == "/ui/backends"
    assert client.get("/auth/api/me").json() == {"username": "admin"}


def test_unadvertised_signing_algorithm_is_rejected(site):
    client, idp = site
    setup_provider(client)
    # The signature is valid, but the provider advertised only RS256 at setup.
    idp.alg = "ES384"
    idp.key = ec.generate_private_key(ec.SECP384R1())
    result = idp.complete(client, idp.start(client))
    assert "error=" in result.headers["location"]
    assert not client.get(API).json()["linked"]


def test_link_login_return_unlink_remove(site):
    client, idp = site
    assert client.get(API).json() == {
        "enabled": False,
        "callback_url": str(client.base_url).rstrip("/") + oidc.CALLBACK_PATH,
    }
    assert client.post(API + "/provider", json=CONFIG).status_code == 401
    setup_provider(client)
    status = client.get(API).json()
    assert status["provider"] == {"issuer": ISSUER, "client_id": "gateway"}
    assert status["local_session"] and not status["enabled"] and not status["linked"]
    assert client.post(API + "/login", json={}).status_code == 409
    link(client, idp)
    assert client.get(API).json()["enabled"]
    client.post("/auth/api/logout")
    target = "/ui/authorize?txn=pending-authorization"
    result = idp.complete(client, idp.start(client, "login", target))
    assert result.headers["location"] == target
    assert client.get("/auth/api/me").json() == {"username": "admin"}
    assert not client.get(API).json()["local_session"]
    assert client.delete(API + "/provider").status_code == 403
    assert client.delete(API + "/link").status_code == 403
    assert client.post(API + "/link", json={}).status_code == 403
    local_login(client)
    assert client.delete(API + "/link").status_code == 200
    assert not client.get(API).json()["enabled"]
    assert client.delete(API + "/provider").status_code == 200
    assert client.get(API).json()["provider"] is None


def test_two_accounts_keep_distinct_subjects_and_refuse_unknown_subject(site):
    client, idp = site
    setup_provider(client)
    link(client, idp)
    local_login(client, "second", "pw2")
    duplicate = idp.complete(client, idp.start(client))
    assert "error=" in duplicate.headers["location"]
    assert not client.get(API).json()["linked"]
    idp.subject = "second-id"
    link(client, idp)
    client.post("/auth/api/logout")
    idp.subject = "unregistered-id"
    target = "/ui/client?grant=abc"
    refused = idp.complete(client, idp.start(client, "login", target))
    assert parse_qs(urlsplit(refused.headers["location"]).query)["grant"] == ["abc"]
    assert "oidc_error=" in refused.headers["location"]
    assert client.get("/auth/api/me").json() == {"username": None}
    idp.subject = "second-id"
    assert idp.complete(client, idp.start(client, "login", target)).headers["location"] == target
    assert client.get("/auth/api/me").json() == {"username": "second"}


def test_parallel_flows_browser_binding_and_consumption(site):
    client, idp = site
    setup_provider(client)
    first, second = idp.start(client), idp.start(client)
    cookies = httpx.Cookies(client.cookies)
    client.cookies.clear()
    assert idp.complete(client, first).status_code == 400
    client.cookies.update(cookies)
    assert idp.complete(client, second).headers["location"] == "/ui/onboarding?linked=1"
    assert idp.complete(client, first).headers["location"] == "/ui/onboarding?linked=1"
    assert idp.complete(client, first).status_code == 400


def test_logout_and_settings_changes_invalidate_pending_links(site):
    client, idp = site
    setup_provider(client)
    pending = idp.start(client)
    client.post("/auth/api/logout")
    local_login(client)
    assert "error=" in idp.complete(client, pending).headers["location"]
    assert not client.get(API).json()["linked"]
    pending = idp.start(client)
    assert client.post(API + "/provider", json=CONFIG).status_code == 200
    assert "error=" in idp.complete(client, pending).headers["location"]
    assert not client.get(API).json()["linked"]


@pytest.mark.parametrize(
    "claims",
    [
        {"iss": ISSUER.rstrip("/")},
        {"aud": "other"},
        {"nonce": "incorrect"},
        {"exp": 1},
        {"azp": "other"},
        {"aud": ["gateway", "other"]},
    ],
)
def test_link_requires_valid_id_token(site, claims):
    client, idp = site
    setup_provider(client)
    idp.claims = claims
    res = idp.complete(client, idp.start(client))
    assert "error=" in res.headers["location"]
    assert not client.get(API).json()["linked"]


def test_config_validation_and_local_returns(site):
    client, _ = site
    local_login(client)
    for issuer in ("http://identity.example", ISSUER.rstrip("/"), ISSUER + "?tenant=1"):
        response = client.post(API + "/provider", json={**CONFIG, "issuer": issuer})
        assert response.status_code == 400
    assert client.post(API + "/provider", json=CONFIG).status_code == 200
    assert client.post(API + "/login", json={"return_to": "https://example.com"}).status_code == 400


def test_expired_flow(site, monkeypatch):
    client, idp = site
    setup_provider(client)
    monkeypatch.setattr(oidc, "FLOW_TTL", 0)
    pending = idp.start(client)
    assert idp.complete(client, pending).status_code == 400
    assert not client.get(API).json()["linked"]
