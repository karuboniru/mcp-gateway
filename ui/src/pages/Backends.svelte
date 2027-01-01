<script>
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';
  import { backendApi } from '../lib/backendApi.js';
  import BackendEditor from '../lib/BackendEditor.svelte';
  import Login from '../lib/Login.svelte';
  import Logo from '../lib/Logo.svelte';
  import Banner from '../lib/Banner.svelte';
  import ConnectionTestModal from '../lib/ConnectionTestModal.svelte';

  const params = new URLSearchParams(window.location.search);
  const expiryFormat = new Intl.DateTimeFormat(undefined, { dateStyle: 'medium', timeStyle: 'short' });
  const expiryWarningSeconds = 5 * 60;

  let username = $state(null);
  let backends = $state([]);
  let now = $state(Date.now() / 1000);
  let loading = $state(true);
  // Only the current attempt may navigate away from the editor or display an error.
  let connecting = $state.raw(null);
  // Name of the backend whose connection-test modal is open, if any.
  let testing = $state(null);
  let editor = $state(null);
  let pending = $state(null);
  let signingOut = $state(false);
  let error = $state(params.get('error') || '');
  let notice = $state(
    params.get('connected') ? `Backend "${params.get('connected')}" connected successfully.` : ''
  );

  // The error/connected params only ever come from the one-shot redirect
  // the backend issues from /oauth/callback (the browser returning from the
  // upstream authorization server, which can't be a fetch); once shown, drop
  // them so a reload or share of the URL doesn't replay a stale banner.
  if (params.has('error') || params.has('connected')) {
    params.delete('error');
    params.delete('connected');
    replaceQuery(params);
  }

  function replaceQuery(query) {
    const url = new URL(window.location.href);
    url.search = query.toString();
    window.history.replaceState(window.history.state, '', url);
  }

  $effect(() => {
    init();
  });

  onMount(() => {
    const timer = setInterval(() => (now = Date.now() / 1000), 1000);
    return () => clearInterval(timer);
  });

  async function init() {
    try {
      const me = await api.me();
      username = me.username;
      if (username) {
        await loadBackends();
      }
    } catch (e) {
      error = e.message;
    } finally {
      loading = false;
    }
  }

  async function refresh() {
    backends = await api.backends();
  }

  async function loadBackends() {
    await refresh();
    const query = new URLSearchParams(window.location.search);
    const next = query.get('login_next');
    if (next?.startsWith('connect:')) {
      query.delete('login_next');
      replaceQuery(query);
      await connect(next.slice('connect:'.length));
    }
  }

  async function onLogin(name) {
    username = name;
    loading = true;
    try {
      await loadBackends();
    } catch (e) {
      error = e.message;
    } finally {
      loading = false;
    }
  }

  function disconnect(name) {
    if (!confirm(`Remove stored credentials for "${name}"?`)) return;
    return changeBackend(
      name,
      () => api.disconnect(name),
      `Backend "${name}" disconnected.`,
    );
  }

  async function connect(name) {
    error = '';
    const attempt = { name };
    connecting = attempt;
    try {
      const { authorize_url } = await api.connect(name);
      if (connecting !== attempt) return;
      // Success leaves the page via a real navigation to the upstream
      // authorization server; failure stays put and shows a dismissible
      // banner instead of round-tripping through a server redirect.
      window.location.href = authorize_url;
    } catch (e) {
      if (connecting !== attempt) return;
      connecting = null;
      if (e.status === 401) {
        window.location.href = `/ui/backends?login_next=connect:${encodeURIComponent(name)}`;
        return;
      }
      error = e.message;
    }
  }

  async function logout() {
    connecting = null;
    signingOut = true;
    error = '';
    try {
      await api.logout();
      username = null;
      backends = [];
      notice = '';
    } catch (e) {
      error = e.message;
    } finally {
      signingOut = false;
    }
  }

  async function finishChange(message) {
    notice = message;
    try {
      await refresh();
    } catch (e) {
      error = `Backend list could not be refreshed. ${e.message}`;
    }
  }

  async function saveBackend(config) {
    pending = config.name;
    error = '';
    notice = '';
    const existing = editor.backend;
    try {
      if (existing) {
        await backendApi.update(existing.name, config);
      } else {
        await backendApi.create(config);
      }
      editor = null;
      await finishChange(
        existing ? `Backend "${config.name}" updated.` : `Backend "${config.name}" added.`,
      );
    } finally {
      pending = null;
    }
  }

  async function changeBackend(name, action, message) {
    if (connecting?.name === name) connecting = null;
    pending = name;
    error = '';
    notice = '';
    try {
      await action();
      await finishChange(message);
    } catch (e) {
      error = e.message;
    } finally {
      pending = null;
    }
  }

  function toggleBackend(backend) {
    const enabled = !backend.enabled;
    return changeBackend(
      backend.name,
      () => backendApi.setEnabled(backend.name, enabled),
      `Backend "${backend.name}" ${enabled ? 'enabled' : 'disabled'}.`,
    );
  }

  function deleteBackend(name) {
    if (!confirm(`Delete backend "${name}" and its stored credentials?`)) return;
    return changeBackend(name, () => backendApi.remove(name), `Backend "${name}" deleted.`);
  }

  function authLabel(b) {
    if (b.auth_type === 'oauth') return b.registration ? `oauth (${b.registration})` : 'oauth';
    return b.auth_type;
  }

  function oauthExpiry(backend, currentTime) {
    if (!backend.enabled || !backend.connected || backend.auth_type !== 'oauth') return null;
    if (!Number.isFinite(backend.expires_at)) return 'unknown';
    const remaining = backend.expires_at - currentTime;
    if (remaining <= 0) return 'expired';
    return remaining <= expiryWarningSeconds ? 'soon' : 'valid';
  }

  function isGoogleBackend(backend) {
    try {
      return /(^|\.)(google\.com|googleapis\.com)\.?$/i.test(new URL(backend.url).hostname);
    } catch {
      return false;
    }
  }
