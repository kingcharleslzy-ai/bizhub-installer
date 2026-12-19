import { computed, effectScope, reactive, ref, shallowRef, watch } from 'vue'
import { frappeRequest } from 'frappe-ui'
import { erpnextBoot } from './session'
import { useSalesAging } from './sales'
import { useStockBalance } from './inventory'
import { usePayableSummary } from './procurement'
import { sayDay, siteToday } from './documents'
import { sayFinancialVoucher, sayLedgerMove } from './sayings'
import { fmtNumber } from '@/utils/salesDisplay'
import { getBossFigureLines } from '@/api'
import { DOCUMENT_LABELS } from './attention'

// 数字来源：总算式、业务动作小计、逐笔增减明细。库存读 ERPNext 的 Stock Ledger Entry。
// 应收应付等来源可用同一个账单结构展示。

export interface OriginVoucher { doctype: string; name: string }

export interface OriginCell {
  item: string
  /** ERPNext 仓库名（带公司缩写的那个）。 */
  warehouse: string
  /** 这个库位在页面上的说法；不给就用仓库名去掉公司缩写。 */
  label?: string
}

export interface OriginTarget {
  /** 这一格在页面上的说法（“规格 × 库位”）。 */
  label: string
  unit: string
  /** 截止时刻：盘点生效时刻给 date＋time；按天读的结存只给 date（到当天收盘）；不给＝截至现在（页面当前读数）。 */
  asOf?: { date: string; time?: string }
  /** 格里包含的货品×仓库；合并格（多库位、多货品）就是多对，每对各自找底数再相加。 */
  cells: OriginCell[]
  /** 这张单自己的流水不算（看历史盘点单时，系统数是它过账之前的数）。 */
  except?: OriginVoucher
  /** 页面上显示的那个数，读回来核一遍；对不上就写出来。 */
  expected?: number | null
}

export type OriginBaseKind = 'count' | 'opening' | 'zero'

export interface OriginBase {
  kind: OriginBaseKind
  qty: number
  date?: string
  voucher?: OriginVoucher
}

/** 一条明细对应的业务对象（炉次、晶体）：经全站对象卡入口 ObjectLink 打开。 */
export interface OriginObject { cardType: string; recordRef: string; defaultSection: string; label: string }

interface OriginDetail {
  key: string
  /** 业务日期，可带流水时刻供排序。 */
  at: string
  action: string
  where?: string
  voucher?: OriginVoucher
  object?: OriginObject
}

export interface OriginQuantityLine extends OriginDetail {
  groupAction: string
  qty: number
}

export interface OriginBalanceLine extends OriginQuantityLine {
  before: number
  balance: number
}

export interface OriginOpenLine extends OriginDetail {
  original: number
  handled: number
  remaining: number
}

/** 一对货品×仓库的账：底数、期间增减、底数之后的流水。 */
export interface OriginPiece {
  key: string
  label: string
  item: string
  warehouse: string
  base: OriginBase
  increase: number
  decrease: number
  /** 截止时刻最后一条库存流水的账后结存。 */
  balance: number
}

interface OriginGroup {
  key: string
  action: string
  qty: number
  count: number
}

interface OriginStatementSummary {
  unit: string
  total: number
  asOf?: OriginTarget['asOf']
  /** 页面上被点击的数，用于核对。 */
  expected?: number | null
  note?: string
  /** 是钱（单位写的是币种代码时也照样遮挡）。 */
  money?: boolean
}

/** 能接着往下翻的来源：已列几笔、同条件共几笔；next 为空就是翻到最后一笔了（审计 P1-3）。 */
export interface OriginPaging { listed: number; total: number; next: unknown }

interface OriginBalanceStatement extends OriginStatementSummary {
  kind: 'balance'
  base: { kind: OriginBaseKind | 'mixed'; qty: number; date?: string; sources?: (OriginDetail & { qty: number })[] }
  increase: number
  decrease: number
  pieces?: OriginPiece[]
  /** 新的在前，倒过来就是从底数起算的顺序。 */
  lines: OriginBalanceLine[]
}

interface OriginSumStatement extends OriginStatementSummary {
  kind: 'sum'
  lines: OriginQuantityLine[]
  /** 每条都是一件（一台炉、一块晶体）：只写件数，不逐行写 1、不写“几笔”。 */
  counting?: boolean
  /** 读的是哪本账，写在算式行。 */
  source?: string
  /** 比率的 total 用百分数，例如 89.34 表示 89.34%。 */
  ratio?: { numerator: number; denominator: number }
}

