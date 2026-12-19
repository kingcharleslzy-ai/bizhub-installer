import { useDoc, useList } from 'frappe-ui'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { useViewSource, type ReportReply } from './documents'
import { SHIPMENT_KIND_FILTERS, SHIPMENT_KIND_TAGS as KIND_TAGS } from '@bizhub-desktop-profile/pageConfig'

export type ShipmentDirection = 'sending' | 'receiving' | 'pending'

export interface ShipmentRow {
  name: string
  awb_number?: string | null
  creation?: string
  docstatus?: number
  description_of_content?: string | null
  tracking_status_info?: string | null
  shipment_amount?: number | null
  delivery_customer?: string | null
  delivery_supplier?: string | null
  pickup_customer?: string | null
  pickup_supplier?: string | null
  business_kind?: string | null
  direction?: string | null
  counterparty_name?: string | null
  product_summary?: string | null
  bizhub_logistics_sender?: string | null
  bizhub_logistics_receiver?: string | null
  bizhub_logistics_order_time?: string | null
  bizhub_logistics_pickup_time?: string | null
  bizhub_logistics_signed_time?: string | null
  bizhub_logistics_latest_event?: string | null
  bizhub_logistics_manual_received_on?: string | null
}

export interface ShipmentDocument extends ShipmentRow {
  carrier_service?: string | null
  bizhub_logistics_remark?: string | null
  bizhub_logistics_weight_kg?: string | null
  bizhub_logistics_customer_order_no?: string | null
  bizhub_logistics_billing_tail?: string | null
  bizhub_logistics_routes?: { name: string; event_time?: string | null; status_text?: string | null; location?: string | null; remark?: string | null }[]
  shipment_delivery_note?: { delivery_note: string }[]
  bizhub_logistics_business_links?: { link_doctype: string; link_name: string }[]
}

export type ShipmentDirectionFilter = '' | ShipmentDirection
export { SHIPMENT_KIND_FILTERS }

/** 运单和它认到的业务单据合读（报表 Shipment Business），列表、统计、抽屉共用。
 * 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。 */
export function useShipmentRows() {
  return useViewSource<ShipmentRow[]>('logistics.overview', 'shipments', () => ({}), {
    cacheKey: ['desktop-shipment-rows'],
    transform: reply => ((reply as unknown as ReportReply<ShipmentRow>).result || []) as ShipmentRow[],
  })
}

export function useShipment(name: string) {
  return useDoc<ShipmentDocument>({ doctype: 'Shipment', name })
}

/** 运单上的评论（人工确认收到、撤销都由运单自己留一条评论）。 */
export function useShipmentComments(name: string) {
  return useList<{ name: string; content: string; creation: string; comment_email?: string }>({
    doctype: 'Comment',
    fields: ['name', 'content', 'creation', 'comment_email'],
    filters: { reference_doctype: 'Shipment', reference_name: name, comment_type: 'Comment' },
    orderBy: 'creation desc',
    limit: 50,
    cacheKey: ['desktop-shipment-comments', name],
  })
}

export function shipmentDirection(row: ShipmentRow): ShipmentDirection {
  const value = row.direction
  return value === 'sending' || value === 'receiving' ? value : 'pending'
}

/** 寄出日：下单时间，没记的按揽收时间（和服务端按月合计同一条）；两样都没有返回空，归“未标日期”。 */
export function shipmentDate(row: ShipmentRow): string {
  return String(row.bizhub_logistics_order_time || row.bizhub_logistics_pickup_time || '').slice(0, 10)
}

/** 对方：登记名优先，其次运单上的原生客户／供应商，最后是寄收件人原文（标成没认到登记名）。 */
export function shipmentParty(row: ShipmentRow): { text: string; known: boolean } {
  const sending = shipmentDirection(row) !== 'receiving'
  const registered = row.counterparty_name
  if (registered) return { text: registered, known: true }
  const raw = sending ? row.bizhub_logistics_receiver : row.bizhub_logistics_sender
  return { text: raw || '对方未记', known: false }
}

export function shipmentState(row: ShipmentRow): 'signed' | 'manual' | 'cancelled' | 'moving' {
  if (row.bizhub_logistics_signed_time) return 'signed'
  if (row.bizhub_logistics_manual_received_on) return 'manual'
  if (/取消|退回/.test(row.tracking_status_info || '')) return 'cancelled'
  return 'moving'
}

