import { erpnextBoot } from './session'
import { call, useCall, useDoc, useList } from 'frappe-ui'
import { computed, reactive, ref, toValue, watch, type MaybeRefOrGetter } from 'vue'
import { siteToday, useViewList } from './documents'
import type { OriginTarget } from './numberOrigin'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'

export interface StocktakeItem {
  name: string
  item_code: string
  item_name: string
  stock_uom: string
  warehouse: string
  batch_no: string | null
  serial_and_batch_bundle: string | null
  current_serial_and_batch_bundle: string | null
  current_qty: number | null
  qty: number
}

export interface Stocktake {
  name: string
  posting_date: string
  posting_time: string
  remarks?: string | null
  items: StocktakeItem[]
}


// 页面取数合同（#4271）：盘点单读通用盘点页（inventory.stocktake）登记的来源，总管照同一份取数。
export function useStocktakeHistory() {
  return useViewList<Stocktake>('inventory.stocktake', 'history', () => ({}), {
    cacheKey: ['desktop-stocktake-history'],
    immediate: false,
    refetch: false,
  })
}

/** 原生盘点单上的盘前数与实盘数：截至那天盘过这几个仓库（可限一件货品）的最近一张。期初单没有可比的实盘，按用途排除。 */
export function useStocktakes(warehouses: string[], date: string, item?: string) {
  return useViewList<Stocktake>('inventory.stocktake', 'latest_take', () => ({ warehouses, date, ...(item ? { item } : {}) }), {
    cacheKey: ['desktop-inventory-stocktakes', erpnextBoot.value?.default_company || '', warehouses.join(), date, 1, item || ''],
  })
}

export function hasStocktakeDifference(before: number | null, counted: number) {
  return before != null && Math.abs(counted - before) >= 0.0005
}

export function stocktakeTitle(before: number | null, counted: number, uom: string): string {
  if (before == null) return '只有实盘数'
  const delta = counted - before
  return hasStocktakeDifference(before, counted)
    ? `实盘${delta > 0 ? '多' : '少'} ${fmtNumber(Math.abs(delta), 3)} ${sayUom(uom)}`
    : '账实一致'
}

interface StocktakePlace {
  label?: string
  warehouses: string[]
  adoptInto?: string
  /** 差多少算差得多：库存关注规则 nativeAttention.stocktake.limits 里同名那条的 limit（和值班台关注同一份数，不另存）。 */
  limitRule?: string
}

export interface StocktakeSheet {
  key: string
  title: string
  itemGroup?: string
  inventoryPage?: string
  groupsFrom?: 'countOnlyGroups' | 'weightOnlyGroups'
  unit: string
  decimal?: boolean
  valuation: 'zero' | 'current'
  batchSuffix?: string
  limitRule?: string
  lines?: (StocktakePlace & { item: string; label: string })[]
  columns?: (StocktakePlace & { label: string })[]
  warehouses?: string[]
  defaultItems?: string[]
  excludeItems?: string[]
}

export interface StocktakeSheetConfig {
  timing: { morningDefault: boolean; morningOffsetDays: number; closeTime: string }
  sheets: StocktakeSheet[]
  checkSheets?: StocktakeCheckSheet[]
}

export function shiftStocktakeDate(value: string, days: number) {
  const day = new Date(`${value}T00:00:00Z`)
  day.setUTCDate(day.getUTCDate() + days)
  return day.toISOString().slice(0, 10)
}

interface StocktakeMaster {
  name: string
  item_name: string
  has_batch_no: 0 | 1
  has_serial_no: 0 | 1
}

interface StocktakeBalance {
  item_code: string
  warehouse: string
  qty: number
  batch_no: string | null
}

interface CountedStock {
  item_code: string
  warehouse: string
  qty: number
  valuation_rate?: number | null
  allow_zero_valuation_rate: 0 | 1
  batch_no?: string
  use_serial_batch_fields?: 1
}

export interface StocktakeDraft {
  name: string
  docstatus: 0 | 1 | 2
  modified: string
  posting_date: string
  posting_time: string
  bizhub_source: string
  bizhub_source_key: string
  items: (StocktakeItem & { quantity_difference: number | string })[]
}

const reconciliation = 'Stock Reconciliation'
const purpose = 'Stock Reconciliation'
const sourcePrefix = 'stocktake-page:'

export function stocktakeSource(sheet: StocktakeSheet, morning: boolean) {
  return `${sourcePrefix}${sheet.key}:${morning ? 'morning' : 'close'}:`
}

// 开盘点时的货品、仓库和系统数是办事前核候选，按页面取数合同的实时例外用服务器当时的数，不登记来源（#4271）。
function useStocktakeEntryData(company: string, groups: string[], warehouseNames: string[]) {
  const items = useList<StocktakeMaster>({
    doctype: 'Item',
    fields: ['name', 'item_name', 'has_batch_no', 'has_serial_no'],
    filters: {
      item_group: groups.length === 1 ? ['descendants of (inclusive)', groups[0]] : ['in', groups],
      disabled: 0, is_stock_item: 1, has_variants: 0,
    },
    limit: 5000,
    cacheKey: ['desktop-stocktake-items', company, groups.join()],
  })
  const warehouses = useList<{ name: string; warehouse_name: string }>({
    doctype: 'Warehouse',
    fields: ['name', 'warehouse_name'],
    filters: { company, warehouse_name: ['in', warehouseNames], is_group: 0, disabled: 0 },
    limit: warehouseNames.length,
    cacheKey: ['desktop-stocktake-warehouses', company, warehouseNames.join()],
  })

  // 办事前现场核对：使用原生盘点取数，每个仓库按过账时刻读一次。
  const balances = warehouseNames.map(() => useCall<StocktakeBalance[], Record<string, string>>({
    url: '/api/v2/method/erpnext.stock.doctype.stock_reconciliation.stock_reconciliation.get_items',
    method: 'GET', immediate: false, refetch: false,
  }))
  async function loadBalances(names: string[], posting_date: string, posting_time: string) {
    const responses = await Promise.all(names.map((warehouse, index) => balances[index]!.submit({
      warehouse, posting_date, posting_time, company,
    })))
    if (responses.some((rows) => !Array.isArray(rows))) throw new Error('系统数没有读完整，请重新载入。')
    return responses.flat()
  }

  return { items, warehouses, loadBalances }
}

