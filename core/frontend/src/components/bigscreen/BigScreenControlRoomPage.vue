<script setup lang="ts">
import { onMounted, onUnmounted, ref, computed, watch } from 'vue'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import {
  ATTENTION_CHANGED_EVENT,
  ATTENTION_LIST_CHANGED_EVENT,
  getDashboardControlRoom,
  getMessagePlatformSummary,
  getSupervisorAlerts,
  getSupervisorWechat,
  getSupervisorWechatEvents,
  liveResourceKey,
  salesLedgerReadOptions,
} from '@/api'
import { useLatestIncomingMail } from '@/erpnext/messages'
import { useDocumentUpdates } from '@/erpnext/realtime'
import { sayStatus, siteToday } from '@/erpnext/documents'
import { useAttendance, type AttendancePerson, type AttendanceSummary } from '@/erpnext/office'
import { useElectricityPage, type ElectricityMeter, type ElectricitySummary } from '@/erpnext/electricity'
import { ensureErpnextSession } from '@/erpnext/session'
import ControlRoomDashboard from './BigScreenDashboard.vue'
import type { BigScreenConfig } from './bigScreenConfig'
import ModuleHistoryList from '@/components/attention/ModuleHistoryList.vue'
import { moduleHistoryOf } from '@/components/attention/moduleHistory'

import { RouterLink, type LocationQueryValue } from 'vue-router'

const props = defineProps<{
  config: BigScreenConfig
  desktopHomePath: string
  history?: LocationQueryValue | LocationQueryValue[]
}>()
const historyModule = computed(() => moduleHistoryOf(props.history))
const narrowViewportQuery = window.matchMedia('(max-width: 900px)')
const isNarrowViewport = ref(narrowViewportQuery.matches)
const CONTROL_ROOM_TIMEOUT_MS = 30_000
const CONTROL_ROOM_RETRY_DELAY_MS = 1_200

const supervisorAlert = ref<any>(null)
const healthMissing = ref(true)
const supervisorWechatEvents = ref<any[]>([])
const healthCoverage = ref<any[]>([])
const messagePlatformSummary = ref<any>(null)
const mail = useLatestIncomingMail()
const recentMail = computed(() => (mail.data || []).map(row => ({
  title: row.subject || undefined, summary: row.sender_full_name, received_at: row.communication_date,
  source_label: '邮件', status_label: sayStatus(row.status),
})))
let realtimeTimer: number | null = null
let healthInFlight = false
let disposed = false

function wait(ms: number) {
  return new Promise((resolve) => window.setTimeout(resolve, ms))
}

