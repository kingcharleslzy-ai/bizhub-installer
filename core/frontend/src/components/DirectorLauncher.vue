<script setup lang="ts">
import { computed, getCurrentScope, nextTick, onBeforeUnmount, onMounted, onScopeDispose, ref, shallowRef, watch, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Mic, Search } from '@lucide/vue'
import { frappeRequest, Tooltip } from 'frappe-ui'
import { getSupervisorViews } from '../api'
import { VIEW_CATALOG, VIEW_CATALOG_PINYIN_FULL, VIEW_CATALOG_PINYIN_INITIALS } from '@bizhub-desktop-profile/generated/viewCatalog'
import type { ViewCatalogEntry } from '../profileContract'
import { erpnextBoot } from '../erpnext/session'
import { canExposePathOnCurrentSurface, isBizHubDesktopShell, isOnlineTrial } from '../productSurface'
import { isPwaStandalone } from '../pwaUpdate'
import { DOCUMENT_LABELS } from '../erpnext/attention'
import { translateErpWords } from '../erpnext/write/nativeDocOps'
import { authEpoch, canAccessPath, ENTRY_PERMISSION, getCurrentAccountName, hasPermission, isAuthenticated, isEntryOnlyAccount, roleLanding } from '../stores/auth'
import { useHoldToTalk } from '../composables/useHoldToTalk'
import { tvShellBridge } from '../voiceCapture'
import { closeTopEvidenceViewer } from '@bizhub-shared/components/EvidenceViewer.vue'
import { closeTopDetailPanel } from './ui/UiDetailPanel.vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import SupervisorResultCard from './supervisor/SupervisorResultCard.vue'
import { openErpDocument } from '../erpnext/documentCard'
import { useSupervisorStore } from '../composables/useSupervisorStore'
import { setPwaUpdateHold } from '../pwaUpdate'
import { privacyLocked } from '../privacyMask'
import {
  buildExtHref,
  correctHomophones,
  extractRuntimeExtViews,
  isExtViewPath,
  launcherEnterAction,
  paletteViews,
  resolveDirectTarget,
  searchViews,
  type LauncherRow,
} from '../viewCatalogNavigation'

// 左下角搜索（⌘K）里的“单据与档案”（事项 #229）：只接 ERPNext 官方自带的两个读口，不自建搜索表、不写后端搜索。
// - 主搜官方全局搜索 frappe.utils.global_search.search：单号、完整客户名都在索引里（12-13 正式站只读实测）。
// - 中文半截词（“谢先生”搜不到“广州谢先生”）和货品（不在全局索引）用官方下拉搜索 frappe.desk.search.search_link 补客户、供应商、货品。
// 两个读口都按当前登录本人的读权限在服务端过滤（v16 源码：global_search 先取可读单据类型、每条再 has_permission；search_link 同样按本人权限），
// 前端不另做权限。只显示单据类型、名称和编号，不显示正文片段，所以遮挡（小眼睛）开着也不会露金额。
// 在线试用版不发（试用包里没录这些请求，官网试用保持零外部请求）。
type LauncherDocHit = { doctype: string; name: string; title: string }

const MIN_CHARS = 2
const DEBOUNCE_MS = 280
// 一行一条、最多 6 条：页面、单据、“问总管”三组在浮层里一屏看得全。
const MAX_HITS = 6
const MASTER_LIMIT = 3
const GLOBAL_LIMIT = 20
// 官方下拉搜索补的三类主档（全局索引对中文半截词和货品搜不全）。
const MASTER_DOCTYPES = ['Customer', 'Supplier', 'Item']
// 内部记录不进结果：待办、评论、改动记录、日志、预先生成的报表、邮件和私人笔记（总管对话记在笔记里）对“找单据”没有用，
// 实测全局搜索里待办最多，会把真单据挤出去。
const NOISE_DOCTYPES = new Set([
  'ToDo', 'Comment', 'Version', 'Activity Log', 'Access Log', 'View Log', 'Route History', 'Error Log', 'Scheduled Job Log',
  'Prepared Report', 'Communication', 'Email Queue', 'Notification Log', 'Note', 'File', 'Deleted Document',
])

type GlobalRow = { doctype?: string; name?: string; title?: string | null }
type LinkRow = { value?: string; label?: string | null }

const stripTags = (value: string) => value.replace(/<[^>]*>/g, ' ').replace(/\s+/g, ' ').trim()

