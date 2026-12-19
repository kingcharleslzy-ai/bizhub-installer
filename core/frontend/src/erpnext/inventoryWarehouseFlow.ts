export interface FlowRow {
  voucher_type: string
  voucher_no: string
  posting_date: string
  item_code: string
  warehouse: string
  n: number
  qty: number
  /** 盘点差额为零时，显示盘点后的结存。 */
  after: number
}

export interface FlowItem {
  name: string
  item_name: string
  stock_uom: string
  weight_per_unit?: number
}

export interface WarehouseFlowRow extends FlowRow {
  key: string
  itemCodes: string[]
  pieces: number
}

export interface FlowEntry {
  purpose: string
  bizhub_source_key?: string
  bizhub_source?: string
}

export const hasFlow = (qty: number) => Math.abs(qty) > 0.0005

// 迁入时的落位和换单位有正式来源键。有些旧按件货品没有单件克重，不能从净克数反认这两类凭证。
const openingConversion = /^bos:inventory:(opening-distribution|uom-switch):/

export function netWarehouseFlow(
  rows: FlowRow[],
  items: ReadonlyMap<string, FlowItem>,
  entries: ReadonlyMap<string, FlowEntry>,
  warehouses: readonly string[],
  pieceUnit: string,
  visibleItems?: readonly string[],
): WarehouseFlowRow[] {
  const visibleWarehouses = new Set(warehouses)
  const visible = visibleItems && new Set(visibleItems)
  const repackWarehouses = new Map<string, Set<string>>()
  const inputWarehouses = new Map<string, Set<string>>()
  for (const row of rows) {
    const entry = entries.get(row.voucher_no)
    if (row.voucher_type !== 'Stock Entry' || entry?.purpose !== 'Repack' || !row.qty) continue
    const places = repackWarehouses.get(row.voucher_no) || new Set<string>()
    places.add(row.warehouse)
    repackWarehouses.set(row.voucher_no, places)
    if (row.qty < 0 && entry.bizhub_source?.startsWith('platinum_inbound:')) {
      const inputs = inputWarehouses.get(row.voucher_no) || new Set<string>()
      inputs.add(row.warehouse)
      inputWarehouses.set(row.voucher_no, inputs)
    }
  }

  const groups = new Map<string, { row: WarehouseFlowRow; qty: number; pieces: number; balance: boolean }>()
  for (const row of rows) {
    if (!visibleWarehouses.has(row.warehouse)) continue
    const entry = row.voucher_type === 'Stock Entry' ? entries.get(row.voucher_no) : undefined
    if (entry?.purpose === 'Repack' && (
      openingConversion.test(entry.bizhub_source_key || '') || (repackWarehouses.get(row.voucher_no)?.size || 0) < 2
    )) continue

    const item = items.get(row.item_code)
    if (!item) continue
    const selected = !visible || visible.has(row.item_code)
    const key = `${row.voucher_type}|${row.voucher_no}|${row.warehouse}`
    const counted = row.voucher_type === 'Stock Reconciliation' && !hasFlow(row.qty)
    if (counted) {
      const countKey = `${key}|${row.item_code}`
      if (selected) groups.set(countKey, {
        row: { ...row, key: countKey, qty: 0, itemCodes: [row.item_code], pieces: 0 }, qty: 0, pieces: 0, balance: true,
      })
      continue
    }

    // 回库重新包装中，产出落回投入仓的是留存余料，独立记一笔进。
    // 其余先在该页全部货品上认净移动，再用所选品类收窄显示。
    const retained = entry?.purpose === 'Repack' && row.qty > 0 && inputWarehouses.get(row.voucher_no)?.has(row.warehouse)
    const moveKey = retained ? `${key}|retained` : key
    if (!groups.has(moveKey)) groups.set(moveKey, {
      row: { ...row, key: moveKey, qty: 0, itemCodes: [], pieces: 0 }, qty: 0, pieces: 0, balance: false,
    })
    const group = groups.get(moveKey)!
    const byPiece = item.stock_uom === pieceUnit
    const qty = Number(row.qty) * (byPiece ? Number(item.weight_per_unit || 0) : 1)
    const pieces = byPiece ? Number(row.qty) : 0
    group.qty += qty
    group.pieces += pieces
    if (selected) {
      group.row.qty += qty
      group.row.pieces += pieces
      if (row.qty && !group.row.itemCodes.includes(row.item_code)) group.row.itemCodes.push(row.item_code)
    }
  }

  return [...groups.values()]
    .filter(({ row, qty, pieces, balance }) => balance ||
      ((hasFlow(qty) || hasFlow(pieces)) && (hasFlow(row.qty) || hasFlow(row.pieces))))
    .map(({ row }) => ({
      ...row, qty: hasFlow(row.qty) ? row.qty : 0, pieces: hasFlow(row.pieces) ? row.pieces : 0,
    }))
}
