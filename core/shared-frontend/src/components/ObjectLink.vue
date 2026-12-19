<script setup lang="ts">
import { computed } from 'vue'
import type { BusinessCardType } from '../types/business-card'

// 任何对象编号的统一入口：点击后触发全局原生档案抽屉事件（桌面与手机共用，手机保持纯只读）。
// 放在可点的行里时，点击和回车/空格都不冒泡到行，避免同时打开整行的卡片。
const props = withDefaults(defineProps<{
  cardType: BusinessCardType
  recordRef: string
  defaultSection: string
  label?: string | null
  typeLabel?: string | null
  originLabel?: string | null
  anchorType?: string | null
  anchorId?: number | null
  compact?: boolean
}>(), { label: null, typeLabel: null, originLabel: null, anchorType: null, anchorId: null, compact: false })

const text = computed(() => props.label || props.recordRef)
const ariaLabel = computed(() => `打开 ${text.value}${props.typeLabel ? ` ${props.typeLabel}` : ''}`)

function open() {
  const normalized = props.cardType === 'crystal'
    ? String(props.recordRef || '').replace(/\s+/g, '').toUpperCase()
    : String(props.recordRef || '').trim()
  if (!normalized || typeof window === 'undefined') return
  window.dispatchEvent(new CustomEvent('bizhub:open-object-card', {
    detail: {
      cardType: props.cardType,
      recordRef: normalized,
      defaultSection: props.defaultSection,
      originLabel: props.originLabel || undefined,
      anchorType: props.anchorType || undefined,
      anchorId: props.anchorId ?? null,
    },
  }))
}
</script>

<template>
  <button type="button" class="object-link" :class="{ 'object-link--compact': compact }" :aria-label="ariaLabel" @click.stop="open" @keydown.enter.stop @keydown.space.stop>
    <slot>{{ text }}</slot>
  </button>
</template>

<style scoped>
/* 对象编号链接：暗金文字链接（--ds-link），悬停下划线；页面可用 --crystal-link-* 覆盖旧色。 */
.object-link{display:inline-flex;align-items:center;min-height:28px;padding:2px 6px;border:0;border-radius:var(--ds-radius,8px);background:transparent;color:var(--crystal-link-color,var(--ds-link,#7d6113));font:inherit;font-weight:var(--ds-weight-medium,500);line-height:1.25;cursor:pointer;text-decoration:underline;text-decoration-color:var(--crystal-link-decoration,transparent);text-underline-offset:3px;transition:background var(--ds-motion-fast,150ms) var(--ds-ease-out,ease),text-decoration-color var(--ds-motion-fast,150ms) var(--ds-ease-out,ease)}.object-link:hover,.object-link:focus-visible{background:var(--crystal-link-background,var(--ds-hover,rgba(31,27,21,.04)));outline:0;text-decoration-color:currentColor}.object-link--compact{min-height:24px;padding:1px 4px}
</style>
