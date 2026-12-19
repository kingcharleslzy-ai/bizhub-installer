<script setup lang="ts">
import { cleanRowText, siteDateFormatter } from '@bizhub-shared/presentationText'
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { hasPermission, roleLanding } from '@/stores/auth'
import { getControlRoomModuleOrigin } from '@/api'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useControlRoomNumberOrigin } from '@/erpnext/numberOrigin'
import { selectDesktopProductForSession } from '@/productSurface'
import { deskUrl } from '@bizhub-shared/deskUrl'
import TouchSentinel from './BigScreenSentinel.vue'
import TouchPrimaryCards, { type TouchPrimaryCard } from './BigScreenCards.vue'
import PrivacyEyeToggle from '@/components/ui/PrivacyEyeToggle.vue'
import { PRIVACY_MASK_TEXT, maskMetricText, maskMoneyText, pageMaskingEnabled, privacyLocked } from '@/privacyMask'
import BigScreenNowBand from './BigScreenNowBand.vue'
import { withBigScreenDefaults, type BigScreenConfig } from './bigScreenConfig'
import { useBigScreenNow, type ControlRoomNow, type NowPin } from '@/erpnext/bigScreenNow'
import { BEIJING_TIME_ZONE, parseServerTime, snapshotClock, snapshotDateTime, staleSnapshotText } from '@bizhub-shared/snapshotFreshness'
import { REVIEW_TYPE_LABELS } from '@/components/wechat-workbench/workbenchUtils'

type ControlRoomMetric = {
  label: string
  value: string
  unit?: string
  tone?: string
  note?: string
}

type ControlRoomModule = {
  key: string
  title: string
  group: string
  route: string
  primary_label: string
  primary_value: string
  primary_unit?: string
  status?: string
  current_anomaly_count?: number
  formal_anomaly_refs?: string[]
  retained_attention_count?: number
  retained_attention_refs?: string[]
  severity?: string
  summary?: string
  why_watch?: string
  freshness?: string
  trend_label?: string
  scene_asset?: string | null
  metrics?: ControlRoomMetric[]
  facts?: Record<string, unknown>
  // 点开看逐条要的读权限；空＝这一栏点开也只有同样的数，不让点。
  origin_permission?: string
}

type ControlRoomChainStep = {
  key: string
  title: string
  value: string
  unit?: string
  status?: string
  route: string
}

type ControlRoomEvent = {
  id: string
  title: string
  summary: string
  time_text?: string
  source?: string
  tone?: string
  route?: string
}

type ControlRoomTodo = {
  key: string
  title: string
  count: number
  severity?: string
  route: string
  subject_refs?: string[]
  sample_items?: { doctype?: string; name?: string; reason?: string; subject?: string }[]
}

type ControlRoomInsight = {
  key: string
  title: string
  status?: string
  headline: string
  detail?: string
  action?: string
  display_summary?: string
  route: string
}

type ControlRoomSource = {
  key: string
  label: string
  status?: string
  detail?: string
}

type ControlRoomDirectorSummary = {
  text?: string
  status?: string
  source?: string
  generated_at?: string | null
  expires_at?: string | null
  stale?: boolean
  model?: string | null
  prompt_version?: string
  primary_observation_key?: string | null
}

type SupervisorAlert = {
  severity?: string
  module?: string
  title?: string
  message?: string
  detected_at?: string | null
}

type SupervisorAlertSummary = {
  overall_status?: string
  generated_at?: string | null
  critical_count?: number
  warning_count?: number
  alerts?: SupervisorAlert[]
}

type HealthCoverage = {
  key?: string
  name: string
  status?: string
  detail?: string
  checked_at?: string | null
  last_success_at?: string | null
  last_data_at?: string | null
}

type MessagePlatformSummary = {
  pending_total?: number
  failed_total?: number
  notice_total?: number
  needs_review_total?: number
  pending_by_channel?: Record<string, number>
  failed_by_channel?: Record<string, number>
  notice_by_channel?: Record<string, number>
  needs_review_by_channel?: Record<string, number>
  wechat_latest_message_at?: string | null
  wechat_groups?: Array<Record<string, unknown>>
  mail_sync?: Record<string, unknown>
}

type MessagePlatformTask = {
  task_id?: string
  channel?: string
  title?: string
  summary?: string | null
  received_at?: string | null
  source_label?: string | null
  status_label?: string | null
  action_label?: string | null
}

type AttendanceOverview = {
  latest_day?: Record<string, unknown>
  sync_health?: Record<string, unknown>
}

type SupervisorWechatEvent = {
  event_type?: string
  direction?: string | null
  status?: string | null
  sent_at?: string | null
  received_at?: string | null
  created_at?: string | null
}

type ElectricityCompany = {
  account?: Record<string, unknown>
  latest_balance?: Record<string, unknown>
}

type ElectricityOverview = {
  checked_at?: string | null
  companies?: ElectricityCompany[]
  summary?: Record<string, unknown>
  latest_batch?: Record<string, unknown>
}

type TouchHealthItem = {
  key: string
  title: string
  category: string
  value: string
  detail: string
  status: string
  route: string
}

type ControlRoomPayload = {
  generated_at?: string
  // 指标来自后台总览快照：真实生成时间与是否过时（generated_at 只是这次请求的时间）。
  overview_generated_at?: string | null
  overview_stale?: boolean
  business_date?: string
  title?: string
  status?: string
  modules?: ControlRoomModule[]
  chain?: ControlRoomChainStep[]
  insights?: ControlRoomInsight[]
  events?: ControlRoomEvent[]
  todos?: ControlRoomTodo[]
  now?: ControlRoomNow | null
  sources?: ControlRoomSource[]
  director_summary?: ControlRoomDirectorSummary
  // 大屏“Marvis 今日工作量”（见后端 _build_ai_work）
  ai_work?: Record<string, any>
}

const props = defineProps<{
  mode: 'home' | 'touch'
  payload: ControlRoomPayload | null
  companyActivity?: any
  companyActivityError?: boolean
  supervisorAlert?: SupervisorAlertSummary | null
  supervisorWechatEvents?: SupervisorWechatEvent[]
  healthCoverage?: HealthCoverage[]
  healthMissing?: boolean
  messagePlatformSummary?: MessagePlatformSummary | null
  mailNoticeTasks?: MessagePlatformTask[]
  mailRecentTasks?: MessagePlatformTask[]
  attendanceOverview?: AttendanceOverview | null
  electricityOverview?: ElectricityOverview | null
  loading?: boolean
  error?: string
  // 企业配置（公司那一行的说法、电费户头简称、邮件健康项、隐私遮挡、图上的词、工序颜色）；骨架在通用层。
  config?: Partial<BigScreenConfig>
  // 给了就在小眼睛旁边出“进系统”，点了去这一页（只读看各页）。
  enterSystemPath?: string
}>()
const cfg = computed(() => withBigScreenDefaults(props.config))

const router = useRouter()
const selectedKey = ref('')
const mailModalOpen = ref(false)
const lockPreference = 'bizhub.marvis.screen-locked'
const screenLocked = ref(false)
try {
  screenLocked.value = localStorage.getItem(lockPreference) === '1'
} catch { /* 电视禁用本机存储时，仍可在当前页面锁屏。 */ }
const confirmingUnlock = ref(false)

function toggleScreenLock() {
  if (screenLocked.value) confirmingUnlock.value = !confirmingUnlock.value
  else setScreenLocked(true)
}

function setScreenLocked(locked: boolean) {
  screenLocked.value = locked
  confirmingUnlock.value = false
  try {
    if (locked) localStorage.setItem(lockPreference, '1')
    else localStorage.removeItem(lockPreference)
  } catch { /* 本次锁屏仍然有效。 */ }
}

// 旧电视浏览器可能不支持 inert，统一拦住触摸和遥控确认产生的点击。
function blockLockedClick(event: MouseEvent) {
  if (!screenLocked.value) return
  event.preventDefault()
  event.stopPropagation()
}

const primaryOrder = ['growth', 'processing', 'inventory', 'sales'] as const
const primaryKeys = new Set<string>(primaryOrder)
const baseUrl = import.meta.env.BASE_URL.endsWith('/')
  ? import.meta.env.BASE_URL
  : `${import.meta.env.BASE_URL}/`

const modules = computed(() => props.payload?.modules || [])
const chain = computed(() => props.payload?.chain || [])
const insights = computed(() => props.payload?.insights || [])
const activityUnknown = computed(() => props.companyActivityError || !props.companyActivity || props.companyActivity.total == null || !Object.keys(props.companyActivity.completeness || {}).length || Object.values(props.companyActivity.completeness || {}).some((source: any) => source.status !== 'ok'))
// 动态标题兜底拼单据类型时用中文名（与消息工作台同一张对照表），不露内部代码。
function activityTitle(item: any) {
  const label = (value: unknown) => REVIEW_TYPE_LABELS[String(value || '')] || value
  const title = item.title || item.business_summary || item.summary
  if (title) return String(label(title))
  return [item.module, label(item.document_type), item.action].filter(Boolean).join(' · ')
}
const events = computed<ControlRoomEvent[]>(() => (props.companyActivity?.items || []).map((item: any) => ({
  id: item.activity_ref, title: activityTitle(item),
  summary: `${item.business_summary ? item.business_summary + ' · ' : ''}业务 ${item.business_date || '未知'}${item.is_late_entry ? ' · 补录' : ''}`,
  time_text: formatDateTime(item.recorded_at), source: item.source_ref,
  route: `/messages?activity_ref=${encodeURIComponent(item.activity_ref)}`,
})))
const todos = computed(() => props.payload?.todos || [])
const sources = computed(() => props.payload?.sources || [])
const directorSummary = computed(() => props.payload?.director_summary || null)
const queueSource = computed(() => sources.value.find(row => row.key === 'business_anomalies'))
const queueUnknown = computed(() => !queueSource.value || queueSource.value.status === 'unknown')
const nativeTodoCount = computed(() => todos.value.reduce((count, todo) => count + todo.count, 0))

