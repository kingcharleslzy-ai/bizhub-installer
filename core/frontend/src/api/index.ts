import { shallowRef } from 'vue'
import { MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import axios, { type AxiosResponse, type InternalAxiosRequestConfig } from 'axios'
import { createDataVersionSync, type DataVersionFetchResult } from '@bizhub-shared/dataVersionSync'
import { parseDataVersion, sharedReadCache } from '@bizhub-shared/readResourceCache'
import { authHeaders, clearSession, getCurrentAccessProfile, getCurrentAccountName, isAuthenticated, isEntryOnlyAccount } from '../stores/auth'
import { USER_STATE_CLEARED_EVENT } from '../clientState'
import { loginUrlForCurrentPage } from '../loginRedirect'
import { resolveApiBase } from './base'
import type { ColumnDictionary } from '../profileContract'

const apiBase = resolveApiBase()

const api = axios.create({
  baseURL: apiBase,
  timeout: 15000,
  // 带上 ERPNext 的登录小饼干（同网址）；认人见 stores/auth.ts 的 authHeaders。
  withCredentials: true,
})

const runtimeColumnDictionary = shallowRef<ColumnDictionary | null>(null)
if (typeof window !== 'undefined') {
  window.addEventListener(USER_STATE_CLEARED_EVENT, () => { runtimeColumnDictionary.value = null })
}

export function resolveMediaRequestUrl(url: string): string {
  if (/^(blob:|data:|https?:\/\/)/i.test(url)) return url
  if (url.startsWith('/')) return `${apiBase}${url}`
  return `${apiBase}/${url}`
}

export async function fetchAuthenticatedMediaResponse(url: string, signal?: AbortSignal): Promise<Response> {
  const res = await fetch(resolveMediaRequestUrl(url), {
    credentials: 'include',
    cache: 'no-store',
    signal,
    headers: authHeaders(),
  })
  if (res.status === 401) {
    clearSession()
    window.location.href = loginUrlForCurrentPage()
    throw new Error('未登录')
  }
  if (!res.ok) {
    throw new Error(`媒体加载失败: ${res.status}`)
  }
  return res
}

const WORKBENCH_REVIEW_TIMEOUT_MS = 120000
const SUPERVISOR_REQUEST_TIMEOUT_MS = 20000

// 后台冷快照还没算出来时老后台回 202（正文只有一句“××正在算，算好自动换上”）：当“正在算”抛出去，不当数据，
// 读缓存不存它，已有数据的页面照旧保留旧的，下一轮自然再取。
export class SnapshotPreparingError extends Error {}

const liveApiGet = async (path: string, config?: Parameters<typeof api.get>[1]) => {
  if (!path.startsWith('/api/')) {
    throw new Error(`liveApiGet expects an /api/ path, got: ${path}`)
  }
  const response = await api.get(path, config)
  if (response.status === 202) throw new SnapshotPreparingError(String(response.data?.message || '正在算，算好自动换上'))
  return response
}

// 页面资源（useReadResource）共用一份缓存（shared-frontend/src/readResourceCache.ts）：
// 有业务版本时版本不变就复用，没有版本时按 30 秒 TTL；key 带登录身份与权限范围。
// 接口函数本身每次直读，不再各自缓存。
const readCache = sharedReadCache

function stableCacheValue(value: unknown): unknown {
  if (Array.isArray(value)) return value.map(stableCacheValue)
  if (value && typeof value === 'object') {
    return Object.fromEntries(
      Object.entries(value as Record<string, unknown>)
        .filter(([, item]) => item !== undefined)
        .sort(([left], [right]) => left.localeCompare(right))
        .map(([key, item]) => [key, stableCacheValue(item)]),
    )
  }
  return value
}

// 认证范围：账号 + 角色 + 权限。换账号或权限变化后不会命中上一范围的缓存。
export function authScopeKey(): string {
  const profile = getCurrentAccessProfile()
  return `${getCurrentAccountName()}#${[...profile.roles].sort().join(',')}#${[...profile.permissions].sort().join(',')}|`
}

// 页面资源（useReadResource）的 key 与读取函数：单个 GET 按路径 + 查询参数命名，带认证范围。
export type LiveRead = { key: string; fetcher: () => Promise<AxiosResponse> }
export function liveRead(path: string, params?: Record<string, unknown>): LiveRead {
  const config = params ? { params } : undefined
  return { key: `${authScopeKey()}${path}:${JSON.stringify(stableCacheValue(params || {}))}`, fetcher: () => liveApiGet(path, config) }
}
// 由多次请求拼成的页面资源（如分页合并）用自己的名字，同样带认证范围。
export function liveResourceKey(name: string, params?: Record<string, unknown>): string {
  return `${authScopeKey()}resource:${name}:${JSON.stringify(stableCacheValue(params || {}))}`
}

// 业务版本：GET /api/data-versions 与 attention 推送里的 data_version。旧后端没有该接口时退回 TTL。
export const getDataVersions = async (): Promise<DataVersionFetchResult> => {
  try {
    const response = await api.get('/api/data-versions')
    return parseDataVersion(response.data) || 'unsupported'
  } catch (error: any) {
    if (error?.response?.status === 404 || error?.response?.status === 405) return 'unsupported'
    throw error
  }
}

export const dataVersionSync = createDataVersionSync({
  cache: readCache,
  fetchVersion: getDataVersions,
  isVisible: () => typeof document === 'undefined' || document.visibilityState === 'visible',
  // 录单专用账号只走录入接口（其余 403），录入页列表直读账本，不跟业务版本。
  isActive: () => isAuthenticated() && !isEntryOnlyAccount(),
})

// 本端写操作成功后统一调用：先标旧并立即复核版本（第一批：全局）。
export function invalidateResources(prefix?: string) {
  return dataVersionSync.invalidate(prefix === undefined ? undefined : `${authScopeKey()}${prefix}`)
}

// 写操作 .then(invalidatedAfterWrite, recheckAfterFailedWrite)：成功后失效并复核版本；
// 失败（结果不明）只复核版本，不宣告业务已变。
function invalidatedAfterWrite<T>(response: T): T {
  void invalidateResources()
  return response
}
function recheckAfterFailedWrite(error: unknown): never {
  void dataVersionSync.check({ force: true })
  throw error
}

export const ATTENTION_CHANGED_EVENT = 'bizhub:attention-changed'
// The server-side unified list moved (stream/version); pages showing it re-read
// their module view.  Kept apart from ATTENTION_CHANGED_EVENT so a busy
// database does not re-run every heavy listener of local resolution actions.
export const ATTENTION_LIST_CHANGED_EVENT = 'bizhub:attention-list-changed'
const ATTENTION_CHANGED_STORAGE_KEY = 'bizhub.attention.changed'

function publishAttentionChanged() {
  window.dispatchEvent(new CustomEvent(ATTENTION_CHANGED_EVENT))
  try {
    localStorage.setItem(ATTENTION_CHANGED_STORAGE_KEY, String(Date.now()))
  } catch {
    // Same-tab refresh still works when storage is unavailable.
  }
}

// A committed resolution action re-reads the navigation badges at once; a
// failed request rejects before this runs and publishes nothing.
function publishAttentionChangedAfter<T>(response: T): T {
  publishAttentionChanged()
  return response
}

if (typeof window !== 'undefined') {
  // 退出登录：清空全部缓存，在途请求读回也不回填。
  window.addEventListener(USER_STATE_CLEARED_EVENT, () => readCache.purge())
  window.addEventListener('storage', (event) => {
    if (event.key === ATTENTION_CHANGED_STORAGE_KEY) {
      void invalidateResources()
      window.dispatchEvent(new CustomEvent(ATTENTION_CHANGED_EVENT))
    }
  })
}

async function supervisorRequest<T>(path: string, init?: RequestInit, timeoutMs = SUPERVISOR_REQUEST_TIMEOUT_MS): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), timeoutMs)
  try {
    const res = await fetch(`${apiBase}${path}`, {
      ...init,
      credentials: 'include',
      signal: controller.signal,
      headers: {
        'Content-Type': 'application/json',
        ...authHeaders(),
        ...(init?.headers || {}),
      },
    })
    let data: any = null
    try {
      data = await res.json()
    } catch {
      data = null
    }
    if (!res.ok) {
      const error: any = new Error(data?.detail || `Request failed: ${res.status}`)
      error.response = { status: res.status, data }
      throw error
    }
    return data as T
  } catch (error: any) {
    if (error?.name === 'AbortError') {
      const timeoutError: any = new Error('Supervisor request timeout')
      timeoutError.code = 'ECONNABORTED'
      throw timeoutError
    }
    throw error
  } finally {
    window.clearTimeout(timer)
  }
}

