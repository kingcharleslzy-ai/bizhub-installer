// 委外加工与外协单据直读 ERPNext：通用扩展包报表 Subcontracting Progress 及原生库存/委外单据。
import { computed, watch } from 'vue'
import { useCall } from 'frappe-ui'
import { erpnextBoot } from './session'
import { useViewSource, type ReportReply } from './documents'

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

export interface SubcontractingOrder {
  name: string
  supplier_name: string | null
  transaction_date: string
  status: 'Open' | 'Partial Material Transferred' | 'Material Transferred' | 'Partially Received' | 'Completed' | 'Closed'
  items: string[]
  received_date: string | null
  /** 还剩在外的数量（扩展包共用读口，和收货过账同一份分配）。 */
  remaining: number
  direct_ship_offset: number
  /** 委外单上的服务行（加工费等）。 */
  services?: string[]
  fee_amount?: number
  /** 对应采购订单的原生已开票比例（0–100）。 */
  per_billed?: number | null
  supplied: { unit: string; qty: number }[]
  accepted: { unit: string; qty: number }[]
  rejected: { unit: string; qty: number }[]
  loss: { unit: string; qty: number }[]
  returned: { unit: string; qty: number }[]
  /** 借料结算（先借加工方的料、后发料抵还；记成只出不进的库存单，不是委外单）：回来＝抵还数量，借还抵平。 */
  borrow_settlement?: boolean
}

function matrixSubcontractingWarehouses(): string[] {
  const pages = ((erpnextBoot.value?.bizhub_profile_pack || {}) as { inventoryPages?: { form?: string; subcontractingWarehouses?: string[] }[] }).inventoryPages || []
  return pages.filter((page) => page.form === 'matrix').flatMap((page) => page.subcontractingWarehouses || [])
}

/** 分规格物料加工：发到企业配置的外协仓的委外订单，发出、收回、报废、损耗（扩展包报表 Subcontracting Progress，按 ERPNext 原生委外单据算）。 */
export function useSubcontractingOrders() {
  // 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
  // 外协仓不用传：报表自己照企业配置里分规格库存页写的外协仓读。
  return useViewSource<ReportReply<SubcontractingOrder>>('procurement.processing', 'orders', () => ({}), {
    immediate: false,
    cacheKey: ['desktop-subcontracting-orders', company()],
  })
}

/** 加工台账右侧详情里逐张列的单据（库存单、委外收货单），一行一件货：货品、批次、数量、从哪个仓到哪个仓。 */
export interface ProcessingDocLine {
  key: string
  item_code: string
  item_name: string
  item_group?: string | null
  batch_no?: string | null
  qty: number
  uom: string
  from?: string | null
  to?: string | null
  rejected?: number
  loss?: number
}

export interface ProcessingDoc {
  doctype: 'Stock Entry' | 'Subcontracting Receipt'
  name: string
  posting_date: string
  stock_entry_type?: string | null
  purpose?: string | null
  remarks?: string | null
  bizhub_source_key?: string | null
  bizhub_source?: string | null
  owner?: string | null
  /** 这张单属于哪一头：发出（外发那一头的单）还是收回。 */
  side: 'out' | 'back'
  lines: ProcessingDocLine[]
}

interface StockEntryRow {
  name: string
  posting_date: string
  stock_entry_type: string | null
  purpose: string | null
  remarks: string | null
  bizhub_source_key?: string | null
  bizhub_source?: string | null
  owner?: string | null
  items?: {
    name: string
    item_code: string
    item_name: string
    item_group: string | null
    batch_no: string | null
    transfer_qty: number
    stock_uom: string
    s_warehouse: string | null
    t_warehouse: string | null
  }[]
  [field: string]: unknown
}

/**
 * 一批外发的库存单：外发主单和各回库主单（报表给的单号）。
 * 企业如配置了事件关联字段（eventKeyField），则同时把同一原事件拆出来的其他库存单一起读回。
 */
