<script lang="ts">
import type { InjectionKey, Ref } from 'vue'

const openDetailPanels: Array<() => void> = []

// 抽屉里再点开的抽屉（来源卡里“看原单”、原单里的关联单）不叠第二张模态卡：在同一张卡里往下换一层，
// 顶上出“返回”，Esc 或返回退一层、焦点回到点开它的那个按钮（审计 P2-2，设计规矩“一层抽屉内切”）。
interface DetailLayer { id: number; title: string; subtitle?: string; close: () => void; trigger: HTMLElement | null; el: HTMLElement | null }
interface DetailHost { layers: Ref<DetailLayer[]>; push: (layer: DetailLayer) => void; remove: (id: number) => void }
const detailHostKey: InjectionKey<DetailHost> = Symbol('ui-detail-host')
let layerSeq = 0

/** 关闭最顶层已打开的详情抽屉（供电视遥控器返回键逐层关闭）。 */
export function closeTopDetailPanel(): boolean {
  const close = openDetailPanels[openDetailPanels.length - 1]
  if (!close) return false
  close()
  return true
}
</script>

<script setup lang="ts">
import { computed, inject, nextTick, onBeforeUnmount, provide, reactive, ref, shallowRef, watch } from 'vue'
import { ChevronLeft, X } from '@lucide/vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import { Tooltip, usePortalTarget } from 'frappe-ui'
import { useModalFocus } from '@bizhub-shared/composables/useModalFocus'

// 右侧详情抽屉：全站只有这一种。从右边滑进来（0.42 秒），点行不离开当前页；里面的内容依次浮上来。
// 遮罩盖住整页，是模态面板：打开时焦点进面板、背景不可聚焦、Escape 关闭、关闭后焦点回到点开它的那一行。
const props = defineProps<{
  open: boolean
  title: string
  subtitle?: string
}>()

const emit = defineEmits<{ (event: 'close'): void }>()
// 抽屉自己有标题：里面的零件（如办事表单外壳）据此不再写一遍同样的标题。
provide('ui-detail-panel', true)
const portal = usePortalTarget()
const mobile = computed(() => portal.value === '#mobile-overlay-root')
const panel = ref<HTMLElement | null>(null)
const heading = ref<HTMLElement | null>(null)
const closeSelf = () => emit('close')
function syncPanelStack(active: boolean) {
  const index = openDetailPanels.indexOf(closeSelf)
  if (active) {
    if (index >= 0) openDetailPanels.splice(index, 1)
    openDetailPanels.push(closeSelf)
  } else if (index >= 0) {
    openDetailPanels.splice(index, 1)
  }
}
watch(() => props.open, (active) => syncPanelStack(active), { immediate: true })
onBeforeUnmount(() => syncPanelStack(false))

