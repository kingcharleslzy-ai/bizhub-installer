import { PROCUREMENT_CATEGORY_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { Coins, Droplets, Flame, FlaskConical, Layers, Package, type LucideIcon } from '@lucide/vue'
import { businessIconFor, genericBusinessIcons, iconForText } from '@bizhub-shared/businessIcons'
import { profileBusinessIcons } from '@bizhub-profile/businessIcons'

// 图标映射只在 shared-frontend 一处维护：通用词在 @bizhub-shared/businessIcons，
// 企业专用图标经 @bizhub-profile/businessIcons 取，启动时由 main.ts 注册。
// 这里按原来的键名导出给电脑端页面用。

export const businessIcons = { ...genericBusinessIcons, ...profileBusinessIcons.icons } as typeof genericBusinessIcons & {
  crystal: LucideIcon
  wafer: LucideIcon
  growth: LucideIcon
  processing: LucideIcon
  coating: LucideIcon
  platinum: LucideIcon
  crucible: LucideIcon
  rawMaterial: LucideIcon
  consumable: LucideIcon
}

export type BusinessIconKey = keyof typeof businessIcons

export function getBusinessIcon(key: BusinessIconKey): LucideIcon {
  return businessIcons[key]
}

export { businessIconFor, iconForText }

// 采购物料类别：主数据 material_items.category 线上是车间口径（growth/processing/…），
// 不是采购页要的类别，这里按品名一处维护（W36）。顺序即优先级，未命中归“其他”。
export type ProcurementCategory = 'raw' | 'platinum' | 'furnace' | 'consumable' | 'wafer' | 'other'

export const PROCUREMENT_CATEGORIES: ReadonlyArray<{ key: ProcurementCategory; label: string; icon: LucideIcon }> = [
  { key: 'raw', label: '原料', icon: FlaskConical },
  { key: 'platinum', label: PROCUREMENT_CATEGORY_LABELS.platinum, icon: Coins },
  { key: 'furnace', label: PROCUREMENT_CATEGORY_LABELS.furnace, icon: Flame },
  { key: 'consumable', label: '加工耗材', icon: Droplets },
  { key: 'wafer', label: PROCUREMENT_CATEGORY_LABELS.wafer, icon: Layers },
  { key: 'other', label: '其他', icon: Package },
]

// 采购类别由采购 Owner 按品名归好（后端 procurement_category，行里的 category 字段），这里只管标签和图标。
export function procurementCategoryMeta(key: ProcurementCategory) {
  return PROCUREMENT_CATEGORIES.find((item) => item.key === key) || PROCUREMENT_CATEGORIES[PROCUREMENT_CATEGORIES.length - 1]!
}
