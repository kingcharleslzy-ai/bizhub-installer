// 异常和关注工作台直读 ERPNext 原生待办（ToDo）。只认带统一编号（bizhub_todo_key = 分组:规则:对象）的待办；
// 一件事派给几个人就有几份，按编号并成一条。属于哪个模块、规则叫什么、算异常还是关注，都照企业配置包里的登记：
// attentionModules（模块的名字、顺序、各含哪些编号前缀）和 nativeAttention（各分组的规则名和“异常／关注”）。
import { OBJECT_PROFILE_LABELS, PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, effectScope, onScopeDispose, ref, type Ref } from 'vue'
import { call, useCall, useDoc, useList } from 'frappe-ui'
import { growthConfig } from './production'
import { erpnextBoot } from './session'
import { markedJson, useScopedRead, useViewSource, type ReportReply } from './documents'
import { mailClassificationLabels, mailCustomerOptions } from '@/composables/messages/mailFormat'
import { reviewCaseExplanation } from '@/components/wechat-workbench/reviewCaseExplanation'
import { applyWorkItemAction, getDashboardWorkQueue, liveResourceKey, previewWorkItemAction } from '@/api'
import { authEpoch, hasPermission } from '@/stores/auth'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'

export interface AttentionModule {
  key: string
  label: string
  /** 这个模块的待办编号前缀（bizhub_todo_key 冒号前那一段） */
  scopes: string[]
  /** 这个模块的事也在哪些模块里列出（关联库存的子模块，其异常和关注同时出现在库存的清单和角标里，数的时候只数一次） */
  presentedIn?: string[]
}

type RulePack = Record<string, { shortKeyRule?: string; rules?: Record<string, { label?: string; kind?: string }> }>

function pack() {
  return (erpnextBoot.value?.bizhub_profile_pack || {}) as {
    attentionModules?: AttentionModule[]
    nativeAttention?: RulePack
    /** 编号待办默认算哪一类（“范围:规则”→整个范围），后端关注登记生成，扩展包建待办时按它打标签 */
    todoKinds?: Record<string, string>
    inventory?: unknown
  } & Record<string, any>
}

/** 工作台的模块（名字和顺序照登记）；登记外的编号前缀归到“其他”，不藏起来。 */
export const attentionModules = computed<AttentionModule[]>(() => pack().attentionModules || [])
export const OTHER_MODULE = '__other__'

export function moduleOfScope(scope: string): string {
  return attentionModules.value.find((module) => module.scopes.includes(scope))?.key || OTHER_MODULE
}

/** 一条事在哪些模块的清单里出现：自己属的那个模块，加上登记了“也在某模块里显示”的宿主模块。工作台的模块筛选和导航角标都按这个数。 */
export function modulesOf(item: { module: string }): string[] {
  return [item.module, ...(attentionModules.value.find((module) => module.key === item.module)?.presentedIn || [])]
}

/** 规则叫什么：先找这个前缀自己的分组，再找同模块的其他分组。算异常、关注还是待审不在这里认，看待办自己的标签（kindOf）。 */
export function ruleOf(scope: string, code: string): { label: string } {
  const groups = pack().nativeAttention || {}
  const module = attentionModules.value.find((item) => item.scopes.includes(scope))
  // 再找不到就在全部分组里找同名规则（同一条规则可能登记在别的分组）。
  for (const group of [scope, ...(module?.scopes || []), ...Object.keys(groups)]) {
    const rule = groups[group]?.rules?.[code]
    if (rule?.label) return { label: rule.label }
  }
  return { label: '' }
}

const KINDS = ['异常', '关注', '待审'] as const
/** 这件事算哪一类：写待办的负责方（值班台 attention_policy）打在待办自带标签上的“异常／关注／待审”三选一，页面只读它；
 * 还没打标签的老待办按企业包的待办分类登记（todoKinds，“范围:规则”→整个范围→“异常”）算，和后端读待办、
 * 扩展包建待办打标签是同一认法——否则两边给同一条待办起的编号前缀（anomaly:／attention:）对不上，按钮会报找不到条目。 */
function kindOf(rows: TodoRow[], scope: string, code: string): (typeof KINDS)[number] {
  for (const row of rows) {
    const tags = String(row._user_tags || '').split(',').map((tag) => tag.trim())
    const found = KINDS.find((kind) => tags.includes(kind))
    if (found) return found
  }
  const kinds = pack().todoKinds || {}
  const fallback = kinds[`${scope}:${code}`] || kinds[scope]
  return KINDS.find((kind) => kind === fallback) || '异常'
}

export interface TodoRow {
  name: string
  bizhub_todo_key: string
  bizhub_source_key?: string | null
  owner?: string | null
  status: 'Open' | 'Closed' | 'Cancelled'
  description: string | null
  priority: string | null
  reference_type: string | null
  reference_name: string | null
  allocated_to: string | null
  date?: string | null
  creation: string
  modified: string
  bizhub_attention_since: string | null
  bizhub_watch_reason: string | null
  /** ERPNext 自带标签（逗号分隔），分类“异常／关注／待审”打在这里 */
  _user_tags: string | null
}

const TODO_FIELDS: (keyof TodoRow)[] = [
  'name', 'bizhub_todo_key', 'bizhub_source_key', 'owner', 'status', 'description', 'priority', 'reference_type', 'reference_name',
  'allocated_to', 'date', 'creation', 'modified', 'bizhub_attention_since', 'bizhub_watch_reason', '_user_tags',
]

/** 开着的带编号待办（每份一行）。 */
function attentionScope() {
  return [location.host, erpnextBoot.value?.user, authEpoch.value, erpnextBoot.value?.default_company]
}
// 手机只取有原单的待办。没有公司字段的孤立待办不能凭分派人推断公司。
const referenceScope = (required: boolean) => required ? {
  reference_type: ['is', 'set'], reference_name: ['is', 'set'],
} : {}
export function useOpenTodos(requireReference = false) {
  return useList<TodoRow>({
    doctype: 'ToDo',
    fields: TODO_FIELDS,
    filters: { status: 'Open', bizhub_todo_key: ['is', 'set'], ...referenceScope(requireReference) } as never,
    orderBy: 'modified desc',
    limit: 5000,
    immediate: false,
    cacheKey: ['desktop-attention-open', ...attentionScope(), requireReference],
  })
}

/** 挂在某一张单据上、还开着的带编号待办（生产轮次详情的“异常”一节用）。 */
export function useReferenceTodos(doctype: string, name: string) {
  return useList<TodoRow>({
    doctype: 'ToDo',
    fields: TODO_FIELDS,
    filters: { status: 'Open', reference_type: doctype, reference_name: name, bizhub_todo_key: ['is', 'set'] } as never,
    orderBy: 'modified desc',
    limit: 200,
    immediate: false,
    cacheKey: ['desktop-attention-reference', doctype, name],
  })
}

/** 已经关掉的（历史）：照老各模块异常页能翻全部历史——按模块（编号前缀）、规则、搜索词在 ERPNext 里筛，再按条数往前翻。
 * 模块的几个编号前缀、搜索的几个栏位都是“或”，用原生 get_list 的 or_filters；两样同时有时，搜索在服务器筛、模块在页面筛。 */
export function useHistoryTodos(options: { scopes: () => string[]; needle: () => string; rule: () => string; limit: Ref<number> }) {
  return useCall<TodoRow[], Record<string, string | number>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'GET',
    params: () => {
      const needle = options.needle().trim()
      const filters: unknown[][] = [['status', 'in', ['Closed', 'Cancelled']], ['bizhub_todo_key', 'is', 'set']]
      const rule = options.rule()
      const shortKeyScope = Object.entries(pack().nativeAttention || {}).find(([, group]) => group.shortKeyRule === rule)?.[0]
      if (rule) filters.push(['bizhub_todo_key', 'like', shortKeyScope ? `${shortKeyScope}:%` : `%:${rule}:%`])
      const orFilters = needle
        ? ['description', 'bizhub_todo_key', 'reference_name'].map((field) => [field, 'like', `%${needle}%`])
        : options.scopes().map((scope) => ['bizhub_todo_key', 'like', `${scope}:%`])
      return {
        doctype: 'ToDo',
        fields: JSON.stringify(TODO_FIELDS),
        filters: JSON.stringify(filters),
        or_filters: JSON.stringify(orFilters),
        order_by: 'modified desc',
        limit_page_length: options.limit.value,
      }
    },
    immediate: false,
  })
}

