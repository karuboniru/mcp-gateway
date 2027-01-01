<script>
  import { onMount } from 'svelte';
  import { api } from './api.js';
  import { oidcApi } from './oidcApi.js';

  let { onLogin, allowOidc = true } = $props();

  let username = $state('');
  let password = $state('');
  let error = $state('');
  let busy = $state(false);
  let oidcEnabled = $state(false);
  let redirecting = $state(false);

  onMount(() => {
    if (!allowOidc) return;
    const url = new URL(window.location.href);
    const callbackError = url.searchParams.get('oidc_error');
    if (callbackError !== null) {
      error = callbackError;
      url.searchParams.delete('oidc_error');
      window.history.replaceState(window.history.state, '', url);
    }
    oidcApi.status()
      .then((status) => (oidcEnabled = status.enabled))
      .catch(() => {
        // Local sign-in is available even if provider status cannot be loaded.
      });
  });

  async function signInWithProvider() {
    error = '';
    redirecting = true;
    try {
      const { pathname, search } = window.location;
      const { authorize_url } = await oidcApi.login(pathname + search);
      window.location.assign(authorize_url);
    } catch (e) {
      error = e.message;
      redirecting = false;
    }
  }

  async function submit(event) {
    event.preventDefault();
    if (busy || redirecting) return;
    error = '';
    busy = true;
    try {
      const result = await api.login(username, password);
      onLogin(result.username);
    } catch (e) {
      error = e.message;
    } finally {
      busy = false;
    }
  }
</script>

<svelte:window onpageshow={(event) => { if (event.persisted) redirecting = false; }} />

{#if oidcEnabled}
  <button
    class="secondary provider"
    type="button"
    onclick={signInWithProvider}
    disabled={busy || redirecting}
  >
    {redirecting ? 'Opening identity provider…' : 'Sign in with identity provider'}
  </button>
  <p class="divider">or use your local account</p>
{/if}

<form onsubmit={submit}>
  <label for="username">Username</label>
  <input id="username" bind:value={username} autocomplete="username" required />

  <label for="password">Password</label>
  <input
    id="password"
    type="password"
    bind:value={password}
    autocomplete="current-password"
    required
  />

  {#if error}
    <div class="error" role="alert">{error}</div>
  {/if}

  <button class="primary" type="submit" disabled={busy || redirecting}>
    {busy ? 'Signing in…' : 'Sign in'}
  </button>
</form>

<style>
  .provider {
    width: 100%;
    color: var(--text);
  }

  .divider {
    display: flex;
    align-items: center;
    gap: 0.65rem;
    margin: 1rem 0 0;
    color: var(--muted);
    font-size: 0.8rem;
  }

  .divider::before,
  .divider::after {
    content: '';
    flex: 1;
    border-top: 1px solid var(--border);
  }
</style>
