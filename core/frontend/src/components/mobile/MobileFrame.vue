<script setup lang="ts">
import { computed, defineAsyncComponent, provide, ref, shallowReactive, shallowRef, watch, nextTick, onMounted, onBeforeUnmount, type Ref } from 'vue'
import { RouterView, useRoute, useRouter } from 'vue-router'
import { ChartNoAxesCombined, Factory, House, MessageCircle } from '@lucide/vue'
import { BottomSheet, MobileNav, MobileNavItem, MobileShell, providePortalTarget } from 'frappe-ui'
import { activeDesktopCrystal, closeDesktopCrystal } from '@/adapters/businessCardNavigation'
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import MobileSheet from './MobileSheet.vue'
import { mobileLayerKey } from '@bizhub-shared/components/EvidenceViewer.vue'
import { isProductionModuleEnabled } from '@/erpnext/production'
import { activeErpDocument, closeErpDocument } from '@/erpnext/documentCard'
import { erpnextBoot } from '@/erpnext/session'
import { authEpoch, canAccessPath } from '@/stores/auth'
import { provideMobileBoard } from './mobileRead'
import { useClientPreferences, useReducedTransparency } from '@/composables/useClientPreferences'

const CrystalProfileLookup = defineAsyncComponent(() => import('@/components/CrystalProfileLookup.vue'))
const ErpnextDocumentCard = defineAsyncComponent(() => import('@/components/ErpnextDocumentCard.vue'))
const route = useRoute()
const router = useRouter()
const root = ref<HTMLElement>()
const scope = computed(() => JSON.stringify([location.host, erpnextBoot.value?.user, erpnextBoot.value?.default_company, authEpoch.value]))
const { material, folded, reduced, keyboard, offset, rim } = useMobileSurface(root, scope)
provide('mobile-reduced', reduced)
watch(scope, () => { closeErpDocument(true); closeDesktopCrystal(false) })
providePortalTarget('#mobile-overlay-root')
const { outlet, current, dismiss } = provideMobileLayers()
const { board, companies } = provideMobileBoard(scope)
const allowed = computed(() => canAccessPath(route.path) && (route.name !== 'mobile-production' || isProductionModuleEnabled()))
watch(allowed, ok => {
  if (!ok && route.path.startsWith('/mobile/')) void router.replace('/mobile')
}, { immediate: true })
const tabs = [
  { label: '今天', icon: House, to: '/mobile' },
  { label: '问', icon: MessageCircle, to: '/mobile/ask' },
  { label: '生产', icon: Factory, to: '/mobile/production' },
  { label: '经营', icon: ChartNoAxesCombined, to: '/mobile/business' },
]
const visible = computed(() => tabs.filter(tab => canAccessPath(tab.to) && (tab.to !== '/mobile/production' || isProductionModuleEnabled())))
const index = computed(() => visible.value.findIndex(tab => tab.to === route.path))
// 问页、录入页（事项 #220，底部是自己的存草稿条）不显示底部页签。
const ask = computed(() => route.name === 'mobile-ask' || route.name === 'mobile-entry' || route.name === 'mobile-scan')

