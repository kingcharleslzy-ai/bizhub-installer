// 只归并展示。金额、收款余额和逐块明细都来自原销售单。
import type { SalesDocument } from './sales'
import { sourceMessageKey } from './documents'
import { isWeightUnit, waybillFromNote } from './lineDetails'
import { sumAmount } from '@/utils/salesDisplay'

export interface SalesBatch extends SalesDocument {
  members?: SalesDocument[]
}

// 同批只认两样正式记录（#4030）：同一条来源消息、同一张发货单。原来还从备注、货品说明里截运单号，按来源键前缀、
// 订单号＋运单拼键，属于从文字猜；核对后发现极少数靠截运单号合上的组，
// 实际是搬迁时销售单漏带了来源消息，已按来源消息补搬决定包补上。总监查账按同样三栏归并。
function batchKeys(doc: SalesDocument) {
  const [line] = doc.items || []
  if (!doc.customer || doc.items?.length !== 1 || !line?.batch_no
    || !isWeightUnit(line.stock_uom || line.uom)
    || !(Math.abs(line.qty) === 1 || isWeightUnit(line.uom))) return []
  const scope = [doc.customer, doc.posting_date, Boolean(doc.is_return), Math.sign(doc.grand_total), doc.payer_entity || '']
  const refs: string[][] = []
  const message = messageOf(doc)
  if (message) refs.push(['message', message])
  if (line.delivery_note) refs.push(['delivery', line.delivery_note])
  return refs.map(ref => JSON.stringify([...scope, ...ref]))
}

function messageOf(doc: SalesDocument) {
  const explicit = doc.bizhub_source_message?.trim()
  return explicit ? (sourceMessageKey(explicit) || (/^\d+$/.test(explicit) ? `wechat:${explicit}` : explicit))
    : sourceMessageKey(doc.bizhub_source_key || '')
}

// 发货单（按月按总数开票的客户平时只建发货单，不逐张开销售单）：同客户、同日期，
// 同一客户订单号、同一运单、同一原消息或同一来源批次的算同一批。退回入库单不并。
function deliveryKeys(doc: SalesDocument) {
  if (doc.is_return) return []
  const scope = [doc.customer || '', doc.posting_date]
  const source = doc.bizhub_source_key || ''
  const explicit = doc.bizhub_source_message?.trim()
  const message = explicit ? (sourceMessageKey(explicit) || (/^\d+$/.test(explicit) ? `wechat:${explicit}` : explicit))
    : sourceMessageKey(source)
  const batch = /^(opening:sales_batches:[^:]+|bos:inventory:move:[^:]+)(?::|$)/.exec(source)?.[1]
  const waybill = doc.lr_no?.trim() || waybillFromNote(doc.remarks)
  const refs: string[][] = []
  if (doc.po_no?.trim()) refs.push(['order', doc.po_no.trim()])
  if (waybill) refs.push(['waybill', waybill])
  if (message) refs.push(['message', message])
  if (batch) refs.push(['batch', batch])
  return refs.map(ref => JSON.stringify([...scope, ...ref]))
}

export function salesBatches(docs: SalesDocument[]): SalesBatch[] {
  return joinBatches(docs, batchKeys, (row, line) => ({ ...line, sourceInvoice: row.name }))
}

/** 同批发货：逐块明细带上各自的发货单，点开能进原单。 */
export function deliveryBatches(docs: SalesDocument[]): SalesBatch[] {
  return joinBatches(docs, deliveryKeys, (row, line) => ({ ...line, sourceDelivery: row.name }))
}

function joinBatches(docs: SalesDocument[], keysOf: (doc: SalesDocument) => string[],
  lineOf: (row: SalesDocument, line: SalesDocument['items'][number]) => SalesDocument['items'][number]): SalesBatch[] {
  // 一张单可同时带订单号和发货单，两个证据相交时连接同一批。
  const parents = docs.map((_, index) => index)
  function root(index: number): number {
    while (parents[index] !== index) {
      parents[index] = parents[parents[index]!]!
      index = parents[index]!
    }
    return index
  }
  const links = new Map<string, number>()
  docs.forEach((doc, index) => {
    for (const key of keysOf(doc)) {
      const previous = links.get(key)
      if (previous === undefined) links.set(key, index)
      else parents[root(index)] = root(previous)
    }
  })
  const batches = new Map<number, SalesDocument[]>()
  docs.forEach((doc, index) => {
    const id = root(index)
    const batch = batches.get(id)
    if (batch) batch.push(doc)
    else batches.set(id, [doc])
  })
  return [...batches.values()].map(members => {
    const doc = members[0]!
    if (members.length === 1) return doc
    return { ...doc, members, grand_total: sumAmount(members.map(row => row.grand_total)),
      outstanding_amount: sumAmount(members.map(row => row.outstanding_amount)),
      items: members.flatMap(row => row.items.map(line => lineOf(row, line))) }
  })
}