const healthCoverage = computed(() => props.healthCoverage || [])
const supervisorWechatEvents = computed(() => props.supervisorWechatEvents || [])
const messagePlatformSummary = computed(() => props.messagePlatformSummary || {})
const mailNoticeTasks = computed(() => props.mailNoticeTasks || [])
const mailRecentTasks = computed(() => props.mailRecentTasks || [])
const attendanceOverview = computed(() => props.attendanceOverview || null)
const electricityOverview = computed(() => props.electricityOverview || null)
const moduleByKey = computed(() => new Map(modules.value.map((item) => [item.key, item] as const)))
const moduleVisibleAnomalyCount = (module: ControlRoomModule) => toNumber(module.current_anomaly_count)
const moduleAnomalyLabel = (module: ControlRoomModule) => {
  const total = moduleVisibleAnomalyCount(module)
  const retained = toNumber(module.retained_attention_count)
  return retained ? `${total} 条异常 · 关注 ${retained}` : `${total} 条异常`
}
const touchModules = computed(() =>
  primaryOrder
    .map((key) => moduleByKey.value.get(key))
    .filter((item): item is ControlRoomModule => Boolean(item)),
)
// A card with no open anomaly but user-retained watch rows is not "正常":
// it shows the lighter watch tier with the retained count.
function cardStatus(module: ControlRoomModule): { status: string; statusText: string } {
  const status = normalizeStatus(module.status)
  const retained = toNumber(module.retained_attention_count)
  if (status === 'ok' && retained > 0) return { status: 'watch', statusText: `关注 ${retained}` }
  return { status, statusText: statusLabel(module.status) }
}

const TOUCH_SHORT_TITLES: Record<string, string> = { growth: '生长', processing: '加工', inventory: '库存', sales: '销售' }
const touchPrimaryCards = computed<TouchPrimaryCard[]>(() =>
  touchModules.value.map((module) => ({
    key: module.key,
    title: module.title,
    shortTitle: TOUCH_SHORT_TITLES[module.key] || module.title.slice(0, 2),
    status: cardStatus(module).status,
    statusText: cardStatus(module).statusText,
    primaryLabel: module.primary_label,
    primaryValue: displayModulePrimaryValue(module),
    primaryUnit: module.primary_unit,
    summary: displayModuleSummary(module),
    isPrimary: primaryKeys.has(module.key),
    facts: module.facts || {},
    masked: shouldMaskTouchData(),
    metrics: (module.metrics || []).slice(0, 3).map((metric) => ({
      label: metric.label,
      value: displayModuleMetricValue(module, metric),
      unit: metric.unit,
      note: metric.note || '',
    })),
    alertLabel: moduleVisibleAnomalyCount(module) ? moduleAnomalyLabel(module) : '',
    openable: canOpenModule(module),
  })),
)
const touchAiWorkModules = computed(() => (props.payload?.ai_work?.modules as Record<string, { ai?: number; manual?: number; unit?: string }> | undefined) || {})
const touchTitle = computed(() => String(props.payload?.title || '').replace(/控制室看板$/, '').trim() || cfg.value.subtitle.lead)
const selectedModule = computed(() => modules.value.find((item) => item.key === selectedKey.value) || null)
const primaryMailTask = computed(() => mailNoticeTasks.value[0] || mailRecentTasks.value[0] || null)
const mailSync = computed(() => messagePlatformSummary.value.mail_sync || {})
const rawMailSync = computed(() => (mailSync.value.raw_mail_sync as Record<string, unknown>) || {})
const factReportSync = computed(() => (mailSync.value.fact_report_sync as Record<string, unknown>) || {})
// 邮件待读＝值班台清单里还开着的邮件行数（待审、待回复；后端按同一份清单给），大屏不另算。
// “需要你看”里的待确认只认值班台在问的，和工作台“要你处理的”同一份。
const mailNoticeCount = computed(() => toNumber(mailSync.value.action_count))
const attendanceLatestDay = computed(() => attendanceOverview.value?.latest_day || {})
const attendanceSyncHealth = computed(() => attendanceOverview.value?.sync_health || {})
const generatedAtText = computed(() => snapshotClock(props.payload?.generated_at))
const overviewStaleText = computed(() => staleSnapshotText(props.payload?.overview_generated_at, props.payload?.overview_stale))
const touchRefreshText = computed(() => overviewStaleText.value || (generatedAtText.value ? `已刷新 ${generatedAtText.value}` : '等待刷新'))
// 每次控制室接口真返回新数据：哨兵点扩圈、一道光扫过四栏、标志亮一下、“已刷新”变绿几秒。
const touchRefreshTick = ref(0)
const touchFresh = ref(false)
let touchFreshTimer: number | null = null
let crystalGlow = 0
watch(() => props.payload?.generated_at, (value, previous) => {
  if (!value || !previous || value === previous || props.mode !== 'touch') return
  touchRefreshTick.value += 1
  crystalGlow = 1
  touchFresh.value = true
  if (touchFreshTimer != null) window.clearTimeout(touchFreshTimer)
  touchFreshTimer = window.setTimeout(() => { touchFresh.value = false }, 4000)
})
const beijingDateKeyFormatter = siteDateFormatter(BEIJING_TIME_ZONE)
function beijingDaySerial(date: Date): number {
  const parts = Object.fromEntries(beijingDateKeyFormatter.formatToParts(date).map((part) => [part.type, part.value]))
  return Date.UTC(Number(parts.year), Number(parts.month) - 1, Number(parts.day)) / 86400000
}
// 哨兵第三行：最近一次采到数据的时间（统一北京时间）。今天只给时分，昨天标“昨”，更早给月/日。
function touchCollectedText(raw?: unknown) {
  const parsed = parseServerTime(raw)
  if (!parsed) return ''
  const dayDiff = beijingDaySerial(new Date()) - beijingDaySerial(parsed)
  if (dayDiff <= 0) return snapshotClock(parsed)
  if (dayDiff === 1) return `昨 ${snapshotClock(parsed)}`
  return parsed.toLocaleDateString('zh-CN', { timeZone: BEIJING_TIME_ZONE, month: 'numeric', day: 'numeric' })
}

const statusText = computed(() => statusLabel(props.payload?.status || 'ok'))


// ---------- 大屏画布：按 1920×1080 设计，整页等比缩放到电视/显示器 ----------
const TOUCH_STAGE_WIDTH = 1920
const TOUCH_STAGE_HEIGHT = 1080
const touchRoot = ref<HTMLElement | null>(null)
const touchScale = ref(1)
let touchResizeObserver: ResizeObserver | null = null
function fitTouchStage() {
  const root = touchRoot.value
  if (!root) return
  const width = root.clientWidth || window.innerWidth
  const height = root.clientHeight || window.innerHeight
  touchScale.value = Math.min(width / TOUCH_STAGE_WIDTH, height / TOUCH_STAGE_HEIGHT) || 1
}

// 顶部时钟：统一按北京时间每秒走（所有者 12-01 定）；数据刷新时间另外显示，不混为一谈。
const touchNow = ref(new Date())
let touchClockTimer: number | null = null
const beijingClockFormatter = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIME_ZONE,
  month: 'numeric',
  day: 'numeric',
  weekday: 'long',
  hour: '2-digit',
  minute: '2-digit',
  second: '2-digit',
  hourCycle: 'h23',
})
const touchClockText = computed(() => {
  const parts = Object.fromEntries(beijingClockFormatter.formatToParts(touchNow.value).map((part) => [part.type, part.value]))
  return {
    hm: `${parts.hour}:${parts.minute}`,
    seconds: parts.second || '00',
    date: `${parts.month}月${parts.day}日 ${parts.weekday}`,
  }
})

// 公司名左边那个标志（六方柱两头带尖），半透明，按面的朝向算亮度，慢慢转。30 帧，页面不可见时停。
const touchCrystal = ref<HTMLCanvasElement | null>(null)
let crystalFrame: number | null = null
function startCrystal() {
  const canvas = touchCrystal.value
  if (!canvas) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  type Vec3 = [number, number, number]
  type Proj = [number, number, number, number, number]
  const W = canvas.width, H = canvas.height, R = 42, HH = 58, TIP = 96
  const V: Vec3[] = [[0, -TIP, 0]]
  for (let i = 0; i < 6; i += 1) { const a = (Math.PI / 3) * i + Math.PI / 6; V.push([R * Math.cos(a), -HH, R * Math.sin(a)]) }
  for (let i = 0; i < 6; i += 1) { const a = (Math.PI / 3) * i + Math.PI / 6; V.push([R * Math.cos(a), HH, R * Math.sin(a)]) }
  V.push([0, TIP, 0])
  const F: number[][] = []
  for (let i = 0; i < 6; i += 1) {
    const a = 1 + i, b = 1 + ((i + 1) % 6), c = 7 + i, d = 7 + ((i + 1) % 6)
    F.push([0, b, a], [a, b, d, c], [13, c, d])
  }
  const ln = Math.hypot(-0.45, -0.7, 0.55)
  const L: Vec3 = [-0.45 / ln, -0.7 / ln, 0.55 / ln]
  const reduce = window.matchMedia('(prefers-reduced-motion: reduce)').matches
  let last = 0
  const origin: Proj = [0, 0, 0, 0, 0]
  const draw = (t: number) => {
    if (!reduce) crystalFrame = window.requestAnimationFrame(draw)
    if (t - last < 33 || document.hidden) return
    last = t
    crystalGlow = Math.max(0, crystalGlow - 0.012)
    const ay = t / 9000, ax = 0.32 + Math.sin(t / 5000) * 0.08
    const cy = Math.cos(ay), sy = Math.sin(ay), cx = Math.cos(ax), sx = Math.sin(ax)
    const P: Proj[] = V.map(([x, y, z]) => {
      const x1 = x * cy + z * sy, z1 = -x * sy + z * cy
      const y2 = y * cx - z1 * sx, z2 = y * sx + z1 * cx
      const k = 420 / (420 + z2)
      return [W / 2 + x1 * k, H / 2 + y2 * k, z2, x1, y2]
    })
    ctx.clearRect(0, 0, W, H)
    const faces = F.map((f) => {
      const p = f.map((i) => P[i] ?? origin)
      const p0 = p[0] ?? origin, p1 = p[1] ?? origin, p2 = p[2] ?? origin
      const ax1 = p1[3] - p0[3], ay1 = p1[4] - p0[4], az1 = p1[2] - p0[2]
      const bx = p2[3] - p0[3], by = p2[4] - p0[4], bz = p2[2] - p0[2]
      let nx = ay1 * bz - az1 * by, ny = az1 * bx - ax1 * bz, nz = ax1 * by - ay1 * bx
      const nl = Math.hypot(nx, ny, nz) || 1
      nx /= nl; ny /= nl; nz /= nl
      const depth = p.reduce((sum, q) => sum + q[2], 0) / p.length
      const front = nz < 0
      const light = Math.max(0, -(nx * L[0] + ny * L[1] + nz * L[2]))
      return { p, depth, front, light }
    }).sort((a, b) => b.depth - a.depth)
    for (const f of faces) {
      ctx.beginPath()
      f.p.forEach((q, i) => (i ? ctx.lineTo(q[0], q[1]) : ctx.moveTo(q[0], q[1])))
      ctx.closePath()
      ctx.fillStyle = `rgba(88,192,126,${Math.min(1, (f.front ? 0.1 + f.light * 0.42 : 0.05) + crystalGlow * 0.28).toFixed(3)})`
      ctx.fill()
      ctx.strokeStyle = `rgba(150,230,180,${(f.front ? 0.85 : 0.28 + crystalGlow * 0.3).toFixed(3)})`
      ctx.lineWidth = f.front ? 1.6 : 1
      ctx.stroke()
    }
  }
  crystalFrame = window.requestAnimationFrame(draw)
}

