<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { computed, effectScope, nextTick, onScopeDispose, ref, shallowRef, watch } from 'vue'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import StocktakeBatchLines from '@/components/inventory/StocktakeBatchLines.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { humanRemarks, siteToday, thisYear } from '@/erpnext/documents'
import { useStockNumberOrigin, type OriginTarget } from '@/erpnext/numberOrigin'
import { fmtNumber } from '@/utils/salesDisplay'
import { useInventoryRoute } from '@/erpnext/inventoryRoute'
import { hasStocktakeDifference, stocktakeSource, stocktakeTitle, useStocktakeDrafts, useStocktakeEntry, useStocktakeHistory,
  checkStatus, stocktakeLimit, useStocktakeCheckHistory, useStocktakeCheckDetail, useStocktakeCheckEntry,
  type StocktakeCheckCode, type StocktakeDraft, type StocktakeItem, type StocktakeSheetConfig } from '@/erpnext/inventoryStocktakes'
import { inventoryPages } from '@/erpnext/inventoryProfile'
import { ensureErpnextSession, erpnextBoot } from '@/erpnext/session'
import { PRODUCTION_PAGE_CONFIG, STOCK_SPEC_FAMILY } from '@bizhub-desktop-profile/pageConfig'
import { specMatcher } from '@/utils/spec'

const take = useStocktakeHistory()
const checks = useStocktakeCheckHistory()
watch(() => erpnextBoot.value?.default_company, (company) => {
  if (company) void ensureErpnextSession().then((state) => { if (state === 'ready') void take.reload() })
}, { immediate: true })
const { current, update, search, draft, searchOpen } = useInventoryRoute()
const unit = (row: StocktakeItem) => row.stock_uom || ''
const warehouseLabel = (name: string) => name.replace(/ - [^-]+$/, '')
const labelOf = (row: StocktakeItem) => row.item_name || '未记品名'
const matchesPrimary = specMatcher(STOCK_SPEC_FAMILY.primary, STOCK_SPEC_FAMILY.primaryLabel)
const isPrimarySpec = (row: StocktakeItem) => [row.item_name, row.item_code].some(matchesPrimary)
function totals(rows: StocktakeItem[]) {
  const byUnit = new Map<string, { label: string; before: number | null; counted: number }>()
  for (const row of rows) {
    const key = unit(row)
    const total = byUnit.get(key) || { label: key, before: 0, counted: 0 }
    total.before = total.before == null || row.current_qty == null ? null : total.before + Number(row.current_qty)
    total.counted += Number(row.qty)
    byUnit.set(key, total)
  }
  return [...byUnit.values()]
}
const records = computed(() => (take.data || []).map((doc) => {
  const rows = doc.items || []
  const places = [...new Set(rows.map((row) => warehouseLabel(row.warehouse)))]
  const products = [...new Set(rows.map(labelOf))]
  return {
    ...doc, rows, places, products, remarksText: humanRemarks(doc.remarks), totals: totals(rows),
    changed: rows.filter((row) => hasStocktakeDifference(row.current_qty, row.qty)).length,
    unknown: rows.some((row) => row.current_qty == null),
  }
}))
const record = computed(() => records.value.find((row) => row.name === current('sel')))
// 系统数点开看来源：录入表上的数另开右侧“数字来源”卡；记录详情已经在抽屉里，不叠第二层，在原抽屉里换成来源正文。
const origin = useStockNumberOrigin()
const recordOrigin = useStockNumberOrigin()
type Entry = ReturnType<typeof useStocktakeEntry>
type EntryRow = Parameters<Entry['system']>[0]
type EntryPlace = Parameters<Entry['system']>[1]
const systemNumber = (entry: Entry, row: EntryRow, place: EntryPlace, index: number) => {
  const qty = entry.system(row, place, index)
  return qty == null ? null : fmtNumber(qty, 3)
}
function openEntryOrigin(entry: Entry, row: EntryRow, place: EntryPlace, index: number) {
  const target = entry.originTarget(row, place, index)
  if (target) void origin.open(target)
}
// 历史盘点单详情里的“系统”数：这张单过账之前的数，截止就是它的过账时刻。
// 按批次的行不点：库存流水不按批次记结余（批次只记在批次包里），拿整仓的数冒充单批次数会算错；等第二步喂批次包再开。
function recordTarget(row: StocktakeItem): OriginTarget | undefined {
  if (!record.value?.posting_time) return undefined
  if (row.batch_no || row.serial_and_batch_bundle || row.current_serial_and_batch_bundle) return undefined
  return {
    label: `${labelOf(row)} · ${warehouseLabel(row.warehouse)}`,
    unit: unit(row),
    asOf: { date: record.value.posting_date, time: record.value.posting_time },
    cells: [{ item: row.item_code, warehouse: row.warehouse }],
    except: { doctype: 'Stock Reconciliation', name: record.value.name },
    expected: row.current_qty,
  }
}
watch(record, (value) => { if (!value) recordOrigin.close() })
function closeRecord() {
  if (recordOrigin.isOpen) recordOrigin.close()
  else update({ sel: undefined })
}
const primaryRows = computed(() => record.value?.rows.filter(isPrimarySpec) || [])
const primaryTotals = computed(() => totals(primaryRows.value))
const documentSummary = (selection: (typeof records.value)[number]) => selection.places.join('、') || selection.products.join('、') || '库存盘点'