// Attach token to every request
api.interceptors.request.use((config) => {
  for (const [name, value] of Object.entries(authHeaders())) config.headers[name] = value
  return config
})

// 发版重启那几秒自动再读：后台网页只有一个进程，发版先停再起，停的这几秒读数回 502，整体维护期间回 503，
// 换 ERPNext 镜像时登录核对也回 503（12-05 回读：42 小时 502 共 472 次、503 共 308 次，集中在发版时刻，#3693）。
// 以前页面一碰到就显示读不到。只对读（GET）再读，最多 3 次，按 1、2、4 秒等，503 带 Retry-After 就按它（最多 5 秒）；
// 写请求不重发，超时（已经等了 15 秒）和主动取消也不重发。
const GATEWAY_RETRY_STATUSES = new Set([502, 503, 504])
const GATEWAY_RETRY_DELAYS_MS = [1000, 2000, 4000]
type RetryableConfig = InternalAxiosRequestConfig & { gatewayRetry?: number }

function gatewayRetryDelay(err: any): number | null {
  const config = err?.config as RetryableConfig | undefined
  if (!config || String(config.method || 'get').toLowerCase() !== 'get' || config.signal?.aborted) return null
  const status = err.response?.status
  if (status ? !GATEWAY_RETRY_STATUSES.has(status) : err.code !== 'ERR_NETWORK') return null
  const attempt = config.gatewayRetry || 0
  if (attempt >= GATEWAY_RETRY_DELAYS_MS.length) return null
  config.gatewayRetry = attempt + 1
  const retryAfter = Number(err.response?.headers?.['retry-after'])
  return retryAfter > 0 ? Math.min(retryAfter * 1000, 5000) : GATEWAY_RETRY_DELAYS_MS[attempt] ?? null
}

// Redirect to login on 401; 403 clears this login scope's cached reads.
api.interceptors.response.use(
  (res) => res,
  async (err) => {
    if (err.response?.status === 403) readCache.purge(authScopeKey())
    if (err.response?.status === 401) {
      clearSession()
      window.location.href = loginUrlForCurrentPage()
    }
    const delay = gatewayRetryDelay(err)
    if (delay !== null) {
      await new Promise((resolve) => window.setTimeout(resolve, delay))
      return api(err.config)
    }
    return Promise.reject(err)
  },
)

// Dashboard
export const getNavBadges = () => liveApiGet('/api/supervisor/nav-badges')
export const getDashboardControlRoom = (config?: Parameters<typeof api.get>[1]) => liveApiGet('/api/dashboard/control-room', config)
// 大屏一栏大数背后的逐条（点开才读）。
export const getControlRoomModuleOrigin = async (key: string) =>
  (await api.get(`/api/dashboard/control-room/modules/${encodeURIComponent(key)}/origin`)).data
// 手机今天页开头：今天早报里的业内新闻或行情（后端读当天已生成的早报，不现场去搜）。
export interface SupervisorTodayBrief {
  business_date: string
  kind: 'news' | 'market' | 'brief' | 'none'
  label: string
  title: string
  sub: string
  summary: string
  source_label: string
  source_url: string | null
  published_date: string | null
}
// 带上页面认的“今天”（北京时间日期）：通用早报按这一天数昨日单据；企业早报照旧按服务器当天。
export const getSupervisorTodayBrief = (day?: string) => liveApiGet('/api/supervisor/today-brief', day ? { params: { date: day } } : undefined)
  .then((response) => response.data as SupervisorTodayBrief)
