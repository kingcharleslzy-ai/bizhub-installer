// 公司动态和大屏共享实时业务事件。单据评论、修改记录和原件仍直读 ERPNext。
import { computed, reactive } from 'vue'
import { call, useDoc, useList } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { liveResourceKey } from '@/api'
import { COLUMN_DICTIONARY } from '@bizhub-desktop-profile/generated/columnDictionary'
import { fieldEntry, isHiddenField } from '@/dataView'
import { DOCUMENT_DETAIL_FIELDS, DOCUMENT_FIELDS, dutyCommentMeta } from './attention'
import { humanRemarks, sayStatus, viewListCall, viewSourceCall, type ReportReply } from './documents'
import { SAYINGS, kindOfDelivery, kindOfInvoice, kindOfVat, sayRelated, toEvent, type DocEvent, type EventKind } from './sayings'

export type ActivityVersion = '登记' | '更正' | '作废'

export interface ActivityTable { title: string; columns: string[]; rows: string[][]; more?: number }

export interface ActivityEvent extends DocEvent {
  at: string
  doc: Record<string, any>
  related?: ActivityEvent[]
  version: ActivityVersion
  late: boolean
  facts: ActivityTable[]
  sourceKeys: string[]
}

interface NativeDocument { doctype: string; doc: Record<string, any> }
interface ActivityRow {
  activity_ref: string
  document_type: string | null
  action: string
  business_date: string | null
  recorded_at: string
  title: string
  headline?: string
  tag_label?: string
  belt_amount?: number | null
  native_document?: NativeDocument
  related_documents?: NativeDocument[]
  activity_tags?: string[]
  facts_tables?: ActivityTable[]
  source_keys?: string[]
  /** 报表里补记那一组（1）还是当天（0）。 */
  late?: number
}

export function activityKind(doctype: string, doc: Record<string, any>): EventKind {
  switch (doctype) {
    case 'Sales Invoice': return kindOfInvoice(doc as Parameters<typeof kindOfInvoice>[0])
    case 'Delivery Note': return kindOfDelivery(doc as Parameters<typeof kindOfDelivery>[0])
    case 'VAT Invoice': return kindOfVat(doc as Parameters<typeof kindOfVat>[0])
    case 'Payment Entry': return doc.payment_type === 'Pay' ? 'supplierPayment' : 'payment'
    case 'Purchase Invoice': return 'purchase'
    case 'Purchase Receipt': return 'purchaseReceipt'
    case 'Purchase Order': return 'purchaseOrder'
    case 'Stock Reconciliation': return 'stockCount'
    case 'Stock Entry': return 'inventoryAction'
    case 'Subcontracting Order':
    case 'Subcontracting Receipt':
    case 'Processing Task': return 'processingTask'
    case 'Production Run': return 'growthDaily'
    default: return 'projectedActivity'
  }
}

const siteClock = new Intl.DateTimeFormat('sv-SE', {
  timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
})
const siteTime = (value: string) => siteClock.format(new Date(value))

function projectedEvent(row: ActivityRow, late: boolean, native = row.native_document): ActivityEvent {
  const date = row.business_date || siteTime(row.recorded_at).slice(0, 10)
  const doctype = native?.doctype || (row.document_type === 'growth_daily_log' ? 'Production Run' : '')
  const doc = native?.doc || {}
  const kind = row.document_type === 'sales_payment' ? 'payment' : activityKind(doctype, doc)
  const base = native ? toEvent(kind, doc) : null
  const tags = row.activity_tags || []
  return {
    key: row.activity_ref, kind, doctype, name: doc.name || '', date, doc,
    customer: base?.customer || '', customerName: base?.customerName || '',
    text: row.headline || row.title, detail: tags.length ? tags.join(' · ') : base?.detail || '',
    amount: native === row.native_document ? row.belt_amount ?? null
      : native?.doctype === row.native_document?.doctype ? null : base?.amount ?? null,
    tone: tags.length ? 'done' : base?.tone || 'info', note: tags.join(' · ') || base?.note || row.tag_label || row.title,
    tag2: null, partyPage: base?.partyPage || null, searchText: row.headline || row.title,
    at: siteTime(row.recorded_at), late,
    version: row.action === 'cancelled' ? '作废' : row.action === 'amended' || row.action === 'field_changed' ? '更正' : '登记',
    facts: row.facts_tables || [], sourceKeys: row.source_keys || [],
  }
}