function useLauncherDocSearch(options: { query: Ref<string>; enabled: () => boolean }) {
  const hits = ref<LauncherDocHit[]>([])
  const loading = ref(false)
  const translated = ref<Record<string, string>>({})
  // 本人没有读权限的主档（服务端回 403）记下，这个账号不再去问，免得每敲一个字都报一次错。
  const denied = new Map<string, Set<string>>()
  let timer: number | undefined
  let controller: AbortController | null = null
  let seq = 0
  let hitsFor = ''

  function clear() {
    seq += 1
    window.clearTimeout(timer)
    controller?.abort()
    controller = null
    hits.value = []
    hitsFor = ''
    loading.value = false
  }

  // 单据中文名和单据卡同一套：DOCUMENT_LABELS，没登记的按 Frappe 自带翻译。
  function labelOf(doctype: string) {
    return DOCUMENT_LABELS[doctype] || translated.value[doctype] || doctype
  }

  async function translateLabels(list: LauncherDocHit[]) {
    const unknown = [...new Set(list.map((hit) => hit.doctype))].filter((doctype) => !DOCUMENT_LABELS[doctype] && !translated.value[doctype])
    if (!unknown.length) return
    const words = await translateErpWords(unknown)
    if (Object.keys(words).length) translated.value = { ...translated.value, ...words }
  }

  async function run(text: string) {
    const mine = ++seq
    controller?.abort()
    const ctrl = new AbortController()
    controller = ctrl
    loading.value = true
    const account = getCurrentAccountName() || ''
    const blocked = denied.get(account) || new Set<string>()
    const masters = MASTER_DOCTYPES.filter((doctype) => !blocked.has(doctype))
    const get = <T>(url: string, params: Record<string, unknown>) =>
      frappeRequest<T>({ url, method: 'GET', params, signal: ctrl.signal })
    const [global, ...links] = await Promise.allSettled([
      get<GlobalRow[]>('frappe.utils.global_search.search', { text, start: 0, limit: GLOBAL_LIMIT }),
      ...masters.map((doctype) => get<LinkRow[]>('frappe.desk.search.search_link', { doctype, txt: text, page_length: MASTER_LIMIT })),
    ])
    // 只认最后一次：打字快时旧请求回来晚了也不盖掉新结果。
    if (mine !== seq) return
    const merged: LauncherDocHit[] = []
    const seen = new Set<string>()
    const push = (hit: LauncherDocHit) => {
      const key = `${hit.doctype}\u0000${hit.name}`
      if (!hit.doctype || !hit.name || NOISE_DOCTYPES.has(hit.doctype) || seen.has(key)) return
      seen.add(key)
      merged.push(hit)
    }
    links.forEach((result, index) => {
      const doctype = masters[index]!
      if (result.status === 'rejected') {
        if ((result.reason as { status?: number } | undefined)?.status === 403) {
          blocked.add(doctype)
          denied.set(account, blocked)
        }
        return
      }
      for (const row of Array.isArray(result.value) ? result.value : []) {
        const name = String(row.value || '')
        push({ doctype, name, title: stripTags(String(row.label || '')) || name })
      }
    })
    if (global.status === 'fulfilled' && Array.isArray(global.value)) {
      for (const row of global.value) {
        const name = String(row.name || '')
        push({ doctype: String(row.doctype || ''), name, title: stripTags(String(row.title || '')) || name })
      }
    }
    hits.value = merged.slice(0, MAX_HITS)
    hitsFor = text
    loading.value = false
    void translateLabels(hits.value)
  }

  watch(() => [options.query.value, options.enabled()] as const, ([query, on]) => {
    window.clearTimeout(timer)
    const text = query.trim()
    if (!on || isOnlineTrial() || [...text].length < MIN_CHARS) {
      clear()
      return
    }
    // 接着往下打（新词以上次搜的词开头）先留着上次的结果，列表不跳；改成别的词就先撤掉，免得回车点到不相干的旧结果。
    if (hitsFor && !text.startsWith(hitsFor)) {
      hits.value = []
      hitsFor = ''
    }
    timer = window.setTimeout(() => { void run(text) }, DEBOUNCE_MS)
  })
  if (getCurrentScope()) onScopeDispose(clear)

  return { hits, loading, labelOf, clear }
}

const MAX_CANDIDATES = 8
const VOICE_MAX_MS = 30_000

const route = useRoute()
const router = useRouter()
const supervisor = useSupervisorStore()