// 读自己刚写的：待办处理成功后，工作队列快照按这次写入重算好之前，“要你处理”“异常”的读数先拿掉这一条、
// 总数扣一。处理成功的待办都离开这两处（结掉、记入正式记录或交值班台进“处理记录”），处理记录不扣；
// 快照生成时间晚于处理时刻就以服务器为准。
const SETTLED_WORK_ITEM_TTL_MS = 10 * 60_000
const settledWorkItems = new Map<string, { appliedAt: number; settledAt: number }>()
const seenWorkItemCategories = new Map<string, string>()

function rememberSettledWorkItem<T extends { data?: any }>(itemKey: string, response: T): T {
  settledWorkItems.set(itemKey, { appliedAt: Date.parse(response.data?.applied_at || '') || Date.now(), settledAt: Date.now() })
  return response
}

function withoutSettledWorkItems(response: any, params: any) {
  const data = response?.data
  if (!Array.isArray(data?.items)) return response
  for (const item of data.items) if (item?.item_key && item.category) seenWorkItemCategories.set(item.item_key, item.category)
  const generatedAt = Date.parse(data.generated_at || '')
  for (const [key, entry] of settledWorkItems) {
    if (generatedAt >= entry.appliedAt || Date.now() - entry.settledAt > SETTLED_WORK_ITEM_TTL_MS) settledWorkItems.delete(key)
  }
  // 按编号读刚处理成功的那一条（消息页里待回复那封带的卡）：同样先拿掉，卡片当场消失。
  if (params?.item_key && settledWorkItems.has(params.item_key)) return { ...response, data: { ...data, items: [], total: 0 } }
  const categories = String(params?.category || '').split('+').filter(Boolean)
  if (!settledWorkItems.size || params?.item_key || !categories.length || categories.includes('progress')) return response
  const hidden = [...settledWorkItems.keys()].filter((key) => categories.includes(seenWorkItemCategories.get(key) || '')).length
  const minus = (value: unknown) => (typeof value === 'number' ? Math.max(0, value - hidden) : value)
  return {
    ...response,
    data: {
      ...data,
      items: data.items.filter((item: any) => !settledWorkItems.has(item?.item_key)),
      total: minus(data.total),
      known_total: minus(data.known_total),
      display_total: minus(data.display_total),
    },
  }
}

export const getDashboardWorkQueue = (config?: Parameters<typeof api.get>[1]) =>
  liveApiGet('/api/dashboard/work-queue', config).then((response) => withoutSettledWorkItems(response, config?.params))

export const getAttentionVersion = () => liveApiGet('/api/attention/version')
export type AttentionStream = { done: Promise<void>; cancel: () => void }
export class AttentionStreamUnavailable extends Error {
  constructor(readonly status: number) {
    super(`attention stream unavailable: ${status}`)
  }
}
// The stream resolves when the server closes it and rejects on network/HTTP
// failure; `onChunk` lets the caller run an idle watchdog over heartbeats.
// Every event is handed over as-is: `attention_changed` carries the attention
// list version, and any payload may carry `data_version` (business revision).
export const openAttentionStream = (handlers: {
  onEvent: (event: string, data: any) => void
  onChunk?: () => void
}): AttentionStream => {
  const controller = new AbortController()
  const done = (async () => {
    const res = await fetch(`${apiBase}/api/attention/stream`, {
      credentials: 'include',
      signal: controller.signal,
      headers: {
        Accept: 'text/event-stream',
        ...authHeaders(),
      },
    })
    if (!res.ok || !res.body) throw new AttentionStreamUnavailable(res.status)
    await readServerSentEvents(res.body, ({ event, data }) => handlers.onEvent(event, data), handlers.onChunk)
  })().catch((error: any) => {
    if (error?.name === 'AbortError' && controller.signal.aborted) return
    throw error
  })
  return { done, cancel: () => controller.abort() }
}

// Processing
export const getSpecReportLabels = (specs: string[]) => {
  const params = new URLSearchParams()
  specs.forEach((spec) => params.append('spec', spec))
  return liveApiGet(`/api/master-data/spec-report-labels?${params.toString()}`)
}

// Sales
// 只给本来就要实时的大屏用：钱的资源按短期重验。
// 不设旧值保留期：大屏每 30 秒换新，保留期一到而新数还在路上时会整页撤成“加载中”（所有者 11-27 看到的闪屏）；
// 换新期间照旧显示上一版，换新失败由大屏顶上的提示写明是几点的数。
export const salesLedgerReadOptions = { versioned: false, ttlMs: 30_000 } as const
export const markLogisticsShipmentNonBusiness = (shipmentId: number | string, data?: {
  scope?: 'personal' | 'non_business'
  reason?: string | null
  reviewer?: string
}) =>
  api.post(`/api/logistics/shipments/${shipmentId}/mark-non-business`, data || { scope: 'personal' })
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
// 人工确认已收到（W62 物流 Owner）：收到日期留空 = 当天；撤销后回到顺丰原状态。
export const confirmLogisticsShipmentDelivered = (shipmentId: number | string, data: {
  delivered_date?: string | null
  note?: string | null
  confirmed_by?: string
}) =>
  api.post(`/api/logistics/shipments/${shipmentId}/confirm-delivered`, data)
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
export const revokeLogisticsShipmentDelivered = (shipmentId: number | string, data?: { revoked_by?: string; reason?: string | null }) =>
  api.post(`/api/logistics/shipments/${shipmentId}/confirm-delivered/revoke`, data || {})
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
export const getExternalSyncStatus = () => liveApiGet('/api/ops/external-sync/status')
// 每类可更正数据要有的写权限（后端取自数据集登记，只取一次）。
let businessEditPermissions: Promise<Record<string, string[]>> | null = null
export const getBusinessEditPermissions = () => {
  businessEditPermissions ||= api.get('/api/business-edits/permissions').then(
    (response) => (response.data || {}) as Record<string, string[]>,
    (reason) => {
      businessEditPermissions = null
      throw reason
    },
  )
  return businessEditPermissions
}