export function useStocktakeDrafts(company: MaybeRefOrGetter<string>) {
  // 办事前现场核对：草稿和提交结果以站点当前的单据为准。
  const list = useCall<StocktakeDraft[], Record<string, string | number>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'GET', immediate: false, refetch: false,
  })
  const save = useCall<StocktakeDraft, { doc: Record<string, unknown> }>({
    url: '/api/v2/method/frappe.client.save', method: 'POST', immediate: false, refetch: false,
  })
  const submit = useCall<StocktakeDraft, { doc: StocktakeDraft }>({
    url: '/api/v2/method/frappe.client.submit', method: 'POST', immediate: false, refetch: false,
  })
  const addComment = useCall<unknown, Record<string, string>>({
    url: '/api/v2/method/frappe.desk.form.utils.add_comment', method: 'POST', immediate: false, refetch: false,
  })
  const batchList = useCall<{ name: string; item: string }[], Record<string, string | number>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'GET', immediate: false, refetch: false,
  })

  async function listPage(filters: unknown[], start = 0) {
    const rows = await list.submit({
      doctype: reconciliation, fields: JSON.stringify(['name', 'docstatus', 'modified', 'posting_date', 'bizhub_source']),
      filters: JSON.stringify([['company', '=', toValue(company)], ['purpose', '=', purpose], ...filters]),
      order_by: 'modified desc, name desc', limit_page_length: 50, limit_start: start,
    })
    if (!Array.isArray(rows)) throw new Error('草稿没有读完整，请重试。')
    return rows
  }

  async function listDrafts() {
    const rows: StocktakeDraft[] = []
    for (let start = 0; ; start += 50) {
      const page = await listPage([
        ['docstatus', '=', 0], ['bizhub_source', 'like', `${sourcePrefix}%`],
      ], start)
      rows.push(...page)
      if (page.length < 50) return rows
    }
  }

  async function read(name: string) {
    // 原生表单接口一并返回单据和时间线。v1 的 docs/docinfo 由 frappe-ui 的 call 保留。
    const result = await call<{ docs: StocktakeDraft[]; docinfo: { comments: { content: string }[] } }>(
      'frappe.desk.form.load.getdoc', { doctype: reconciliation, name },
    )
    const doc = result?.docs?.[0]
    if (doc?.name !== name || !result.docinfo) throw new Error('盘点单没有读回，请重试。')
    return { doc, comments: result.docinfo.comments || [] }
  }

  async function saveDraft(existing: StocktakeDraft | undefined, sourceKey: string, source: string,
    postingDate: string, postingTime: string, items: CountedStock[]) {
    const doc = {
      ...existing, doctype: reconciliation, docstatus: 0, company: toValue(company), purpose, set_posting_time: 1,
      posting_date: postingDate, posting_time: postingTime, items,
      bizhub_source: source, bizhub_source_key: sourceKey,
    }
    let saved: StocktakeDraft
    try {
      saved = await save.submit({ doc })
    } catch (error) {
      // 响应可能丢失，用同一来源键和这次录入的标识读回。
      const [found] = await listPage([['bizhub_source_key', '=', sourceKey]]).catch(() => [])
      if (found?.bizhub_source !== source || found.docstatus !== 0) throw error
      saved = found
    }
    if (!saved?.name) throw new Error('草稿没有读回，请用原内容重试。')
    const result = await read(saved.name)
    if (result.doc.bizhub_source !== source || result.doc.docstatus !== 0) {
      throw new Error('草稿已经更新，请打开最新草稿。')
    }
    return result
  }

  async function writeComment(name: string, content: string) {
    await addComment.submit({
      reference_doctype: reconciliation, reference_name: name, content, comment_email: '', comment_by: '',
    })
  }

  async function getBatches(codes: string[]) {
    if (!codes.length) return []
    const rows = await batchList.submit({
      doctype: 'Batch', fields: JSON.stringify(['name', 'item']),
      filters: JSON.stringify([['item', 'in', codes], ['disabled', '=', 0]]), limit_page_length: 5000,
    })
    if (!Array.isArray(rows) || rows.length === 5000) throw new Error('现有批次没有读完整，请核对后重试。')
    return rows
  }

  return { listDrafts, read, saveDraft, writeComment, getBatches, submit: (doc: StocktakeDraft) => submit.submit({ doc }) }
}

