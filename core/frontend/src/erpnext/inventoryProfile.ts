import type { GroupItem, ItemBalance } from './inventory'
import { computed, onMounted } from 'vue'
import { ensureErpnextSession, erpnextBoot } from './session'
import type { ConsumablesConfig } from './consumables'
import type { LifecycleConfig } from '@bizhub-shared/businessIcons'

// 企业自己的页面配置（库存各页认哪个货品分组、哪几个仓库、怎么说）：和品类色同一份企业私有配置（bizhub_profile_pack），
// 部署时写进站点配置，启动数据带过来。通用代码里不写企业的货品名、仓库名；没配就没有这几页。

export interface InventoryWarehouse {
  /** ERPNext 仓库名（不带公司缩写，比如“原料库”）。 */
  warehouse: string
  /** 页面上的说法（在库、废料……）。 */
  label: string
  /** 算不算在库：废料、在外加工这类写 false，单列、不进在库合计。 */
  counted?: boolean
}

interface PageBase {
  /** 地址里的名字：/bizhub/inventory/<key>。 */
  key: string
  title: string
  /** ERPNext 货品分组（连下级分组一起认）。 */
  itemGroup: string
  /** 怎么数（块、片、件）。 */
  pieceUnit?: string
  anomalySearch?: string
}

/** 逐块：一个批次一行（一件物料一个批次），按入库月分组。 */
export interface BatchPageConfig extends PageBase {
  form: 'batch'
  warehouses: InventoryWarehouse[]
  furnaceSizes?: { value: string; label: string }[]
  /** 手机经营页按大小分开数的品类（如同一品类分大件、小件）；不给就只按品类数。 */
  sizedCategories?: string[]
  lifecycle?: LifecycleConfig
  /** 批次号在页面上叫什么；不给叫“批次号”。 */
  batchIdLabel?: string
}

/** 规格×库位：一个货品（规格）一行，一列是一个或几个仓库合起来（加工中＝未上盘＋已上盘这种）。 */
export interface MatrixColumn {
  label: string
  /** ERPNext 仓库名（不带公司缩写）。 */
  warehouses: string[]
  /** 算不算可卖：次品、废品写 false，单独合计。 */
  counted?: boolean
}
export interface MatrixPageConfig extends PageBase {
  form: 'matrix'
  subcontractingWarehouses?: string[]
  /** 页头那个数叫什么（“可卖”）。 */
  countedLabel?: string
  columns: MatrixColumn[]
  /** 切出来之前那块原料叫什么；不给叫“原料”。 */
  cutSourceLabel?: string
}

/** 按类：货品分组下面一个子组一类（容器、盖、金属丝……），每类几件、多少克；点一类看这一类里逐件。 */
export interface CategoryPageConfig extends PageBase {
  form: 'category'
  subcontractingWarehouses?: string[]
  warehouses: InventoryWarehouse[]
  /** 按克类（金属丝这类）：只显示克重，不数件、不进件数合计。 */
  weightOnlyGroups?: string[]
  /** 按件类（配件等，没编号、克数是预估）：库存按件记，显示件数、进件数合计，克数写“约 X 克（预估）”＝件数×ERPNext 单件重量。 */
  countOnlyGroups?: string[]
  /** 页面上并成一类：这个子组的货算进哪一类显示（“搅拌器（按类）”的 51 件和逐件称重的“搅拌器”6 件并成一行“搅拌器 57”）。 */
  showUnder?: Record<string, string>
  subtypes?: Record<string, { label: string; prefix: string }[]>
  /** 页头另给的关联入口；不给就不显示这个链接。 */
  processingLink?: { to: string; label: string }
}

export type InventoryPageConfig = BatchPageConfig | MatrixPageConfig | CategoryPageConfig


interface InventoryProfile {
  inventoryPages?: InventoryPageConfig[]
  consumables?: ConsumablesConfig
}

const inventoryProfile = computed(() => erpnextBoot.value?.bizhub_profile_pack as InventoryProfile | undefined)
export const inventoryPages = computed(() => inventoryProfile.value?.inventoryPages || [])
export const consumablesConfig = computed(() => inventoryProfile.value?.consumables)

export function useInventoryPage<F extends InventoryPageConfig['form']>(form: F) {
  onMounted(() => { void ensureErpnextSession() })
  return computed(() => inventoryPages.value.find(
    (page): page is Extract<InventoryPageConfig, { form: F }> => page.form === form,
  ))
}

export function matrixStock(cfg: MatrixPageConfig, items: GroupItem[], warehouses: { name: string; warehouse_name: string }[], balances: ItemBalance[]) {
  const map = new Map<string, Map<string, number>>()
  const occupied = new Set<string>()
  for (const row of balances) {
    const places = map.get(row.item_code) || new Map<string, number>()
    places.set(row.warehouse, (places.get(row.warehouse) || 0) + Number(row.qty))
    if (row.qty) occupied.add(row.warehouse)
    map.set(row.item_code, places)
  }
  const configured = new Set(cfg.columns.flatMap(col => col.warehouses))
  const other = warehouses.filter(w => occupied.has(w.name) && !configured.has(w.warehouse_name))
  const headers = other.length ? [...cfg.columns, {
    label: other.length === 1 ? other[0]!.warehouse_name : '其他仓',
    warehouses: other.map(w => w.warehouse_name), counted: false,
  }] : cfg.columns
  const rows = items.map((item) => {
    const places = map.get(item.name)
    const columns = headers.map((col) => warehouses.filter(w => col.warehouses.includes(w.warehouse_name))
      .map(w => ({ name: w.name, label: w.warehouse_name, qty: places?.get(w.name) || 0 })))
    const cells = columns.map((parts) => parts.reduce((sum, part) => sum + part.qty, 0))
    const counted = cells.reduce((sum, qty, index) => sum + (headers[index]?.counted === false ? 0 : qty), 0)
    const total = [...(places?.values() || [])].reduce((sum, qty) => sum + qty, 0)
    return { item, code: item.name, total, label: item.item_name, columns, cells, counted }
  })
  return { headers, rows }
}
