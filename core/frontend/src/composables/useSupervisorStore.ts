// 全站唯一的总管（事项 #97 第 2 步，所有者 12-10 拍板）：电脑右侧边栏和手机“问”页共用这一份状态。
// - 对话：登录后读服务端按账号存的那一条对话（电脑、手机是同一条），流式问答走官方 AG-UI 客户端（api/bots.ts）。
// - 思考和查账进度按回复保存在内存里，浏览器只记显示偏好。
// - 改账确认卡：后端发来的卡片直接用现有 DirectorConfirmCard 和它的提交逻辑（directorSession.directorCards），不另写一套。
import { computed, nextTick, ref, watch } from 'vue'
import type { AgentSubscriber, HttpAgent } from '@ag-ui/client'
import { applyBusinessEdit, applyWorkItemAction } from '@/api'
import { createSupervisorAgent, getBotCatalog, getBotRuns, getBotSession, resetBotSession, type BotRun } from '@/api/bots'
import { setPwaUpdateHold } from '@/pwaUpdate'
import { erpnextBoot } from '@/erpnext/session'
import { directorCards, newDockId, validateConfirmCard, type ConfirmCard, type DockMessage } from '@/directorSession'
import { translateErpWords } from '@/erpnext/write/nativeDocOps'
import { sayStatus } from '@/erpnext/documents'
import { authEpoch, getCurrentAccountName, hasPermission } from '@/stores/auth'

export type TraceStep = { id: string; label: string; done: boolean }
// 只读结果卡（总管提速第一期批 C）：卡上的数都由服务端照本轮查账结果原样给出，前端只排版，不算数。
export type ResultCardSource = { view_id?: string; source_id?: string; filters_text: string[]; read_at: string }
export type ResultCardColumn = { label: string; role: 'title' | 'sub' | 'amount' | 'qty' | 'text'; align: 'left' | 'right'; money: boolean }
export type ResultTableCard = {
  kind: 'result_table'; card_id: string; title: string; columns: ResultCardColumn[]
  rows: (string | null)[][]; row_docs?: ({ doctype: string; name: string } | null)[]
  shown_rows: number; total_rows: number | null; truncated: boolean
  open_view?: { view_id: string; path: string; query?: Record<string, string>; label: string }
  source: ResultCardSource; notice?: string
}
export type ResultMetricCard = {
  kind: 'result_metric'; card_id: string; title?: string
  items: { label: string; value_text: string; unit?: string; money: boolean; state: 'value' | 'zero' | 'unknown' | 'forbidden' | 'error' }[]
  source: ResultCardSource; notice?: string
}
// 第二期：刷新、换设备后从服务端读回的历史卡片。卡太大时服务端只存了摘要；没点过的确认卡只留不可提交的存根。
export type ResultCardDigest = {
  kind: 'card_digest'; card_id: string; title: string; headline_text: string
  open_view?: ResultTableCard['open_view']; source: ResultCardSource
}
export type ConfirmStub = { kind: 'confirm_stub'; title: string; created_at: string }
export type SupervisorUiAction =
  | { kind: 'navigate'; view_id: string; path: string; query?: Record<string, string>; label: string }
  | { kind: 'show_evidence'; doctype: string; name: string; title?: string; file_count?: number }
  | { kind: 'open_doc'; doctype: string; name: string; label?: string }
  | ResultTableCard
  | ResultMetricCard
  | ResultCardDigest
  | ConfirmStub
// 告诉后端这个网页会画结果卡；没声明的通道（企业微信、后台、对外工具口）后端不给出卡工具，照旧出完整文字。
const CLIENT_CAPS = ['result_cards.v1']
export type SupervisorMessage = DockMessage & {
  key: string
  trace?: TraceStep[]
  reasoning?: string
  thinkingMs?: number
  uiActions?: SupervisorUiAction[]
  streaming?: boolean
  cancelled?: boolean
  error?: string
}
const TOOL_LABELS: Record<string, string> = {
  erp_search_doctypes: '查单据目录',
  erp_get_doctype_schema: '读单据结构',
  erp_list_documents: '查单据列表',
  erp_get_document: '核对单据明细',
  erp_count_documents: '统计单据数量',
  erp_search_reports: '查报表目录',
  erp_get_report_meta: '读报表结构',
  erp_call_method: '查询业务汇总',
  erp_readonly_sql: '受控直查底账核对',
  readonly_compute: '本地核算数字',
  trace_document_chain: '串查上下游单据',
  open_erp_view: '准备打开业务页面',
  read_view_data: '按页面取数',
  show_erp_attachments: '查原图附件',
  show_result_cards: '整理结果卡片',
  preview_business_edit_card: '预演改账确认卡',
  preview_work_item_action_card: '预演待办处理确认卡',
  preview_threshold_impact: '预演阈值历史影响',
  read_team_board: '看读单员和值班台状态',
  get_skill_instructions: '查阅业务手册',
  get_skill_reference: '查阅参考资料',
  get_skill_script: '查看核算方法',
  search_past_sessions: '查找历史对话',
  read_past_session: '回看历史对话',
}