const company = computed(() => erpnextBoot.value?.default_company || '')
const canWrite = computed(() => Boolean(erpnextBoot.value?.bizhub_page_write))
const entryConfig = computed(() => (erpnextBoot.value?.bizhub_profile_pack as { stocktakeSheets?: StocktakeSheetConfig } | null)?.stocktakeSheets)
const checkSheets = computed(() => entryConfig.value?.checkSheets || [])
watch(() => Boolean(checkSheets.value.length), (enabled) => {
  if (enabled) void ensureErpnextSession().then((state) => { if (state === 'ready') void checks.reload() })
}, { immediate: true })
// 筛选栏最右的刷新小图标：盘点单和核对单原地再读一次（不整页重载）。
function refreshRecords() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void take.reload()
    if (checkSheets.value.length) void checks.reload()
  })
}
const checkTitle = (section: string) => checkSheets.value.find((sheet) => sheet.key === section)?.title || '盘点核对单'
const checkSelection = computed(() => (checks.data || []).find((doc) => `check:${doc.name}` === current('sel')))
const checkDetail = shallowRef<ReturnType<typeof useStocktakeCheckDetail>>()
watch(() => checkSelection.value?.name, (name, _previous, onCleanup) => {
  checkDetail.value = undefined
  if (!name) return
  const scope = effectScope()
  checkDetail.value = scope.run(() => useStocktakeCheckDetail(name))
  onCleanup(() => scope.stop())
}, { immediate: true })
const checkedSheet = computed(() => checkSheets.value.find((sheet) => sheet.key === checkSelection.value?.section))
const codesByLine = computed(() => {
  const lines = new Map<string, StocktakeCheckCode[]>()
  for (const row of checkDetail.value?.doc?.codes || []) {
    const codes = lines.get(row.line_key) || []
    codes.push(row)
    lines.set(row.line_key, codes)
  }
  return lines
})
function checkAlertDiff(line: string) {
  return stocktakeLimit(checkedSheet.value?.lines.find((row) => row.key === line)?.limitRule ?? checkedSheet.value?.limitRule)
}
const shown = computed(() => {
  const needle = search.value.toLowerCase()
  const original = records.value.filter((row) => !needle
    || [row.posting_date, row.remarksText, ...row.places, ...row.products].some((value) => value.toLowerCase().includes(needle))
    || needle === STOCK_SPEC_FAMILY.primaryLabel && row.rows.some(isPrimarySpec)).map((row) => ({
    key: row.name, date: row.posting_date, title: documentSummary(row), caption: `${row.products.length} 种物料`,
    totals: row.totals, changed: row.changed, unknown: row.unknown,
  }))
  const compared = (checks.data || []).filter((doc) => !needle || [
    doc.stocktake_date, doc.effective_date, checkTitle(doc.section), doc.notes || '',
    ...(doc.items || []).flatMap((row) => [row.label, row.note || '']),
  ].some((value) => value.toLowerCase().includes(needle))).map((doc) => {
    const rows = doc.items || []
    const sums = new Map<string, { label: string; before: number | null; counted: number }>()
    for (const row of rows) {
      const sum = sums.get(row.uom) || { label: row.uom, before: 0, counted: 0 }
      sum.before = sum.before == null || row.system_qty == null ? null : sum.before + Number(row.system_qty)
      sum.counted += Number(row.actual_qty)
      sums.set(row.uom, sum)
    }
    return {
      key: `check:${doc.name}`, date: doc.stocktake_date, title: checkTitle(doc.section), caption: '盘点核对单',
      totals: [...sums.values()], changed: rows.filter((row) => Number(row.difference) !== 0).length,
      unknown: !rows.length || rows.some((row) => row.system_qty == null),
    }
  })
  return [...original, ...compared].map((row) => ({
    ...row,
    differences: row.changed ? row.totals.filter((total) => hasStocktakeDifference(total.before, total.counted)) : [],
  })).sort((a, b) => b.date.localeCompare(a.date))
})
const groups = computed(() => groupByMonth(shown.value, (row) => row.date))
const moreHistory = computed(() => Boolean((take.data && take.hasNextPage) || (checks.data && checks.hasNextPage)))
function nextHistory() {
  if (take.data && take.hasNextPage) void take.next()
  if (checks.data && checks.hasNextPage) void checks.next()
}
const entryOpen = ref(false)
const activeSheet = ref('')
const checkSheet = computed(() => checkSheets.value.find((sheet) => sheet.key === activeSheet.value))
const entrySheet = computed(() => checkSheet.value ? undefined
  : entryConfig.value?.sheets.find((sheet) => sheet.key === activeSheet.value) || entryConfig.value?.sheets[0])