// 外层（最先打开的那张）管层；里层只把内容送进外层，自己不出遮罩、不抢焦点。手机上照旧一层层升起底部卡。
const host = inject(detailHostKey, null)
const nested = computed(() => Boolean(host) && !mobile.value)
const layers = ref<DetailLayer[]>([])
const body = ref<HTMLElement | null>(null)
const scrolls: number[] = []
if (!host) {
  provide(detailHostKey, {
    layers,
    push(layer) {
      scrolls.push(body.value?.scrollTop || 0)
      layers.value = [...layers.value, layer]
      void nextTick(() => { body.value?.scrollTo({ top: 0 }); backButton.value?.focus({ preventScroll: true }) })
    },
    remove(id) {
      const index = layers.value.findIndex((layer) => layer.id === id)
      if (index < 0) return
      const [gone] = layers.value.slice(index, index + 1)
      layers.value = layers.value.filter((layer) => layer.id !== id)
      const scroll = scrolls.splice(index)[0] || 0
      void nextTick(() => {
        body.value?.scrollTo({ top: scroll })
        if (gone?.trigger?.isConnected) gone.trigger.focus({ preventScroll: true })
      })
    },
  })
}
const top = computed(() => layers.value[layers.value.length - 1])
const backButton = ref<HTMLButtonElement | null>(null)
const ownLayer = shallowRef<DetailLayer | null>(null)
function leaveHost() {
  if (ownLayer.value) host?.remove(ownLayer.value.id)
  ownLayer.value = null
}
watch(() => [props.open, nested.value] as const, ([active, inside]) => {
  if (active && inside && host && !ownLayer.value) {
    const current = document.activeElement
    const layer = reactive({ id: ++layerSeq, title: props.title, subtitle: props.subtitle, close: closeSelf,
      trigger: current instanceof HTMLElement ? current : null, el: null }) as DetailLayer
    ownLayer.value = layer
    host.push(layer)
  } else if (!active || !inside) {
    leaveHost()
  }
}, { immediate: true })
watch(() => [props.title, props.subtitle] as const, ([title, subtitle]) => {
  if (ownLayer.value) Object.assign(ownLayer.value, { title, subtitle })
})
onBeforeUnmount(leaveHost)
// 有里层时，点遮罩、叉号和 Esc 一样先交给最上一层（它在办理中会拒绝关），不越过它直接关掉外层、丢了办理回执。
function dismiss() {
  if (top.value) top.value.close()
  else emit('close')
}
const shownTitle = computed(() => top.value?.title || props.title)
const shownSubtitle = computed(() => top.value ? top.value.subtitle : props.subtitle)
// 打开时焦点放在标题上，不放关闭按钮：放在按钮上会自己弹出“关闭详情”提示，还被屏幕右边裁掉（12-14 实拍）。
useModalFocus({ open: () => props.open && !mobile.value && !nested.value, container: panel, initialFocus: heading,
  onEscape: () => (top.value ? top.value.close() : closeSelf()) })
</script>

<template>
  <MobileSheet v-if="mobile" :open="open" :title="title" :subtitle="subtitle" @update:open="closeSelf"><slot /></MobileSheet>
  <template v-else-if="nested">
    <Teleport v-if="open && ownLayer?.el" :to="ownLayer.el">
      <div class="ui-detail-panel__layer-content"><slot /></div>
    </Teleport>
  </template>
  <Teleport v-else :to="portal || 'body'">
    <div v-if="open" ref="panel" class="ui-detail-panel" role="dialog" aria-modal="true" :aria-label="shownTitle">
      <div class="ui-detail-panel__scrim" @click="dismiss"></div>
      <aside class="ui-detail-panel__card">
        <header class="ui-detail-panel__head">
          <button v-if="top" ref="backButton" type="button" class="ui-detail-panel__back" aria-label="返回上一层" @click="top.close()">
            <ChevronLeft :size="16" aria-hidden="true" /><span>返回</span>
          </button>
          <div class="ui-detail-panel__head-text">
            <span v-if="shownSubtitle">{{ shownSubtitle }}</span>
            <h2 ref="heading" tabindex="-1">{{ shownTitle }}</h2>
          </div>
          <Tooltip text="关闭详情" side="left" :hover-delay="300">
            <button type="button" class="ui-detail-panel__close" aria-label="关闭详情" @click="dismiss">
              <X :size="16" aria-hidden="true" />
            </button>
          </Tooltip>
        </header>
        <div ref="body" class="ui-detail-panel__body" :class="{ 'ui-detail-panel__body--layered': top }">
          <slot />
          <div v-for="item in layers" v-show="item === top" :key="item.id" :ref="(el) => { item.el = (el as HTMLElement | null) }"
            class="ui-detail-panel__layer" role="group" :aria-label="item.title"></div>
        </div>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.ui-detail-panel { position: fixed; inset: 0; z-index: 60; pointer-events: none; }

.ui-detail-panel__scrim {
  position: absolute;
  inset: 0;
  background: oklch(0.2 0.01 255 / 0.12);
  pointer-events: auto;
  animation: ui-detail-fade var(--ds-motion-mid) var(--ds-ease-out);
}