interface OriginOpenStatement extends OriginStatementSummary {
  kind: 'open'
  lines: OriginOpenLine[]
}

export interface OriginForecastStatement {
  kind: 'forecast'
  label: string
  result: string | number
  unit?: string
  formula: string
  note?: string
  lines: OriginDetail[]
}

interface ReportStatement extends OriginStatementSummary {
  kind: 'report'
  source: string
  balances?: { key: string; label: string; quantity: number }[]
  /** 这个数的构成（如各资金账户余额、毛利）：一行一项，文字已排好。 */
  breakdown?: { key: string; label: string; text: string; money?: boolean }[]
  paging?: OriginPaging
  lines: (OriginQuantityLine | OriginBalanceLine | OriginOpenLine)[]
}

export type NumberOriginStatement = ReportStatement | OriginBalanceStatement | OriginSumStatement | OriginOpenStatement | OriginForecastStatement

export function originGroups(statement: OriginBalanceStatement | OriginSumStatement): OriginGroup[] {
  const balance = statement.kind === 'balance'
  const groups = new Map<string, OriginGroup>()
  for (const line of statement.lines) {
    if (balance && !line.qty) continue
    const key = balance ? `${line.groupAction}|${Math.sign(line.qty)}` : line.groupAction
    const group = groups.get(key) || { key, action: line.groupAction, qty: 0, count: 0 }
    group.qty += line.qty
    group.count += 1
    groups.set(key, group)
  }
  return [...groups.values()].sort((a, b) => balance
    ? Number(b.qty > 0) - Number(a.qty > 0) || Math.abs(b.qty) - Math.abs(a.qty)
    : b.qty - a.qty)
}

const precision = 0.0005

/** 仓库说法：页面给的优先，不然去掉公司缩写（“成品库 - AB”→“成品库”）。 */
export function originWarehouseLabel(warehouse: string, label?: string) {
  return label || warehouse.replace(/ - [^-]+$/, '')
}

const baseWords: Record<OriginBaseKind | 'mixed', string> = {
  count: '上次盘点底数', opening: '期初底数', zero: '从零累计', mixed: '底数',
}
export const originBaseLabel = (kind: OriginBaseKind | 'mixed') => baseWords[kind]

export function originCutoffText(asOf?: OriginTarget['asOf']) {
  if (!asOf) return '截至现在'
  return `截至 ${sayDay(asOf.date)}${asOf.time ? '' : ' 收盘'}`
}

/** 等宽数字：负数用“−”，最多三位小数。 */
export function originQtyText(qty: number, digits = 3) {
  const text = fmtNumber(Math.abs(qty), digits)
  return qty < 0 && Math.abs(qty) >= precision ? `−${text}` : text
}
export function originSignedText(qty: number, digits = 3) {
  if (Math.abs(qty) < precision) return '0'
  return `${qty > 0 ? '+' : '−'}${fmtNumber(Math.abs(qty), digits)}`
}

interface LedgerRow {
  name: string
  /** ERPNext 建这条流水的时刻，同一秒过账的流水靠它排先后。 */
  creation: string
  item_code: string
  warehouse: string
  posting_datetime: string
  actual_qty: number | string
  qty_after_transaction: number | string
  voucher_type: string
  voucher_no: string
  voucher_detail_no?: string
  stock_uom: string
}

export function originExpectedNote(statement: NumberOriginStatement) {
  if (statement.kind === 'forecast') return ''
  const { expected, total, unit } = statement
  if (expected == null || Math.abs(total - expected) < precision) return ''
  return `和页面上的 ${originQtyText(expected)} 对不上，差 ${originSignedText(total - expected)} ${unit}。`
}

const previewLimit = 10
const recentFirst = 'posting_datetime desc, creation desc, name desc'

function list<T>(doctype: string, fields: unknown[], filters: unknown, orderBy: string, limit = previewLimit, start = 0) {
  const encodedFilters = JSON.stringify(filters)
  const method = encodedFilters.length > 1800 && typeof window !== 'undefined' && Boolean(window.csrf_token) ? 'POST' : 'GET'
  return frappeRequest<T[]>({ url: 'frappe.client.get_list', method, params: {
    doctype, fields: JSON.stringify(fields), filters: encodedFilters, order_by: orderBy, limit_page_length: limit,
    ...(start ? { limit_start: start } : {}),
  } })
}