export const previewBusinessEdit = (data: {
  dataset_key: string
  row_key: string
  patch: Record<string, unknown>
  void?: boolean
  create?: boolean
  reason?: string | null
  editor?: string | null
}) => api.post('/api/business-edits/preview', data)

export const applyBusinessEdit = (data: {
  dataset_key: string
  row_key: string
  patch: Record<string, unknown>
  void?: boolean
  create?: boolean
  reason?: string | null
  editor?: string | null
  acknowledge_warnings?: boolean
  // 预览返回的原值（original_row）随保存回传；原值变了后端拒收。
  expected_original: Record<string, unknown>
}) => api.post('/api/business-edits/apply', data).then(invalidatedAfterWrite, recheckAfterFailedWrite).then(publishAttentionChangedAfter)

// WeChat
export const getMessagePlatformSummary = () =>
  liveApiGet('/api/message-platform/summary')
export type NotificationSwitchKey = 'wechat_followup' | 'runtime_alert'
export const setNotificationSwitch = (data: { key: NotificationSwitchKey; enabled: boolean }) =>
  api.post('/api/message-platform/notification-switches', data).then(invalidatedAfterWrite, recheckAfterFailedWrite)
export type ConnectorSwitchKey = string
export const setConnectorSwitch = (data: { key: ConnectorSwitchKey; enabled: boolean }) =>
  api.post('/api/message-platform/notification-switches', data).then(invalidatedAfterWrite, recheckAfterFailedWrite)
export const uploadOfficeDropFiles = (files: File[]) => {
  const form = new FormData()
  for (const file of files) form.append('files', file, (file as File & { webkitRelativePath?: string }).webkitRelativePath || file.name)
  return api.post<{ ok: boolean; received: number; processed: number; failed: number }>(
    '/api/ops/office-drop', form, { timeout: WORKBENCH_REVIEW_TIMEOUT_MS },
  ).then(invalidatedAfterWrite, recheckAfterFailedWrite).then(response => response.data)
}
// 设置页“团队成员与岗位”（事项 #241）：后端用管理员本人会话办，先核护栏、带修改时间防并发、写后回读。
// 请求头说明是电脑还是手机：手机打开设置页只读，后端也拒手机来的写。
export type TeamSurface = 'desktop' | 'phone'
export interface TeamMember {
  name: string; full_name: string; email: string; username: string; enabled: boolean; last_login: string
  modified: string; roles: string[]; program_account: boolean; is_me: boolean; lock_reason: string | null
  posts: string[] | null
}
export interface TeamPost { key: string; label: string; roles: string[]; available: boolean }
export interface TeamContext {
  manual_entry_enabled: boolean; manual_entry_source: string
  entry_roles: { status: string; blockers: string[]; cost_pending?: boolean }
  can_create: boolean; can_change_post: boolean; editable_on_this_surface: boolean
  posts: TeamPost[]; members: TeamMember[]
}
const TEAM_TIMEOUT_MS = 30000
const teamConfig = (surface: TeamSurface) => ({ timeout: TEAM_TIMEOUT_MS, headers: { 'X-BizHub-Surface': surface } })
export const getTeamContext = (surface: TeamSurface) =>
  api.get<TeamContext>('/api/ops/team-accounts/context', teamConfig(surface)).then(response => response.data)
export const teamAccountsAction = <T = Record<string, any>>(
  surface: TeamSurface,
  path: 'entry-roles/preview' | 'entry-roles/apply' | 'create' | 'update' | 'toggle-enabled' | 'reset-password',
  data: Record<string, unknown> = {},
) => api.post<T>(`/api/ops/team-accounts/${path}`, data, teamConfig(surface)).then(response => response.data)
// 待办统一处理入口：每条待办自带 actions（后端声明），所有渠道同一份；先预览、再带指纹执行。
export interface WorkItemAction {
  action_id: string
  label: string
  kind: 'answer' | 'owner' | 'client'
  writes: boolean
  primary?: boolean
  needs_note?: boolean
  consequence?: string
  target: string
}
export const previewWorkItemAction = (data: { item_key: string; action_id: string; note?: string | null }) =>
  api.post('/api/message-platform/work-items/actions/preview', data)
export const applyWorkItemAction = (data: { item_key: string; action_id: string; note?: string | null; expected_preview_hash: string }) =>
  api.post('/api/message-platform/work-items/actions/apply', data, { timeout: WORKBENCH_REVIEW_TIMEOUT_MS })
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
    .then((response) => rememberSettledWorkItem(data.item_key, response))
    .then(publishAttentionChangedAfter)
// 通用直投（Wave 1，#4279 的正式口）：本人登录投原件，后端按“本人＋请求号”认同一次投递，断网重发复用原请求号不重投。
// 回执只说收到了几件、下一步，不代表入库或记账；逐行收发退要先预演再带预演指纹确认。
export interface SubmissionReceipt { receipt: number; communication: string; item_count: number; media_status: string; next_action: string }
export interface FulfillmentLine { line: string; qty: string; warehouse?: string | null; rejected_qty?: string; rejected_warehouse?: string | null; batch_no?: string | null; serial_nos?: string[]; allowance_rate?: string | null }
export interface FulfillmentMovement { record_type: string; original: string; voucher: string; lines: FulfillmentLine[]; media_indices: number[] }
export interface SubmissionDetail {
  receipt: number
  communication: string
  status: string
  source: { media?: { index: number; filename: string; bytes: number }[]; media_status?: string; note?: string; received_at?: string } | null
  result: { suggestions?: { movement: FulfillmentMovement; preview: Record<string, any> }[]; unresolved?: string[] }
}
const SUBMISSION_TIMEOUT_MS = 120000
export const submitOriginals = (form: FormData) =>
  api.post<SubmissionReceipt>('/api/message-platform/submissions', form, { timeout: SUBMISSION_TIMEOUT_MS })
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
export const recallSubmission = (requestId: string) =>
  api.post<SubmissionReceipt>(`/api/message-platform/submissions/${encodeURIComponent(requestId)}/recall`)
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
export const getSubmission = (receipt: number) => api.get<SubmissionDetail>(`/api/message-platform/submissions/${receipt}`)
export const previewFulfillment = (data: { receipt: number; movement: FulfillmentMovement }) =>
  api.post('/api/message-platform/fulfillment/preview', data, { timeout: SUBMISSION_TIMEOUT_MS })
