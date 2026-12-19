// Management-shell navigation badges.  业务模块（生长、加工、销售、采购、库存及其关联模块、物流）的异常数和“关注 N”
// 不另外算：和“异常和关注”工作台同一份原生待办直读（erpnext/attention.ts 的 useSharedAttentionBoard——同一份
// ToDo、Comment、读单失败缓存，同一条 attentionTabOf 分法），导航上写的数就是工作台“异常 X／关注 Y”标签上的数。
// 两处不是原生待办的角标（工作台入口 /messages 的消息平台异常、运行预警入口的外部同步）仍读老后台
// `/api/supervisor/nav-badges` 那两项，顺带拿规则中文名。
// Inside the sales module the 待发货 item also shows its due-not-shipped count,
// read from the same ERPNext Sales Order list and due rule as the plan page.
// A resolution action closes its attention through the backend targeted
// recheck and publishes ATTENTION_CHANGED_EVENT, which re-reads immediately.
// Changes made anywhere else arrive over one `/api/attention/stream` connection
// (W70): each new list version re-reads the badges and tells open anomaly pages
// (ATTENTION_LIST_CHANGED_EVENT).  Without the stream the shell polls
// `/api/attention/version` every 30 s and re-reads only when it moves.
// The connection lifecycle lives in shared-frontend/src/liveStream.ts; the same
// connection's `data_version` and the shell's load/visible/focus/route checks
// feed the business-version sync (dataVersionSync), which keeps page caches fresh.
import type { ComputedRef } from 'vue'
import { computed, effectScope, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { createLiveStream } from '@bizhub-shared/liveStream'
import {
  ATTENTION_CHANGED_EVENT,
  ATTENTION_LIST_CHANGED_EVENT,
  AttentionStreamUnavailable,
  dataVersionSync,
  getAttentionVersion,
  getNavBadges,
  openAttentionStream,
} from '../api'
import { modulesOf, useSharedAttentionBoard } from '../erpnext/attention'
import { salesOrderLines, useDueOrders } from '../erpnext/sales'
import { ensureErpnextSession } from '../erpnext/session'
import { createNavBadgeLoadScheduler } from '../navBadgeSchedule'
import { isAuthenticated } from '../stores/auth'
import { attentionCount } from '../types/attention'
import { setAttentionRuleLabels } from '../utils/businessText'

export type NavBadge = {
  count: number
  tone: 'warning' | 'danger' | 'unknown'
  title?: string
  // 部分模块读取失败、总数未知：角标显示“?”，count 是已读到的条数。
  partial?: boolean
}

export const SALES_PLAN_DUE_BADGE_KEY = '/sales/plans'

// Route changes reuse a fresh read for this long; list changes always re-read.
const NAV_BADGE_CACHE_MS = 180000
// Route-change reads and opening the push stream wait for the page's own data.
// The first read after the shell renders only waits for the first idle moment.
const NAV_BADGE_DELAY_MS = 6500
const NAV_BADGE_IDLE_TIMEOUT_MS = 1500
export const ATTENTION_VERSION_POLL_MS = 30000
// 应用壳唯一那条推送连着：页面不再定时轮询，断线时才补读。
let attentionStreamHealthy = false
export const isAttentionStreamHealthy = () => attentionStreamHealthy

// 业务模块（企业登记的 attentionModules 的键）→ 导航角标键。子模块登记为“也在库存里显示”（presentedIn），
// 所以侧栏库存和库存的“异常”项数的是库存及其关联模块（每条事只属一个模块，不会数两遍），子模块页签只数自己的条目。
export const MODULE_BADGE_KEYS: Record<string, string[]> = {
  growth: ['/growth', '/growth/anomalies'],
  processing: ['/processing', '/processing/anomalies'],
  sales: ['/trade', '/sales/anomalies'],
  procurement: ['/procurement', '/procurement/anomalies'],
  inventory: ['/inventory', '/inventory/anomalies'],
  platinum: ['/inventory/platinum'],
  logistics: ['/logistics', '/logistics/anomalies'],
}
// 不是原生待办的两处角标：工作台入口的消息平台异常、运行预警入口的外部同步，读老后台那一份。
const LEGACY_BADGE_KEYS: Record<string, string[]> = {
  wechat: ['/messages'],
  external_sync: ['/ops/external-sync'],
}
const LEGACY_BADGE_ALL_KEYS = Object.values(LEGACY_BADGE_KEYS).flat()

// Section tabs without an explicit badge key fall back to their own route.  The
// batch inventory tab shares `/inventory` with the sidebar 库存 item but has no anomaly
// count of its own, so it stays unlit.
const UNBADGED_SECTION_TABS = new Set(['/inventory'])

export function sectionBadgeKey(item: { to: string; badgeKey?: string }) {
  if (item.badgeKey) return item.badgeKey
  return UNBADGED_SECTION_TABS.has(item.to) ? '' : item.to
}

export function toPositiveCount(value: unknown) {
  const count = Math.round(Number(value || 0))
  return Number.isFinite(count) && count > 0 ? count : 0
}

function severityTone(value: unknown): NavBadge['tone'] {
  return ['blocked', 'critical', 'danger', 'error'].includes(String(value || '').toLowerCase()) ? 'danger' : 'warning'
}

function legacyBadgesFromCounts(payload: any): Record<string, NavBadge> {
  const next: Record<string, NavBadge> = {}
  const entries = { ...(payload?.modules || {}), ...(payload?.groups || {}) }
  for (const [name, keys] of Object.entries(LEGACY_BADGE_KEYS)) {
    const entry = entries[name]
    const count = attentionCount(entry?.count, entry?.status, 0)
    if (count === null) {
      const known = toPositiveCount(entry?.known_count)
      const title = `部分读取失败，总数未知（已读到 ${known} 条）`
      for (const key of keys) next[key] = { count: known, tone: 'warning', title, partial: true }
      continue
    }
    if (!count) continue
    for (const key of keys) next[key] = { count, tone: severityTone(entry?.severity) }
  }
  return next
}

// 侧栏“到期未发”：和销售计划页同一份 ERPNext 销售订单（同一缓存键）、同一条“到期未发”认法。
async function readDuePlanOrderCount(): Promise<number> {
  if (await ensureErpnextSession() !== 'ready') throw new Error('erpnext_session_unavailable')
  const scope = effectScope(true)
  try {
    return await scope.run(() => new Promise<number>((resolve, reject) => {
      const orders = useDueOrders()
      watch(() => [orders.data, orders.error] as const, ([data, error]) => {
        if (error) reject(error)
        else if (data) resolve(salesOrderLines(data, 'due').length)
      }, { immediate: true })
    }))!
  } finally {
    scope.stop()
  }
}

async function settleRequest<T>(request: () => Promise<T>): Promise<PromiseSettledResult<T>> {
  try {
    return { status: 'fulfilled', value: await request() }
  } catch (reason) {
    return { status: 'rejected', reason }
  }
}

function runWhenIdle(callback: () => void) {
  const requestIdle = (window as any).requestIdleCallback
  if (typeof requestIdle === 'function') {
    requestIdle(callback, { timeout: NAV_BADGE_IDLE_TIMEOUT_MS })
    return
  }
  window.setTimeout(callback, 0)
}

export type NavBadgeShellState = {
  isStandaloneRoute: ComputedRef<boolean>
  isImmersiveRoute: ComputedRef<boolean>
  isMobileProductRoute: ComputedRef<boolean>
}

export function useNavBadges(shell: NavBadgeShellState) {
  const route = useRoute()
  const { isStandaloneRoute, isImmersiveRoute, isMobileProductRoute } = shell
  // 和“异常和关注”工作台同一份读数：待办、评论、读单失败都只读一份，分法（attentionTabOf）也只这一条。
  const board = useSharedAttentionBoard()
  // 外壳不显示导航时（登录页、大屏、手机页）角标一律不亮；退到登录页后共用那份读数还留着，也不能漏出来。
  const shellActive = ref(false)
  const legacyBadges = ref<Record<string, NavBadge>>({})
  const planBadge = ref<NavBadge | null>(null)
  // 模块异常数：待办和评论都读回来了、读单失败也核过了才显示（和工作台“异常”标签同一个就绪条件）。
  const moduleBadges = computed<Record<string, NavBadge>>(() => {
    const next: Record<string, NavBadge> = {}
    if (!shellActive.value || !board.ready.value || !board.failures.ready.value) return next
    const counts = new Map<string, number>()
    for (const item of board.items.value) {
      if (board.tabOf(item, false) !== 'anomaly') continue
      for (const module of modulesOf(item)) counts.set(module, (counts.get(module) || 0) + 1)
    }
    for (const [module, keys] of Object.entries(MODULE_BADGE_KEYS)) {
      const count = counts.get(module) || 0
      if (count) for (const key of keys) next[key] = { count, tone: 'warning' }
    }
    return next
  })
  // “关注 N”只挂在各模块“异常”项上（App.vue 只在那里读）：待办读到了就显示，和工作台“关注”标签同一个就绪条件。
  const navWatchCounts = computed<Record<string, number>>(() => {
    const next: Record<string, number> = {}
    if (!shellActive.value || !board.open.data) return next
    const counts = new Map<string, number>()
    for (const item of board.items.value) {
      if (board.tabOf(item, false) !== 'watch') continue
      for (const module of modulesOf(item)) counts.set(module, (counts.get(module) || 0) + 1)
    }
    for (const [module, keys] of Object.entries(MODULE_BADGE_KEYS)) {
      const count = counts.get(module) || 0
      if (count) for (const key of keys) next[key] = count
    }
    return next
  })
  const navBadges = computed<Record<string, NavBadge>>(() => ({
    ...legacyBadges.value,
    ...moduleBadges.value,
    ...(planBadge.value ? { [SALES_PLAN_DUE_BADGE_KEY]: planBadge.value } : {}),
  }))
  // Last successful legacy read: a later failed read (timeout, restart) keeps
  // these numbers; "!" only shows while no read has ever succeeded.
  let lastLegacyBadges: Record<string, NavBadge> | null = null
  let navBadgeLastLoadedAt = 0
  let stopBadgeListeners = () => {}
  let salesPlanDueLoaded = false
  let started = false

  function onSalesRoute() {
    return /^\/(legacy\/)?sales(\/|$)/.test(route.path)
  }

  function badgeShellActive() {
    return route.name !== 'login' && !isStandaloneRoute.value && !isImmersiveRoute.value && !isMobileProductRoute.value && isAuthenticated()
  }

  function syncShellActive() {
    shellActive.value = badgeShellActive()
    if (!shellActive.value) {
      legacyBadges.value = {}
      planBadge.value = null
    }
  }

  function shouldSkipNavBadgeLoad(force: boolean) {
    syncShellActive()
    if (!shellActive.value) return true
    if (onSalesRoute() && !salesPlanDueLoaded) return false
    return !force && navBadgeLastLoadedAt > 0 && Date.now() - navBadgeLastLoadedAt < NAV_BADGE_CACHE_MS
  }

  // 共用那份读数重读一遍：登上 ERPNext 后读待办、它下面的评论和读单失败（和工作台 readNow 同一步骤）。
  async function reloadBoard() {
    if (await ensureErpnextSession() !== 'ready') throw new Error('erpnext_session_unavailable')
    await board.reload()
    board.failures.refresh()
  }

  // One timer, one read in flight; a forced refresh (attention event, return
  // to the window) is never postponed or downgraded by a later route-change
  // read, and one arriving mid-read runs again afterwards (navBadgeSchedule.ts).
  const badgeLoads = createNavBadgeLoadScheduler({
    load: (force) => loadNavBadges({ force }),
    runWhenIdle,
  })

  function scheduleNavBadgeLoad(delay = NAV_BADGE_DELAY_MS, force = false) {
    badgeLoads.schedule({ delayMs: delay, force })
  }

  async function loadNavBadges(options: { force?: boolean } = {}) {
    const force = options.force === true
    if (shouldSkipNavBadgeLoad(force)) {
      return
    }
    const withSalesPlans = onSalesRoute()
    const [result, planResult] = await Promise.all([
      settleRequest(() => getNavBadges()),
      withSalesPlans
        ? settleRequest(readDuePlanOrderCount)
        : Promise.resolve(null),
      settleRequest(reloadBoard),
    ])
    if (route.name === 'login' || isImmersiveRoute.value || !isAuthenticated()) return
    if (result.status === 'fulfilled') {
      setAttentionRuleLabels(result.value.data?.rule_labels)
      legacyBadges.value = legacyBadgesFromCounts(result.value.data)
      lastLegacyBadges = { ...legacyBadges.value }
    } else if (lastLegacyBadges) {
      // Keep the last good counts; the next read retries.
      legacyBadges.value = { ...lastLegacyBadges }
    } else {
      legacyBadges.value = {}
      for (const key of LEGACY_BADGE_ALL_KEYS) legacyBadges.value[key] = { count: 0, tone: 'unknown' }
    }
    if (planResult?.status === 'fulfilled') {
      salesPlanDueLoaded = true
      const due = planResult.value
      planBadge.value = due ? { count: due, tone: 'warning', title: `${due} 批到期未发` } : null
    }
    // A failed read is never fresh: the next route change retries.
    navBadgeLastLoadedAt = result.status === 'fulfilled' ? Date.now() : 0
  }

  // ---- 推送与版本：应用壳唯一一条推送连接（shared-frontend/src/liveStream.ts），
  // attention 版本驱动角标与异常页，data_version 交给业务版本复核（dataVersionSync）。
  // 流不可用时 30 s 轮询 attention 版本（角标）；业务版本的断线轮询由 dataVersionSync 自己管。
  let versionPollTimer: number | null = null
  let knownVersion = ''
  // The stream opens with the first (delayed) badge read so it never competes
  // with the primary route data of the first page.
  let streamReady = false
  let streamStartTimer: number | null = null
  let stopVersionChange = () => {}

  // The first push also reconciles pages read before the delayed stream opened.
  function acceptAttentionVersion(version: string) {
    if (!version) return
    const first = knownVersion === ''
    const changed = !first && version !== knownVersion
    knownVersion = version
    if (!first && !changed) return
    if (changed) scheduleNavBadgeLoad(0, true)
    window.dispatchEvent(new CustomEvent(ATTENTION_LIST_CHANGED_EVENT, { detail: { version } }))
  }

  const liveStream = createLiveStream({
    open: ({ onEvent, onChunk }) => openAttentionStream({ onEvent, onChunk }),
    wanted: () => started && streamReady && badgeShellActive() && document.visibilityState === 'visible',
    onEvent: (event, data) => {
      if (data && typeof data === 'object' && 'data_version' in data) dataVersionSync.accept(data.data_version)
      if (event === 'attention_changed' && data?.version) acceptAttentionVersion(String(data.version))
    },
    onHealthChange: (healthy) => {
      attentionStreamHealthy = healthy
      dataVersionSync.setStreamHealthy(healthy)
    },
    // Auth failures stop here; the next login/visibility sync reconnects.
    isAuthFailure: (reason) => reason instanceof AttentionStreamUnavailable && (reason.status === 401 || reason.status === 403),
  })

  async function pollAttentionVersion() {
    // The live stream already carries every version; poll only while it is down.
    if (liveStream.isHealthy()) return
    if (!started || !badgeShellActive() || document.hidden) return
    try {
      const response = await getAttentionVersion()
      acceptAttentionVersion(String(response.data?.version || ''))
    } catch {
      // Badges keep their last value; the next poll or stream event recovers.
    }
  }

  function syncAttentionStream() {
    liveStream.sync()
  }

  // 首次加载、回到可见、重新聚焦、路由返回：合并成一次业务版本复核（短时间内去重）。
  function checkDataVersion() {
    if (route.name === 'login' || !isAuthenticated() || document.visibilityState !== 'visible') return
    void dataVersionSync.check()
  }

  function startNavBadges() {
    started = true
    const refreshAttentionBadges = () => {
      scheduleNavBadgeLoad(0, true)
    }
    window.addEventListener(ATTENTION_CHANGED_EVENT, refreshAttentionBadges)
    // 业务版本前进（另一端写入）：待发货等角标也跟着读。
    stopVersionChange = dataVersionSync.onChange(() => scheduleNavBadgeLoad(0, true))
    dataVersionSync.start()
    checkDataVersion()
    // 后台窗口断开推送流；回到可见或重新聚焦时立即补读角标（不等空闲）并重连，
    // 两个事件挨着到达只读一次。
    const refreshBadgesWhenVisible = () => {
      syncAttentionStream()
      if (document.visibilityState !== 'visible') return
      checkDataVersion()
      badgeLoads.refreshOnReturn()
    }
    const refreshBadgesOnFocus = () => {
      if (document.visibilityState !== 'visible') return
      checkDataVersion()
      badgeLoads.refreshOnReturn()
    }
    document.addEventListener('visibilitychange', refreshBadgesWhenVisible)
    window.addEventListener('focus', refreshBadgesOnFocus)
    versionPollTimer = window.setInterval(() => { void pollAttentionVersion() }, ATTENTION_VERSION_POLL_MS)
    stopBadgeListeners = () => {
      window.removeEventListener(ATTENTION_CHANGED_EVENT, refreshAttentionBadges)
      document.removeEventListener('visibilitychange', refreshBadgesWhenVisible)
      window.removeEventListener('focus', refreshBadgesOnFocus)
    }
  }

  function scheduleInitialNavBadges() {
    // 首屏后第一个空闲时刻（最长 NAV_BADGE_IDLE_TIMEOUT_MS）就读，不再等 6.5 秒；
    // 按强制读取排，随后的路由切换不会把它推迟。
    scheduleNavBadgeLoad(0, true)
    if (streamStartTimer !== null) window.clearTimeout(streamStartTimer)
    streamStartTimer = window.setTimeout(() => {
      streamStartTimer = null
      streamReady = true
      syncAttentionStream()
    }, NAV_BADGE_DELAY_MS)
  }

  function stopNavBadges() {
    started = false
    streamReady = false
    if (streamStartTimer !== null) window.clearTimeout(streamStartTimer)
    stopBadgeListeners()
    stopVersionChange()
    dataVersionSync.stop()
    liveStream.close()
    if (versionPollTimer !== null) {
      window.clearInterval(versionPollTimer)
    }
    badgeLoads.cancel()
  }

  function resetNavBadges() {
    shellActive.value = false
    legacyBadges.value = {}
    planBadge.value = null
    lastLegacyBadges = null
    navBadgeLastLoadedAt = 0
    salesPlanDueLoaded = false
    liveStream.reset()
    knownVersion = ''
  }

  watch(
    () => route.fullPath,
    () => {
      // 退到登录页、大屏这类不显示导航的地方，共用那份读数不跟着角标漏出来。
      const wasActive = shellActive.value
      syncShellActive()
      // 刚登录进来（从不显示导航的登录页回到页面）：共用那份读数立刻重读，不等路由切换的空闲延迟；
      // 此时账号资料已到位，读单故障的权限开关才会打开，不用刷新页面就能读全。
      scheduleNavBadgeLoad(wasActive ? NAV_BADGE_DELAY_MS : 0, !wasActive)
      syncAttentionStream()
      checkDataVersion()
    },
  )

  return { navBadges, navWatchCounts, startNavBadges, scheduleInitialNavBadges, stopNavBadges, resetNavBadges }
}
