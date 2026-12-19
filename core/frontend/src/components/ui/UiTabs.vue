<script setup lang="ts">
// 筛选滑块：同一页里换一批数据用它。选中项是黑色底块，换选时底块滑过去；数字跟在文字后。
import { nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
export type UiTabItem = {
  key: string
  label: string
  // 数量没读到时可传“读取中”等占位文字，不要用 0 冒充。
  count?: number | string | null
}

const props = defineProps<{
  tabs: UiTabItem[]
  modelValue: string
}>()

const emit = defineEmits<{
  (event: 'update:modelValue', key: string): void
}>()

// 黑色底块的位置跟着选中项走；第一次摆放不放动画，之后换选才滑。
const root = ref<HTMLElement | null>(null)
const thumb = ref({ left: 0, width: 0, ready: false, still: true })
function placeThumb(still = false) {
  const el = root.value?.querySelector<HTMLElement>('.ui-tabs__tab--active')
  if (!el) { thumb.value = { ...thumb.value, width: 0 }; return }
  thumb.value = { left: el.offsetLeft, width: el.offsetWidth, ready: true, still }
}
let observer: ResizeObserver | null = null
onMounted(() => {
  placeThumb(true)
  observer = new ResizeObserver(() => placeThumb(true))
  if (root.value) {
    observer.observe(root.value)
    for (const button of root.value.querySelectorAll<HTMLElement>('.ui-tabs__tab')) observer.observe(button)
  }
  void document.fonts?.ready.then(() => placeThumb(true))
})
onBeforeUnmount(() => observer?.disconnect())
watch(() => [props.modelValue, props.tabs.map((tab) => `${tab.key}:${tab.label}:${tab.count ?? ''}`).join('|')], () => { void nextTick(() => placeThumb(false)) })

// 键盘：按常见标签页做法，整组只占一个 Tab 停靠点（选中项），左右方向键 / Home / End 在组内切换并选中。
function focusableKey() {
  return props.tabs.some((tab) => tab.key === props.modelValue) ? props.modelValue : props.tabs[0]?.key
}

function onKeydown(event: KeyboardEvent, index: number) {
  const last = props.tabs.length - 1
  if (last < 0) return
  let next = -1
  if (event.key === 'ArrowRight' || event.key === 'ArrowDown') next = index >= last ? 0 : index + 1
  else if (event.key === 'ArrowLeft' || event.key === 'ArrowUp') next = index <= 0 ? last : index - 1
  else if (event.key === 'Home') next = 0
  else if (event.key === 'End') next = last
  if (next < 0) return
  event.preventDefault()
  const buttons = (event.currentTarget as HTMLElement).parentElement?.querySelectorAll<HTMLButtonElement>('[role="tab"]')
  buttons?.[next]?.focus()
  const key = props.tabs[next]?.key
  if (key != null && key !== props.modelValue) emit('update:modelValue', key)
}
</script>

<template>
  <nav ref="root" class="ui-tabs" role="tablist">
    <span
      class="ui-tabs__thumb"
      :class="{ 'ui-tabs__thumb--still': thumb.still }"
      :style="{ width: `${thumb.width}px`, transform: `translateX(${thumb.left - 3}px)`, opacity: thumb.ready && thumb.width ? 1 : 0 }"
      aria-hidden="true"
    ></span>
    <button
      v-for="(tab, index) in tabs"
      :key="tab.key"
      type="button"
      role="tab"
      class="ui-tabs__tab"
      :class="{ 'ui-tabs__tab--active': tab.key === modelValue }"
      :aria-selected="tab.key === modelValue"
      :tabindex="tab.key === focusableKey() ? 0 : -1"
      @click="emit('update:modelValue', tab.key)"
      @keydown="onKeydown($event, index)"
    >
      {{ tab.label }}<span v-if="tab.count != null" class="ui-tabs__count">{{ tab.count }}</span>
    </button>
  </nav>
</template>

<style scoped>
/* 零件自带全部布局声明：不论父容器是纵向 flex 还是网格，都保持横向一行、按内容宽度。 */
.ui-tabs {
  position: relative;
  display: inline-flex;
  flex: none;
  flex-direction: row;
  align-self: flex-start;
  max-width: 100%;
  padding: 3px;
  overflow-x: auto;
  border-radius: 9px;
  background: var(--ds-card-soft);
  white-space: nowrap;
  scrollbar-width: none;
}

.ui-tabs::-webkit-scrollbar { display: none; }

.ui-tabs__thumb {
  position: absolute;
  top: 3px;
  left: 3px;
  height: calc(100% - 6px);
  border-radius: 7px;
  background: var(--ds-accent);
  transition: transform var(--ds-motion-slide) var(--ds-ease-slide), width var(--ds-motion-slide) var(--ds-ease-slide);
}

.ui-tabs__thumb--still { transition: none; }

.ui-tabs__tab {
  position: relative;
  z-index: 1;
  display: inline-flex;
  flex: 0 0 auto;
  align-items: center;
  gap: 4px;
  min-height: 28px;
  padding: 4px 12px;
  border: 0;
  border-radius: 7px;
  background: none;
  color: var(--ds-secondary);
  font: inherit;
  font-size: var(--ds-fs-caption);
  white-space: nowrap;
  cursor: pointer;
  transition: color var(--ds-motion-mid) var(--ds-ease-out);
}

.ui-tabs__tab:not(.ui-tabs__tab--active):hover { color: var(--ds-text); }
.ui-tabs__tab--active { color: var(--ds-accent-contrast); font-weight: var(--ds-weight-medium); }
.ui-tabs__count { opacity: 0.7; font-variant-numeric: tabular-nums; }
</style>