// 业务标签：说法和含义照样机（销售办成了是绿、外发回来是安排中的蓝、退货要留意、私人和其他是普通说明）。

const GENERIC_CARGO = new Set(['顺丰特快', '顺丰标快', '特快', '标快', '物品', '文件'])

/** 列表里的一行：日期、对方、业务、货物、运费、状态；另带总监表格筛选认的几个栏（logistics.shipments）。 */
export function shipmentListRow(raw: ShipmentRow, thisYear: number) {
  const date = shipmentDate(raw)
  const party = shipmentParty(raw)
  const state = shipmentState(raw)
  const summary = String(raw.product_summary || '').trim()
  const cargo = String(raw.description_of_content || '').trim()
  const kind = KIND_TAGS[String(raw.business_kind || '')]
  const shortDay = (value?: string | null) => {
    const text = String(value || '').slice(0, 10)
    return text.startsWith(`${thisYear}-`) ? text.slice(5) : text
  }
  const status = state === 'signed' ? { text: `${shortDay(raw.bizhub_logistics_signed_time)} 已签收`, meaning: 'done' as TagMeaning }
    : state === 'manual' ? { text: `${shortDay(raw.bizhub_logistics_manual_received_on)} 已收到`, meaning: 'done' as TagMeaning }
      : state === 'cancelled' ? { text: raw.tracking_status_info || '已取消', meaning: 'info' as TagMeaning }
        : { text: raw.tracking_status_info || '还在路上', meaning: 'plan' as TagMeaning }
  return {
    key: raw.name,
    date,
    day: shortDay(date) || '未标日期',
    direction: shipmentDirection(raw),
    party: party.text,
    partyKnown: party.known,
    kindLabel: kind?.label || '还没对上业务',
    kindMeaning: kind?.meaning || 'notice' as TagMeaning,
    kindQuiet: !kind,
    goods: summary || (GENERIC_CARGO.has(cargo) ? '' : cargo),
    fee: Number(raw.shipment_amount) || 0,
    state,
    status: status.text,
    statusMeaning: status.meaning,
    // 总监表格筛选沿用原数据集的栏位
    waybill_no: String(raw.awb_number || ''),
    shipment_direction: shipmentDirection(raw),
    business_product: summary || cargo,
    status_text: String(raw.tracking_status_info || ''),
    latest_time: String(raw.bizhub_logistics_latest_event || raw.bizhub_logistics_signed_time || raw.bizhub_logistics_pickup_time || raw.bizhub_logistics_order_time || ''),
  }
}
export type ShipmentListRow = ReturnType<typeof shipmentListRow>

export interface ShipmentBusinessDoc { doctype: string; name: string; date: string; party: string; count: number }

// 库存单据种类的中文说法（ERPNext 原生种类名）。
const STOCK_ENTRY_TYPES: Record<string, string> = {
  'Material Transfer': '移库', 'Material Issue': '出库', 'Material Receipt': '入库', 'Send to Subcontractor': '发委外',
  'Material Transfer for Manufacture': '领料', 'Manufacture': '完工', 'Repack': '改包装',
}

// 原生运单负责方用同一组有效挂接算标签、方向和对方；只返回当前用户能看的原单。
export function useShipmentBusinessDocs(name: string) {
  const read = useViewSource<Omit<ShipmentBusinessDoc, 'count'>[]>('logistics.overview', 'documents', () => ({ shipment: name }), {
    cacheKey: ['desktop-shipment-docs', name],
    transform: reply => ((reply as unknown as ReportReply<Omit<ShipmentBusinessDoc, 'count'>>).result || []),
  })
  return {
    reads: [read],
    reload: () => read.reload(),
    docs: (): ShipmentBusinessDoc[] => {
      const grouped = new Map<string, ShipmentBusinessDoc>()
      for (const doc of read.data || []) {
        const row = { ...doc, date: String(doc.date || ''), party: doc.doctype === 'Stock Entry' ? STOCK_ENTRY_TYPES[doc.party] || doc.party : doc.party }
        const key = row.doctype === 'Stock Entry' ? `${row.doctype}:${row.date}:${row.party}` : `${row.doctype}:${row.name}`
        const current = grouped.get(key)
        grouped.set(key, current ? { ...current, count: current.count + 1 } : { ...row, count: 1 })
      }
      return [...grouped.values()].sort((a, b) => a.date.localeCompare(b.date))
    },
  }
}
