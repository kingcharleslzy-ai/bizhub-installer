// 台账一行写一张单：货品先写合计（“某货品 5 块 · 1,233.7 克”），点行首“›”再逐块列（所有者 11-30 批的销售流水改版）。
// 销售、采购、待发货、客户主页、专项对账页、发票、物流的流水表都走这一份，各页不各写一套；详情抽屉照旧逐行全列。
import { SALES_BATCH_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { ref } from 'vue'
import { humanRemarks } from './documents'
import { fmtMoney, fmtNumber, formatDecimalMoney, sayUom } from '@/utils/salesDisplay'

/** 单据明细行里这几栏够算合计和逐块（销售单、发货单、采购单、采购应付单的明细都有）。 */
export interface DocLine {
  sourceInvoice?: string
  sourceDelivery?: string
  delivery_note?: string
  stock_qty?: number
  stock_uom?: string
  item_name?: string
  item_code?: string
  qty?: number | string
  uom?: string
  batch_no?: string
  rate?: number | string
  description?: string
  amount?: number | string
}

const weightUnits = new Set<string>(SALES_BATCH_CONFIG.weightUnits)
export const isWeightUnit = (unit?: string) => weightUnits.has(unit || '')
export function waybillFromNote(note?: string) {
  const pattern = SALES_BATCH_CONFIG.waybillPattern
  return note && pattern ? note.match(pattern)?.[1]?.toUpperCase() : undefined
}

/** 实物编号：批次号里冒号后、@ 前那段。 */
export function crystalIdOf(batch?: string | null): string {
  const label = String(batch || '').split(':').pop() || ''
  return label.split('@')[0]!.trim()
}

function shortName(line: DocLine) {
  const name = line.item_name || line.item_code || ''
  const omission = SALES_BATCH_CONFIG.itemNameOmission
  return (omission ? name.replace(omission, '') : name).trim() || '—'
}
const qty = (line: DocLine) => Number(line.qty || 0)
const number = (value: number) => fmtNumber(value, 3, 'NaN')

/** 货品合计：按品名＋单位分组。按克记、带实物编号的数“块”，同组没写实物编号的另记“＋N 笔”；
 * 片、件这些：一行照旧“品名 · 500 片”，同品名多行写“品名 3 行 · 1,500 片”；几组用“；”隔开。只有一行的单子照旧一行写法。 */
export function lineSummary(lines: DocLine[] = []): string {
  const groups = new Map<string, DocLine[]>()
  for (const line of lines) {
    const key = `${shortName(line)}\u0000${line.uom || ''}`
    groups.set(key, [...(groups.get(key) || []), line])
  }
  return [...groups.values()].map((group) => {
    const first = group[0]!
    const unit = sayUom(first.uom)
    const sum = group.reduce((total, line) => total + qty(line), 0)
    if (isWeightUnit(unit)) {
      const pieces = group.filter((line) => crystalIdOf(line.batch_no)).length
      const loose = group.length - pieces
      const count = pieces ? `${pieces} 块${loose ? `＋${loose} 笔` : ''}` : `${loose} 笔`
      return `${shortName(first)} ${count} · ${number(sum)} ${unit}`
    }
    if (unit === '块' && group.every(line => line.stock_qty != null && isWeightUnit(line.stock_uom || ''))) {
      return `${shortName(first)} ${number(sum)} 块 · ${number(group.reduce((total, line) => total + Number(line.stock_qty), 0))} 克`
    }
    if (group.length === 1) return `${shortName(first)} · ${number(sum)} ${unit}`.trim()
    return `${shortName(first)} ${group.length} 行 · ${number(sum)} ${unit}`.trim()
  }).join('；')
}

export interface LineColumns { spec: string; quantity: string; rate: string }

/** 多行单子按列写（客户主页：货品／规格、数量、单价各占一格，和单行单子上下对齐；所有者 12-14 批）。
 * 规格按出现顺序去重，三种起只写前两种加“等 N 种”，免得撑高行；数量按单位分组合计，记法同 lineSummary；
 * 单价都一样就写这一个价，不一样写最低到最高（0 也是单价，不当空的丢）。 */
export function lineColumns(lines: DocLine[] = []): LineColumns {
  const specs = [...new Set(lines.map(shortName))]
  const spec = specs.length > 2 ? `${specs[0]}、${specs[1]} 等 ${specs.length} 种` : specs.join('、')
  const units = new Map<string, DocLine[]>()
  for (const line of lines) {
    const unit = sayUom(line.uom)
    units.set(unit, [...(units.get(unit) || []), line])
  }
  const quantity = [...units].map(([unit, group]) => {
    const sum = group.reduce((total, line) => total + qty(line), 0)
    if (isWeightUnit(unit)) {
      const pieces = group.filter((line) => crystalIdOf(line.batch_no)).length
      const loose = group.length - pieces
      return `${pieces ? `${pieces} 块${loose ? `＋${loose} 笔` : ''}` : `${loose} 笔`} · ${number(sum)} ${unit}`
    }
    if (unit === '块' && group.every(line => line.stock_qty != null && isWeightUnit(line.stock_uom || ''))) {
      return `${number(sum)} 块 · ${number(group.reduce((total, line) => total + Number(line.stock_qty), 0))} 克`
    }
    return `${number(sum)} ${unit}`.trim()
  }).join('、')
  const rates = lines.map(line => line.rate).filter(rate => rate != null && rate !== '' && Number.isFinite(Number(rate))).map(Number)
  const low = Math.min(...rates)
  const high = Math.max(...rates)
  const rate = !rates.length ? '—' : high - low < 0.005 ? fmtMoney(low) : `${fmtMoney(low)}–${fmtMoney(high)}`
  return { spec, quantity, rate }
}

export interface LineDetail {
  kind: string
  crystal: string
  quantity: string
  rate: string
  reference: string
  amount: string
}

/** 逐块：品类、实物编号、克重或数量、运单号或发货编号（从货品说明里认，先去掉读单写进去的机器标记）、金额。 */
export function lineDetails(lines: DocLine[] = []): LineDetail[] {
  return lines.map((line) => {
    const note = humanRemarks(line.description) || String(line.description || '')
    const waybill = waybillFromNote(note)
    const shipment = note.match(/发货编号\s*([\w-]+)/)?.[1]
    return {
      kind: shortName(line),
      crystal: crystalIdOf(line.batch_no),
      quantity: line.uom === '块' && line.stock_qty != null && isWeightUnit(line.stock_uom || '')
        ? `${number(qty(line))} 块 · ${number(line.stock_qty)} 克` : `${number(qty(line))} ${line.uom || ''}`.trim(),
      rate: line.rate == null || line.rate === '' ? '' : formatDecimalMoney(Number(line.rate)),
      reference: [waybill ? `运单 ${waybill}` : '', shipment ? `发货编号 ${shipment}` : ''].filter(Boolean).join(' · '),
      amount: line.amount == null || line.amount === '' ? '' : formatDecimalMoney(Number(line.amount)),
    }
  })
}

/** 哪几行点开了逐块（按行的编号记）：各页同一种写法。 */
export function useExpandedRows() {
  const open = ref(new Set<string>())
  return {
    isOpen: (key: string) => open.value.has(key),
    toggle(key: string) {
      const next = new Set(open.value)
      if (!next.delete(key)) next.add(key)
      open.value = next
    },
    clear() { open.value = new Set() },
  }
}