/** 某一天的动态读报表 Company Activity（视图目录 messages.patrol 登记的来源，总管照同一份取数；页面取数合同，#4271）。
 * 报表一次回全天，当天和补记按行里的 late 分两组。缓存按账号和日期隔离，只保留在内存，30 秒内不重读（和原来一样）。 */
export function useDayActivity(day: string, { immediate = true } = {}) {
  const resource = useReadResource<ReportReply<ActivityRow>>({
    key: liveResourceKey('company-activity', { day }), enabled: immediate, background: true,
    readOptions: { ttlMs: 30_000 },
    fetcher: async () => {
      const { report, filters } = viewSourceCall('messages.patrol', 'activity', { day })
      return call<ReportReply<ActivityRow>>('frappe.desk.query_report.run', { report_name: report, filters: JSON.stringify(filters) })
    },
  })
  const map = (row: ActivityRow, late: boolean) => ({
    ...projectedEvent(row, late),
    related: row.related_documents?.map((native) => projectedEvent(row, late, native)),
  })
  const rows = computed(() => resource.data.value?.result || [])
  const events = computed(() => rows.value.filter((row) => !row.late).map((row) => map(row, false)))
  const lateEvents = computed(() => rows.value.filter((row) => row.late).map((row) => map(row, true)))
  const read = reactive({
    data: resource.data, loading: resource.initialLoading,
    error: computed(() => resource.error.value || resource.data.value?.message || null),
    reload: resource.refresh,
  })
  return { reads: [read], events, lateEvents }
}

/** “打开这张单”：去对应模块页并对准这张单（各页自己认的地址参数），不写单号。 */
export function docPage(event: Pick<ActivityEvent, 'doctype' | 'name' | 'date' | 'customer'> & { kind?: string }): { path: string; query?: Record<string, string> } | null {
  const year = String(event.date || '').slice(0, 4)
  switch (event.doctype) {
    case 'Sales Invoice':
    case 'Delivery Note':
      return { path: '/sales', query: { year, ...(event.customer ? { customer: event.customer } : {}), day: event.date } }
    case 'Payment Entry':
      return event.kind === 'supplierPayment'
        ? { path: '/procurement', query: { section: 'payments', year, sel: `Payment Entry:${event.name}` } }
        : { path: '/sales', query: { year, ...(event.customer ? { customer: event.customer } : {}), day: event.date } }
    case 'Purchase Invoice':
    case 'Purchase Order':
    case 'Purchase Receipt':
      return { path: '/procurement', query: { year, sel: `${event.doctype}:${event.name}` } }
    case 'VAT Invoice':
      return event.kind === 'vatIn'
        ? { path: '/procurement/invoices', query: { year, sel: event.name } }
        : { path: '/sales/invoices', query: { year } }
    case 'Subcontracting Order':
    case 'Subcontracting Receipt':
    case 'Stock Entry':
    case 'Stock Reconciliation':
      return { path: '/inventory/stock' }
    case 'Production Run':
      return { path: '/growth/current', query: { filter: 'all', ...(event.name ? { run: event.name } : {}) } }
    case 'Processing Task':
      return { path: '/processing' }
    default:
      return null
  }
}

/** 客户端里能直接对准这一张单的页面（打开就选中它）；只能筛到那一天或那一类的不算，回 null。
 * 待办的“打开原单据”和全站单据卡共用（#4009）：能对准的去自己的页面，其余在原地弹单据卡。 */
export function pinpointPage(doctype: string, name: string, value: Record<string, unknown>) {
  const page = docPage({
    doctype,
    name,
    date: String(value.posting_date || value.transaction_date || value.invoice_date || ''),
    customer: String(value.customer || (value.party_type === 'Customer' ? value.party : '') || ''),
    kind: value.party_type === 'Supplier' ? 'supplierPayment' : value.direction === '进项' ? 'vatIn' : '',
  })
  return page?.query?.sel || page?.query?.run ? page : null
}