const open = ref(false)
const query = ref('')
const activeIndex = ref(0)
const userSelected = ref(false)
const inputRef = ref<HTMLInputElement | null>(null)
const voiceEnabled = ref(false)
const supervisorLauncherExtViews = shallowRef<ViewCatalogEntry[] | null>(null)
const launcherExtViews = computed<ViewCatalogEntry[]>(() => {
  if (supervisorLauncherExtViews.value !== null) return supervisorLauncherExtViews.value
  const pack = erpnextBoot.value?.bizhub_profile_pack as { customViews?: unknown } | null | undefined
  return extractRuntimeExtViews(pack?.customViews, VIEW_CATALOG)
})
const launcherCatalog = computed<readonly ViewCatalogEntry[]>(() => (
  launcherExtViews.value.length ? [...VIEW_CATALOG, ...launcherExtViews.value] : VIEW_CATALOG
))

let restoreFocus: HTMLElement | null = null
let enabledFor: string | null = null
let enabledRequestSeq = 0
let spaceHeld = false
let pointerHeld = false
let holdKeyHeld = ''

const available = computed(() => {
  const path = route.path
  return isAuthenticated()
    && path !== '/login'
    && path !== '/error'
    && path !== '/mobile'
    && !path.startsWith('/mobile/')
})

// 自然语言提问统一走唯一的新版总管 AG-UI 引擎：
// 有右侧边栏时交由边栏展示；无边栏场景（如电视大屏账号或窄窗）在浮层下方以极简只读条显示最新一条总管答复。
const handoffToSupervisor = computed(() => supervisor.dockAvailable.value && supervisor.canAsk.value)
const canAskInline = computed(() => !handoffToSupervisor.value && supervisor.canAsk.value && available.value)
const askAvailable = computed(() => handoffToSupervisor.value || canAskInline.value)
const inlineAsked = ref(false)
const latestInlineMessage = computed(() => {
  if (!inlineAsked.value || handoffToSupervisor.value) return null
  const list = supervisor.messages.value
  for (let i = list.length - 1; i >= 0; i -= 1) {
    if (list[i]?.role === 'assistant') return list[i]
  }
  return null
})
const voiceAvailable = computed(() => voiceEnabled.value
  && available.value
  && canAccessPath('/supervisor')
  && hasPermission('alerts.read'))

// 电视这类按角色落脚的账号：放大浮层字号，按住遥控器语音键在任何页面说话、松开切页或提问。
const screenLanding = computed(() => {
  void authEpoch.value
  return roleLanding()
})
const voiceHoldKeys = computed(() => new Set(screenLanding.value?.voiceHoldKeys || []))

function voiceContext() {
  const currentView = VIEW_CATALOG.find((item) => item.route.name === route.name)
  return {
    pageTitle: currentView?.title || (typeof document !== 'undefined' ? document.title.trim() : ''),
  }
}

const voice = useHoldToTalk({
  available: () => voiceAvailable.value,
  context: voiceContext,
  onPartial: (text) => { query.value = text },
  onFinal: (text) => {
    const spoken = correctHomophones(text, VIEW_CATALOG, VIEW_CATALOG_PINYIN_FULL)
    if (spoken) void submitText(spoken)
    else voice.error.value = '没有听清，请再说一次'
  },
  onReset: () => {
    spaceHeld = false
    pointerHeld = false
    holdKeyHeld = ''
  },
  maxMs: VOICE_MAX_MS,
})
const { state: voiceState, level: voiceLevel, error: voiceError } = voice

function canAccessLauncherPath(path: string): boolean {
  const extView = launcherExtViews.value.find((item) => item.route_path === path)
  if (!extView) return canAccessPath(path)
  if (hasPermission('desk.open')) return false
  if (isEntryOnlyAccount()) return extView.permissions.includes(ENTRY_PERMISSION)
  return !extView.permissions.length || extView.permissions.some(hasPermission)
}

function canExposeLauncherPath(path: string): boolean {
  const extView = launcherExtViews.value.find((item) => item.route_path === path)
  if (!extView) return canExposePathOnCurrentSurface(path)
  const installedSurface = isPwaStandalone() || isBizHubDesktopShell()
  return !installedSurface || extView.surface.desktop
}

const openable = computed(() => (open.value
  ? paletteViews(launcherCatalog.value, { canAccessPath: canAccessLauncherPath, canExposePath: canExposeLauncherPath })
  : []))
const hits = computed(() => searchViews(openable.value, query.value, VIEW_CATALOG_PINYIN_INITIALS).slice(0, MAX_CANDIDATES))
const directTarget = computed(() => resolveDirectTarget(hits.value))
// 单据与档案：ERPNext 官方全局搜索＋官方下拉搜索（见 useLauncherDocSearch）。说话的过程中不搜，免得半句话一路发请求。
const docSearch = useLauncherDocSearch({ query, enabled: () => open.value && available.value && voiceState.value === 'idle' })
const { hits: docHits, loading: docLoading, labelOf: docLabel } = docSearch