function toolLabel(name: string, report = false) {
  return name === 'erp_call_method' && report ? '查报表'
    : Object.prototype.hasOwnProperty.call(TOOL_LABELS, name) ? TOOL_LABELS[name]! : '核对资料'
}

async function labelToolArgs(step: TraceStep, name: string, args: { doctype?: string; report_name?: string }) {
  const label = toolLabel(name, !!args?.report_name)
  step.label = label
  const raw = args?.report_name || args?.doctype
  if (typeof raw !== 'string' || raw.length > 48) return
  let subject = sayStatus(raw)
  if (subject === raw && /^[A-Za-z][A-Za-z -]+$/.test(raw)) {
    subject = (await translateErpWords([raw]))[raw] || ''
  }
  if (/^[一-鿿][一-鿿（）· ]{0,23}$/.test(subject)) step.label = `${label}：${subject}`
}

const DISPLAY_KEY = 'bizhub.supervisor.reasoning-display.v1'
const displayOptions = [
  { key: 'minimal', label: '极简' },
  { key: 'summary', label: '摘要' },
  { key: 'full', label: '完整' },
]
const savedDisplay = readLocal(DISPLAY_KEY)
const preferredDisplay = ref(savedDisplay === 'full' || savedDisplay === 'minimal' ? savedDisplay : 'summary')
const chineseReasoning = ref<boolean | null>(null)
// 未声明时沿用摘要档的查账进度，不覆盖用户给中文模型选的档位。
const displayMode = computed(() => chineseReasoning.value ? preferredDisplay.value : 'summary')
function setDisplayMode(mode: string) {
  if (!displayOptions.some(({ key }) => key === mode)) return
  preferredDisplay.value = mode
  writeLocal(DISPLAY_KEY, mode)
}

// ---- 老板、管理员本人换模型（12-13 拍板，owner-decisions 第十一节） ----
// 目录里带了可选单才出控件（后端只给老板、管理员本人发）。页面只传选项编号和这个模型合法的思考档，从下一问生效；
// 这条对话记住所选，点“新会话”回到设备间默认。
export type ModelEffort = { key: string; label: string }
export type ModelOption = { option_id: string; label: string; channel_label: string; efforts: ModelEffort[]; default_effort: string }
export type ModelSwitch = { default: { option_id: string; label: string; effort: string; effort_label: string }; options: ModelOption[] }
export type ModelChoice = { option_id: string; effort: string }
const MODEL_CHOICE_KEY = 'bizhub.supervisor.model-choice.v1'
const modelSwitch = ref<ModelSwitch | null>(null)
const modelChoice = ref<ModelChoice | null>(null)
function parseModelSwitch(raw: unknown): ModelSwitch | null {
  const value = raw as ModelSwitch | null
  if (!value || !Array.isArray(value.options) || !value.default || typeof value.default.option_id !== 'string') return null
  const options = value.options.filter((item) => item && typeof item.option_id === 'string' && typeof item.label === 'string'
    && Array.isArray(item.efforts)).map((item) => ({
    option_id: item.option_id, label: item.label, channel_label: String(item.channel_label || ''),
    efforts: item.efforts.filter((effort) => effort && typeof effort.key === 'string')
      .map((effort) => ({ key: effort.key, label: String(effort.label || effort.key) })),
    default_effort: String(item.default_effort || ''),
  }))
  return options.length ? { default: { ...value.default, effort: String(value.default.effort || '') }, options } : null
}
function modelChoiceKey() {
  return MODEL_CHOICE_KEY + ':' + JSON.stringify([erpnextBoot.value?.user, erpnextBoot.value?.default_company])
}
function legalChoice(choice: ModelChoice | null): ModelChoice | null {
  const switcher = modelSwitch.value
  const option = choice && switcher?.options.find((item) => item.option_id === choice.option_id)
  if (!choice || !option) return null
  if (option.efforts.length ? !option.efforts.some((effort) => effort.key === choice.effort) : choice.effort) return null
  // 选回来和设备间默认一模一样，就当没换：这一问照默认路走。
  if (choice.option_id === switcher!.default.option_id && choice.effort === switcher!.default.effort) return null
  return choice
}
function saveModelChoice(choice: ModelChoice | null) {
  modelChoice.value = choice
  if (choice) writeLocal(modelChoiceKey(), JSON.stringify(choice))
  else removeLocal(modelChoiceKey())
}
function restoreModelChoice() {
  try {
    const saved = JSON.parse(readLocal(modelChoiceKey()) || 'null') as ModelChoice | null
    const choice = legalChoice(saved && typeof saved.option_id === 'string' ? { option_id: saved.option_id, effort: String(saved.effort || '') } : null)
    if (!choice && saved) removeLocal(modelChoiceKey())
    modelChoice.value = choice
  } catch {
    modelChoice.value = null
  }
}
function setModelChoice(optionId: string, effort: string) {
  if (!modelSwitch.value) return
  saveModelChoice(legalChoice({ option_id: optionId, effort }))
}
// 控件上显示的“现在用的”：换过的显示所选，没换显示设备间默认。
const activeModel = computed(() => {
  const switcher = modelSwitch.value
  if (!switcher) return null
  const choice = modelChoice.value
  const option = switcher.options.find((item) => item.option_id === (choice?.option_id ?? switcher.default.option_id))
  const effortKey = choice ? choice.effort : switcher.default.effort
  return {
    option_id: option?.option_id ?? switcher.default.option_id,
    label: option?.label || switcher.default.label,
    effort: effortKey,
    effort_label: option?.efforts.find((effort) => effort.key === effortKey)?.label || switcher.default.effort_label,
    is_default: !choice,
  }
})