type MobileLayer = { close: () => void; locked: () => boolean; top: number; trigger: HTMLElement | null }
// 所有层传送到同一个官方抽屉内部。上一层留在原组件树，保留草稿、选择和原图来源。
function provideMobileLayers() {
  const outlet = shallowRef<HTMLElement>()
  const stack = shallowReactive<MobileLayer[]>([])
  const current = computed(() => stack[stack.length - 1])
  function dismiss() {
    if (!current.value?.locked()) current.value?.close()
  }
  // 档案等子层挂载时已经打开。由根壳先监听栈顶，最后一层等官方抽屉卸载、焦点约束解除后才回到原行。
  let returnTo: HTMLElement | null = null
  watch([current, outlet], ([top, el], [prev]) => {
    if (!top) {
      if (!el) {
        returnTo?.focus({ preventScroll: true })
        returnTo = null
      }
      return
    }
    if (!el || (prev && !stack.includes(prev))) return
    if (el.parentElement) el.parentElement.scrollTop = 0
    el.closest<HTMLElement>('[role="dialog"]')?.focus({ preventScroll: true })
  }, { flush: 'post' })
  provide(mobileLayerKey, (open, close, locked = () => false) => {
    const layer: MobileLayer = { close, locked, top: 0, trigger: null }
    watch(open, (active, _, cleanup) => {
      if (!active) return
      const previous = current.value
      if (previous) previous.top = outlet.value?.parentElement?.scrollTop || 0
      layer.trigger = document.activeElement instanceof HTMLElement ? document.activeElement : null
      if (!previous) returnTo = layer.trigger
      stack.push(layer)
      cleanup(() => {
        const wasTop = current.value === layer
        const index = stack.indexOf(layer)
        if (index >= 0) stack.splice(index, 1)
        const next = current.value
        if (!wasTop || !next) return
        void nextTick(() => {
          if (current.value !== next) return
          if (outlet.value?.parentElement) outlet.value.parentElement.scrollTop = next.top
          if (layer.trigger?.isConnected) layer.trigger.focus({ preventScroll: true })
        })
      })
    }, { immediate: true, flush: 'sync' })
    return { target: outlet, visible: computed(() => current.value === layer) }
  })
  return { outlet, current, dismiss }
}