watch(
  () => [props.mode, props.loading, props.error] as const,
  async ([mode, loading, error]) => {
    if (crystalFrame != null) { window.cancelAnimationFrame(crystalFrame); crystalFrame = null }
    if (mode !== 'touch' || loading || error) return
    await nextTick()
    fitTouchStage()
    startCrystal()
  },
  { flush: 'post' },
)

onMounted(() => {
  if (props.mode !== 'touch') return
  touchClockTimer = window.setInterval(() => { touchNow.value = new Date() }, 1000)
  if (typeof ResizeObserver !== 'undefined' && touchRoot.value) {
    touchResizeObserver = new ResizeObserver(() => fitTouchStage())
    touchResizeObserver.observe(touchRoot.value)
  }
  window.addEventListener('resize', fitTouchStage)
  fitTouchStage()
  if (!props.loading && !props.error) startCrystal()
})

onBeforeUnmount(() => {
  if (touchClockTimer != null) window.clearInterval(touchClockTimer)
  if (crystalFrame != null) window.cancelAnimationFrame(crystalFrame)
  touchResizeObserver?.disconnect()
  window.removeEventListener('resize', fitTouchStage)
})

function normalizeStatus(status?: string) {
  const value = String(status || 'ok').toLowerCase()
  if (value === 'critical') return 'critical'
  if (value === 'warning' || value === 'watch') return 'warning'
  if (value === 'info') return 'info'
  return 'ok'
}

function statusLabel(status?: string) {
  const value = normalizeStatus(status)
  if (value === 'critical') return '严重'
  if (value === 'warning') return '关注'
  if (value === 'info') return '提示'
  return '正常'
}


function toNumber(value: unknown) {
  const number = Number(value ?? 0)
  return Number.isFinite(number) ? number : 0
}

function formatCount(value: unknown) {
  return new Intl.NumberFormat('zh-CN').format(toNumber(value))
}

function formatDateTime(raw?: unknown) {
  const text = String(raw || '').trim()
  if (!text) return ''
  const parsed = parseServerTime(text)
  if (!parsed) return text.slice(0, 16).replace('T', ' ')
  return parsed.toLocaleString('zh-CN', {
    timeZone: BEIJING_TIME_ZONE,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  })
}

function normalizeHealthStatus(status?: string) {
  const value = String(status || 'ok').toLowerCase()
  if (['critical', 'error', 'failed', 'failure', 'down'].includes(value)) return 'critical'
  if (['warning', 'watch', 'stale', 'unknown', 'skipped'].includes(value)) return 'warning'
  if (value === 'info') return 'info'
  return 'ok'
}

function worstStatus(statuses: Array<string | undefined>) {
  const normalized = statuses.map((item) => normalizeHealthStatus(item))
  if (normalized.includes('critical')) return 'critical'
  if (normalized.includes('warning')) return 'warning'
  if (normalized.includes('info')) return 'info'
  return 'ok'
}

function includesAny(text: string, terms: string[]) {
  const normalized = text.toLowerCase()
  return terms.some((term) => normalized.includes(term.toLowerCase()))
}

function matchingCoverage(terms: string[]) {
  return healthCoverage.value.find((item) => includesAny(`${item.name} ${item.detail || ''}`, terms))
}

function matchingCoverageItems(terms: string[]) {
  return healthCoverage.value.filter((item) => includesAny(`${item.name} ${item.detail || ''}`, terms))
}

function priorityCoverage(items: HealthCoverage[]) {
  return items.find((item) => normalizeHealthStatus(item.status) !== 'ok') || items[0]
}

function coverageWorstStatus(items: HealthCoverage[]) {
  if (!items.length && !props.supervisorAlert?.overall_status) return 'warning'
  return worstStatus(items.map((item) => item.status))
}

function matchingAlert(terms: string[]) {
  const alerts = props.supervisorAlert?.alerts || []
  return alerts.find((item) => includesAny(`${item.module || ''} ${item.title || ''} ${item.message || ''}`, terms))
}

function compactHealthDetail(value?: string, limit = 86) {
  const text = String(value || '')
    .replace(/\s+/g, ' ')
    .replace(/状态：正常。?/g, '')
    .replace(/说明：/g, '')
    .replace(/当前主链运行正常。?/g, '主链运行正常')
    .trim()
  if (!text) return '当前正常'
  const parts = text
    .split(/[。；;]/)
    .map((item) => item.trim())
    .filter(Boolean)
  const compact = (parts.length ? parts.slice(0, 2).join('；') : text).trim()
  return compact.length > limit ? compact.slice(0, limit) : compact
}

function statusAwareHealthDetail(status: string, abnormalDetail?: string, normalDetail?: string, limit = 86) {
  if (normalizeHealthStatus(status) === 'ok') return normalDetail || compactHealthDetail(abnormalDetail, limit)
  return compactHealthDetail(abnormalDetail || normalDetail, limit)
}

function formatDateOnly(raw?: unknown) {
  const text = String(raw || '').trim()
  if (!text) return ''
  const parsed = parseServerTime(text)
  if (!parsed) return text.slice(0, 10)
  return parsed.toLocaleDateString('zh-CN', { timeZone: BEIJING_TIME_ZONE, month: '2-digit', day: '2-digit' })
}

function recentCheckText(raw?: unknown) {
  const text = String(raw || '').trim()
  if (!text) return '最近已检测'
  const parsed = parseServerTime(text)
  if (!parsed) return '最近已检测'
  const minutes = Math.max(0, Math.round((Date.now() - parsed.getTime()) / 60_000))
  if (minutes < 1) return '刚检测过'
  if (minutes < 60) return `${minutes}分钟前刚检测过`
  const hours = Math.round(minutes / 60)
  if (hours < 24) return `${hours}小时前检测`
  return `${formatDateOnly(text)}检测`
}

function latestTimestamp(...values: unknown[]) {
  let latestText = ''
  let latestTime = Number.NEGATIVE_INFINITY
  for (const value of values) {
    const text = String(value || '').trim()
    if (!text) continue
    const parsed = parseServerTime(text)
    if (!parsed) continue
    if (parsed.getTime() > latestTime) {
      latestTime = parsed.getTime()
      latestText = text
    }
  }
  return latestText
}

function moneyYuanText(value: unknown) {
  if (value === null || value === undefined || value === '') return ''
  const number = Number(value)
  if (!Number.isFinite(number)) return ''
  return maskMoneyText(`${number.toLocaleString('zh-CN', {
    minimumFractionDigits: number >= 100 ? 0 : 2,
    maximumFractionDigits: 2,
  })}元`)
}

function shortCompanyName(company: ElectricityCompany) {
  const account = company.account || {}
  const name = String(account.display_name || account.company_key || '').trim()
  return cfg.value.electricityShortNames.find((short) => name.includes(short)) || name || '公司'
}

// 大屏标题栏那一格放不下两家的整数金额，改成“简称 2.1万 / 简称 0.7万”，隐私态统一“简称 ****”。
function electricityCompactValue() {
  const companies = electricityOverview.value?.companies || []
  const items = companies
    .map((company) => {
      const number = Number(company.latest_balance?.display_amount_yuan)
      if (!Number.isFinite(number)) return ''
      const text = shouldMaskTouchData() ? PRIVACY_MASK_TEXT : `${(number / 10_000).toFixed(1)}万`
      return `${shortCompanyName(company)} ${text}`
    })
    .filter(Boolean)
  return items.length ? items.slice(0, 2).join(' / ') : '暂无余额'
}
function electricityValue() {
  const companies = electricityOverview.value?.companies || []
  const items = companies
    .map((company) => {
      const amount = moneyYuanText(company.latest_balance?.display_amount_yuan)
      return amount ? `${shortCompanyName(company)} ${amount}` : ''
    })
    .filter(Boolean)
  return items.length ? items.slice(0, 2).join(' · ') : '暂无余额'
}

function electricityDetail(fallback?: string) {
  const companies = electricityOverview.value?.companies || []
  const dates = companies
    .map((company) => String(company.latest_balance?.snapshot_date || ''))
    .filter(Boolean)
    .sort()
  const latestDate = dates.slice(-1)[0] || electricityOverview.value?.summary?.latest_balance_date
  const date = formatDateOnly(latestDate)
  if (date) return `${date}采集 · ${cfg.value.electricityShortNames.join('/') || '各户'}余额已读取`
  return compactHealthDetail(fallback || '暂无正式电力余额采集记录')
}

function latestWechatEventTime(kind: 'sent' | 'received') {
  const candidates = supervisorWechatEvents.value
    .map((event) => {
      if (kind === 'sent') return event.sent_at || ''
      return event.received_at || ''
    })
    .filter(Boolean)
  return latestTimestamp(...candidates)
}

function wechatHealthDetail(status: string, fallback?: string) {
  const receivedAt = formatDateTime(latestTimestamp(wechatLatestAt(), latestWechatEventTime('received')))
  const sentAt = formatDateTime(latestWechatEventTime('sent'))
  const parts = [
    `接收 ${receivedAt || '通道正常'}`,
    `发送 ${sentAt || '通道正常'}`,
  ]
  if (normalizeHealthStatus(status) !== 'ok' && fallback) {
    parts.push(compactHealthDetail(fallback, 34))
  }
  return parts.join(' · ')
}

function serverDetail(status: string, tencentDetail?: string, proxyDetail?: string, alertMessage?: string) {
  if (normalizeHealthStatus(status) === 'ok') {
    const checkedAt = latestTimestamp(props.payload?.generated_at, props.supervisorAlert?.generated_at)
    return `连接正常 · 检测频率：${recentCheckText(checkedAt)}`
  }
  return compactHealthDetail([tencentDetail, proxyDetail, alertMessage].filter(Boolean).join('；') || '服务器链路需关注')
}

function shouldMaskTouchData() {
  return props.mode === 'touch' && privacyLocked.value
}

