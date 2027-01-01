<script>
  import { formatExamples } from './approvalForms.js';

  let { field = $bindable() } = $props();

  const descriptionId = $derived(`${field.id}-description`);
  const errorId = $derived(`${field.id}-error`);
  const describedBy = $derived([field.schema.description && descriptionId, field.error && errorId]
    .filter(Boolean).join(' ') || undefined);

  function toggleChoice(value, checked) {
    field.value = checked ? [...field.value, value] : field.value.filter((item) => item !== value);
    field.error = '';
  }
</script>

<fieldset aria-describedby={describedBy}>
  <legend>
    {field.label}
    {#if field.required}<span class="muted">(required)</span>{/if}
  </legend>

  {#if field.schema.description}
    <p class="muted description" id={descriptionId}>{field.schema.description}</p>
  {/if}

  {#if !field.required}
    <label class="check">
      <input type="checkbox" bind:checked={field.included} onchange={() => (field.error = '')} />
      Include this optional field
    </label>
  {/if}

  {#if field.included}
    {#if field.kind === 'array'}
      {#each field.choices as choice, index (choice.value)}
        <label class="check">
          <input
            id={index === 0 ? field.id : undefined}
            type="checkbox"
            checked={field.value.includes(choice.value)}
            onchange={(event) => toggleChoice(choice.value, event.currentTarget.checked)}
            aria-describedby={describedBy}
            aria-invalid={!!field.error}
          />
          {choice.label}
        </label>
      {/each}
    {:else if field.choices}
      <select
        id={field.id}
        aria-label={field.label}
        aria-describedby={describedBy}
        aria-invalid={!!field.error}
        aria-required={field.required}
        bind:value={field.value}
        onchange={() => (field.error = '')}
      >
        <option value={undefined}>Choose an option</option>
        {#each field.choices as choice (choice.value)}
          <option value={choice.value}>{choice.label}</option>
        {/each}
      </select>
    {:else if field.kind === 'string'}
      <textarea
        id={field.id}
        aria-label={field.label}
        aria-describedby={describedBy}
        aria-invalid={!!field.error}
        aria-required={field.required}
        rows={2}
        autocomplete="off"
        placeholder={formatExamples[field.schema.format]}
        bind:value={field.value}
        oninput={() => (field.error = '')}
      ></textarea>
    {:else}
      <input
        id={field.id}
        aria-label={field.label}
        aria-describedby={describedBy}
        aria-invalid={!!field.error}
        aria-required={field.required}
        type="number"
        step={field.kind === 'integer' ? 1 : 'any'}
        min={field.schema.minimum}
        max={field.schema.maximum}
        bind:value={field.value}
        oninput={() => (field.error = '')}
      />
    {/if}
  {/if}

  {#if field.error}
    <p class="field-error" id={errorId}>{field.error}</p>
  {/if}
</fieldset>

<style>
  fieldset {
    border: 0;
    padding: 0;
    margin: 1rem 0 0;
    min-width: 0;
  }

  legend {
    padding: 0;
    margin-bottom: 0.25rem;
    font-size: 0.9rem;
    font-weight: 600;
    overflow-wrap: anywhere;
  }

  legend span {
    font-size: 0.75rem;
    font-weight: 400;
  }

  .description {
    margin: 0 0 0.4rem;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }

  select,
  textarea {
    width: 100%;
    padding: 0.55rem 0.7rem;
    border: 1px solid var(--border);
    border-radius: 8px;
    background: var(--bg);
    color: var(--text);
    font: inherit;
    font-size: 0.95rem;
  }

  textarea {
    display: block;
    resize: vertical;
  }

  .check {
    display: flex;
    align-items: flex-start;
    gap: 0.5rem;
    font-size: 0.875rem;
    font-weight: 400;
    color: var(--text);
    margin: 0 0 0.45rem;
    overflow-wrap: anywhere;
  }

  .check input {
    width: auto;
    flex-shrink: 0;
    margin: 0.2rem 0 0;
    accent-color: var(--accent);
  }

  .field-error {
    margin: 0.35rem 0 0;
    color: var(--danger);
    font-size: 0.8rem;
  }
</style>