const ACTIVE_RUN = new Set(['PENDING', 'RUNNING'])
const LEASE_RENEW_MS = 8 * 60 * 1000
const OPEN_KEY = 'bizhub.desktop.supervisor-open.v1'
const WIDTH_KEY = 'bizhub.desktop.supervisor-width.v1'
export const SUPERVISOR_WIDTH_DEFAULT = 392
export const SUPERVISOR_WIDTH_MIN = 340
export const SUPERVISOR_WIDTH_MAX = 520

function readLocal(key: string) {
  try { return window.localStorage.getItem(key) } catch { return null }
}
function writeLocal(key: string, value: string) {
  try { window.localStorage.setItem(key, value) } catch { /* 隐私模式：只在这次打开里记住 */ }
}
function removeLocal(key: string) {
  try { window.localStorage.removeItem(key) } catch { /* 隐私模式：内存里已清 */ }
}
// ---- 共享状态（整个页面只有这一份） ----
const messages = ref<SupervisorMessage[]>([])
const sessionState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const busy = ref(false)
const failedQuestion = ref<string | null>(null)
const tab = ref<'chat' | 'runs'>('chat')
const runs = ref<BotRun[]>([])
const runsState = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
type NavigateAction = Extract<SupervisorUiAction, { kind: 'navigate' }>
let uiActionNavigator: ((action: NavigateAction) => void) | null = null
function setUiActionNavigator(handler: ((action: NavigateAction) => void) | null) {
  uiActionNavigator = handler
}

function parseUiAction(raw: unknown): SupervisorUiAction | null {
  if (!raw || typeof raw !== 'object') return null
  const value = raw as Record<string, unknown>
  if (value.kind === 'navigate') {
    const path = String(value.path || '').trim()
    const viewId = String(value.view_id || '').trim()
    if (!path.startsWith('/') || path.includes('..') || path.includes('://') || !viewId) return null
    const rawQuery = value.query && typeof value.query === 'object' ? (value.query as Record<string, unknown>) : {}
    const query: Record<string, string> = {}
    for (const [k, v] of Object.entries(rawQuery)) {
      if (v != null && String(v).trim()) query[k] = String(v).trim()
    }
    return {
      kind: 'navigate',
      view_id: viewId,
      path,
      query,
      label: String(value.label || viewId).trim(),
    }
  }
  if (value.kind === 'show_evidence') {
    const doctype = String(value.doctype || '').trim()
    const name = String(value.name || '').trim()
    if (!doctype || !name) return null
    return {
      kind: 'show_evidence',
      doctype,
      name,
      title: String(value.title || name).trim(),
      file_count: typeof value.file_count === 'number' ? value.file_count : undefined,
    }
  }
  if (value.kind === 'result_table' || value.kind === 'result_metric') return parseResultCard(value)
  if (value.kind === 'card_digest') {
    const cardId = text(value.card_id)
    if (!cardId) return null
    const openView = value.open_view ? parseUiAction({ ...(value.open_view as object), kind: 'navigate' }) : null
    return {
      kind: 'card_digest', card_id: cardId, title: text(value.title) || '查询结果', headline_text: text(value.headline_text),
      open_view: openView && openView.kind === 'navigate' ? openView : undefined, source: parseCardSource(value.source),
    }
  }
  // 只认标题和时间，不含任何可提交内容；页面上只显示一行失效提示（所有者 12-13：旧确认卡不恢复成可点）。
  if (value.kind === 'confirm_stub') return { kind: 'confirm_stub', title: text(value.title) || '确认卡', created_at: text(value.created_at) }
  if (value.kind === 'open_doc') {
    const doctype = String(value.doctype || '').trim()
    const name = String(value.name || '').trim()
    if (!doctype || !name) return null
    return {
      kind: 'open_doc',
      doctype,
      name,
      label: String(value.label || name).trim(),
    }
  }
  return null
}

