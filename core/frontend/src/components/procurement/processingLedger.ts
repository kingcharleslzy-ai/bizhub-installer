// 加工台账（按重贵金属加工、委外规格加工）的行和配置：列表和右侧详情共用。
import type { RouteLocationRaw } from 'vue-router'
import type { ReportReply } from '@/erpnext/documents'
import type { ProcessingDoc, ProcessingDocLine } from '@/erpnext/subcontractProcessing'

export interface ProcessingBatch {
  name: string
  posting_date: string
  supplier: string | null
  supplier_name: string | null
  sent_g: number | null
  input_g: number | null
  observed_input_g: number | null
  returned_g: number | null
  returned_product_g: number | null
  returned_residual_g: number | null
  retained_g: number | null
  reported_loss_g: number | null
  independent_loss_g: number | null
  difference_g: number | null
  return_date: string | null
  external_direct?: boolean
  input_components: { component_role: string; weight_g: number | null }[]
  receipts: { name: string; posting_date: string }[]
  dispatch: { item_summary: string | null; quantity_text: string | null; remarks?: string | null } | null
}

export type UnitQuantity = { unit: string; qty: number }

export interface ProcessingOrder {
  name: string
  supplier_name: string | null
  transaction_date: string
  status: string
  items: string[]
  received_date: string | null
  remaining: number
  direct_ship_offset: number
  services?: string[]
  fee_amount?: number
  per_billed?: number | null
  supplied: UnitQuantity[]
  accepted: UnitQuantity[]
  rejected: UnitQuantity[]
  loss: UnitQuantity[]
  returned: UnitQuantity[]
  borrow_settlement?: boolean
}

export interface ProcessingCommitment {
  name: string
  bizhub_todo_key: string
  status: 'Open' | 'Closed' | 'Cancelled'
  date: string | null
  reference_type?: string | null
  reference_name: string | null
  description: string | null
}

interface Reader<T> {
  data: T | null
  error: unknown
  reload: () => unknown
}

/** 详情里点单据上的一件货去哪：页面地址（如晶片规格的库存详情）；'piece' 在同一层换成页面给的件卡；null 不可点。 */
export type ItemTarget = (line: ProcessingDocLine, doc: ProcessingDoc) => RouteLocationRaw | 'piece' | null

export type LedgerConfig = {
  key: string
  title: string
  unit: string
  digits: number
  groupCountUnit: string
  defaultSegment: 'out' | 'back'
  defaultItemLabel: string
  rowKeyPrefix: string
  summaryLabel?: string
  transformDatasets: readonly string[]
  borrowSettlementLabel?: string
  columns: { date: string; what: string; side: string }
  /** 详情里单据标题的说法：发出那一头、收回那一头。 */
  documentWords: { out: string; back: string }
  itemTarget?: ItemTarget
} & (
  | {
      mode: 'batch'
      batches: Reader<ReportReply<ProcessingBatch>>
      commitments?: Reader<ProcessingCommitment[]>
      commitmentKeyPrefix: string
      eventKeyField?: string
    }
  | { mode: 'order'; batches: Reader<ReportReply<ProcessingOrder>> }
)

export type ProcessingRow = {
  key: string
  date: string
  to: string
  /** 加工方在 ERPNext 的供应商编号（点开供应商主页用）；读不到就只写名字。 */
  supplier: string | null
  what: string
  back: number | null
  sent: number | null
  out: boolean
  backDate: string
  raw: ProcessingBatch | ProcessingOrder | ProcessingCommitment
  commitment?: ProcessingCommitment
  amountText?: string
  [field: string]: unknown
}

/** 待办说明按行写（<br> 分行）：原摘要、“数量：…”、“要做：品名 × 数量”（逐条）、“原备注：…”，最后一行是结算情况。 */
export function descriptionLines(row: ProcessingCommitment) {
  return String(row.description || '').split(/<br\s*\/?>|\n/i)
    .map((line) => line.replace(/<[^>]+>/g, '').trim()).filter(Boolean)
}

export function day(value: unknown) {
  return String(value || '').slice(0, 10)
}

/** 一种单位的数量合计（报表按单位分好的发出、收回、报废……）。 */
export function unitQuantity(rows: UnitQuantity[] | undefined, unit: string) {
  return (rows || []).filter((row) => row.unit === unit).reduce((sum, row) => sum + Number(row.qty || 0), 0)
}

/**
 * 闭合：投入各项 = 回库成品 + 回库余料（没分开记的写回库合计）+ 加工方留存 + 损耗 + 差额，数都是报表给的，页面只排版。
 * 每项带名字、没有的项不写（12-08 真人验收 #3880：空项写成“-”读不懂）；差额照报表的闭合差额，算式两边就对得上。
 */
export function closureFormula(batch: ProcessingBatch, weight: (value: unknown) => string) {
  if (!batch.return_date) return ''
  const term = (label: string, value: unknown) => value == null || value === '' ? '' : `${label} ${weight(value)}`
  const left = (batch.input_components || [])
    .map((part) => term(part.component_role === 'processor_carryover' ? '带入余料' : '发出', part.weight_g)).filter(Boolean)
  const split = batch.returned_product_g != null || batch.returned_residual_g != null
  const right = [
    ...(split ? [term('回库成品', batch.returned_product_g), term('回库余料', batch.returned_residual_g)] : [term('回库', batch.returned_g)]),
    term('加工方留存', batch.retained_g),
    term('损耗', batch.reported_loss_g ?? batch.independent_loss_g),
    Number(batch.difference_g || 0) ? term('差额', batch.difference_g) : '',
  ].filter(Boolean)
  return left.length && right.length ? `${left.join(' + ')} = ${right.join(' + ')}` : ''
}
