import { useCall } from 'frappe-ui'
import type { LifecycleConfig } from '@bizhub-shared/businessIcons'
import { batchLabel, type BatchInfo, type BatchMove } from './inventory'
import { inventoryPages } from './inventoryProfile'
import { erpnextBoot } from './session'
import { useViewList, viewListCall } from './documents'

// 页面取数合同（#4271）：实物档案的批次、生产轮次、出片凭证读通用实物档案页（inventory.crystal_profile）登记的来源，
// 总管照同一份取数。带“任一条件成立”的走官方 get_list（useList 不带 or_filters）。
const PROFILE = 'inventory.crystal_profile'

function getListParams(sourceId: string, params: Record<string, unknown>) {
  const call = viewListCall(PROFILE, sourceId, params)
  return {
    doctype: call.doctype, fields: call.fields, filters: call.filters,
    ...(call.orFilters.length ? { or_filters: call.orFilters } : {}),
    ...(call.orderBy ? { order_by: call.orderBy } : {}),
    limit_page_length: call.limit,
  }
}

/** 沿用实物档案的正式批次查法，覆盖迁移前缀、批次后缀和说明中的老实物编号。只读查询用 GET，条件短，不用 POST。 */
export function useCrystalBatches(crystal: string) {
  const hasSize = inventoryPages.value.some(page => page.form === 'batch' && page.furnaceSizes?.length)
  return useCall<BatchInfo[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'GET',
    params: getListParams(hasSize ? 'sized_batches' : 'batches', { crystal }),
    cacheKey: ['desktop-crystal-batches', crystal],
  })
}

interface CrystalProfilePack {
  inventoryPages?: { key: string; lifecycle?: LifecycleConfig }[]
  productionStatistics?: { processing?: { finishedWarehouse?: string } }
}

export function crystalInventoryConfig() {
  const pack = erpnextBoot.value?.bizhub_profile_pack as CrystalProfilePack | null
  const lifecycle = pack?.inventoryPages?.find((page) => page.key === 'rough')?.lifecycle
  return {
    ...lifecycle,
    picked: lifecycle?.picked || [],
    sold: lifecycle?.sold || [],
    scrapped: lifecycle?.scrapped || [],
    finishedWarehouse: pack?.productionStatistics?.processing?.finishedWarehouse,
  }
}

export interface StockVoucher {
  name: string
  posting_date: string
  stock_entry_type: string
  purpose: string
  remarks?: string
  bizhub_pickup_target_spec?: string
  bizhub_stock_operator?: string
  bizhub_source_key?: string
  bizhub_source?: string
  items?: {
    name: string
    item_name: string
    qty: number
    uom: string
    t_warehouse?: string
    s_warehouse?: string
    batch_no?: string
    is_finished_item?: number
    bizhub_line_key?: string
  }[]
}

/** 只合并本批次同一张调拨凭证的两个方向。其余流水保持原来的逐行顺序。 */
export function groupCrystalTransfers(moves: BatchMove[], isTransfer: (move: BatchMove) => boolean) {
  const groups = new Map<string, BatchMove[]>()
  for (const move of moves) {
    if (!isTransfer(move)) continue
    const rows = groups.get(move.voucher_no) || []
    rows.push(move)
    groups.set(move.voucher_no, rows)
  }
  return moves.flatMap(move => {
    const rows = groups.get(move.voucher_no)
    if (!rows || move.voucher_type !== 'Stock Entry') return [[move]]
    const outgoing = rows.find(row => row.type_of_transaction === 'Outward')
    if (!outgoing || !rows.some(row => row.type_of_transaction === 'Inward')) return [[move]]
    return move === rows[0] ? [[outgoing, ...rows.filter(row => row !== outgoing)]] : []
  })
}

export interface CrystalSale {
  name: string
  customer: string
  customer_name: string
  is_return: number
  po_no?: string
  lr_no?: string
  transporter_name?: string
  items?: { batch_no?: string; serial_and_batch_bundle?: string; bizhub_customer_shipment_no?: string }[]
}

export interface CrystalRunStage {
  stage: string
  stage_date: string
  idx: number
  operator?: string
  remarks?: string
  voided?: number
}