export function useStocktakeEntry(props: {
  company: string
  sheet: StocktakeSheet
  groups: string[]
  timing: StocktakeSheetConfig['timing']
}, onSaved: () => void, onSubmitted: () => void) {
  const sheet = props.sheet
  const columns = sheet.columns || [{ label: '', warehouses: sheet.warehouses || [] }]
  const warehouseNames = [...new Set((sheet.lines || columns).flatMap((place) => place.warehouses))]
  const master = useStocktakeEntryData(props.company, props.groups, warehouseNames)
  const drafts = useStocktakeDrafts(props.company)
  type Item = NonNullable<typeof master.items.data>[number]
  type Count = number | string
  type EntryRow = { key: string; label: string; item?: Item; places: StocktakePlace[] }
  type Phase = 'load' | 'open' | 'save' | 'submit' | 'check'

  const date = ref(siteToday())
  const morning = ref(props.timing.morningDefault)
  const added = ref<string[]>([])
  const extraItem = ref('')
  const actuals = ref<Record<string, { value: Count; dateBound: boolean }[]>>({})
  const rowNotes = ref<Record<string, string>>({})
  const remarks = ref('')
  const balance = ref<{ date: string; rows: StocktakeBalance[] }>()
  const draft = ref<StocktakeDraft>()
  const sourceKey = ref('')
  const saveAttempt = ref<{ signature: string; source: string }>()
  const savedForm = ref('')
  const pendingComment = ref('')
  const awaitingReadback = ref(false)
  const phase = ref<Phase>()
  const notice = ref('')
  const error = ref('')

  const validDate = computed(() => /^\d{4}-\d{2}-\d{2}$/.test(date.value) && date.value <= siteToday())
  const postingDate = computed(() => validDate.value
    ? shiftStocktakeDate(date.value, morning.value ? props.timing.morningOffsetDays : 0) : '')
  const systemReady = computed(() => Boolean(balance.value && balance.value.date === postingDate.value))
  const itemList = computed(() => master.items.data || [])
  function itemMatch(name: string) {
    const matches = itemList.value.filter((item) => item.name === name || item.item_name === name)
    return matches.length === 1 ? matches[0] : undefined
  }
  const allowedItem = (item: Item) => !item.has_serial_no
    && !sheet.excludeItems?.some(name => name === item.name || name === item.item_name)
  const rows = computed<EntryRow[]>(() => {
    if (sheet.lines) return sheet.lines.map((line) => ({
      key: line.label, label: line.label, item: itemMatch(line.item), places: [line],
    }))
    const defaults = sheet.defaultItems?.map((name) => ({
      key: name, label: name, item: itemMatch(name), places: columns,
    }))
    const items = itemList.value.filter((item) => allowedItem(item) && (!defaults || added.value.includes(item.name)))
    return [...defaults || [], ...items.map((item) => ({
      key: item.name, label: item.item_name, item, places: columns,
    }))]
  })
  const extras = computed(() => itemList.value.filter((item) =>
    allowedItem(item)
    && !sheet.defaultItems?.some((name) => item.name === name || item.item_name === name)
    && !added.value.includes(item.name)))
  const byWarehouse = computed(() => new Map((master.warehouses.data || []).map((row) => [row.warehouse_name, row.name])))
  const missing = computed(() => warehouseNames.some((name) => !byWarehouse.value.has(name))
    || rows.value.some((row) => !row.item && !sheet.defaultItems) || !rows.value.some((row) => row.item))
  const signature = computed(() => JSON.stringify([date.value, morning.value, added.value, actuals.value, rowNotes.value, remarks.value]))
  const outside = computed(() => {
    if (!draft.value || draft.value.docstatus !== 0 || missing.value) return []
    const allowed = new Map<string, Set<string>>()
    for (const row of rows.value) {
      if (!row.item || !allowedItem(row.item)) continue
      const names = allowed.get(row.item.name) || new Set<string>()
      for (const place of row.places) {
        for (const warehouse of place.warehouses) names.add(byWarehouse.value.get(warehouse)!)
      }
      allowed.set(row.item.name, names)
    }
    return draft.value.items.filter(line => !allowed.get(line.item_code)?.has(line.warehouse))
  })
  const blockedLine = computed(() => outside.value.find(line =>
    Number(line.qty) !== 0 || Number(line.quantity_difference) !== 0))
  const scopeNotice = computed(() => blockedLine.value
    ? `${blockedLine.value.item_code} 在 ${blockedLine.value.warehouse} 已移出范围，旧草稿有非零数量或差异，不能保存或提交。请核对原单。`
    : outside.value.length ? '旧草稿含范围外的零数量行。请按当前范围核对实盘数，载入系统数后重新保存草稿。' : '')
  const preview = computed(() => draft.value && signature.value === savedForm.value && !pendingComment.value && !outside.value.length ? draft.value : undefined)
  const closed = computed(() => draft.value?.docstatus === 1)
  const locked = computed(() => Boolean(phase.value || closed.value || awaitingReadback.value))
  const writable = computed(() => Boolean(erpnextBoot.value?.bizhub_page_write))
  const entered = computed(() => rows.value.flatMap((row) => row.places.flatMap((place, index) => {
    const qty = actual(row, index)
    return row.item && qty !== '' ? [{ row, item: row.item, place, qty: Number(qty) }] : []
  })))

  function actual(row: EntryRow, index: number): Count {
    return actuals.value[row.key]?.[index]?.value ?? ''
  }
  function setActual(row: EntryRow, index: number, value: Count, dateBound = false) {
    const values = actuals.value[row.key] ||= []
    values[index] = { value, dateBound }
  }
  watch(postingDate, () => {
    for (const cells of Object.values(actuals.value)) {
      for (const cell of cells) if (cell?.dateBound) cell.value = ''
    }
    if (Object.keys(actuals.value).length) notice.value = '过账日已变更。预填和来源不明的旧值已清空，手填数已保留，请核对。'
  }, { flush: 'sync' })
  function addRow() {
    if (!extraItem.value) return
    added.value.push(extraItem.value)
    extraItem.value = ''
  }

  function targetWarehouse(place: StocktakePlace) {
    const target = place.adoptInto || (place.warehouses.length === 1 ? place.warehouses[0] : undefined)
    if (!target || !place.warehouses.includes(target)) throw new Error('合并盘点缺少有效的入账仓库，请核对配置。')
    return target
  }

  const systemRows = computed(() => {
    const locations = new Map<string, Map<string, StocktakeBalance[]>>()
    for (const row of balance.value?.rows || []) {
      if (!locations.has(row.warehouse)) locations.set(row.warehouse, new Map())
      const items = locations.get(row.warehouse)!
      if (!items.has(row.item_code)) items.set(row.item_code, [])
      items.get(row.item_code)!.push(row)
    }
    return locations
  })
  function atWarehouse(item: Item, name: string) {
    return systemRows.value.get(byWarehouse.value.get(name) || '')?.get(item.name) || []
  }
  function system(row: EntryRow, place: StocktakePlace, index: number) {
    const item = row.item
    if (!item) return null
    const qty = actual(row, index)
    if (preview.value && qty !== '') {
      return place.warehouses.reduce((total, warehouse) => {
        const matches = preview.value!.items.filter((line) =>
          line.item_code === item.name && line.warehouse === byWarehouse.value.get(warehouse))
        // ERPNext 省去账实相同的明细，省去的仓库以此次实盘数显示为账实一致。
        const before = matches.length
          ? matches.reduce((sum, line) => sum + Number(line.current_qty), 0)
          : warehouse === (place.adoptInto || place.warehouses[0]) ? Number(qty) : 0
        return total + before
      }, 0)
    }
    return systemReady.value
      ? place.warehouses.flatMap((warehouse) => atWarehouse(item, warehouse)).reduce((sum, line) => sum + Number(line.qty), 0)
      : null
  }
  function difference(row: EntryRow, place: StocktakePlace, index: number) {
    if (!preview.value || actual(row, index) === '' || !row.item) return null
    return previewLines(row, place).reduce((sum, line) => sum + Number(line.quantity_difference), 0)
  }
  // 这一格系统数的来源：截止就是盘点表的生效截止时刻（生效日期＋收盘时间），合并格按几个库位各算再相加；
  // 已提交的盘点单自己的流水不算（那时的系统数是它过账之前的数）。
  function originTarget(row: EntryRow, place: StocktakePlace, index: number): OriginTarget | undefined {
    const item = row.item
    if (!item || !postingDate.value) return undefined
    const cells = place.warehouses.flatMap((name) => {
      const warehouse = byWarehouse.value.get(name)
      return warehouse ? [{ item: item.name, warehouse, label: name }] : []
    })
    return {
      label: [row.label, sheet.columns ? place.label : ''].filter(Boolean).join(' · '),
      unit: sheet.unit,
      asOf: { date: postingDate.value, time: props.timing.closeTime },
      cells,
      except: closed.value && draft.value ? { doctype: reconciliation, name: draft.value.name } : undefined,
      expected: system(row, place, index),
    }
  }
  function previewLines(row: EntryRow, place: StocktakePlace) {
    const names = place.warehouses.map((name) => byWarehouse.value.get(name))
    return preview.value?.items.filter((line) => line.item_code === row.item?.name && names.includes(line.warehouse)) || []
  }
  function mergedPreview(row: EntryRow, place: StocktakePlace) {
    if (place.warehouses.length < 2) return []
    const lines = previewLines(row, place)
    return place.warehouses.flatMap((warehouse) => {
      const matches = lines.filter((line) => line.warehouse === byWarehouse.value.get(warehouse))
      return matches.length ? [{
        warehouse, delta: matches.reduce((sum, line) => sum + Number(line.quantity_difference), 0),
      }] : []
    })
  }
  function differenceLabel(delta: number | null) {
    if (delta == null || !Number.isFinite(delta)) return '—'
    if (Math.abs(delta) < 0.0005) return '账实一致'
    return `${delta > 0 ? '多' : '少'} ${fmtNumber(Math.abs(delta), 3)}`
  }
  function differenceTone(delta: number | null, place: StocktakePlace) {
    if (delta == null || Math.abs(delta) < 0.0005) return ''
    // 和关注规则同一判法：差额超过这条的 limit 才算差得多。
    return Math.abs(delta) > stocktakeLimit(place.limitRule ?? sheet.limitRule) ? 'stocktake-alert'
      : delta > 0 ? 'stocktake-up' : 'stocktake-down'
  }
  function fillBlanks() {
    for (const row of rows.value) row.places.forEach((place, index) => {
      const qty = system(row, place, index)
      if (actual(row, index) === '' && qty != null && qty >= 0 && !row.item?.has_serial_no) setActual(row, index, qty, true)
    })
    notice.value = '空白实盘项已预填。'
  }

  async function run(next: Phase, action: () => Promise<void>) {
    if (phase.value) return
    phase.value = next
    error.value = ''
    notice.value = ''
    try {
      await action()
    } catch (cause) {
      const remote = cause as { message?: string; messages?: string[]; type?: string; exc_type?: string }
      if (remote?.type === 'EmptyStockReconciliationItemsError' || remote?.exc_type === 'EmptyStockReconciliationItemsError'
        || remote?.message?.includes('None of the items have any change')) {
        error.value = '账实一致时，ERPNext 不会生成盘点单。'
      } else {
        error.value = (remote?.messages?.join('；') || remote?.message || '操作未完成，请重试。')
          .replace(/<[^>]*>/g, '').replace(/\b(?:MAT-RECO|BOS-INV)-[\w:-]+/gi, '').trim()
      }
    } finally {
      phase.value = undefined
    }
  }
  async function loadSystem() {
    await run('load', async () => {
      balance.value = undefined
      const day = postingDate.value
      const rows = await master.loadBalances(warehouseNames.map((name) => byWarehouse.value.get(name)!), day, props.timing.closeTime)
      balance.value = { date: day, rows }
    })
  }

  async function prepareItems() {
    const counts = entered.value
    const places = counts.flatMap(({ row, item, place, qty }) => {
      if (item.has_serial_no) throw new Error(`${row.label}须按编号核对。`)
      if (!Number.isFinite(qty) || qty < 0 || (!sheet.decimal && !Number.isInteger(qty))) {
        throw new Error(`${row.label}的实盘数格式不对。`)
      }
      const target = targetWarehouse(place)
      return place.warehouses.map((name) => ({
        row, item, qty: name === target ? qty : 0, name,
        balances: atWarehouse(item, name),
      }))
    })
    const needsBatch = places.filter(({ item, qty, balances }) =>
      item.has_batch_no && qty > 0 && !balances.some((line) => line.batch_no && Number(line.qty) !== 0),
    )
    const batches = await drafts.getBatches([...new Set(needsBatch.map(({ item }) => item.name))])
    const used = new Set<string>()
    return places.flatMap(({ row, item, qty, name, balances }): CountedStock[] => {
      const warehouse = byWarehouse.value.get(name)!
      const key = JSON.stringify([item.name, warehouse])
      if (used.has(key)) throw new Error(`${row.label}的货品和仓库重复，请核对盘点表配置。`)
      used.add(key)
      // 片材沿用库存写单的零估价。保留账面估价的货品交服务器填写当前单价。
      const base: CountedStock = {
        item_code: item.name, warehouse, qty, allow_zero_valuation_rate: sheet.valuation === 'zero' ? 1 : 0,
        valuation_rate: sheet.valuation === 'zero' ? 0 : null,
      }
      if (!item.has_batch_no) return [base]
      const nonzero = balances.filter((line) => Number(line.qty) !== 0)
      if (nonzero.some((line) => !line.batch_no)) throw new Error(`${row.label}在${name}的结存缺批次，请核对库存。`)
      const activeBatches = [...new Set(nonzero.map((line) => line.batch_no!))]
      const batchRow = (batch_no: string): CountedStock => ({ ...base, batch_no, use_serial_batch_fields: 1 })
      if (qty === 0) return activeBatches.map(batchRow)
      if (activeBatches.length > 1 && nonzero.every((line) => Number(line.qty) > 0)
        && qty === nonzero.reduce((sum, line) => sum + Number(line.qty), 0)) {
        return activeBatches.map((batch) => ({
          ...batchRow(batch),
          qty: nonzero.filter((line) => line.batch_no === batch).reduce((sum, line) => sum + Number(line.qty), 0),
        }))
      }
      const candidates = batches.filter((batch) => batch.item === item.name)
      const target = activeBatches.length === 1 ? activeBatches[0]
        : !activeBatches.length
          ? candidates.find((batch) => sheet.batchSuffix && batch.name === item.name + sheet.batchSuffix)?.name
            || (candidates.length === 1 ? candidates[0]?.name : undefined)
          : undefined
      if (!target) throw new Error(`${row.label}在${name}没有唯一可入账的批次，请核对库存。`)
      return [batchRow(target)]
    })
  }

  // 原生盘点会省去无差异的行。用单据时间线保存这次录入和备注，跨设备也能还原合并格。
  function draftComment(doc: StocktakeDraft) {
    const content = document.createElement('div')
    content.dataset.stocktakeDraft = doc.bizhub_source
    function append(parent: HTMLElement, tag: string, value = '') {
      const element = document.createElement(tag)
      element.textContent = value
      parent.append(element)
      return element
    }
    append(content, 'p', '盘点备注和实盘记录')
    append(content, 'pre', remarks.value.trim()).dataset.stocktakeRemarks = ''
    const merges = new Set(entered.value.flatMap(({ place }) => place.adoptInto ? [
      `${place.label}合并盘点，实盘全部记入${place.adoptInto}，${place.warehouses.filter((name) => name !== place.adoptInto).join('、')}按 0 记。`,
    ] : []))
    for (const merge of merges) append(content, 'p', merge)
    const table = append(content, 'table')
    const head = append(append(table, 'thead'), 'tr')
    for (const label of ['项目', ...columns.map((place) => place.label || '实盘'), '备注']) append(head, 'th', label)
    const body = append(table, 'tbody')
    for (const row of rows.value) {
      const line = append(body, 'tr')
      line.dataset.stocktakeRow = row.key
      append(line, 'th', row.label)
      for (let index = 0; index < row.places.length; index++) {
        append(line, 'td', String(actual(row, index))).dataset.stocktakeValue = actuals.value[row.key]?.[index]?.dateBound ? 'system' : 'manual'
      }
      append(line, 'td', rowNotes.value[row.key] || '').dataset.stocktakeNote = ''
    }
    return content.outerHTML
  }
  function savedComment(raw: { content: string }[], doc: StocktakeDraft) {
    for (const { content } of raw) {
      const node = new DOMParser().parseFromString(content, 'text/html').querySelector<HTMLElement>('[data-stocktake-draft]')
      if (node?.dataset.stocktakeDraft === doc.bizhub_source) return node
    }
  }
  function restoreComment(node: HTMLElement) {
    remarks.value = node.querySelector('[data-stocktake-remarks]')?.textContent || ''
    for (const line of node.querySelectorAll<HTMLElement>('[data-stocktake-row]')) {
      const key = line.dataset.stocktakeRow!
      if (sheet.defaultItems && !sheet.defaultItems.includes(key)) added.value.push(key)
      actuals.value[key] = [...line.querySelectorAll('[data-stocktake-value]')].map(cell => ({
        value: cell.textContent || '', dateBound: cell.getAttribute('data-stocktake-value') !== 'manual',
      }))
      rowNotes.value[key] = line.querySelector('[data-stocktake-note]')?.textContent || ''
    }
  }

  async function saveDraft() {
    await run('save', async () => {
      if (!writable.value || !systemReady.value || missing.value) return
      if (blockedLine.value) throw new Error(scopeNotice.value)
      if (!pendingComment.value || savedForm.value !== signature.value || !draft.value) {
        const items = await prepareItems()
        if (!items.length) throw new Error('没有可写入盘点单的实盘项目。')
        sourceKey.value ||= `stocktake-page:${crypto.randomUUID()}`
        if (saveAttempt.value?.signature !== signature.value) {
          saveAttempt.value = { signature: signature.value, source: stocktakeSource(sheet, morning.value) + crypto.randomUUID() }
        }
        const saved = await drafts.saveDraft(draft.value, sourceKey.value, saveAttempt.value.source,
          postingDate.value, props.timing.closeTime, items)
        draft.value = saved.doc
        // 用这次保存的来源标识关联录入，旧备注不会覆盖其他设备的版本。
        savedForm.value = signature.value
        pendingComment.value = draftComment(saved.doc)
        if (savedComment(saved.comments, saved.doc)) pendingComment.value = ''
        onSaved()
      }
      if (pendingComment.value) {
        const doc = draft.value!
        const before = await drafts.read(doc.name)
        if (before.doc.modified !== doc.modified || before.doc.docstatus !== 0) throw new Error('草稿已在另一处更新，请打开最新草稿。')
        if (!savedComment(before.comments, doc)) await drafts.writeComment(doc.name, pendingComment.value)
        const after = await drafts.read(doc.name)
        if (!savedComment(after.comments, doc) || after.doc.modified !== doc.modified) {
          throw new Error('草稿已保存，录入和备注还未读回。请重试保存草稿。')
        }
        pendingComment.value = ''
      }
      notice.value = '草稿已保存，请核对盘点差异。'
    })
  }

  function reset() {
    date.value = siteToday()
    morning.value = props.timing.morningDefault
    added.value = []
    extraItem.value = ''
    actuals.value = {}
    rowNotes.value = {}
    remarks.value = ''
    draft.value = undefined
    sourceKey.value = ''
    saveAttempt.value = undefined
    savedForm.value = ''
    pendingComment.value = ''
    awaitingReadback.value = false
    balance.value = undefined
    error.value = ''
    notice.value = ''
  }
  async function openDraft(name: string) {
    await run('open', async () => {
      const { doc, comments } = await drafts.read(name)
      if (!doc.bizhub_source.startsWith(stocktakeSource(sheet, true)) && !doc.bizhub_source.startsWith(stocktakeSource(sheet, false))) {
        throw new Error('这张草稿不属于当前盘点表。')
      }
      reset()
      draft.value = doc
      sourceKey.value = doc.bizhub_source_key
      morning.value = doc.bizhub_source.startsWith(stocktakeSource(sheet, true))
      date.value = shiftStocktakeDate(doc.posting_date, morning.value ? -props.timing.morningOffsetDays : 0)
      const snapshot = savedComment(comments, doc)
      if (snapshot) {
        restoreComment(snapshot)
        savedForm.value = signature.value
      } else if (doc.docstatus === 0) {
        error.value = '草稿的录入和备注没有读齐，请重新核对实盘数后保存。'
      }
      if (doc.docstatus === 1) notice.value = '这张盘点已提交并读回。'
    })
  }

  async function readSubmission() {
    const doc = draft.value!
    const { doc: latest } = await drafts.read(doc.name)
    if (latest.docstatus === 1) {
      draft.value = latest
      awaitingReadback.value = false
      notice.value = '盘点已提交并读回。'
      onSubmitted()
      return true
    }
    if (latest.docstatus !== 0) throw new Error('这张盘点单已作废，请刷新盘点记录。')
    return false
  }

  async function confirmDraft() {
    const doc = preview.value
    if (!doc || doc.docstatus !== 0 || !writable.value || missing.value) return
    await run('submit', async () => {
      const failure = await drafts.submit(doc).then(() => undefined, (cause) => cause as Error)
      awaitingReadback.value = true
      if (await readSubmission()) return
      if (failure) {
        awaitingReadback.value = false
        throw failure
      }
      notice.value = 'ERPNext 正在后台提交，请稍后读取提交结果。'
    })
  }

  async function checkSubmission() {
    await run('check', async () => {
      if (!await readSubmission()) notice.value = '这张盘点单仍是草稿，可稍后重读。'
    })
  }

  function reopenDraft() {
    if (draft.value) return openDraft(draft.value.name)
  }

  return reactive({
    date, morning, postingDate, validDate, systemReady, rows, extras, extraItem, rowNotes, remarks, master,
    preview, closed, locked, writable, missing, entered, scopeNotice, blockedLine, draft, awaitingReadback, phase, notice, error,
    actual, setActual, addRow, system, originTarget, difference, differenceLabel, differenceTone, mergedPreview,
    fillBlanks, loadSystem, saveDraft, openDraft, reset, confirmDraft, checkSubmission, reopenDraft,
  })
}

