<script setup lang="ts">
import type { Component } from 'vue'
import { computed } from 'vue'
import {
  CalendarDays,
  Check,
  FileText,
  Inbox,
  PackageOpen,
  Search,
} from '@lucide/vue'

type EmptyTone = 'quiet' | 'good'
type EmptyIcon = 'check' | 'calendar' | 'search' | 'inbox' | 'box' | 'file'

const props = withDefaults(defineProps<{
  tone?: EmptyTone
  icon?: EmptyIcon
  title: string
  desc?: string
  actionLabel?: string
  compact?: boolean
}>(), {
  tone: 'quiet',
  icon: 'inbox',
  compact: false,
})

const emit = defineEmits<{ (e: 'action'): void }>()

const ICONS: Record<EmptyIcon, Component> = {
  check: Check,
  calendar: CalendarDays,
  search: Search,
  inbox: Inbox,
  box: PackageOpen,
  file: FileText,
}

const iconComponent = computed(() => ICONS[props.icon] || Inbox)
</script>

<template>
  <div class="empty-state-v2" :class="[`tone-${tone}`, { compact }]" role="status">
    <span class="empty-icon" aria-hidden="true">
      <component :is="iconComponent" :size="21" :stroke-width="1.7" />
    </span>
    <strong class="empty-title">{{ title }}</strong>
    <p v-if="desc" class="empty-desc">{{ desc }}</p>
    <button
      v-if="actionLabel"
      type="button"
      class="empty-action"
      @click="emit('action')"
    >
      {{ actionLabel }}
    </button>
  </div>
</template>

<style scoped>
/* 空状态：一句话说清为什么空；有该办的事才给按钮。 */
.empty-state-v2 { display: grid; justify-items: center; align-content: center; gap: 8px; min-height: 200px; padding: 32px 16px; color: var(--ds-muted); text-align: center; }
.empty-state-v2.compact { min-height: 0; padding: 16px; }
.empty-icon { display: inline-grid; place-items: center; color: var(--ds-muted); opacity: 0.6; }
.tone-good .empty-icon { color: var(--ds-success); opacity: 1; }
.empty-title { color: var(--ds-secondary); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.empty-desc { max-width: 40ch; margin: 0; font-size: var(--ds-fs-caption); line-height: 1.6; }
.empty-action { height: 26px; padding: 0 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius-tag); background: var(--ds-card); color: var(--ds-secondary); font: inherit; font-size: var(--ds-fs-tag); cursor: pointer; }
.empty-action:hover { background: var(--ds-card-soft); color: var(--ds-text); }
</style>
