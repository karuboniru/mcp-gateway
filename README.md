# MCP Gateway

A lightweight, self-hosted **MCP aggregator gateway**: one public MCP endpoint in front
of any number of protected backend MCP servers, with a **spec-compliant OAuth 2.1
authorization server facing the MCP client** — the piece most existing gateways are
missing.

```mermaid
flowchart LR
    Client["Claude Code / Claude.ai"]

    subgraph Gateway["MCP Gateway"]
        MCP["/mcp\n(Streamable HTTP)"]
    end

    GitHub["GitHub MCP"]
    Docs["Microsoft Learn MCP"]
    More["…more backends"]

    Client -- "OAuth 2.1\n(DCR/CIMD + PKCE)" --> MCP
    MCP -- "own credentials" --> GitHub
    MCP -- "own credentials" --> Docs
    MCP -- "own credentials" --> More
```

Built with **FastAPI + FastMCP**, configured through **YAML and a browser UI**, stores its state
in a single encrypted SQLite database, and ships as one small standalone container —
no reverse proxy required, though you can put one in front of it for TLS. Prebuilt
images are published at
[`ghcr.io/karuboniru/mcp-gateway`](https://github.com/karuboniru/mcp-gateway/pkgs/container/mcp-gateway);
building from source is only needed if you want to change the code.

## Features

**Client-facing (MCP authorization spec, 2025-11-25):**

- OAuth 2.1 authorization code flow with mandatory **PKCE (S256)**
- **Dynamic Client Registration** (RFC 7591) at `/register` — `claude mcp add` works
  with no pre-shared credentials
- **Client ID Metadata Documents (CIMD)** — HTTPS URLs as client IDs, including
  `private_key_jwt` client authentication, advertised via
  `client_id_metadata_document_supported: true`
- **Authorization Server Metadata** (RFC 8414) + OIDC discovery alias
- **Protected Resource Metadata** (RFC 9728); 401 responses carry
  `WWW-Authenticate: Bearer resource_metadata="…"` as Claude's connector requires
- Resource indicators (RFC 8707) accepted and bound to issued tokens
- Short-lived opaque access tokens, **rotating refresh tokens**, single-use
  authorization codes — all stored **hashed**; client records encrypted at rest
- Loopback redirect URIs match **port-agnostically** (Claude Code CLI registers one
  port and authorizes with another); non-loopback URIs require exact registration
- **Svelte 5** login and consent UI with local accounts and optional linked OIDC sign-in

**Backend-facing:**

- `none` — public servers (e.g. Microsoft Learn MCP)
- `bearer` — static token injection (`Authorization: Bearer …`, e.g. PATs)
- `headers` — arbitrary static headers (API keys)
- `oauth` — full OAuth client per the MCP spec: metadata discovery, **CIMD when the
  upstream AS supports it** (the gateway hosts its own client metadata document),
  **DCR fallback**, PKCE, automatic token refresh. Connected once via the browser;
  tokens persisted encrypted (Fernet) in SQLite.
- The client's gateway token is **never** forwarded upstream (no token passthrough,
  as the spec demands); backends only ever see credentials the gateway holds.

**Aggregation:**

- Tools/resources/prompts namespaced per backend: `github_create_issue`,
  `msdocs_microsoft_docs_search`, …
- Live proxying over Streamable HTTP; a down or not-yet-connected backend only
  removes its own tools instead of breaking the gateway
- **Both MCP protocol eras** on the one `/mcp` endpoint, negotiated per connection: the
  sessionless `2026-07-28` protocol (no `Mcp-Session-Id`; every request stands on its
  own) and the handshake-era versions up to `2025-11-25` (`initialize` + session).
  Backends are negotiated independently the same way, so modern clients reach
  handshake-only backends and vice versa
- **Skills** (the MCP Skills extension, SEP-2640) from backends that offer them are
  forwarded: the gateway advertises the extension and answers `skills/list` /
  `skills/get` with each selected backend's skills under its namespace, e.g.
  `skill://github/issue-triage/SKILL.md`. Skill files are plain resources, so clients
  without Skills support can still read them by URI. Discovery needs the `2026-07-28`
  protocol on both legs (handshake-only backends contribute no skills), skills with a
  `"dynamic"` file list are skipped, and unlike tool lists the result is not cached:
  each `skills/list` asks every selected backend, and an unreachable one is skipped
