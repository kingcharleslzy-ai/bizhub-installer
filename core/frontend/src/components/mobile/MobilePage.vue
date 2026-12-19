<template>
  <main class="m-page"><slot /></main>
</template>

<style scoped>
.m-page { display: flex; flex-direction: column; gap: 18px; min-height: 100%; min-width: 0; padding: 6px max(16px, env(safe-area-inset-right)) var(--m-tail) max(16px, env(safe-area-inset-left)); font-size: var(--ds-fs-body); line-height: 1.47; }
</style>