const doctype = 'BizHub Stocktake Check'
const documentUrl = `/api/v2/document/${encodeURIComponent(doctype)}`
type Section = 'rough' | 'platinum_coded'
type SourceKind = 'count_only_stocktake' | 'manual_stocktake'

export interface StocktakeCheckSheet {
  key: Section
  title: string
  sourceKind: SourceKind
  morning: boolean
  furnaceSplit?: boolean
  limitRule?: string
  lines: { key: string; limitRule?: string }[]
}

export interface StocktakeCheckLine {
  line_key: string
  label: string
  uom: string
  system_qty: number
  codes: string[] | null
  furnace_prefill: number | null
  alert_diff: number | null
}

interface StocktakeCheckSystem {
  section: Section
  effective_date: string
  lines: StocktakeCheckLine[]
  furnace_snapshot_date: string | null
  warning: string | null
}

export const checkStatus = {
  found: '系统有且勾到',
  missing: '系统有没勾到',
  manual: '系统没有手工补录',
} as const

interface IdentifiedRow {
  name?: string
  line_key: string
}

interface StocktakeCheckItem extends IdentifiedRow {
  label: string
  uom: string
  system_qty: number
  actual_qty: number
  difference: number
  furnace_actual?: number | null
  spare_actual?: number | null
  note?: string | null
}