const text = (value: unknown) => (value == null ? '' : String(value).trim())

function parseCardSource(raw: unknown): ResultCardSource {
  const value = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : {}
  return {
    view_id: text(value.view_id) || undefined,
    source_id: text(value.source_id) || undefined,
    filters_text: Array.isArray(value.filters_text) ? value.filters_text.map(text).filter(Boolean).slice(0, 4) : [],
    read_at: text(value.read_at),
  }
}

function parseResultCard(value: Record<string, unknown>): ResultTableCard | ResultMetricCard | null {
  const cardId = text(value.card_id)
  if (!cardId) return null
  const notice = text(value.notice) || undefined
  if (value.kind === 'result_metric') {
    const items = (Array.isArray(value.items) ? value.items : []).flatMap((raw) => {
      if (!raw || typeof raw !== 'object') return []
      const item = raw as Record<string, unknown>
      const state = ['value', 'zero', 'unknown', 'forbidden', 'error'].includes(String(item.state)) ? item.state as ResultMetricCard['items'][number]['state'] : 'value'
      return text(item.label) ? [{ label: text(item.label), value_text: text(item.value_text) || '—', unit: text(item.unit) || undefined, money: item.money === true, state }] : []
    }).slice(0, 5)
    return items.length ? { kind: 'result_metric', card_id: cardId, title: text(value.title) || undefined, items, source: parseCardSource(value.source), notice } : null
  }
  const roles = ['title', 'sub', 'amount', 'qty', 'text']
  const columns = (Array.isArray(value.columns) ? value.columns : []).flatMap((raw) => {
    if (!raw || typeof raw !== 'object') return []
    const col = raw as Record<string, unknown>
    return text(col.label) ? [{
      label: text(col.label), role: (roles.includes(String(col.role)) ? col.role : 'text') as ResultCardColumn['role'],
      align: (col.align === 'right' ? 'right' : 'left') as ResultCardColumn['align'], money: col.money === true,
    }] : []
  }).slice(0, 5)
  const rows = (Array.isArray(value.rows) ? value.rows : []).filter(Array.isArray).slice(0, 8)
    .map((row) => columns.map((_, i) => ((row as unknown[])[i] == null ? null : String((row as unknown[])[i]))))
  if (!columns.length || !rows.length) return null
  const docs = Array.isArray(value.row_docs) ? value.row_docs.slice(0, rows.length).map((raw) => {
    const doc = raw && typeof raw === 'object' ? (raw as Record<string, unknown>) : null
    return doc && text(doc.doctype) && text(doc.name) ? { doctype: text(doc.doctype), name: text(doc.name) } : null
  }) : undefined
  const openView = value.open_view ? parseUiAction({ ...(value.open_view as object), kind: 'navigate' }) : null
  const total = typeof value.total_rows === 'number' ? value.total_rows : null
  return {
    kind: 'result_table', card_id: cardId, title: text(value.title) || '查询结果', columns, rows,
    row_docs: docs?.some(Boolean) ? docs : undefined,
    shown_rows: rows.length, total_rows: total, truncated: value.truncated === true,
    open_view: openView && openView.kind === 'navigate' ? openView : undefined,
    source: parseCardSource(value.source), notice,
  }
}

function uiActionKey(action: SupervisorUiAction) {
  if (action.kind === 'navigate') return `navigate:${action.view_id}:${action.path}:${JSON.stringify(action.query || {})}`
  // 结果卡靠 card_id 区分，不然同一轮第二张卡会被当成重复吞掉。
  if (action.kind === 'result_table' || action.kind === 'result_metric' || action.kind === 'card_digest') return `${action.kind}:${action.card_id}`
  if (action.kind === 'confirm_stub') return `confirm_stub:${action.title}:${action.created_at}`
  return `${action.kind}:${action.doctype}:${action.name}`
}

const storedOpen = readLocal(OPEN_KEY)
const sidebarOpen = ref(storedOpen === null ? typeof window !== 'undefined' && window.innerWidth >= 1280 : storedOpen === '1')
const storedWidth = Number(readLocal(WIDTH_KEY))
const sidebarWidth = ref(storedWidth >= SUPERVISOR_WIDTH_MIN && storedWidth <= SUPERVISOR_WIDTH_MAX ? storedWidth : SUPERVISOR_WIDTH_DEFAULT)
// 电脑壳层此刻能不能摆出右侧边栏（App.vue 按路由和窗口宽度写入）；⌘K 据此决定把问题交给边栏还是自己答。
const dockAvailable = ref(false)
// 每次要输入框拿焦点就加一，边栏和手机页各自盯着它。
const focusSignal = ref(0)

