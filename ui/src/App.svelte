<script>
  import Authorize from './pages/Authorize.svelte';
  import Backends from './pages/Backends.svelte';
  import ClientAccess from './pages/ClientAccess.svelte';

  // Tiny path-based router: the FastAPI server serves this SPA for any /ui/* path.
  const path = window.location.pathname.replace(/\/+$/, '');
</script>

{#if path.endsWith('/authorize')}
  <Authorize />
{:else if path === '/ui/client'}
  <ClientAccess />
{:else}
  <Backends />
{/if}