function displayModulePrimaryValue(module: ControlRoomModule | null | undefined) {
  if (!module) return ''
  if (!shouldMaskTouchData()) return module.primary_value
  if (module.key === 'growth' || module.key === 'sales') return maskMetricText(module.primary_value)
  return module.primary_value
}

function displayModuleSummary(module: ControlRoomModule | null | undefined) {
  const summary = String(module?.summary || '')
  if (!module || !shouldMaskTouchData()) return summary
  if (module.key === 'growth' || module.key === 'sales') return maskMetricText(summary)
  return summary
}

function displayModuleMetricValue(module: ControlRoomModule | null | undefined, metric: ControlRoomMetric) {
  const value = String(metric.value ?? '')
  if (!module || !shouldMaskTouchData()) return value
  const rule = cfg.value.maskedMetrics.find((item) => item.module === module.key
    && ((item.valueIncludes && (value.includes(item.valueIncludes) || String(metric.unit || '').includes(item.valueIncludes)))
      || item.labels?.includes(metric.label)))
  return rule ? maskMetricText(value) : value
}

function logisticsDetail(fallback?: string) {
  const text = String(fallback || '').replace(/\s+/g, ' ').trim()
  if (!text) return '当前正常'
  const parts: string[] = []
  if (/CDP\s*在线/i.test(text)) {
    parts.push('CDP在线')
  }
  if (/业务采集[:：]?\s*正常|状态\s*正常/.test(text)) {
    parts.push('采集正常')
  }
  const collectedAt = text.match(/最近采集\s*([^。；;，,]+)/)
  const checkedAt = text.match(/最近检查\s*([^。；;，,]+)/)
  const freshness = (collectedAt?.[1] || checkedAt?.[1] || '').replace(/\s+/g, '')
  if (freshness) {
    parts.push(collectedAt?.[1] ? `采集${freshness}` : `检查${freshness}`)
  }
  const currentCount = text.match(/本次采集\s*(\d+)\s*单/)
  const waybillCount = text.match(/顺丰运单\s*(\d+)\s*单/)
  if (currentCount?.[1]) {
    parts.push(`本次${currentCount[1]}单`)
  } else if (waybillCount?.[1]) {
    parts.push(`运单${waybillCount[1]}单`)
  }
  if (parts.length) return parts.slice(0, 4).join(' · ')
  return compactHealthDetail(fallback, 44)
}

function mailLatestText() {
  const task = primaryMailTask.value
  const syncedAt = formatDateTime(rawMailSync.value.latest_mail_synced_at || mailSync.value.latest_mail_synced_at || mailSync.value.latest_mail_imported_at)
  const receivedAt = formatDateTime(mailSync.value.latest_mail_received_at)
  const syncText = syncedAt ? `最近同步 ${syncedAt}` : '暂无同步时间'
  const receiveText = receivedAt ? `最近邮件 ${receivedAt}` : '暂无最近邮件'
  const factWarning = factReportSync.value.status === 'warning' ? cfg.value.mail.factReportStale : ''
  const time = formatDateTime(task?.received_at)
  if (mailNoticeCount.value > 0 && task) {
    return [syncText, factWarning, time ? `待读 ${time}` : '有待读邮件', task.title || '未命名邮件'].filter(Boolean).join(' · ')
  }
  return [syncText, receiveText, factWarning, '无待读'].filter(Boolean).join(' · ')
}

function wechatLatestAt() {
  const topLevel = messagePlatformSummary.value.wechat_latest_message_at
  if (topLevel) return topLevel
  const groups = Array.isArray(messagePlatformSummary.value.wechat_groups)
    ? messagePlatformSummary.value.wechat_groups
    : []
  return latestTimestamp(...groups.map((item) => item.latest_message_at))
}

function attendanceValue() {
  const checkedIn = toNumber(attendanceLatestDay.value.checked_in_count)
  return `上班 ${formatCount(checkedIn)}人`
}

function attendanceDetail(fallback?: string) {
  const notCheckedIn = toNumber(attendanceLatestDay.value.not_checked_in_count)
  const importedAt = formatDateTime(attendanceLatestDay.value.imported_at || attendanceSyncHealth.value.latest_imported_at)
  const latestDate = String(attendanceLatestDay.value.attendance_date || attendanceSyncHealth.value.latest_attendance_date || '').trim()
  const importedText = importedAt || latestDate
  const parts = [`未上班 ${formatCount(notCheckedIn)}人`]
  if (importedText) parts.push(`最近导入 ${importedText}`)
  return parts.join(' · ') || compactHealthDetail(fallback)
}

const touchHealthItems = computed<TouchHealthItem[]>(() => {
  const attendanceModule = moduleByKey.value.get('attendance')
  const logisticsModule = moduleByKey.value.get('logistics')
  const sendCoverages = matchingCoverageItems(['WorkTool', '主动微信发送', '发送通道', '微信发送'])
  const ingestCoverages = matchingCoverageItems(['企业微信私聊问答', '会话存档', 'ingest', '消息接收'])
  const attendanceCoverages = matchingCoverageItems(['考勤'])
  const logisticsCoverages = matchingCoverageItems(['顺丰', '物流'])
  // The live backend row is keyed, its name comes from the site configuration.
  const tencentCoverages = healthCoverage.value.filter((item) => item.key === 'backend')
  const electricityCoverages = matchingCoverageItems(['国网', '电力', 'electricity'])
  const mailCoverages = matchingCoverageItems(cfg.value.mail.coverageNames)
  const proxyCoverages = matchingCoverageItems(['CLIProxyAPI', '美国VPS', '美国 VPS', '模型代理'])
  const sendCoverage = priorityCoverage(sendCoverages)
  const ingestCoverage = priorityCoverage(ingestCoverages)
  const attendanceCoverage = priorityCoverage(attendanceCoverages)
  const logisticsCoverage = priorityCoverage(logisticsCoverages)
  const tencentCoverage = priorityCoverage(tencentCoverages)
  const electricityCoverage = priorityCoverage(electricityCoverages)
  const mailCoverage = priorityCoverage(mailCoverages)
  const proxyCoverage = priorityCoverage(proxyCoverages)
  const mailAlert = matchingAlert(cfg.value.mail.alertKeywords)
  const receiveAlert = matchingAlert(['会话存档', 'wechat ingest', 'archive'])
  const sendAlert = matchingAlert(['WorkTool', '主动微信发送', '微信发送', '发送通道'])
  const serverAlert = matchingAlert(['云主机', 'live backend', '服务器'])
  const proxyAlert = matchingAlert(['cliproxy', 'CLIProxyAPI', 'proxyapi', '美国', 'VPS', '代理'])
  const electricityAlert = matchingAlert(['国网', '电力', 'electricity'])
  const receiveStatus = worstStatus([
    coverageWorstStatus(ingestCoverages),
    receiveAlert ? normalizeHealthStatus(receiveAlert.severity) : 'ok',
  ])
  const sendStatus = worstStatus([
    coverageWorstStatus(sendCoverages),
    sendAlert ? normalizeHealthStatus(sendAlert.severity) : 'ok',
  ])
  const wechatStatus = worstStatus([receiveStatus, sendStatus])
  const wechatDetailSource =
    normalizeHealthStatus(receiveStatus) !== 'ok'
      ? (ingestCoverage?.detail || receiveAlert?.message)
      : normalizeHealthStatus(sendStatus) !== 'ok'
        ? (sendCoverage?.detail || sendAlert?.message)
        : ''
  const serverStatus = worstStatus([
    coverageWorstStatus(tencentCoverages),
    serverAlert ? normalizeHealthStatus(serverAlert.severity) : 'ok',
    coverageWorstStatus(proxyCoverages),
    proxyAlert ? normalizeHealthStatus(proxyAlert.severity) : 'ok',
  ])
  const mailStatus = worstStatus([
    coverageWorstStatus(mailCoverages),
    mailAlert ? normalizeHealthStatus(mailAlert.severity) : 'ok',
  ])
  const attendanceStatus = worstStatus([coverageWorstStatus(attendanceCoverages), attendanceModule?.status])
  const logisticsStatus = worstStatus([coverageWorstStatus(logisticsCoverages), logisticsModule?.status])
  const electricityStatus = worstStatus([
    coverageWorstStatus(electricityCoverages),
    electricityAlert ? normalizeHealthStatus(electricityAlert.severity) : 'ok',
    electricityOverview.value ? 'ok' : 'warning',
  ])

  return [
    {
      key: 'wechat',
      title: '微信',
      category: '企业微信',
      value: normalizeHealthStatus(wechatStatus) === 'ok' ? '正常' : '需关注',
      detail: wechatHealthDetail(wechatStatus, wechatDetailSource),
      status: wechatStatus,
      route: '/messages/review',
      collectedAt: touchCollectedText(wechatLatestAt()),
    },
    {
      key: 'mail',
      title: '邮件',
      category: '邮件哨兵',
      value: `待读 ${formatCount(mailNoticeCount.value)}`,
      detail: statusAwareHealthDetail(mailStatus, mailCoverage?.detail || mailAlert?.message, mailLatestText()),
      status: mailStatus,
      route: '/messages/review?channel=mail&status=pending',
      collectedAt: touchCollectedText(rawMailSync.value.latest_mail_synced_at || mailSync.value.latest_mail_synced_at || mailSync.value.latest_mail_imported_at),
    },
    {
      key: 'attendance',
      title: '考勤',
      category: '经营支撑',
      value: attendanceValue(),
      detail: statusAwareHealthDetail(
        attendanceStatus,
        attendanceCoverage?.detail,
        attendanceDetail(attendanceModule?.summary),
      ),
      status: attendanceStatus,
      route: '/attendance',
      collectedAt: touchCollectedText(attendanceLatestDay.value.imported_at || attendanceSyncHealth.value.latest_imported_at),
    },
    {
      key: 'logistics',
      title: '物流',
      category: '交付闭环',
      value: logisticsModule ? `${logisticsModule.primary_value}${logisticsModule.primary_unit || ''}` : '查看',
      detail: logisticsDetail(logisticsCoverage?.detail || logisticsModule?.summary),
      status: logisticsStatus,
      route: '/logistics',
      collectedAt: touchCollectedText(logisticsCoverage?.last_success_at || logisticsCoverage?.last_data_at || logisticsCoverage?.checked_at),
    },
    {
      key: 'server',
      title: '服务器',
      category: '基础设施',
      value: normalizeHealthStatus(serverStatus) === 'ok' ? '正常' : '需关注',
      detail: serverDetail(serverStatus, tencentCoverage?.detail, proxyCoverage?.detail, serverAlert?.message || proxyAlert?.message),
      route: '/agents?agent=models',
      status: serverStatus,
      collectedAt: touchCollectedText(tencentCoverage?.checked_at || proxyCoverage?.checked_at || props.supervisorAlert?.generated_at),
    },
    {
      key: 'electricity',
      title: '电力',
      category: '国网余额',
      value: normalizeHealthStatus(electricityStatus) === 'ok' ? '正常' : '需关注',
      detail: [electricityCompactValue(), statusAwareHealthDetail(
        electricityStatus,
        electricityCoverage?.detail || electricityAlert?.message,
        electricityDetail(),
      )].filter(Boolean).join(' · '),
      route: '/ops/electricity',
      status: electricityStatus,
      collectedAt: touchCollectedText(electricityCoverage?.last_success_at || electricityCoverage?.last_data_at || electricityOverview.value?.checked_at),
    },
  ]
})