export interface StocktakeCheckCode extends IdentifiedRow {
  code: string
  status: typeof checkStatus[keyof typeof checkStatus]
}

type CheckInput = {
  section: Section
  stocktake_date: string
  effective_date: string
  source_kind: SourceKind
  notes?: string | null
  items: StocktakeCheckItem[]
  codes: StocktakeCheckCode[]
}

export interface StocktakeCheck extends CheckInput {
  name: string
  modified: string
}

export function useStocktakeCheckHistory() {
  return useViewList<StocktakeCheck>('inventory.stocktake', 'check_history', () => ({}), {
    cacheKey: ['desktop-stocktake-check-history'],
    immediate: false,
    refetch: false,
  })
}

export const useStocktakeCheckDetail = (name: string) => useDoc<StocktakeCheck>({ doctype, name })

function snapshot(doc: CheckInput) {
  return JSON.stringify([
    doc.section, doc.stocktake_date, doc.effective_date, doc.source_kind, doc.notes || '',
    (doc.items || []).map((row) => [row.line_key, row.label, row.uom, Number(row.system_qty), Number(row.actual_qty),
      Number(row.difference), Number(row.furnace_actual || 0), Number(row.spare_actual || 0), row.note || '']),
    (doc.codes || []).map((row) => [row.line_key, row.code, row.status]),
  ])
}

