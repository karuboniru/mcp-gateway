<script>
  let { backends, selected = $bindable(), disabled = false } = $props();
</script>

<fieldset {disabled}>
  <legend>Allowed backends</legend>
  {#if backends.length}
    {#each backends as name (name)}
      <label>
        <input type="checkbox" value={name} bind:group={selected} />
        <span>{name}</span>
      </label>
    {/each}
  {:else}
    <div class="muted">No backends are available.</div>
  {/if}
</fieldset>

<style>
  fieldset {
    min-width: 0;
    margin: 1rem 0 0;
    padding: 0.4rem 0.8rem 0.6rem;
    border: 1px solid var(--border);
    border-radius: 8px;
  }

  legend {
    padding: 0 0.3rem;
    font-size: 0.85rem;
    font-weight: 600;
  }

  label {
    display: flex;
    align-items: center;
    gap: 0.6rem;
    margin: 0;
    padding: 0.35rem 0;
    color: var(--text);
    font-size: 0.9rem;
    font-weight: 400;
    overflow-wrap: anywhere;
  }

  input {
    flex-shrink: 0;
    width: 1rem;
    height: 1rem;
    margin: 0;
    accent-color: var(--accent);
  }
</style>