let agent: HttpAgent | null = null
let boundAccount: string | null = null
// 换账号就加一：还在路上的旧请求回来时一对，不一样就丢掉，上一位的对话不会露给这一位。
let accountGeneration = 0
const canAsk = computed(() => {
  void authEpoch.value
  return hasPermission('alerts.read')
})
const activeRunCount = computed(() => runs.value.filter((run) => ACTIVE_RUN.has(String(run.status || '').toUpperCase())).length)

// 卡片属于会话。插卡当下先上锁，切页、停流和后台同步都不得丢失未决动作。
const pendingCards = computed(() => messages.value.filter(({ confirm }) => confirm?.card.can_confirm
  && ['pending', 'submitting', 'reading', 'unverified', 'failed'].includes(confirm.state)))
// 服务端会话返回对话正文和跑完那一轮的只读卡片（确认卡只有不可提交的存根）。页面被系统回收时只留下本标签页、
// 本人有未决动作的标记，不保存对话、卡片、金额或签字数据，不能根据历史重建可提交按钮。
const interrupted = ref(false)
let pendingMarker = ''
function rememberHold(held: boolean) {
  if (!pendingMarker) return
  try {
    if (held) sessionStorage.setItem(pendingMarker, '1')
    else sessionStorage.removeItem(pendingMarker)
  } catch { /* 禁用标签页存储时仍有内存锁 */ }
}
function finishManualReview() {
  interrupted.value = false
}
const unresolved = computed(() => interrupted.value || pendingCards.value.length > 0)
watch(unresolved, held => { setPwaUpdateHold('supervisor-confirm', held); rememberHold(held) }, { flush: 'sync', immediate: true })

const cards = directorCards(
  () => messages.value as DockMessage[], () => busy.value, () => {}, () => {}, applyBusinessEdit, applyWorkItemAction,
)

// 换账号、退出：上一位的对话和在办一律清掉，不带进这次登录。
function ensureAccount() {
  const current = JSON.stringify([getCurrentAccountName(), erpnextBoot.value?.user, erpnextBoot.value?.default_company, authEpoch.value])
  if (current === boundAccount) return
  pendingMarker = ''
  interrupted.value = false
  boundAccount = current
  accountGeneration += 1
  agent?.abortRun()
  agent = null
  catalogRevision += 1
  chineseReasoning.value = null
  modelSwitch.value = null
  modelChoice.value = null
  refreshAfterReply = false
  messages.value = []
  const boot = erpnextBoot.value
  if (boot?.user && canAsk.value) {
    pendingMarker = 'bizhub.pending-review:' + JSON.stringify([boot.user, boot.default_company])
    try { interrupted.value = sessionStorage.getItem(pendingMarker) === '1' } catch { /* 仅保留内存锁 */ }
  }
  runs.value = []
  runsState.value = 'idle'
  sessionState.value = 'idle'
  busy.value = false
  failedQuestion.value = null
  tab.value = 'chat'
}

// 服务端历史：正文照旧；跑完的那一轮带着落库的只读卡片（第二期）。只认得的版本才挂卡，不认得就只留正文。
// 只解析挂上，不跳页、不重放任何动作（跳页只在实时流里发生）。
const CARDS_VERSION = 1
type ServerMessage = { role: string; content: string; id?: string | null; ui_actions?: unknown }
function toMessages(raw: ServerMessage[], cardsVersion?: unknown): SupervisorMessage[] {
  const withCards = cardsVersion === CARDS_VERSION
  return raw.flatMap((item) => {
    if (item.role !== 'user' && item.role !== 'assistant') return []
    const content = String(item.content || '')
    const actions = withCards && item.role === 'assistant' && Array.isArray(item.ui_actions)
      ? item.ui_actions.map(parseUiAction).filter((action): action is SupervisorUiAction => !!action) : []
    if (!content.trim() && !actions.length) return []
    const message: SupervisorMessage = { key: item.id ? `srv-${item.id}` : newDockId('msg'), role: item.role, content }
    if (actions.length) message.uiActions = actions
    return [message]
  })
}
// 跨设备比对：正文和卡片编号都算，另一台设备只多出卡片也换成服务端那一份。确认卡存根不算（本页的确认卡单独留在末尾）。
function messageSignature(list: SupervisorMessage[]) {
  return JSON.stringify(list.map((item) => [item.role, item.content,
    (item.uiActions || []).filter((action) => action.kind !== 'confirm_stub').map(uiActionKey)]))
}
// 本页还有没办完的确认卡时，服务端那份历史里对应的失效存根先不显示（从后往前去掉同样张数），免得一张卡既能点又说已失效。
function withPendingCards(fresh: SupervisorMessage[]) {
  let skip = pendingCards.value.length
  for (let i = fresh.length - 1; i >= 0 && skip > 0; i -= 1) {
    const actions = fresh[i]!.uiActions
    if (!actions?.length) continue
    const kept = [...actions]
    for (let j = kept.length - 1; j >= 0 && skip > 0; j -= 1) {
      if (kept[j]!.kind === 'confirm_stub') { kept.splice(j, 1); skip -= 1 }
    }
    fresh[i] = { ...fresh[i]!, uiActions: kept }
  }
  return [...fresh.filter((item) => item.content.trim() || item.uiActions?.length), ...pendingCards.value]
}
const cardsVersionOf = (session: unknown) => (session as { cards_v?: unknown } | null)?.cards_v