interface ReportRead<T> {
  isFinished: boolean
  data?: { result?: T[] } | null
  error?: unknown
  preparedError?: unknown
}

async function reportRows<T>(create: () => ReportRead<T>): Promise<T[]> {
  const scope = effectScope()
  try {
    return await scope.run(() => new Promise<T[]>((resolve, reject) => {
      const read = create()
      watch(() => [read.isFinished, read.data, read.error, read.preparedError] as const, ([finished, data, error, preparedError]) => {
        if (error || preparedError) reject(error || preparedError)
        else if (finished && Array.isArray(data?.result)) resolve(data.result)
      }, { immediate: true })
    }))!
  } finally { scope.stop() }
}

const ledgerFields = ['name', 'creation', 'posting_datetime', 'actual_qty', 'qty_after_transaction', 'voucher_no', 'voucher_type']
async function recentStock(cell: OriginCell, target: OriginTarget) {
  const scope = [['company', '=', erpnextBoot.value?.default_company], ['is_cancelled', '=', 0],
    ['item_code', '=', cell.item], ['warehouse', '=', cell.warehouse]]
  const read = (filters: unknown[], order = recentFirst, limit = previewLimit) =>
    list<LedgerRow>('Stock Ledger Entry', ledgerFields, [...scope, ...filters], order, limit)
  const own = target.except && (await read([['voucher_type', '=', target.except.doctype],
    ['voucher_no', '=', target.except.name]], 'posting_datetime asc, creation asc, name asc', 1))[0]
  if (own) {
    // 同秒过账也按正式流水顺序截止。三个互斥区间各自有界。
    const sameTime = ['posting_datetime', '=', own.posting_datetime]
    const parts = await Promise.all([
      read([sameTime, ['creation', '=', own.creation], ['name', '<', own.name]]),
      read([sameTime, ['creation', '<', own.creation]]),
      read([['posting_datetime', '<', own.posting_datetime]]),
    ])
    return parts.flat().slice(0, previewLimit)
  }
  const date = target.asOf
  return read(!date ? [] : date.time ? [['posting_datetime', '<=', date.date + ' ' + date.time]] : [['posting_date', '<=', date.date]])
}

export function useStockNumberOrigin() {
  return useNumberOrigin(async (target: OriginTarget): Promise<ReportStatement> => {
    if (!target.cells.length) throw new RangeError('这一格没有对应的货品和仓库。')
    const cells = [...new Map(target.cells.map(cell => [JSON.stringify([cell.item, cell.warehouse]), cell])).values()]
    const date = target.asOf?.date || siteToday()
    const dayBalance = !target.except && !target.asOf?.time
    const items = [...new Set(cells.map(cell => cell.item))]
    const locations = [...new Set(cells.map(cell => cell.warehouse))]
    const [stock, moves, names] = await Promise.all([
      dayBalance ? reportRows(() => useStockBalance(locations, date, date, true, JSON.stringify([items, locations]), true, items)) : [],
      Promise.all(cells.map(cell => recentStock(cell, target))),
      // 卡上写货品名，不写货品编号（编号是系统生成的，如 BOS-INV-…；12-08 真人验收在晶片“加工中”来源卡上看到）。
      list<{ name: string; item_name: string }>('Item', ['name', 'item_name'], [['name', 'in', items]], 'name asc', items.length),
    ])
    const itemNames = new Map(names.map(row => [row.name, row.item_name || row.name]))
    const balances = new Map(stock.map(row => [JSON.stringify([row.item_code, row.warehouse]), Number(row.bal_qty)]))
    const cellBalances = cells.map((cell, index) => {
      const key = JSON.stringify([cell.item, cell.warehouse])
      return { key, label: (itemNames.get(cell.item) || cell.item) + ' · ' + originWarehouseLabel(cell.warehouse, cell.label),
        quantity: dayBalance ? balances.get(key) ?? 0 : Number(moves[index]?.[0]?.qty_after_transaction ?? 0) }
    })
    const total = cellBalances.reduce((sum, cell) => plus(sum, cell.quantity), 0)
    const lines = moves.flatMap((rows, index) => rows.map(row => {
      const qty = Number(row.actual_qty), balance = Number(row.qty_after_transaction)
      const cell = cells[index]!
      return { key: row.name, at: row.posting_datetime, qty, balance, before: plus(balance, -qty),
        where: originWarehouseLabel(cell.warehouse, cell.label), voucher: { doctype: row.voucher_type, name: row.voucher_no },
        ...sayLedgerMove({ voucherType: row.voucher_type, qty }, word => word), creation: row.creation }
    })).sort((a,b) => b.at.localeCompare(a.at) || b.creation.localeCompare(a.creation) || b.key.localeCompare(a.key)).slice(0, previewLimit)
    return { kind: 'report', source: dayBalance ? '库存结存报表' : '截止时刻的库存台账余额', asOf: target.asOf,
      expected: target.expected, total, balances: cellBalances, unit: target.unit, lines }
  })
}

