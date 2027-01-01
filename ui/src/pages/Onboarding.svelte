<script>
  import { onMount } from 'svelte';
  import { api } from '../lib/api.js';
  import { oidcApi } from '../lib/oidcApi.js';
  import Login from '../lib/Login.svelte';
  import Logo from '../lib/Logo.svelte';

  let username = $state(null);
  let status = $state(null);
  let loading = $state(true);
  let action = $state('');
  let editing = $state(false);
  let error = $state('');
  let notice = $state('');
  let issuer = $state('');
  let clientId = $state('');
  let clientSecret = $state('');
  let callbackField = $state();
  let copyMessage = $state('');

  const provider = $derived(status?.provider);
  const busy = $derived(!!action);

  onMount(() => {
    open();
  });

  async function open() {
    const url = new URL(window.location.href);
    const callbackError = url.searchParams.get('error');
    const linked = url.searchParams.get('linked');
    if (callbackError !== null || linked !== null) {
      url.searchParams.delete('error');
      url.searchParams.delete('linked');
      window.history.replaceState(window.history.state, '', url);
    }

    await load();
    if (callbackError && !error) error = callbackError;
    if (linked === '1' && status?.linked) notice = 'Your identity provider account is linked.';
  }

  async function load() {
    error = '';
    loading = true;
    try {
      const [me, oidcStatus] = await Promise.all([api.me(), oidcApi.status()]);
      username = me.username;
      status = oidcStatus;
    } catch (e) {
      status = null;
      error = e.message;
    } finally {
      loading = false;
    }
  }

  function editProvider() {
    issuer = provider?.issuer ?? '';
    clientId = provider?.client_id ?? '';
    clientSecret = '';
    editing = true;
    error = '';
    notice = '';
  }

  function closeEditor() {
    editing = false;
    issuer = '';
    clientId = '';
    clientSecret = '';
    copyMessage = '';
  }

  async function run(name, operation) {
    action = name;
    error = '';
    notice = '';
    try {
      await operation();
    } catch (e) {
      if (e.status === 401 || e.status === 403) await load();
      error = e.message;
      action = '';
      return;
    }
    if (name !== 'link') action = '';
  }

  function saveProvider(event) {
    event.preventDefault();
    const config = { issuer: issuer.trim(), client_id: clientId.trim(), client_secret: clientSecret };
    if (
      provider &&
      (config.issuer !== provider.issuer || config.client_id !== provider.client_id) &&
      !window.confirm('Changing the issuer or client ID removes all existing account links. Save changes?')
    ) return;

    return run('save', async () => {
      await oidcApi.saveProvider(config);
      closeEditor();
      status = await oidcApi.status();
      notice = 'Identity provider saved.';
    });
  }

  function removeProvider() {
    if (!window.confirm('Remove this identity provider and all its account links?')) return;
    return run('remove', async () => {
      await oidcApi.removeProvider();
      closeEditor();
      status = await oidcApi.status();
      notice = 'Identity provider removed.';
    });
  }

  function linkAccount() {
    return run('link', async () => {
      const { authorize_url } = await oidcApi.link();
      window.location.assign(authorize_url);
    });
  }

  function unlinkAccount() {
    if (!window.confirm('Unlink the identity provider from your local account?')) return;
    return run('unlink', async () => {
      await oidcApi.unlink();
      status = await oidcApi.status();
      notice = 'Identity provider account unlinked.';
    });
  }

  function logout() {
    return run('logout', async () => {
      await api.logout();
      closeEditor();
      await load();
    });
  }

  async function copyCallback() {
    try {
      await navigator.clipboard.writeText(status.callback_url);
      copyMessage = 'Callback URL copied.';
    } catch {
      callbackField?.select();
      copyMessage = 'Copy the selected callback URL.';
    }
  }
</script>

<svelte:window onpageshow={(event) => { if (event.persisted && action === 'link') action = ''; }} />