function formatCachedTime(value: number | null) {
  if (!value) return '未知时间'
  return new Date(value).toLocaleTimeString('zh-CN', { timeZone: BEIJING_TIME_ZONE, hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23' })
}

function isRetryableControlRoomError(err: any) {
  const code = String(err?.code || '').toLowerCase()
  const message = String(err?.message || '').toLowerCase()
  return code === 'econnaborted'
    || message.includes('timeout')
    || (!err?.response && Boolean(err?.request))
}

// ---- 业务资源：控制室、统一工作队列、考勤、用电（与其它页面共用一份缓存，版本不变就复用）----
const boardEnabled = computed(() => !isNarrowViewport.value && !historyModule.value)
// 主看板先读完，辅助读取再发，避免和主看板抢后端冷构建（启动与版本变化后的换新都一样）。
let controlRoomPending: Promise<unknown> | null = null
async function afterControlRoom() {
  await controlRoomPending?.catch(() => undefined)
}

const controlRoom = useReadResource<any>({
  key: () => liveResourceKey('dashboard-control-room'),
  readOptions: salesLedgerReadOptions,
  enabled: boardEnabled,
  fetcher: () => {
    const request = (async () => {
      try {
        return (await getDashboardControlRoom({ timeout: CONTROL_ROOM_TIMEOUT_MS })).data
      } catch (err) {
        // 首次读取超时/断网时再试一次；已有数据时失败直接保留旧数据。
        if (controlRoom.data.value || disposed || !isRetryableControlRoomError(err)) throw err
        await wait(CONTROL_ROOM_RETRY_DELAY_MS)
        if (disposed) throw err
        return (await getDashboardControlRoom({ timeout: CONTROL_ROOM_TIMEOUT_MS })).data
      }
    })()
    controlRoomPending = request
    return request
  },
})
function shiftIsoDate(isoDate: string, days: number) {
  const [year, month, day] = isoDate.split('-').map(Number)
  const date = new Date(Date.UTC(year || 1970, (month || 1) - 1, (day || 1) + days))
  return date.toISOString().slice(0, 10)
}

function utcNaiveToIso(value: unknown): string | null {
  const raw = String(value || '').trim()
  if (!raw) return null
  if (/(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(raw)) return raw
  if (/^\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}/.test(raw)) return `${raw.replace(' ', 'T')}Z`
  return raw
}

const attendanceToday = ref(siteToday())
const attendanceRange = computed(() => ({
  start: shiftIsoDate(attendanceToday.value, -6),
  end: attendanceToday.value,
}))
const attendanceReport = useAttendance(attendanceRange)
const electricityReport = useElectricityPage()
const electricityLoadedAt = ref<string | null>(null)

async function reloadAttendanceReport() {
  if (disposed || !boardEnabled.value) return
  attendanceToday.value = siteToday()
  await afterControlRoom()
  if (disposed || !boardEnabled.value) return
  const state = await ensureErpnextSession()
  if (disposed || state !== 'ready') return
  await attendanceReport.reload().catch(() => undefined)
}

async function reloadElectricityReport() {
  if (disposed || !boardEnabled.value) return
  await afterControlRoom()
  if (disposed || !boardEnabled.value) return
  const state = await ensureErpnextSession()
  if (disposed || state !== 'ready') return
  await electricityReport.reload()
    .then(() => { electricityLoadedAt.value = new Date().toISOString() })
    .catch(() => undefined)
}

const data = computed<any>(() => controlRoom.data.value ?? null)
const loading = computed(() => !controlRoom.data.value && !controlRoom.error.value)
const error = computed(() => {
  const err: any = controlRoom.error.value
  if (!err || controlRoom.data.value) return ''
  return err?.response?.data?.detail || err?.message || '控制室大屏数据读取失败'
})
const staleWarning = computed(() => (controlRoom.error.value && controlRoom.data.value
  ? `正式数据刷新失败，当前展示 ${formatCachedTime(controlRoom.updatedAt.value)} 的缓存数据`
  : ''))
const companyActivity = computed(() => data.value?.company_activity || null)
const companyActivityError = computed(() => Boolean(error.value || staleWarning.value))
const attendanceOverview = computed<any>(() => {
  const rows = attendanceReport.data?.result
  if (!Array.isArray(rows) || !rows.length) return null
  const summary = rows.find((row): row is AttendanceSummary => row.row_kind === 'summary') || null
  const people = rows.filter((row): row is AttendancePerson => row.row_kind === 'person')
  const latestBatch = summary?.sync?.latest || null
  let latestDate = String(latestBatch?.bizhub_attendance_date || '').trim()
  if (!latestDate) {
    const dates = people.flatMap((person) => person.cells
      .filter((cell) => cell.kind !== 'future' && cell.kind !== 'nodata')
      .map((cell) => cell.date))
    latestDate = dates.sort().slice(-1)[0] || ''
  }
  let checkedInCount = 0
  let notCheckedInCount = 0
  if (latestDate) {
    for (const person of people) {
      const cell = person.cells.find((item) => item.date === latestDate)
      if (!cell || cell.kind === 'nodata' || cell.kind === 'future') continue
      if (cell.inTime) checkedInCount += 1
      else notCheckedInCount += 1
    }
  }
  const latestImportedAt = utcNaiveToIso(latestBatch?.bizhub_attendance_source_time)
  return {
    latest_day: {
      attendance_date: latestDate || null,
      imported_at: latestImportedAt,
      checked_in_count: checkedInCount,
      not_checked_in_count: notCheckedInCount,
    },
    sync_health: {
      latest_attendance_date: latestDate || null,
      latest_imported_at: latestImportedAt,
    },
  }
})
const electricityOverview = computed<any>(() => {
  const rows = electricityReport.data?.result
  if (!Array.isArray(rows) || !rows.length) return null
  const summary = rows.find((row): row is ElectricitySummary => row.row_kind === 'summary') || null
  const meters = rows.filter((row): row is ElectricityMeter => row.row_kind === 'meter')
  const latestBalanceDate = meters
    .map((meter) => String(meter.latest || '').trim())
    .filter(Boolean)
    .sort()
    .slice(-1)[0] || summary?.latestDay || null
  return {
    checked_at: electricityLoadedAt.value,
    summary: { latest_balance_date: latestBalanceDate },
    companies: meters.map((meter) => ({
      account: {
        display_name: meter.account_name || meter.key,
        company_key: meter.key,
      },
      latest_balance: meter.balance != null || meter.latest
        ? {
          display_amount_yuan: meter.balance,
          snapshot_date: meter.latest,
        }
        : undefined,
    })),
  }
})

watch(() => controlRoom.error.value, (err) => {
  if (!err) return
  if (controlRoom.data.value) console.warn('Failed to refresh control room dashboard', err)
  else console.error('Failed to load control room dashboard', err)
})

// ---- 实时部分：运行健康、微信事件、消息平台巡检，独立读取 ----
// 不走统一读缓存（声明的例外：本来就要实时）：大屏的运行健康和微信事件按轮询现读。
async function loadSupervisorHealth() {
  try {
    const payload = await getSupervisorWechat() as any
    if (disposed) return
    if (!payload?.alert_summary?.overall_status && !payload?.health_coverage?.length) throw new Error('健康读数为空')
    healthMissing.value = false
    supervisorAlert.value = payload.alert_summary || null
    healthCoverage.value = Array.isArray(payload.health_coverage) ? payload.health_coverage : []
  } catch (err) {
    try {
      const fallback = await getSupervisorAlerts() as any
      if (disposed) return
      if (!fallback?.overall_status) throw new Error('告警读数为空')
      healthMissing.value = false
      supervisorAlert.value = fallback
      healthCoverage.value = []
    } catch (fallbackErr) {
      if (disposed) return
      healthMissing.value = true
      console.warn('Failed to load control room supervisor health', err, fallbackErr)
    }
  }
}

async function loadSupervisorWechatEvents() {
  try {
    const payload = await getSupervisorWechatEvents({ limit: 20 }) as any
    if (disposed) return
    supervisorWechatEvents.value = Array.isArray(payload.events) ? payload.events : []
  } catch (err) {
    if (disposed) return
    supervisorWechatEvents.value = []
    console.warn('Failed to load control room supervisor WeChat events', err)
  }
}

async function loadMessagePlatform() {
  const [summary] = await Promise.allSettled([getMessagePlatformSummary(), mail.reload()])
  if (!disposed && summary.status === 'fulfilled') messagePlatformSummary.value = summary.value.data
}

async function refreshHealth() {
  if (healthInFlight || disposed || !boardEnabled.value) return
  healthInFlight = true
  try {
    await Promise.allSettled([loadSupervisorHealth(), loadSupervisorWechatEvents()])
  } finally {
    healthInFlight = false
  }
}

const minute = 60_000
let lastBoard = 0
let lastHealth = 0
let lastUtilities = 0
const boardTypes = ['Sales Order', 'Delivery Note', 'Sales Invoice', 'Item', 'Item Group', 'Purchase Invoice',
  'Payment Entry', 'Stock Entry', 'ToDo',
  'Communication', 'Comment', 'Note']
const types = [...boardTypes, 'Attendance', 'Electricity Record']
const online = useDocumentUpdates(types, boardEnabled, changes => {
  if (document.hidden) return
  if (boardTypes.some(type => changes.has(type))) {
    controlRoom.refresh()
    lastBoard = Date.now()
  }
  if (changes.has('Communication') || changes.has('ToDo')) void loadMessagePlatform()
  if (changes.has('Attendance') || changes.has('Note')) void reloadAttendanceReport()
  if (changes.has('Electricity Record') || changes.has('Note')) void reloadElectricityReport()
})

function refreshDue(wake = false) {
  if (disposed || document.hidden || !boardEnabled.value) return
  const now = Date.now()
  const hour = Number(new Intl.DateTimeFormat('en-GB', {
    timeZone: BEIJING_TIME_ZONE, hour: '2-digit', hourCycle: 'h23',
  }).format(now))
  const night = hour >= 22 || hour < 7
  if (wake || now - lastBoard >= (online.value || night ? 5 : 1) * minute) {
    lastBoard = now
    controlRoom.refresh()
    void loadMessagePlatform()
  }
  if (now - lastHealth >= (night ? 5 : 2) * minute) {
    lastHealth = now
    void refreshHealth()
  }
  const currentDay = siteToday()
  if (currentDay !== attendanceToday.value || now - lastUtilities >= 15 * minute) {
    lastUtilities = now
    void reloadAttendanceReport()
    void reloadElectricityReport()
  }
}

function startRealtimeTimer() {
  if (realtimeTimer != null || disposed || !boardEnabled.value) return
  lastUtilities = lastBoard = lastHealth = Date.now()
  void refreshHealth()
  void loadMessagePlatform()
  void reloadAttendanceReport()
  void reloadElectricityReport()
  realtimeTimer = window.setInterval(refreshDue, minute)
}

function stopRealtimeTimer() {
  if (realtimeTimer == null) return
  window.clearInterval(realtimeTimer)
  realtimeTimer = null
}

function syncViewportMode() {
  isNarrowViewport.value = narrowViewportQuery.matches
  if (!boardEnabled.value) {
    stopRealtimeTimer()
    return
  }
  startRealtimeTimer()
}

// 事项变化（本端处置、推送的异常清单变化）不推进业务版本，控制室单独重读；
// 读取在途时到达的多次事件只在读完后补一次。
function refreshAttentionProjection() {
  if (!boardEnabled.value) return
  controlRoom.refresh()
}

function refreshWhenVisible() {
  if (document.visibilityState !== 'visible' || realtimeTimer == null) return
  refreshDue(true)
}

function onInteraction() {
  if (Date.now() - lastBoard >= minute) refreshDue(true)
}

watch(boardEnabled, () => syncViewportMode())

onMounted(() => {
  syncViewportMode()
  narrowViewportQuery.addEventListener('change', syncViewportMode)
  window.addEventListener(ATTENTION_CHANGED_EVENT, refreshAttentionProjection)
  window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshAttentionProjection)
  window.addEventListener('pointerdown', onInteraction, { passive: true })
  document.addEventListener('visibilitychange', refreshWhenVisible)
})

onUnmounted(() => {
  disposed = true
  narrowViewportQuery.removeEventListener('change', syncViewportMode)
  window.removeEventListener(ATTENTION_CHANGED_EVENT, refreshAttentionProjection)
  window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshAttentionProjection)
  window.removeEventListener('pointerdown', onInteraction)
  document.removeEventListener('visibilitychange', refreshWhenVisible)
  stopRealtimeTimer()
})
</script>