/** 更正的是哪张旧单：读原单，按说法模板说成“11-08 销售 1,000 片…”，不写单号。 */
export function useAmendedOriginal(doctype: string, name: string) {
  return useDoc<Record<string, any>>({
    doctype, name,
  })
}
export function sayOriginal(event: ActivityEvent, doc: Record<string, any>) {
  if (event.kind === 'inventoryAction') return String(doc.posting_date || '')
  return sayRelated(activityKind(event.doctype, doc), doc)
}

export interface VersionRow { name: string; owner: string; creation: string; data: string }
export interface CommentRow { name: string; comment_email: string | null; comment_by: string | null; creation: string; content: string | null }

/** 这张单谁改过、改了什么（ERPNext 自带修改记录）。 */
export function useDocVersions(doctype: string, name: string) {
  return useList<VersionRow>({
    doctype: 'Version', fields: ['name', 'owner', 'creation', 'data'],
    filters: { ref_doctype: doctype, docname: name }, orderBy: 'creation desc', limit: 20,
    cacheKey: ['desktop-company-activity-versions', doctype, name],
  })
}

/** 这张单上的评论（为什么改、读单留的话）。 */
export function useDocComments(doctype: string, name: string) {
  return useList<CommentRow>({
    doctype: 'Comment', fields: ['name', 'comment_email', 'comment_by', 'creation', 'content'],
    filters: { reference_doctype: doctype, reference_name: name, comment_type: 'Comment' }, orderBy: 'creation desc', limit: 20,
    cacheKey: ['desktop-company-activity-comments', doctype, name],
  })
}

/** 修改记录里改了哪几栏：自带 Version.data 的 changed 是 [栏, 旧值, 新值]；明细表改的行在 row_changed、加的删的在 added／removed。
 * 系统栏（修改时间这类）和内部编号栏不列。 */
export function versionChanges(row: VersionRow, doctype = ''): { field: string; label: string; from: string; to: string }[] {
  try {
    const data = JSON.parse(row.data || '{}') as {
      changed?: [string, unknown, unknown][]
      row_changed?: [string, number, string, [string, unknown, unknown][]][]
      added?: [string, unknown][]
      removed?: [string, unknown][]
    }
    const real = (data.changed || [])
      .filter(([field, from, to]) => !SYSTEM_FIELDS.has(field) && !isHiddenField(COLUMN_DICTIONARY, field) && !sameValue(from, to))
    // 有中文栏名的一栏一栏写“从什么改成什么”；没有中文名的（ERPNext 自带栏本站是英文）只记个数，不把程序栏名摆上页面。
    // 状态栏的值是 ERPNext 自带的英文（Draft、Return、Cancelled……）：走全站那一份状态中文对照。
    const say = (field: string, value: unknown) => (STATUS_FIELDS.has(field) && (typeof value === 'string' || typeof value === 'number')
      ? sayStatus(value) || sayValue(value) : sayValue(value))
    const named = real.map(([field, from, to]) => ({ field, label: fieldLabel(doctype, field), from: say(field, from), to: say(field, to) }))
      .filter((change) => change.label !== change.field)
    const others = real.length - named.length
    const rows = (data.row_changed || []).length + (data.added || []).length + (data.removed || []).length
    return [
      ...named,
      ...(rows ? [{ field: '', label: '明细', from: '', to: `改了 ${rows} 行` }] : []),
      ...(others ? [{ field: '', label: '其他', from: '', to: `${others} 处系统栏` }] : []),
    ]
  } catch {
    return []
  }
}

const STATUS_FIELDS = new Set(['status', 'docstatus'])
const SYSTEM_FIELDS = new Set(['modified', 'modified_by', 'creation', 'owner', 'idx', '_user_tags', '_comments', '_assign', '_liked_by'])