export interface AttentionItem {
  key: string
  scope: string
  code: string
  subject: string
  module: string
  label: string
  kind: '异常' | '关注' | '待审' | string
  watched: boolean
  dutyReady?: boolean
  /** 待审（等你确认的单据、值班台自己的事）：不算异常也不算关注，值班台在办，问你时进“要你处理的”。 */
  review: boolean
  watchReason: string
  reason: string
  fields: Record<string, string>
  since: string
  modified: string
  status: TodoRow['status']
  referenceType: string | null
  referenceName: string | null
  assignees: string[]
  rows: TodoRow[]
  eventKey?: string
  technical?: boolean
  actionKey?: string
  messageSource?: MessageSource
}

export function plainText(html: string | null | undefined): string {
  const text = new DOMParser().parseFromString(String(html || '').replace(/<br\s*\/?>/gi, '\n').replace(/<\/(p|div|li)>/gi, '\n'), 'text/html')
    .body.textContent || ''
  return text.split('\n').map((line) => line.trim()).filter(Boolean).join('\n')
}

// 机器时间（2026-11-25 06:33:51.000000）写成“月-日 时:分”，不是今年的带年份。
function shortStamp(_: string, year: string, month: string, day: string, hour: string, minute: string): string {
  const thisYear = String(new Date().getFullYear())
  return `${year === thisYear ? '' : `${year}-`}${month}-${day} ${hour}:${minute}`
}

const DUTY_EVENT_MARK = /data-bizhub-duty-event="([^"]*)"/
const DUTY_EVENT_LABELS = new Map<string, [label: string, reason: string]>([
  ['wechat_review', ['群消息待核对', '读单已提出登记建议，这条群消息还需要复核。']],
  ['mail_review', ['邮件待核对', '读单已提出登记建议，这封邮件还需要复核。']],
  ['wechat_technical_failure', ['群消息读单中断', '这条群消息的自动读单中断，正在核对原消息和处理情况。']],
  ['mail_technical_failure', ['邮件读单中断', '这封邮件的自动读单中断，正在核对原邮件和处理情况。']],
])
const DUTY_TERMS: [string, string][] = [
  ['sales_batch', '销售批次'],
  ['trade_ledger_agent_queue', '采购销售读单'],
  ['semantic_quarantined', '读单出错，已暂停自动处理'],
  ['ReviewExperienceIdempotencyConflict', '审核经验重复登记'],
  ['review_experience_event_unique_identity_conflict', '审核经验编号冲突'],
]

function dutyEvent(row: TodoRow) {
  return markedJson(row.description || '', DUTY_EVENT_MARK)
}

function sourceNumber(value: unknown): number | undefined {
  const digits = (typeof value === 'number' || typeof value === 'string') ? String(value) : ''
  const id = Number(digits)
  return /^[1-9]\d*$/.test(digits) && Number.isSafeInteger(id) ? id : undefined
}

function dutyReviewKey(event: Record<string, unknown> | null): string {
  if (event?.event_kind === 'wechat_review' && sourceNumber(event.object_id)) return `wechat-review:pending:${event.object_id}`
  const round = /^mail-review:\d+:(\d+)$/.exec(String(event?.event_key || ''))
  if (round) return `mail-review:pending:${round[1]}`
  return ''
}

export function reviewActionOf(item: AttentionItem) {
  const event = item.rows[0] ? dutyEvent(item.rows[0]) : null
  const key = dutyReviewKey(event) || item.key
  const pending = /^(wechat|mail)-review:pending:(\d+)$/.exec(key)
  if (pending?.[1] === 'wechat') {
    return { key: `review:wechat:${pending[2]}`, skip: 'ignore_source' }
  }
  if (pending?.[1] === 'mail') {
    const review = markedJson(item.rows[0]?.description || '', /data-bizhub-review="([^"]*)"/)
    const id = sourceNumber(event?.source_id ?? review?.mail_message_id)
    if (id) return { key: `review:mail:${id}:${pending[2]}`, skip: 'acknowledge' }
  }
  return null
}

export function nativeActionKey(item: AttentionItem, handoff = false): string {
  const registry = pack().nativeAttention
  const rule = registry?.[item.scope]
  if (item.scope === 'duty') return ''
  // 站点没配企业规则包（通用站开箱）：结案、转关注由后端按待办自己的分类认，能不能办由后端判；配了的照登记认。
  // 交给值班台那句话照旧直接留在待办下（通用站默认没开值班台，后端的交接口没有钥匙记）。
  if (!registry && handoff) return ''
  if (registry && !rule?.rules?.[item.code] && rule?.shortKeyRule !== item.code) return ''
  const kind = item.watched ? 'attention' : item.review ? 'review' : 'anomaly'
  return `${kind}:erpnext:${item.key}`
}

export async function executeAttentionAction(itemKey: string, actionId: string, note?: string) {
  const action = { item_key: itemKey, action_id: actionId, note }
  const preview = await previewWorkItemAction(action)
  if (!preview.data?.preview_hash) throw new Error('处理预览未通过，请刷新后再试。')
  const applied = await applyWorkItemAction({ ...action, expected_preview_hash: preview.data.preview_hash })
  return applied.data
}

/** 给人看的说明不露机器代码和内部编号（所有异常、关注、等你确认的说明都从这一处过）：
 * 登记模块的代码（processing_tasks……）换成模块名，来件分类、邮件客户代码换成中文说法；
 * “键=值”系统标记、来源引用（wechat-review:<id>）、单据内部编号（MAT-STE-YYYY-NNNNN）去掉；机器时间写短；
 * “待审”叫“待核对”（是值班台核对，不是等所有者确认，12-09）。认不出的英文代码也不露。 */
export function readable(text: string): string {
  const labels = new Map<string, string>([
    ...Object.entries(mailClassificationLabels),
    ...mailCustomerOptions.map((option) => [option.value, option.label] as [string, string]),
    ...DUTY_TERMS,
  ])
  const modules = new Map(attentionModules.value.map((module) => [module.key, module.label]))
  return text
    .replace(/[；;，,]?\s*\b[a-z][a-z0-9_]*=[a-z0-9_]+\b/g, '')
    .replace(/\b(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?\b/g, shortStamp)
    .replace(/\b[a-z][a-z0-9_]*(?:-[a-z0-9_]+)*:\d+(?::[a-z0-9_]+)*\b/g, '')
    .replace(/\b[A-Z]{2,}(?:-[A-Z]{2,})+-(?:\d{4}-)?\d{3,}\b/g, '')
    .replace(/\b[A-Za-z][A-Za-z0-9]*(?:\\?_[A-Za-z0-9]+)*\b/g, (raw) => {
      const code = raw.replace(/\\_/g, '_')
      return labels.get(code) || (code.includes('_') ? modules.get(code.split('_')[0]!) || '' : code)
    })
    .replace(/\bmigration-[\da-f]{12,}\b/gi, '')
    .replace(/待审/g, '待核对')
    .replace(/来源：\s*（([^）]*)）/g, '时间：$1')
    .replace(/（[\s、，,]*）/g, '')
    .replace(/[ \t　]+([）)。，、])/g, '$1')
    .replace(/[ \t　]{2,}/g, ' ')
}

/** 规则没登记中文名时的标题：取待办自己写的原因，没有就取说明开头那个词；都不是中文就写“待核对”，不露规则代码。 */
function headline(text: string, fields: Record<string, string>): string {
  const head = fields['原因'] || text.split('\n')[0]!.split(/[\s·：:。，]/)[0] || ''
  return /[\u4e00-\u9fff]/.test(head) ? head : '待核对'
}