export const applyFulfillment = (data: { receipt: number; movement: FulfillmentMovement; expected_preview_hash: string }) =>
  api.post('/api/message-platform/fulfillment/apply', data, { timeout: SUBMISSION_TIMEOUT_MS })
    .then(invalidatedAfterWrite, recheckAfterFailedWrite)
// 原生库存余额 / 流水（ERPNext 自带 Stock Balance、Stock Ledger，按本人权限）：后端分清未开账、无权、读取失败和真有账。
export type NativeStockReport = 'balance' | 'ledger'
export const getNativeStock = (report: NativeStockReport, params: { from_date: string; to_date: string; warehouse?: string; item_code?: string }) =>
  api.get(`/api/message-platform/stock/${report}`, { params })
// 老板五数（通用档案后端）：各格各有状态，缺权、未开账、排队、读错都不写成 0；来源逐页翻，带快照与版本免得重复或漏笔。
export const getBossFigures = (month: string) => api.get('/api/message-platform/figures', { params: { month } })
export const getBossFigureLines = (figure: string, params: { month: string; offset: number; limit: number; snapshot?: string; version?: string }) =>
  api.get(`/api/message-platform/figures/${figure}/lines`, { params })
// 资金两件事（电脑端本人办）：先预览拿指纹，确认时带回；对不上后端回 409，页面请本人重新核。
export type FundsAction = 'fee' | 'transfer'
export const previewFunds = (action: FundsAction, body: Record<string, unknown>) =>
  api.post(`/api/message-platform/funds/${action}/preview`, body)
export const applyFunds = (action: FundsAction, body: Record<string, unknown>) =>
  api.post(`/api/message-platform/funds/${action}/apply`, body).then(invalidatedAfterWrite, recheckAfterFailedWrite)
// 开箱与财务。解析原件和回单核对都是只读，回单接口另有显式留待办选项。
export type OpeningKind = 'customer' | 'supplier' | 'uom' | 'item' | 'warehouse' | 'item_price'
  | 'stock' | 'sales_invoices' | 'purchase_invoices' | 'balance'
export type FinanceReview = 'opening/zero' | `opening/${OpeningKind}` | 'einvoice/attach' | 'funds/statement' | 'expense'
export type TaxDirection = 'issued' | 'received'
export const getOpeningProgress = () => api.get('/api/message-platform/opening/progress')
export const downloadOpeningTemplateCsv = (kind: OpeningKind) =>
  api.get<Blob>(`/api/message-platform/opening/${kind}/template`, { responseType: 'blob' })
export const getTaxMatch = (direction: TaxDirection) => api.get('/api/message-platform/einvoice/match', { params: { direction } })
export const parseInvoices = (form: FormData) =>
  api.post('/api/message-platform/einvoice/preview', form, { timeout: SUBMISSION_TIMEOUT_MS })
export const checkReceipt = (claim: { bank_account: string; currency: string; reference: string; direction: 'in' | 'out'; amount: string }, todo = false) => {
  const result = api.post('/api/message-platform/funds/receipt-claim', { ...claim, record_todo: todo })
  return todo ? result.then(invalidatedAfterWrite, recheckAfterFailedWrite) : result
}
export function reviewFinance(action: FinanceReview, data: FormData | Record<string, unknown>, hash?: string) {
  if (hash && data instanceof FormData) data.set('expected_preview_hash', hash)
  const payload = hash && !(data instanceof FormData) ? { ...data, expected_preview_hash: hash } : data
  const response = api.post(`/api/message-platform/${action}/${hash ? 'apply' : 'preview'}`, payload, { timeout: SUBMISSION_TIMEOUT_MS })
  return hash ? response.then(invalidatedAfterWrite, recheckAfterFailedWrite) : response
}
export function runMailAgent(data?: { limit?: number }) {
  const path = MESSAGE_SOURCE_CONFIG.runMailPath
  if (!path) throw new Error('没有配置邮件读单入口')
  return api.post(path, data || { limit: 20 }, { timeout: WORKBENCH_REVIEW_TIMEOUT_MS }).then(invalidatedAfterWrite, recheckAfterFailedWrite)
}
// One SSE body reader for authenticated fetch streams (EventSource cannot
// carry the Authorization header).  `onChunk` sees every read, heartbeats included.
async function readServerSentEvents(
  body: ReadableStream<Uint8Array>,
  onEvent: (event: { event: string; data: any }) => void,
  onChunk?: () => void,
) {
  const reader = body.getReader()
  const decoder = new TextDecoder()
  let buffer = ''
  while (true) {
    const { done, value } = await reader.read()
    if (done) break
    onChunk?.()
    buffer += decoder.decode(value, { stream: true })
    buffer = buffer.replace(/\r\n/g, '\n')
    let boundary = buffer.indexOf('\n\n')
    while (boundary >= 0) {
      const block = buffer.slice(0, boundary)
      buffer = buffer.slice(boundary + 2)
      boundary = buffer.indexOf('\n\n')
      const trimmed = block.trim()
      if (!trimmed || trimmed.startsWith(':')) continue
      let eventName = 'message'
      const dataLines: string[] = []
      for (const line of trimmed.split('\n')) {
        if (line.startsWith('event:')) {
          eventName = line.slice(6).trim()
        } else if (line.startsWith('data:')) {
          dataLines.push(line.slice(5).trim())
        }
      }
      if (!dataLines.length) continue
      let payload: any = null
      try {
        payload = JSON.parse(dataLines.join('\n'))
      } catch {
        payload = { raw: dataLines.join('\n') }
      }
      onEvent({ event: eventName, data: payload })
    }
  }
}