const groupsForEntry = computed(() => {
  const sheet = entrySheet.value
  if (!sheet) return []
  if (sheet.itemGroup) return [sheet.itemGroup]
  const page = inventoryPages.value.find((page) => page.key === sheet.inventoryPage)
  return page?.form === 'category' && sheet.groupsFrom ? page[sheet.groupsFrom] || [] : []
})
const draftApi = useStocktakeDrafts(company)
const openDrafts = ref<StocktakeDraft[]>([])
const draftsLoading = ref(false)
const draftsError = ref(false)
let draftsRefreshPending = false
function sheetOfDraft(doc: StocktakeDraft) {
  return entryConfig.value?.sheets.find((sheet) =>
    [stocktakeSource(sheet, true), stocktakeSource(sheet, false)].some((prefix) => doc.bizhub_source.startsWith(prefix)))
}
async function readDrafts() {
  if (!canWrite.value || !company.value || !entryConfig.value) return
  if (draftsLoading.value) {
    draftsRefreshPending = true
    return
  }
  draftsLoading.value = true
  draftsError.value = false
  try {
    openDrafts.value = (await draftApi.listDrafts()).filter(sheetOfDraft)
  } catch {
    draftsError.value = true
  } finally {
    draftsLoading.value = false
    if (draftsRefreshPending) {
      draftsRefreshPending = false
      void readDrafts()
    }
  }
}
watch([company, canWrite, entryConfig], () => { void readDrafts() }, { immediate: true })
function selectSheet(key: string) {
  activeSheet.value = key
}
async function openDraft(doc: StocktakeDraft) {
  const sheet = sheetOfDraft(doc)
  if (!sheet) return
  selectSheet(sheet.key)
  entryOpen.value = true
  await nextTick()
  await entry.value?.openDraft(doc.name)
}
function onStocktakeSubmitted() {
  void readDrafts()
  void take.reload()
}
const entryScope = effectScope(true)
const entries = new Map<string, ReturnType<typeof useStocktakeEntry>>()
const entry = shallowRef<ReturnType<typeof useStocktakeEntry>>()
const checkEntries = new Map<string, ReturnType<typeof useStocktakeCheckEntry>>()
const checkEntry = shallowRef<ReturnType<typeof useStocktakeCheckEntry>>()
const entryBusy = computed(() => Boolean(entry.value?.phase || checkEntry.value?.phase))
watch([entryOpen, company, checkSheet], ([open, name, sheet]) => {
  const timing = entryConfig.value?.timing
  if (!open || !name || !sheet || !timing) {
    checkEntry.value = undefined
    return
  }
  const key = JSON.stringify([name, sheet.key])
  if (!checkEntries.has(key)) {
    const editor = entryScope.run(() => useStocktakeCheckEntry(sheet, timing, () => { void checks.reload() }))
    if (editor) checkEntries.set(key, editor)
  }
  checkEntry.value = checkEntries.get(key)
}, { immediate: true })
onScopeDispose(() => entryScope.stop())
watch([entryOpen, company, entrySheet, groupsForEntry], ([open, name, sheet, groups]) => {
  const timing = entryConfig.value?.timing
  if (!open || !name || !sheet || !groups.length || !timing) {
    entry.value = undefined
    return
  }
  const key = JSON.stringify([name, sheet.key])
  if (!entries.has(key)) {
    const editor = entryScope.run(() => useStocktakeEntry({ company: name, sheet, groups, timing }, readDrafts, onStocktakeSubmitted))
    if (editor) entries.set(key, editor)
  }
  entry.value = entries.get(key)
}, { immediate: true })
</script>