/** 说明里“名：值”一行一项的部分拆出来（对象、原因、品类、工作站编号……）；其余原样当说明。 */
function isFieldLine(line: string): boolean {
  const index = line.indexOf('：')
  return index > 0 && index <= 8
}
function fieldsOf(text: string): Record<string, string> {
  const fields: Record<string, string> = {}
  for (const line of text.split('\n')) {
    if (isFieldLine(line)) fields[line.slice(0, line.indexOf('：')).trim()] = line.slice(line.indexOf('：') + 1).trim()
  }
  return fields
}

/** 编号拆成 分组:规则:对象；只有“分组:散列”两段的（早年的生长关注）规则记为持续关注。 */
export function parseTodoKey(key: string): { scope: string; code: string; subject: string } {
  const [scope = '', ...rest] = key.split(':')
  // 只有两段的：登记了短编号规则的照登记；早年的生长关注（-watch 前缀＋散列）记为持续关注；别的（如退货案）不认规则名，按说明起标题。
  if (rest.length < 2) {
    const short = pack().nativeAttention?.[scope]?.shortKeyRule || (scope.endsWith('-watch') ? 'resident_attention' : '')
    return { scope, code: short, subject: rest[0] || '' }
  }
  const [code = '', ...subject] = rest
  return { scope, code, subject: subject.join(':') }
}

/** 一件事给人看的部分：从第一份待办的说明里拆标题、原因、各栏和对象。归并和分栏（模块、类别、在问你、值班台在办）
 * 工作台从报表 Attention Board 拿，已办历史、炉次抽屉、队列由 groupTodos 自己并；显示都走这一处。 */
function describe(first: TodoRow, scope: string, subject: string, kind: string, ruleLabel: string) {
  const event = dutyEvent(first)
  const eventInfo = DUTY_EVENT_LABELS.get(String(event?.event_kind || ''))
  // 编号里的对象是纯数字或散列的，是系统内部编号（待审单号、退货案号、早年关注的散列），说明里和对象栏都不露。
  const internalId = /^(?:\d+|[0-9a-f]{12,})$/.test(subject)
  let text = readable(plainText(first.description))
    .replace(/^(对象|事项|原因|说明|处理意见|结果|来源|关闭原因|原备注) *: */gm, '$1：')
  if (internalId) text = text.replace(new RegExp(`[ \\t\\u3000]*\\b${subject}\\b`, 'g'), '')
  const fields = fieldsOf(text)
  if (eventInfo) {
    const [title, reason] = eventInfo
    const eventLabel = text.split('\n')[0]?.split('：')[0]
    if (eventLabel) delete fields[eventLabel]
    const scope = readable(String(event?.scope || '')).trim()
    const subject = readable(String(event?.subject || '')).trim()
    if (/[\u4e00-\u9fff]/.test(scope)) fields['范围'] = scope
    if (subject !== scope && /[\u4e00-\u9fff]/.test(subject)) fields['对象'] = subject
    fields['原因'] ||= event?.status === 'semantic_quarantined'
      ? '自动读单遇到故障，原件已保留，暂停自动处理。'
      : reason
    text = title
  }
  const returnReason = scope === 'sales-return-case' ? fields['待办事项'] : undefined
  if (returnReason) fields['原因'] = returnReason
  const label = eventInfo?.[0] || ruleLabel || headline(text, fields)
  // 说明的写法是“规则名：原因”，或几行“名：值”；原因优先取“原因”那一行，否则取第一行（去掉开头重复的规则名）
  // 和后面不是“名：值”的几行——“名：值”那几行在详情里一项一项列着，不再重复。
  const [head = '', ...rest] = text.split('\n')
  const lead = head.startsWith(label) ? head.slice(label.length).replace(/^[\s·：:，。]+/, '') : isFieldLine(head) ? '' : head
  const reason = fields['原因'] || [lead, ...rest.filter((line) => !isFieldLine(line))].filter(Boolean).join('\n') || head
  return {
    subject: fields['对象'] || (eventInfo || internalId ? '' : subject),
    label, reason, fields, event, eventInfo,
    returnDutyReady: kind === '待审' && Boolean(returnReason),
  }
}

/** 同一编号的几份并成一条（已办历史、炉次抽屉、队列用；工作台的开着的事读报表）。 */
export function groupTodos(rows: TodoRow[]): AttentionItem[] {
  const groups = new Map<string, TodoRow[]>()
  for (const row of rows) {
    const key = row.bizhub_todo_key
    groups.set(key, [...(groups.get(key) || []), row])
  }
  return [...groups.entries()].map(([key, copies]) => {
    const { scope, code, subject } = parseTodoKey(key)
    const first = copies[0]!
    const kind = kindOf(copies, scope, code)
    const shown = describe(first, scope, subject, kind, ruleOf(scope, code).label)
    const { event, eventInfo, returnDutyReady } = shown
    const technical = String(event?.event_kind || '').endsWith('_technical_failure')
    const watchReason = copies.map((copy) => copy.bizhub_watch_reason || '').find(Boolean) || ''
    return {
      key, scope, code,
      subject: shown.subject,
      module: technical && attentionModules.value.some((module) => module.key === String(event?.event_kind).split('_')[0])
        ? String(event?.event_kind).split('_')[0]! : moduleOfScope(scope),
      label: shown.label,
      kind,
      watched: Boolean(watchReason) || kind === '关注',
      dutyReady: !watchReason && (Boolean(eventInfo) || returnDutyReady),
      review: !watchReason && !returnDutyReady
        && (kind === '待审' || ['wechat_review', 'mail_review'].includes(String(event?.event_kind || ''))),
      watchReason,
      reason: shown.reason,
      fields: shown.fields,
      since: copies.map((copy) => copy.bizhub_attention_since || copy.creation).sort()[0] || first.creation,
      modified: copies.map((copy) => copy.modified).sort().pop() || first.modified,
      status: first.status,
      referenceType: first.reference_type,
      referenceName: first.reference_name,
      assignees: [...new Set(copies.map((copy) => copy.allocated_to || '').filter(Boolean))],
      rows: copies,
      eventKey: String(event?.event_key || ''),
      technical,
    }
  }).sort((a, b) => b.since.localeCompare(a.since))
}

/** 挂的那张单据给人看哪几栏（按单据类型；ERPNext 原生栏位，名字用中文说法）。 */
export const DOCUMENT_FIELDS: Record<string, [field: string, label: string][]> = {
  'Supplier': [['supplier_name', '加工方']],
  get 'Production Run'(): [string, string][] {
    return [
      ['workstation', PRODUCTION_PAGE_CONFIG.stationId], ['run_no', '轮次'], ['crystal_system', '品类'], ['run_size', '大小'], ['status', '状态'],
      ['start_date', growthConfig.value.startStage || '开工'], ['end_date', '结束'], ['expected_lift_date', `预计${growthConfig.value.liftStage}`], ['crystal_batch', OBJECT_PROFILE_LABELS.object + '批次'],
    ]
  },
  'Processing Task': [['business_date', '日期'], ['batch', OBJECT_PROFILE_LABELS.object + '批次'], ['spec', '规格'], ['operation', '工序'], ['operator', '谁做的']],
  'Stock Entry': [['posting_date', '日期'], ['stock_entry_type', '类型'], ['purpose', '用途']],
  'Stock Reconciliation': [['posting_date', '日期'], ['purpose', '用途']],
  'Delivery Note': [['posting_date', '日期'], ['customer', '客户'], ['total_qty', '数量'], ['grand_total', '金额'], ['status', '状态']],
  'Sales Order': [['transaction_date', '下单日'], ['customer', '客户'], ['delivery_date', '交期'], ['per_delivered', '已发（%）'], ['status', '状态']],
  'Purchase Receipt': [['posting_date', '日期'], ['supplier', '供应商'], ['total_qty', '数量'], ['grand_total', '金额'], ['status', '状态']],
  'Sales Invoice': [['posting_date', '日期'], ['customer', '客户'], ['grand_total', '金额'], ['outstanding_amount', '未收']],
  'Purchase Invoice': [['posting_date', '日期'], ['supplier', '供应商'], ['grand_total', '金额'], ['outstanding_amount', '未付']],
  'Purchase Order': [['transaction_date', '日期'], ['supplier', '供应商'], ['grand_total', '金额']],
  'Payment Entry': [['posting_date', '日期'], ['party_type', '往来方类型'], ['party', '往来方'], ['paid_amount', '金额'], ['unallocated_amount', '没挂上的']],
  'VAT Invoice': [['invoice_date', '开票日期'], ['direction', '方向'], ['party', '对方'], ['total_amount', '金额']],
  'Subcontracting Order': [['transaction_date', '日期'], ['supplier', '加工方']],
  'Subcontracting Receipt': [['posting_date', '日期'], ['supplier', '加工方']],
  'Shipment': [['pickup_date', '寄出日'], ['shipment_type', '方向'], ['awb_number', '运单号'], ['carrier', '承运方'], ['tracking_status', '状态']],
}