// 本账号看得见的视图（服务端已按权限过滤），这里只声明页面用到的字段。
export type SupervisorViewSummary = { view_id: string; hints?: { example_questions?: string[] } }
export const getSupervisorViews = async () => {
  const payload = await supervisorRequest<{
    catalog_version: string
    director_dock_enabled?: boolean
    director_voice_enabled?: boolean
    profile_pack_loaded?: boolean
    column_dictionary?: ColumnDictionary | null
    views?: SupervisorViewSummary[]
  }>('/api/supervisor/views')
  const dict = payload?.column_dictionary
  if (
    dict
    && typeof dict === 'object'
    && dict.fields
    && typeof dict.fields === 'object'
    && Array.isArray(dict.internal_id_patterns)
  ) {
    runtimeColumnDictionary.value = dict
  }
  return payload
}
export const getSupervisorAlerts = () =>
  supervisorRequest('/api/supervisor/alerts')

// 智能助手页：在岗助手档案、主备模型、模型渠道和按天用量（后端自己的数，不是 ERPNext 单据）。
export type AgentModelOption = {
  model_id: string
  label: string
  channel_id: string
  channel_label: string
  region: string
  tags: string[]
  vision: boolean
  tools: boolean
  selectable?: boolean
  channel_status?: string
  channel_status_zh?: string
  efforts?: AgentEffort[]
  effort_options?: Array<{ key: AgentEffort; label: string }>
}
// 思考等级：按各模型实际支持的档位动态下发（不思考 none、快 low、标准 medium、深 high、最深 xhigh/max）。
export type AgentEffort = 'none' | 'low' | 'medium' | 'high' | 'xhigh' | 'max'
export type AgentRouteView = {
  digest: string
  primary: AgentModelOption | null
  fallback: AgentModelOption | null
  customized: boolean
  updated_at: string | null
  updated_by: string | null
  default_primary_model: string
  default_fallback_model: string | null
  switchable: boolean
  options: AgentModelOption[]
  requirement_zh: string
  reasoning_effort?: AgentEffort | null
  default_reasoning_effort?: AgentEffort | null
  effort_switchable?: boolean
}
export type AgentUsageTotal = {
  runs: number
  requests: number
  failed: number
  fallback: number
  input_tokens: number
  output_tokens: number
  elapsed_ms: number
  avg_ms: number | null
  last_at: string | null
}
// 逐次运行历史的一笔：ref 是这次属于哪个会话、批次或任务；cost_usd 为 null 是订阅或不知道单价（显示“未知”）。
export type AgentRunRow = {
  at: string
  ref: string
  ok: boolean
  fallback: boolean
  elapsed_ms: number
  input_tokens: number
  output_tokens: number
  model_label: string
  cost_usd: number | null
}
export type AgentUsageRow = Omit<AgentUsageTotal, 'last_at'> & {
  day: string
  agent_id: string
  agent_name: string
  model_id: string
  model_label: string
  channel_label: string
  last_at: string | null
}
export type AgentChannel = {
  channel_id: string
  label: string
  vendor: string
  region: string
  route_zh: string
  configured: boolean
  status: string
  status_zh: string
  latency_ms: number | null
  detail_zh: string
  listed_model_count: number
  capabilities: string[]
  models: AgentModelOption[]
}
// 这位助手现在在干什么：取自运行时正在跑的那一件，没在干就是 busy=false。
export type AgentActivity = {
  busy: boolean
  text: string
  step: number | null
  steps: string[]
  started_at: string | null
}
export type AgentTier = 'foreground_team' | 'background_pipeline'
export type AgentSummary = {
  tier?: AgentTier
  kind: string
  agent_id: string
  name: string
  duty: string
  trigger: string
  room?: string
  figure?: string
  role_in_team?: string
  activity?: AgentActivity | null
  route: AgentRouteView
  tool_count: number | null
  memory_count: number | null
  usage: { today: AgentUsageTotal; week: AgentUsageTotal }
  // 已装 / 已授权 / 已收到 / 能办结；null＝读不到，不当“没有”。
  readiness?: { installed: boolean | null; authorized: boolean | null; received: boolean | null; completable: boolean | null }
}
export type AgentTeamOverview = {
  agents: AgentSummary[]
  channels: { checked_at: string; channels: AgentChannel[] }
  usage: { today: string; days: number; started_on: string; rows: AgentUsageRow[]; today_total: AgentUsageTotal; period_total: AgentUsageTotal }
  summary: {
    agent_count: number
    today_runs: number
    today_requests: number
    today_tokens: number
    fallback_ready: number
    today_fallback: number
    channels_connected: number
    channels_total: number
  }
  can_edit_hint_zh: string
}
export type AgentMemoryItem = {
  event_id: string
  at: string | null
  record_type: string
  truth_zh: string
  changes: Array<{ field: string; value: string; before: string | null }>
  more: number
}
export type AgentProfile = {
  agent_id: string
  tier?: AgentTier
  kind?: string
  role_in_team?: string
  name: string
  duty: string
  trigger: string
  route: AgentRouteView
  prompts: Array<{ title: string; text: string }>
  tools: Array<{ name: string; label: string; access: string; boundary: string }>
  records: Array<{ record_type: string; label: string; effect_zh: string }>
  limits_zh: string
  memory: { kind: string; total: number | null; confirmed: number | null; items: AgentMemoryItem[]; note_zh: string }
  usage: { today: AgentUsageTotal; week: AgentUsageTotal; recent?: AgentRunRow[] }
  usage_rows: AgentUsageRow[]
}
const AGENT_TEAM_TIMEOUT_MS = 45000
export const getAgentTeam = () =>
  supervisorRequest<AgentTeamOverview>('/api/supervisor/agent-team', undefined, AGENT_TEAM_TIMEOUT_MS)