// 顶栏最后一格：今天读了几条消息、自动记了几条（原来在“需要你看的”左边那一块，挪到顶栏）。
const touchSentinelItems = computed<TouchHealthItem[]>(() => {
  const work = props.payload?.ai_work
  const display = (value: unknown) => (value == null ? '?' : formatCount(toNumber(value)))
  const items = props.healthMissing ? touchHealthItems.value.map(item => ({
    ...item, status: 'warning', value: '没读到', detail: '没读到最新健康状态',
  })) : touchHealthItems.value
  return [...items, {
    key: 'ai-work', title: '今天', category: '读单', value: `读 ${display(work?.messages_read)} · 记 ${display(work?.auto_registered)}`,
    detail: '今天读了几条消息、自动记了几条', status: 'ok', route: '/messages/inbox',
  }]
})

// 最下面“现在”一栏：工作台的待办和公司动态（同一份读数）；顶栏里出故障的那几项也钉成红的。
const healthPins = computed<NowPin[]>(() => touchHealthItems.value
  .filter((item) => item.status === 'critical')
  .map((item) => ({ key: `health:${item.key}`, tone: 'red', text: `${item.title}出问题 · ${item.detail}`, route: item.route })))
const now = useBigScreenNow(computed(() => props.payload?.now || null), healthPins, computed(shouldMaskTouchData))
const canOpenWorkBench = computed(() => !roleLanding())

function moduleClass(module: ControlRoomModule) {
  return [
    `status-${normalizeStatus(module.status)}`,
    `tone-${module.key}`,
    { 'is-primary': primaryKeys.has(module.key) },
  ]
}

function assetUrl(asset?: string | null) {
  if (!asset) return ''
  return `${baseUrl}${asset.replace(/^\/+/, '')}`
}

function moduleSceneStyle(module: ControlRoomModule) {
  const url = assetUrl(module.scene_asset)
  return url ? { backgroundImage: `url("${url}")` } : {}
}

// 点一栏：打开全站那一种来源卡，列这个大数背后的逐条（哪台炉、哪块晶体、哪张单），每条能点进炉次卡、晶体档案或原单。
// 所有者 12-09：原来的弹窗只把栏上的数再摆一遍，没意义；没有逐条可看的栏不让点。
const moduleOrigin = useControlRoomNumberOrigin(getControlRoomModuleOrigin)

function canOpenModule(module: ControlRoomModule) {
  return Boolean(module.origin_permission && hasPermission(module.origin_permission))
}

// 栏上的大数读回来核一遍；“12.3万”这种已取整的写法核不了，不核。
function plainPrimaryNumber(value: string) {
  return /^-?[\d,]+(\.\d+)?$/.test(value.trim()) ? Number(value.replace(/,/g, '')) : null
}

function openModule(module: ControlRoomModule) {
  if (!canOpenModule(module)) {
    navigate(module.route)
    return
  }
  selectedKey.value = module.key
  void moduleOrigin.open({ key: module.key, label: `${module.title} · ${module.primary_label}`, expected: plainPrimaryNumber(module.primary_value) })
}

function openTouchCard(card: TouchPrimaryCard) {
  const module = moduleByKey.value.get(card.key)
  if (module && canOpenModule(module)) openModule(module)
}

function closeModule() {
  selectedKey.value = ''
  moduleOrigin.close()
}

function openHealthItem(item: TouchHealthItem) {
  if (item.key === 'mail') {
    mailModalOpen.value = true
    return
  }
  navigate(item.route)
}

function closeMailModal() {
  mailModalOpen.value = false
}

function navigate(route?: string) {
  if (!route) return
  closeModule()
  closeMailModal()
  if (props.mode === 'touch' && !route.startsWith('/mobile')) {
    selectDesktopProductForSession()
  }
  // 老待办的后台地址在客户端对应值班台。
  void router.push(route.startsWith('/desk/') ? '/messages/attention' : route)
}

</script>

<template>
  <section class="control-room" :class="[`control-room--${mode}`, `status-${normalizeStatus(payload?.status)}`]">
    <div v-if="loading" class="control-room__viewport">
      <div class="control-room-empty">看板数据加载中...</div>
    </div>
    <div v-else-if="error" class="control-room__viewport">
      <div class="control-room-empty control-room-empty--error">{{ error }}</div>
    </div>

    <div v-else-if="mode === 'touch'" ref="touchRoot" class="control-room-touch">
      <div class="touch-stage" :style="{ transform: `translate(-50%, -50%) scale(${touchScale})` }">
        <div class="touch-stage__content" :inert="screenLocked || undefined" @click.capture="blockLockedClick">
          <header class="touch-header">
            <div class="touch-brand">
              <canvas ref="touchCrystal" class="touch-crystal" width="220" height="260" aria-hidden="true"></canvas>
              <div class="touch-title">
                <h1>{{ touchTitle }}</h1>
                <p>{{ cfg.subtitle.lead }}<template v-for="product in cfg.subtitle.products" :key="product"> · <b>{{ product }}</b></template> {{ cfg.subtitle.noun }}</p>
              </div>
            </div>
            <TouchSentinel :items="touchSentinelItems" :pulse="touchRefreshTick" @open="openHealthItem" />
            <div class="touch-clock">
              <div class="touch-clock__time">{{ touchClockText.hm }}<small>{{ touchClockText.seconds }}</small></div>
              <div class="touch-clock__date">{{ touchClockText.date }} · 北京时间</div>
              <div class="touch-clock__meta">
                <span class="touch-monitor" :class="`status-${normalizeStatus(payload?.status)}`"><i aria-hidden="true"></i>实时</span>
                <strong class="touch-refresh" :class="{ 'is-fresh': touchFresh }">{{ touchRefreshText }}</strong>
                <PrivacyEyeToggle v-if="pageMaskingEnabled" class="touch-privacy-toggle" />
                <button
                  v-if="enterSystemPath"
                  type="button"
                  class="touch-enter-system"
                  title="进系统看各页（只读）"
                  @click="router.push(enterSystemPath)"
                >进系统</button>
                <!-- 锁屏键本身放在锁住范围外（见下面 touch-screen-lock），这里只占住它的位置 -->
                <span class="touch-lock-slot" aria-hidden="true"></span>
              </div>
            </div>
          </header>

          <main class="touch-main">
            <TouchPrimaryCards :cards="touchPrimaryCards" :ai-work="touchAiWorkModules" :words="cfg.words" :stage-tones="cfg.stageTones" @open="openTouchCard" />
            <!-- 采到新数据那一刻，一道主色光从上到下扫一遍 -->
            <div v-if="touchRefreshTick" :key="touchRefreshTick" class="touch-sweep" aria-hidden="true"></div>
          </main>

          <BigScreenNowBand
            :pins="now.pins.value"
            :more-pins="now.morePins.value"
            :can-open="canOpenWorkBench"
            :pins-unknown="now.pinsUnknown.value"
            :belt="now.belt.value"
            :belt-unknown="now.beltUnknown.value"
            @navigate="navigate"
          />
        </div>
        <!-- 锁屏键在右上角小眼睛旁边；放在锁住的内容之外，锁屏后仍能点开解锁 -->
        <div class="touch-screen-lock">
          <button
            type="button"
            class="touch-screen-lock__toggle"
            :class="{ 'is-locked': screenLocked }"
            :aria-pressed="screenLocked"
            :aria-label="screenLocked ? '已锁屏，点一下解锁' : '锁屏'"
            :title="screenLocked ? '已锁屏 · 解锁' : '锁屏'"
            @click="toggleScreenLock"
          >
            <svg viewBox="0 0 24 24" aria-hidden="true">
              <rect x="5" y="11" width="14" height="9.5" rx="2" />
              <path v-if="screenLocked" d="M8 11V8a4 4 0 0 1 8 0v3" />
              <path v-else d="M8 11V8a4 4 0 0 1 7.6-1.7" />
            </svg>
          </button>
          <div v-if="confirmingUnlock" class="touch-screen-lock__confirm">
            <button type="button" class="is-primary" @click="setScreenLocked(false)">确认解锁</button>
            <button type="button" @click="confirmingUnlock = false">取消</button>
          </div>
        </div>
      </div>
    </div>

    <div v-else class="control-room__viewport">
      <header class="control-room-header">
        <div>
          <p class="control-room-header__eyebrow">BizHub Control Room</p>
          <h1>{{ payload?.title || cfg.fallbackTitle }}</h1>
        </div>
        <div class="control-room-header__meta" aria-label="看板状态">
          <span class="control-room-status" :class="`status-${normalizeStatus(payload?.status)}`">
            {{ statusText }}
          </span>
          <span>{{ payload?.business_date || '今日' }}</span>
          <strong v-if="generatedAtText">{{ generatedAtText }}</strong>
          <span v-if="overviewStaleText">{{ overviewStaleText }}</span>
        </div>
      </header>

      <nav class="control-room-chain" aria-label="生产主链">
        <button
          v-for="step in chain"
          :key="step.key"
          type="button"
          class="control-room-chain-step"
          :class="`status-${normalizeStatus(step.status)}`"
          @click="navigate(step.route)"
        >
          <span class="control-room-chain-step__title">{{ step.title }}</span>
          <strong>{{ step.value }}</strong>
          <span>{{ step.unit }}</span>
        </button>
      </nav>

      <div class="control-room-layout">
        <main class="control-room-modules" aria-label="控制室模块">
          <button
            v-for="module in modules"
            :key="module.key"
            type="button"
            class="control-room-module"
            :class="moduleClass(module)"
            @click="openModule(module)"
          >
            <span
              v-if="module.scene_asset && primaryKeys.has(module.key)"
              class="control-room-module__scene"
              :style="moduleSceneStyle(module)"
              aria-hidden="true"
            ></span>
            <span class="control-room-module__head">
              <span>
                <small>{{ module.group }}</small>
                <h2>{{ module.title }}</h2>
              </span>
              <em :class="`status-${normalizeStatus(module.status)}`">
                {{ statusLabel(module.status) }}
              </em>
            </span>
            <span class="control-room-module__primary">
              <small>{{ module.primary_label }}</small>
              <strong>{{ module.primary_value }}</strong>
              <span v-if="module.primary_unit">{{ module.primary_unit }}</span>
            </span>
            <span class="control-room-module__summary">{{ module.summary }}</span>
            <span class="control-room-module__metrics">
              <span
                v-for="metric in (module.metrics || []).slice(0, primaryKeys.has(module.key) ? 3 : 2)"
                :key="metric.label"
                class="control-room-metric"
              >
                <small>{{ metric.label }}</small>
                <strong>{{ metric.value }}<span v-if="metric.unit">{{ metric.unit }}</span></strong>
                <small v-if="metric.note">{{ metric.note }}</small>
              </span>
            </span>
            <span v-if="moduleVisibleAnomalyCount(module)" class="control-room-module__alert">
              {{ moduleAnomalyLabel(module) }}
            </span>
          </button>
        </main>

        <aside class="control-room-side" aria-label="控制室侧栏">
          <section class="control-room-panel control-room-panel--todos">
            <div class="control-room-panel__head">
              <h2>待办队列</h2>
              <span>{{ queueUnknown ? '未知' : nativeTodoCount }}项</span>
            </div>
            <div v-if="todos.length" class="control-room-todos">
              <div v-for="todo in todos" :key="todo.key" class="control-room-todo-row">
                <button
                  type="button"
                  class="control-room-todo"
                  :class="`status-${normalizeStatus(todo.severity)}`"
                  @click="navigate(todo.route)"
                >
                  <span>{{ todo.title }}</span>
                  <strong>{{ todo.count }}</strong>
                </button>
              </div>
            </div>
            <p v-else class="control-room-panel__empty">{{ queueUnknown ? '当前事项状态未知' : '暂无待处理异常' }}</p>
          </section>

          <section class="control-room-panel control-room-panel--events">
            <div class="control-room-panel__head">
              <h2>近期事件</h2>
              <span>{{ events.length }}条</span>
            </div>
            <div v-if="events.length" class="control-room-events">
              <button
                v-for="event in events"
                :key="event.id"
                type="button"
                class="control-room-event"
                :class="`tone-${event.tone || 'neutral'}`"
                @click="navigate(event.route || '/messages/review')"
              >
                <span class="control-room-event__time">{{ event.time_text }}</span>
                <strong>{{ event.title }}</strong>
                <span>{{ event.summary }}</span>
                <small>{{ event.source }}</small>
              </button>
            </div>
            <p v-else class="control-room-panel__empty">{{ activityUnknown ? '动态状态未知' : '暂无业务动态' }}</p>
          </section>

          <section class="control-room-panel control-room-panel--sources">
            <div class="control-room-panel__head">
              <h2>数据源</h2>
            </div>
            <div class="control-room-sources">
              <span
                v-for="source in sources"
                :key="source.key"
                class="control-room-source"
                :class="`status-${normalizeStatus(source.status)}`"
              >
                <strong>{{ source.label }}</strong>
                <small>{{ source.detail }}</small>
              </span>
            </div>
          </section>
        </aside>
      </div>
    </div>

    <NumberOriginDrawer :origin="moduleOrigin" @close="closeModule">
      <div v-if="selectedModule" class="control-room-origin__go">
        <UiButton variant="secondary" @click="navigate(selectedModule.route)">打开{{ selectedModule.title }}</UiButton>
      </div>
    </NumberOriginDrawer>

    <div
      v-if="mailModalOpen"
      class="touch-mail-modal"
      role="dialog"
      aria-modal="true"
      aria-label="邮件待读摘要"
      @click.self="closeMailModal"
    >
      <article class="touch-mail-modal__card">
        <header>
          <div>
            <small>邮件待读</small>
            <h2>{{ primaryMailTask?.title || '当前没有待读邮件' }}</h2>
          </div>
          <button type="button" @click="closeMailModal">关闭</button>
        </header>
        <div class="touch-mail-modal__meta">
          <span>{{ primaryMailTask?.source_label || '消息平台' }}</span>
          <span>{{ formatDateTime(primaryMailTask?.received_at) || '暂无时间' }}</span>
          <strong>{{ primaryMailTask?.status_label || (mailNoticeCount ? '待处理' : '无待处理') }}</strong>
        </div>
        <p>{{ primaryMailTask?.summary || '邮件队列当前没有需要处理的新邮件。' }}</p>
        <footer>
          <span>{{ primaryMailTask?.action_label || '邮件队列' }}</span>
          <button type="button" @click="navigate('/messages/review?channel=mail&status=pending')">去邮件队列处理</button>
        </footer>
      </article>
    </div>
  </section>