/** 原单详情卡在摘要栏之后补充显示的单头栏、子表标题，以及各子表单据类型的明细栏。税票号、运单号、客户订单号排在单头最后。 */
export const DOCUMENT_DETAIL_FIELDS: Record<string, [field: string, label: string][]> = {
  'Delivery Note': [
    ['payer_entity', '我方主体'], ['transporter_name', '承运方'], ['lr_date', '寄件日'], ['remarks', '备注'],
    ['items', '货品明细'], ['lr_no', '运单号'], ['po_no', '客户订单号'],
  ],
  'Sales Invoice': [
    ['due_date', '到期日'], ['status', '状态'], ['payer_entity', '我方主体'], ['remarks', '备注'],
    ['items', '货品明细'], ['bizhub_tax_invoice_no', '税票号'], ['po_no', '客户订单号'],
  ],
  'Sales Order': [
    ['total_qty', '数量'], ['grand_total', '金额'], ['payer_entity', '我方主体'], ['remarks', '备注'],
    ['items', '货品明细'], ['po_no', '客户订单号'],
  ],
  'Payment Entry': [
    ['payment_type', '收付方向'], ['mode_of_payment', '收付款方式'], ['payer_entity', '我方主体'], ['status', '状态'],
    ['reference_date', '回单日期'], ['remarks', '备注'], ['references', '挂接明细'], ['reference_no', '对方流水号'],
  ],
  'Journal Entry': [
    ['posting_date', '日期'], ['voucher_type', '凭证类型'], ['total_debit', '借方合计'], ['total_credit', '贷方合计'],
    ['is_opening', '期初凭证'], ['cheque_date', '参考日期'], ['user_remark', '备注'], ['accounts', '分录明细'], ['cheque_no', '参考号'],
  ],
  'Stock Entry': [
    ['from_warehouse', '发出仓'], ['to_warehouse', '目标仓'], ['supplier', '加工方'],
    ['bizhub_stock_operator', '操作人'], ['bizhub_pickup_target_spec', '目标规格'], ['bizhub_reported_loss_g', '报损（克）'],
    ['remarks', '备注'], ['bizhub_correction_remarks', '更正说明'], ['items', '物料明细'], ['bizhub_stock_waybill', '运单号'],
  ],
  'Stock Reconciliation': [
    ['remarks', '备注'], ['items', '盘点明细'],
  ],
  'Purchase Order': [
    ['schedule_date', '预计到货'], ['total_qty', '数量'], ['per_received', '收货进度（%）'], ['status', '状态'],
    ['payer_entity', '我方主体'], ['remarks', '备注'], ['items', '货品明细'],
  ],
  'Purchase Receipt': [
    ['payer_entity', '我方主体'], ['transporter_name', '承运方'], ['lr_date', '寄件日'], ['remarks', '备注'],
    ['items', '货品明细'], ['lr_no', '运单号'], ['supplier_delivery_note', '供方单号'],
  ],
  'Purchase Invoice': [
    ['due_date', '到期日'], ['bill_date', '对方开票日'], ['per_received', '收货进度（%）'], ['status', '状态'],
    ['payer_entity', '我方主体'], ['bizhub_invoice_expectation', '开票预期'], ['bizhub_invoice_expectation_reason', '不开票原因'],
    ['remarks', '备注'], ['items', '货品明细'], ['bill_no', '供应商单号'],
  ],
  'Subcontracting Order': [
    ['schedule_date', '预计交期'], ['supplier_warehouse', '委外仓'], ['total_qty', '数量'], ['per_received', '收回进度（%）'],
    ['status', '状态'], ['items', '成品明细'], ['supplied_items', '发料明细'],
  ],
  'Subcontracting Receipt': [
    ['supplier_warehouse', '委外仓'], ['total_qty', '数量'], ['status', '状态'],
    ['bizhub_recorded_received_qty', '原记收回片数'], ['bizhub_direct_ship_offset_qty', '抵扣直发片数'],
    ['remarks', '备注'], ['items', '收回明细'], ['supplied_items', '耗用原料'], ['lr_no', '运单号'],
  ],
  'Processing Task': [
    ['requirement_kind', '需求类别'], ['target_thickness_mm', '目标厚度（毫米）'],
    ['seed_quantity', OBJECT_PROFILE_LABELS.seed + '数量'], ['seed_quantity_confirmed_date', '数量确认日'], ['remarks', '备注'],
  ],
  get 'Production Run'(): [string, string][] {
    return [
      ['planned_stage', '计划阶段'], ['planned_start_date', '计划开工日'], ['planned_lift_date', `计划${growthConfig.value.liftStage || '完工'}日`],
      ['crystal_weight_g', '产出重量（克）'], ['grade', '等级'], ['forecast_basis', '预计依据'], ['remarks', '备注'], ['stages', '工序阶段'],
    ]
  },
  'Shipment': [
    ['carrier_service', '快递服务'], ['bizhub_logistics_sender', '寄件人'], ['bizhub_logistics_receiver', '收件人'],
    ['description_of_content', '货物'], ['bizhub_logistics_weight_kg', '重量（千克）'], ['shipment_amount', '运费'],
    ['tracking_status_info', '物流动态'], ['bizhub_logistics_order_time', '下单时间'], ['bizhub_logistics_pickup_time', '揽收时间'],
    ['bizhub_logistics_signed_time', '签收时间'], ['bizhub_logistics_manual_received_on', '人工确认收到日'],
    ['bizhub_logistics_billing_tail', '月结尾号'], ['bizhub_logistics_remark', '备注'],
    ['bizhub_logistics_routes', '物流轨迹'], ['bizhub_logistics_customer_order_no', '客户订单号'],
  ],
  'VAT Invoice': [
    ['posting_date', '开票日期'], ['party_name', '对方名称'], ['payer_entity', '我方主体'], ['invoice_type', '票种'],
    ['invoice_status', '票的状态'], ['bizhub_business_classification', '业务标签'], ['net_total', '不含税金额'],
    ['tax_amount', '税额'], ['grand_total', '价税合计'], ['allocated_total', '已分配'],
    ['allocated_before_cutover', '起算日前已分'], ['unallocated_amount', '未分配'],
    ['allocations', '分配明细'], ['face_lines', '票面明细'], ['party_tax_id', '对方税号'], ['invoice_no', '税票号'],
  ],
  'Batch': [
    ['item_name', '货品'], ['batch_qty', '当前数量'], ['stock_uom', '单位'], ['manufacturing_date', '生产/入库日期'],
    ['expiry_date', '到期日'], ['bizhub_crystal_size', '规格大小'], ['disabled', '已停用'], ['description', '说明'],
  ],
  'Customer': [
    ['customer_name', '客户名称'], ['customer_type', '客户类型'], ['customer_group', '客户分组'], ['territory', '地区'],
    ['default_currency', '默认币种'], ['payment_terms', '付款条件'], ['disabled', '已停用'], ['customer_details', '客户备注'], ['tax_id', '税号'],
  ],
  'Supplier': [
    ['supplier_type', '供应商类型'], ['supplier_group', '供应商分组'], ['country', '国家/地区'],
    ['payment_terms', '付款条件'], ['disabled', '已停用'], ['supplier_details', '供应商备注'], ['tax_id', '税号'],
  ],
  'Quality Inspection': [
    ['report_date', '检验日期'], ['inspection_type', '检验类型'], ['item_name', '货品'], ['batch_no', '批次'],
    ['status', '状态'], ['remarks', '备注'], ['readings', '检验明细'],
  ],
  'ToDo': [
    ['date', '日期'], ['status', '状态'], ['description', '说明'], ['bizhub_watch_reason', '关注原因'],
  ],
  // 子表单据类型
  'Delivery Note Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['qty', '数量'], ['uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['warehouse', '仓库'], ['bizhub_customer_shipment_no', '客户出货号'],
  ],
  'Sales Invoice Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['qty', '数量'], ['uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['warehouse', '仓库'],
  ],
  'Sales Order Item': [
    ['item_name', '货品'], ['qty', '数量'], ['delivered_qty', '已发数量'], ['uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['delivery_date', '交期'], ['warehouse', '仓库'],
  ],
  'Payment Entry Reference': [
    ['reference_doctype', '关联单据'], ['total_amount', '单据金额'], ['outstanding_amount', '未结金额'], ['allocated_amount', '本次挂接'],
  ],
  'Journal Entry Account': [
    ['account', '科目'], ['party_type', '往来方类型'], ['party', '往来方'],
    ['debit_in_account_currency', '借方金额'], ['credit_in_account_currency', '贷方金额'],
    ['reference_type', '关联单据'], ['user_remark', '备注'],
  ],
  'Stock Entry Detail': [
    ['item_name', '货品'], ['batch_no', '批次'], ['s_warehouse', '发出仓'], ['t_warehouse', '目标仓'],
    ['qty', '数量'], ['uom', '单位'], ['basic_rate', '单价'], ['basic_amount', '金额'],
  ],
  'Stock Reconciliation Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['warehouse', '仓库'],
    ['current_qty', '账面数量'], ['qty', '实盘数量'], ['stock_uom', '单位'], ['valuation_rate', '单价'], ['amount', '金额'],
  ],
  'Purchase Order Item': [
    ['item_name', '货品'], ['qty', '数量'], ['received_qty', '已收数量'], ['uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['schedule_date', '预计到货'], ['warehouse', '仓库'],
  ],
  'Purchase Receipt Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['qty', '数量'], ['rejected_qty', '拒收数量'],
    ['uom', '单位'], ['rate', '单价'], ['amount', '金额'], ['warehouse', '仓库'],
  ],
  'Purchase Invoice Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['qty', '数量'], ['uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['warehouse', '仓库'], ['cost_center', '车间'],
  ],
  'Subcontracting Order Item': [
    ['item_name', '货品'], ['qty', '数量'], ['received_qty', '已收回'], ['stock_uom', '单位'],
    ['rate', '单价'], ['amount', '金额'], ['warehouse', '收回仓'],
  ],
  'Subcontracting Order Supplied Item': [
    ['item_name', '原料'], ['description', '名称'], ['required_qty', '应发数量'],
    ['supplied_qty', '已发数量'], ['returned_qty', '退回数量'], ['stock_uom', '单位'],
  ],
  'Subcontracting Receipt Item': [
    ['item_name', '货品'], ['batch_no', '批次'], ['received_qty', '交货数量'], ['qty', '合格入库'],
    ['rejected_qty', '拒收数量'], ['process_loss_qty', '损耗数量'], ['stock_uom', '单位'],
    ['warehouse', '入库仓'], ['rejected_warehouse', '不良品仓'],
  ],
  'Subcontracting Receipt Supplied Item': [
    ['item_name', '原料'], ['description', '名称'], ['batch_no', '批次'], ['consumed_qty', '耗用数量'], ['stock_uom', '单位'],
  ],
  'Production Run Stage': [
    ['stage', '阶段'], ['stage_date', '日期'], ['operator', '操作人'], ['remarks', '备注'],
  ],
  'BizHub Shipment Route': [
    ['event_time', '时间'], ['status_text', '状态'], ['location', '地点'], ['remark', '说明'],
  ],
  'VAT Invoice Allocation': [
    ['reference_doctype', '关联单据'], ['allocated_amount', '分配金额'],
  ],
  'VAT Invoice Face Line': [
    ['printed_item_name', '票面品名'], ['weight_g', '票面克重'], ['line_net_amount', '未税金额'],
    ['line_tax_amount', '税额'], ['receipt_no', '收料单号'],
  ],
  'Quality Inspection Reading': [
    ['specification', '检验项'], ['status', '结论'], ['reading_1', '读数'], ['reading_value', '检验结果'],
  ],
}

