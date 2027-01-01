<script>
  import { untrack } from 'svelte';

  let { backend, onsave, onclose } = $props();

  const original = untrack(() => backend);
  const savedAuth = original?.auth;

  let dialog = $state(null);
  let name = $state(original?.name ?? '');
  let url = $state(original?.url ?? '');
  let enabled = $state(original?.enabled ?? true);
  let authType = $state(savedAuth?.type ?? 'none');
  let token = $state('');
  let clientId = $state(savedAuth?.client_id ?? '');
  let clientSecret = $state('');
  let clearClientSecret = $state(false);
  let scopes = $state(savedAuth?.scopes?.join(' ') ?? '');
  let preferDcr = $state(savedAuth?.prefer_dcr ?? false);
  let authHeaders = $state(headerGroup(savedAuth?.header_names));
  let extraHeaders = $state(headerGroup(original?.header_names));
  let saving = $state(false);
  let error = $state('');
  let nextHeaderId = 0;

  const urlChanged = $derived(Boolean(original && url.trim() !== original.url));
  const clientIdChanged = $derived(Boolean(savedAuth?.client_id && clientId.trim() !== savedAuth.client_id));
  const needsClientSecretDecision = $derived(urlChanged || clientIdChanged);

  $effect(() => {
    dialog?.showModal();
  });

  function headerGroup(names = []) {
    return { names, replacing: false, rows: [] };
  }

  function newHeader(name = '') {
    return { id: nextHeaderId++, name, value: '' };
  }

  function editHeaders(group) {
    group.replacing = true;
    group.rows = group.names.map((name) => newHeader(name));
  }

  function addHeader(group) {
    group.replacing = true;
    group.rows.push(newHeader());
  }

  function keepHeaders(group) {
    group.replacing = false;
    group.rows = [];
  }

  function collectHeaders(group, label) {
    if (!group.replacing) {
      if (urlChanged && group.names.length) {
        throw new Error(`Replace or remove the saved ${label} for the new URL.`);
      }
      return undefined;
    }

    const entries = group.rows.map((row) => [row.name.trim(), row.value]);
    const distinct = new Set(entries.map(([key]) => key.toLowerCase()));
    if (distinct.size !== entries.length) {
      throw new Error(`Each name in ${label} must be unique.`);
    }
    return Object.fromEntries(entries);
  }

  function configFromForm() {
    const newUrl = url.trim();
    if (!/^https?:\/\/[^/@]+(?:\/|$)/i.test(newUrl) || /[\\?#\s]/.test(newUrl)) {
      throw new Error('Enter an HTTP or HTTPS URL without credentials, a query, or a fragment.');
    }

    const auth = { type: authType };
    if (authType === 'bearer') {
      if (token) {
        auth.token = token;
      } else if (!savedAuth?.has_token || urlChanged) {
        throw new Error('Enter a bearer token.');
      }
    } else if (authType === 'headers') {
      const headers = collectHeaders(authHeaders, 'authentication headers');
      if (!(headers === undefined ? authHeaders.names.length : Object.keys(headers).length)) {
        throw new Error('Add at least one authentication header.');
      }
      auth.headers = headers;
    } else if (authType === 'oauth') {
      auth.client_id = clientId.trim() || null;
      auth.scopes = scopes.trim() ? scopes.trim().split(/\s+/) : null;
      auth.prefer_dcr = preferDcr;
      if (auth.client_id && !clearClientSecret && clientSecret) {
        auth.client_secret = clientSecret;
      } else if (savedAuth?.has_client_secret) {
        if (!auth.client_id || clearClientSecret) {
          auth.client_secret = null;
        } else if (needsClientSecretDecision) {
          throw new Error('Enter a new OAuth client secret or remove the saved secret.');
        }
      }
    }

    return {
      name: name.trim(),
      url: newUrl,
      enabled,
      auth,
      headers: collectHeaders(extraHeaders, 'extra request headers'),
    };
  }

  async function submit(event) {
    event.preventDefault();
    if (saving) return;
    saving = true;
    error = '';
    try {
      await onsave(configFromForm());
    } catch (e) {
      error = e.message;
    } finally {
      saving = false;
    }
  }

  function cancel(event) {
    event.preventDefault();
    if (!saving) onclose();
  }
</script>

{#snippet headerFields(group, label)}
  <fieldset class="headers">
    <legend>{label}</legend>
    {#if group.names.length}
      <p class="hint">
        Saved header names
        {#each group.names as headerName (headerName)}
          <code>{headerName}</code>
        {/each}
      </p>
    {/if}
    {#if group.replacing || !group.names.length}
      {#each group.rows as header (header.id)}
        <div class="header-row">
          <label>
            Name
            <input bind:value={header.name} pattern="[A-Za-z0-9_\-]+" required />
          </label>
          <label>
            Value
            <input type="password" autocomplete="new-password" bind:value={header.value} required />
          </label>
          <button
            class="secondary small"
            type="button"
            aria-label={`Remove ${header.name || 'header'}`}
            onclick={() => (group.rows = group.rows.filter((row) => row.id !== header.id))}
          >
            Remove
          </button>
        </div>
      {/each}
      {#if !group.rows.length && group.replacing && group.names.length}
        <p class="hint">Saved headers will be removed.</p>
      {/if}
      <div class="header-actions">
        <button class="secondary small" type="button" onclick={() => addHeader(group)}>
          Add header
        </button>
        {#if group.replacing && group.names.length && !urlChanged}
          <button class="secondary small" type="button" onclick={() => keepHeaders(group)}>
            Keep saved headers
          </button>
        {/if}
      </div>
    {:else}
      {#if urlChanged}
        <p class="hint">Enter new values or remove these headers before saving the new URL.</p>
      {/if}
      <button class="secondary small" type="button" onclick={() => editHeaders(group)}>
        Replace headers
      </button>
    {/if}
  </fieldset>
{/snippet}

<dialog class="card" bind:this={dialog} aria-labelledby="backend-editor-title" oncancel={cancel}>
  <h2 id="backend-editor-title">{original ? `Edit ${original.name}` : 'Add backend'}</h2>
  <form onsubmit={submit}>
    <fieldset class="fields" disabled={saving}>
      <label for="backend-name">Name</label>
      <input
        id="backend-name"
        bind:value={name}
        readonly={Boolean(original)}
        pattern="[A-Za-z0-9][A-Za-z0-9_\-]{0,63}"
        maxlength="64"
        required
      />
      {#if !original}
        <p class="hint">Used as the prefix for this backend’s tools.</p>
      {/if}

      <label for="backend-url">MCP server URL</label>
      <input id="backend-url" type="url" bind:value={url} placeholder="https://example.com/mcp" required />

      {#if urlChanged}
        <p class="hint">Clients must approve the new URL using gateway_manage_backends.</p>
      {/if}

      <label class="check">
        <input type="checkbox" bind:checked={enabled} />
        Enabled
      </label>

      <label for="backend-auth">Authentication</label>
      <select id="backend-auth" bind:value={authType}>
        <option value="none">None</option>
        <option value="bearer">Bearer token</option>
        <option value="headers">Static headers</option>
        <option value="oauth">OAuth</option>
      </select>

      {#if authType === 'bearer'}
        <label for="backend-token">Bearer token</label>
        <input
          id="backend-token"
          type="password"
          autocomplete="new-password"
          bind:value={token}
          required={!savedAuth?.has_token || urlChanged}
        />
        {#if savedAuth?.has_token}
          <p class="hint">
            {urlChanged ? 'Enter a token for the new URL.' : 'Leave blank to keep the saved token.'}
          </p>
        {/if}
      {:else if authType === 'headers'}
        {@render headerFields(authHeaders, 'Authentication headers')}
      {:else if authType === 'oauth'}
        <label for="backend-scopes">OAuth scopes (optional)</label>
        <input id="backend-scopes" bind:value={scopes} placeholder="Space-separated scopes" />

        <label class="check">
          <input type="checkbox" bind:checked={preferDcr} />
          Prefer dynamic client registration
        </label>

        <label for="backend-client-id">OAuth client ID (optional)</label>
        <input id="backend-client-id" bind:value={clientId} />
        {#if clientId.trim()}
          <label for="backend-client-secret">OAuth client secret (optional)</label>
          <input
            id="backend-client-secret"
            type="password"
            autocomplete="new-password"
            bind:value={clientSecret}
            disabled={clearClientSecret}
          />
          {#if savedAuth?.has_client_secret}
            <p class="hint">
              {needsClientSecretDecision
                ? 'Enter a new secret or remove the saved secret.'
                : 'Leave blank to keep the saved secret.'}
            </p>
            <label class="check">
              <input type="checkbox" bind:checked={clearClientSecret} />
              Remove saved secret
            </label>
          {/if}
        {/if}
        {#if savedAuth?.type === 'oauth'}
          <p class="hint">Changes to the URL, headers, or OAuth settings require reconnecting this backend.</p>
        {/if}
      {/if}

      {@render headerFields(extraHeaders, 'Extra request headers')}
    </fieldset>

    {#if error}
      <p class="error" role="alert">{error}</p>
    {/if}

    <div class="actions">
      <button class="secondary" type="button" disabled={saving} onclick={onclose}>Cancel</button>
      <button class="primary" type="submit" disabled={saving}>
        {saving ? 'Saving…' : 'Save backend'}
      </button>
    </div>
  </form>
</dialog>

<style>
  dialog {
    max-width: 34rem;
    width: calc(100% - 2rem);
    max-height: calc(100% - 2rem);
    color: var(--text);
    overflow-y: auto;
  }

  dialog::backdrop {
    background: rgba(0, 0, 0, 0.45);
  }

  h2 {
    font-size: 1.1rem;
    margin: 0;
    overflow-wrap: anywhere;
  }

  .fields {
    border: 0;
    padding: 0;
    margin: 0;
    min-width: 0;
  }

  select {
    width: 100%;
    padding: 0.55rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    color: var(--text);
    font: inherit;
    font-size: 0.95rem;
  }

  .hint {
    color: var(--muted);
    font-size: 0.8rem;
    margin: 0.35rem 0 0;
    overflow-wrap: anywhere;
  }

  .hint code {
    display: inline-block;
    margin-inline: 0.25rem;
  }

  .check {
    display: flex;
    align-items: center;
    gap: 0.5rem;
  }

  .check input {
    width: auto;
    margin: 0;
  }

  .headers {
    border: 1px solid var(--border);
    border-radius: 8px;
    margin: 1rem 0 0;
    padding: 0.6rem;
    min-width: 0;
  }

  legend {
    color: var(--muted);
    font-size: 0.8rem;
    font-weight: 600;
  }

  .headers .hint {
    margin: 0 0 0.5rem;
  }

  .header-row {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr)) auto;
    align-items: end;
    gap: 0.45rem;
    margin-bottom: 0.6rem;
  }

  .header-row label {
    margin: 0;
  }

  .header-row input {
    display: block;
    margin-top: 0.25rem;
  }

  .header-actions,
  .actions {
    display: flex;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .actions {
    justify-content: flex-end;
    margin-top: 1.25rem;
  }

  .actions .primary {
    width: auto;
    margin-top: 0;
  }

  @media (max-width: 480px) {
    .header-row {
      grid-template-columns: repeat(2, minmax(0, 1fr));
    }

    .header-row button {
      justify-self: start;
    }
  }
</style>