export interface CrystalRun {
  name: string
  workstation: string
  run_no: string
  crystal_system: string
  run_size?: string
  status: string
  start_date?: string
  end_date?: string
  crystal_weight_g?: number | null
  grade?: string
  historical_inbound_date?: string | null
  historical_inbound_source?: string | null
  stages?: CrystalRunStage[]
}

export interface ZeroWeightLiftScrap {
  runName: string
  date: string
  reason: string
}

/** #4092/#4158：提炉即报废（明确 0 克废晶）不造假库存流水，只按唯一已确认结案炉次＋停用且严零结存、无任何有效库存流水的批次展示。 */
export function zeroWeightLiftScrap(
  batch: Pick<BatchInfo, 'disabled' | 'batch_qty'>,
  runs: readonly CrystalRun[] | null | undefined,
  moves: readonly BatchMove[] | null | undefined,
): ZeroWeightLiftScrap | null {
  if (Number(batch.disabled) !== 1 || batch.batch_qty == null || Number(batch.batch_qty) !== 0) return null
  if (!moves || moves.length > 0 || !runs || runs.length !== 1) return null
  const run = runs[0]!
  if (
    run.status !== '已提炉'
    || run.crystal_weight_g === null
    || run.crystal_weight_g === undefined
    || String(run.crystal_weight_g).trim() === ''
    || Number(run.crystal_weight_g) !== 0
    || !run.historical_inbound_source?.trim()
    || !run.historical_inbound_date?.trim()
  ) {
    return null
  }
  return {
    runName: run.name,
    date: run.historical_inbound_date.trim(),
    reason: '提炉即报废，入库重量 0 克',
  }
}

export function useCrystalRuns(batch: string) {
  return useViewList<CrystalRun>(PROFILE, 'runs', () => ({ batch }), { cacheKey: ['desktop-crystal-runs', batch] })
}

/** 加工凭证的产出行带正式实物编号，独立成品入库和续报未必经过原料批次流水；
 *  搬迁带过来的出片凭证产出行没有实物编号，按原料投入行的批次认。 */
export function useCrystalOutputEntries(batch: BatchInfo, kind: 'processing_slice_count' | 'finished_product', enabled: boolean) {
  const label = batchLabel(batch).toUpperCase()
  return useCall<StockVoucher[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'GET',
    params: getListParams('output_entries', { kind, label, batch: batch.name }),
    cacheKey: ['desktop-crystal-output', batch.name, kind],
    immediate: enabled,
  })
}

/** 正式出片、成品行的关联键在 # 后存实物编号，~ 后是同一实物的行后缀；
 *  产出行没带实物编号时，整张凭证只投入这一件物料的原料，产出就都是这块的。 */
export function crystalOutputLines(entry: StockVoucher, batch: BatchInfo) {
  const crystal = batchLabel(batch).toUpperCase()
  const items = entry.items || []
  const tagged = items.filter((row) => row.t_warehouse && row.bizhub_line_key?.includes('#')
    && row.bizhub_line_key.slice(row.bizhub_line_key.lastIndexOf('#') + 1).split('~')[0]?.toUpperCase() === crystal)
  if (tagged.length) return tagged
  const inputs = new Set(items.filter((row) => row.s_warehouse && row.batch_no).map((row) => row.batch_no))
  return inputs.size === 1 && inputs.has(batch.name)
    ? items.filter((row) => row.t_warehouse && !row.bizhub_line_key?.includes('#'))
    : []
}

/** 出片按日期排好标第几次，再按规格合计（老系统“这块实物切了几次、分别几号、各切多少”）。 */
export function crystalCutSummary<T extends { entry: StockVoucher; rows: NonNullable<StockVoucher['items']> }>(cuts: T[]) {
  const ordered = [...cuts].sort((left, right) =>
    left.entry.posting_date.localeCompare(right.entry.posting_date) || left.entry.name.localeCompare(right.entry.name))
  const totals = new Map<string, { item: string; uom: string; qty: number }>()
  for (const { rows } of ordered) {
    for (const row of rows) {
      const key = `${row.item_name}|${row.uom}`
      const total = totals.get(key) || { item: row.item_name, uom: row.uom, qty: 0 }
      total.qty += Number(row.qty)
      totals.set(key, total)
    }
  }
  return { cuts: ordered.map((cut, index) => ({ ...cut, order: index + 1 })), totals: [...totals.values()] }
}