const rows = computed<LauncherRow[]>(() => {
  const text = query.value.trim()
  return [
    ...hits.value.map((hit): LauncherRow => ({ kind: 'view', view: hit.view, section: 'pages' })),
    ...(text ? docHits.value.map((hit): LauncherRow => ({ kind: 'doc', ...hit })) : []),
    ...(askAvailable.value && text ? [{ kind: 'ask', text } as LauncherRow] : []),
  ]
})

const highlightedIndex = computed(() => {
  if (userSelected.value) return activeIndex.value
  if (directTarget.value) {
    return rows.value.findIndex((row) => row.kind === 'view' && row.view.view_id === directTarget.value?.view_id)
  }
  if (!hits.value.length) return rows.value.findIndex((row) => row.kind === 'ask')
  return -1
})

const pageRows = computed(() => rows.value
  .map((row, index) => ({ row, index }))
  .filter((item): item is { row: Extract<LauncherRow, { kind: 'view' }>; index: number } => item.row.kind === 'view'))
const docRows = computed(() => rows.value
  .map((row, index) => ({ row, index }))
  .filter((item): item is { row: Extract<LauncherRow, { kind: 'doc' }>; index: number } => item.row.kind === 'doc'))
const askRowIndex = computed(() => rows.value.findIndex((row) => row.kind === 'ask'))
const listRef = ref<HTMLElement | null>(null)
// ↑↓ 选到列表外面的行时滚到看得见。
watch(activeIndex, () => {
  if (!userSelected.value) return
  void nextTick(() => listRef.value?.querySelector<HTMLElement>('.command-palette-option.active')?.scrollIntoView({ block: 'nearest' }))
})

function editableTarget(target: EventTarget | null) {
  if (!(target instanceof HTMLElement)) return false
  if (target.isContentEditable) return true
  return ['INPUT', 'TEXTAREA', 'SELECT'].includes(target.tagName)
}

async function refreshEnabled() {
  const current = `${getCurrentAccountName()}:${authEpoch.value}`
  if (enabledFor === current) return
  enabledFor = current
  const seq = ++enabledRequestSeq
  try {
    const payload = await getSupervisorViews()
    if (seq !== enabledRequestSeq || `${getCurrentAccountName()}:${authEpoch.value}` !== current) return
    voiceEnabled.value = Boolean(payload?.director_voice_enabled)
    if (payload?.profile_pack_loaded === false) {
      enabledFor = null
      return
    }
    supervisorLauncherExtViews.value = extractRuntimeExtViews(payload?.views, VIEW_CATALOG)
  } catch {
    if (seq === enabledRequestSeq) {
      voiceEnabled.value = false
      supervisorLauncherExtViews.value = null
      enabledFor = null
    }
  }
}

watch(authEpoch, () => {
  enabledRequestSeq += 1
  enabledFor = null
  supervisorLauncherExtViews.value = null
})

watch(query, () => {
  userSelected.value = false
  activeIndex.value = 0
})

async function openLauncher(focusInput = true) {
  if (!available.value) return
  if (!open.value) restoreFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
  open.value = true
  void refreshEnabled()
  await nextTick()
  if (focusInput) inputRef.value?.focus()
  else if (document.activeElement === inputRef.value) inputRef.value?.blur()
}

function closeLauncher() {
  voice.cancel()
  voiceError.value = ''
  inlineAsked.value = false
  open.value = false
  query.value = ''
  restoreFocus?.focus?.()
  restoreFocus = null
}

async function openView(view: ViewCatalogEntry) {
  closeLauncher()
  if (isExtViewPath(view.route_path)) {
    window.location.assign(buildExtHref(view.route_path, view.route.query))
    return
  }
  await router.push({
    name: view.route.name,
    params: view.route.params || {},
    query: view.route.query || {},
  })
}

// 点单据：关掉搜索，原地滑出官方单据卡（和总管答复里“查看单据”同一个入口）。
function openInlineResultView(view: { path: string; query?: Record<string, string> }) {
  if (!canAccessLauncherPath(view.path) || !canExposeLauncherPath(view.path)) return
  closeLauncher()
  if (isExtViewPath(view.path)) {
    window.location.assign(buildExtHref(view.path, view.query))
    return
  }
  void router.push({ path: view.path, query: view.query || {} })
}

function openDocument(doctype: string, name: string) {
  closeLauncher()
  openErpDocument(doctype, name)
}

