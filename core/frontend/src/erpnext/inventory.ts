import { batchLabel as formatBatchLabel } from '@bizhub-shared/presentationText'
import { OBJECT_PROFILE_LABELS, PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { authEpoch } from '@/stores/auth'
import { erpnextBoot } from './session'
// 库存页读 ERPNext 原生：货品按货品分组认，结存读批次余额（get_batch_qty，可带截至日期）、仓库余额（Bin），
// 一件物料的来龙去脉读批次的“序列号和批号”记录（Serial and Batch Bundle）。页面不重放流水、不在我们这边推算结存。
import { computed, reactive, toValue, watch, type MaybeRefOrGetter, type Ref } from 'vue'
import { useCall, useList } from 'frappe-ui'
import type { BatchPageConfig, CategoryPageConfig, InventoryPageConfig, MatrixPageConfig } from './inventoryProfile'
import { humanRemarks, siteToday, useReport, useViewList, viewSourceCall } from './documents'
import { useCompleteList } from './sales'

export interface GroupItem {
  name: string
  item_name: string
  item_group: string
  stock_uom: string
  has_batch_no: 0 | 1
  /** ERPNext 货品自带的单件重量（按件记的东西预估克数用）。 */
  weight_per_unit: number
}

/** 货品分组里的货品（连下级分组）。 */
export function useGroupItems(itemGroup: string, complete = false) {
  const list = useList<GroupItem>({
    doctype: 'Item',
    fields: ['name', 'item_name', 'item_group', 'stock_uom', 'has_batch_no', 'weight_per_unit'],
    filters: { item_group: ['descendants of (inclusive)', itemGroup] } as never,
    ...(complete ? { orderBy: 'name asc' } : {}),
    limit: 5000,
    cacheKey: [complete ? 'desktop-matrix-items' : 'desktop-group-items', itemGroup],
  })
  return complete ? useCompleteList(list) : list
}

/** 矩阵的配置只定列和可卖范围，账面总数包括同公司未分组的实际仓库。 */
export function usePageWarehouses(page: InventoryPageConfig) {
  const company = erpnextBoot.value?.default_company || ''
  const scope = page.form === 'matrix' ? { is_group: 0 } : { warehouse_name: ['in', page.warehouses.map(w => w.warehouse)] }
  const list = useList<{ name: string; warehouse_name: string }>({
    doctype: 'Warehouse',
    fields: ['name', 'warehouse_name'],
    filters: { company, ...scope } as never,
    ...(page.form === 'matrix' ? { orderBy: 'name asc' } : {}),
    limit: page.form === 'matrix' ? 5000 : 100,
    cacheKey: ['desktop-page-warehouses', company, page.key],
  })
  return page.form === 'matrix' ? useCompleteList(list) : list
}

export interface BatchInfo {
  name: string
  item: string
  item_name: string
  description: string | null
  manufacturing_date: string | null
  reference_doctype: string | null
  reference_name: string | null
  disabled?: number
  batch_qty?: number | null
  bizhub_crystal_size?: string | null
}

export const batchFields: (keyof BatchInfo)[] = ['name', 'item', 'item_name', 'description', 'manufacturing_date', 'reference_doctype', 'reference_name', 'disabled', 'batch_qty']

/**
 * 这一页货品分组里的批次身份（属于哪个货品、哪天起的、从哪张单来的）；结存另读，这里不带数量。
 * 在 ERPNext 服务端按批次所属货品的分组筛（Frappe 自带的关联栏筛选 item.item_group），不再把全站批次都拿回来。
 */
export function useBatches(items: Ref<GroupItem[] | null | undefined>, scope: string, includeCrystalSize = false) {
  const fields = [...batchFields]
  if (includeCrystalSize) fields.push('bizhub_crystal_size')
  // 货品还没读回来是 null；读回来了却没有带批次的货品，就问一个不存在的分组，回空表，不让页面一直等。
  const groups = computed(() => items.value
    ? [...new Set(items.value.filter((item) => item.has_batch_no).map((item) => item.item_group))].sort()
    : null)
  const list = useList<BatchInfo>({
    doctype: 'Batch',
    fields,
    filters: () => ({ 'item.item_group': ['in', groups.value?.length ? groups.value : ['']] }) as never,
    limit: 10000,
    immediate: false,
    refetch: false,
    cacheKey: ['desktop-batches', scope, includeCrystalSize],
  })
  watch(groups, (names) => { if (names) list.fetch() }, { immediate: true })
  return list
}

/**
 * 每块（批次）的大小：先看挂它的生长生产轮次“这一轮大小”，没挂生产轮次的看批次自己的“大小”（按配置去掉品名后缀）。
 * 企业在库存页配置里给 ``furnaceSizes`` 才读；电脑版逐批库存页和手机经营页同一读法。
 */
export function useBatchSize(page: BatchPageConfig) {
  const runs = page.furnaceSizes?.length ? useList<{ name: string; crystal_batch: string | null; run_size: string | null }>({
    doctype: 'Production Run',
    fields: ['name', 'crystal_batch', 'run_size'],
    filters: { docstatus: ['<', 2] } as never,
    limit: 10000,
    cacheKey: ['desktop-inventory-production-runs', erpnextBoot.value?.default_company || '', page.key],
  }) : null
  const runByBatch = computed(() => new Map((runs?.data || []).map((run) => [run.crystal_batch, run])))
  const runByName = computed(() => new Map((runs?.data || []).map((run) => [run.name, run])))
  function sizeOf(batch: BatchInfo) {
    const linked = runByBatch.value.get(batch.name)
    const source = batch.reference_doctype === 'Production Run' ? runByName.value.get(batch.reference_name || '') : undefined
    return linked?.run_size || source?.run_size || page.furnaceSizes?.find((size) => batch.bizhub_crystal_size === `${size.value}${PRODUCTION_PAGE_CONFIG.batchSizeSuffix}`)?.value || ''
  }
  return { runs, sizeOf }
}

export interface BatchBalance {
  batch_no: string
  warehouse: string
  qty: number
}

type BatchBalanceRow = { batch?: string; warehouse?: string; balance_qty?: number }

/**
 * ERPNext 原生批次结存，每个配置仓库各读一次。页面取数合同（#4271）：读通用库存页（inventory.stock）登记的
 * batch_balances（账本自带“批次结存历史”，起止日都填所看的那天），总管照同一份取数；企业库存页挂的是同一条。
 */
export function useBatchBalances(warehouses: Ref<string[]>, asOf: Ref<string>, count = 10, scope = 'processing') {
  const calls = Array.from({ length: count }, (_, index) => {
    const warehouse = computed(() => warehouses.value[index])
    const params = () => ({ warehouse: warehouse.value || '', date: asOf.value })
    const call = useReport<{ result: (BatchBalanceRow | unknown[])[] }>(
      viewSourceCall('inventory.stock', 'batch_balances', params()).report,
      () => viewSourceCall('inventory.stock', 'batch_balances', params()).filters, {
        cacheKey: ['desktop-inventory-batch-balance', erpnextBoot.value?.default_company || '', scope, asOf.value, index],
        immediate: false,
        refetch: false,
      })
    watch([warehouse, asOf], ([name]) => {
      if (name) call.fetch()
    }, { immediate: true })
    return call
  })
  return reactive({
    data: computed<BatchBalance[] | null>(() => {
      const active = calls.slice(0, warehouses.value.length)
      if (active.some((call) => !call.data || call.loading)) return null
      // 合计行不是对象，跳过；报表一行是“货品＋仓库＋批次”，和原来按批次给的一样。
      return active.flatMap((call) => (call.data?.result || []).flatMap((row) => !Array.isArray(row) && row && typeof row === 'object' && row.batch
        ? [{ batch_no: row.batch, warehouse: row.warehouse || '', qty: Number(row.balance_qty || 0) }] : []))
        .filter((row) => Math.abs(row.qty) > 0.0005)
    }),
    error: computed(() => calls.slice(0, warehouses.value.length).find((call) => call.error)?.error || ''),
    loading: computed(() => calls.slice(0, warehouses.value.length).some((call) => call.loading)),
    reload: () => Promise.all(calls.slice(0, warehouses.value.length).map((call) => call.reload())),
  })
}

export interface ItemBalance {
  item_code: string
  warehouse: string
  qty: number
}

/**
 * 不分批次的货品（分规格计数、散装和按重器具等）在这几个仓库的结存：今天读 Bin；看过去哪天，读 ERPNext 自带的
 * 库存结存报表（Stock Balance，只问这几个货品），结存在服务端算好（盘点那几行按盘后结存认、含开账），页面不再拉流水自己挑。
 * 按货品问而不是只问今天还有货的那几格：按重器具 11-16 从按克换成按件，按克那批货品今天是 0，可 11-15 的货都在它们身上（验收 11-18）。
 */
export function useItemBalances(warehouses: Ref<string[]>, items: Ref<string[]>, asOf: Ref<string>, page: string | MatrixPageConfig) {
  // 页面取数合同（#4271）：读通用库存页（inventory.stock）登记的 item_bins／item_balances，总管照同一份取数。
  // 矩阵页只问这页的货品；按类、散装不传货品，就是这几个仓库的全部货品（页面再挑自己的）。
  const matrix = typeof page !== 'string'
  const scope = matrix ? page.key + ':all-warehouses' : page
  const params = () => ({ warehouses: warehouses.value, ...(matrix ? { items: items.value } : {}) })
  if (asOf.value !== siteToday()) {
    const date = asOf.value
    const reportParams = () => ({ warehouses: warehouses.value, items: items.value, date })
    const key = (set: string[]) => JSON.stringify([...new Set(set)].sort())
    const report = useReport<BalanceReport>(viewSourceCall('inventory.stock', 'item_balances', reportParams()).report,
      () => viewSourceCall('inventory.stock', 'item_balances', reportParams()).filters, {
        cacheKey: ['desktop-stock-balance-v2', location.host, erpnextBoot.value?.user, authEpoch.value,
          erpnextBoot.value?.default_company, scope, date, date, false, key(warehouses.value), key(items.value)],
        immediate: false,
        refetch: false,
      })
    watch([warehouses, items], ([names, codes]) => {
      if (names.length && codes.length) void report.reload()
    }, { immediate: true })
    return reactive({
      data: computed<ItemBalance[] | null>(() => {
        if (!warehouses.value.length || !items.value.length) return []
        const wanted = new Set(items.value)
        const locations = new Set(warehouses.value)
        return report.data?.result?.filter((row) => wanted.has(row.item_code) && locations.has(row.warehouse))
          .map((row) => ({ item_code: row.item_code, warehouse: row.warehouse, qty: Number(row.bal_qty) }))
          .filter((row) => Math.abs(row.qty) > 0.0005) ?? null
      }),
      loading: computed(() => report.loading),
      error: computed(() => report.error),
      reload: () => report.reload(),
    })
  }

  const stock = useCompleteList(useViewList<{ name: string; item_code: string; warehouse: string; actual_qty: number }>(
    'inventory.stock', 'item_bins', params, {
      immediate: false,
      refetch: false,
      cacheKey: ['desktop-inventory-bins', erpnextBoot.value?.default_company || '', scope, asOf.value],
    }))
  watch(() => [warehouses.value, matrix ? items.value : null] as const, ([names, codes]) => {
    if (names.length && (!codes || codes.length)) void stock.reload()
  }, { immediate: true })
  return reactive({
    data: computed<ItemBalance[] | null>(() => {
      if (matrix && (!warehouses.value.length || !items.value.length)) return null
      if (!warehouses.value.length) return []
      const wanted = new Set(items.value)
      return stock.data?.filter((row) => wanted.has(row.item_code))
        .map((row) => ({ item_code: row.item_code, warehouse: row.warehouse, qty: row.actual_qty })) || null
    }),
    error: computed(() => stock.error || ''),
    loading: computed(() => stock.loading),
    reload: () => stock.reload(),
  })
}

export interface BatchMove {
  voucher_detail_no?: string
  name: string
  item_code?: string
  voucher_type: string
  voucher_no: string
  posting_datetime: string
  warehouse: string
  type_of_transaction: 'Inward' | 'Outward'
  total_qty: number
  entries?: { batch_no: string; qty: number }[]
}

/** 一个批次（一件物料）的来龙去脉：ERPNext 的“序列号和批号”记录，一张单一行，按时间排（按明细里的批号筛，和付款按冲销明细筛同一种读法）。 */
export function useBatchMoves(batch: string, limit = 200) {
  return useCall<BatchMove[], { fields: string; filters: string; order_by: string; limit: number }>({
    url: '/api/v2/document/Serial and Batch Bundle',
    method: 'GET',
    params: {
      fields: JSON.stringify(['name', 'item_code', 'voucher_type', 'voucher_no', 'voucher_detail_no', 'posting_datetime', 'warehouse',
        'type_of_transaction', 'total_qty', { entries: ['batch_no', 'qty'] }]),
      filters: JSON.stringify([
        ['Serial and Batch Entry', 'batch_no', '=', batch],
        ['is_cancelled', '=', 0],
        ['docstatus', '=', 1],
      ]),
      order_by: 'posting_datetime asc, creation asc, name asc',
      limit,
    },
    cacheKey: ['desktop-batch-moves', batch, limit],
  })
}

export const missingBatchLabel = OBJECT_PROFILE_LABELS.missingBatchLabel || '未记录编号'

export function batchLabel(batch: Parameters<typeof formatBatchLabel>[0], missingLabel = missingBatchLabel): string {
  return formatBatchLabel(batch, missingLabel)
}

/** 批次说明里编号后面的话（“编号；为什么归到这里……”），比如废料为什么归进废料库；没有就空。 */
export function batchNote(batch: Pick<BatchInfo, 'description'>): string {
  return humanRemarks((batch.description || '').split('；').slice(1).join('；'))
}

/** 货品分组的下一级子组（按类的那几类），顺序照 ERPNext 分组树。 */
export function useSubGroups(itemGroup: string) {
  return useList<{ name: string }>({
    doctype: 'Item Group',
    fields: ['name'],
    filters: { parent_item_group: itemGroup } as never,
    orderBy: 'lft asc',
    limit: 100,
    cacheKey: ['desktop-sub-groups', itemGroup],
  })
}

/**
 * 一个货品分组里各货品在这几个仓库截至某天的结存：带批次的读批次余额（每仓库一次）再按批次归到货品，
 * 不带批次的按格问带日期结存。按类的页（几百件按重器具）这样只要几次请求，不用一件一问。
 */
export function useGroupItemBalances(warehouses: Ref<string[]>, loadedItems: Ref<GroupItem[] | null | undefined>, asOf: Ref<string>, page: CategoryPageConfig) {
  const items = computed(() => loadedItems.value || [])
  const batchBalances = useBatchBalances(warehouses, asOf, page.warehouses.length, page.key)
  const batches = useBatches(loadedItems, page.key)
  const plainCodes = computed(() => items.value.filter((i) => !i.has_batch_no).map((i) => i.name))
  const plain = useItemBalances(warehouses, plainCodes, asOf, page.key)
  const data = computed<ItemBalance[] | null>(() => {
    if (!batchBalances.data || !batches.data || !plain.data) return null
    const itemOfBatch = new Map(batches.data.map((b) => [b.name, b.item]))
    const wanted = new Set(items.value.filter((i) => i.has_batch_no).map((i) => i.name))
    const sums = new Map<string, ItemBalance>()
    for (const bal of batchBalances.data) {
      const item = itemOfBatch.get(bal.batch_no)
      if (!item || !wanted.has(item)) continue
      const key = `${item}|${bal.warehouse}`
      const row = sums.get(key) || { item_code: item, warehouse: bal.warehouse, qty: 0 }
      row.qty += Number(bal.qty)
      sums.set(key, row)
    }
    return [...sums.values(), ...plain.data]
  })
  const error = computed(() => batchBalances.error || batches.error || plain.error || '')
  return reactive({
    data, error, batches, batchBalances,
    loading: computed(() => batchBalances.loading || batches.loading || plain.loading),
    reload: () => Promise.all([
      ...(batchBalances.error || !batchBalances.data ? [batchBalances.reload()] : []),
      ...(batches.error || !batches.data ? [batches.reload()] : []),
      ...(plain.error || !plain.data ? [plain.reload()] : []),
    ]),
  })
}

interface LifecycleMove extends BatchMove {
  entries: { name: string; batch_no: string; qty: number }[]
}

/** 按货品、仓库和年份读批次凭证。盘点须同时取盘入和盘出，复称时两边都有该批次。 */
export function useLifecycleMoves(items: string[], warehouses: string[], date: string) {
  return useCall<LifecycleMove[], Record<string, string | number>>({
    url: '/api/v2/document/Serial and Batch Bundle',
    method: 'GET',
    params: {
      fields: JSON.stringify(['name', 'voucher_type', 'voucher_no', 'voucher_detail_no', 'posting_datetime', 'warehouse', 'type_of_transaction', 'total_qty', { entries: ['name', 'batch_no', 'qty'] }]),
      filters: JSON.stringify([
        ['item_code', 'in', items],
        ['warehouse', 'in', warehouses],
        ['docstatus', '=', 1],
        ['is_cancelled', '=', 0],
        ['posting_datetime', 'between', [`${date.slice(0, 4)}-01-01 00:00:00`, `${date} 23:59:59`]],
        ['voucher_type', 'in', ['Stock Entry', 'Delivery Note', 'Sales Invoice', 'Stock Reconciliation']],
      ]),
      order_by: 'posting_datetime desc, name desc',
      limit: 10000,
    },
    cacheKey: ['desktop-inventory-lifecycle', items.join(), warehouses.join(), date],
  })
}

export interface StockBalance {
  item_code: string
  warehouse: string
  item_name: string
  stock_uom: string
  opening_qty: number
  in_qty: number
  out_qty: number
  bal_qty: number
  bal_val?: number
}

interface BalanceReport {
  result: StockBalance[]
  columns?: { fieldname: string }[]
  add_total_row?: number | boolean
  skip_total_row?: number | boolean
  truncated?: boolean
  error?: string
}

// ERPNext 原生库存结存报表兼顾开账和库存流水，耗材月结和分规格货品历史结存共用。
export function useStockBalance(
  warehouses: MaybeRefOrGetter<string[]>, from: string, to: string, monthly: boolean, scope: string, immediate = true,
  items?: MaybeRefOrGetter<string[]>,
) {
  const key = (set?: MaybeRefOrGetter<string[]>) => JSON.stringify([...new Set(set ? toValue(set) : [])].sort())
  return useReport<BalanceReport>('Stock Balance', () => ({
    warehouse: toValue(warehouses), from_date: from, to_date: to, include_zero_stock_items: Number(monthly),
    ...(items ? { item_code: toValue(items) } : {}),
  }), {
    cacheKey: ['desktop-stock-balance-v2', location.host, erpnextBoot.value?.user, authEpoch.value,
      erpnextBoot.value?.default_company, scope, from, to, monthly, key(warehouses), key(items)],
    immediate,
    refetch: false,
  })
}

export function useErpTranslations(words: MaybeRefOrGetter<(string | null | undefined)[]>, scope: string) {
  const list = computed(() => [...new Set(toValue(words).filter((word): word is string => Boolean(word)))].sort())
  const translations = useCall<Record<string, string>, { texts: string }>({
    url: '/api/v2/method/bizhub_erp.api.translate',
    params: () => ({ texts: JSON.stringify(list.value) }),
    cacheKey: ['desktop-inventory-translations', scope],
    immediate: false,
    refetch: false,
  })
  watch(list, (value) => { if (value.length) void translations.reload() }, { immediate: true })
  return (word?: string | null) => {
    if (word === 'Sales Invoice') return '销售单'
    return word ? translations.data?.[word] || word : ''
  }
}