// 目录和对话独立刷新。只认最后一次请求，正在回答时以本轮实际用的模型为准。
let catalogRevision = 0
let refreshAfterReply = false
async function refreshModelCapabilities() {
  if (!canAsk.value) return
  if (busy.value) {
    refreshAfterReply = true
    return
  }
  const revision = ++catalogRevision
  try {
    const catalog = await getBotCatalog()
    if (revision !== catalogRevision) return
    chineseReasoning.value = catalog.chinese_reasoning === true
    modelSwitch.value = parseModelSwitch((catalog as { model_switch?: unknown }).model_switch)
    restoreModelChoice()
  } catch { /* 目录不可用时等回复流声明。 */ }
}

async function loadSession(force = false) {
  ensureAccount()
  if (!canAsk.value || sessionState.value === 'loading') return
  void refreshModelCapabilities()
  if (sessionState.value === 'ready' && !force) return
  sessionState.value = 'loading'
  const generation = accountGeneration
  try {
    const session = await getBotSession()
    if (generation !== accountGeneration) return
    if (!busy.value) messages.value = withPendingCards(toMessages(session.messages || [], cardsVersionOf(session)))
    sessionState.value = 'ready'
  } catch {
    if (generation !== accountGeneration) return
    sessionState.value = 'error'
  }
  void loadRuns(true)
}

// 回到这个窗口时看一眼服务端：另一台设备上接着聊过，就换成服务端那一条；还没提交的确认卡留在末尾。
async function syncFromServer() {
  if (sessionState.value !== 'ready' || busy.value || !canAsk.value) return
  void refreshModelCapabilities()
  try {
    const generation = accountGeneration
    const session = await getBotSession()
    if (busy.value || generation !== accountGeneration) return
    const fresh = toMessages(session.messages || [], cardsVersionOf(session))
    const local = messages.value.filter((item) => !item.confirm && (item.content || item.uiActions?.length))
    if (messageSignature(fresh) === messageSignature(local)) return
    messages.value = withPendingCards(fresh)
  } catch {
    // 读不到就先用手上这份，下次回来再看。
  }
}

async function loadRuns(quiet = false) {
  if (!canAsk.value) return
  if (!quiet) runsState.value = 'loading'
  try {
    const generation = accountGeneration
    const payload = await getBotRuns(20)
    if (generation !== accountGeneration) return
    runs.value = payload.runs || []
    runsState.value = 'ready'
  } catch {
    if (!quiet) runsState.value = 'error'
  }
}

function selectTab(next: 'chat' | 'runs') {
  tab.value = next
  if (next === 'runs') void loadRuns()
}

async function newConversation() {
  ensureAccount()
  if (unresolved.value) return
  if (busy.value) cancel()
  const generation = accountGeneration
  await resetBotSession()
  if (generation !== accountGeneration || unresolved.value) return
  messages.value = []
  saveModelChoice(null)
  failedQuestion.value = null
  tab.value = 'chat'
  focusSignal.value += 1
}

function failureText(error: any) {
  const status = Number(error?.status || error?.response?.status || 0)
  if (status === 401) return '登录已过期，请重新登录后再问。'
  if (status === 403) return '当前账号没有问总管的权限。'
  if (status === 503) return '总管暂时没接上，请稍后再试。'
  return '总管这次没答上，请稍后重试。'
}

