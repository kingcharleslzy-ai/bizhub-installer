import { computed } from 'vue'
import { siteToday } from './documents'
import { useStockShipments } from './sales'

interface Hotness { orders90: number; soldQty: number; lastDate: string }
interface StockRow { code: string; counted: number; total: number; label: string }

function startOfWindow(today: string, days: number) {
  const start = new Date(today + 'T00:00:00Z')
  start.setUTCDate(start.getUTCDate() - Math.max(days - 1, 0))
  return start.toISOString().slice(0, 10)
}

export function useItemHotness() {
  const today = siteToday()
  const dates: [string, string] = [startOfWindow(today, 90), today]
  const reads = [useStockShipments('Delivery Note', dates), useStockShipments('Sales Invoice', dates)]
  const map = computed(() => {
    const result = new Map<string, Hotness>()
    if (!reads.every(read => read.data && !read.error)) return result
    for (const read of reads) {
      for (const doc of new Map(read.data?.map(doc => [doc.name, doc])).values()) {
        const seen = new Set<string>()
        for (const line of doc.items || []) {
          const qty = Number(line.stock_qty)
          if (!(qty > 0) || line.delivery_note || line.dn_detail) continue
          const item = result.get(line.item_code) || { orders90: 0, soldQty: 0, lastDate: '' }
          item.soldQty += qty
          if (!seen.has(line.item_code)) {
            item.orders90++
            seen.add(line.item_code)
          }
          if (doc.posting_date > item.lastDate) item.lastDate = doc.posting_date
          result.set(line.item_code, item)
        }
      }
    }
    return result
  })
  return { reads, map }
}

export function compareByInventory(a: StockRow, b: StockRow) {
  return b.counted - a.counted || b.total - a.total || a.label.localeCompare(b.label, 'zh', { numeric: true })
}

export function compareByRecentHotness(a: StockRow, b: StockRow, map: ReadonlyMap<string, Hotness>) {
  const left = map.get(a.code)
  const right = map.get(b.code)
  return (right?.orders90 || 0) - (left?.orders90 || 0)
    || (right?.lastDate || '').localeCompare(left?.lastDate || '')
    || (right?.soldQty || 0) - (left?.soldQty || 0)
    || b.counted - a.counted || b.total - a.total
    || (a.label < b.label ? -1 : a.label > b.label ? 1 : 0)
}