<template>

  <ModuleHistoryList v-if="historyModule" />

  <section v-else class="bigscreen-page" aria-label="AI 总监独立大屏">
    <div v-if="isNarrowViewport" class="bigscreen-narrow-fallback" role="note">
      <span>AI 总控大屏</span>
      <h1>请使用桌面或大屏查看</h1>
      <p>该页面按大屏信息密度设计；窄屏端不加载画布，避免状态重叠和无效请求。</p>
      <RouterLink :to="desktopHomePath">回首页</RouterLink>
    </div>
    <div v-if="!isNarrowViewport && staleWarning" class="bigscreen-stale-warning" role="status" aria-live="polite">
      {{ staleWarning }}
    </div>
    <div v-if="!isNarrowViewport" class="bigscreen-page__body">
      <ControlRoomDashboard
        mode="touch"
        :enter-system-path="desktopHomePath"
        :payload="data"
        :company-activity="companyActivity"
        :company-activity-error="companyActivityError"
        :supervisor-alert="supervisorAlert"
        :supervisor-wechat-events="supervisorWechatEvents"
        :health-coverage="healthCoverage"
        :health-missing="healthMissing"
        :message-platform-summary="messagePlatformSummary"

        :mail-recent-tasks="recentMail"
        :attendance-overview="attendanceOverview"
        :electricity-overview="electricityOverview"
        :loading="loading"
        :error="error"
        :config="config"
      />
    </div>
  </section>