// 只采样前台滚动，不让切页、键盘和后台限帧干扰。性能不足时本次只降不升。
function useMobileSurface(root: Ref<HTMLElement | undefined>, scope: Ref<string>) {
  const route = useRoute()
  const reduced = useReducedTransparency(() => erpnextBoot.value?.user || '')
  const { preferences } = useClientPreferences()
  const ua = navigator.userAgent
  const limited = /ArkWeb|HarmonyOS|OpenHarmony|\bwv\b|WebView|MicroMessenger|QQBrowser|UCBrowser/i.test(ua)
  const chrome = /Chrome\/\d+/.test(ua) && !/iPhone|iPad|iPod|CriOS|FxiOS/.test(ua)
  const safari = /AppleWebKit/.test(ua) && /Safari\//.test(ua) && !/Android/.test(ua)
  const filters = CSS.supports('backdrop-filter', 'blur(1px)') || CSS.supports('-webkit-backdrop-filter', 'blur(1px)')
  const contrast = matchMedia('(prefers-reduced-transparency: reduce), (prefers-contrast: more), (forced-colors: active)')
  const solid = ref(contrast.matches)
  const keyboard = ref(0)
  const desktop = chrome && !/Mobile|Android/.test(ua) && matchMedia('(pointer: fine)').matches
  const budget = ref(!filters || limited || !(chrome || safari) || navigator.hardwareConcurrency <= 2 ? 1 : desktop ? 3 : 2)
  const material = computed(() => reduced.value || solid.value || preferences.value.effectiveTheme === 'dark' ? 1 : budget.value)
  const folded = ref(false)
  const offset = ref(0)
  const rim = ref('')
  let scroll: HTMLElement | null = null
  let observer: ResizeObserver | undefined
  let animation = 0, last = 0, start = 0, slow = 0, frames = 0, bad = 0, moved = 0
  const updateContrast = () => { solid.value = contrast.matches }
  function sample(now: number) {
    animation = 0
    if (document.hidden || keyboard.value || material.value < 2 || now - moved > 150) {
      start = last = bad = frames = slow = 0
      return
    }
    if (!start) start = now
    if (last && now - last > 25) slow++
    frames++
    last = now
    if (now - start >= 2000) {
      bad = slow / frames > .1 ? bad + 1 : 0
      if (bad >= 2) { budget.value--; bad = 0 }
      start = now
      frames = slow = 0
    }
    animation = requestAnimationFrame(sample)
  }
  function onScroll() {
    folded.value = (scroll?.scrollTop || 0) > 24
    moved = performance.now()
    if (!animation && material.value > 1) animation = requestAnimationFrame(sample)
  }

  // 保存业务行与相对距离，晚到的列表改变高度后再对齐，用户接手即停止。
  const positions = new Map<string, { top: number; key?: string; y?: number }>()
  const rows = () => Array.from(scroll?.querySelectorAll<HTMLElement>('[data-scroll-key]') || [])
  watch(scope, () => { positions.clear(); scroll?.scrollTo(0, 0) }, { flush: 'sync' })
  watch(() => route.fullPath, (path, previous, cleanup) => {
    const el = scroll
    if (!el) return
    const edge = el.getBoundingClientRect().top
    const row = rows().find(node => node.getBoundingClientRect().bottom > edge)
    positions.set(previous, { top: el.scrollTop, key: row?.dataset.scrollKey, y: row && row.getBoundingClientRect().top - edge })
    const saved = positions.get(path)
    el.scrollTop = 0
    folded.value = false
    if (!saved?.top || route.name === 'mobile-ask') return
    const resize = new ResizeObserver(restore)
    function restore() {
      const anchor = saved?.key && rows().find(node => node.dataset.scrollKey === saved.key)
      if (el && saved) el.scrollTop = anchor ? el.scrollTop + anchor.getBoundingClientRect().top - el.getBoundingClientRect().top - (saved.y || 0) : saved.top
    }
    const timeout = window.setTimeout(stop, 4000)
    function stop() {
      clearTimeout(timeout)
      resize.disconnect()
      el?.removeEventListener('pointerdown', stop)
      el?.removeEventListener('wheel', stop)
    }
    el.addEventListener('pointerdown', stop)
    el.addEventListener('wheel', stop)
    const frame = requestAnimationFrame(() => {
      if (el.firstElementChild) resize.observe(el.firstElementChild)
      restore()
    })
    cleanup(() => { cancelAnimationFrame(frame); stop() })
  }, { flush: 'pre' })

  // 以未抬升的根容器计算，仅补浏览器尚未缩掉的高度。
  const viewport = window.visualViewport
  let pending = 0
  function measure() {
    cancelAnimationFrame(pending)
    pending = requestAnimationFrame(() => {
      const field = document.activeElement
      const editing = root.value?.contains(field) && field?.matches('input,textarea,[contenteditable=true]')
      keyboard.value = editing && viewport && Math.abs(viewport.scale - 1) < .02
        ? Math.max(0, Math.round(root.value!.getBoundingClientRect().bottom - viewport.offsetTop - viewport.height)) : 0
      if (editing && !viewport) field?.scrollIntoView({ block: 'nearest' })
    })
  }
  function focusChanged() {
    viewport?.removeEventListener('resize', measure)
    viewport?.removeEventListener('scroll', measure)
    if (document.activeElement?.matches('input,textarea,[contenteditable=true]')) {
      viewport?.addEventListener('resize', measure)
      viewport?.addEventListener('scroll', measure)
    }
    measure()
  }
  onMounted(() => {
    scroll = root.value!.querySelector('[data-slot="mobile-shell-scroll"]')
    scroll?.addEventListener('scroll', onScroll, { passive: true })
    root.value!.addEventListener('focusin', focusChanged)
    root.value!.addEventListener('focusout', focusChanged)
    contrast.addEventListener('change', updateContrast)
    observer = new ResizeObserver(([entry]) => {
      const nav = entry?.target as HTMLElement
      offset.value = nav.offsetHeight
      rim.value = material.value === 3 && offset.value ? displacement(nav.offsetWidth, offset.value) : ''
    })
    observer.observe(root.value!.querySelector('.m-nav')!)
  })
  onBeforeUnmount(() => {
    observer?.disconnect()
    scroll?.removeEventListener('scroll', onScroll)
    viewport?.removeEventListener('resize', measure)
    viewport?.removeEventListener('scroll', measure)
    contrast.removeEventListener('change', updateContrast)
    root.value?.removeEventListener('focusin', focusChanged)
    root.value?.removeEventListener('focusout', focusChanged)
    cancelAnimationFrame(pending)
    cancelAnimationFrame(animation)
  })
  return { material, folded, reduced, keyboard, offset, rim }
}