function useNumberOrigin<T extends { label: string }, S extends NumberOriginStatement>(
  read: (next: T) => Promise<S>,
  /** 接着取下一页：拿当前这份（含已列的笔数和下一页从哪取）换回多列了一页的那份。 */
  readMore?: (target: T, current: S) => Promise<S>,
) {
  const target = shallowRef<T>()
  const statement = shallowRef<S>()
  const loading = ref(false)
  const error = ref('')
  const moreLoading = ref(false)
  const moreError = ref('')
  let request = 0
  async function open(next: T) {
    const seq = ++request
    target.value = next
    statement.value = undefined
    error.value = ''
    moreError.value = ''
    moreLoading.value = false
    loading.value = true
    try {
      const result = await read(next)
      if (seq === request) statement.value = result
    } catch (cause) {
      if (seq === request) error.value = cause instanceof RangeError ? cause.message : '流水没读到，请再试一次。'
    } finally {
      if (seq === request) loading.value = false
    }
  }

  async function more() {
    const current = statement.value, now = target.value
    if (!readMore || !current || !now || moreLoading.value || current.kind !== 'report' || current.paging?.next == null) return
    const seq = request
    moreLoading.value = true
    moreError.value = ''
    try {
      const result = await readMore(now, current)
      if (seq === request) statement.value = result
    } catch (cause) {
      if (seq === request) moreError.value = cause instanceof RangeError ? cause.message : '下一页没读到，请再试一次。'
    } finally {
      if (seq === request) moreLoading.value = false
    }
  }

  function close() {
    request += 1
    target.value = undefined
    statement.value = undefined
    error.value = ''
    moreError.value = ''
    loading.value = false
    moreLoading.value = false
  }

  return reactive({
    target, statement, loading, error, moreLoading, moreError,
    isOpen: computed(() => Boolean(target.value)),
    open, close, more, reload: () => (target.value ? open(target.value) : Promise.resolve()),
  })
}

export type StockNumberOrigin = ReturnType<typeof useStockNumberOrigin>

interface FinancialTarget {
  label: string
  expected: number
}

interface PartyTarget extends FinancialTarget {
  kind: 'balance'
  partyType: 'Customer' | 'Supplier'
  party: string
  partyName: string
  date?: string
}

type DocumentTarget = FinancialTarget & {
  filters: Record<string, unknown>
} & ({ kind: 'sum'; doctype: 'Sales Invoice' | 'Purchase Invoice' | 'Payment Entry' }
  | { kind: 'open'; doctype: 'Purchase Invoice' })

type PaymentLedgerRow = { name: string; posting_date: string; voucher_type: string; voucher_no: string; amount: number }
type InvoiceRow = {
  name: string; posting_date: string; payment_type?: string; customer_name?: string; supplier_name?: string; party_name?: string
  is_return?: number; grand_total: number; paid_amount?: number; outstanding_amount: number
  currency: string; party_account_currency: string; base_grand_total: number; rounded_total: number; base_rounded_total: number
}

const plus = (a: number, b: number) => Number((a + b).toFixed(9))