// 核对时的系统数同上，是办事前核对，用服务器当时的数（实时例外，#4271）。
function useStocktakeCheckData() {
  // 办事前现场核对：基线、同日单据和保存回读始终从站点重新取。
  const system = useCall<StocktakeCheckSystem, { section: Section; effective_date: string }>({
    url: '/api/v2/method/bizhub_erp.stocktake_check.get_system', method: 'GET', immediate: false, refetch: false,
  })
  const list = useCall<Pick<StocktakeCheck, 'name' | 'modified'>[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list', method: 'GET', immediate: false, refetch: false,
  })
  const get = useCall<StocktakeCheck, { doctype: string; name: string }>({
    url: '/api/v2/method/frappe.client.get', method: 'GET', immediate: false, refetch: false,
  })
  const create = useCall<StocktakeCheck, CheckInput>({
    url: documentUrl, method: 'POST', immediate: false, refetch: false,
  })
  const updateUrl = ref(documentUrl)
  const update = useCall<StocktakeCheck, CheckInput & { modified: string }>({
    url: updateUrl, method: 'PUT', immediate: false, refetch: false,
  })

  async function find(section: Section, stocktake_date: string) {
    const rows = await list.submit({
      doctype, fields: ['name', 'modified'], filters: { section, stocktake_date, docstatus: 0 }, limit_page_length: 2,
    })
    if (!Array.isArray(rows)) throw new Error('没有读到同日盘点记录，请重试。')
    if (rows.length > 1) throw new Error('同一天已有多张核对单，请先核对历史记录。')
    return rows[0]
  }

  async function read(name: string) {
    const doc = await get.submit({ doctype, name })
    if (doc?.name !== name || !Array.isArray(doc.items) || !Array.isArray(doc.codes)) {
      throw new Error('核对单明细没有读完整，请重试。')
    }
    return doc
  }

  async function load(section: Section, stocktakeDate: string, effectiveDate: string) {
    const [baseline, existing] = await Promise.all([
      system.submit({ section, effective_date: effectiveDate }),
      find(section, stocktakeDate).then((row) => row ? read(row.name) : undefined),
    ])
    if (baseline?.section !== section || baseline.effective_date !== effectiveDate || !baseline.lines?.length) {
      throw new Error('系统数没有读完整，请重试。')
    }
    return { baseline, existing }
  }

  async function save(input: CheckInput, existing?: StocktakeCheck) {
    const current = await find(input.section, input.stocktake_date)
    if (current?.name !== existing?.name || current?.modified !== existing?.modified) {
      if (current) {
        const recovered = await read(current.name)
        if (snapshot(recovered) === snapshot(input)) return recovered
      }
      throw new Error('同日核对单已被更新，请重新载入再核对。')
    }

    let saved: StocktakeCheck
    try {
      if (existing) {
        updateUrl.value = `${documentUrl}/${encodeURIComponent(existing.name)}`
        saved = await update.submit({ ...input, modified: existing.modified })
      } else {
        saved = await create.submit(input)
      }
    } catch (cause) {
      if (cause instanceof Error && 'type' in cause && cause.type === 'PermissionError') {
        throw new Error('当前账号没有保存盘点核对单的权限。')
      }
      // 服务器可能已经写入，只有回读内容一致才确认保存。
      const found = await find(input.section, input.stocktake_date)
      if (!found) throw new Error('核对单没有保存成功，请重试。')
      saved = await read(found.name)
      if (snapshot(saved) !== snapshot(input)) throw new Error('保存结果与本次录入不一致，请重新载入。')
      return saved
    }
    const confirmed = await read(saved.name)
    if (snapshot(confirmed) !== snapshot(input)) throw new Error('保存结果与本次录入不一致，请重新载入。')
    return confirmed
  }

  return { load, save }
}