</template>

<style scoped>
h1 { font-size: 26px; margin: 0 0 8px; }

.bigscreen-page {
  isolation: isolate;
  display: block;
  width: 100vw;
  height: 100vh;
  height: 100dvh;
  overflow: hidden;
  background: #0e1110;
}

.bigscreen-page__body {
  position: relative;
  z-index: 1;
  min-width: 0;
  min-height: 0;
  width: 100%;
  height: 100%;
  overflow: hidden;
}

.bigscreen-narrow-fallback {
  display: none;
}

.bigscreen-stale-warning {
  position: fixed;
  z-index: 20;
  top: 10px;
  left: 50%;
  max-width: min(90vw, 680px);
  padding: 8px 14px;
  border: 1px solid rgba(251, 191, 36, 0.5);
  border-radius: 8px;
  background: rgba(120, 53, 15, 0.94);
  color: #fef3c7;
  font-size: 13px;
  font-weight: 700;
  text-align: center;
  transform: translateX(-50%);
  box-shadow: 0 8px 24px rgba(0, 0, 0, 0.28);
}

.bigscreen-page__body :deep(.control-room--touch),
.bigscreen-page__body :deep(.control-room-touch),
.bigscreen-page__body :deep(.control-room__viewport) {
  width: 100%;
  height: 100%;
}