async function readPartyBalance(target: PartyTarget): Promise<ReportStatement> {
  const date = target.date || siteToday()
  const customer = target.partyType === 'Customer'
  const [report, recent] = await Promise.all([
    reportRows<{ party: string; outstanding: number }>(() => customer
      ? useSalesAging(true, target.party, date, true) : usePayableSummary(date, target.party)),
    list<PaymentLedgerRow>('Payment Ledger Entry', ['name', 'posting_date', 'voucher_type', 'voucher_no', 'amount'],
      { company: erpnextBoot.value?.default_company, party_type: target.partyType, party: target.party,
        posting_date: ['<=', date], account_type: customer ? 'Receivable' : 'Payable', delinked: 0 }, 'posting_date desc, creation desc, name desc'),
  ])
  const lines = recent.map(row => {
    const qty = Number(row.amount)
    const action = sayFinancialVoucher(row.voucher_type, qty < 0, customer ? qty < 0 : qty > 0)
    return { key: row.name, at: row.posting_date, action, groupAction: action, where: target.partyName,
      qty, voucher: { doctype: row.voucher_type, name: row.voucher_no } }
  })
  return { kind: 'report', source: customer ? '应收账款汇总报表' : '应付账款汇总报表', unit: '元', money: true,
    total: Number(report.find(row => row.party === target.party)?.outstanding ?? 0), expected: target.expected, asOf: { date }, lines }
}

// 所选期间单据金额的来源（审计 P1-3）：首页快开前 10 笔，接着能一页页翻到最后一笔，“已列 X / 共 N 笔”的 N 和合计同条件取。
// 同一筛选按建单时刻定快照（首页记下当时最晚的建单时刻，之后只翻到它为止），笔数、合计、最晚修改时刻任一变了就请从头翻，
// 免得重复或漏笔；和后端 figures/documents 同一做法。直读本人账本单据列表（不开通用收件口的企业档案也能翻），
// 总管照同一列表加筛选也能取到同一个数（页面取数合同）。
const documentOrder = 'posting_date desc, creation desc, name desc'
type DocumentCursor = { offset: number; snapshot: string; version: string }

function documentAmount(target: DocumentTarget) {
  return target.kind === 'open' ? 'outstanding_amount' : target.doctype === 'Payment Entry' ? 'paid_amount' : 'grand_total'
}

async function documentScope(target: DocumentTarget, snapshot: string) {
  const scoped = snapshot ? { ...target.filters, creation: ['<=', snapshot] } : target.filters
  const [sums] = await list<{ n: number; total: number; latest: string }>(target.doctype,
    [{ COUNT: 'name', as: 'n' }, { SUM: documentAmount(target), as: 'total' }, { MAX: 'modified', as: 'latest' }], scoped, '', 1)
  const count = Number(sums?.n ?? 0), total = Number(sums?.total ?? 0)
  return { scoped, count, total, version: JSON.stringify([count, total, String(sums?.latest ?? '')]) }
}

async function documentLines(target: DocumentTarget, scoped: Record<string, unknown>, offset: number) {
  const payment = target.doctype === 'Payment Entry'
  const fields = payment ? ['payment_type', 'party_name', 'paid_amount'] : [
    target.doctype === 'Sales Invoice' ? 'customer_name' : 'supplier_name', 'is_return', 'grand_total',
  ]
  if (target.kind === 'open') fields.push('outstanding_amount', 'rounded_total', 'base_rounded_total', 'base_grand_total', 'currency', 'party_account_currency')
  const rows = await list<InvoiceRow>(target.doctype, ['name', 'posting_date', ...fields], scoped, documentOrder, previewLimit, offset)
  const detail = (row: InvoiceRow) => ({
    key: row.name, at: row.posting_date, action: sayFinancialVoucher(target.doctype, Boolean(row.is_return), row.payment_type !== 'Pay'),
    where: row.customer_name || row.supplier_name || row.party_name, voucher: { doctype: target.doctype, name: row.name },
  })
  if (target.kind === 'open') return rows.map(row => {
    const original = Number(row.currency === row.party_account_currency
      ? row.rounded_total || row.grand_total : row.base_rounded_total || row.base_grand_total)
    const remaining = Number(row.outstanding_amount)
    return { ...detail(row), original, handled: plus(original, -remaining), remaining }
  })
  return rows.map(row => {
    const line = detail(row)
    return { ...line, groupAction: line.action, qty: Number(payment ? row.paid_amount : row.grand_total) }
  })
}

async function readDocumentOrigin(target: DocumentTarget, retried = false): Promise<ReportStatement> {
  const [newest] = await list<{ creation: string }>(target.doctype, ['creation'], target.filters, 'creation desc', 1)
  const snapshot = String(newest?.creation ?? '')
  const scope = await documentScope(target, snapshot)
  const lines = scope.count ? await documentLines(target, scope.scoped, 0) : []
  // 明细取回后再核一次：取笔数和取明细之间有人改了单，笔数、合计和明细就不是同一刻的，整份重取一次。
  if (scope.count && (await documentScope(target, snapshot)).version !== scope.version) {
    if (retried) throw new RangeError('来源正在变动，请稍后再看。')
    return readDocumentOrigin(target, true)
  }
  const listed = lines.length
  return { kind: 'report', source: target.kind === 'open' ? '未结清单据余额合计' : '所选期间单据金额合计',
    expected: target.expected, unit: '元', money: true, total: scope.total, lines,
    paging: { listed, total: scope.count, next: listed < scope.count ? { offset: listed, snapshot, version: scope.version } : null } }
}