// 位移图只有胶囊外缘的几何法线，绝不读取页面像素。
function displacement(width: number, height: number) {
  const canvas = document.createElement('canvas')
  canvas.width = width
  canvas.height = height
  const context = canvas.getContext('2d')
  if (!context) return ''
  const map = context.createImageData(width, height)
  const r = height / 2
  for (let y = 0; y < height; y++) {
    for (let x = 0; x < width; x++) {
      const dx = x - Math.max(r, Math.min(width - r, x)), dy = y - r
      const d = Math.hypot(dx, dy)
      const u = Math.min(1, Math.max(0, (r - d) / Math.min(15, r / 2)))
      const p = 127 * (1 - Math.sqrt(u * (2 - u))) / (d || 1)
      const index = (y * width + x) * 4
      map.data[index] = 128 - dx * p
      map.data[index + 1] = 128 - dy * p
      map.data[index + 3] = 255
    }
  }
  context.putImageData(map, 0, 0)
  return canvas.toDataURL()
}
</script>

<template>
  <div ref="root" class="mobile-surface" :data-material="material" :class="{ 'm-folded': folded, 'm-keyboard': keyboard > 0 }"
    :style="{ '--m-dock-h': (offset || 68) + 'px', '--m-keyboard': keyboard + 'px' }">
    <div id="mobile-overlay-root" />
    <MobileShell class="m-app" :inert="Boolean(current)">
      <RouterView v-if="allowed && (route.name !== 'mobile-todo' || board)" :key="scope" />
      <div v-else-if="route.name === 'mobile-todo'" class="m-unavailable">
        <p>{{ companies?.loading ? '正在核对公司…' : '当前公司范围无法核实待办' }}</p>
        <RouterLink to="/mobile">返回今天</RouterLink>
      </div>
      <template #nav>
        <div id="mobile-composer" />
        <MobileNav v-show="!ask" class="m-nav m-glass" :class="{ 'm-refract': material === 3 && rim }"
          aria-label="主导航" :style="{ '--tab-count': visible.length }">
          <span v-show="index >= 0" aria-hidden="true" class="m-lens" :style="{ transform: 'translateX(' + index * 100 + '%)' }" />
          <MobileNavItem v-for="tab in visible" :key="tab.to" :label="tab.label" :route="tab.to" :active="tab.to === route.path">
            <component :is="tab.icon" :size="24" aria-hidden="true" />
          </MobileNavItem>
        </MobileNav>
      </template>
    </MobileShell>
    <MobileSheet v-if="activeDesktopCrystal" open :title="OBJECT_PROFILE_LABELS.object + '档案'" @update:open="closeDesktopCrystal()">
      <CrystalProfileLookup v-if="erpnextBoot" :key="activeDesktopCrystal.crystal" :crystal="activeDesktopCrystal.crystal"
        :step="activeDesktopCrystal.step" :selected-batch="activeDesktopCrystal.batch || ''" readonly
        @select="activeDesktopCrystal.batch = $event" />
    </MobileSheet>
    <ErpnextDocumentCard v-if="activeErpDocument" />
    <BottomSheet :open="Boolean(current)" :dismissible="!current?.locked()" @update:open="!$event && dismiss()">
      <div ref="outlet" class="m-outlet" />
    </BottomSheet>
    <svg v-if="material === 3 && rim" width="0" height="0" aria-hidden="true" class="m-optics">
      <defs><filter id="mobile-rim" x="0" y="0" width="100%" height="100%" color-interpolation-filters="sRGB">
        <feGaussianBlur in="SourceGraphic" stdDeviation="7" result="soft" />
        <feImage :href="rim" width="100%" height="100%" preserveAspectRatio="none" result="edge" />
        <feDisplacementMap in="soft" in2="edge" xChannelSelector="R" yChannelSelector="G" scale="18" />
      </filter></defs>
    </svg>
  </div>