function handoffAsk(text: string) {
  const content = text.trim()
  if (!content || !askAvailable.value) return
  if (handoffToSupervisor.value) {
    closeLauncher()
    supervisor.askFromLauncher(content)
    return
  }
  query.value = ''
  inlineAsked.value = true
  void supervisor.send(content)
}

function runEnter(selectedIndex: number | null) {
  const action = launcherEnterAction({
    rows: rows.value,
    selectedIndex,
    directTarget: directTarget.value,
    text: query.value,
    askAvailable: askAvailable.value,
  })
  if (action.kind === 'open') void openView(action.view)
  else if (action.kind === 'doc') openDocument(action.doctype, action.name)
  else if (action.kind === 'ask') handoffAsk(action.text)
}

function moveSelection(step: number) {
  if (!rows.value.length) return
  const from = userSelected.value ? activeIndex.value : Math.max(highlightedIndex.value, step > 0 ? -1 : 0)
  userSelected.value = true
  activeIndex.value = (from + step + rows.value.length) % rows.value.length
}

function onInputKeydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Escape') {
    event.preventDefault()
    closeLauncher()
  } else if (event.key === 'ArrowDown') {
    event.preventDefault()
    moveSelection(1)
  } else if (event.key === 'ArrowUp') {
    event.preventDefault()
    moveSelection(-1)
  } else if (event.key === 'Enter') {
    event.preventDefault()
    runEnter(userSelected.value ? activeIndex.value : null)
  }
}

async function submitText(text: string) {
  await openLauncher(false)
  if (!open.value) return
  query.value = text
  await nextTick()
  runEnter(null)
}

function stopVoice() {
  spaceHeld = false
  pointerHeld = false
  holdKeyHeld = ''
  voice.stop()
}

function onMicPointerDown(event: PointerEvent) {
  if (event.button !== 0) return
  event.preventDefault()
  pointerHeld = true
  void voice.start()
}

function onMicRelease() {
  if (pointerHeld) stopVoice()
}

function onGlobalKeydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (voiceHoldKeys.value.has(event.key) && available.value) {
    event.preventDefault()
    if (!event.repeat && !holdKeyHeld && voiceAvailable.value && voiceState.value === 'idle') {
      holdKeyHeld = event.key
      void openLauncher(false)
      void voice.start()
    }
    return
  }
  if (open.value && event.key === 'Escape' && voiceState.value !== 'idle') {
    event.preventDefault()
    voice.cancel()
    return
  }
  if (open.value && event.key === ' ' && voiceAvailable.value && !editableTarget(event.target)
    && !event.metaKey && !event.ctrlKey && !event.altKey) {
    event.preventDefault()
    if (!event.repeat && !spaceHeld && voiceState.value === 'idle') {
      spaceHeld = true
      void voice.start()
    }
    return
  }
  if (event.key.toLowerCase() !== 'k' || !(event.metaKey || event.ctrlKey) || event.altKey || event.shiftKey) return
  if (open.value) {
    event.preventDefault()
    closeLauncher()
    return
  }
  if (!available.value || editableTarget(event.target)) return
  event.preventDefault()
  void openLauncher()
}

function onGlobalKeyup(event: KeyboardEvent) {
  if (holdKeyHeld && event.key === holdKeyHeld) {
    event.preventDefault()
    holdKeyHeld = ''
    stopVoice()
    return
  }
  if (event.key !== ' ' || !spaceHeld) return
  event.preventDefault()
  stopVoice()
}

function onWindowBlur() {
  stopVoice()
}

const voiceActive = computed(() => voiceState.value === 'starting' || voiceState.value === 'recording')
watch(voiceActive, (recording) => setPwaUpdateHold('director-dock', recording), { immediate: true })
const voiceMeterScale = computed(() => Math.min(1, voiceLevel.value * 4))

function parentTitle(view: ViewCatalogEntry) {
  if (!view.parent_view_id) return ''
  return VIEW_CATALOG.find((item) => item.view_id === view.parent_view_id)?.title || ''
}

watch(() => route.fullPath, () => {
  if (open.value && (!available.value || inlineAsked.value)) closeLauncher()
})

// 记录本会话进入过的电视大屏地址：即使是非电视专属账号在大屏上切去子业务页，遥控器返回栈也能退回大屏首页。
const lastBigscreenPath = ref('')
watch(
  () => [route.name, route.path] as const,
  ([name, path]) => {
    if (name === 'dashboard-marvis' || name === 'legacy-dashboard-marvis') {
      lastBigscreenPath.value = path
    }
  },
  { immediate: true },
)

void router.isReady().then(() => watch(available, (value) => {
  if (value) void refreshEnabled()
}, { immediate: true }))