export function useStockEntryGroup(sent: string[], back: string[], eventKeyField?: string) {
  const names = [...sent, ...back]
  const heads = useCall<Record<string, unknown>[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: {
      doctype: 'Stock Entry',
      fields: eventKeyField ? ['name', eventKeyField] : ['name'],
      filters: { name: ['in', names] },
      limit_page_length: names.length,
    },
    immediate: false,
    cacheKey: ['desktop-processing-entry-heads', company(), eventKeyField || '', names.join()],
  })
  const keys = () => eventKeyField
    ? [...new Set((heads.data || []).map((row) => row[eventKeyField]).filter((key): key is string => typeof key === 'string' && Boolean(key)))]
    : []
  const entries = useCall<StockEntryRow[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: () => ({
      doctype: 'Stock Entry',
      fields: [
        'name', 'posting_date', 'stock_entry_type', 'purpose', 'remarks', 'bizhub_source_key', 'bizhub_source', 'owner',
        ...(eventKeyField ? [eventKeyField] : []),
        { items: ['name', 'item_code', 'item_name', 'item_group', 'batch_no', 'transfer_qty', 'stock_uom', 's_warehouse', 't_warehouse'] },
      ],
      filters: [['docstatus', '=', 1]],
      or_filters: [['name', 'in', names], ...(eventKeyField && keys().length ? [[eventKeyField, 'in', keys()]] : [])],
      order_by: 'posting_date asc, posting_time asc, name asc',
      limit_page_length: 200,
    }),
    immediate: false,
    cacheKey: ['desktop-processing-entries', company(), eventKeyField || '', names.join()],
  })
  if (names.length) {
    if (eventKeyField) void heads.fetch()
    else void entries.fetch()
  }
  if (eventKeyField) {
    watch(() => heads.data, (data) => { if (data) void entries.fetch() })
  }
  const docs = computed<ProcessingDoc[]>(() => {
    const sentKeys = eventKeyField
      ? new Set((heads.data || []).filter((row) => sent.includes(String(row.name || ''))).map((row) => row[eventKeyField]).filter((k): k is string => typeof k === 'string' && Boolean(k)))
      : new Set<string>()
    return (entries.data || []).map((entry) => {
      const eventKey = eventKeyField ? entry[eventKeyField] : null
      return {
        doctype: 'Stock Entry' as const,
        name: entry.name,
        posting_date: entry.posting_date,
        stock_entry_type: entry.stock_entry_type,
        purpose: entry.purpose,
        remarks: entry.remarks,
        bizhub_source_key: entry.bizhub_source_key ?? null,
        bizhub_source: entry.bizhub_source ?? null,
        owner: entry.owner ?? null,
        side: sent.includes(entry.name) || (typeof eventKey === 'string' && sentKeys.has(eventKey)) ? 'out' as const : 'back' as const,
        lines: (entry.items || []).map((line) => ({
          key: line.name, item_code: line.item_code, item_name: line.item_name, item_group: line.item_group, batch_no: line.batch_no,
          qty: Number(line.transfer_qty || 0), uom: line.stock_uom, from: line.s_warehouse, to: line.t_warehouse,
        })),
      }
    })
  })
  const read = computed(() => ({
    data: eventKeyField
      ? (heads.data && (entries.data || (heads.data && !heads.data.length)) ? docs.value : null)
      : (entries.data ? docs.value : null),
    loading: (eventKeyField ? heads.loading : false) || entries.loading,
    error: (eventKeyField ? heads.error : null) || entries.error,
    reload: () => (eventKeyField ? heads.fetch() : entries.fetch()),
  }))
  return read
}

/** ERPNext 仓库全名带公司缩写后缀（如“外协仓 - XX”），企业配置写的是不带后缀的仓库名。 */
export function warehouseName(name?: string | null) {
  return (name || '').replace(/ - [^-]+$/, '').trim()
}

interface ProgressDocument {
  name: string
  doctype: 'Stock Entry' | 'Subcontracting Receipt'
  posting_date: string
  stock_entry_type: string | null
  remarks: string | null
  items: {
    name: string
    item_code: string
    item_name: string
    batch_no: string | null
    transfer_qty?: number
    qty?: number
    rejected_qty?: number
    process_loss_qty?: number
    stock_uom: string
    s_warehouse?: string | null
    t_warehouse?: string | null
    /** 委外收货单行：合格品进哪个仓。 */
    warehouse?: string | null
  }[]
}

/** 一张委外单的往返单据：扩展包报表 Subcontracting Progress 按单号读（order 筛选时才带 documents），和列表同一个口径。 */
export function useSubcontractingOrderDocuments(order: string) {
  const report = useViewSource<ReportReply<SubcontractingOrder & { documents?: ProgressDocument[] }>>('procurement.processing', 'order',
    () => ({ order }), { cacheKey: ['desktop-subcontracting-order-documents', company(), order] })
  return computed(() => {
    const outside = new Set(matrixSubcontractingWarehouses())
    const documents = report.data?.result?.[0]?.documents
    return {
      data: report.data ? (documents || []).map((doc): ProcessingDoc => ({
        doctype: doc.doctype,
        name: doc.name,
        posting_date: doc.posting_date,
        stock_entry_type: doc.stock_entry_type,
        remarks: doc.remarks,
        // 有一行进企业配置的外协仓的库存单是发料那一头；退回原料的库存单和委外收货单是收回那一头。
        side: doc.doctype === 'Stock Entry' && doc.items.some((line) => outside.has(warehouseName(line.t_warehouse))) ? 'out' : 'back',
        lines: doc.items.map((line) => ({
          key: line.name, item_code: line.item_code, item_name: line.item_name, batch_no: line.batch_no,
          qty: Number(line.transfer_qty ?? line.qty ?? 0), uom: line.stock_uom, from: line.s_warehouse, to: line.t_warehouse ?? line.warehouse,
          rejected: Number(line.rejected_qty || 0), loss: Number(line.process_loss_qty || 0),
        })),
      })) : null,
      loading: report.loading,
      error: report.error,
      reload: () => report.reload(),
    }
  })
}

/** 列表上“给谁加工”点开供应商主页要供应商编号：报表只给名称，按单号一次读回委外单（借料结算是库存单）上的供应商。 */
export function usePartyOfDocuments(doctype: 'Subcontracting Order' | 'Stock Entry', names: () => string[]) {
  const list = useCall<{ name: string; supplier: string | null }[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: () => ({ doctype, fields: ['name', 'supplier'], filters: { name: ['in', names()] }, limit_page_length: names().length }),
    immediate: false,
    cacheKey: ['desktop-processing-suppliers', company(), doctype],
  })
  watch(() => names().join(), (value) => { if (value) void list.fetch() }, { immediate: true })
  return computed(() => new Map((list.data || []).filter((row) => row.supplier).map((row) => [row.name, row.supplier as string])))
}