export const getAgentProfile = (agentId: string) =>
  supervisorRequest<AgentProfile>(`/api/supervisor/agent-team/agents/${encodeURIComponent(agentId)}`, undefined, AGENT_TEAM_TIMEOUT_MS)
export const getAgentActivity = () =>
  supervisorRequest<{ at: string; agents: Record<string, AgentActivity> }>('/api/supervisor/agent-team/activity')
export const saveAgentRoute = (agentId: string, data: { expected_digest: string; primary_model: string; fallback_model: string | null; reasoning_effort?: AgentEffort | null }) =>
  supervisorRequest<{ agent_id: string; route: AgentRouteView }>(
    `/api/supervisor/agent-team/agents/${encodeURIComponent(agentId)}/route`, { method: 'POST', body: JSON.stringify(data) })
export const resetAgentRoute = (agentId: string, expected_digest: string) =>
  supervisorRequest<{ agent_id: string; route: AgentRouteView }>(
    `/api/supervisor/agent-team/agents/${encodeURIComponent(agentId)}/route/reset`, { method: 'POST', body: JSON.stringify({ expected_digest }) })
export const probeAgentChannels = () =>
  supervisorRequest<AgentTeamOverview['channels']>('/api/supervisor/agent-team/channels/probe', { method: 'POST' }, AGENT_TEAM_TIMEOUT_MS)
// 读单员、值班台各一行的进度（运行时心跳，不是 ERPNext 单据；打开总管室时读一次）。
export type TeamJob = {
  job: 'reader' | 'duty_desk'
  label: string
  last_success_at: string | null
  observed_at: string | null
  stale: boolean | null
  open_count: number | null
  active_item: { task_id: string } | null
  blocked_reason: string | null
  usage_today: number | null
  limit: number | null
  as_of: string
  control_state?: 'running' | 'paused'
}
export type TeamBoard = { as_of: string; jobs: TeamJob[]; hidden?: boolean; company_requests_today?: number | null; unreadable?: string[] }
export const getAgentTeamBoard = () =>
  supervisorRequest<TeamBoard>('/api/supervisor/agent-team/board')
export type RoleTemplate = { template: string; name: string; duty: string; tools: Array<{ name: string; label: string }>; schedules: string[] }
export const getAgentTeamTemplates = () =>
  supervisorRequest<{ templates: RoleTemplate[] }>('/api/supervisor/agent-team/templates')
export type CompanySettingsRole = { template: string; label: string; instructions?: string; knowledge_refs?: string[]; allowed_actions?: string[]; schedule_ref?: string | null }
export type CompanySettingsConfig = Record<string, unknown> & { company?: string; roles?: CompanySettingsRole[] }
export type CompanySettingsSummary = {
  company: string | null
  industry: string | null
  enabled_features: string[]
  roles: Array<{ label: string; template: string; tools: number; schedule_ref: string | null }>
  channel_bindings: number
  defaults: Record<string, unknown>
}
export const getCompanySettings = () =>
  supervisorRequest<{ digest: string; exists: boolean; summary: CompanySettingsSummary; config?: CompanySettingsConfig }>('/api/supervisor/company-settings')
export type CompanySettingsPreview = {
  diff: Array<{ field: string; before: unknown; after: unknown }>
  config: CompanySettingsConfig
  base_digest: string
  new_digest: string
  preview_hash: string
}
export const previewCompanySettings = (data: { config: CompanySettingsConfig; expected_digest: string }) =>
  supervisorRequest<CompanySettingsPreview>('/api/supervisor/company-settings/preview', { method: 'POST', body: JSON.stringify(data) })
export const adoptCompanySettings = (data: { config: CompanySettingsConfig; expected_digest: string; preview_hash: string; reason: string }) =>
  supervisorRequest<{ status: 'adopted' | 'adopted_unclosed'; digest: string; summary: CompanySettingsSummary; message?: string }>(
    '/api/supervisor/company-settings/adopt', { method: 'POST', body: JSON.stringify(data) }, AGENT_TEAM_TIMEOUT_MS)
export type TrialRunResult = {
  status: string
  mode?: string
  estimate?: { requests: number; used_today: number | null; limit: number | null }
  results?: Array<{ message: number; group?: string; same: boolean; changes: Array<{ kind: string; object?: unknown[]; items?: string[] }> }>
  skipped?: Array<{ message: number; reason: string }>
  messages?: number[]
  confirm_token?: string
}
export const trialRunCompanySettings = (data: { message_ids: number[]; instructions?: string; confirm_token?: string; sample?: number }) =>
  supervisorRequest<TrialRunResult>('/api/supervisor/company-settings/trial-run', { method: 'POST', body: JSON.stringify(data) }, AGENT_TEAM_TIMEOUT_MS)
export const getSupervisorWechat = () =>
  supervisorRequest('/api/supervisor/wechat')
export const getSupervisorWechatEvents = (params?: {
  before_id?: number | null
  limit?: number
  event_type?: string | null
  recipient_name?: string | null
  severity?: string | null
  date?: string | null
}) => {
  const search = new URLSearchParams()
  if (params?.before_id) search.set('before_id', String(params.before_id))
  if (params?.limit) search.set('limit', String(params.limit))
  if (params?.event_type) search.set('event_type', params.event_type)
  if (params?.recipient_name) search.set('recipient_name', params.recipient_name)
  if (params?.severity) search.set('severity', params.severity)
  if (params?.date) search.set('date', params.date)
  const suffix = search.toString()
  return supervisorRequest(`/api/supervisor/wechat/events${suffix ? `?${suffix}` : ''}`)
}

export function getMessageImageUrl(messageId: number, cacheBust?: string, options?: { original?: boolean }): string {
  const base = apiBase
  const params = new URLSearchParams()
  if (cacheBust) params.set('v', cacheBust)
  if (options?.original) params.set('original', 'true')
  const query = params.toString()
  return `${base}/api/wechat/messages/${messageId}/image${query ? `?${query}` : ''}`
}