export const DOCUMENT_LABELS: Record<string, string> = {
  'Customer': '客户', 'Supplier': '供应商', 'Batch': OBJECT_PROFILE_LABELS.object + '批次',
  'Production Run': '生产轮次', 'Processing Task': '加工任务', 'Stock Entry': '库存凭证', 'Stock Reconciliation': '盘点单',
  'Delivery Note': '发货单', 'Sales Order': '销售订单', 'Sales Invoice': '销售单', 'Purchase Invoice': '采购应付单', 'Purchase Receipt': '采购收货单',
  'Purchase Order': '采购订单', 'Payment Entry': '收付款', 'Journal Entry': '记账凭证', 'VAT Invoice': '增值税发票',
  'Subcontracting Order': '委外订单', 'Subcontracting Receipt': '委外收货', 'Shipment': '运单',
  'Quality Inspection': '质量检验', 'ToDo': '待办事项',
}

/** 读挂的那张单据。 */
export function useReferenceDoc<T = Record<string, unknown>>(doctype: string, name: string) {
  return useDoc<T>({ doctype, name })
}

/** 企业登记的实物编号认法（nativeAttention.inventory.crystalIdPattern）：对象是实物编号的，点开实物档案。 */
export function isCrystalId(value: string): boolean {
  const pattern = pack().nativeAttention?.inventory as { crystalIdPattern?: string } | undefined
  if (!pattern?.crystalIdPattern || !value) return false
  try {
    // 登记里是 Python 的命名组写法（?P<名字>），浏览器里写成（?<名字>）。
    return new RegExp(`^(?:${pattern.crystalIdPattern.replace(/\(\?P</g, '(?<')})$`, 'i').test(value.trim())
  } catch {
    return false
  }
}

// ---- 要你处理的：值班台在待办下问你、你还没回的事 ----
// 值班台的进度、提问、结果都记成这条待办下的评论（ERPNext 自带 Comment），带 data-bizhub-duty 标记（JSON）；
// 所有者回话就是所有者账号在这条待办下自己写一条评论（不带标记），值班台按作者认出来。
// 认法和后端 message_operations/duty_todo_store.py、duty_board.py 的 awaiting_owner 同一条：最后一次“问你”之后，
// 没有所有者的话、也没有值班台的结果，才算在等你回答。

export interface TodoComment {
  name: string
  content: string | null
  comment_email: string | null
  creation: string
  reference_name: string
}

export interface DutyComment {
  todo: string
  at: string
  author: string
  tag: string
  meta: Record<string, any>
  text: string
}

const DUTY_MARK = /data-bizhub-duty="([^"]*)"/

export function dutyCommentMeta(content: string): Record<string, any> | null {
  return markedJson(content, DUTY_MARK)
}

export function parseDutyComment(row: TodoComment, owner: string): DutyComment | null {
  const content = String(row.content || '')
  const text = plainText(content)
  const author = String(row.comment_email || '')
  const base = { todo: row.reference_name, at: row.creation, author }
  if (DUTY_MARK.test(content)) {
    const meta = dutyCommentMeta(content)
    if (!meta) return null
    const body = typeof meta.text === 'string' ? meta.text : text.replace(/^[^：]{1,12}：/, '')
    return { ...base, tag: String(meta.t || ''), meta, text: body }
  }
  if (owner && author === owner && text) return { ...base, tag: 'owner', meta: { t: 'owner' }, text }
  return null
}

/** 开着的待办下面的评论（值班台的提问、进度、结果和所有者的回话）。名单由页面给（开着的待办），一次最多读 2000 条。 */
export function useTodoComments(names: () => string[], selected = false, requireReference = false) {
  return useList<TodoComment>({
    doctype: 'Comment',
    fields: ['name', 'content', 'comment_email', 'creation', 'reference_name'],
    filters: () => ({ reference_doctype: 'ToDo', comment_type: 'Comment', reference_name: ['in', names()] }) as never,
    orderBy: 'creation desc, name desc',
    limit: selected ? 200 : 2000,
    immediate: selected,
    transform: (rows) => rows.reverse(),
    cacheKey: ['desktop-attention-todo-comments', ...attentionScope(), requireReference, ...(selected ? names() : [])],
  })
}