</template>

<style scoped>
.control-room {
  --cr-bg: #f3f7f5;
  --cr-panel: #ffffff;
  --cr-text: #18212f;
  --cr-muted: #647084;
  --cr-border: rgba(109, 124, 145, 0.2);
  --cr-shadow: 0 12px 32px rgba(32, 43, 56, 0.08);
  --cr-blue: #50698c;
  --cr-teal: #a85f0b;
  --cr-amber: #b45309;
  --cr-red: #b91c1c;
  --cr-green: #3a7d5c;
  width: 100%;
  min-width: 0;
  color: var(--cr-text);
  background: var(--cr-bg);
}

.control-room--home {
  min-height: calc(100vh - 44px);
  border-radius: 0;
}

.control-room--touch {
  width: 100vw;
  height: 100vh;
  overflow: hidden;
  background: #edf4f1;
}

.control-room__viewport {
  display: grid;
  grid-template-rows: auto auto minmax(0, 1fr);
  gap: 14px;
  width: 100%;
  min-width: 0;
  min-height: 0;
  padding: 0;
}

.control-room--touch .control-room__viewport {
  height: 100vh;
  padding: 18px;
}

.control-room--touch .control-room-empty {
  border-color: #283029;
  background: transparent;
  color: #767c78;
  font-size: 28px;
  letter-spacing: 0.1em;
}

.control-room--touch .control-room-empty--error {
  color: #ff5c4f;
}

.control-room-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-width: 0;
}

.control-room-header__eyebrow {
  margin: 0 0 2px;
  color: var(--wb-muted);
  font-size: 12px;
  font-weight: 800;
  line-height: 1.2;
}

.control-room-header h1 {
  margin: 0;
  color: var(--cr-text);
  font-size: 28px;
  font-weight: 860;
  line-height: 1.15;
}

.control-room--touch .control-room-header h1 {
  font-size: 32px;
}

.control-room-header__meta {
  display: flex;
  align-items: center;
  justify-content: flex-end;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
  color: var(--cr-muted);
  font-size: 13px;
}

.control-room-header__meta > span,
.control-room-header__meta > strong {
  display: inline-flex;
  align-items: center;
  min-height: 32px;
  padding: 0 10px;
  border: 1px solid var(--cr-border);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.74);
  font-weight: 760;
  line-height: 1;
  white-space: nowrap;
}

.control-room-status.status-ok {
  color: var(--cr-green);
}

.control-room-status.status-warning {
  color: var(--cr-amber);
}

.control-room-status.status-critical {
  color: var(--cr-red);
}

.control-room-empty {
  display: grid;
  place-items: center;
  min-height: 280px;
  border: 1px solid var(--cr-border);
  border-radius: 8px;
  background: var(--cr-panel);
  color: var(--cr-muted);
  font-size: 15px;
  box-shadow: var(--cr-shadow);
}

.control-room-empty--error {
  color: var(--cr-red);
  background: var(--wb-red-soft);
}

.control-room-chain {
  display: grid;
  grid-template-columns: repeat(6, minmax(0, 1fr));
  gap: 10px;
  min-width: 0;
}

.control-room-chain-step {
  position: relative;
  display: grid;
  gap: 4px;
  min-width: 0;
  min-height: 72px;
  padding: 10px 12px;
  border: 1px solid var(--cr-border);
  border-radius: 8px;
  background: var(--cr-panel);
  color: inherit;
  text-align: left;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(20, 31, 44, 0.04);
}

.control-room-chain-step::before {
  content: '';
  position: absolute;
  left: 0;
  top: 12px;
  bottom: 12px;
  width: 3px;
  border-radius: 0 3px 3px 0;
  background: var(--cr-green);
}

.control-room-chain-step.status-warning::before,
.control-room-chain-step.status-info::before {
  background: var(--cr-amber);
}

.control-room-chain-step.status-critical::before {
  background: var(--cr-red);
}

