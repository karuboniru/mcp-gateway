<script>
  import { onMount, tick } from 'svelte';
  import { api } from '../lib/api.js';
  import ApprovalField from '../lib/ApprovalField.svelte';
  import { approvalFieldError, readApprovalForms } from '../lib/approvalForms.js';
  import Login from '../lib/Login.svelte';
  import Logo from '../lib/Logo.svelte';

  const id = new URLSearchParams(window.location.search).get('id');
  const decisions = { accept: 'Response submitted.', decline: 'Decline saved.', cancel: 'Cancellation saved.' };

  let approval = $state(null);
  let forms = $state(null);
  let username = $state(null);
  let loading = $state(true);
  let signingOut = $state(false);
  let sending = $state('');
  let error = $state('');
  let decision = $state('');
  let resultId = $state('');
  const busy = $derived(signingOut || !!sending);
  const expiration = $derived(approval && new Date(approval.expires_at * 1000));

  onMount(() => {
    load();
  });

  function clearRequest() {
    approval = null;
    forms = null;
  }

  function handleError(e) {
    if (e.status === 401) {
      username = null;
      clearRequest();
      error = 'Your session expired. Sign in to review this approval request.';
    } else if (e.status === 404 || e.status === 410) {
      clearRequest();
      error = 'This approval link is unavailable. Check with your agent for the current request.';
    } else if (e.status === 409) {
      clearRequest();
      error = e.message;
    } else {
      error = e.message;
    }
  }

  async function load() {
    error = '';
    loading = true;
    clearRequest();
    try {
      if (!id) {
        error = 'Open the approval link provided by your MCP client.';
        return;
      }
      const me = await api.me();
      username = me.username;
      if (username) {
        approval = await api.approval(id);
        try {
          forms = readApprovalForms(approval.forms);
        } catch {
          forms = null;
        }
      }
    } catch (e) {
      handleError(e);
    } finally {
      loading = false;
    }
  }

  function answers() {
    let invalidField;
    const content = Object.fromEntries(forms.map(({ key, fields }) => {
      const included = fields.filter((field) => field.included);
      for (const field of included) {
        field.error = approvalFieldError(field, field.value);
        if (field.error && !invalidField) invalidField = field;
      }
      return [key, Object.fromEntries(included.map((field) => [field.key, field.value]))];
    }));
    if (invalidField) {
      tick().then(() => document.getElementById(invalidField.id)?.focus());
      return null;
    }
    return content;
  }

  async function decide(action) {
    if (busy || !approval || (action === 'accept' && !forms)) return;
    error = '';
    const content = action === 'accept' ? answers() : {};
    if (content === null) return;
    sending = action;
    try {
      await api.decideApproval(id, action, content);
      resultId = approval.result_id || '';
      clearRequest();
      decision = decisions[action];
    } catch (e) {
      handleError(e);
    } finally {
      sending = '';
    }
  }

  async function logout() {
    signingOut = true;
    error = '';
    try {
      await api.logout();
      username = null;
      decision = '';
      resultId = '';
      clearRequest();
    } catch (e) {
      error = e.message;
    } finally {
      signingOut = false;
    }
  }
</script>