/** 回话写进去以后的现场回读（办事后核对，实时例外）：这一份待办下最新的评论。 */
export function readTodoComments(todo: string): Promise<TodoComment[]> {
  return call('frappe.client.get_list', {
    doctype: 'Comment', fields: ['name', 'content', 'comment_email', 'creation', 'reference_name'],
    filters: { reference_doctype: 'ToDo', comment_type: 'Comment', reference_name: todo },
    order_by: 'creation desc, name desc', limit_page_length: 200,
  })
}

function relatedTodoKeys(item: AttentionItem) {
  const keys = new Set(item.rows.map((row) => row.bizhub_todo_key))
  for (const row of item.rows) {
    for (const match of String(row.description || '').matchAll(/\b(wechat|mail)-review:((?:\d+:)*\d+)\b/g)) {
      keys.add(`${match[1]}-review:pending:${match[2]!.split(':').pop()}`)
    }
    const event = dutyEvent(row)
    const review = dutyReviewKey(event)
    if (review) keys.add(review)
    if (Array.isArray(event?.owner_todo_keys)) {
      for (const key of event.owner_todo_keys) if (typeof key === 'string') keys.add(key)
    }
  }
  return [...keys].sort()
}

export function useDutyReview(selection: () => AttentionItem | null) {
  const key = computed(() => {
    const item = selection()
    return item?.status === 'Open' && item.scope === 'duty' && item.rows[0] ? dutyReviewKey(dutyEvent(item.rows[0])) : ''
  })
  const review = useScopedRead(() => key.value, () => key.value ? useList<Pick<TodoRow, 'bizhub_todo_key' | 'description' | 'reference_name'>>({
    doctype: 'ToDo', fields: ['bizhub_todo_key', 'description', 'reference_name'],
    filters: { bizhub_todo_key: key.value, status: 'Open' } as never,
    limit: 1, cacheKey: ['desktop-attention-duty-review', key.value],
  }) : null)
  return computed(() => {
    const row = review.value?.data?.[0]
    if (!row || row.bizhub_todo_key !== key.value) return null
    const detail = markedJson(row.description || '', /data-bizhub-review="([^"]*)"/)
    return {
      reason: readable(reviewCaseExplanation(detail)?.text || String(detail?.notes || '')).trim(),
      communication: row.reference_name,
    }
  })
}

const TIMELINE_LABELS: Record<string, string> = {
  ask: '值班台提问', owner: '所有者回答', note: '值班台进展', result: '处理结果', rerun: '发起重读',
}

export function useAttentionTimeline(selection: () => AttentionItem | null, owner: () => string) {
  const keys = computed(() => selection() ? relatedTodoKeys(selection()!) : [])
  // 同键曾经分派给多人，或从待审转交过；关掉的副本仍保留原评论。
  const copies = useScopedRead(() => keys.value.join('|'), () => keys.value.length ? useList<{ name: string }>({
    doctype: 'ToDo', fields: ['name'], filters: { bizhub_todo_key: ['in', keys.value] } as never,
    limit: 500, cacheKey: ['desktop-attention-history-copies', ...keys.value],
  }) : null)
  const names = computed(() => selection() ? [...new Set([
    ...selection()!.rows.map((row) => row.name), ...(copies.value?.data || []).map((row) => row.name),
  ])].sort() : [])
  const comments = useScopedRead(() => names.value.join('|'), () => names.value.length
    ? useTodoComments(() => names.value, true) : null)
  const records = computed(() => (comments.value?.data || [])
    .filter((row) => names.value.includes(row.reference_name))
    .sort((a, b) => a.creation.localeCompare(b.creation) || a.name.localeCompare(b.name)))
  const entries = computed(() => records.value.flatMap((row) => {
    const duty = parseDutyComment(row, owner())
    const label = duty ? TIMELINE_LABELS[duty.tag] : '处理记录'
    const content = duty ? String((duty.tag === 'ask' ? duty.meta.question : duty.tag === 'result' ? duty.meta.summary : '') || duty.text)
      : plainText(row.content)
    if (!label || !content || /BizHubReturnData:|data-bizhub-duty=/.test(content)) return []
    const followUp = duty?.meta.follow_up_at
    const text = [readable(content).trim(), typeof followUp === 'string'
      ? `约定复核 ${readable(followUp.slice(0, 19))}` : ''].filter(Boolean).join('\n')
    return text ? [{ key: row.name, at: row.creation, label, text }] : []
  }))
  return { comments, copies, records, entries }
}

export interface Asking {
  /** 问的那句话 */
  question: string
  /** 值班台给的现成答案 */
  suggestions: string[]
  at: string
  /** 回话记在哪条待办下：派给你的那份，没有就第一份 */
  todo: string
}

/** 现成答案里的“先挂着”（服务端每问自动附在最后）：画得轻一些，和要他定的几项分开。 */
export const isShelveOption = (option: string) => /^先(挂着|放着)/.test(option.trim())
/** 值班台推荐的那项：最推荐的放第一个（值班手册第 4 步），跳过“先挂着”。 */
export const recommendedOption = (options: string[]) => options.find((option) => !isShelveOption(option))

export interface DutyWork {
  state: 'working' | 'dev' | 'paused' | 'technical'
  /** 值班台最近记的一句（进度或交开发的结论） */
  text: string
  /** 开始办、交开发或暂停前最后一次领取的时间 */
  at: string
  /** 交开发的叫法，值班台交开发时按模块登记写在结果评论里（读消息入账的才叫“入账受阻”，其余“交开发处理”） */
  handoffLabel?: string
}

/** 交开发的标签：只读值班台写在结果评论里的那句（按登记定，页面不写名单）；老评论没写的按中性的“交开发处理”。
 * 和大屏、早报同一口径（都是后端 work_queue_projection 按登记算的）。 */
export function devHandoffLabel(work: Pick<DutyWork, 'handoffLabel'>): string {
  return work.handoffLabel || '交开发处理'
}