// 电视小应用的遥控器按键快捷方式：提供本账号可打开页面目录与切页/三级返回栈钩子。
type TvShortcutWindow = Window & {
  __bizhubTvPages?: () => string
  __bizhubTvGo?: (path: string) => void
  __bizhubTvBack?: () => boolean
}

function exposeTvShortcuts(on: boolean) {
  const host = window as TvShortcutWindow
  if (!on) {
    host.__bizhubTvPages = undefined
    host.__bizhubTvGo = undefined
    host.__bizhubTvBack = undefined
    return
  }
  host.__bizhubTvBack = () => {
    // 第 1 级：搜索/语音浮层打开 → 关浮层
    if (open.value) {
      closeLauncher()
      return true
    }
    // 第 2 级：全屏原图查看器或详情抽屉打开 → 关顶层弹层
    if (closeTopEvidenceViewer() || closeTopDetailPanel()) {
      return true
    }
    // 第 3 级：在电视模式下位于子业务页 → 退回大屏首页
    const landingPath = screenLanding.value?.path || lastBigscreenPath.value
    if (landingPath && route.path !== landingPath && canAccessPath(landingPath)) {
      void router.push(landingPath)
      return true
    }
    return false
  }
  host.__bizhubTvPages = () => JSON.stringify(
    paletteViews(VIEW_CATALOG, { canAccessPath, canExposePath: canExposePathOnCurrentSurface })
      .map((view) => ({ path: view.route_path, title: view.title })),
  )
  host.__bizhubTvGo = (path: string) => {
    if (!canAccessPath(path) || !canExposePathOnCurrentSurface(path)) return
    void router.push(path)
  }
}

const tvShortcutsActive = computed(() => Boolean(tvShellBridge() || screenLanding.value || lastBigscreenPath.value))
watch(tvShortcutsActive, (on) => exposeTvShortcuts(on))

onMounted(() => {
  if (tvShortcutsActive.value) exposeTvShortcuts(true)
  window.addEventListener('keydown', onGlobalKeydown)
  window.addEventListener('keyup', onGlobalKeyup)
  window.addEventListener('blur', onWindowBlur)
})
onBeforeUnmount(() => {
  exposeTvShortcuts(false)
  window.removeEventListener('keydown', onGlobalKeydown)
  window.removeEventListener('keyup', onGlobalKeyup)
  window.removeEventListener('blur', onWindowBlur)
  voice.cancel()
  setPwaUpdateHold('director-dock', false)
})

defineExpose({ openLauncher, submitText })
</script>

