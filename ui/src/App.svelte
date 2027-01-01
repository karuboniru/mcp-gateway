<script>
  import Approval from './pages/Approval.svelte';
  import Authorize from './pages/Authorize.svelte';
  import Backends from './pages/Backends.svelte';
  import ClientAccess from './pages/ClientAccess.svelte';
  import Onboarding from './pages/Onboarding.svelte';

  // Tiny path-based router: the FastAPI server serves this SPA for any /ui/* path.
  const path = window.location.pathname.replace(/\/+$/, '');
</script>

{#if path.endsWith('/authorize')}
  <Authorize />
{:else if path === '/ui/client'}
  <ClientAccess />
{:else if path === '/ui/approval'}
  <Approval />
{:else if path === '/ui/onboarding'}
  <Onboarding />
{:else}
  <Backends />
{/if}
