<script setup lang="ts">
// 聊天流左边的群列表（通用零件）：群名都来自数据，每个群写最近一条的时间；窄屏变成一排可横着滑的标签。
defineProps<{
  items: { key: string; label: string; time?: string }[]
  modelValue: string
  label?: string
}>()
const emit = defineEmits<{ (event: 'update:modelValue', key: string): void }>()
</script>

<template>
  <nav class="chat-groups" :aria-label="label || '群'">
    <button
      v-for="item in items"
      :key="item.key"
      type="button"
      class="chat-groups__item"
      :class="{ 'is-active': item.key === modelValue }"
      :aria-current="item.key === modelValue ? 'true' : undefined"
      @click="emit('update:modelValue', item.key)"
    >
      <span class="chat-groups__name">{{ item.label }}</span>
      <small v-if="item.time">{{ item.time }}</small>
    </button>
  </nav>
</template>

<style scoped>
.chat-groups { display: flex; flex-direction: column; min-height: 0; overflow-y: auto; border-right: 1px solid var(--ds-line); }
.chat-groups__item {
  display: grid; gap: 1px; padding: 9px 12px; border: 0; border-bottom: 1px solid var(--ds-line);
  background: transparent; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer;
}
.chat-groups__item:hover, .chat-groups__item:focus-visible { background: var(--ds-hover); outline: 0; }
.chat-groups__item.is-active { background: var(--ds-selected); font-weight: var(--ds-weight-strong); }
.chat-groups__name { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.chat-groups__item small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); font-variant-numeric: tabular-nums; }
@media (max-width: 900px) {
  .chat-groups { flex-direction: row; overflow-x: auto; overflow-y: hidden; border-right: 0; border-bottom: 1px solid var(--ds-line); }
  .chat-groups__item { flex: 0 0 auto; border-bottom: 0; border-right: 1px solid var(--ds-line); }
}
</style>