<main class="card wide onboarding">
  <header>
    <div class="topbar">
      <div class="brand">
        <Logo size={34} />
        <h1>Gateway sign-in setup</h1>
      </div>
      {#if username}
        <button class="secondary small" type="button" onclick={logout} disabled={busy || loading}>
          {action === 'logout' ? 'Signing out…' : `Sign out (${username})`}
        </button>
      {/if}
    </div>
    <p class="subtitle">Connect an OpenID Connect identity provider or keep using local sign-in.</p>
  </header>

  {#if loading}
    <div class="spinner" role="status">Loading sign-in setup…</div>
  {:else}
    {#if error}<div class="error" role="alert">{error}</div>{/if}
    {#if notice}<div class="notice" role="status">{notice}</div>{/if}

    {#if !status}
      <button class="secondary small retry" type="button" onclick={load}>Retry</button>
    {:else if !username}
      <section class="setup-section" aria-labelledby="local-sign-in">
        <h2 id="local-sign-in">Sign in with your local account</h2>
        <p class="muted">Use your existing gateway credentials to configure a provider or link your account.</p>
        <Login onLogin={load} allowOidc={false} />
      </section>
    {:else}
      {#if !status.local_session}
        <p class="local-required">To change this setup, sign out and sign in with your local gateway credentials.</p>
      {/if}

      <section class="setup-section" aria-labelledby="provider-heading">
        <h2 id="provider-heading">Identity provider</h2>
        {#if provider && !editing}
          <dl class="provider-details">
            <div><dt>Issuer URL</dt><dd>{provider.issuer}</dd></div>
            <div><dt>Client ID</dt><dd>{provider.client_id}</dd></div>
          </dl>
          {#if status.local_session}
            <div class="actions">
              <button class="secondary small" type="button" onclick={editProvider} disabled={busy}>
                Edit provider
              </button>
              <button class="secondary small" type="button" onclick={removeProvider} disabled={busy}>
                {action === 'remove' ? 'Removing…' : 'Remove provider'}
              </button>
            </div>
          {/if}
        {:else if status.local_session}
          <p class="muted">Register a web application with your identity provider using this callback URL.</p>
          <label for="oidc-callback-url">Callback URL</label>
          <div class="callback">
            <input id="oidc-callback-url" bind:this={callbackField} value={status.callback_url} readonly />
            <button class="secondary small" type="button" onclick={copyCallback} aria-label="Copy callback URL">
              Copy
            </button>
          </div>
          {#if copyMessage}<p class="muted copy-message" role="status">{copyMessage}</p>{/if}

          <form onsubmit={saveProvider}>
            <fieldset disabled={busy}>
              <label for="oidc-issuer">Issuer URL</label>
              <input id="oidc-issuer" type="url" bind:value={issuer} spellcheck="false" required />

              <label for="oidc-client-id">Client ID</label>
              <input id="oidc-client-id" bind:value={clientId} spellcheck="false" required />

              <label for="oidc-client-secret">Client secret</label>
              <input id="oidc-client-secret" type="password" bind:value={clientSecret} autocomplete="off" required />

              <div class="actions form-actions">
                <button class="primary" type="submit">
                  {action === 'save' ? 'Saving…' : 'Save provider'}
                </button>
                {#if editing}
                  <button class="secondary" type="button" onclick={closeEditor}>Cancel</button>
                {/if}
              </div>
            </fieldset>
          </form>
        {:else}
          <p class="muted">No identity provider is configured.</p>
        {/if}
      </section>

      {#if provider}
        <section class="setup-section" aria-labelledby="account-heading">
          <h2 id="account-heading">Your account</h2>
          {#if status.linked}
            <p class="muted">You can sign in with the identity provider as <strong>{username}</strong>.</p>
            {#if status.local_session}
              <button class="secondary small" type="button" onclick={unlinkAccount} disabled={busy}>
                {action === 'unlink' ? 'Unlinking…' : 'Unlink account'}
              </button>
            {/if}
          {:else}
            <p class="muted">
              Link your identity provider account to sign in as <strong>{username}</strong>.
            </p>
            {#if status.local_session}
              <button class="primary link-account" type="button" onclick={linkAccount} disabled={busy || editing}>
                {action === 'link' ? 'Opening identity provider…' : 'Link account'}
              </button>
            {/if}
          {/if}
        </section>
      {/if}
    {/if}

    <footer>
      <a href="/ui/backends">{status?.enabled ? 'Go to backends' : 'Continue with local sign-in'}</a>
    </footer>
  {/if}
</main>

<style>
  .onboarding header .subtitle {
    margin: 0.6rem 0 0;
  }

  .setup-section {
    border-top: 1px solid var(--border);
    margin-top: 1.5rem;
    padding-top: 1.35rem;
  }

  h2 {
    margin: 0;
    font-size: 1rem;
  }

  .setup-section > p {
    margin: 0.5rem 0 0.85rem;
    line-height: 1.5;
  }

  .callback,
  .actions {
    display: flex;
    gap: 0.6rem;
  }

  .callback input {
    min-width: 0;
  }

  .actions {
    flex-wrap: wrap;
  }

  .form-actions,
  .retry {
    margin-top: 1.15rem;
  }

  .form-actions .primary,
  .link-account {
    width: auto;
    margin-top: 0;
  }

  .setup-section .copy-message {
    margin: 0.4rem 0 0;
  }

  fieldset {
    padding: 0;
    margin: 0;
    border: 0;
  }

  .provider-details {
    margin: 0.9rem 0;
    padding: 0.15rem 0.75rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    font-size: 0.85rem;
  }

  .provider-details > div {
    display: grid;
    grid-template-columns: 4.8rem minmax(0, 1fr);
    gap: 0.5rem;
    padding: 0.55rem 0;
  }

  .provider-details > div + div {
    border-top: 1px solid var(--border);
  }

  dt {
    color: var(--muted);
  }

  dd {
    margin: 0;
    overflow-wrap: anywhere;
  }

  .local-required {
    margin: 1.2rem 0 0;
    color: var(--muted);
    font-size: 0.85rem;
  }

  footer {
    margin-top: 1.5rem;
    font-size: 0.85rem;
  }

  footer a {
    color: var(--accent);
  }
</style>