/** 栏名说成中文：先看这类单据挂待办时登记的中文栏名，再看列名字典；都没有才写原名（ERPNext 自带栏名本站是英文，没有中文）。 */
export function fieldLabel(doctype: string, field: string) {
  const own = DOCUMENT_FIELDS[doctype]?.find(([name]) => name === field)?.[1]
    || DOCUMENT_DETAIL_FIELDS[doctype]?.find(([name]) => name === field)?.[1]
  return own || fieldEntry(COLUMN_DICTIONARY, field)?.entry.label || field
}

/** 0、空、没填算一样；“0:00:00”和“00:00:00”这类只差补零的时刻算一样。 */
function sameValue(from: unknown, to: unknown) {
  const norm = (value: unknown) => {
    const text = value === null || value === undefined ? '' : String(value).trim()
    if (text === '' || /^0+(?:\.0+)?$/.test(text)) return ''
    return /^\d{1,2}:\d{2}(?::\d{2})?/.test(text) ? text.replace(/^(\d):/, '0$1:') : text
  }
  return norm(from) === norm(to)
}

function sayValue(value: unknown) {
  const text = value === null || value === undefined || value === '' ? '空' : String(value)
  return text.length > 30 ? `${text.slice(0, 30)}…` : text
}

// ---- 记录：值班台交过的结果（筛选的结果标记写在登记 messages.patrol.records 里）----
const OUTCOMES: Record<string, { label: string; tone: DocEvent['tone'] }> = {
  done: { label: '已办结', tone: 'done' },
  not_needed: { label: '已不需要', tone: 'info' },
  shelved: { label: '先放着', tone: 'watch' },
  dev: { label: '交开发', tone: 'notice' },
}

export interface DutyRecord {
  name: string
  todo: string
  at: string
  outcome: { label: string; tone: DocEvent['tone'] }
  summary: string
  text: string
}

function decode(value: string) {
  const area = document.createElement('textarea')
  area.innerHTML = value
  return area.value
}

function plainText(html: string) {
  return decode(html.replace(/<br\s*\/?>|<\/(?:p|div|li)>/gi, '\n').replace(/<[^>]*>/g, '')).trim()
}

/** 值班台交过的结果，最新的在前；一次读 limit 条，往前翻就加大 limit（页面用 useScopedRead 按条数重建）。 */
export function useDutyRecords(limit: number) {
  // 照登记读（页面取数合同 #4271，公司动态 records）；条数随“再看更早的”加大，第一页就是登记的 60 条。
  const { doctype, fields, filters, orderBy } = viewListCall('messages.patrol', 'records')
  const read = useList<CommentRow & { reference_name: string }>({
    doctype, fields: fields as never, filters: filters as never,
    orderBy,
    limit,
    cacheKey: ['desktop-company-duty-records', limit],
  })
  const records = computed<DutyRecord[]>(() => (read.data || []).map((row) => {
    const content = String(row.content || '')
    const meta = dutyCommentMeta(content) || {}
    const outcome = OUTCOMES[String(meta.outcome || '')] || { label: '值班结果', tone: 'info' as const }
    const text = plainText(content).replace(/^值班台结果：/, '')
    return {
      name: row.name, todo: row.reference_name, at: String(meta.at || row.creation || ''), outcome,
      summary: String(meta.summary || text.split('\n')[0] || ''), text,
    }
  }))
  return { read, records }
}

/** 记录挂的那条待办：说明第一行就是这件事（如“群消息待审：某群 客户对账”）。 */
export function useRecordTodo(name: string) {
  return useList<{ name: string; description: string | null; reference_type: string | null; reference_name: string | null; status: string }>({
    doctype: 'ToDo', fields: ['name', 'description', 'reference_type', 'reference_name', 'status'],
    filters: { name }, limit: 1, cacheKey: ['desktop-company-duty-record-todo', name],
  })
}

/** 读单、值班台写的说明给人看：一行一行过共用去杂字（documents.ts 的 humanRemarks），内部单号、来源标记、程序代号不上页面。 */
export function eventPlainText(html: string | null | undefined) {
  return plainText(String(html || '')).split('\n').map((line) => humanRemarks(line)).filter(Boolean).join('\n')
}
