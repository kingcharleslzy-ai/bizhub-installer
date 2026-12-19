<script setup lang="ts">
const props = withDefaults(defineProps<{
  modelValue: string
  placeholder?: string
  disabled?: boolean
  busy?: boolean
}>(), {
  placeholder: '搜索',
  disabled: false,
  busy: false,
})

const emit = defineEmits<{
  'update:modelValue': [value: string]
  submit: []
}>()

function onInput(event: Event) {
  const value = (event.target as HTMLInputElement).value
  emit('update:modelValue', value)
  if (!value.trim()) emit('submit')
}
</script>

<template>
  <form class="business-search-field" role="search" @submit.prevent="emit('submit')">
    <svg aria-hidden="true" viewBox="0 0 24 24">
      <circle cx="11" cy="11" r="6.5" />
      <path d="m16 16 4 4" />
    </svg>
    <input
      :value="props.modelValue"
      type="search"
      :placeholder="props.placeholder"
      :disabled="props.disabled"
      aria-label="搜索关键词"
      @input="onInput"
    />
    <button type="submit" :disabled="props.disabled || props.busy">
      {{ props.busy ? '搜索中' : '搜索' }}
    </button>
  </form>
</template>

<style scoped>
/* 搜索框：一条细框，放大镜在前；回车或点“搜索”都能搜。焦点时框线变成 532 绿。 */
.business-search-field { display: grid; grid-template-columns: 18px minmax(120px, 1fr) auto; align-items: center; min-width: min(100%, 300px); height: 32px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); overflow: hidden; }
.business-search-field:focus-within { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
svg { width: 15px; height: 15px; margin-left: 10px; fill: none; stroke: var(--ds-muted); stroke-width: 1.8; stroke-linecap: round; }
.business-search-field input { width: 100%; min-width: 0; height: 30px; padding: 0 8px; border: 0; outline: 0; background: transparent; color: inherit; font: inherit; font-size: var(--ds-fs-caption); }
.business-search-field input:focus { outline: 0; }
button { align-self: stretch; padding: 0 12px; border: 0; border-left: 1px solid var(--ds-line); background: none; color: var(--ds-secondary); font: inherit; font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); cursor: pointer; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
button:hover { background: var(--ds-card-soft); color: var(--ds-text); }
button:disabled { cursor: not-allowed; opacity: 0.6; }
@media (max-width: 760px) { .business-search-field { width: 100%; min-width: 0; } }
</style>