// 一问：先放上这句和一条空回答，事件一到就往回答里填字、加进度、挂确认卡。
async function send(text: string) {
  const content = text.trim()
  if (!content || busy.value || !canAsk.value) return false
  ensureAccount()
  busy.value = true
  failedQuestion.value = null
  tab.value = 'chat'
  messages.value.push({ key: newDockId('msg'), role: 'user', content })
  messages.value.push({ key: newDockId('msg'), role: 'assistant', content: '', trace: [], streaming: true })
  const reply = messages.value[messages.value.length - 1]!
  const toolNames = new Map<string, string>()
  const toolArgs = new Map<string, string>()
  const generation = accountGeneration
  const current = () => generation === accountGeneration && !reply.cancelled
  let finished = false
  let hasCard = false
  let sentChoice = false
  let lastSegment = ''
  let thinkingSince: number | undefined
  let newSection = false
  const startThinking = () => { thinkingSince ??= performance.now() }
  const endThinking = () => {
    if (thinkingSince === undefined) return
    reply.thinkingMs = (reply.thinkingMs || 0) + performance.now() - thinkingSince
    thinkingSince = undefined
  }
  const step = (id: string) => reply.trace?.find((item) => item.id === id)
  const subscriber: AgentSubscriber = {
    onReasoningStartEvent: startThinking,
    onReasoningMessageStartEvent: () => {
      startThinking()
      newSection = !!reply.reasoning
    },
    onReasoningMessageContentEvent: ({ event }) => {
      if (!current() || !chineseReasoning.value || !event.delta) return
      startThinking()
      reply.reasoning = (reply.reasoning || '') + (newSection ? '\n\n' : '') + event.delta
      newSection = false
    },
    onReasoningMessageEndEvent: endThinking,
    onReasoningEndEvent: endThinking,
    onTextMessageContentEvent: ({ event }) => {
      if (!current()) return
      if (lastSegment && lastSegment !== event.messageId && reply.content && !reply.content.endsWith('\n')) reply.content += '\n\n'
      lastSegment = event.messageId
      reply.content += event.delta
    },
    onToolCallStartEvent: ({ event }) => {
      if (!current()) return
      toolNames.set(event.toolCallId, event.toolCallName)
      reply.trace?.push({ id: event.toolCallId, label: toolLabel(event.toolCallName), done: false })
    },
    onToolCallArgsEvent: ({ event }) => {
      const id = event.toolCallId
      const hit = step(id)
      if (!current() || !hit) return
      const raw = ((toolArgs.get(id) || '') + event.delta).slice(0, 512)
      toolArgs.set(id, raw)
      try {
        void labelToolArgs(hit, toolNames.get(id) || '', JSON.parse(raw))
      } catch { /* 参数尚未收全时只显示动作。 */ }
    },
    onToolCallResultEvent: ({ event }) => {
      const hit = step(event.toolCallId)
      if (hit) hit.done = true
    },
    onRunFinishedEvent: ({ outcome }) => { finished = outcome === 'success' },
    onCustomEvent: ({ event }) => {
      if (!current()) return
      if (event.name === 'bizhub_model_capabilities') {
        catalogRevision += 1
        chineseReasoning.value = event.value?.chinese_reasoning === true
        return
      }
      if (event.name === 'bizhub_ui_action') {
        const action = parseUiAction(event.value)
        if (!action) return
        const existing = reply.uiActions || (reply.uiActions = [])
        const key = uiActionKey(action)
        if (existing.some((item) => uiActionKey(item) === key)) return
        existing.push(action)
        if (action.kind === 'navigate') uiActionNavigator?.(action)
        return
      }
      if (event.name !== 'bizhub_confirm_card') return
      const value = event.value as { action_id?: string; card?: ConfirmCard } | null
      if (!value?.action_id || !validateConfirmCard(value.card).ok) return
      hasCard = true
      if (messages.value.some((item) => item.confirm?.action_id === value.action_id)) return
      messages.value.push({
        key: newDockId('card'), role: 'assistant', content: '',
        confirm: { action_id: value.action_id,
          card: { ...value.card!, can_confirm: Boolean(value.card!.can_confirm && erpnextBoot.value?.bizhub_page_write) },
          state: 'pending' },
      })
    },
    onRunErrorEvent: ({ event }) => {
      if (!current()) return
      reply.error = event.code === 'cancelled' ? '答复已中断，请重试。' : '总管这次没答上，请稍后重试。'
    },
  }

  try {
    const client = agent || await createSupervisorAgent()
    // 第一次要等客户端下载：这期间点了“停下”或换了账号，这一问就不再发出去（代码审查 P1）。
    if (reply.cancelled || generation !== accountGeneration) throw Object.assign(new Error('cancelled'), { name: 'AbortError' })
    agent = client
    agent.setMessages([{ id: newDockId('msg'), role: 'user', content }])
    // 在点发送这一刻取所选：答到一半再换只管下一问。
    const choice = legalChoice(modelChoice.value)
    sentChoice = Boolean(choice)
    const forwardedProps: Record<string, unknown> = { client_caps: CLIENT_CAPS }
    if (choice) forwardedProps.model_choice = { option_id: choice.option_id, reasoning_effort: choice.effort }
    await agent.runAgent({ runId: newDockId('run'), forwardedProps }, subscriber)
  } catch (error: any) {
    const status = Number(error?.status || error?.response?.status || 0)
    if (sentChoice && (status === 400 || status === 403)) {
      // 设备间刚改过、所选模型下架了（400），或这个账号已不是老板、管理员（403）：回到默认，这一问让人重发。
      saveModelChoice(null)
      void refreshModelCapabilities()
      if (current() && !reply.error) {
        reply.error = status === 403 ? '只有老板或管理员本人能换模型，已换回默认模型，请再问一次。'
          : '所选模型现在用不了，已换回默认模型，请再问一次。'
      }
    }
    if (current() && !reply.error) reply.error = failureText(error)
  } finally {
    endThinking()
    reply.streaming = false
    if (generation === accountGeneration) {
      if (!finished && !reply.error && !reply.cancelled) reply.error = '连接中断，答复可能不完整。'
      if (!reply.content.trim() && !hasCard && !reply.uiActions?.length && !reply.error && !reply.cancelled) {
        reply.error = '总管没有返回答复，请重试。'
      }
      if (reply.error) failedQuestion.value = content
      if (hasCard && !reply.content && !reply.uiActions?.length && !reply.trace?.length && !reply.reasoning && !reply.error) {
        const at = messages.value.indexOf(reply)
        if (at >= 0) messages.value.splice(at, 1)
      }
      busy.value = false
      if (refreshAfterReply) {
        refreshAfterReply = false
        void refreshModelCapabilities()
      }
      void loadRuns(true)
    }
  }
  return true
}

