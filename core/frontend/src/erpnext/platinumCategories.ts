import { computed, type Ref } from 'vue'
import { sayUom } from '@/utils/salesDisplay'
import { useGroupItemBalances, useGroupItems, usePageWarehouses, useSubGroups, type GroupItem } from './inventory'
import type { CategoryPageConfig } from './inventoryProfile'

export interface ItemRow { item: GroupItem; qty: number[] }
type Cell = { pieces: number; qty: number; estimate: number }
type Group = { name: string; weightOnly: boolean; cells: Cell[]; items: ItemRow[] }
type Subtype = Group & { key: string; label: string; prefix: string }
export type Category = Group & { subtypes: Subtype[] }

export function usePlatinumCategories(cfg: CategoryPageConfig, date: Ref<string>) {
  const items = useGroupItems(cfg.itemGroup)
  const subGroups = useSubGroups(cfg.itemGroup)
  const warehouses = usePageWarehouses(cfg)
  const warehouseNames = computed(() => (warehouses.data || []).map(w => w.name))
  const balances = useGroupItemBalances(warehouseNames, computed(() => items.data), date, cfg)
  const placeOf = computed(() => new Map((warehouses.data || []).map(w => [w.name, cfg.warehouses.findIndex(p => p.warehouse === w.warehouse_name)])))
  const itemRows = computed(() => {
    const byItem = new Map((items.data || []).map(item => [item.name, item]))
    const rows = new Map<string, ItemRow>()
    for (const bal of balances.data || []) {
      const index = placeOf.value.get(bal.warehouse) ?? -1
      const item = byItem.get(bal.item_code)
      if (!item || index < 0 || Math.abs(bal.qty) < 0.0005) continue
      const row = rows.get(item.name) || { item, qty: cfg.warehouses.map(() => 0) }
      row.qty[index] = (row.qty[index] || 0) + Number(bal.qty)
      rows.set(item.name, row)
    }
    return [...rows.values()]
  })
  const counted = cfg.warehouses.map(w => w.counted !== false)
  function stock(group: Group) {
    return group.cells.reduce((sum, cell, index) => {
      if (counted[index]) { sum.pieces += cell.pieces; sum.qty += cell.qty + cell.estimate }
      return sum
    }, { pieces: 0, qty: 0 })
  }
  function group(name: string): Group {
    return { name, weightOnly: true, cells: cfg.warehouses.map(() => ({ pieces: 0, qty: 0, estimate: 0 })), items: [] }
  }
  function add(target: Group, row: ItemRow) {
    const { item } = row
    const count = cfg.countOnlyGroups?.includes(item.item_group)
    const byCount = count && sayUom(item.stock_uom) === (cfg.pieceUnit || '件')
    const weight = cfg.weightOnlyGroups?.includes(item.item_group) || (count && !byCount)
    if (!weight) target.weightOnly = false
    target.items.push(row)
    target.cells.forEach((cell, index) => {
      const q = row.qty[index] || 0
      if (byCount) {
        cell.pieces += q
        cell.estimate += q * Number(item.weight_per_unit || 0)
      } else {
        cell.qty += q
        if (!weight && q > 0.0005) cell.pieces++
      }
    })
  }
  const categories = computed(() => {
    const known = new Set(subGroups.data?.map(g => g.name))
    const byName = new Map<string, Category>()
    for (const row of itemRows.value) {
      const source = row.item.item_group
      const name = cfg.showUnder?.[source] || (known.has(source) ? source : cfg.title + '（没挂子组）')
      let category = byName.get(name)
      const models = cfg.subtypes?.[name]
      if (!category) {
        const subtypes = (models || []).map(model => ({ ...group(model.label), ...model, key: model.prefix }))
        category = { ...group(name), subtypes }
        byName.set(name, category)
      }
      add(category, row)
      if (models?.length) {
        let subtype = category.subtypes.find(model => model.prefix && row.item.item_name.startsWith(model.prefix))
        if (!subtype) {
          subtype = category.subtypes.find(model => !model.prefix)
          if (!subtype) {
            subtype = { ...group('其他型号'), label: '其他型号', key: '', prefix: '' }
            category.subtypes.push(subtype)
          }
        }
        add(subtype, row)
      }
    }
    return [...byName.values()].sort((a, b) => Number(a.weightOnly) - Number(b.weightOnly)
      || stock(b).pieces - stock(a).pieces || stock(b).qty - stock(a).qty || a.name.localeCompare(b.name, 'zh'))
  })
  return { items, warehouses, warehouseNames, balances, itemRows, categories, stock, reads: [items, subGroups, warehouses, balances] }
}