export function getMailAttachmentUrl(attachmentId: number): string {
  const base = apiBase
  return `${base}/api/mail-workbench/attachments/${attachmentId}/content?media_policy=2`
}

export default api

// —— 员工手动录入（事项 #220，后端 backend/modules/entry/router.py）：员工存草稿，有入账权的人预览后入账。 ——
export type EntrySceneKey = 'sales_order' | 'purchase_order' | 'delivery' | 'purchase_receipt'
export interface EntryScene { key: EntrySceneKey; label: string; doctype: string; party: 'customer' | 'supplier'; can_create: boolean; can_submit: boolean }
export interface EntryBoot {
  user: string; account_name?: string; role?: string; company: string; scenes: EntryScene[]
  supervisors: { user: string; name: string }[]; strip_taxes: boolean; request_id: string
}
export interface EntryDraft { doctype: string; name: string; modified: string; docstatus: number; owner?: string; grand_total?: number; currency?: string; lines?: number }
export interface EntryMovement { record_type: 'delivery' | 'purchase_receipt'; original: string; voucher: string; lines: { line: string; qty: string; warehouse?: string; batch_no?: string }[] }
const ENTRY_TIMEOUT_MS = 60000
const entryPost = <T>(path: string, data: unknown = {}) =>
  api.post<T>(`/api/entry/${path}`, data, { timeout: ENTRY_TIMEOUT_MS }).then(response => response.data)
const entryWrite = <T>(path: string, data: unknown = {}) =>
  api.post<T>(`/api/entry/${path}`, data, { timeout: ENTRY_TIMEOUT_MS })
    .then(invalidatedAfterWrite, recheckAfterFailedWrite).then(response => response.data)
export const getEntryBoot = () => api.get<EntryBoot>('/api/entry/boot', { timeout: ENTRY_TIMEOUT_MS }).then(response => response.data)
export const getEntryItemDetails = (data: { doctype: string; item_code: string; party?: string; qty?: number; uom?: string; warehouse?: string; price_list?: string; currency?: string }) =>
  entryPost<Record<string, any>>('item-details', data)
export const saveEntryOrderDraft = (data: { doctype: string; doc: Record<string, unknown>; request_id?: string; name?: string; expected_modified?: string }) =>
  entryWrite<EntryDraft>('order/draft', data)
export const assignEntryDraft = (data: { doctype: string; name: string; assign_to: string }) => entryWrite('assign', data)
export const discardEntryDraft = (data: { doctype: string; name: string }) => entryWrite('discard', data)
export const previewEntryOrder = (data: { doctype: string; name: string }) => entryPost<Record<string, any>>('order/preview', data)
export const applyEntryOrder = (data: { doctype: string; name: string; expected_preview_hash: string; acknowledge_warnings?: boolean }) =>
  entryWrite<Record<string, any>>('order/apply', data)
export const previewEntryFulfillment = (movement: EntryMovement) => entryPost<Record<string, any>>('fulfillment/preview', { movement })
export const saveEntryFulfillmentDraft = (movement: EntryMovement, expected_preview_hash: string) =>
  entryWrite<Record<string, any>>('fulfillment/draft', { movement, expected_preview_hash })
export const reviewEntryFulfillment = (data: { record_type: string; name: string }) => entryPost<Record<string, any>>('fulfillment/review', data)
export const applyEntryFulfillment = (data: { record_type: string; name: string; expected_preview_hash: string }) =>
  entryWrite<Record<string, any>>('fulfillment/apply', data)
// —— 手机扫码办事（第四期 4.1，后端 backend/modules/entry/router.py 的 /api/entry/scan/*） ——
export type ScanSceneKey = 'transfer' | 'job_card' | 'quality'
export interface ScanScene { key: ScanSceneKey; label: string; doctype: string; can_create: boolean; can_submit: boolean }
export interface ScanBoot {
  user: string; company: string; scenes: ScanScene[]; direct_submit: boolean
  employee: { name: string; employee_name?: string } | null; supervisors: { user: string; name: string }[]; request_id: string
}
export interface ScanStockRow { warehouse: string; qty: number; batch_no?: string }
export interface ScanLookup {
  kind: 'item' | 'batch' | 'serial' | 'warehouse' | 'document'; code: string
  item_code?: string; item_name?: string; uom?: string; batch_no?: string; serial_no?: string; has_batch_no?: boolean
  stock?: ScanStockRow[]; warehouse?: string; doctype?: string; name?: string; operation?: string; work_order?: string
  production_item?: string; status?: string; job_cards?: { name: string; operation: string; for_quantity: number; total_completed_qty: number; status: string }[]
}
export interface ScanResult { status: 'recorded' | 'draft' | 'logged' | 'needs_review'; doctype: string; name: string; docstatus: number; reason?: string; assigned_to?: string }
export type ScanWrite = { request_id: string; expected_preview_hash?: string; submit?: boolean; assign_to?: string }
export const getScanBoot = () => api.get<ScanBoot>('/api/entry/scan/boot', { timeout: ENTRY_TIMEOUT_MS }).then(response => response.data)
export const scanLookup = (code: string) => entryPost<ScanLookup>('scan/lookup', { code })
export const scanPreview = (action: 'transfer' | 'job-card' | 'quality', data: Record<string, unknown>) =>
  entryPost<Record<string, any>>(`scan/${action}/preview`, { request_id: '', ...data })
export const scanApply = (action: 'transfer' | 'job-card' | 'quality', data: Record<string, unknown> & ScanWrite) =>
  entryWrite<ScanResult>(`scan/${action}/apply`, data)
/** 后端回的原因（409 带 detail.message 和当时的预览 current）。 */
export function entryError(error: any): { message: string; current?: Record<string, any> } {
  const detail = error?.response?.data?.detail
  if (detail && typeof detail === 'object') return { message: String(detail.message || '没办成'), current: detail.current }
  if (typeof detail === 'string') return { message: detail }
  if (error?.code === 'ECONNABORTED') return { message: '网络超时，结果待核，请稍后在列表里核对' }
  return { message: error?.message || '没办成' }
}