<template>
  <InventoryLedgerFrame title="盘点" card-label="盘点记录"
    search-label="搜索盘点记录" search-placeholder="搜日期、类别、规格、备注" :applied-query="search" v-model:query="draft" v-model:search-open="searchOpen"
    @apply-search="update({ q: draft.trim(), sel: undefined })" @clear-search="update({ q: undefined, sel: undefined })"
    refresh :refreshing="Boolean(take.loading)" @refresh="refreshRecords">
    <template #actions>
      <UiButton v-if="canWrite && entryConfig" :variant="entryOpen ? 'secondary' : 'primary'" :aria-expanded="entryOpen" :disabled="entryBusy || !company"
        @click="entryOpen = !entryOpen">{{ entryOpen ? '收起录入表' : '开始盘点' }}</UiButton>
    </template>
    <template #notices>
      <section v-if="canWrite && (openDrafts.length || draftsError)" class="stocktake-drafts" aria-label="未提交的盘点草稿">
        <span v-if="openDrafts.length">未提交的草稿</span>
        <UiButton v-for="doc in openDrafts" :key="doc.name" type="button" class="inv-text-button" :disabled="entryBusy"
          @click="openDraft(doc)">{{ sheetOfDraft(doc)?.title }} · {{ doc.posting_date }} 收盘 · {{ doc.modified.slice(11, 16) }} 保存</UiButton>
        <UiButton v-if="draftsError" type="button" class="inv-text-button" @click="readDrafts">草稿读取失败，重新读取</UiButton>
      </section>
      <section v-if="canWrite && entryConfig && company" v-show="entryOpen" class="stocktake-entry-area" aria-label="盘点录入">
        <nav class="stocktake-tabs" aria-label="盘点表">
          <UiButton v-for="sheet in [...entryConfig.sheets, ...checkSheets]" :key="sheet.key" type="button" class="inv-text-button"
            :aria-pressed="(checkSheet || entrySheet)?.key === sheet.key" :disabled="entryBusy" @click="selectSheet(sheet.key)">{{ sheet.title }}</UiButton>
        </nav>
        <section v-if="checkEntry && checkSheet" class="stocktake-entry inv-card" :aria-label="checkSheet.title">
          <div class="stocktake-tools">
            <label>盘点日期 <UiDateField v-model="checkEntry.date" :max="siteToday()" :disabled="Boolean(checkEntry.phase)"
              @change="checkEntry.status = ''; checkEntry.error = ''" /></label>
            <span v-if="checkEntry.cutoff">生效截止 {{ checkEntry.cutoff }} {{ entryConfig.timing.closeTime }}</span>
            <UiButton :disabled="Boolean(checkEntry.phase) || !checkEntry.cutoff" @click="checkEntry.load">{{ checkEntry.phase === 'load' ? '正在载入' : '载入系统数' }}</UiButton>
            <UiButton v-if="checkEntry.ready && !checkSheet.furnaceSplit" :disabled="Boolean(checkEntry.phase)" @click="checkEntry.fillBlanks">空白按系统数预填</UiButton>
          </div>
          <p v-if="!checkEntry.cutoff">请填写今天或更早的日期。</p>
          <template v-if="checkEntry.ready">
            <p v-if="checkEntry.warning" role="status">{{ checkEntry.warning }}</p>
            <p v-if="checkEntry.snapshotDate">{{ PRODUCTION_PAGE_CONFIG.installed }}件数参考 {{ checkEntry.snapshotDate }} {{ PRODUCTION_PAGE_CONFIG.loading }}快照，空白项请手填。</p>
            <div class="inventory-table-scroll">
              <table class="inventory-table stocktake-table stocktake-check-table">
                <thead><tr>
                  <th>项目</th><th class="inv-num">系统数</th>
                  <template v-if="checkSheet.furnaceSplit"><th>{{ PRODUCTION_PAGE_CONFIG.installed }}件数</th><th>备用件数</th><th class="inv-num">实盘合计</th></template>
                  <th v-else>实盘</th>
                  <th>差异</th><th>按编号核对</th><th>行备注</th>
                </tr></thead>
                <tbody>
                  <tr v-for="row in checkEntry.rows" :key="row.line_key">
                    <th scope="row">{{ row.label }}</th>
                    <td class="inv-num">{{ row.system_qty }} {{ row.uom }}</td>
                    <template v-if="checkSheet.furnaceSplit">
                      <td><input v-model.number="row.furnace" type="number" min="0" step="1" :disabled="Boolean(checkEntry.phase)" :aria-label="row.label + PRODUCTION_PAGE_CONFIG.installed + '件数'"></td>
                      <td><input v-model.number="row.spare" type="number" min="0" step="1" :disabled="Boolean(checkEntry.phase)" :aria-label="row.label + '备用件数'"></td>
                      <td class="inv-num">{{ checkEntry.total(row) ?? '—' }}</td>
                    </template>
                    <td v-else><input v-model.number="row.actual" type="number" min="0" step="1" :disabled="Boolean(checkEntry.phase)" :aria-label="row.label + '实盘'"></td>
                    <td :class="checkEntry.deltaTone(row)">{{ checkEntry.total(row) === null ? '—' : stocktakeTitle(row.system_qty, checkEntry.total(row)!, row.uom) }}</td>
                    <td>
                      <UiButton v-if="row.codes" class="inv-text-button" type="button" :disabled="Boolean(checkEntry.phase)" @click="checkEntry.openCodes(row)">
                        {{ row.evidence ? '查看已核对编号' : '按编号核对' }}
                      </UiButton>
                      <span v-else>—</span>
                    </td>
                    <td><input v-model="row.note" :aria-label="row.label + '备注'" :disabled="Boolean(checkEntry.phase)" placeholder="可选"></td>
                  </tr>
                </tbody>
              </table>
            </div>
            <label class="stocktake-remarks">备注 <textarea v-model="checkEntry.notes" rows="2" :disabled="Boolean(checkEntry.phase)" /></label>
            <div class="stocktake-tools">
              <span>只作核对，不改库存账。</span>
              <UiButton variant="primary" :disabled="Boolean(checkEntry.phase) || Boolean(checkEntry.missing.length)" @click="checkEntry.save">
                {{ checkEntry.phase === 'save' ? '正在保存' : '保存核对单' }}
              </UiButton>
              <span v-if="checkEntry.missing.length">请填写非负整数：{{ checkEntry.missing.map((row) => row.label).join('、') }}。</span>
            </div>
          </template>
          <p v-if="checkEntry.error" class="stocktake-alert" role="alert">{{ checkEntry.error }}</p>
          <p v-if="checkEntry.status" role="status">{{ checkEntry.status }}</p>

          <UiDetailPanel :open="Boolean(checkEntry.codeRow)" :title="checkEntry.codeRow ? checkEntry.codeRow.label + ' · 按编号核对' : ''"
            :subtitle="checkEntry.cutoff + ' 收盘'" @close="checkEntry.codeRow = undefined">
            <template v-if="checkEntry.codeRow">
              <section class="inventory-detail-section stocktake-code-controls">
                <p>系统 {{ checkEntry.codeRow.codes?.length || 0 }} 个 · 勾到 {{ checkEntry.foundCount }} 个 · 补录 {{ checkEntry.manualCodes.length }} 个</p>
                <p v-if="checkEntry.total(checkEntry.codeRow) !== null && checkEntry.total(checkEntry.codeRow) !== checkEntry.foundCount + checkEntry.manualCodes.length">
                  按编号核对数与实盘数相差 {{ Math.abs(checkEntry.total(checkEntry.codeRow)! - checkEntry.foundCount - checkEntry.manualCodes.length) }} {{ checkEntry.codeRow.uom }}
                </p>
                <label class="stocktake-remarks">搜索系统编号 <input v-model="checkEntry.codeSearch" type="search"></label>
                <div class="stocktake-tools">
                  <UiButton class="inv-text-button" type="button" :disabled="!checkEntry.shownCodes.length"
                    @click="checkEntry.shownCodes.forEach((row) => row.status = checkStatus.found)">勾选显示的编号</UiButton>
                  <UiButton class="inv-text-button" type="button" :disabled="!checkEntry.shownCodes.length"
                    @click="checkEntry.shownCodes.forEach((row) => row.status = checkStatus.missing)">取消显示的勾选</UiButton>
                </div>
                <ul v-if="checkEntry.shownCodes.length" class="check-code-list">
                  <li v-for="(row, index) in checkEntry.shownCodes" :key="index">
                    <label><input type="checkbox" :checked="row.status === checkStatus.found"
                      @change="row.status = ($event.target as HTMLInputElement).checked ? checkStatus.found : checkStatus.missing"> {{ row.code }}</label>
                  </li>
                </ul>
                <p v-else>{{ checkEntry.codeSearch ? '没有符合的编号。' : '系统没有在库编号。' }}</p>
              </section>
              <section class="inventory-detail-section stocktake-code-controls">
                <form class="stocktake-tools" @submit.prevent="checkEntry.addCode">
                  <label>补录编号 <input v-model="checkEntry.manualCode" maxlength="140"></label>
                  <UiButton type="submit" :disabled="!checkEntry.manualCode.trim()">添加</UiButton>
                </form>
                <p v-if="checkEntry.codeMessage" role="status">{{ checkEntry.codeMessage }}</p>
                <ul v-if="checkEntry.manualCodes.length" class="check-code-list">
                  <li v-for="row in checkEntry.manualCodes" :key="row.code">{{ row.code }}
                    <UiButton class="inv-text-button" type="button" :aria-label="'移除 ' + row.code"
                      @click="checkEntry.codeDraft = checkEntry.codeDraft.filter((code) => code !== row)">移除</UiButton>
                  </li>
                </ul>
              </section>
              <UiButton variant="primary" @click="checkEntry.applyCodes">记下编号核对</UiButton>
            </template>
          </UiDetailPanel>
        </section>
        <section v-if="entry && entrySheet" class="stocktake-entry inv-card" :aria-label="entrySheet.title">
          <div class="stocktake-tools">
            <label>盘点日期 <UiDateField v-model="entry.date" :max="siteToday()" :disabled="entry.locked" /></label>
            <label class="stocktake-check"><input v-model="entry.morning" type="checkbox" :disabled="entry.locked">上午盘点，按前一天收盘生效</label>
            <span v-if="entry.postingDate">生效截止 {{ entry.postingDate }} {{ entryConfig.timing.closeTime }}</span>
          </div>
          <div class="stocktake-tools">
            <UiButton :disabled="entry.locked || !entry.validDate || entry.missing" @click="entry.loadSystem">
              {{ entry.phase === 'load' ? '正在载入' : '载入系统数' }}
            </UiButton>
            <UiButton :disabled="entry.locked || !entry.systemReady" @click="entry.fillBlanks">空白按系统数预填</UiButton>
            <template v-if="entrySheet.defaultItems">
              <select v-model="entry.extraItem" aria-label="选择新增规格" :disabled="entry.locked || !entry.extras.length">
                <option value="">选择规格</option>
                <option v-for="item in entry.extras" :key="item.name" :value="item.name">{{ item.item_name }}</option>
              </select>
              <UiButton :disabled="entry.locked || !entry.extraItem" @click="entry.addRow">新增规格</UiButton>
            </template>
            <UiButton v-if="entry.draft" :disabled="Boolean(entry.phase) || entry.awaitingReadback" @click="entry.reset">新建盘点</UiButton>
          </div>
          <p v-if="entry.master.items.loading || entry.master.warehouses.loading" role="status">正在读取盘点项目。</p>
          <p v-else-if="entry.master.items.error || entry.master.warehouses.error || entry.missing" role="alert">盘点项目或仓库没有读齐，请核对配置。</p>
          <div class="inventory-table-scroll">
            <table class="inventory-table stocktake-table">
              <thead>
                <tr>
                  <th :rowspan="entrySheet.columns ? 2 : 1" scope="col">{{ entrySheet.columns ? '规格' : '项目' }}</th>
                  <th v-for="place in entrySheet.columns || []" :key="place.label" colspan="3" scope="colgroup">{{ place.label }}</th>
                  <template v-if="!entrySheet.columns"><th scope="col">系统数</th><th scope="col">实盘</th><th scope="col">差异</th></template>
                  <th :rowspan="entrySheet.columns ? 2 : 1" scope="col">备注</th>
                </tr>
                <tr v-if="entrySheet.columns">
                  <template v-for="place in entrySheet.columns" :key="place.label">
                    <th scope="col">系统数</th><th scope="col">实盘</th><th scope="col">差异</th>
                  </template>
                </tr>
              </thead>
              <tbody>
                <tr v-for="row in entry.rows" :key="row.key">
                  <th scope="row">{{ row.label }}<small v-if="!row.item">未找到货品</small></th>
                  <template v-for="(place, index) in row.places" :key="index">
                    <td class="inv-num"><UiNumberOrigin :value="systemNumber(entry, row, place, index)"
                      :label="[row.label, entrySheet.columns ? place.label : ''].filter(Boolean).join(' ')"
                      @open="openEntryOrigin(entry, row, place, index)" /></td>
                    <td>
                      <input type="number" min="0" :step="entrySheet.decimal ? 'any' : 1" :value="entry.actual(row, index)"
                        :aria-label="[row.label, entrySheet.columns ? place.label : '', '实盘'].filter(Boolean).join(' ')"
                        :disabled="entry.locked || !row.item || Boolean(row.item.has_serial_no)"
                        @input="entry.setActual(row, index, ($event.target as HTMLInputElement).value)">
                    </td>
                    <td class="stocktake-difference" :class="entry.differenceTone(entry.difference(row, place, index), place)">
                      {{ entry.differenceLabel(entry.difference(row, place, index)) }}
                      <small v-for="line in entry.mergedPreview(row, place)" :key="line.warehouse">
                        {{ line.warehouse }} {{ entry.differenceLabel(line.delta) }}
                      </small>
                    </td>
                  </template>
                  <td><input v-model="entry.rowNotes[row.key]" :aria-label="row.label + '备注'" placeholder="可选" :disabled="entry.locked"></td>
                </tr>
              </tbody>
            </table>
          </div>
          <label class="stocktake-remarks">备注 <textarea v-model="entry.remarks" rows="2" :disabled="entry.locked" /></label>
          <div class="stocktake-tools">
            <span>单位 {{ entrySheet.unit }} · 有填写的实盘项才会入账</span>
            <UiButton v-if="entry.writable && !entry.closed && !entry.awaitingReadback" :disabled="Boolean(entry.phase) || entry.missing || Boolean(entry.blockedLine) || !entry.entered.length || !entry.systemReady || Boolean(entry.preview)"
              @click="entry.saveDraft">保存草稿</UiButton>
            <UiButton v-if="entry.writable && !entry.closed && !entry.awaitingReadback" variant="primary"
              :disabled="Boolean(entry.phase) || entry.missing || entry.preview?.docstatus !== 0" @click="entry.confirmDraft">确认保存盘点</UiButton>
            <template v-if="entry.awaitingReadback">
              <UiButton :disabled="Boolean(entry.phase)" @click="entry.checkSubmission">读取提交结果</UiButton>
              <UiButton :disabled="Boolean(entry.phase)" @click="entry.reopenDraft">重新打开草稿</UiButton>
            </template>
          </div>
          <p v-if="entry.scopeNotice" class="stocktake-alert" role="alert">{{ entry.scopeNotice }}</p>
          <p v-if="entry.error" class="stocktake-alert" role="alert">{{ entry.error }}</p>
          <p v-if="entry.notice" role="status">{{ entry.notice }}</p>
        </section>
        <p v-if="entrySheet && !groupsForEntry.length" role="alert">盘点表的货品分组还没有配置。</p>
      </section>
    </template>
    <ReadBlock v-if="!take.data || take.error" :reads="take" label="原生盘点记录" />
    <ReadBlock v-if="checkSheets.length && (!checks.data || checks.error)" :reads="checks" label="盘点核对记录" />
    <template v-if="take.data || checks.data">
      <div class="inv-head inventory-stocktake-row"><span>盘点日期</span><span>盘点范围</span><span class="inv-num">系统／实盘</span><span class="inv-num">差异</span></div>
      <MonthFoldList :groups="groups" :reference-year="thisYear()" :expand-all="Boolean(search)" empty-text="没有符合条件的盘点记录。">
        <template #summary="{ group }">· {{ group.rows.length }} 次</template>
        <template #month="{ group }">
          <ul class="inv-rows">
            <li v-for="entry in group.rows" :key="entry.key">
              <button class="inv-row inventory-stocktake-row" type="button" @click="update({ sel: entry.key })">
                <span class="inv-row__date">{{ entry.date }}</span>
                <span>{{ entry.title }}<small class="inventory-row-note">{{ entry.caption }}</small></span>
                <span class="inv-num">
                  <span v-for="total in entry.totals" :key="total.label" class="inventory-row-note">
                    {{ total.before == null ? '—' : fmtNumber(total.before, 3) }}／{{ fmtNumber(total.counted, 3) }} {{ total.label }}
                  </span>
                </span>
                <span class="inv-num">
                  <UiTag v-if="entry.changed" meaning="notice">{{ entry.changed }} 项有差异</UiTag>
                  <UiTag v-else :meaning="entry.unknown ? 'info' : 'done'">{{ entry.unknown ? '有未记系统数' : '账实一致' }}</UiTag>
                  <span v-for="total in entry.differences" :key="total.label" class="inventory-row-note">{{ stocktakeTitle(total.before, total.counted, total.label) }}</span>
                </span>
              </button>
            </li>
          </ul>
        </template>
      </MonthFoldList>
      <button v-if="moreHistory" type="button" class="inv-more-rows" :disabled="take.loading || checks.loading" @click="nextHistory">再看更早的盘点</button>
    </template>
    <NumberOriginDrawer :origin="origin" @close="origin.close()" />
    <template #after>
      <UiDetailPanel :open="Boolean(record)" :title="recordOrigin.isOpen ? '数字来源' : record ? documentSummary(record) : ''"
        :subtitle="recordOrigin.isOpen ? recordOrigin.target?.label : record?.posting_date" @close="closeRecord">
        <template v-if="record && recordOrigin.isOpen">
          <section class="inventory-detail-section">
            <UiButton type="button" class="inv-text-button" @click="recordOrigin.close()">← 返回盘点记录</UiButton>
          </section>
          <NumberOriginStatement :statement="recordOrigin.statement" :loading="recordOrigin.loading" :error="recordOrigin.error" :reload="recordOrigin.reload" />
        </template>
        <template v-else-if="record">
          <section v-if="primaryRows.length" class="inventory-detail-section">
            <h3>{{ STOCK_SPEC_FAMILY.primaryLabel }} 差额</h3>
            <p v-for="total in primaryTotals" :key="total.label">
              系统 {{ total.before == null ? '未记录' : fmtNumber(total.before, 3) }}／实盘 {{ fmtNumber(total.counted, 3) }} {{ total.label }} · {{ stocktakeTitle(total.before, total.counted, total.label) }}
            </p>
          </section>
          <section v-if="record.remarksText" class="inventory-detail-section"><h3>备注</h3><p>{{ record.remarksText }}</p></section>
          <section class="inventory-detail-section inventory-table-scroll">
            <h3>逐项对照</h3>
            <table class="inventory-table">
              <thead><tr><th>项目</th><th>仓库</th><th class="inv-num">系统</th><th class="inv-num">实盘</th><th class="inv-num">差异</th></tr></thead>
              <tbody>
                <tr v-for="row in record.rows" :key="row.name">
                  <th scope="row">{{ labelOf(row) }}</th><td>{{ warehouseLabel(row.warehouse) }}</td>
                  <td class="inv-num"><UiNumberOrigin v-if="recordTarget(row)" :value="row.current_qty == null ? null : fmtNumber(row.current_qty, 3)"
                    :label="labelOf(row)" @open="recordOrigin.open(recordTarget(row)!)" />
                    <template v-else>{{ row.current_qty == null ? '—' : fmtNumber(row.current_qty, 3) }}</template></td>
                  <td class="inv-num">{{ fmtNumber(row.qty, 3) }} {{ unit(row) }}</td>
                  <td class="inv-num">{{ stocktakeTitle(row.current_qty, row.qty, unit(row)) }}</td>
                </tr>
              </tbody>
            </table>
            <p><NativeDocEditPanel view doctype="Stock Reconciliation" :name="record.name" @saved="take.reload()" /></p>
          </section>
          <StocktakeBatchLines :key="'batches:' + record.name" :record="record.name" :rows="record.rows" />
          <ErpnextOriginals view="inventory" :key="record.name" doctype="Stock Reconciliation" :name="record.name" />
        </template>
      </UiDetailPanel>
      <UiDetailPanel :open="Boolean(checkSelection)" :title="checkSelection ? checkTitle(checkSelection.section) + ' · 盘点核对单' : ''"
        :subtitle="checkSelection?.stocktake_date" @close="update({ sel: undefined })">
        <ReadBlock v-if="checkDetail" :reads="{ loading: checkDetail.loading, error: checkDetail.error, data: checkDetail.doc, reload: checkDetail.reload }" label="核对单明细">
          <template v-if="checkDetail.doc">
            <section class="inventory-detail-section">
              <p>截至 {{ checkDetail.doc.effective_date }} 收盘 · 只作核对，不改库存账。</p>
              <p v-if="checkDetail.doc.notes">{{ checkDetail.doc.notes }}</p>
            </section>
            <section class="inventory-detail-section inventory-table-scroll">
              <h3>逐项对照</h3>
              <table class="inventory-table">
                <thead><tr>
                  <th>项目</th><th class="inv-num">系统数</th><th class="inv-num">实盘</th><th>差异</th><th>行备注</th>
                </tr></thead>
                <tbody>
                  <tr v-for="row in checkDetail.doc.items" :key="row.line_key">
                    <th scope="row">{{ row.label }}</th>
                    <td class="inv-num">{{ row.system_qty ?? '—' }}</td>
                    <td class="inv-num">
                      {{ row.actual_qty ?? '—' }} {{ row.uom }}
                      <small v-if="checkedSheet?.furnaceSplit" class="inventory-row-note">
                        {{ PRODUCTION_PAGE_CONFIG.installed }} {{ row.furnace_actual ?? '—' }}／备用 {{ row.spare_actual ?? '—' }}
                      </small>
                    </td>
                    <td :class="{ 'stocktake-alert': Math.abs(row.difference) > checkAlertDiff(row.line_key) }">
                      {{ row.actual_qty == null ? '—' : stocktakeTitle(row.system_qty, row.actual_qty, row.uom) }}
                    </td>
                    <td>{{ row.note || '—' }}</td>
                  </tr>
                </tbody>
              </table>
            </section>
            <section v-if="checkDetail.doc.codes?.length" class="inventory-detail-section">
              <h3>编号核对</h3>
              <details v-for="row in checkDetail.doc.items.filter((item) => codesByLine.has(item.line_key))" :key="row.line_key">
                <summary>{{ row.label }} · {{ codesByLine.get(row.line_key)?.length }} 个编号</summary>
                <ul>
                  <li v-for="(code, index) in codesByLine.get(row.line_key)" :key="index">{{ code.code }} · {{ code.status }}</li>
                </ul>
              </details>
            </section>
          </template>
        </ReadBlock>
      </UiDetailPanel>
    </template>
  </InventoryLedgerFrame>