- Built-in `gateway_status`, `gateway_manage_backends` and `gateway_approval_result` tools

## Quick start

```bash
cp config.example.yaml config.yaml
$EDITOR config.yaml                                   # set public_url, users, backends
cp .env.example .env
$EDITOR .env                                           # set MCP_GATEWAY_ENCRYPTION_KEY (openssl rand -base64 32)
docker compose up -d
```

`docker compose up -d` pulls the prebuilt
[`ghcr.io/karuboniru/mcp-gateway`](https://github.com/karuboniru/mcp-gateway/pkgs/container/mcp-gateway)
image by default — no build step required. If you want to run from source instead
(e.g. to test local changes), uncomment the `build: .` line in `docker-compose.yml` and
comment out `image:`.

The runtime uses Distroless Python 3.13 on Debian 13 with UID and GID 10001.
It has no shell. Use the CLI overrides below for administration. Keep bind-mounted
configuration readable and the data directory writable by that UID. CI checks
startup, SQLite migrations and UI assets before pushing the default branch as
`latest` and each build as `sha-<full Git commit>`.

The gateway runs standalone and listens on `:8000`; `docker compose` picks up
`MCP_GATEWAY_ENCRYPTION_KEY` from `.env` automatically. Put it behind a reverse proxy of
your choice for TLS, or expose the port directly. For a file-based alternative to
`.env` (recommended for production), see [Encryption key](#encryption-key).

Generate a password hash for the config file:

```bash
docker compose run --rm mcp-gateway mcp-gateway hash-password
```

### Set up sign-in

Start with `server.public_url`, at least one local operator account, a persistent
database and an encryption key. Use `backends: {}` to start with no servers.
The root URL opens `/ui/onboarding` until an external account has been linked.
You can skip the setup and use `/ui/backends` directly.

1. Sign in locally at `/ui/onboarding`. Register a confidential web client at
   your OpenID Connect provider. Copy the displayed redirect URI, for example
   `https://mcp.example.com/auth/oidc/callback`. Keep the upstream MCP OAuth
   redirect URI `/oauth/callback` separate.
2. Enter the exact HTTPS issuer URL, client ID and secret, then save. Discovery
   must advertise compatible endpoints. The gateway uses authorization code
   with PKCE S256, scope `openid`, client secret basic or post, and RS256,
   ES256, ES384 or ES512 ID token signatures. Re-save an existing provider
   to refresh its cached list of advertised signing algorithms.
3. Click **Link account** and authenticate at the provider. Sign out and test
   **Sign in with identity provider**. Each additional operator signs in locally
   and links their own identity. Unlinked identities cannot self-register.

Keep local credentials for recovery. Only a local session can edit the provider
or change links. Changing issuer or client ID clears links. Removing or unlinking
a provider prevents future logins through it. Already issued gateway sessions
and MCP tokens keep their normal lifetimes. Finish login within ten minutes on
the same gateway process. Use a single worker and instance for this deployment.

### Manage upstream servers

Open `/ui/backends` and click **Add backend**. Choose a unique name and an
HTTP(S) MCP URL. Supply credentials using bearer authentication, static headers
or OAuth, or choose **None**. Use HTTPS for remote servers. Browser-managed URLs
cannot contain credentials, queries or fragments. Keep secrets in the credential
fields. Saved tokens, header values and client secrets are never prefilled.

Web changes take effect without a restart. Saving an edit, disabling or deleting a
backend cancels its pending OAuth connection. A callback from the cancelled
attempt cannot complete a new connection, even if you reuse the backend name.
Failed edits leave the pending connection intact. Disabling a backend preserves its
credentials and selections. Deleting it or changing its URL removes its saved
client grants. Reconnect OAuth after changing credentials or the target. Ask
an existing client to call `gateway_manage_backends` to add the new server.

For Google MCP servers, **Connect** and **Reconnect** request offline access
and show Google's consent screen. After upgrading, reconnect each Google
backend that shows **No refresh token**. Approve the request and check for
**Automatic renewal available**. Existing access tokens cannot acquire a
refresh token through an upgrade alone. The backend status API reports
`has_refresh_token` and `expires_at` (Unix seconds, or `null` if unknown).

The gateway encrypts web settings and OIDC credentials in SQLite. Back up both
the database and its encryption key. YAML entries stay read-only in the editor,
with connection tests and OAuth actions available. A duplicate name across the
two sources prevents startup. Rename or remove the YAML entry to resolve it.

**All gateway accounts are trusted operators.** They can manage shared upstream
connections and direct the gateway to servers on its network. Restrict outbound
network access to approved destinations for your deployment.

### Connect Claude Code (CLI)

```bash
claude mcp add --transport http gateway https://mcp.example.com/mcp
```

Claude Code discovers the gateway's authorization server, registers itself via DCR (or
uses its CIMD client ID), and opens your browser: log in with a user from
`config.yaml`, approve, done. No tokens to paste.

### Connect Claude.ai / Claude Code web (custom connector)

Add `https://mcp.example.com/mcp` as a custom connector. The browser redirect to
`https://claude.ai/api/mcp/auth_callback` goes through the same login/consent flow.

> **Connector tool list goes empty after a few days?** Claude connects with the
> sessionless `2026-07-28` MCP protocol, which the gateway serves since the FastMCP 4
> upgrade. Older images (FastMCP 3 / MCP SDK 1.x) reject Claude's opening request with
> `400`, push it onto long-lived handshake sessions that never expire, and eventually
> answer one of those with a `400` Claude doesn't recover from — the connector then
> lists no tools until **Refresh tool list** is clicked. Run a current image; in the
> logs, `POST /mcp … 400` from Claude's addresses with no `Created new transport`
> line just before it is the signature.

### Respond to a tool approval

For tool calls, the gateway advertises `elicitation.form` to upstream servers.
Clients supporting forms can answer in their own UI. The gateway handles
both `elicitation/create` on a live session and the `input_required` result
with `inputResponses` and `requestState` on the 2026-07-28 protocol.

When the calling client cannot display a form, the tool returns a message
with a link to `/ui/approval?id=…` and a result ID. This message uses
`isError: true` so clients can display it even if the original tool requires
a structured output. The client must show tool error text to the agent.

1. Open the link and sign in to the same gateway account using OIDC or
   your local login. Review the OAuth client, backend, tool and arguments.
   Treat the backend's text as untrusted. Never enter credentials in a form.
2. Submit your answers, decline or cancel. The gateway automatically sends
   that response to the waiting backend. Opening the link alone has no effect.
3. Ask the agent to call `gateway_approval_result` with the original
   `approval_id`. It returns the result, a processing message or a new link
   for another round. Rechecking the ID cannot repeat the action.
   **Do not rerun the original tool to check its status.**

Each link accepts one response. Only the original user and OAuth client can
retrieve the result. The browser supports flat MCP forms with strings, numbers,
booleans, choices and multiple selections. URL-mode elicitation and requests
for sampling or roots have no browser fallback.

The gateway keeps up to 64 suspended calls and results in process memory for
10 minutes from the first form, with at most eight rounds per call. Use one
gateway process. Restarting drops the pending calls and results. Earlier
upstream timeouts, revoked or expired access, or a backend change can also
end a request. If a result becomes unavailable after submission, check the
upstream service before retrying a write.

### Choose backends for an MCP client

On the OAuth consent screen, select the backends this client can access. All
enabled backends start checked on first use. Clear every box to keep only the
gateway tools. The gateway saves the selection for the signed-in username and
OAuth client ID. Devices that share both identifiers share the selection.

To change access later, ask your agent to call `gateway_manage_backends` and
show you the returned link. Open it within 15 minutes, sign in as the same user,
and save your changes. The tool only generates a link. The next MCP request
uses the new selection, including calls to previously listed tools. The gateway
sends `notifications/tools/list_changed` to affected clients on open handshake
streams or via `subscriptions/listen` on the 2026-07-28 protocol. Delivery is
best effort. Clients that cache tools must request `tools/list` again. With
Codex CLI 0.177.4, start with `codex --enable mcp_tool_list_changed` to enable
automatic refresh. Reconnect if your client misses an update.

Saved selections exclude newly configured backends until you add them. Existing
clients upgraded from a version without selections retain access to enabled
YAML backends until you save their first selection. Backend OAuth credentials remain
shared across gateway users. Only give local logins to trusted operators who
may manage those connections.

### Connect OAuth backends

Open `https://mcp.example.com/ui/backends`, sign in, and press **Connect** next to each
OAuth backend (e.g. GitHub MCP). You'll be redirected to the backend's authorization
server once; afterwards the gateway refreshes tokens automatically.

## Configuration

The base configuration lives in [`config.yaml`](config.example.yaml).
Values support `${ENV_VAR}` / `${ENV_VAR:-default}` expansion.

```yaml
server:
  public_url: https://mcp.example.com   # behind your reverse proxy

auth:
  encryption_key: ${MCP_GATEWAY_ENCRYPTION_KEY}   # encrypts secrets at rest
  users:
    - username: admin
      password_hash: "$2b$12$…"          # mcp-gateway hash-password
  access_token_expiry_seconds: 3600
  refresh_token_expiry_seconds: 2592000

storage:
  path: /data/gateway.db                 # SQLite; the only state

backends:
  github:                                # → tools namespaced github_*
    url: https://api.githubcopilot.com/mcp/
    auth:
      type: oauth
      # GitHub's authorization server supports neither CIMD nor DCR, so
      # register a GitHub OAuth App and provide its credentials directly:
      client_id: ${GITHUB_OAUTH_CLIENT_ID}
      client_secret: ${GITHUB_OAUTH_CLIENT_SECRET}
  microsoft-docs:                        # → tools namespaced microsoft-docs_*
    url: https://learn.microsoft.com/api/mcp
    auth: { type: none }
  something-with-a-pat:
    url: https://example.com/mcp
    auth: { type: bearer, token: "${SOME_PAT}" }
```

Use the web editor for live changes or restart after editing YAML.

### Backend auth reference

| type      | fields                          | behaviour                                                            |
| --------- | ------------------------------- | -------------------------------------------------------------------- |
| `none`    | –                               | no credentials sent                                                   |
| `bearer`  | `token`                         | `Authorization: Bearer <token>` on every request                      |
| `headers` | `headers: {Name: value}`        | static headers (API keys etc.)                                        |
| `oauth`   | `scopes`, `prefer_dcr`, `client_id`, `client_secret` | full OAuth client: CIMD → DCR fallback, PKCE, refresh, encrypted store |

For `oauth` backends the gateway hosts its own Client ID Metadata Document at
`<public_url>/oauth/client-metadata.json` and uses it as its client ID whenever the
upstream AS advertises CIMD support (requires an HTTPS `public_url`); otherwise it
falls back to Dynamic Client Registration. If the upstream AS supports neither (e.g.
GitHub's), set `client_id` (and `client_secret`, if the app is confidential) to use a
pre-registered OAuth client instead — CIMD/DCR are skipped entirely.

### Encryption key

`auth.encryption_key` protects everything the gateway stores at rest: registered
OAuth client records and upstream backends' access/refresh tokens (see
[Security](#security) for how). Two ways to supply it:

- **`MCP_GATEWAY_ENCRYPTION_KEY`** (default) — a plain environment variable,
  referenced from `config.yaml` as `${MCP_GATEWAY_ENCRYPTION_KEY}`. Simple, and fine
  for a self-hosted single-admin deployment.
- **`MCP_GATEWAY_ENCRYPTION_KEY_FILE`** — path to a file containing the key,
  e.g. `/run/secrets/encryption_key`. Takes precedence over
  `MCP_GATEWAY_ENCRYPTION_KEY` when set, and `config.yaml` doesn't need any change
  either way. This is the [Docker Compose `secrets:`
  convention](https://docs.docker.com/compose/how-tos/use-secrets/) — it keeps the
  raw key out of `docker inspect` and `docker compose config` output, and is what
  Kubernetes `Secret` volumes, Vault Agent, and most KMS sidecars all expect too.
  `docker-compose.yml` has a commented-out example; switching is a few uncommented
  lines, no rebuild required.

Internally, the key you supply is a **Key Encryption Key (KEK)**: it never encrypts
data directly. On first run the gateway generates a random Data Encryption Key (DEK)
that does the actual encrypting, and stores the DEK wrapped by the KEK. This means
rotating `encryption_key` only has to re-wrap that one small DEK, not re-encrypt the
whole database:

```bash
openssl rand -base64 32 > new-key.txt
mcp-gateway rotate-key -c config.yaml --old-key-file old-key.txt --new-key-file new-key.txt
```

This updates the database in place (an O(1) operation, regardless of how much data
it holds); update `MCP_GATEWAY_ENCRYPTION_KEY`/`MCP_GATEWAY_ENCRYPTION_KEY_FILE` to
`new-key.txt`'s contents and restart the gateway afterwards. If `--old-key-file`
doesn't match the key currently protecting the database, the command fails with an
error and changes nothing.

#### If you lose the key

There is no recovery path — that's what "encrypted" means. Every registered OAuth
client would need to re-register (most do this automatically via DCR/CIMD on next
use) and every OAuth backend would need reconnecting via `/ui/backends`. Back the key
up the way you'd back up any other irreplaceable credential — a password manager, a
sealed secret in your org's vault — not just as a file that only exists on the host
running the gateway.

## Database migrations

Schema changes are managed with [Alembic](https://alembic.sqlalchemy.org/) (migration
scripts live in `src/mcp_gateway/migrations/`). `mcp-gateway run` applies any pending
migrations automatically before the server starts -- this covers both a brand-new
database (created from scratch on first run) and upgrading an older one, so there's
nothing to do for a normal deployment.

If you'd rather apply migrations as an explicit step -- e.g. as part of a deploy
pipeline, or before scaling up multiple replicas against the same database -- run:

```bash
mcp-gateway migrate -c config.yaml
```

This only touches the database (it doesn't start the server) and is safe to run
before *and* after `mcp-gateway run`: migrations are idempotent and tracked in the
database itself (an `alembic_version` table), so applying them twice, or having both
`migrate` and the next `run` see an already-up-to-date database, is a no-op.

## Logging

The gateway logs to stdout/stderr (`docker logs`, `docker compose logs -f`), at `INFO` by
default: startup/shutdown, config summary, login attempts, OAuth authorize/consent/token
issuance, upstream backend connect/disconnect, and backend mount status. `DEBUG` adds
finer-grained detail (client construction, token rotation, CIMD refreshes, storage
housekeeping). No credentials or tokens are ever logged, at any level.

When run with `mcp-gateway run` (including Docker), access logs and rate-limit
warnings show the effective client address first. When available, the log also
shows the socket peer and the following forwarding information.

- Up to 16 valid `X-Forwarded-For` addresses in wire order.
- Cloudflare location fields from `CF-IPCountry`, `CF-IPContinent`, `CF-Region`,
  `CF-Region-Code` and `CF-IPCity`, even without an IP header.
- Addresses from `CF-Connecting-IP`, `CF-Connecting-IPv6`, `CF-Pseudo-IPv4`
  and `True-Client-IP`.

```text
198.51.100.9:0 [peer=10.0.0.2 x-forwarded-for=192.0.2.10,198.51.100.9 cf-connecting-ip=192.0.2.10 cf-ipcountry=FR cf-ipcity="Paris"] - "GET /healthz HTTP/1.1" 200
```

Header values are diagnostic claims and can be spoofed. Only Uvicorn's
`server.trusted_proxy_ips` policy determines whether forwarded addresses
affect the client address used for rate limiting.

Set the level via the `MCP_GATEWAY_LOG_LEVEL` environment variable (`debug`, `info`,
`warning`, `error`, or `critical`):

```bash
# .env (picked up by docker compose)
MCP_GATEWAY_LOG_LEVEL=debug
```

```bash
# or inline
docker compose run --rm -e MCP_GATEWAY_LOG_LEVEL=debug mcp-gateway
```

`docker-compose.yml` already forwards this variable to the container, defaulting to
`info` when unset.

Outside Docker, `--log-level` on `mcp-gateway run` works the same way and takes
precedence over the env var:

```bash
mcp-gateway run -c config.yaml --log-level debug
```

## Endpoints

| Path                                          | Purpose                                        |
| --------------------------------------------- | ---------------------------------------------- |
| `/mcp`                                        | MCP endpoint (Streamable HTTP)                 |
| `/.well-known/oauth-protected-resource[/mcp]` | RFC 9728 protected resource metadata           |
| `/.well-known/oauth-authorization-server`     | RFC 8414 AS metadata (+ OIDC alias)            |
| `/authorize`, `/token`, `/register`, `/revoke`| OAuth 2.1 endpoints (PKCE, DCR, revocation)    |
| `/ui/onboarding`                              | configure sign-in and link an OIDC account     |
| `/auth/oidc/callback`                         | external identity provider callback            |
| `/ui/authorize`                               | login + consent (Svelte 5)                     |
| `/ui/client?grant=…`                          | signed-in client access editor                 |
| `/ui/backends`                                | backend connection status / connect / disconnect |
| `/oauth/client-metadata.json`                 | the gateway's own CIMD document (upstream leg) |
| `/oauth/connect/<backend>`, `/oauth/callback` | upstream OAuth connect flow                    |
| `/healthz`                                    | liveness                                       |

## Security

A quick tour of the primitives in use and what they're for, before the detailed list
below:

- **Secrets at rest** (registered OAuth client records, upstream backends'
  access/refresh tokens) are encrypted with **Fernet** — AES-128-CBC plus
  HMAC-SHA256, authenticated symmetric encryption from Python's well-audited
  `cryptography` package, not hand-rolled crypto. See [Encryption
  key](#encryption-key) for how the key itself is supplied, wrapped (envelope
  encryption), and rotated.
- **Passwords**: local users' passwords are hashed with **bcrypt**
  (`mcp-gateway hash-password`); a passphrase-style `encryption_key` is stretched
  into a Fernet key with **scrypt** (`n=2**17`, current OWASP guidance) plus a random
  per-database salt, rather than used directly.
- **Tokens**: access/refresh tokens and authorization codes are never stored in
  recoverable form — only a **SHA-256 hash** of each, the same way a password would be.
- **Sessions**: browser login sessions are signed cookies (**itsdangerous**), not
  server-side session IDs, but are still revocable — logout records the session in
  SQLite so it stops validating immediately, not just when the cookie expires.

None of this protects a fully compromised gateway process — a key that's *decrypting
and using* secrets on every request necessarily has to be in that process's memory.
What it protects against is the database file leaking *without* the process: a
misdirected backup, a shared volume snapshot, a support bundle.

### Hardening measures

- PKCE (S256) is mandatory; authorization codes are single-use and expire in 5 min.
- Refresh tokens rotate on every use (OAuth 2.1 public-client requirement).
- The consent screen names the client and the exact redirect target, and warns on
  loopback redirects (CIMD localhost-impersonation guidance from the spec).
- Tokens issued to MCP clients are never forwarded to backends, and backend
  credentials never reach MCP clients.
- Sessions are `HttpOnly`, `SameSite=Lax`, `Secure` on HTTPS.
- Login and Dynamic Client Registration (`/register`) are rate-limited per source IP;
  password checks run off the event loop so a flood of attempts can't stall the server.
- Anonymous DCR/CIMD client registrations that never complete an authorization are
  reclaimed after 24h; storage doesn't grow unbounded from unauthenticated `/register` traffic.
- Security headers (CSP, `X-Frame-Options: DENY`, `Referrer-Policy`, `X-Content-Type-Options`)
  are set on every response.
- `X-Forwarded-*` headers are trusted only from `server.trusted_proxy_ips` (default:
  loopback). Set this to your reverse proxy's address if you run one — see
  [Configuration](#configuration).
- No credentials are logged. A decrypt failure caused by a mismatched
  `encryption_key` is logged loudly at startup rather than silently treated as
  missing data — see [Encryption key](#encryption-key).

## Development

```bash
uv venv && uv pip install -e ".[dev]"     # or: pip install -e ".[dev]"
(cd ui && npm install && npm run build)   # build the Svelte UI
pytest                                    # 71 tests incl. full e2e OAuth flows
mcp-gateway run -c config.yaml
```

The test suite spins up real gateways (and a second instance acting as an
OAuth-protected upstream) and drives complete DCR/CIMD + PKCE flows over HTTP.

### Adding a migration

There's no SQLAlchemy ORM layer in this project (see `src/mcp_gateway/storage.py`), so
migrations are plain, hand-written DDL rather than autogenerated from models. Point the
Alembic CLI at a scratch database (`alembic.ini` at the repo root is set up for exactly
this):

```bash
alembic -x db-path=/tmp/dev.db revision -m "describe the change"
```

then edit the generated file under `src/mcp_gateway/migrations/versions/` using
`op.execute(...)` / `op.add_column(...)` etc., following the existing revisions there.
Since the schema was already out in the wild before this project adopted Alembic, a
migration that alters an existing table (unlike `CREATE TABLE IF NOT EXISTS`, which is
always safe to repeat) should guard itself with an existence check -- see
`0002_session_revocation_and_client_ttl.py` for the pattern. Run it against the scratch
database to sanity-check it (`alembic -x db-path=/tmp/dev.db upgrade head`), then add a
regression test in `tests/test_db_migrations.py`.

## Architecture

```mermaid
flowchart TB
    MCPClient["MCP client\n(Claude Code / Claude.ai)"]
    Browser["Browser\n(login / consent / backends UI)"]

    subgraph Frontend["Frontend — ui/ (Svelte 5 + Vite SPA)"]
        UI["Login · Consent · Backend connections"]
    end

    subgraph Backend["Backend — FastAPI + FastMCP (app.py / web.py)"]
        subgraph ClientFacing["Client-facing — oauth_server.py"]
            AS["OAuth 2.1 authorization server\nDCR · CIMD · PKCE · metadata"]
            Consent["Login / consent transaction flow"]
        end

        subgraph Aggregation["Aggregation — gateway.py"]
            Proxy["FastMCP server\nnamespaced tool/resource proxying"]
        end

        subgraph UpstreamLayer["Upstream — upstream.py"]
            BackendClients["Backend clients\nnone · bearer · headers · oauth"]
        end

        subgraph Security["Security"]
            Storage["Encrypted SQLite\n(Fernet, hashed tokens, bcrypt)"]
        end
    end

    Upstream1["GitHub MCP"]
    Upstream2["Microsoft Learn MCP"]
    Upstream3["…more backends"]

    MCPClient -- "/mcp (Streamable HTTP)\nBearer token" --> AS
    Browser -- "/ui/authorize, /ui/backends" --> UI
    UI -- "JSON API" --> Consent
    AS --> Consent
    AS -- "issues/validates tokens" --> Proxy
    Consent -- "clients, sessions" --> Storage
    Proxy -- "routes per backend namespace" --> BackendClients
    BackendClients -- "tokens, client records" --> Storage
    BackendClients -- "own credentials" --> Upstream1
    BackendClients -- "own credentials" --> Upstream2
    BackendClients -- "own credentials" --> Upstream3
```

- `src/mcp_gateway/oauth_server.py` — the client-facing OAuth AS. Builds on the MCP
  SDK's authorization-server handlers and FastMCP's CIMD manager rather than
  hand-rolling protocol code; the gateway adds SQLite persistence, the login/consent
  transaction flow, and token issuance/rotation policy.
- `src/mcp_gateway/upstream.py` — backend clients. OAuth backends use the official
  SDK `OAuthClientProvider` (discovery, CIMD/DCR, refresh) with encrypted SQLite
  token storage and a browser-driven connect flow.
- `src/mcp_gateway/gateway.py` — FastMCP server; each backend is mounted as a live
  proxy under its namespace.
- `src/mcp_gateway/app.py` / `web.py` — FastAPI app: JSON API for the UI, upstream
  callback, CIMD document, static Svelte app; the FastMCP app (MCP endpoint + OAuth
  routes + well-known) is mounted at the root.
- `ui/` — Svelte 5 + Vite SPA (login, consent, backends).

Single-instance by design (SQLite + in-memory connect flows). Runs standalone; put it
behind a reverse proxy of your own if you want TLS termination, and back up one file.