<main class={['card', { wide: !!approval }]}>
  <div class="topbar">
    <div class="brand">
      <Logo size={28} />
      <h1>Tool approval</h1>
    </div>
    {#if username}
      <button class="secondary small" onclick={logout} disabled={loading || busy}>
        Sign out ({username})
      </button>
    {/if}
  </div>

  {#if loading}
    <div class="spinner" role="status">Loading…</div>
  {:else if id && !username}
    <p class="subtitle">Sign in to review the approval request from your MCP client.</p>
    {#if error}<div class="error" role="alert">{error}</div>{/if}
    <Login onLogin={load} />
  {:else if decision}
    <p class="notice" role="status">{decision}</p>
    <p class="guidance">
      The gateway resumes the original tool call automatically. Ask your agent to use
      <code>gateway_approval_result</code> within 10 minutes with the original approval ID
      {#if resultId}<code class="result-id">{resultId}</code>{/if}.
      The agent may get another approval link if the backend requests more information.
    </p>
    {#if error}<div class="error" role="alert">{error}</div>{/if}
  {:else if approval}
    <p class="subtitle">Review this tool call and the information requested by the backend.</p>

    <dl class="kv">
      <div>
        <dt class="k">Client</dt>
        <dd class="v">{approval.client_name || approval.client_id}</dd>
      </div>
      {#if approval.client_name && approval.client_name !== approval.client_id}
        <div><dt class="k">Client ID</dt><dd class="v">{approval.client_id}</dd></div>
      {/if}
      <div><dt class="k">Backend</dt><dd class="v">{approval.backend}</dd></div>
      <div><dt class="k">Tool</dt><dd class="v"><code>{approval.tool}</code></dd></div>
      {#if expiration && Number.isFinite(expiration.valueOf())}
        <div>
          <dt class="k">Expires</dt>
          <dd class="v"><time datetime={expiration.toISOString()}>{expiration.toLocaleString()}</time></dd>
        </div>
      {/if}
    </dl>

    <h2 id="approval-arguments">Tool arguments</h2>
    <!-- svelte-ignore a11y_no_noninteractive_tabindex (The scrollable arguments need keyboard focus.) -->
    <div class="arguments" role="region" aria-labelledby="approval-arguments" tabindex="0">
      <pre>{JSON.stringify(approval.arguments, null, 2)}</pre>
    </div>

    {#if forms === null}
      <p class="warning" role="alert">This request contains an unsupported form. Choose Decline or Cancel.</p>
    {:else if forms.length}
      <p class="warning">Keep passwords, API keys, access tokens, and payment details out of this form.</p>
      <fieldset class="forms" disabled={busy}>
        {#each forms as form (form.key)}
          <section class="requested-form">
            {#if form.message}<h2>{form.message}</h2>{/if}
            {#each form.fields as field, index (field.key)}
              <ApprovalField bind:field={form.fields[index]} />
            {/each}
          </section>
        {/each}
      </fieldset>
    {/if}

    {#if error}<div class="error" role="alert">{error}</div>{/if}
    {#if sending}<p class="muted" role="status">Saving decision…</p>{/if}
    <div class="row actions">
      <button class="secondary" type="button" onclick={() => decide('cancel')} disabled={busy}>Cancel</button>
      <button class="secondary" type="button" onclick={() => decide('decline')} disabled={busy}>Decline</button>
      <button class="primary" type="button" onclick={() => decide('accept')} disabled={busy || forms === null}>
        Submit response
      </button>
    </div>
  {:else if error}
    <div class="error" role="alert">{error}</div>
  {/if}
</main>

<style>
  h2 {
    margin: 0 0 0.55rem;
    font-size: 0.95rem;
    overflow-wrap: anywhere;
  }

  .kv .k {
    min-width: 4rem;
  }

  .kv .v {
    margin: 0;
    word-break: normal;
    overflow-wrap: anywhere;
  }

  .arguments {
    max-height: 18rem;
    overflow: auto;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
  }

  pre {
    margin: 0;
    padding: 0.65rem 0.8rem;
    font-size: 0.85rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  .forms {
    margin: 0;
    padding: 0;
    border: 0;
    min-width: 0;
  }

  .requested-form {
    border-top: 1px solid var(--border);
    margin-top: 1rem;
    padding-top: 0.9rem;
  }

  .requested-form h2 {
    white-space: pre-wrap;
  }

  .guidance {
    font-size: 0.9rem;
    overflow-wrap: anywhere;
  }

  .result-id {
    font-size: 0.85em;
  }

  .actions {
    margin-top: 1.4rem;
    flex-wrap: wrap;
    gap: 0.5rem;
  }

  .actions button {
    width: auto;
    margin-top: 0;
    padding-inline: 0.8rem;
  }
</style>