function cancel() {
  const reply = [...messages.value].reverse().find((item) => item.streaming)
  if (reply) reply.cancelled = true
  agent?.abortRun()
}

function retry() {
  const question = failedQuestion.value
  if (question && !busy.value) void send(question)
}

if (typeof window !== 'undefined') {
  window.addEventListener('bizhub:user-state-cleared', () => { rememberHold(false); pendingMarker = '' })
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible') void syncFromServer()
  })
  watch([authEpoch, () => erpnextBoot.value?.user, () => erpnextBoot.value?.default_company], ensureAccount, { flush: 'sync' })
}

// ---- 电脑右侧边栏的开合与宽度 ----
function setSidebarOpen(open: boolean) {
  sidebarOpen.value = open
  writeLocal(OPEN_KEY, open ? '1' : '0')
  if (open) focusSignal.value += 1
}
function setSidebarWidth(width: number, save = true) {
  sidebarWidth.value = Math.round(Math.min(SUPERVISOR_WIDTH_MAX, Math.max(SUPERVISOR_WIDTH_MIN, width)))
  if (save) writeLocal(WIDTH_KEY, String(sidebarWidth.value))
}

// ⌘K 里打了一句话、不是要跳页面：交给右边这唯一的总管来答。
function askFromLauncher(text: string) {
  setSidebarOpen(true)
  void loadSession()
  void send(text)
}

export function useSupervisorStore() {
  return {
    messages,
    chineseReasoning,
    displayMode,
    displayOptions,
    setDisplayMode,
    sessionState,
    busy,
    failedQuestion,
    tab,
    runs,
    runsState,
    activeRunCount,
    canAsk,
    sidebarOpen,
    sidebarWidth,
    dockAvailable,
    focusSignal,
    loadSession,
    refreshModelCapabilities,
    loadRuns,
    selectTab,
    newConversation,
    modelSwitch,
    modelChoice,
    activeModel,
    setModelChoice,
    send,
    cancel,
    retry,
    unresolved, interrupted, finishManualReview,
    confirmCard: cards.confirmCard,
    dismissCard: cards.dismissCard,
    setSidebarOpen,
    setSidebarWidth,
    askFromLauncher,
    setUiActionNavigator,
  }
}

// 只跟随贴近底部的读者。上滑查看前文时，后续增量不拉回底部。
export function useSupervisorScroll(host: () => HTMLElement | null) {
  const last = computed(() => messages.value[messages.value.length - 1])
  const scrollToEnd = () => void nextTick(() => {
    const el = host()
    if (el) el.scrollTop = el.scrollHeight
  })
  watch([() => messages.value.length, tab], scrollToEnd)
  watch(() => [last.value?.content, last.value?.reasoning, last.value?.trace?.length, last.value?.streaming, displayMode.value], () => {
    const el = host()
    if (el && el.scrollHeight - el.scrollTop - el.clientHeight < 48) scrollToEnd()
  })
  return scrollToEnd
}

export function traceRunningLine(message: SupervisorMessage) {
  const active = message.trace?.slice().reverse().find((item) => !item.done)
  if (active) return `正在${active.label}…`
  return message.trace?.length || message.content ? '正在整理答复…' : '正在思考…'
}

export function traceSummaryLine(message: SupervisorMessage) {
  const ms = message.thinkingMs || 0
  const time = chineseReasoning.value && message.reasoning ? (ms < 100 ? '已思考' : `已思考 ${(ms / 1000).toFixed(1)} 秒`) : ''
  const count = message.trace?.filter((item) => item.done).length || 0
  const checks = count ? `核查 ${count} 项资料` : ''
  return [time, checks].filter(Boolean).join(' · ') || '查账过程'
}
