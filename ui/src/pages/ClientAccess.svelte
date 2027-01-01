<script>
  import { api } from '../lib/api.js';
  import BackendSelection from '../lib/BackendSelection.svelte';
  import Login from '../lib/Login.svelte';
  import Logo from '../lib/Logo.svelte';

  const grant = new URLSearchParams(window.location.search).get('grant');
  const invalidLink = 'Open a fresh client access link from your MCP client.';

  let client = $state(null);
  let username = $state(null);
  let selectedBackends = $state([]);
  let loading = $state(true);
  let saving = $state(false);
  let signingOut = $state(false);
  let error = $state('');
  let notice = $state('');
  const busy = $derived(saving || signingOut);

  $effect(() => {
    load();
  });

  async function load() {
    loading = true;
    error = '';
    try {
      if (!grant) {
        error = invalidLink;
        return;
      }
      const me = await api.me();
      username = me.username;
      if (username) {
        client = await api.client(grant);
        selectedBackends = client.selected_backends;
      }
    } catch (e) {
      handleError(e);
    } finally {
      loading = false;
    }
  }

  function handleError(e) {
    if (e.status === 401) {
      username = null;
      client = null;
      error = 'Your session expired. Sign in to manage client access.';
    } else if (e.status === 404) {
      client = null;
      error = invalidLink;
    } else {
      error = e.message;
    }
  }

  async function save(event) {
    event.preventDefault();
    saving = true;
    error = '';
    notice = '';
    try {
      await api.updateClient(grant, selectedBackends);
      notice = 'Client access saved.';
    } catch (e) {
      handleError(e);
    } finally {
      saving = false;
    }
  }

  async function logout() {
    signingOut = true;
    error = '';
    notice = '';
    try {
      await api.logout();
      username = null;
      client = null;
      selectedBackends = [];
    } catch (e) {
      error = e.message;
    } finally {
      signingOut = false;
    }
  }
</script>

<div class="card">
  <div class="topbar">
    <div class="brand">
      <Logo size={28} />
      <h1>Client access</h1>
    </div>
    {#if username}
      <button class="secondary small" onclick={logout} disabled={loading || busy}>
        Sign out ({username})
      </button>
    {/if}
  </div>

  {#if loading}
    <div class="spinner" role="status">Loading…</div>
  {:else}
    {#if error}
      <div class="error" role="alert">{error}</div>
    {/if}
    {#if grant && !username}
      <p class="subtitle">Sign in to manage which backends your MCP client can use.</p>
      <Login onLogin={load} />
    {:else if client}
      <p>
        Choose which MCP backends <strong>{client.client_name || client.client_id}</strong> can
        use on your behalf.
      </p>
      {#if client.client_name}
        <p class="client-id muted">{client.client_id}</p>
      {/if}
      <form onsubmit={save} onchange={() => (notice = '')}>
        <BackendSelection
          backends={client.backends}
          bind:selected={selectedBackends}
          disabled={busy}
        />
        {#if notice}
          <div class="notice" role="status">{notice}</div>
        {/if}
        <button class="primary" type="submit" disabled={busy}>
          {saving ? 'Saving…' : 'Save access'}
        </button>
      </form>
    {/if}

    <p class="connections"><a href="/ui/backends">Manage backend connections</a></p>
  {/if}
</div>

<style>
  .client-id {
    overflow-wrap: anywhere;
  }

  .connections {
    margin: 1.25rem 0 0;
    font-size: 0.85rem;
  }

  .connections a {
    color: var(--accent);
  }
</style>