export function useStocktakeCheckEntry(sheet: StocktakeCheckSheet, timing: StocktakeSheetConfig['timing'], onSaved: () => void) {
  type Count = number | ''
  interface EntryRow extends StocktakeCheckLine {
    actual: Count
    furnace: Count
    spare: Count
    note: string
    evidence: StocktakeCheckCode[] | null
  }

  const api = useStocktakeCheckData()
  const date = ref(siteToday())
  const cutoff = computed(() => /^\d{4}-\d{2}-\d{2}$/.test(date.value) && date.value <= siteToday()
    ? shiftStocktakeDate(date.value, sheet.morning ? timing.morningOffsetDays : 0) : '')
  const loadedDate = ref('')
  const ready = computed(() => Boolean(loadedDate.value && date.value === loadedDate.value))
  const rows = ref<EntryRow[]>([])
  const existing = ref<StocktakeCheck>()
  const notes = ref('')
  const warning = ref('')
  const snapshotDate = ref<string | null>(null)
  const status = ref('')
  const error = ref('')
  const phase = ref<'load' | 'save'>()

  const valid = (value: Count): value is number => Number.isSafeInteger(value) && Number(value) >= 0
  function total(row: EntryRow) {
    if (sheet.furnaceSplit) return valid(row.furnace) && valid(row.spare) ? row.furnace + row.spare : null
    return valid(row.actual) ? row.actual : null
  }
  const missing = computed(() => rows.value.filter((row) => !Number.isSafeInteger(total(row))))

  function deltaTone(row: EntryRow) {
    const actual = total(row)
    if (actual === null || row.system_qty === actual) return ''
    return row.alert_diff != null && Math.abs(actual - row.system_qty) > row.alert_diff ? 'stocktake-alert'
      : actual > row.system_qty ? 'stocktake-up' : 'stocktake-down'
  }

  async function run(next: 'load' | 'save', action: () => Promise<void>) {
    if (phase.value || !erpnextBoot.value?.bizhub_page_write) return
    phase.value = next
    error.value = ''
    status.value = ''
    try {
      await action()
    } catch (cause) {
      error.value = cause instanceof Error && cause.constructor === Error && /^[\u4e00-\u9fff]/.test(cause.message)
        ? cause.message : next === 'load' ? '盘点数据没读到，请重试。' : '保存结果没读到，请用原内容重试。'
    } finally {
      phase.value = undefined
    }
  }

  async function load() {
    if (!cutoff.value) return
    await run('load', async () => {
      const result = await api.load(sheet.key, date.value, cutoff.value)
      const previous = result.existing
      const keepInput = ready.value && previous?.name === existing.value?.name && previous?.modified === existing.value?.modified
      const stale: string[] = []
      rows.value = result.baseline.lines.map((line) => {
        const saved = previous?.items.find((item) => item.line_key === line.line_key)
        const current = keepInput ? rows.value.find((row) => row.line_key === line.line_key) : undefined
        let evidence = current ? current.evidence : previous?.codes.filter((code) => code.line_key === line.line_key) || null
        if (evidence?.length) {
          const baselineCodes = evidence.filter((code) => code.status !== checkStatus.manual).map((code) => code.code)
          if (!line.codes || JSON.stringify(baselineCodes.sort()) !== JSON.stringify([...line.codes].sort())) {
            evidence = null
            stale.push(line.label)
          }
        }
        const previousFurnace = current && current.furnace !== current.furnace_prefill ? current.furnace : undefined
        return {
          ...line, evidence: evidence?.length ? evidence : null,
          actual: current?.actual ?? saved?.actual_qty ?? '',
          furnace: previousFurnace ?? saved?.furnace_actual ?? line.furnace_prefill ?? '',
          spare: current?.spare ?? saved?.spare_actual ?? '',
          note: current?.note ?? saved?.note ?? '',
        }
      })
      loadedDate.value = date.value
      existing.value = previous
      if (!keepInput) notes.value = previous?.notes || ''
      warning.value = result.baseline.warning || ''
      snapshotDate.value = result.baseline.furnace_snapshot_date
      status.value = [previous ? '已载入当天的核对单，保存会更新同一张。' : '',
        stale.length ? `${stale.join('、')}的系统编号已变，请重新核对。` : ''].filter(Boolean).join(' ')
    })
  }

  function fillBlanks() {
    for (const row of rows.value) {
      if (row.actual === '') row.actual = row.system_qty
    }
    status.value = '空白实盘项已预填，请核对后保存。'
  }

  async function save() {
    if (!ready.value || missing.value.length) return
    await run('save', async () => {
      const keys = new Set(rows.value.map((row) => row.line_key))
      const items = rows.value.map((row) => ({
        name: existing.value?.items.find((item) => item.line_key === row.line_key)?.name,
        line_key: row.line_key, label: row.label, uom: row.uom, system_qty: row.system_qty,
        actual_qty: total(row)!, difference: total(row)! - row.system_qty, note: row.note,
        ...(sheet.furnaceSplit ? { furnace_actual: Number(row.furnace), spare_actual: Number(row.spare) } : {}),
      }))
      const codes = rows.value.flatMap((row) => row.evidence || [])
      existing.value = await api.save({
        section: sheet.key, source_kind: sheet.sourceKind, stocktake_date: date.value, effective_date: cutoff.value,
        notes: notes.value, items: [...items, ...(existing.value?.items || []).filter((row) => !keys.has(row.line_key))],
        codes: [...codes, ...(existing.value?.codes || []).filter((row) => !keys.has(row.line_key))],
      }, existing.value)
      status.value = '核对单已保存并读回。'
      onSaved()
    })
  }

  const codeRow = ref<EntryRow>()
  const codeDraft = ref<StocktakeCheckCode[]>([])
  const codeSearch = ref('')
  const manualCode = ref('')
  const codeMessage = ref('')
  const shownCodes = computed(() => codeDraft.value.filter((row) => row.status !== checkStatus.manual
    && row.code.toLowerCase().includes(codeSearch.value.trim().toLowerCase())))
  const manualCodes = computed(() => codeDraft.value.filter((row) => row.status === checkStatus.manual))
  const foundCount = computed(() => codeDraft.value.filter((row) => row.status === checkStatus.found).length)

  function openCodes(row: EntryRow) {
    codeRow.value = row
    codeDraft.value = row.evidence?.map((code) => ({ ...code })) || (row.codes || []).map((code) => ({
      line_key: row.line_key, code, status: checkStatus.missing,
    }))
    codeSearch.value = ''
    manualCode.value = ''
    codeMessage.value = ''
  }

  function addCode() {
    const row = codeRow.value
    const code = manualCode.value.trim().toUpperCase()
    if (!row || !code) return
    const matches = codeDraft.value.filter((item) => item.code.toUpperCase() === code)
    if (matches.length > 1) {
      codeMessage.value = '系统有重号，请在上方逐条核对。'
    } else if (matches[0]?.status === checkStatus.manual) {
      codeMessage.value = '这个编号已经补录。'
    } else if (matches[0]) {
      matches[0].status = checkStatus.found
      codeMessage.value = '系统有这个编号，已勾上。'
    } else {
      codeDraft.value.push({ line_key: row.line_key, code, status: checkStatus.manual })
      codeMessage.value = ''
    }
    manualCode.value = ''
  }

  function applyCodes() {
    if (codeRow.value) codeRow.value.evidence = codeDraft.value
    codeRow.value = undefined
  }

  return reactive({
    date, cutoff, ready, rows, notes, warning, snapshotDate, status, error, phase, missing,
    load, save, total, deltaTone, fillBlanks, codeRow, codeDraft, codeSearch, manualCode, codeMessage,
    shownCodes, manualCodes, foundCount, openCodes, addCode, applyCodes,
  })
}

/** 库存关注规则里某条盘点差额的界限（nativeAttention.stocktake.limits，按 label 找第一条）；没配就不标“差得多”。 */
export function stocktakeLimit(label: string | undefined): number {
  const pack = (erpnextBoot.value?.bizhub_profile_pack || {}) as { nativeAttention?: { stocktake?: { limits?: { label: string; limit: number }[] } } }
  const rule = label ? pack.nativeAttention?.stocktake?.limits?.find((item) => item.label === label) : undefined
  return rule ? Number(rule.limit) : Infinity
}