async function readMoreDocuments(target: DocumentTarget, current: ReportStatement): Promise<ReportStatement> {
  const cursor = current.paging?.next as DocumentCursor | null
  if (!cursor) return current
  // 先取这一页、再核版本：核版本之后取明细之间有人改单（如把后面一笔的日期挪到前面），会重一笔、漏一笔还显示翻完。
  const scoped = { ...target.filters, ...(cursor.snapshot ? { creation: ['<=', cursor.snapshot] } : {}) }
  const page = await documentLines(target, scoped, cursor.offset)
  const scope = await documentScope(target, cursor.snapshot)
  if (scope.version !== cursor.version) throw new RangeError('翻页期间来源有变动，请从第一页重新核。')
  const lines = [...current.lines, ...page] as ReportStatement['lines']
  const listed = lines.length
  return { ...current, lines,
    paging: { listed, total: scope.count, next: page.length && listed < scope.count ? { ...cursor, offset: listed } : null } }
}

export function useFinancialNumberOrigin() {
  return useNumberOrigin((target: PartyTarget | DocumentTarget) =>
    target.kind === 'balance' ? readPartyBalance(target) : readDocumentOrigin(target),
  (target, current) => target.kind === 'balance' ? Promise.resolve(current) : readMoreDocuments(target, current as ReportStatement))
}

export type NumberOriginView = Pick<ReturnType<typeof useFinancialNumberOrigin>, 'isOpen' | 'loading' | 'error' | 'reload'>
  & Partial<Pick<ReturnType<typeof useFinancialNumberOrigin>, 'more' | 'moreLoading' | 'moreError'>> & {
  statement?: NumberOriginStatement
  target?: { label: string }
}

// 大屏一栏的大数（当前在炉、本月切割、晶体库存、本月应收）：后台用算这个数的同一读口给逐条，点开才读。
interface ControlRoomOriginLine {
  key: string; at: string; action: string; group: string; where: string; qty: number
  voucher?: OriginVoucher | null
  object?: { card_type: string; record_ref: string; default_section: string; label: string } | null
}
interface ControlRoomOrigin { label: string; unit: string; source: string; total: number; counting: boolean; lines: ControlRoomOriginLine[] }
export interface ControlRoomOriginTarget { key: string; label: string; expected?: number | null }

export function useControlRoomNumberOrigin(read: (key: string) => Promise<ControlRoomOrigin>) {
  return useNumberOrigin(async (target: ControlRoomOriginTarget): Promise<OriginSumStatement> => {
    const origin = await read(target.key)
    return {
      kind: 'sum', unit: origin.unit, total: Number(origin.total), expected: target.expected, counting: origin.counting, source: origin.source,
      lines: origin.lines.map(line => ({
        key: line.key, at: line.at, action: line.action, where: line.where || undefined, groupAction: line.group, qty: Number(line.qty),
        voucher: line.voucher || undefined,
        object: line.object ? { cardType: line.object.card_type, recordRef: line.object.record_ref,
          defaultSection: line.object.default_section, label: line.object.label } : undefined,
      })),
    }
  })
}

export type ControlRoomNumberOrigin = ReturnType<typeof useControlRoomNumberOrigin>

// 老板五数的来源（通用档案后端 figures/{数}/lines）：各页金额原样相加等于汇总，和五数同条件；带快照与版本逐页翻到最后一笔。
export type BossFigureKey = 'funds' | 'receivable' | 'payable' | 'stock' | 'net_sales'
export interface BossFigureTarget {
  label: string
  figure: BossFigureKey
  month: string
  expected?: number | null
  /** 汇总那一格读回来的构成（各账户余额、期初增减、毛利），卡上原样列出。 */
  breakdown?: ReportStatement['breakdown']
  note?: string
  /** 公司本位币（汇总响应里的 currency）：人民币写“元”，别的币种照写币种。 */
  currency?: string
}
type FigureLineRow = Record<string, unknown> & { amount: string; posting_date?: string; voucher_type?: string; voucher_no?: string }
interface FigureLinesPayload {
  status: 'ok' | 'queued' | 'uninitialized'
  report?: string
  total_amount?: string
  listed: number
  total_count: number
  next_offset?: number | null
  snapshot?: string
  version?: string
  lines: FigureLineRow[]
}
type FigureCursor = { offset: number; snapshot: string; version: string }