.bigscreen-page__body :deep(.control-room-touch) {
  padding-top: 12px;
}

@media (max-width: 900px) {
  .bigscreen-page {
    display: grid;
    min-height: 100dvh;
    place-items: center;
    padding: 24px;
    background: #1a1611;
  }

  .bigscreen-page__body,
  .bigscreen-stale-warning {
    display: none;
  }

  .bigscreen-narrow-fallback {
    display: flex;
    width: min(100%, 420px);
    flex-direction: column;
    align-items: flex-start;
    gap: 12px;
    padding: 28px;
    border: 1px solid rgba(255, 255, 255, 0.12);
    border-radius: 16px;
    background: #161d22;
    color: #f7fafc;
    box-shadow: 0 20px 50px rgba(0, 0, 0, 0.28);
  }

  .bigscreen-narrow-fallback span {
    color: var(--wb-green);
    font-size: 13px;
    font-weight: 700;
    letter-spacing: 0.08em;
  }

  .bigscreen-narrow-fallback h1,
  .bigscreen-narrow-fallback p {
    margin: 0;
  }

  .bigscreen-narrow-fallback h1 {
    font-size: clamp(24px, 7vw, 30px);
    line-height: 1.2;
  }

  .bigscreen-narrow-fallback p {
    color: #aebbc4;
    font-size: 15px;
    line-height: 1.65;
  }

  .bigscreen-narrow-fallback a {
    display: inline-flex;
    min-height: 48px;
    align-items: center;
    justify-content: center;
    padding: 0 18px;
    border-radius: 9px;
    background: #2b8f69;
    color: #fff;
    font-weight: 700;
    text-decoration: none;
  }
}
</style>