.control-room-chain-step__title {
  min-width: 0;
  overflow: hidden;
  color: var(--cr-muted);
  font-size: 12px;
  font-weight: 760;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.control-room-chain-step strong {
  overflow: hidden;
  color: var(--cr-text);
  font-size: 22px;
  font-weight: 900;
  line-height: 1.05;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.control-room-chain-step > span:last-child {
  color: var(--cr-muted);
  font-size: 12px;
  line-height: 1.2;
}

.control-room-layout {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 360px;
  gap: 14px;
  min-width: 0;
  min-height: 0;
}

.control-room-modules {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  grid-auto-rows: minmax(156px, 1fr);
  gap: 12px;
  min-width: 0;
  min-height: 0;
}

.control-room-module {
  --module-tone: var(--cr-blue);
  position: relative;
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
  min-height: 156px;
  overflow: hidden;
  padding: 14px;
  border: 1px solid var(--cr-border);
  border-radius: 8px;
  background: var(--cr-panel);
  color: inherit;
  text-align: left;
  cursor: pointer;
  box-shadow: 0 1px 2px rgba(20, 31, 44, 0.04);
  transition: transform 160ms ease, border-color 160ms ease, box-shadow 160ms ease;
}

.control-room-module:hover,
.control-room-chain-step:hover,
.control-room-event:hover,
.control-room-todo:hover {
  transform: translateY(-1px);
  border-color: rgba(80, 105, 140, 0.35);
  box-shadow: 0 10px 24px rgba(32, 43, 56, 0.1);
}

.control-room-module.is-primary {
  min-height: 220px;
  padding: 16px;
}

.control-room-module__scene {
  position: absolute;
  inset: 0;
  z-index: 0;
  background-position: center;
  background-size: cover;
  filter: saturate(0.58) contrast(0.92);
  opacity: 0.16;
  transform: scale(1.02);
}

.control-room-module::before {
  content: '';
  position: absolute;
  inset: 0;
  z-index: 1;
  border-top: 3px solid var(--module-tone);
  pointer-events: none;
}

.control-room-module > *:not(.control-room-module__scene) {
  position: relative;
  z-index: 2;
}

.control-room-module__head {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 10px;
  min-width: 0;
}

.control-room-module__head small,
.control-room-module__primary small,
.control-room-metric small {
  display: block;
  color: var(--cr-muted);
  font-size: 11px;
  font-weight: 760;
  line-height: 1.2;
}

.control-room-module__head h2 {
  margin: 4px 0 0;
  color: var(--cr-text);
  font-size: 19px;
  font-weight: 860;
  line-height: 1.2;
}

.control-room-module.is-primary .control-room-module__head h2 {
  font-size: 22px;
}

.control-room-module__head em {
  flex: 0 0 auto;
  min-height: 26px;
  padding: 5px 8px;
  border-radius: 8px;
  background: var(--wb-green-soft);
  color: var(--cr-green);
  font-size: 12px;
  font-style: normal;
  font-weight: 820;
  line-height: 1.2;
}

.control-room-module__head em.status-warning,
.control-room-module__head em.status-info {
  background: var(--wb-amber-soft);
  color: var(--cr-amber);
}

.control-room-module__head em.status-critical {
  background: var(--wb-red-soft);
  color: var(--cr-red);
}

.control-room-module__primary {
  display: flex;
  align-items: baseline;
  flex-wrap: wrap;
  gap: 6px 8px;
  min-width: 0;
  color: var(--module-tone);
}

.control-room-module__primary small {
  flex-basis: 100%;
}

.control-room-module__primary strong {
  max-width: 100%;
  overflow: hidden;
  font-size: 30px;
  font-weight: 920;
  line-height: 1;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.control-room-module.is-primary .control-room-module__primary strong {
  font-size: 42px;
}

.control-room-module__primary span {
  color: var(--cr-muted);
  font-size: 13px;
  font-weight: 760;
  line-height: 1.2;
}

.control-room-module__summary {
  display: -webkit-box;
  min-height: 38px;
  overflow: hidden;
  color: var(--wb-muted);
  font-size: 13px;
  font-weight: 640;
  line-height: 1.45;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.control-room-module.is-primary .control-room-module__summary {
  font-size: 14px;
}

.control-room-module__metrics {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 8px;
  margin-top: auto;
  min-width: 0;
}

.control-room-module:not(.is-primary) .control-room-module__metrics {
  grid-template-columns: 1fr;
}

.control-room-metric {
  display: grid;
  align-content: start;
  gap: 5px;
  min-width: 0;
  min-height: 58px;
  padding: 8px;
  border: 1px solid rgba(109, 124, 145, 0.15);
  border-radius: 8px;
  background: rgba(248, 250, 252, 0.78);
}

.control-room-metric strong {
  min-width: 0;
  overflow: hidden;
  color: var(--cr-text);
  font-size: 14px;
  font-weight: 840;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
  font-variant-numeric: tabular-nums;
}

.control-room-metric strong span {
  margin-left: 1px;
  color: var(--cr-muted);
  font-size: 11px;
  font-weight: 720;
}

.control-room-module__alert {
  position: absolute;
  right: 12px;
  bottom: 12px;
  z-index: 3;
  padding: 5px 8px;
  border-radius: 8px;
  background: var(--wb-amber-soft);
  color: var(--cr-amber);
  font-size: 12px;
  font-weight: 820;
  line-height: 1.15;
}

.control-room-module.status-critical .control-room-module__alert {
  background: var(--wb-red-soft);
  color: var(--cr-red);
}

.tone-growth {
  --module-tone: var(--cr-blue);
}

.tone-processing {
  --module-tone: #7c3aed;
}

.tone-inventory {
  --module-tone: var(--cr-teal);
}

.tone-sales {
  --module-tone: var(--cr-amber);
}

.tone-procurement {
  --module-tone: #57534e;
}

.tone-wechat {
  --module-tone: #0e7490;
}

.tone-attendance {
  --module-tone: #3a7d5c;
}

.tone-logistics {
  --module-tone: #0369a1;
}

.control-room-side {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr) auto;
  gap: 12px;
  min-width: 0;
  min-height: 0;
}

.control-room-panel {
  min-width: 0;
  overflow: hidden;
  border: 1px solid var(--cr-border);
  border-radius: 8px;
  background: var(--cr-panel);
  box-shadow: 0 1px 2px rgba(20, 31, 44, 0.04);
}

.control-room-panel__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 12px 14px;
  border-bottom: 1px solid rgba(109, 124, 145, 0.14);
}

.control-room-panel__head h2 {
  margin: 0;
  color: var(--cr-text);
  font-size: 16px;
  font-weight: 840;
  line-height: 1.2;
}

.control-room-panel__head span {
  color: var(--cr-muted);
  font-size: 12px;
  font-weight: 760;
}

.control-room-panel__empty {
  margin: 0;
  padding: 18px 14px;
  color: var(--cr-muted);
  font-size: 13px;
}

.control-room-todos,
.control-room-events,
.control-room-sources {
  display: grid;
  gap: 8px;
  padding: 10px;
}

.control-room-events {
  max-height: 100%;
  overflow-y: auto;
}

.control-room-todo,
.control-room-event {
  width: 100%;
  min-width: 0;
  border: 1px solid rgba(109, 124, 145, 0.16);
  border-radius: 8px;
  background: var(--wb-panel-soft);
  color: inherit;
  text-align: left;
  cursor: pointer;
  transition: transform 160ms ease, border-color 160ms ease, box-shadow 160ms ease;
}

.control-room-todo {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 10px;
  min-height: 48px;
  padding: 10px 12px;
}

.control-room-todo span {
  overflow: hidden;
  color: var(--cr-text);
  font-size: 13px;
  font-weight: 760;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.control-room-todo strong {
  color: var(--cr-amber);
  font-size: 20px;
  font-weight: 900;
  line-height: 1;
  font-variant-numeric: tabular-nums;
}

.control-room-todo-row {
  display: flex;
  align-items: stretch;
  gap: 6px;
  min-width: 0;
}

.control-room-todo-row .control-room-todo {
  flex: 1 1 auto;
  min-width: 0;
}

.control-room-todo-row .control-room-todo__watch {
  flex: none;
  align-self: center;
  padding: 6px 10px;
  border: 1px solid rgba(194, 127, 35, 0.5);
  border-radius: 7px;
  background: rgba(194, 127, 35, 0.12);
  color: var(--wb-amber);
  font-size: 12px;
  font-weight: 800;
  white-space: nowrap;
  cursor: pointer;
}

.control-room-todo-row .control-room-todo__watch:disabled {
  opacity: 0.55;
  cursor: default;
}

.control-room-todo__status {
  color: var(--cr-muted);
  font-size: 12px;
}

.control-room-todo.status-critical strong {
  color: var(--cr-red);
}

.control-room-todo--resident {
  align-items: flex-start;
  border-color: rgba(194, 127, 35, 0.34);
  background: var(--wb-amber-soft);
}

.control-room-todo--resident span {
  display: -webkit-box;
  line-height: 1.4;
  white-space: normal;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 3;
}

.control-room-todo--resident strong {
  padding: 4px 6px;
  border-radius: 999px;
  background: rgba(194, 127, 35, 0.12);
  font-size: 11px;
  white-space: nowrap;
}

.control-room-event {
  display: grid;
  grid-template-columns: 1fr auto;
  gap: 5px 10px;
  min-height: 86px;
  padding: 11px 12px;
}

.control-room-event__time {
  grid-column: 2;
  grid-row: 1;
  color: var(--cr-muted);
  font-size: 11px;
  font-weight: 720;
  line-height: 1.2;
  white-space: nowrap;
}

.control-room-event strong {
  grid-column: 1;
  grid-row: 1;
  overflow: hidden;
  color: var(--cr-text);
  font-size: 13px;
  font-weight: 820;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.control-room-event > span:not(.control-room-event__time) {
  grid-column: 1 / -1;
  display: -webkit-box;
  overflow: hidden;
  color: var(--wb-muted);
  font-size: 13px;
  line-height: 1.38;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
}

.control-room-event small {
  grid-column: 1 / -1;
  overflow: hidden;
  color: var(--cr-muted);
  font-size: 11px;
  line-height: 1.2;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.control-room-source {
  display: grid;
  gap: 4px;
  min-height: 48px;
  padding: 9px 10px;
  border-left: 3px solid var(--cr-green);
  border-radius: 8px;
  background: var(--wb-panel-soft);
}

.control-room-source.status-warning,
.control-room-source.status-info {
  border-left-color: var(--cr-amber);
  background: var(--wb-amber-soft);
}

.control-room-source.status-critical {
  border-left-color: var(--cr-red);
  background: var(--wb-red-soft);
}

.control-room-source strong {
  color: var(--cr-text);
  font-size: 13px;
  font-weight: 820;
  line-height: 1.2;
}

.control-room-source small {
  overflow: hidden;
  color: var(--cr-muted);
  font-size: 12px;
  line-height: 1.25;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* 大数字字体：随项目打包的 Barlow Condensed（OFL 许可，见 assets/fonts/OFL-barlow.txt），不再依赖电视系统字体 */
@font-face {
  font-family: 'Barlow Condensed';
  font-style: normal;
  font-weight: 500;
  font-display: swap;
  src: url('@/assets/fonts/barlow-condensed-500.woff2') format('woff2');
}

@font-face {
  font-family: 'Barlow Condensed';
  font-style: normal;
  font-weight: 600;
  font-display: swap;
  src: url('@/assets/fonts/barlow-condensed-600.woff2') format('woff2');
}

/* ---------- 大屏（Marvis / touch）主题 ----------
   版式学航班牌与仪表盘：没有卡片，细线分栏，窄高工业字体的大数字。
   主色只有一个绿，只给“活着的、正常的”东西用；红只给异常，琥珀只给等你确认。
   按 1920×1080 设计，整页等比缩放到电视/显示器；动效只用位移和透明度。 */
.control-room--touch {
  --tv-bg: #0e1110;
  --tv-ink: #ece9e2;
  --tv-ink-2: #b9b7af;
  --tv-muted: #767c78;
  --tv-rule: #283029;
  --tv-rule-2: #1a1f1c;
  --tv-laser: #58c07e;
  --tv-laser-dim: #2c6f48;
  --tv-ember: #ffb35c;
  --tv-danger: #ff5c4f;
  --tv-amber: #e8b04b;
  --tv-watch: #9a8fd0;
  --tv-font-cn: 'Noto Sans SC', 'PingFang SC', 'Microsoft YaHei', 'Source Han Sans SC', sans-serif;
  --tv-font-num: 'Barlow Condensed', 'Roboto Condensed', 'Arial Narrow', sans-serif-condensed, 'Noto Sans SC', sans-serif;
  --tv-ease: cubic-bezier(0.2, 0.7, 0.2, 1);
  /* 弹层沿用的旧变量名 */
  --touch-text: var(--tv-ink);
  --touch-muted: var(--tv-muted);
  --touch-amber: var(--tv-amber);
  --touch-border: var(--tv-rule);
  --touch-panel-strong: #151917;
  height: 100vh;
  height: 100dvh;
  overflow: hidden;
  background: var(--tv-bg);
  color: var(--tv-ink);
  font-family: var(--tv-font-cn);
}

.control-room-touch {
  position: relative;
  width: 100vw;
  height: 100vh;
  height: 100dvh;
  overflow: hidden;
}

.touch-stage {
  position: absolute;
  top: 50%;
  left: 50%;
  display: grid;
  /* 顶栏、四块、最下面一栏（左“需要你看”、右“今日动态”，固定高度，有无异常都不跳） */
  grid-template-rows: 136px minmax(0, 1fr) 228px;
  width: 1920px;
  height: 1080px;
  padding: 28px 56px 0;
  box-sizing: border-box;
  transform-origin: center center;
}

.touch-stage * {
  box-sizing: border-box;
}

.touch-stage__content { display: contents; }
.touch-stage__content[inert] { pointer-events: none; }

/* 锁屏键压在顶栏右上角留好的位置上（与小眼睛同一行、同一种样式） */
.touch-lock-slot { flex: none; width: 30px; height: 30px; }
.touch-screen-lock {
  position: absolute;
  top: 124px;
  right: 56px;
  z-index: 3;
}
.touch-screen-lock__toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: 1px solid var(--tv-rule);
  border-radius: 6px;
  background: var(--tv-bg);
  color: var(--tv-muted);
  cursor: pointer;
}
.touch-screen-lock__toggle.is-locked {
  color: var(--tv-laser);
  border-color: var(--tv-laser-dim);
}
.touch-screen-lock__toggle svg {
  width: 18px;
  height: 18px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}
.touch-screen-lock__confirm {
  position: absolute;
  top: 40px;
  right: 0;
  display: flex;
  gap: 10px;
  padding: 10px;
  border: 1px solid var(--tv-rule);
  border-radius: 8px;
  background: var(--tv-bg);
  box-shadow: 0 12px 32px rgba(0, 0, 0, 0.45);
}
.touch-screen-lock__confirm button {
  min-height: 44px;
  padding: 0 16px;
  border: 1px solid var(--tv-rule);
  border-radius: 6px;
  background: none;
  color: var(--tv-ink-2);
  font: inherit;
  font-size: 20px;
  white-space: nowrap;
  cursor: pointer;
}
.touch-screen-lock__confirm button.is-primary {
  color: var(--tv-laser);
  border-color: var(--tv-laser-dim);
}

/* ---------- 顶部 ---------- */
.touch-header {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto minmax(0, 1fr);
  align-items: center;
  gap: 24px;
  padding-bottom: 14px;
  border-bottom: 1px solid var(--tv-rule);
}

.touch-brand {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
}

.touch-crystal {
  flex: none;
  width: 110px;
  height: 130px;
  margin: -8px 0 -8px -10px;
}

.touch-title {
  min-width: 0;
}

.touch-title h1 {
  margin: 0;
  font-size: 40px;
  font-weight: 500;
  letter-spacing: 0.08em;
  line-height: 1;
  white-space: nowrap;
}

.touch-title p {
  margin: 10px 0 0;
  font-size: 20px;
  color: var(--tv-muted);
  letter-spacing: 0.2em;
  line-height: 1;
  white-space: nowrap;
}

.touch-title p b {
  color: var(--tv-laser);
  font-weight: 500;
}

.touch-clock {
  min-width: 0;
  text-align: right;
}

.touch-clock__date {
  margin-top: 4px;
  font-size: 20px;
  line-height: 1.2;
  color: var(--tv-muted);
  letter-spacing: 0.12em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.touch-clock__time {
  font: 600 66px/1 var(--tv-font-num);
  letter-spacing: 0.02em;
  font-variant-numeric: tabular-nums;
}

.touch-clock__time small {
  margin-left: 6px;
  font-size: 40px;
  color: var(--tv-muted);
}

.touch-clock__meta {
  display: flex;
  justify-content: flex-end;
  align-items: center;
  gap: 12px;
  min-width: 0;
  margin-top: 2px;
  font-size: 19px;
  line-height: 1.2;
  color: var(--tv-muted);
  letter-spacing: 0.08em;
  white-space: nowrap;
  overflow: hidden;
}

.touch-clock__meta .touch-refresh {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
}

.touch-monitor {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  color: var(--tv-laser);
}

.touch-monitor i {
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--tv-laser);
  animation: touch-ping-green 2.2s var(--tv-ease) infinite;
}

.touch-monitor.status-warning,
.touch-monitor.status-info {
  color: var(--tv-amber);
}

.touch-monitor.status-warning i,
.touch-monitor.status-info i {
  background: var(--tv-amber);
}

.touch-monitor.status-critical {
  color: var(--tv-danger);
}

.touch-monitor.status-critical i {
  background: var(--tv-danger);
}

.touch-refresh {
  font-weight: 400;
  color: var(--tv-muted);
  transition: color 0.4s;
}

.touch-refresh.is-fresh {
  color: var(--tv-laser);
}

.touch-privacy-toggle {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 30px;
  height: 30px;
  padding: 0;
  border: 1px solid var(--tv-rule);
  border-radius: 6px;
  background: none;
  color: var(--tv-muted);
  cursor: pointer;
}

.touch-privacy-toggle.is-visible {
  color: var(--tv-laser);
  border-color: var(--tv-laser-dim);
}

.touch-privacy-toggle :deep(svg) {
  width: 20px;
  height: 20px;
  fill: none;
  stroke: currentColor;
  stroke-width: 1.8;
  stroke-linecap: round;
  stroke-linejoin: round;
}

/* 进系统：和小眼睛同一行、同一种细框样式，字小 */
.touch-enter-system {
  height: 30px;
  padding: 0 10px;
  border: 1px solid var(--tv-rule);
  border-radius: 6px;
  background: none;
  color: var(--tv-muted);
  font-size: 14px;
  white-space: nowrap;
  cursor: pointer;
}

/* ---------- 主区 ---------- */
.touch-main {
  position: relative;
  display: grid;
  min-height: 0;
  overflow: hidden;
}

.touch-sweep {
  position: absolute;
  top: 0;
  right: -56px;
  left: -56px;
  height: 2px;
  background: linear-gradient(90deg, transparent 0, rgba(88, 192, 126, 0.95) 18%, rgba(88, 192, 126, 0.95) 82%, transparent 100%);
  opacity: 0;
  pointer-events: none;
  animation: touch-sweep 1.5s cubic-bezier(0.4, 0, 0.2, 1) 0.4s both;
}

.touch-sweep::before {
  content: '';
  position: absolute;
  right: 0;
  bottom: 2px;
  left: 0;
  height: 70px;
  background: linear-gradient(180deg, rgba(88, 192, 126, 0) 0, rgba(88, 192, 126, 0.07) 100%);
}

@keyframes touch-sweep {
  0% { top: 0; opacity: 0; }
  8% { opacity: 0.9; }
  92% { opacity: 0.9; }
  100% { top: 100%; opacity: 0; }
}

@keyframes touch-ping-green {
  0% { box-shadow: 0 0 0 0 rgba(88, 192, 126, 0.45); }
  100% { box-shadow: 0 0 0 12px rgba(88, 192, 126, 0); }
}


.touch-mail-modal {
  position: fixed;
  inset: 0;
  z-index: 1100;
  display: grid;
  place-items: center;
  padding: 24px;
  background: rgba(7, 10, 13, 0.58);
  backdrop-filter: blur(10px);
}

.touch-mail-modal__card {
  display: grid;
  gap: 18px;
  width: min(720px, 92vw);
  max-height: min(620px, 88vh);
  overflow: auto;
  padding: 22px;
  border: 1px solid rgba(222, 212, 184, 0.22);
  border-radius: 10px;
  background:
    linear-gradient(145deg, rgba(25, 32, 38, 0.98), rgba(15, 21, 26, 0.98)),
    #151b20;
  color: var(--touch-text);
  box-shadow: 0 28px 70px rgba(0, 0, 0, 0.42);
}

.touch-mail-modal__card header,
.touch-mail-modal__card footer {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: 16px;
  min-width: 0;
}

.touch-mail-modal__card small,
.touch-mail-modal__card footer span {
  color: var(--touch-muted);
  font-size: 12px;
  font-weight: 820;
  line-height: 1.3;
}

.touch-mail-modal__card h2 {
  margin: 4px 0 0;
  color: var(--touch-text);
  font-size: 24px;
  font-weight: 900;
  line-height: 1.24;
}

.touch-mail-modal__card p {
  margin: 0;
  color: rgba(245, 240, 230, 0.76);
  font-size: 15px;
  font-weight: 650;
  line-height: 1.75;
}

.touch-mail-modal__meta {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  min-width: 0;
}

.touch-mail-modal__meta span,
.touch-mail-modal__meta strong {
  min-height: 30px;
  padding: 7px 10px;
  border: 1px solid rgba(245, 240, 230, 0.12);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.04);
  color: rgba(245, 240, 230, 0.72);
  font-size: 12px;
  font-weight: 780;
  line-height: 1.2;
}

.touch-mail-modal__meta strong {
  color: var(--touch-amber);
}

.touch-mail-modal__card button {
  min-height: 42px;
  padding: 0 14px;
  border: 1px solid rgba(245, 240, 230, 0.16);
  border-radius: 8px;
  background: rgba(255, 255, 255, 0.045);
  color: var(--touch-text);
  font-size: 13px;
  font-weight: 840;
  cursor: pointer;
}

.touch-mail-modal__card footer button {
  border-color: rgba(216, 160, 63, 0.38);
  background: rgba(95, 63, 20, 0.44);
  color: #f5d08c;
}

.control-room-origin__go {
  display: flex;
  justify-content: flex-end;
  margin-top: var(--ds-space-4);
}

@media (prefers-reduced-motion: reduce) {
  .touch-monitor i,
  .touch-stage { animation: none !important; transition: none !important; }
  .touch-sweep { display: none; }
}
</style>