</template>

<style>
body:has(.mobile-surface) .bizhub-pwa-notice[role="status"]:not(:has(button)) { top: calc(72px + env(safe-area-inset-top)); bottom: auto; pointer-events: none; }
.mobile-surface { position: fixed; inset: 0; background: var(--ds-bg); color: var(--ds-text); font-family: var(--ds-font); font-variant-numeric: tabular-nums; letter-spacing: 0; }
.mobile-surface .m-app[data-slot='mobile-shell'] { display: flex; flex-direction: column; position: fixed; inset: 0 0 var(--m-keyboard); touch-action: pan-y; overscroll-behavior-x: none; background: var(--ds-bg); padding-top: env(safe-area-inset-top); }
@media (display-mode: standalone) { .mobile-surface .m-app[data-slot='mobile-shell'] { padding-top: 0; } }
.mobile-surface [data-slot='mobile-shell-scroll'] { flex: 1 1 auto; min-height: 0; min-width: 0; overflow: clip auto; background: var(--ds-bg); scroll-padding-bottom: var(--m-tail); overscroll-behavior-x: none; }
.mobile-surface .m-app .m-nav { position: absolute; display: grid; grid-auto-columns: minmax(0,1fr); grid-auto-flow: column; z-index: 30; inset: auto max(18px,env(safe-area-inset-right)) var(--m-clear) max(18px,env(safe-area-inset-left)); min-height: 68px; padding: 6px; border: 0; --m-face: var(--m-nav-glass); }
.m-nav [data-slot='mobile-nav-item'] { display: flex; flex-flow: column; align-items: center; justify-content: center; position: relative; min-height: 56px; gap: 2px; padding: 5px 0; color: var(--ds-text); text-decoration: none; -webkit-tap-highlight-color: transparent; }
.m-nav [data-slot='mobile-nav-item'] span { color: inherit; font-size: var(--ds-fs-tag); font-weight: 500; line-height: 1.42; }
.m-nav [data-state='active'] svg { color: var(--m-blue); fill: color-mix(in srgb,currentColor 12%,transparent); }
.m-nav [data-state='active'] span { color: var(--ds-link); }
.m-lens { position: absolute; inset: 6px auto 6px 6px; width: calc((100% - 12px) / var(--tab-count)); border-radius: 999px; background: var(--m-lens); box-shadow: var(--m-edge); pointer-events: none; transition: transform var(--m-travel) cubic-bezier(.22,1,.36,1); }
.m-optics { position: absolute; pointer-events: none; }
.mobile-surface .ui-tabs { background: var(--ds-selected); border-radius: 16px; }
.mobile-surface .ui-tabs .ui-tabs__thumb { background: var(--ds-card); border-radius: 13px; box-shadow: var(--m-card-shadow); }
.mobile-surface .ui-tabs .ui-tabs__tab--active { color: var(--ds-link); }
/* 手机上分段标签的可点高度至少 44（审计 P2-3）：各页、账号抽屉里的分段统一在这里，不再各页自己补。 */
.mobile-surface .ui-tabs .ui-tabs__tab { min-height: 44px; }
.mobile-surface .ui-tabs .ui-tabs__count { opacity: 1; }
.m-unavailable { padding: 24px; }
#mobile-overlay-root { position: relative; z-index: 50; }
#mobile-overlay-root .bottom-sheet-overlay { background: var(--m-scrim); }
#mobile-overlay-root .bottom-sheet-content { bottom: var(--m-keyboard); max-height: min(90dvh, calc(100dvh - var(--m-keyboard) - env(safe-area-inset-top))); background: var(--ds-card); color: var(--ds-text); border-radius: 30px 30px 0 0; }
#mobile-overlay-root .bottom-sheet-content > .touch-pan-y { touch-action: pan-y pinch-zoom; }
#mobile-overlay-root .bottom-sheet-content .w-10 { width: 40px; height: 6px; background: var(--ds-line-strong); }
</style>