<template>
  <div v-if="open" class="command-palette-backdrop" @mousedown.self="closeLauncher">
    <div class="command-palette" :class="{ 'command-palette--tv': screenLanding }" role="dialog" aria-modal="true" aria-label="搜页面">
      <label class="command-palette-field">
        <Search :size="16" aria-hidden="true" />
        <input
          ref="inputRef"
          v-model="query"
          class="command-palette-input"
          type="text"
          :placeholder="askAvailable ? '搜页面、跳单据，或直接回车问总管' : '输入或说出要打开的页面'"
          aria-label="搜页面输入"
          autocomplete="off"
          spellcheck="false"
          @keydown="onInputKeydown"
        />
        <span v-if="voiceState === 'recording'" class="director-voice-live">
          <span class="director-voice-meter" aria-hidden="true">
            <span :style="{ transform: `scaleX(${voiceMeterScale})` }" />
          </span>
          松开发送
        </span>
        <span v-else-if="voiceState === 'finishing'" class="director-voice-live">识别中…</span>
        <Tooltip v-if="voiceAvailable" text="按住说话，松开发送（浮层内也可按住空格）" :hover-delay="300">
          <button
            type="button"
            class="director-voice-button"
            :class="{ 'director-voice-button--active': voiceActive }"
            aria-label="按住说话"
            :aria-pressed="voiceActive"
            @pointerdown="onMicPointerDown"
            @pointerup="onMicRelease"
            @pointercancel="onMicRelease"
            @pointerleave="onMicRelease"
            @mousedown.prevent
            @touchstart.prevent
            @contextmenu.prevent
          >
            <Mic :size="16" aria-hidden="true" />
          </button>
        </Tooltip>
        <kbd>Esc</kbd>
      </label>
      <p v-if="voiceError" class="director-voice-error" role="alert">{{ voiceError }}</p>
      <div v-if="rows.length" ref="listRef" class="command-palette-list" role="listbox" aria-label="页面、单据候选">
        <template v-if="pageRows.length">
          <p class="command-palette-section">页面</p>
          <div
            v-for="{ row, index } in pageRows"
            :key="`page-${row.view.view_id}`"
            role="option"
            class="command-palette-option"
            :class="{ active: index === highlightedIndex }"
            :aria-selected="index === highlightedIndex"
            @mousemove="userSelected = true; activeIndex = index"
            @click="runEnter(index)"
          >
            <span class="command-palette-title">{{ row.view.title }}</span>
            <span v-if="parentTitle(row.view)" class="command-palette-parent">{{ parentTitle(row.view) }}</span>
            <span class="command-palette-description">{{ row.view.description }}</span>
          </div>
        </template>
        <!-- 只显示单据类型、名称和编号，不显示正文片段：遮挡开着也不露金额。 -->
        <template v-if="docRows.length">
          <p class="command-palette-section">单据与档案<span v-if="docLoading" class="command-palette-section-note">搜索中…</span></p>
          <div
            v-for="{ row, index } in docRows"
            :key="`doc-${row.doctype}-${row.name}`"
            role="option"
            class="command-palette-option command-palette-option--doc"
            :class="{ active: index === highlightedIndex }"
            :aria-selected="index === highlightedIndex"
            @mousemove="userSelected = true; activeIndex = index"
            @click="runEnter(index)"
          >
            <span class="command-palette-title">{{ row.title }}</span>
            <span class="command-palette-parent">{{ docLabel(row.doctype) }}</span>
            <span v-if="row.name !== row.title" class="command-palette-description">{{ row.name }}</span>
          </div>
        </template>
        <p v-if="askRowIndex >= 0" class="command-palette-section command-palette-section--ask">问总管</p>
        <div
          v-if="askRowIndex >= 0"
          role="option"
          class="command-palette-option command-palette-ask"
          :class="{ active: askRowIndex === highlightedIndex }"
          :aria-selected="askRowIndex === highlightedIndex"
          @mousemove="userSelected = true; activeIndex = askRowIndex"
          @click="runEnter(askRowIndex)"
        >
          <span class="command-palette-title">问总管：「{{ query.trim() }}」</span>
        </div>
      </div>
      <p v-else-if="query.trim()" class="command-palette-empty">没有可打开的视图</p>
      <p v-if="hits.length > 1 && !directTarget && !userSelected && !askAvailable" class="command-palette-hint">有多个候选，用 ↑↓ 选择后回车打开</p>
      <!-- 锁定时和总管消息流同一口径：整块换成占位、不播报（所有者 12-13 定）。 -->
      <div v-if="inlineAsked && !handoffToSupervisor" class="command-palette-inline-reply" :aria-live="privacyLocked ? 'off' : 'polite'">
        <p v-if="privacyLocked" class="command-palette-inline-muted">已遮住，解锁后显示</p>
        <p v-else-if="latestInlineMessage?.error" class="command-palette-inline-error">{{ latestInlineMessage.error }}</p>
        <p v-else-if="latestInlineMessage?.content" class="command-palette-inline-text">{{ latestInlineMessage.content }}</p>
        <p v-else-if="supervisor.busy.value" class="command-palette-inline-muted">总管正在核查…</p>
        <div v-if="!privacyLocked && latestInlineMessage?.uiActions?.length" class="command-palette-inline-actions">
          <template v-for="(action, idx) in latestInlineMessage.uiActions" :key="`tv-act-${idx}`">
            <button v-if="action.kind === 'open_doc'" type="button" class="command-palette-inline-btn" @click="openErpDocument(action.doctype, action.name)">
              查看单据 · {{ action.label || action.name }}
            </button>
            <ErpnextOriginals v-else-if="action.kind === 'show_evidence'" :doctype="action.doctype" :name="action.name" readonly />
            <SupervisorResultCard v-else-if="action.kind === 'result_table' || action.kind === 'result_metric'" :card="action"
              @open-view="openInlineResultView" />
          </template>
        </div>
      </div>
    </div>
  </div>
</template>

<style scoped>
.command-palette-backdrop {
  position: fixed;
  inset: 0;
  z-index: 1200;
  display: flex;
  align-items: flex-start;
  justify-content: center;
  padding-top: 12vh;
  background: rgb(22 19 15 / 0.32);
}

.command-palette {
  display: flex;
  flex-direction: column;
  width: min(560px, calc(100vw - 32px));
  max-height: 70vh;
  overflow: hidden;
  border: 1px solid var(--wb-line);
  border-radius: 10px;
  background: var(--wb-panel);
  color: var(--wb-text);
  box-shadow: var(--wb-shadow);
}

