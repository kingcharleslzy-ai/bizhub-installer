<script setup lang="ts">
// 聊天流里的一条（设计规矩“聊天流”一节，所有者 2026-11-30 批）：头像首字、人名、时:分、正文、缩略图，下面一个状态词。
// 通用零件：不认哪家企业的群；头像颜色按人名固定落在 frappe-ui 头像自带的几种颜色里，同一个人总是同一种。
import { computed } from 'vue'
import { Avatar } from 'frappe-ui'
import UiTag from '@/components/ui/UiTag.vue'
import type { TagMeaning } from '@/components/ui/tagMeaning'

const props = defineProps<{
  sender: string
  time: string
  lines: readonly string[]
  images?: { key: string; src: string; title: string }[]
  state?: { text: string; meaning: TagMeaning } | null
  tags?: string[]
  selected?: boolean
  dimmed?: boolean
}>()
const emit = defineEmits<{ (event: 'select'): void }>()

const THEMES = ['blue', 'green', 'amber', 'red', 'violet', 'gray'] as const
const theme = computed(() => {
  let hash = 0
  for (const char of props.sender || '?') hash = (hash * 31 + char.charCodeAt(0)) >>> 0
  return THEMES[hash % THEMES.length]!
})
</script>

<template>
  <div class="chat-bubble" :class="{ 'is-selected': selected, 'is-dimmed': dimmed }">
    <Avatar :label="sender || '?'" :theme="theme" shape="square" size="lg" class="chat-bubble__avatar" />
    <div class="chat-bubble__main">
      <div class="chat-bubble__who">{{ sender || '没署名' }}<time>{{ time }}</time></div>
      <button type="button" class="chat-bubble__body" :aria-pressed="selected" @click="emit('select')">
        <span v-if="lines.length" class="chat-bubble__text">{{ lines.join('\n') }}</span>
        <span v-if="images?.length" class="chat-bubble__images">
          <img v-for="image in images" :key="image.key" :src="image.src" :alt="image.title" :title="image.title" loading="lazy" decoding="async" />
        </span>
        <span v-if="!lines.length && !images?.length" class="chat-bubble__empty">（没有文字，看原图）</span>
      </button>
      <div v-if="state || tags?.length" class="chat-bubble__state">
        <UiTag v-for="tag in tags || []" :key="tag" meaning="info" quiet>{{ tag }}</UiTag>
        <UiTag v-if="state" :meaning="state.meaning" quiet>{{ state.text }}</UiTag>
      </div>
    </div>
  </div>
</template>

<style scoped>
.chat-bubble {
  display: grid; grid-template-columns: 32px minmax(0, 1fr); gap: 8px; align-items: start;
  content-visibility: auto; contain-intrinsic-size: auto 76px;
}
.chat-bubble.is-dimmed { opacity: 0.55; }
.chat-bubble__main { display: grid; gap: 3px; justify-items: start; min-width: 0; }
.chat-bubble__who { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.chat-bubble__who time { margin-left: 6px; font-variant-numeric: tabular-nums; }
.chat-bubble__body {
  display: grid; gap: 6px; max-width: min(100%, 520px); padding: 7px 11px;
  border: 1px solid var(--ds-line); border-radius: 4px 10px 10px 10px; background: var(--ds-card);
  color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); line-height: 1.55; text-align: left; cursor: pointer;
}
.chat-bubble__body:hover { background: var(--ds-hover); }
.chat-bubble__body:focus-visible { outline: 2px solid var(--ds-beam); outline-offset: 2px; }
.chat-bubble.is-selected .chat-bubble__body { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
.chat-bubble__text { white-space: pre-wrap; overflow-wrap: anywhere; }
.chat-bubble__images { display: flex; flex-wrap: wrap; gap: 6px; }
.chat-bubble__images img { width: 120px; height: 84px; object-fit: cover; border-radius: 6px; border: 1px solid var(--ds-line); background: var(--ds-hover); }
.chat-bubble__empty { color: var(--ds-muted); }
.chat-bubble__state { display: flex; gap: 6px; flex-wrap: wrap; }
</style>