const figureSources: Record<BossFigureKey, string> = {
  funds: '已确认资金账户的总账余额',
  receivable: '应收账款报表（客户）',
  payable: '应付账款报表（供方）',
  stock: '库存余额报表的库存金额（按成本）',
  net_sales: '本月有效销售发票净额（已扣贷项，不含税）',
}

function figureLine(figure: BossFigureKey, row: FigureLineRow): OriginQuantityLine {
  const doctype = String(row.voucher_type || (figure === 'net_sales' ? 'Sales Invoice' : ''))
  const name = String(row.voucher_no || row.name || '')
  const action = figure === 'net_sales' ? (row.is_return ? '退货' : '销售') : DOCUMENT_LABELS[doctype] || doctype || '凭证'
  const where = figure === 'funds' ? originWarehouseLabel(String(row.account || ''))
    : figure === 'stock' ? [row.item_code, originWarehouseLabel(String(row.warehouse || ''))].filter(Boolean).join(' · ')
      : String(row.customer_name || row.party || row.customer || '')
  return { key: `${doctype}:${name}:${String(row.name || row.due_date || '')}`, at: String(row.posting_date || ''), action, groupAction: action,
    where: where || undefined, qty: Number(row.amount), voucher: doctype && name ? { doctype, name } : undefined }
}

async function figurePage(target: BossFigureTarget, offset: number, cursor?: FigureCursor) {
  try {
    const { data } = await getBossFigureLines(target.figure, { month: target.month, offset, limit: previewLimit,
      ...(cursor?.snapshot ? { snapshot: cursor.snapshot } : {}), ...(cursor?.version ? { version: cursor.version } : {}) })
    return data as FigureLinesPayload
  } catch (failure: any) {
    const status = Number(failure?.response?.status || 0)
    if (status === 409) throw new RangeError(String(failure.response.data?.detail || '翻页期间来源有变动，请从第一页重新核。'))
    if (status === 403) throw new RangeError('当前账号无权查看这个数的来源。')
    throw failure
  }
}

function figureCursor(page: FigureLinesPayload, listed: number): FigureCursor | null {
  return page.next_offset != null && listed < page.total_count
    ? { offset: listed, snapshot: page.snapshot || '', version: page.version || '' } : null
}

async function readFigureOrigin(target: BossFigureTarget): Promise<ReportStatement> {
  const page = await figurePage(target, 0)
  const unit = !target.currency || target.currency === 'CNY' ? '元' : target.currency
  const base = { kind: 'report' as const, source: figureSources[target.figure], unit, money: true,
    expected: target.expected, breakdown: target.breakdown }
  // 排队、未开账没有合计：不出“0 元”和“这段时间没有明细”，只说明原因、给再试一次。
  if (page.status !== 'ok') throw new RangeError(page.status === 'queued' ? '报表还在后台排队算，稍后再看。' : '还没开账：期末前没有已过账的凭证。')
  const lines = page.lines.map(row => figureLine(target.figure, row))
  return { ...base, note: target.note, total: Number(page.total_amount ?? 0), lines,
    paging: { listed: lines.length, total: page.total_count, next: figureCursor(page, lines.length) } }
}

async function readMoreFigure(target: BossFigureTarget, current: ReportStatement): Promise<ReportStatement> {
  const cursor = current.paging?.next as FigureCursor | null
  if (!cursor) return current
  const page = await figurePage(target, cursor.offset, cursor)
  if (page.status !== 'ok') throw new RangeError('翻页期间来源有变动，请从第一页重新核。')
  const lines = [...current.lines, ...page.lines.map(row => figureLine(target.figure, row))] as ReportStatement['lines']
  return { ...current, lines, paging: { listed: lines.length, total: page.total_count, next: page.lines.length ? figureCursor(page, lines.length) : null } }
}

export function useBossFigureOrigin() {
  return useNumberOrigin(readFigureOrigin, readMoreFigure)
}