.command-palette--tv {
  width: min(680px, 58vw);
  max-height: 52vh;
  zoom: 1.6;
}

.command-palette-field {
  display: flex;
  flex: none;
  align-items: center;
  gap: 10px;
  padding: 12px 14px;
  border-bottom: 1px solid var(--wb-line-soft);
  color: var(--wb-muted);
}

.command-palette-input {
  flex: 1;
  min-width: 0;
  border: 0;
  outline: 0;
  background: transparent;
  color: var(--wb-text);
  font: inherit;
  font-size: 15px;
}

.command-palette-field kbd {
  padding: 1px 6px;
  border: 1px solid var(--wb-line);
  border-radius: 4px;
  color: var(--wb-muted);
  font-size: 11px;
}

.director-voice-button {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: 1px solid var(--wb-line);
  border-radius: 50%;
  background: transparent;
  color: var(--wb-muted);
  cursor: pointer;
  touch-action: none;
  user-select: none;
  -webkit-user-select: none;
}

.director-voice-button:hover {
  color: var(--wb-text);
}

.director-voice-button--active,
.director-voice-button--active:hover {
  border-color: var(--wb-red);
  background: var(--wb-red);
  color: #fff;
}

.director-voice-live {
  display: inline-flex;
  flex: none;
  align-items: center;
  gap: 6px;
  color: var(--wb-red);
  font-size: 12px;
}

.director-voice-meter {
  display: inline-block;
  width: 40px;
  height: 4px;
  overflow: hidden;
  border-radius: 2px;
  background: var(--wb-red-soft);
}

.director-voice-meter span {
  display: block;
  height: 100%;
  background: var(--wb-red);
  transform-origin: left center;
  transition: transform 90ms linear;
}

.director-voice-error {
  flex: none;
  margin: 0;
  padding: 6px 16px;
  border-bottom: 1px solid var(--wb-line-soft);
  color: var(--wb-red);
  font-size: 12px;
}

.command-palette-list {
  flex: 0 1 auto;
  max-height: 360px;
  min-height: 0;
  margin: 0;
  padding: 6px;
  overflow-y: auto;
}

.command-palette-section {
  margin: 4px 10px 2px;
  color: var(--wb-muted);
  font-size: 11px;
}

.command-palette-option.command-palette-option--doc {
  grid-template-columns: auto auto minmax(0, 1fr);
  align-items: baseline;
}

.command-palette-option--doc .command-palette-title {
  overflow: hidden;
  max-width: 20em;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.command-palette-option--doc .command-palette-description {
  grid-column: auto;
  overflow: hidden;
  justify-self: end;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.command-palette-section-note {
  margin-left: 8px;
}

.command-palette-option {
  display: grid;
  grid-template-columns: auto 1fr;
  gap: 2px 8px;
  padding: 8px 10px;
  border-radius: 6px;
  cursor: pointer;
}

.command-palette-option.active {
  background: var(--wb-accent-soft);
}

.command-palette-section--ask {
  margin-top: 6px;
  padding-top: 8px;
  border-top: 1px solid var(--wb-line-soft);
}

.command-palette-section--ask:first-child {
  margin-top: 4px;
  padding-top: 0;
  border-top: 0;
}

.command-palette-title {
  font-weight: 600;
}

.command-palette-parent {
  justify-self: start;
  color: var(--wb-muted);
  font-size: 12px;
}

.command-palette-description {
  grid-column: 1 / -1;
  color: var(--wb-muted);
  font-size: 12px;
}

.command-palette-empty,
.command-palette-hint {
  margin: 0;
  padding: 10px 16px;
  color: var(--wb-muted);
  font-size: 12px;
}

.command-palette-inline-reply {
  padding: 10px 16px 14px;
  border-top: 1px solid var(--wb-line-soft);
  max-height: 220px;
  overflow-y: auto;
  font-size: 13px;
  line-height: 1.55;
  white-space: pre-wrap;
}

.command-palette-inline-text {
  margin: 0;
  color: var(--wb-text);
}

.command-palette-inline-muted {
  margin: 0;
  color: var(--wb-muted);
}

.command-palette-inline-error {
  margin: 0;
  color: var(--wb-red);
}

.command-palette-inline-actions {
  display: flex;
  flex-direction: column;
  gap: 8px;
  margin-top: 8px;
}

.command-palette-inline-btn {
  align-self: flex-start;
  padding: 4px 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: 999px;
  background: var(--ds-card-soft);
  color: var(--ds-text);
  font: inherit;
  font-size: 12px;
  cursor: pointer;
}
</style>