/** 回答值班台：所有者账号在那条待办下记一条评论（ERPNext 自带加评论），值班台按作者认成回话。 */
export async function answerDuty(todo: string, text: string) {
  const user = erpnextBoot.value?.user || ''
  if (!text.trim()) throw new Error('请补一句话')
  return call('frappe.desk.form.utils.add_comment', {
    reference_doctype: 'ToDo', reference_name: todo,
    content: text.split('\n').map((line) => line.replace(/[&<>]/g, (ch) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;' })[ch]!)).join('<br>'),
    comment_email: user, comment_by: user,
  })
}

/** 回话记在哪份待办下：派给你的那份，没有就第一份（回答值班台、交代处理意见、转关注、结案同一处）。 */
export function replyTodoOf(item: AttentionItem, owner: string): string {
  const opened = item.rows.filter((row) => row.status === 'Open')
  return (opened.find((row) => row.allocated_to === owner) || opened[0])?.name || ''
}

// ---- 详情里的原始证据：关联的那条消息、挂着或说明里写着的原单据 ----
// 说明给人看时（readable）会去掉来源引用和单据编号，这里从待办原文里认，认法只看 ERPNext 自带命名和消息来源键，不写企业名单。

/** 关联的那条消息：挂的就是往来记录（Communication）的直接用；否则按编号、说明原文里的群消息号、邮件号、群待审号换算。 */
export type MessageSource = { name: string } | { messageId: number } | { mailId: number } | { reviewId: number }

function rawTextOf(item: AttentionItem): string {
  return [item.key, ...item.rows.map((row) => plainText(row.description))].join('\n')
}

export function messageSourceOf(item: AttentionItem): MessageSource | null {
  if (item.messageSource) return item.messageSource
  if (item.referenceType === 'Communication' && item.referenceName) return { name: item.referenceName }
  for (const row of item.rows) {
    const event = dutyEvent(row)
    const kind = String(event?.event_kind || '')
    const source = sourceNumber(event?.source_id)
    if (source && kind.startsWith('wechat_')) return { messageId: source }
    if (source && kind.startsWith('mail_')) return { mailId: source }
    if (kind === 'wechat_review' && !/^duty:wechat:\d+$/.test(item.key)) {
      const review = sourceNumber(event?.object_id)
      if (review) return { reviewId: review }
    }
  }
  const raw = rawTextOf(item)
  const wechat = /\bwechat_messages:(\d+)\b/.exec(raw)
  if (wechat) return { messageId: Number(wechat[1]) }
  const mail = /\bmail_messages:(\d+)\b/.exec(raw)
  if (mail) return { mailId: Number(mail[1]) }
  const duty = /^duty:(wechat|mail):(\d+)$/.exec(item.key)
  if (duty) return duty[1] === 'mail' ? { mailId: Number(duty[2]) } : { messageId: Number(duty[2]) }
  const review = /\bwechat-review:((?:[a-z]+:)?(?:\d+:)*\d+)\b/.exec(raw)
  if (review) return { reviewId: Number(review[1]!.split(':').pop()) }
  return null
}

/** ERPNext 自带命名规则的单号前缀 → 单据类型（退货案说明里写的原发货单号 MAT-DN-… 这类）。 */
const NAMING_SERIES: [prefix: string, doctype: string][] = [
  ['MAT-DN-', 'Delivery Note'], ['SAL-ORD-', 'Sales Order'], ['ACC-SINV-', 'Sales Invoice'],
  ['MAT-PRE-', 'Purchase Receipt'], ['ACC-PINV-', 'Purchase Invoice'], ['PUR-ORD-', 'Purchase Order'],
  ['MAT-STE-', 'Stock Entry'], ['MAT-RECO-', 'Stock Reconciliation'], ['ACC-PAY-', 'Payment Entry'],
]

/** 这件事涉及的原单据：待办挂的那张（往来记录除外，消息另有证据卡）＋说明原文里写着的单号，去重，最多 6 张。 */
export function linkedDocumentsOf(item: AttentionItem, relatedDocs: { doctype: string; name: string }[] = []): { doctype: string; name: string }[] {
  const found: { doctype: string; name: string }[] = []
  const seen = new Set<string>()
  const add = (doctype: string, name: string) => {
    const key = `${doctype}:${name}`
    if (seen.has(key) || found.length >= 6) return
    seen.add(key)
    found.push({ doctype, name })
  }
  if (item.referenceType && item.referenceName && item.referenceType !== 'Communication') add(item.referenceType, item.referenceName)
  for (const doc of relatedDocs) add(doc.doctype, doc.name)
  for (const match of rawTextOf(item).matchAll(/\b[A-Z]{2,}(?:-[A-Z]{2,})+-(?:\d{4}-)?\d{3,}\b/g)) {
    const doctype = NAMING_SERIES.find(([prefix]) => match[0].startsWith(prefix))?.[1]
    if (doctype) add(doctype, match[0])
  }
  return found
}

/** 同一份开着的待办在最近一次实质进展之后的领取次数，口径照值班台。 */
export const DUTY_STALL_LIMIT = 3

/** 缺快递单号这一类关注：规则代码里带 missing_waybill，或标题、说明写着缺（没有、未填）快递单号、运单号。 */
export function isMissingWaybill(item: AttentionItem): boolean {
  if (/missing_waybill/.test(item.code)) return true
  return /(缺|没有|未填|没填|无)[^。\n]{0,6}(快递|运)单号/.test(`${item.label}\n${item.reason}`)
}

// ---- 开着的事分到哪一栏：电脑工作台和手机待办同一份认法 ----
// 在问你、还没回的 → 要你处理的；读单或记账入口拿不准、挂着等核对的（待办标签“待审”）一律归值班台：
// 不管值班台此刻领没领在手上，都在“值班台在办”，不另设谁都不认领的“待审”一栏（所有者 12-09：“如果是值班台审不是应该
// 放到值班台在办里吗”；合同本来就写“待审由值班台照常领取”）。其余按待办自带分类分关注、异常。
export const ATTENTION_LABELS = { todo: '要你处理', duty: '值班台在办', anomaly: '异常', watch: '关注' } as const
export type AttentionTab = keyof typeof ATTENTION_LABELS

export function attentionTabOf(item: AttentionItem, work: DutyWork | undefined, asking: boolean,
  handledReview: boolean, withTodo = true): AttentionTab | null {
  if (handledReview) return null
  if (asking) return withTodo ? 'todo' : null
  if (item.technical || work?.state === 'paused' || work?.state === 'dev') return 'anomaly'
  if (work?.state === 'working') return withTodo ? 'duty' : null
  if (item.watched) return 'watch'
  if (item.review) return withTodo ? 'duty' : null
  return 'anomaly'
}

interface TechnicalFailure {
  item_key: string
  source_ref: string
  owner_module_id: string
  subject_label: string
  reason: string
  source_updated_at: string
}

function useTechnicalFailures() {
  // 办事前的现场核对：尚未领的读单失败还没有待办，从共用任务板按当前来源读。
  const params = { category: 'business_anomaly', limit: 200 }
  // 权限跟着账号资料的版本号走（stores/auth 的 authEpoch）：共用那份读数在登录页就建了，先算成 false，
  // 登录成功或换账号后这里会重算、自动开始读或清空，不用刷新页面。
  const enabled = computed(() => hasPermission('dashboard.read') || hasPermission('messages.review'))
  const read = useReadResource<TechnicalFailure[]>({
    key: () => enabled.value ? liveResourceKey('dashboard/work-queue', params) : null,
    async fetcher() {
      const failures: TechnicalFailure[] = []
      let offset = 0
      do {
        const { data } = await getDashboardWorkQueue({ params: { ...params, offset } })
        if (data.completeness?.duty_board?.status === 'error') throw new Error('读单异常暂时读不到')
        failures.push(...(data.items as TechnicalFailure[]).filter((row) => /^(wechat|mail)-technical:/.test(row.source_ref)))
        offset += params.limit
        if (!data.items.length || offset >= (data.known_total ?? offset)) break
      } while (true)
      return failures
    },
    background: true,
  })
  return { ...read, ready: computed(() => !enabled.value || Boolean(read.data.value) && !read.error.value) }
}

/** 报表 Attention Board 的一行（bizhub_erp/attention_board.py）：一件事的结构，显示部分页面用 describe 从第一份待办拆。 */
interface BoardWork {
  state: DutyWork['state']
  text: string
  at: string
  handoff_label?: string
  /** 值班台领取租约到期的时刻；到点改成 after（没有就不算在办） */
  until?: string
  after?: BoardWork | null
}
interface BoardRow {
  key: string
  scope: string
  code: string
  subject: string
  module: string
  rule_label: string
  kind: string
  watched: boolean
  review: boolean
  duty_ready: boolean
  technical: boolean
  watch_reason: string
  since: string
  modified: string
  status: TodoRow['status']
  reference_type: string | null
  reference_name: string | null
  event_key: string
  /** 各份待办原样：开着的在前，并上的值班台已关副本在后 */
  rows: TodoRow[]
  asking: Asking | null
  work: BoardWork | null
  stall: number
  /** 值班台已接手的待审：不单列，只在值班台那件里出现 */
  handled: boolean
  review_sources: string[]
}

function boardItem(row: BoardRow): AttentionItem {
  const shown = describe(row.rows[0]!, row.scope, row.subject, row.kind, row.rule_label)
  return {
    key: row.key, scope: row.scope, code: row.code, subject: shown.subject, module: row.module, label: shown.label,
    kind: row.kind, watched: row.watched, dutyReady: row.duty_ready, review: row.review, watchReason: row.watch_reason || '',
    reason: shown.reason, fields: shown.fields, since: row.since, modified: row.modified, status: row.status,
    referenceType: row.reference_type, referenceName: row.reference_name,
    assignees: [...new Set(row.rows.filter((copy) => copy.status === 'Open').map((copy) => copy.allocated_to || '').filter(Boolean))],
    rows: row.rows, eventKey: row.event_key, technical: row.technical,
  }
}

/** 值班台在办的状态照报表；领取租约到点就换成到期后的状态（每 15 秒看一次，不用重读）。文字写成人话，读单故障用这件事的原因。 */
function dutyWorkOf(work: BoardWork | null, item: AttentionItem, now: number): DutyWork | null {
  const current = work?.until && now >= Date.parse(work.until) ? work.after ?? null : work
  if (!current) return null
  return {
    state: current.state, text: current.state === 'technical' ? item.reason : readable(current.text).trim(), at: current.at,
    ...(current.handoff_label ? { handoffLabel: current.handoff_label } : {}),
  }
}

export function useAttentionBoard(requireReference = false) {
  // 开着的事怎么并、在问你、值班台在办、分哪一栏只在报表 Attention Board 里算（页面取数合同，所有者 12-12，#4271），
  // 页面按视图目录登记的来源读，总管照同一份登记取数。只在重读时读（immediate: false），和原来读待办的时机一样。
  const open = useViewSource<ReportReply<BoardRow>>('attention.workbench', 'board',
    () => ({ require_reference: requireReference }),
    { immediate: false, cacheKey: ['desktop-attention-board', ...attentionScope(), requireReference] })
  // 手上这份是哪个账号版本读回来的（stores/auth 的 authEpoch）。退出或换账号后版本就变了，上一个账号读到的
  // 不再算数，重读回来才列；读单故障跟着权限开关自己关掉。绑在 open.reload 上，谁调都记（工作台、导航角标、
  // 手机待办和今天页的 useMobileReads、读不出来时 ReadBlock 的再读一次）。
  const openEpoch = ref(-1)
  const reloadOpen = open.reload
  open.reload = async () => {
    const epoch = authEpoch.value
    await reloadOpen()
    openEpoch.value = epoch
  }
  const failures = useTechnicalFailures()
  const owner = computed(() => erpnextBoot.value?.user || '')
  const openIsCurrent = computed(() => openEpoch.value === authEpoch.value)
  const rows = computed(() => openIsCurrent.value ? open.data?.result || [] : [])
  const rowOf = computed(() => new Map(rows.value.map((row) => [row.key, row])))
  const now = ref(Date.now())
  const ticker = window.setInterval(() => { now.value = Date.now() }, 15_000)
  onScopeDispose(() => window.clearInterval(ticker))
  const items = computed(() => {
    // 读单故障在后台工作队列、不在账本里，是办事前的现场核对（实时例外）：报表的结果上照旧叠一层——
    // 已经没有故障的读单故障项去掉，有故障的换上故障原因，只有故障还没有待办的补一件。
    const byEvent = new Map((failures.data.value || []).map((row) => [row.source_ref, row]))
    const present = new Set<string>()
    const current = rows.value.map(boardItem).filter((item) => !(item.technical && failures.ready.value && !byEvent.has(item.eventKey || '')))
      .map((item) => {
        const failure = byEvent.get(item.eventKey || '')
        if (failure) present.add(failure.source_ref)
        return failure ? { ...item, reason: readable(failure.reason).trim() || item.reason, actionKey: failure.item_key } : item
      })
    for (const failure of byEvent.values()) {
      if (present.has(failure.source_ref)) continue
      const [channel, number] = failure.source_ref.split(':')
      const id = sourceNumber(number)
      if (!id) continue
      const reason = readable(failure.reason).trim() || '读单出错，尚未入账'
      current.push({
        key: failure.item_key, scope: 'duty', code: channel!, subject: failure.subject_label, module: moduleOfScope(channel === 'mail-technical' ? 'mail-review' : 'wechat-review'),
        label: channel === 'mail-technical' ? '邮件读单出错' : '群消息读单出错', reason, fields: {},
        kind: '异常', watched: false, review: false, watchReason: '', technical: true,
        actionKey: failure.item_key, eventKey: failure.source_ref, status: 'Open',
        since: failure.source_updated_at, modified: failure.source_updated_at, rows: [], assignees: [],
        referenceType: null, referenceName: null, messageSource: channel === 'mail-technical' ? { mailId: id } : { messageId: id },
      })
    }
    return current.sort((left, right) => right.since.localeCompare(left.since))
  })
  const handledReviews = computed(() => new Set(rows.value.filter((row) => row.handled).map((row) => row.key)))
  const askings = computed(() => {
    const result = new Map<string, Asking>()
    for (const row of rows.value) if (row.asking) result.set(row.key, row.asking)
    return result
  })
  const dutyWorks = computed(() => {
    const result = new Map<string, DutyWork>()
    for (const item of items.value) {
      if (askings.value.has(item.key)) continue
      const row = rowOf.value.get(item.key)
      const work = row ? dutyWorkOf(row.work, item, now.value)
        : item.technical ? { state: 'technical' as const, text: item.reason, at: item.since } : null
      if (work) result.set(item.key, work)
    }
    return result
  })
  function stallOf(item: AttentionItem) {
    return rowOf.value.get(item.key)?.stall || 0
  }
  /** 报表读回来了；不是当前账号读回来的不算就绪。 */
  const ready = computed(() => openIsCurrent.value && Boolean(open.data))
  /** withTodo＝总工作台：有“要你处理的”“值班台在办”；模块页没有，待核对的单不显示（返回 null）。
   * 报表按读的那一刻分好了栏；这里用同一条分法按当前的值班台状态再分一次，领取租约到点后不用重读就换栏。 */
  function tabOf(item: AttentionItem, withTodo = true): AttentionTab | null {
    return attentionTabOf(item, dutyWorks.value.get(item.key), askings.value.has(item.key), handledReviews.value.has(item.key), withTodo)
  }
  // 已由值班台接手的待审沿用原消息关联，定位到实际展示的那一件。
  const byMessage = computed(() => {
    const result = new Map<string, { key: string; label: typeof ATTENTION_LABELS[AttentionTab]; reason: string }[]>()
    const byKey = new Map(items.value.map(item => [item.key, item]))
    for (const item of items.value) {
      const tab = tabOf(item)
      if (!tab) continue
      const sources = (rowOf.value.get(item.key)?.review_sources || []).flatMap(key => byKey.get(key)?.rows || [])
      for (const row of [...item.rows, ...sources]) {
        if (row.status !== 'Open' || row.reference_type !== 'Communication' || !row.reference_name) continue
        const entries = result.get(row.reference_name) || []
        if (!entries.some(entry => entry.key === item.key)) {
          entries.push({ key: item.key, label: ATTENTION_LABELS[tab], reason: item.reason || item.label })
          result.set(row.reference_name, entries)
        }
      }
    }
    return result
  })
  async function reload() {
    await open.reload()
  }
  // 报表读到上限时会带一句提示：那时空集合也不能证明没有人在等回复。
  const complete = computed(() => ready.value && !open.error && !open.data?.message)
  const deadline = (item: AttentionItem) => item.rows.find(row => row.name === askings.value.get(item.key)?.todo)?.date || ''
  const pending = computed(() => items.value.filter(item => tabOf(item) === 'todo')
    .sort((a, b) => (deadline(a) || '9999').localeCompare(deadline(b) || '9999')))
  return { complete, pending, byMessage, deadline, open, owner, items, askings, dutyWorks, stallOf, ready, failures, tabOf, reload }
}

// 电脑壳共用的一份：导航角标（useNavBadges）和“异常和关注”工作台读同一份待办、评论和读单失败，用同一条分法，
// 导航上写的数就是工作台标签上的数。应用开着的期间一直留着，谁先用谁建（通常是还在登录页时的应用壳）；
// 待办和评论只在重读时才读（导航角标登上 ERPNext 后调 reload），读单故障跟着权限开关、没登录时不读，
// 退出或换账号后上一个账号读到的都不再算数（见 useAttentionBoard 的 openEpoch）。
let sharedBoard: ReturnType<typeof useAttentionBoard> | null = null
export function useSharedAttentionBoard() {
  if (!sharedBoard) sharedBoard = effectScope(true).run(useAttentionBoard)!
  return sharedBoard
}
