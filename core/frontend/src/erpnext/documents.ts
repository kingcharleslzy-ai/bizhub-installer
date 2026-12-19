import { computed, effectScope, getCurrentInstance, onMounted, onScopeDispose, reactive, ref, shallowRef, watch } from 'vue'
import { call, frappeRequest, useCall, useDoc, useList, type UseListOptions } from 'frappe-ui'
import { ERPNEXT_WEB_ORIGIN, PUBLIC_SITE_HOSTNAME } from '@bizhub-desktop-profile/routes'
import { SALES_DISPLAY_CONFIG, ATTACHMENT_TAG_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { deskUrl } from '@bizhub-shared/deskUrl'
import { documentFileOptions, type DocumentFile as BaseDocumentFile, type DocumentFileView as FileView } from '@bizhub-shared/mediaDelivery'
import type { ProtectedMediaLoader } from '@bizhub-shared/composables/useProtectedMedia'
import { siteDateFormatter } from '@bizhub-shared/presentationText'
import { displayBusinessNoteItems } from '@/utils/businessText'
import { fmtMonthDay } from '@/utils/salesDisplay'
import { erpnextBoot, erpnextSessionState, ensureErpnextSession } from './session'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import type { ViewSourceValue } from '@/profileContract'

/** ERPNext 评论和待办属性里的结构化资料。 */
export function markedJson(content: string, marker: RegExp): Record<string, any> | null {
  const match = marker.exec(content)
  if (!match) return null
  const raw = new DOMParser().parseFromString(match[1] || '', 'text/html').documentElement.textContent || ''
  try {
    return JSON.parse(raw)
  } catch {
    // 旧版时间线把正文的 Markdown 转义也加在了标签属性上。
    try {
      return JSON.parse(raw.replace(/\\([\\`*_])/g, '$1'))
    } catch {
      return null
    }
  }
}

// 按范围读一份（各页共用）：地址范围改变时重建这一份资源，每个范围用自己的缓存键。登录就绪后才读。
export function useScopedRead<T>(scopeKey: () => string, create: () => T) {
  const read = shallowRef<T>()
  // 已就绪的读取范围也会嵌套创建资源，此时沿用外层会话。
  if (getCurrentInstance()) onMounted(() => { void ensureErpnextSession() })
  watch([erpnextSessionState, scopeKey], ([state], _, onCleanup) => {
    if (state !== 'ready') return
    const scope = effectScope()
    read.value = scope.run(create)
    onCleanup(() => scope.stop())
  }, { immediate: true })
  return read
}

export type ReportReply<T> = {
  result?: T[]
  message?: string | null
  report_summary?: { label: string; value: number }[]
  prepared_report?: boolean
  /** 预先算好的那一份（ERPNext 自带 Prepared Report）：算完的时间是站点时区的“年-月-日 时:分:秒”。 */
  doc?: { name: string; status: string; report_end_time?: string | null; creation?: string } | null
  error?: string | null
}
type ReportParams = { report_name: string; filters: string; ignore_prepared_report?: number }

// 预先算好的结果超过这么久就在后台重算（扩展包每 5 分钟也给在用的人重算一次，同一个口径）。
const FRESH_SECONDS = 5 * 60
const POLL_MS = 2000
// 自带后台报表的超时是 25 分钟，过了还没算完就不再等。
const GIVE_UP_MS = 26 * 60 * 1000

/** 站点时区的“年-月-日 时:分:秒”离现在多少秒。 */
function siteAgeSeconds(stamp: string) {
  let now: string
  try {
    now = new Intl.DateTimeFormat('sv-SE', {
      timeZone: erpnextBoot.value?.time_zone || undefined,
      year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23',
    }).format(new Date())
  } catch {
    return Infinity
  }
  const at = (value: string) => Date.parse(`${value.slice(0, 19).replace(' ', 'T')}Z`)
  const age = (at(now) - at(stamp)) / 1000
  return Number.isFinite(age) ? age : Infinity
}

/** 预先算好的报表算完多久了，给页面一句话：“刚算的”“12 分钟前算的”“3 小时前算的”，再久写日子。 */
export function preparedAgoText(stamp: string | null | undefined) {
  if (!stamp) return ''
  const age = siteAgeSeconds(stamp)
  if (!Number.isFinite(age)) return ''
  if (age < 60) return '刚算的'
  if (age < 3600) return `${Math.floor(age / 60)} 分钟前算的`
  if (age < 86400) return `${Math.floor(age / 3600)} 小时前算的`
  return `${stamp.slice(5, 10)} 算的`
}

/** 读 ERPNext 报表的唯一入口：筛选默认带当前公司。
 * 报表开了 ERPNext 自带的“预先生成报表”（扩展包的慢报表都开了）就只读后台算好的结果：
 * - 有结果就直接摆；结果旧了（超过 5 分钟）照样先摆，同时后台重算，算完自动换上新的；
 * - 还没有结果时页面拿到的是空（data 为 null），`preparing` 为真，页面显示“正在算”，后台算好自动读回。
 * - 刚办完事要马上看新数：页面照常调 `reload()`（或 `refresh()`），预先生成的报表会后台立刻重算，算完自动换上。
 * - 页面用 ReadBlock 包着它，“正在算”和“几分钟前算的”由 ReadBlock 统一说，页面不用自己写。
 * 没开的报表照旧当场算；后台排不上（没有排队权限）的改当场算（自带的 ignore_prepared_report）。 */
export function useReport<R = ReportReply<Record<string, unknown>>>(
  report: string,
  filters: () => Record<string, unknown>,
  options: {
    cacheKey?: (string | number | boolean | null | undefined)[]
    immediate?: boolean
    refetch?: boolean
    transform?: (data: R) => R
    onSuccess?: (data: R) => void
  } = {},
) {
  const { transform, onSuccess, ...rest } = options
  const preparing = ref(false)
  const preparedAt = ref<string | null>(null)
  const preparedError = ref<string | null>(null)
  const liveOnly = ref(false)
  const reportFilters = () => JSON.stringify({ company: erpnextBoot.value?.default_company || '', ...filters() })
  let waiting: string | null = null
  let timer: ReturnType<typeof setTimeout> | undefined

  const queued = (filtersJson: string) => call<{ name: string }[]>(
    'frappe.core.doctype.prepared_report.prepared_report.get_reports_in_queued_state',
    { report_name: report, filters: filtersJson },
  )

  // 排一次后台计算（同一个人同一种查法已经在排就不重复排），然后等它算完再读一次。
  async function prepare(filtersJson: string) {
    if (waiting === filtersJson) return
    waiting = filtersJson
    preparing.value = true
    try {
      if (!(await queued(filtersJson)).length) {
        await call('frappe.core.doctype.prepared_report.prepared_report.make_prepared_report', {
          report_name: report, filters: filtersJson,
        })
      }
    } catch {
      // 后台排不上（比如没有排队权限）：这一页改成当场算，不让页面一直空着。
      waiting = null
      preparing.value = false
      liveOnly.value = true
      void baseReload()
      return
    }
    const started = Date.now()
    const poll = async () => {
      if (waiting !== filtersJson) return
      let pending = true
      try {
        pending = (await queued(filtersJson)).length > 0
      } catch {
        pending = Date.now() - started < GIVE_UP_MS
      }
      if (waiting !== filtersJson) return
      if (pending && Date.now() - started < GIVE_UP_MS) {
        timer = setTimeout(poll, POLL_MS)
        return
      }
      waiting = null
      preparing.value = false
      void baseReload()
    }
    timer = setTimeout(poll, POLL_MS)
  }

  // 自带回复的原样（transform 之前），用它看是不是预先算好的、算完多久了。
  let lastReply: ReportReply<unknown> | null = null
  const read = useCall<R, ReportParams>({
    url: '/api/v2/method/frappe.desk.query_report.run',
    method: 'GET',
    params: () => ({
      report_name: report,
      filters: reportFilters(),
      ...(liveOnly.value ? { ignore_prepared_report: 1 } : {}),
    }),
    ...rest,
    transform: (data) => {
      lastReply = data as ReportReply<unknown> | null
      // 预先生成的报表还没有结果：当作“还没读到”，页面不把它当成空表。
      const value = (lastReply?.prepared_report && !lastReply.result ? null : data) as R
      return transform ? transform(value) : value
    },
    onSuccess: (data) => {
      const raw = lastReply
      if (raw?.prepared_report) {
        const stamp = raw.doc?.report_end_time || raw.doc?.creation || null
        preparedAt.value = stamp
        preparedError.value = raw.error || null
        if (!stamp || siteAgeSeconds(stamp) > FRESH_SECONDS) void prepare(reportFilters())
      } else {
        preparedAt.value = null
        preparedError.value = null
      }
      onSuccess?.(data)
    },
  })

  onScopeDispose(() => {
    waiting = null
    if (timer) clearTimeout(timer)
  })
  const baseReload = read.reload

  // read 是 reactive，挂上去的 ref 读的时候自动拆开：页面里直接写 read.preparing。
  return Object.assign(read, {
    preparing,
    preparedAt,
    preparedError,
    /** 后台立刻重算一次（办完事要马上看新数时用）；没开预先生成的报表就是当场重读。 */
    refresh: () => (lastReply?.prepared_report ? prepare(reportFilters()) : baseReload()),
    // 页面办完事调 reload：预先生成的报表后台立刻重算（旧数先留着，算完换上），别的照常重读。
    reload: () => (lastReply?.prepared_report ? prepare(reportFilters()) : baseReload()),
  }) as unknown as typeof read & {
    preparing: boolean
    preparedAt: string | null
    preparedError: string | null
    refresh: () => Promise<unknown>
  }
}

// 原有入口的地址来源由调用方指定，路径和单号编码只处理一次。
export function deskDocument(doctype: string, name = 'new', location: 'profile' | 'relative' | 'site' | 'desk' = 'site') {
  if (location === 'desk') return deskUrl(doctype, name)
  const path = deskUrl(doctype, name)
  if (location === 'relative') return path
  if (location === 'profile') {
    return ERPNEXT_WEB_ORIGIN ? new URL(path, ERPNEXT_WEB_ORIGIN).href : path
  }
  return deskSiteUrl(path)
}

/** ERPNext 自带后台在哪个网址：正式站后台在自己的域名下，其余（测试站、副本、本机）和页面同一网址。 */
export function deskSiteUrl(path = '/desk') {
  const origin = import.meta.env.VITE_ERPNEXT_WEB_ORIGIN
    || (window.location.hostname === PUBLIC_SITE_HOSTNAME && ERPNEXT_WEB_ORIGIN) || window.location.origin
  return new URL(path, origin).href
}

/** 按 ERPNext 站点时区取日期。 */
export function siteToday() {
  return siteDateFormatter(erpnextBoot.value?.time_zone || 'Asia/Shanghai').format(new Date())
}

export const thisYear = () => Number(siteToday().slice(0, 4))
export const sayDay = (date: string) => date ? (date.slice(0, 4) === String(thisYear()) ? fmtMonthDay(date) : date) : '未记录'

// 日期写“月-日”，不是今年的才带年份。
export function shortDate(value?: string | null) {
  if (!value) return '—'
  const text = String(value).slice(0, 10)
  return text.slice(0, 4) === String(thisYear()) ? text.slice(5) : text
}

// ---- 给人看的说明、备注去杂字：全站只这一份（销售、采购、库存、生长、加工、公司动态、消息都调它） ----
// 去掉的东西：①读单和搬迁写进备注的机器标记“英文名=值”（source_image_id=…、lift_date=…）；
// ②“BizHub 来源：…”出处；③ERPNext 内部单号（ACC-SINV-YYYY-NNNNN、MAT-DN-…、PUR-ORD-…、PROD-RUN-… 这类）；
// ④内部表名、消息号、计划号（wechat:123、来源消息 123、计划-12…）。
// 人话里的外部号（顺丰单号 SF…、税票号、客户订单号）留着。老记法里的代码先经 businessText 的说法表翻成中文。
const MACHINE_MARK = /\b[a-z][a-z0-9_]*\s*=\s*[^\s，,；;]*/gi
const INTERNAL_DOC_NO = /\b[A-Z]{2,6}(?:-[A-Z]{2,6}){0,2}-(?:\d{4}-)?\d{2,}(?:-\d+)?\b/g
const INTERNAL_REFS: [RegExp, string][] = [
  [/(?:旧入库事件|流水)（号[^）]*）\[[^\]]*\][，。]?/g, ''],
  [/(?:来源消息|微信消息|消息编号|消息号|入库凭证|记录|单号)\s*[:：]?\s*\d+\b(?![-./]\d)/g, ''],
  [/计划-\d+(?:-[^\s、，；。]+)?/g, ''],
  // 括号里写的系统出处散列，比如“（来源 6eac12…）”。
  [/[（(]\s*来源\s*[:：]?\s*[0-9a-f]{6,}[^）)]*[）)]/gi, ''],
  [/\b(?:BOS-INV-[a-f0-9]+(?::\S+)?|(?:wechat|msg|review|event_id|growth_runs_v2|growth_stage_events_v2):\d+)\b/gi, ''],
  // 来源表名这类内部键（全小写、带下划线，可带“:编号”）。
  [/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+(?::\d+)?\b/g, ''],
]

function cleanPart(part: string) {
  let text = part.replace(MACHINE_MARK, '').replace(INTERNAL_DOC_NO, '')
  for (const pattern of SALES_DISPLAY_CONFIG.internalRefPatterns) text = text.replace(pattern, '')
  for (const [pattern, to] of INTERNAL_REFS) text = text.replace(pattern, to)
  return text
    .replace(/[（(]\s*[)）]/g, '')
    // 去掉单号后“C708 MAT-STE-…、C836 …”会剩“C708 、C836 ”：顿号逗号前的空格一并去掉。
    .replace(/\s+(?=[·、，,；;。])/g, '')
    .replace(/\s*[·、，,:：]\s*(?=[·、，,；;]|$)/g, '')
    .replace(/^[\s·、，,:：]+/, '')
    .replace(/\s+/g, ' ')
    .trim()
}

/** 备注、说明给人看：一段话进来，去掉机器标记、内部单号、出处，几小段用“；”连起来；什么都不剩就回空。 */
export function humanRemarks(value?: string | null): string {
  const html = String(value || '').replace(/<br\s*\/?>/gi, '\n').replace(/<\/(?:p|div|li)>/gi, '\n').replace(/<[^>]*>/g, '')
  if (!html.trim()) return ''
  const seen = new Set<string>()
  // 先移除追踪字段，再交给按句去杂的旧入口，以免同一句里的人工备注也被整句丢掉。
  const remarks = html
    .replace(/BizHub\s*来源\s*[:：][^；;\n。]*/gi, '')
    .replace(/_*business_agent_关联上下文/gi, '补充文字')
    .replace(/(?:_*business_agent_[\w.-]+|bizhub_source[\w.-]*|manual_fix_[\w.-]+|source_message_id)(?:\s*[:=：]\s*[\w:.,@/\-[\]]+)?/gi, '')
    .replace(/\bopening:[\w:./@-]+|\bentries\[\d+\](?:[.\w[\]]+)?(?:\s*=\s*[^\s；;，。]+)?/gi, '')
  return displayBusinessNoteItems(remarks, 50)
    .flatMap((item) => item.split(/[；;\n]/))
    .map(cleanPart)
    .filter((part) => part && !seen.has(part) && seen.add(part))
    .join('；')
}

/** 这类单据最早一张在哪一年：年份分段只列有数据的年（老系统也没有更早的，11-30 查过，不写“在老系统”）。 */
export function useEarliestYear(doctype: string, dateField = 'posting_date', filters: Record<string, unknown> = {}) {
  const read = useScopedRead(() => doctype, () => useList<Record<string, string>>({
    doctype, fields: [dateField], filters: { ...filters, [dateField]: ['is', 'set'] } as never,
    orderBy: `${dateField} asc`, limit: 1, cacheKey: ['desktop-earliest-year', doctype, dateField, JSON.stringify(filters)],
  }))
  return computed(() => {
    const value = read.value?.data?.[0]?.[dateField]
    return value ? Number(String(value).slice(0, 4)) : null
  })
}

export function ledgerYears(current: number, earliest: number | null, selected: number) {
  const first = Math.min(earliest || current, selected)
  const last = Math.max(current, selected)
  return Array.from({ length: last - first + 1 }, (_, index) => last - index)
}

/** “今年／去年／更早”三段年份滑块，只留有数据的段（earliest 还没读到时三段都给）。 */
export function recentYearTabs(current: number, earliest: number | null) {
  const tabs = [{ key: String(current), label: '今年' }]
  if (earliest === null || earliest <= current - 1) tabs.push({ key: String(current - 1), label: '去年' })
  if (earliest === null || earliest <= current - 2) tabs.push({ key: 'earlier', label: '更早' })
  return tabs
}

// ---- ERPNext 自带单据状态的中文说法：全站只这一份，页面显示 status、docstatus 都走它 ----
const STATUS_WORDS: Record<string, string> = {
  Draft: '草稿', Submitted: '已提交', Cancelled: '已作废', Paid: '已收清', Unpaid: '未收', 'Partly Paid': '部分已收',
  Overdue: '逾期', 'Partly Paid and Discounted': '部分已收', 'Unpaid and Discounted': '未收', 'Overdue and Discounted': '逾期',
  Return: '退货', 'Credit Note Issued': '已开红字', 'Debit Note Issued': '已开红字', 'Internal Transfer': '内部调拨',
  'To Bill': '待开票', 'To Deliver': '待发货', 'To Deliver and Bill': '待发货、待开票', 'To Receive': '待到货',
  'To Receive and Bill': '待到货、待开票', Completed: '已完成', Closed: '已关闭', 'On Hold': '暂停', Delivered: '已发货',
  Open: '开着', Replied: '已回复', Linked: '已入账', Pending: '待办', Expired: '已过期', Stopped: '已停',
  'Not Delivered': '没发货', 'Partly Delivered': '部分发货', 'Fully Delivered': '已发完', 'Not Billed': '没开票',
  'Partly Billed': '部分开票', 'Fully Billed': '已开完票', 'Not Received': '没到货', 'Partly Received': '部分到货',
  Received: '已收到', Queued: '排队中', Started: '在算', Error: '出错',
  // 库存凭证类型（ERPNext 自带的几种）
  'Material Transfer': '库存移动', 'Material Issue': '出库', 'Material Receipt': '入库', 'Material Transfer for Manufacture': '生产领料',
  'Material Consumption for Manufacture': '生产耗用', Manufacture: '生产入库', Repack: '改包装', 'Send to Subcontractor': '发给加工方',
  Disassemble: '拆件', 'Send to Warehouse': '调拨发出', 'Receive at Warehouse': '调拨入库', Subcontract: '委外加工',
  'Opening Stock': '期初库存', 'Stock Reconciliation': '库存盘点',
  // 往来方类型、收付方向与关联单据类型
  Customer: '客户', Supplier: '供应商', Employee: '员工', Shareholder: '股东',
  Receive: '收款', Pay: '付款', Yes: '是', No: '否',
  Company: '公司', Individual: '个人', Partnership: '合伙',
  'Sales Invoice': '销售单', 'Sales Order': '销售订单', 'Delivery Note': '发货单',
  'Purchase Invoice': '采购应付单', 'Purchase Order': '采购订单', 'Purchase Receipt': '采购收货单',
  'Payment Entry': '收付款', 'Stock Entry': '库存凭证', 'Subcontracting Order': '委外订单',
  'Subcontracting Receipt': '委外收货', 'VAT Invoice': '增值税发票',
  // 日记账凭证类型
  'Journal Entry': '记账凭证', 'Opening Entry': '期初凭证', 'Bank Entry': '银行凭证', 'Cash Entry': '现金凭证',
  'Credit Card Entry': '银行卡凭证', 'Debit Note': '借项通知单', 'Credit Note': '贷项通知单', 'Contra Entry': '内部转账',
  'Excise Entry': '税费凭证', 'Write Off Entry': '核销凭证', 'Depreciation Entry': '折旧凭证',
  'Exchange Rate Revaluation': '汇兑重估', 'Exchange Gain Or Loss': '汇兑损益',
  'Deferred Revenue': '递延收入', 'Deferred Expense': '递延费用', 'Inter Company Journal Entry': '关联公司凭证',
  // 委外、运单、开票预期、质检
  'Partially Received': '部分收回', 'Material Transferred': '已发料', 'Partial Material Transferred': '部分发料',
  Goods: '货物', Documents: '文件', Booked: '已下单', 'In Progress': '运输中', Returned: '已退回', Lost: '丢件', SF: '顺丰',
  unknown: '不确定', expected: '会开票', not_available: '不开票',
  Accepted: '合格', Rejected: '不合格', Incoming: '来料检验', Outgoing: '出货检验', 'In Process': '过程检验',
}
const DOCSTATUS_WORDS = ['草稿', '已提交', '已作废']

/** 单据状态说成中文（ERPNext 自带的英文状态，或 docstatus 0/1/2）；本来就是中文或认不出的照原样。 */
export function sayStatus(status?: string | number | null): string {
  if (status === null || status === undefined || status === '') return ''
  if (typeof status === 'number') return DOCSTATUS_WORDS[status] || ''
  return STATUS_WORDS[status] || status
}

/** 账号说成人（各页共用：待办派给谁、评论谁写的、单据谁记谁改）：读 ERPNext 用户的全名（读单、值班台这类服务账号的全名就是“读单”“值班台”）；自带管理员说“系统”。 */
export function usePeople(emails: () => string[]) {
  const read = useList<{ name: string; full_name: string | null }>({
    doctype: 'User', fields: ['name', 'full_name'],
    filters: () => ({ name: ['in', emails().length ? emails() : ['']] }) as never,
    limit: 200,
    cacheKey: ['desktop-people', ...emails()],
  })
  const names = computed(() => new Map((read.data || []).map((row) => [row.name, row.full_name || ''])))
  const say = (email?: string | null) => {
    const value = String(email || '')
    if (!value) return '—'
    if (value === 'Administrator') return '系统'
    return names.value.get(value) || value.split('@')[0] || value
  }
  return { read, say }
}

export function useDesktopList<T>(options: UseListOptions<T>) {
  const read = useList<T>({ ...options, immediate: false, refetch: false })
  onMounted(async () => {
    if (await ensureErpnextSession() === 'ready') await read.reload()
  })
  return read
}

export function useDocument<T>(doctype: string, name: string) {
  return useDoc<T>({ doctype, name, url: `/api/v2/document/${doctype}/${encodeURIComponent(name)}`, immediate: false })
}

export type DocumentFile = BaseDocumentFile & {
  thumbnail_url?: string | null; content_hash?: string | null; _user_tags?: string | null; folder?: string | null
}
export type DocumentFileView = Exclude<FileView, 'web'>

export function fileTags(file: Pick<DocumentFile, '_user_tags'>): string[] {
  return (file._user_tags || '').split(',').map(tag => tag.trim()).filter(Boolean)
}

// sourcePrefix：只认来源键以它开头的原件（例如企业配置给的存档来源，排开搬迁留的证据文件）。
export function useDocumentFiles(doctype: string, name?: string, view: DocumentFileView = 'photos', sourcePrefix = '') {
  const read = view === 'procurement' ? useDesktopList : useList
  const base = documentFileOptions(doctype, name, view)
  // 搬迁时把老系统的存档（legacy-….json）挂在单据上，那不是原图原件，各页都不列。
  const options = {
    ...base, fields: [...base.fields, 'thumbnail_url', 'content_hash', '_user_tags', 'folder'] as (keyof DocumentFile)[],
    filters: { ...base.filters, is_folder: 0, file_name: ['not like', 'legacy-%.json'], file_url: ['not like', '%-source-file.json'] },
  }
  return read<DocumentFile>(sourcePrefix ? {
    ...options, filters: { ...options.filters, bizhub_source_key: ['like', `${sourcePrefix}%`] },
    cacheKey: [...options.cacheKey, sourcePrefix],
  } : options)
}

export function fileHref(file: DocumentFile) {
  return /^\/(?:private\/)?files\//.test(file.file_url) ? file.file_url : undefined
}

const THUMBNAIL_METHOD = '/api/method/bizhub_erp.files.thumbnail?'
const THUMBNAIL_IMAGE = /\.(?:avif|bmp|gif|heic|heif|jpe?g|png|tiff?|webp)$/i

export function thumbHref(file: DocumentFile) {
  if (!fileHref(file) || !THUMBNAIL_IMAGE.test(file.file_name)) return undefined
  const saved = file.thumbnail_url
  if (saved?.startsWith(THUMBNAIL_METHOD)
    && new URLSearchParams(saved.slice(THUMBNAIL_METHOD.length)).get('file') === file.name) return saved
  return `${THUMBNAIL_METHOD}file=${encodeURIComponent(file.name)}`
}

const FILE_CACHE_LIMIT = 64 * 1024 * 1024
const fileBlobs = new Map<string, Blob>()
let fileCacheBytes = 0

watch(erpnextBoot, () => {
  fileBlobs.clear()
  fileCacheBytes = 0
}, { flush: 'sync' })

export const erpnextFileLoader: ProtectedMediaLoader = async (source, { signal }) => {
  const session = erpnextBoot.value
  const previewResized = source.startsWith(THUMBNAIL_METHOD)
  const cacheable = session && (previewResized || /^\/(?:private\/)?files\//.test(source))
  const cached = cacheable ? fileBlobs.get(source) : undefined
  signal.throwIfAborted()
  if (cached) {
    fileBlobs.delete(source)
    fileBlobs.set(source, cached)
    return { blob: cached, previewResized }
  }
  const response = await fetch(source, { credentials: 'same-origin', signal })
  if (!response.ok) throw new Error('原件没读到')
  const blob = await response.blob()
  signal.throwIfAborted()
  if (cacheable && erpnextBoot.value === session && blob.type.startsWith('image/') && blob.size <= FILE_CACHE_LIMIT) {
    // Keep bytes only. Each viewer creates and revokes its own object URL.
    fileCacheBytes -= fileBlobs.get(source)?.size || 0
    fileBlobs.delete(source)
    fileBlobs.set(source, blob)
    fileCacheBytes += blob.size
    for (const [oldest, oldBlob] of fileBlobs) {
      if (fileCacheBytes <= FILE_CACHE_LIMIT && fileBlobs.size <= 64) break
      fileBlobs.delete(oldest)
      fileCacheBytes -= oldBlob.size
    }
  }
  return { blob, previewResized }
}

const IMAGE_ATTACHMENT_NAME = /\.(?:avif|bmp|gif|heic|heif|jpe?g|png|svg|tiff?|webp)$/i
const ARCHIVE_FILE_PREFIX = /^seq\d+_[a-z0-9]+_/i
const MACHINE_PHOTO_NAME = /^(?:seq\d+_|mmexport|wx_camera|(?:img|dscn?|pxl)[_-]|image(?:[ _-]?\d+)?$)/i
const MACHINE_FILE_STEM = /^(?:\d+|[a-f0-9]{12,}|[a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})$/i

function isLegacyObjectPhoto(file: { file_url?: string }) {
  return Boolean(ATTACHMENT_TAG_CONFIG.legacyObjectPhotoPath && file.file_url?.includes(ATTACHMENT_TAG_CONFIG.legacyObjectPhotoPath))
}

/** 只生成显示用标题，保留存储文件名和下载地址。编号按同类附件在这一组里的顺序。 */
export function withAttachmentTitles<T extends { file_name: string; file_url?: string }>(files: readonly T[]) {
  const attachments = files.map((file) => {
    const name = file.file_name?.trim() || ''
    return { file, name, image: IMAGE_ATTACHMENT_NAME.test(name) }
  })
  const imageCount = attachments.filter(({ image }) => image).length
  let imageIndex = 0
  let documentIndex = 0
  return attachments.map(({ file, name, image }) => {
    const titleName = image ? name : name.replace(ARCHIVE_FILE_PREFIX, '')
    const stem = titleName.replace(/\.[^.]+$/, '')
    // 未带填充符的编码也常有较多大写字母，普通英文名称通常只有单词首字母大写。
    const encoded = /^[a-z0-9+/_-]{20,}={0,2}$/i.test(stem)
      && (/[+/=]/.test(stem) || (/[a-z]/.test(stem) && (stem.match(/[A-Z]/g)?.length ?? 0) >= stem.length / 4))
    const machineName = !stem || MACHINE_FILE_STEM.test(stem) || encoded || (image && MACHINE_PHOTO_NAME.test(stem))
    const index = image ? ++imageIndex : ++documentIndex
    const count = image ? imageCount : files.length - imageCount
    const label = image ? '原图' : '附件'
    if (image && isLegacyObjectPhoto(file)) return { ...file, title: `${ATTACHMENT_TAG_CONFIG.objectPhotoSectionTitle} · ${name}` }
    return { ...file, title: machineName ? (count > 1 ? `${label} ${index}` : label) : titleName }
  })
}

export const BUSINESS_DOCUMENT_PAIRS = [
  { invoice: 'Sales Invoice', movement: 'Delivery Note', movementLink: 'delivery_note', movementLine: 'dn_detail',
    invoiceLink: 'against_sales_invoice', invoiceLine: 'si_detail', oldMovementLine: 'dn_detail',
    status: '已发货', returnStatus: '实物退回，货款冲减' },
  { invoice: 'Purchase Invoice', movement: 'Purchase Receipt', movementLink: 'purchase_receipt', movementLine: 'pr_detail',
    invoiceLink: 'purchase_invoice', invoiceLine: 'purchase_invoice_item', oldMovementLine: 'purchase_receipt_item',
    status: '已到货', returnStatus: '已退给供应方，货款冲减' },
]
type SourceDocument = { name: string; bizhub_source_key?: string; bizhub_source?: string; bizhub_source_message?: string; items?: Record<string, string>[] }
export type OriginalDocument = { doctype: string; name: string; source?: SourceDocument }
const MESSAGE_SOURCE_FIELDS = new Set(['Delivery Note', 'Stock Entry', 'Stock Reconciliation', 'Subcontracting Order', 'Subcontracting Receipt'])
const SOURCE_DOCUMENTS = new Set([
  ...MESSAGE_SOURCE_FIELDS, 'Sales Invoice', 'Sales Order', 'Purchase Invoice', 'Purchase Order', 'Purchase Receipt',
  'Payment Entry', 'VAT Invoice', 'Production Run', 'Processing Task', 'Shipment', 'Journal Entry', 'Customer',
  'Supplier', 'Batch', 'Item', 'Item Group', 'Item Price', 'Warehouse', 'Quality Inspection', 'Note', 'Contact',
  'Workstation', 'Workstation Type', 'Plant Floor', 'Bank Transaction', 'Bank Account', 'Bank', 'UOM', 'Price List',
])

export const NATIVE_MESSAGE_DOCUMENTS = new Set([
  'Delivery Note', 'Sales Invoice', 'Purchase Receipt', 'Purchase Invoice', 'Payment Entry', 'Stock Entry',
])

export function sourceMessageKey(source?: string) {
  if (!source) return
  const wechat = /(?:^wechat(?:_message)?:|:msg:|^opening:wechat_messages:)(\d+)(?:$|:)/.exec(source)
  if (wechat) return `wechat:${wechat[1]}`
  const mail = /(?:^mail(?:_message)?:|:mail:|^opening:mail_messages:)(\d+)(?:$|:)/.exec(source)
  if (mail) return `mail:${mail[1]}`
}

function messageKeys(doc: SourceDocument) {
  const explicit = String(doc.bizhub_source_message || '')
  const direct = /^\d+$/.test(explicit) ? `wechat:${explicit}` : explicit
  return [direct, doc.bizhub_source_key, doc.bizhub_source].flatMap((source) => {
    if (!source) return []
    const message = sourceMessageKey(source)
    if (!message) return [source]
    const [kind, id] = message.split(':')
    return [source, message, `opening:${kind}_messages:${id}`]
  })
}

/** 原单、ERPNext 明确连着的副单、以及消息来源都只走同一个附件列表。 */
export function useOriginalEvidence(primary: OriginalDocument, related: () => OriginalDocument[] = () => [], options: {
  view?: DocumentFileView; sourcePrefix?: string; files?: ReturnType<typeof useDocumentFiles>
  onlyTags?: readonly string[]; imagesOnly?: boolean
} = {}) {
  const direct = options.files ?? useDocumentFiles(primary.doctype, primary.name, options.view, options.sourcePrefix)
  const taggedOnly = options.onlyTags !== undefined
  const pair = BUSINESS_DOCUMENT_PAIRS.find((entry) => [entry.invoice, entry.movement].includes(primary.doctype))
  const inverse = pair ? (primary.doctype === pair.invoice ? pair.movement : pair.invoice) : ''
  const forwardField = pair ? (primary.doctype === pair.invoice ? pair.movementLink : pair.invoiceLink) : ''
  const reverseField = pair ? (primary.doctype === pair.invoice ? pair.invoiceLink : pair.movementLink) : ''
  const inferPair = Boolean(pair && !related().length && !options.sourcePrefix && !taggedOnly)
  const reverse = inferPair ? useCall<{ name: string }[] | { data?: { name: string }[] }, { fields: string; filters: string; limit: number }>({
    url: `/api/v2/document/${inverse}`,
    method: 'GET',
    params: {
      fields: JSON.stringify(['name']),
      filters: JSON.stringify([[`${inverse} Item`, reverseField, '=', primary.name], ['docstatus', '=', 1]]),
      limit: 100,
    },
    cacheKey: ['desktop-original-paired', inverse, reverseField, primary.name],
  }) : null
  function readSource(document: OriginalDocument, linkField = '') {
    return !document.source && SOURCE_DOCUMENTS.has(document.doctype) ? useList<SourceDocument>({
      doctype: document.doctype,
      fields: ['name', 'bizhub_source_key', ...(MESSAGE_SOURCE_FIELDS.has(document.doctype) ? ['bizhub_source'] : []),
        ...(NATIVE_MESSAGE_DOCUMENTS.has(document.doctype) ? ['bizhub_source_message'] : []),
        ...(linkField ? [{ items: [linkField] }] : [])] as never,
      filters: { name: document.name }, limit: 1,
      cacheKey: ['desktop-original-source', document.doctype, document.name, linkField],
    }) : null
  }
  const primarySource = options.sourcePrefix || taggedOnly ? null : readSource(primary, inferPair ? forwardField : '')
  const reverseRows = computed(() => (Array.isArray(reverse?.data) ? reverse.data : reverse?.data?.data || []))
  const inferredNames = computed(() => [...new Set([
    ...reverseRows.value.map((doc) => doc.name),
    ...((primary.source || primarySource?.data?.[0])?.items || []).map((item) => item[forwardField]).filter(Boolean) as string[],
  ])].sort())
  const relatedKey = () => JSON.stringify([related().map(doc => [doc.doctype, doc.name]), inferredNames.value])
  const paired = useScopedRead(relatedKey, () => ([
    ...related(), ...(inferPair ? inferredNames.value.map((name) => ({ doctype: inverse, name })) : []),
  ] as OriginalDocument[]).filter((doc) => doc.name !== primary.name || doc.doctype !== primary.doctype).map((document) => ({
    document, source: taggedOnly ? null : readSource(document), files: useDocumentFiles(document.doctype, document.name),
  })))
  const keys = computed(() => [...new Set([
    primary.source || primarySource?.data?.[0],
    ...(paired.value || []).map(({ document, source }) => document.source || source?.data?.[0]),
  ].flatMap((source) => source ? messageKeys(source) : []))].sort())
  const mailKeys = computed(() => keys.value.filter((key) => /^opening:mail_messages:\d+$/.test(key)))
  const mail = useScopedRead(() => mailKeys.value.join('|'), () => !taggedOnly && !options.sourcePrefix && mailKeys.value.length
    ? useCall<{ name: string }[], { keys: string }>({
      url: '/api/v2/method/bizhub_erp.legacy_refs.mail_communications', method: 'GET',
      params: () => ({ keys: JSON.stringify(mailKeys.value) }),
      cacheKey: ['desktop-original-mail', ...mailKeys.value],
    }) : null)
  const bySource = useScopedRead(() => keys.value.join('|'), () => !taggedOnly && !options.sourcePrefix && keys.value.length ? useList<{ name: string }>({
    doctype: 'Communication', fields: ['name'], filters: { bizhub_source_key: ['in', keys.value] }, limit: keys.value.length * 2,
    cacheKey: ['desktop-original-messages', ...keys.value],
  }) : null)
  const byDocument = useScopedRead(relatedKey, () => options.sourcePrefix || taggedOnly ? [] :
    [primary, ...related(), ...inferredNames.value.map((name) => ({ doctype: inverse, name }))].filter(({ doctype }) => doctype !== 'Communication')
      .map(({ doctype, name }) => useList<{ name: string }>({
        doctype: 'Communication', fields: ['name'], filters: { reference_doctype: doctype, reference_name: name }, limit: 100,
        cacheKey: ['desktop-original-references', doctype, name],
      })))
  const names = computed(() => [...new Set([mail.value, bySource.value, ...(byDocument.value || [])]
    .flatMap((read) => (read?.data || []).map((row) => row.name)))].sort())
  const attachments = useScopedRead(() => names.value.join('|'), () => names.value.map((name) => useDocumentFiles('Communication', name)))
  const fileReads = computed(() => [direct, ...(paired.value || []).map(({ files }) => files), ...(attachments.value || [])])
  const reads = computed(() => [primarySource, reverse, mail.value, bySource.value, ...(byDocument.value || []),
    ...(paired.value || []).map(({ source }) => source), ...fileReads.value].filter((read) => read != null))
  const files = computed(() => {
    const rows = fileReads.value.flatMap(read => read.data || [])
      .filter(file => !/^(?:legacy-.*|.*-source-file)\.json$/i.test(file.file_name))
      .filter(file => !options.imagesOnly || THUMBNAIL_IMAGE.test(file.file_name))
      .filter(file => {
        if (!options.onlyTags) return true
        const tags = fileTags(file)
        return tags.some(tag => options.onlyTags?.includes(tag))
          || (!tags.length && IMAGE_ATTACHMENT_NAME.test(file.file_name) && isLegacyObjectPhoto(file)
            && options.onlyTags.includes(ATTACHMENT_TAG_CONFIG.primaryObjectPhotoTag))
      })
      .sort((a, b) => Number(isLegacyObjectPhoto(b)) - Number(isLegacyObjectPhoto(a)))
    const urls = new Set<string>()
    const hashes = new Set<string>()
    return rows.filter(file => {
      const duplicate = urls.has(file.file_url) || Boolean(file.content_hash && hashes.has(file.content_hash))
      urls.add(file.file_url)
      if (file.content_hash) hashes.add(file.content_hash)
      return !duplicate
    })
  })
  return { reads, files, fileReads }
}

export function useOriginalFileInput(emptyFileMessage: string) {
  const file = ref<{ file_name: string; content: string }>()
  const reading = ref(false)
  const fileError = ref('')
  let pending: FileReader | undefined
  function readFile(event: Event) {
    pending?.abort()
    pending = undefined
    const chosen = (event.target as HTMLInputElement).files?.[0]
    file.value = undefined
    fileError.value = ''
    reading.value = Boolean(chosen)
    if (!chosen) return
    const reader = new FileReader()
    pending = reader
    reader.onload = () => {
      if (pending !== reader) return
      const content = String(reader.result).split(',')[1]
      if (content) file.value = { file_name: chosen.name, content }
      else fileError.value = emptyFileMessage
      reading.value = false
    }
    reader.onerror = () => {
      if (pending !== reader) return
      fileError.value = '原件没读到，请重新选择。'
      reading.value = false
    }
    reader.readAsDataURL(chosen)
  }
  const attachments = computed(() => file.value
    ? { files: { original: file.value }, attachments: ['original'] }
    : {})
  return { reading, fileError, readFile, attachments }
}

export function useModesOfPayment(waitForSession = false) {
  // 办事前现场核对：读 ERPNext 现在启用的收付款方式。
  const read = waitForSession ? useDesktopList : useList
  return read<{ name: string }>({
    doctype: 'Mode of Payment', fields: ['name'], filters: { enabled: 1 }, orderBy: 'name asc', limit: 100,
  })
}

export function useLinkedDocuments<T>(doctype: string, fields: (string | Record<string, string[]>)[], names: () => string[], scope: string) {
  const list = useCall<T[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'POST',
    params: () => ({ doctype, fields: ['name', ...fields], filters: { name: ['in', names()] }, limit_page_length: names().length }),
    cacheKey: ['desktop-linked-documents', doctype, JSON.stringify(fields), scope],
    immediate: false,
  })
  watch(() => JSON.stringify(names()), () => {
    if (names().length) void list.reload()
  }, { immediate: true })
  return list
}

// 销售与采购台账「全部／银行流水／发票」三档筛选（所有者 12-08 定）：
// 1. 除现金（现金 / Cash，或未填收付款方式时直走库存现金科目）以外的银行转账与承兑汇票收付款一律归入「银行流水」档；
// 2. 既无已提交收付款核销（且未被记账凭证冲抵结清）也无有效增值税发票净核销的在途未结单据，不论是否标不开票，三档全显；
// 为什么：方便分别按对公银行／票据资金链或增值税票链核对整年和各月购销，同时不漏掉尚未结算也未开票的在途新单，并把纯现金无票单隔离在「全部」档。
export type LedgerChannel = '' | 'bank' | 'vat'

export const LEDGER_CHANNEL_TABS: { key: LedgerChannel; label: string }[] = [
  { key: '', label: '全部' },
  { key: 'bank', label: '银行流水' },
  { key: 'vat', label: '发票' },
]

export function normalizeLedgerChannel(raw: unknown): LedgerChannel {
  const val = Array.isArray(raw) ? raw[0] : raw
  return val === 'bank' || val === 'vat' ? val : ''
}

export interface ChannelReferenceLine {
  reference_doctype: string
  reference_name: string
  allocated_amount: number
}

export interface ChannelPaymentEntry {
  name: string
  posting_date?: string
  payment_type?: string
  mode_of_payment?: string | null
  paid_from_account_type?: string | null
  paid_to_account_type?: string | null
  paid_amount?: number
  unallocated_amount?: number
  references?: ChannelReferenceLine[]
}

export interface ChannelVatInvoice {
  name: string
  invoice_no?: string
  invoice_status?: string | null
  allocations?: ChannelReferenceLine[]
}

export interface ChannelInvoiceDoc {
  name: string
  is_return?: number
  return_against?: string | null
}

const CASH_PAYMENT_MODES = new Set(['现金', 'cash'])

export function isCashPaymentEntry(
  entry: Pick<ChannelPaymentEntry, 'payment_type' | 'mode_of_payment' | 'paid_from_account_type' | 'paid_to_account_type'>,
  defaultDirection: 'Receive' | 'Pay' = 'Receive',
): boolean {
  const mode = String(entry.mode_of_payment || '').trim().toLowerCase()
  if (mode) return CASH_PAYMENT_MODES.has(mode)
  const direction = entry.payment_type === 'Pay' || entry.payment_type === 'Receive' ? entry.payment_type : defaultDirection
  const accountType = direction === 'Pay' ? entry.paid_from_account_type : entry.paid_to_account_type
  return String(accountType || '').trim() === 'Cash'
}

export function isValidVatInvoiceStatus(status?: string | null): boolean {
  return status !== '已作废' && status !== '已红冲-全额'
}

export function buildLedgerChannelIndex(options: {
  invoiceDoctype: 'Sales Invoice' | 'Purchase Invoice'
  paymentDirection: 'Receive' | 'Pay'
  payments: readonly ChannelPaymentEntry[]
  vats: readonly ChannelVatInvoice[]
  journalSettledInvoiceNames: Iterable<string>
  orderDoctype?: 'Purchase Order'
}) {
  const bankPaidInvoices = new Set<string>()
  const cashPaidInvoices = new Set<string>()
  const bankPaidOrders = new Set<string>()
  const cashPaidOrders = new Set<string>()

  for (const payment of options.payments) {
    const cash = isCashPaymentEntry(payment, options.paymentDirection)
    for (const ref of payment.references || []) {
      if (Math.abs(Number(ref.allocated_amount || 0)) <= 0.0005) continue
      if (ref.reference_doctype === options.invoiceDoctype) {
        ;(cash ? cashPaidInvoices : bankPaidInvoices).add(ref.reference_name)
      } else if (options.orderDoctype && ref.reference_doctype === options.orderDoctype) {
        ;(cash ? cashPaidOrders : bankPaidOrders).add(ref.reference_name)
      }
    }
  }

  const vatNetByInvoice = new Map<string, number>()
  for (const vat of options.vats) {
    if (!isValidVatInvoiceStatus(vat.invoice_status)) continue
    for (const alloc of vat.allocations || []) {
      if (alloc.reference_doctype !== options.invoiceDoctype) continue
      const amount = Number(alloc.allocated_amount || 0)
      if (Math.abs(amount) <= 0.0005) continue
      vatNetByInvoice.set(alloc.reference_name, (vatNetByInvoice.get(alloc.reference_name) || 0) + amount)
    }
  }
  const validVatInvoices = new Set<string>()
  for (const [name, net] of vatNetByInvoice) {
    if (Math.abs(net) > 0.005) validVatInvoices.add(name)
  }

  const journalSettled = new Set(options.journalSettledInvoiceNames)

  function classifyInvoiceName(name: string) {
    const hasBank = bankPaidInvoices.has(name)
    const hasCash = cashPaidInvoices.has(name)
    const hasAnyPay = hasBank || hasCash
    const hasVat = validVatInvoices.has(name)
    const isOpenUnsettled = !hasAnyPay && !hasVat && !journalSettled.has(name)
    return {
      inBank: isOpenUnsettled || hasBank,
      inVat: isOpenUnsettled || hasVat,
    }
  }

  function matchesInvoice(doc: ChannelInvoiceDoc, channel: LedgerChannel): boolean {
    if (!channel) return true
    const ownHasLink = bankPaidInvoices.has(doc.name) || cashPaidInvoices.has(doc.name)
      || validVatInvoices.has(doc.name) || journalSettled.has(doc.name)
    const targetName = doc.is_return && !ownHasLink && doc.return_against ? doc.return_against : doc.name
    const flags = classifyInvoiceName(targetName)
    return channel === 'bank' ? flags.inBank : flags.inVat
  }

  function matchesOrder(doc: { name: string }, channel: LedgerChannel): boolean {
    if (!channel) return true
    const hasBank = bankPaidOrders.has(doc.name)
    const hasCash = cashPaidOrders.has(doc.name)
    const isOpenUnsettled = !hasBank && !hasCash
    return channel === 'bank' ? (isOpenUnsettled || hasBank) : isOpenUnsettled
  }

  function matchesPayment(payment: ChannelPaymentEntry, channel: LedgerChannel): boolean {
    if (!channel) return true
    if (channel === 'bank') return !isCashPaymentEntry(payment, options.paymentDirection)
    return (payment.references || []).some(
      (ref) => ref.reference_doctype === options.invoiceDoctype
        && Math.abs(Number(ref.allocated_amount || 0)) > 0.0005
        && validVatInvoices.has(ref.reference_name),
    )
  }

  return {
    bankPaidInvoices,
    cashPaidInvoices,
    validVatInvoices,
    vatNetByInvoice,
    journalSettled,
    matchesInvoice,
    matchesOrder,
    matchesPayment,
  }
}

export function partitionNameFilter<T extends { name: string }>(
  universe: readonly T[],
  matched: readonly T[],
): { name?: ['in' | 'not in', string[]] } {
  if (!matched.length) return { name: ['in', ['__none__']] }
  if (matched.length === universe.length) return {}
  const matchedSet = new Set(matched.map((row) => row.name))
  const excluded = universe.filter((row) => !matchedSet.has(row.name)).map((row) => row.name)
  if (!excluded.length) return {}
  return excluded.length < matched.length
    ? { name: ['not in', excluded] }
    : { name: ['in', matched.map((row) => row.name)] }
}

export interface BoundedListOptions {
  fields: unknown[]
  parent?: string
  filters?: Record<string, unknown> | unknown[][]
  or_filters?: Record<string, unknown> | unknown[][]
  order_by?: string
  pageSize?: number
  maxPages?: number
}

/** 有界分页直读 ERPNext 原生列表（严禁 limit_page_length=0 全表扫描，且不静默截断）。 */
export async function boundedList<T = Record<string, any>>(
  doctype: string,
  options: BoundedListOptions,
): Promise<T[]> {
  const pageSize = Math.max(1, Math.min(Math.floor(options.pageSize ?? 500), 500))
  const maxPages = Math.max(1, Math.min(Math.floor(options.maxPages ?? 40), 100))
  const rows: T[] = []
  let reachedLimit = false
  for (let page = 0; page < maxPages; page += 1) {
    const params: Record<string, unknown> = {
      doctype,
      fields: options.fields,
      limit_start: page * pageSize,
      limit_page_length: pageSize,
    }
    if (options.filters !== undefined) params.filters = options.filters
    if (options.parent) params.parent = options.parent
    if (options.or_filters !== undefined) params.or_filters = options.or_filters
    if (options.order_by) params.order_by = options.order_by
    const batch = await frappeRequest<T[]>({
      url: '/api/method/frappe.client.get_list',
      method: 'POST',
      params,
    })
    if (!Array.isArray(batch)) {
      throw new Error(`${doctype} 列表读取异常：返回格式不是数组`)
    }
    if (!batch.length) break
    rows.push(...batch)
    if (batch.length < pageSize) break
    if (page === maxPages - 1) reachedLimit = true
  }
  if (reachedLimit) {
    const probeParams: Record<string, unknown> = {
      doctype,
      fields: ['name'],
      limit_start: maxPages * pageSize,
      limit_page_length: 1,
    }
    if (options.filters !== undefined) probeParams.filters = options.filters
    if (options.parent) probeParams.parent = options.parent
    if (options.or_filters !== undefined) probeParams.or_filters = options.or_filters
    if (options.order_by) probeParams.order_by = options.order_by
    const extra = await frappeRequest<Record<string, unknown>[]>({
      url: '/api/method/frappe.client.get_list',
      method: 'POST',
      params: probeParams,
    })
    if (Array.isArray(extra) && extra.length > 0) {
      throw new Error(`${doctype} 记录超过单次读取上限（${rows.length} 条），请缩小范围后重试`)
    }
  }
  return rows
}


// 页面取数合同（所有者 12-12，#4271）：页面按视图目录登记的来源读数，报表名、单据、栏位和筛选只写在目录里，
// 总管用 read_view_data 照同一份登记取数，所以同一个人同一组条件，页面和总管是同一个数。
// 后端的同一套换法在 backend/modules/platform/operations/view_catalog_router.py 的 resolve_view_source，两边改要一起改。

const empty = (value: unknown) => value === undefined || value === null || value === ''
const MISSING = Symbol('missing')
const PARAM_REF = /\$param\.([a-z][a-z0-9_]*)/g

/** 把登记里的一个值换成实际值；里面用到的可选条件没给就回 MISSING，调用方整项不传。 */
function fillSourceValue(value: ViewSourceValue, values: Record<string, unknown>, variables: Record<string, unknown>): unknown {
  if (Array.isArray(value)) {
    const filled = value.map((item) => fillSourceValue(item, values, variables))
    return filled.includes(MISSING) ? MISSING : filled
  }
  if (typeof value !== 'string') return value
  if (value in variables) return variables[value]
  const whole = /^\$param\.([a-z][a-z0-9_]*)$/.exec(value)?.[1]
  if (whole) return whole in values ? values[whole] : MISSING
  const names = [...value.matchAll(PARAM_REF)].map((match) => match[1] || '')
  if (names.some((name) => !(name in values))) return MISSING
  return value.replace(PARAM_REF, (_, name: string) => String(values[name]))
}

/** 把登记的一条来源和页面当前条件，换成实际筛选。没给的可选条件整项不传，留给报表或列表自己的默认。 */
function resolveViewSource(viewId: string, sourceId: string, params: Record<string, unknown> = {}) {
  const source = VIEW_CATALOG.find((view) => view.view_id === viewId)?.sources?.find((item) => item.id === sourceId)
  if (!source) throw new Error(`页面来源没登记：${viewId}.${sourceId}`)
  const variables: Record<string, unknown> = {
    $company: erpnextBoot.value?.default_company || '',
    $this_year: thisYear(),
    $today: siteToday(),
    // 本人 ERPNext 账号（录入页“我的草稿”按建单人筛，事项 #220）；后端 view_catalog_router 同名同值。
    $user: erpnextBoot.value?.user || '',
  }
  const values: Record<string, unknown> = {}
  for (const param of source.params) {
    const given = params[param.name]
    const raw = empty(given) ? (typeof param.default === 'string' && param.default in variables ? variables[param.default] : param.default) : given
    if (param.type === 'check') {
      if (raw === true || raw === 1 || raw === '1' || raw === 'true') values[param.name] = true
    } else if (param.type === 'list') {
      // 一串名字（仓库、货品）整串填进 in／多选筛选；空串整项不传。必填的名单是空的照页面老写法传 ['']（in 里只有空名
      // 什么都取不到），不能整项不传变成“不限”。总管那头必填的名单不给就直接说还缺（view_catalog_router.resolve_view_source）。
      const items = (Array.isArray(raw) ? raw : empty(raw) ? [] : [raw]).map((item) => String(item).trim()).filter(Boolean)
      if (items.length) values[param.name] = items
      else if (param.required) values[param.name] = ['']
    } else if (!empty(raw)) {
      values[param.name] = param.type === 'int' ? Number(raw) : String(raw)
    }
  }
  const filters: Record<string, unknown> = {}
  for (const [key, value] of Object.entries(source.filters)) {
    const filled = fillSourceValue(value, values, variables)
    if (filled !== MISSING) filters[key] = filled
  }
  const orFilters: unknown[][] = []
  for (const [doctype, field, operator, value] of source.kind === 'list' ? source.or_filters ?? [] : []) {
    const filled = fillSourceValue(value, values, variables)
    if (filled !== MISSING) orFilters.push([doctype, field, operator, filled])
  }
  return { source, filters, orFilters }
}

/** 这套档案的页面目录里有没有登记这条来源（共用组件读别的页面的来源前先问一声，没有这页的档案就不读）。 */
export function hasViewSource(viewId: string, sourceId: string) {
  return Boolean(VIEW_CATALOG.find((view) => view.view_id === viewId)?.sources?.some((item) => item.id === sourceId))
}

/** 报表来源换成报表名和筛选。 */
export function viewSourceCall(viewId: string, sourceId: string, params: Record<string, unknown> = {}) {
  const { source, filters } = resolveViewSource(viewId, sourceId, params)
  if (source.kind !== 'report') throw new Error(`这条来源不是报表：${viewId}.${sourceId}`)
  return { report: source.report_name, filters }
}

/** 单据列表来源换成 useList 的参数（单据、栏位、筛选、排序、条数）。 */
export function viewListCall(viewId: string, sourceId: string, params: Record<string, unknown> = {}) {
  const { source, filters, orFilters } = resolveViewSource(viewId, sourceId, params)
  if (source.kind !== 'list') throw new Error(`这条来源不是单据列表：${viewId}.${sourceId}`)
  return { doctype: source.doctype, fields: source.fields, filters, orFilters, orderBy: source.order_by, groupBy: source.group_by, limit: source.limit }
}

/** 按登记的来源读报表；缓存、预先生成、重读都沿用共用读报表入口。 */
export function useViewSource<R>(
  viewId: string,
  sourceId: string,
  params: () => Record<string, unknown> = () => ({}),
  options: Parameters<typeof useReport<R>>[2] = {},
) {
  return useReport<R>(
    viewSourceCall(viewId, sourceId, params()).report,
    () => viewSourceCall(viewId, sourceId, params()).filters,
    options,
  )
}

/** 同 useViewList，但等账本登录好了再读（桌面台账页的读法，同 useDesktopList）。 */
export function useDesktopViewList<T>(
  viewId: string,
  sourceId: string,
  params: Record<string, unknown>,
  cacheKey: UseListOptions<T>['cacheKey'],
) {
  const { doctype, fields, filters, orderBy, groupBy, limit } = viewListCall(viewId, sourceId, params)
  return useDesktopList<T>({
    doctype, fields, filters, limit, ...(orderBy ? { orderBy } : {}), ...(groupBy ? { groupBy } : {}), cacheKey,
  } as UseListOptions<T>)
}

/** 按登记的来源读单据列表；缓存、翻页、重读都沿用 frappe-ui 的 useList。 */
export function useViewList<T>(
  viewId: string,
  sourceId: string,
  params: () => Record<string, unknown> = () => ({}),
  options: Pick<UseListOptions<T>, 'cacheKey' | 'immediate' | 'refetch' | 'transform' | 'onSuccess' | 'start'> = {},
) {
  const { doctype, fields, orderBy, groupBy, limit } = viewListCall(viewId, sourceId, params())
  return useList<T>({
    doctype, fields, limit, ...(orderBy ? { orderBy } : {}), ...(groupBy ? { groupBy } : {}),
    filters: () => viewListCall(viewId, sourceId, params()).filters,
    ...options,
  })
}