</template>

<style scoped>
.stocktake-entry-area { display: grid; gap: var(--ds-space-2); }
.stocktake-drafts, .stocktake-tabs { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.stocktake-drafts { color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.stocktake-tabs button[aria-pressed="true"] { color: var(--ds-accent); text-decoration: underline; text-underline-offset: 4px; }
.stocktake-entry { display: grid; gap: var(--ds-space-3); padding: var(--ds-space-4); }
.stocktake-tools { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); font-size: var(--ds-fs-caption); }
.stocktake-tools label, .stocktake-remarks { display: flex; align-items: center; gap: var(--ds-space-2); }
.stocktake-entry input:not([type="checkbox"]), .stocktake-entry select, .stocktake-entry textarea,
.stocktake-code-controls input:not([type="checkbox"]) {
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  padding: var(--ds-space-1) var(--ds-space-2);
  background: var(--ds-card);
  color: inherit;
  font: inherit;
}
.stocktake-table input { width: 6em; }
.stocktake-table input[type="number"] { text-align: right; font-variant-numeric: tabular-nums; }
.stocktake-table th, .stocktake-difference { white-space: nowrap; }
.stocktake-table small { display: block; color: var(--ds-secondary); }
.stocktake-remarks textarea { flex: 1; }
.stocktake-alert { color: var(--ds-danger); font-weight: var(--ds-weight-medium); }
.stocktake-up { color: var(--ds-success); }
.stocktake-down { color: var(--ds-warn); }
.stocktake-check-table td { white-space: nowrap; }
.check-code-list {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(8em, 1fr));
  gap: var(--ds-space-2);
  padding: 0;
  list-style: none;
}
</style>