.ui-detail-panel__card {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  display: flex;
  flex-direction: column;
  width: min(460px, 92vw);
  border-left: 1px solid var(--ds-line);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow-float);
  pointer-events: auto;
  animation: ui-detail-slide var(--ds-motion-slide) var(--ds-ease-sheet);
}

@keyframes ui-detail-slide { from { transform: translateX(104%); } }
@keyframes ui-detail-fade { from { opacity: 0; } }
@keyframes ui-detail-rise { from { opacity: 0; transform: translateY(10px); } }

.ui-detail-panel__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ds-space-3);
  padding: 20px 20px 14px 24px;
  border-bottom: 1px solid var(--ds-line);
}

.ui-detail-panel__head-text { display: grid; flex: 1 1 auto; gap: 2px; min-width: 0; }
.ui-detail-panel__back {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 2px;
  min-height: 30px;
  padding: 0 8px 0 4px;
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-secondary);
  font: inherit;
  font-size: var(--ds-fs-caption);
  cursor: pointer;
}
.ui-detail-panel__back:hover { background: var(--ds-hover); color: var(--ds-text); }

/* 换到里层时，外层内容先收起（不卸载，返回时原样回来）。 */
.ui-detail-panel__body--layered > :not(.ui-detail-panel__layer) { display: none !important; }
.ui-detail-panel__layer, .ui-detail-panel__layer-content { display: grid; grid-template-columns: minmax(0, 1fr); align-content: start; gap: 18px; min-width: 0; }
.ui-detail-panel__head span { color: var(--ds-muted); font-size: var(--ds-fs-tag); }

.ui-detail-panel__head h2:focus { outline: none; }
.ui-detail-panel__head h2 {
  margin: 0;
  color: var(--ds-text);
  font-size: var(--ds-fs-title);
  font-weight: var(--ds-weight-strong);
  line-height: 1.25;
  overflow-wrap: anywhere;
}

.ui-detail-panel__close {
  display: inline-grid;
  flex: none;
  place-items: center;
  width: 30px;
  height: 30px;
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-secondary);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), transform var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-detail-panel__close:hover { background: var(--ds-hover); color: var(--ds-text); }
.ui-detail-panel__close:active { transform: scale(0.92); }

.ui-detail-panel__body {
  --ui-detail-body-top: 18px;
  --ui-detail-body-inline: 24px;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  flex: 1 1 auto;
  align-content: start;
  gap: 18px;
  min-height: 0;
  overflow-x: hidden;
  overflow-y: auto;
  padding: var(--ui-detail-body-top) var(--ui-detail-body-inline) 24px;
}

/* 整块内容有吸顶栏时，让它直接跟随这里的滚动边界。 */
.ui-detail-panel__body > :deep(:not([data-detail-sticky])) { animation: ui-detail-rise var(--ds-motion-slide) var(--ds-ease-out) both; }
.ui-detail-panel__body > :deep(*:nth-child(2)) { animation-delay: 40ms; }
.ui-detail-panel__body > :deep(*:nth-child(3)) { animation-delay: 80ms; }
.ui-detail-panel__body > :deep(*:nth-child(4)) { animation-delay: 120ms; }
.ui-detail-panel__body > :deep(*:nth-child(n+5)) { animation-delay: 160ms; }

/* 窄屏：从底下升上来，盖住顶上的标题栏 */
@media (max-width: 768px) {
  .ui-detail-panel { z-index: 100; }
  .ui-detail-panel__card { top: auto; left: 0; width: auto; height: 86%; border-top: 1px solid var(--ds-line); border-left: 0; border-radius: 16px 16px 0 0; animation-name: ui-detail-up; }
  @keyframes ui-detail-up { from { transform: translateY(104%); } }
}

@media (prefers-reduced-motion: reduce) {
  .ui-detail-panel__card, .ui-detail-panel__scrim, .ui-detail-panel__body > :deep(*) { animation: none; }
}
</style>