</script>

<div class="card wide">
  {#if loading}
    <div class="spinner">Loading…</div>
  {:else if !username}
    <div class="login-header">
      <div>
        <h1>MCP Gateway</h1>
        <p class="subtitle">Sign in to manage backend connections.</p>
      </div>
      <Logo size={76} />
    </div>
    {#if error}
      <Banner kind="error" onclose={() => (error = '')}>{error}</Banner>
    {/if}
    <Login {onLogin} />
  {:else}
    <div class="topbar">
      <div class="brand">
        <Logo size={28} />
        <h1>Backends</h1>
      </div>
      <button class="secondary small" disabled={signingOut || pending !== null} onclick={logout}>
        Sign out ({username})
      </button>
    </div>
    <p class="subtitle">
      Manage upstream MCP servers and connect those that use OAuth.
    </p>
    <div class="toolbar">
      <button
        class="primary small"
        disabled={signingOut || pending !== null}
        onclick={() => (editor = { backend: null })}
      >
        Add backend
      </button>
      <a href="/ui/onboarding">Set up OIDC sign-in</a>
    </div>

    {#if notice}
      <Banner kind="notice" onclose={() => (notice = '')}>{notice}</Banner>
    {/if}
    {#if error}
      <Banner kind="error" onclose={() => (error = '')}>{error}</Banner>
    {/if}

    {#if backends.length === 0}
      <p class="muted">No backends configured.</p>
    {:else}
      <p class="muted">
        To share a new backend with an existing MCP client, select it from the link returned by
        <code>gateway_manage_backends</code>.
      </p>
    {/if}

    <div>
      {#each backends as b (b.name)}
        {@const expiry = oauthExpiry(b, now)}
        <div class="backend">
          <div class="info">
            <div class="name">
              {b.name}
              <span class="badge plain">{authLabel(b)}</span>
              {#if b.source === 'yaml'}
                <span class="badge plain">Managed in YAML</span>
              {/if}
              {#if !b.enabled}
                <span class="badge plain">disabled</span>
              {:else if expiry === 'expired'}
                <span class="badge pending">token expired</span>
              {:else if expiry === 'soon'}
                <span class="badge pending">token expiring soon</span>
              {:else if b.connected}
                <span class="badge ok">connected</span>
              {:else}
                <span class="badge pending">not connected</span>
              {/if}
            </div>
            <div class="url">{b.url}</div>
            {#if expiry}
              <div class="oauth-status muted">
                {#if expiry === 'unknown'}
                  Token expiry unknown.
                {:else if expiry !== 'expired'}
                  Token expires {expiryFormat.format(b.expires_at * 1000)}.
                {/if}
                {#if b.has_refresh_token}
                  Automatic renewal available.
                {:else if isGoogleBackend(b)}
                  No refresh token. Reconnect and approve Google’s consent screen to request automatic renewal.
                {:else if expiry === 'expired'}
                  Reconnect to restore access.
                {:else if expiry === 'unknown'}
                  No refresh token. Reconnect if access stops working.
                {:else}
                  Reconnect when the token expires.
                {/if}
              </div>
            {/if}
          </div>
          <div class="row">
            {#if b.enabled}
              {#if b.auth_type === 'oauth'}
                {#if b.connected}
                  <button
                    class="secondary small"
                    disabled={connecting?.name === b.name || pending !== null || signingOut}
                    onclick={() => disconnect(b.name)}
                  >
                    Disconnect
                  </button>
                  <button
                    class="secondary small"
                    disabled={connecting?.name === b.name || pending !== null || signingOut}
                    onclick={() => connect(b.name)}
                  >
                    {#if connecting?.name === b.name}<span class="spinner-icon"></span>Reconnecting…{:else}Reconnect{/if}
                  </button>
                {:else}
                  <button
                    class="primary small"
                    style="margin-top: 0; width: auto"
                    disabled={connecting?.name === b.name || pending !== null || signingOut}
                    onclick={() => connect(b.name)}
                  >
                    {#if connecting?.name === b.name}<span class="spinner-icon"></span>Connecting…{:else}Connect{/if}
                  </button>
                {/if}
              {/if}
              <button
                class="secondary small"
                disabled={pending !== null || signingOut}
                onclick={() => (testing = b.name)}
              >
                Test connection
              </button>
            {/if}
            {#if b.source === 'web'}
              <button
                class="secondary small"
                aria-label={`Edit ${b.name}`}
                disabled={pending !== null || signingOut}
                onclick={() => {
                  if (connecting?.name === b.name) connecting = null;
                  editor = { backend: b };
                }}
              >
                Edit
              </button>
              <button
                class="secondary small"
                aria-label={`${b.enabled ? 'Disable' : 'Enable'} ${b.name}`}
                disabled={pending !== null || signingOut}
                onclick={() => toggleBackend(b)}
              >
                {b.enabled ? 'Disable' : 'Enable'}
              </button>
              <button
                class="secondary small delete"
                aria-label={`Delete ${b.name}`}
                disabled={pending !== null || signingOut}
                onclick={() => deleteBackend(b.name)}
              >
                Delete
              </button>
            {/if}
          </div>
        </div>
      {/each}
    </div>

    {#if editor}
      <BackendEditor backend={editor.backend} onsave={saveBackend} onclose={() => (editor = null)} />
    {/if}
    {#if testing}
      <ConnectionTestModal name={testing} onclose={() => (testing = null)} />
    {/if}
  {/if}
</div>

<style>
  .toolbar {
    display: flex;
    flex-wrap: wrap;
    align-items: center;
    gap: 0.75rem 1rem;
    margin-bottom: 1rem;
  }

  .toolbar .primary {
    width: auto;
    margin-top: 0;
  }

  .toolbar a {
    color: var(--accent);
    font-size: 0.85rem;
  }

  .oauth-status {
    margin-top: 0.25rem;
  }

  button.delete {
    color: var(--danger);
  }
</style>
