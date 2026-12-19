<script setup lang="ts">
import UiDetailPanel from './ui/UiDetailPanel.vue'
import VatDocumentForm from '@/erpnext/write/VatDocumentForm.vue'
import PurchaseLineForm from '@/erpnext/write/PurchaseLineForm.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

// 供应商主页（对象主页形态，照样机）：对象名和办事按钮 → 汇总数 → 分段（款项、应付、历史采购、进项发票、资料）→ 每段按月折叠 → 点一行出右侧抽屉。
// 汇总数都在 ERPNext 服务端数和求和；每段按年读，读不完有“读取更多”。
import UiStatRow from '@/components/ui/UiStatRow.vue'
import { computed, ref } from 'vue'
import { useDoc } from 'frappe-ui'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import DataView from './DataView.vue'
import MonthFoldList from './MonthFoldList.vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import { SUPPLIER_HOME_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import UiButton from './ui/UiButton.vue'
import UiTabs from './ui/UiTabs.vue'
import UiTag from './ui/UiTag.vue'
import SupplierRecordDrawer from './SupplierRecordDrawer.vue'
import { groupByMonth } from '../composables/useMonthFold'
import type { PresentSpec } from '../dataView'
import { siteToday } from '../erpnext/documents'
import { erpnextBoot } from '../erpnext/session'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { useSupplierHistory, useSupplierPayables } from '../erpnext/supplierHome'
import { purchaseLabel, supplierLink, useSuppliers, type Supplier, type LedgerDocType } from '../erpnext/procurement'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'

const props = defineProps<{ supplier: string; year: number; currentYear: number }>()
const emit = defineEmits<{ select: [supplier: string, year: number] }>()
const suppliers = useSuppliers('home')
const supplierSearch = ref('')
const supplierChoices = computed(() => {
  const term = supplierSearch.value.trim().toLocaleLowerCase()
  return term ? (suppliers.records || []).filter(row => row.supplier_name.toLocaleLowerCase().includes(term)
    || row.name.toLocaleLowerCase().includes(term)) : suppliers.data || []
})
function chooseMatch() {
  if (supplierSearch.value.trim() && supplierChoices.value.length === 1 && supplierChoices.value[0])
    emit('select', supplierChoices.value[0].name, props.year)
}

const { supplier, year } = props
const years = computed(() => Array.from({ length: props.currentYear - Math.min(year, props.currentYear - 1) + 1 },
  (_, index) => props.currentYear - index))
const profile = supplier ? useDoc<Supplier>({ doctype: 'Supplier', name: supplier }) : null
const profileRead = computed(() => ({ loading: profile?.loading, error: profile?.error, data: profile?.doc, reload: profile?.reload }))
const history = supplier ? useSupplierHistory(supplier, year) : null
const payables = supplier ? useSupplierPayables(supplier) : null
const origin = useFinancialNumberOrigin()
const date = payables?.date || siteToday()
const directorySpec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'supplier_name', label: '供应商' }, { field: 'balance', label: '应付余额', align: 'right' },
] }
function openBalance(party: string, partyName: string, expected: number) {
  void origin.open({ kind: 'balance', label: partyName + ' · 应付余额', partyType: 'Supplier', party, partyName, expected, date })
}
const balance = computed(() => payables?.report.data?.result?.find((row) => row?.party === supplier))

type RecordType = LedgerDocType
type Row = { key: string; doctype: RecordType; name: string; date: string; [field: string]: unknown }
const tab = ref('pays')
const search = ref('')
const appliedSearch = ref('')
const received = (percent: number) => percent >= 100 ? '已到货' : percent > 0 ? '部分到货' : ''
const payRows = computed<Row[]>(() => (history?.payments.data || []).map((row) => ({
  key: `Payment Entry:${row.name}`, doctype: 'Payment Entry', name: row.name, date: row.posting_date,
  what: '付款', mode: row.mode_of_payment || '—', amount: Number(row.paid_amount), unallocated: Number(row.unallocated_amount),
})))
const dueRows = computed<Row[]>(() => (payables?.bills.data || []).map((row) => ({
  key: `Purchase Invoice:${row.name}`, doctype: 'Purchase Invoice', name: row.name, date: row.posting_date,
  what: purchaseLabel(row), arrival: received(row.per_received), amount: Number(row.grand_total), outstanding: Number(row.outstanding_amount),
})))
const buyRows = computed<Row[]>(() => {
  const term = appliedSearch.value.toLocaleLowerCase()
  return [
    ...(history?.invoices.data || []).map((row) => ({ row, doctype: 'Purchase Invoice' as const, date: row.posting_date })),
    ...(history?.orders.data || []).map((row) => ({ row, doctype: 'Purchase Order' as const, date: row.transaction_date })),
  ].filter(({ row, date }) => !term || [date, purchaseLabel(row), ...(row.items || []).map((line) => line.item_name)]
    .some((value) => value?.toLocaleLowerCase().includes(term)))
    .sort((a, b) => b.date.localeCompare(a.date))
    .map(({ row, doctype, date }) => ({
      key: `${doctype}:${row.name}`, doctype, name: row.name, date, what: purchaseLabel(row), arrival: received(row.per_received),
      amount: doctype === 'Purchase Order' ? null : Number(row.grand_total),
      outstanding: doctype === 'Purchase Order' ? null : Number(row.outstanding_amount),
    }))
})
const vatRows = computed<Row[]>(() => (history?.vats.data || []).map((row) => ({
  key: `VAT Invoice:${row.name}`, doctype: 'VAT Invoice', name: row.name, date: row.posting_date,
  what: '收到增值税发票', amount: Number(row.grand_total), unallocated: Number(row.unallocated_amount),
})))
const tabs = computed(() => [
  { key: 'pays', label: '款项', count: history?.payments.data ? payRows.value.length : null },
  { key: 'due', label: '应付', count: payables?.bills.data ? dueRows.value.length : null },
  { key: 'buys', label: '历史采购', count: history?.invoices.data && history.orders.data ? buyRows.value.length : null },
  { key: 'vat', label: '进项发票', count: history?.vats.data ? vatRows.value.length : null },
  { key: 'info', label: '资料' },
])
const money2 = (value: unknown) => value == null ? '' : money(Number(value))
const sum = (rows: Row[]) => rows.reduce((total, row) => total + Number(row.amount || 0), 0)
const buyColumns = [
  { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '品名 × 数量' }, { field: 'arrival', label: '到货', width: '84px' },
  { field: 'amount', label: '金额', align: 'right' as const, width: '120px' }, { field: 'outstanding', label: '未付', align: 'right' as const, width: '120px' },
]
const specs: Record<string, PresentSpec> = {
  pays: { spec_version: 1, kind: 'table', title: '', columns: [
    { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '业务' }, { field: 'mode', label: '付款方式', width: '88px' },
    { field: 'unallocated', label: '挂接', width: '84px' }, { field: 'amount', label: '金额', align: 'right', width: '120px' },
  ] },
  due: { spec_version: 1, kind: 'table', title: '', columns: buyColumns },
  buys: { spec_version: 1, kind: 'table', title: '', columns: buyColumns },
  vat: { spec_version: 1, kind: 'table', title: '', columns: [
    { field: 'date', label: '日期', width: '92px' }, { field: 'what', label: '业务' }, { field: 'unallocated', label: '挂接', width: '84px' },
    { field: 'amount', label: '价税合计', align: 'right', width: '120px' },
  ] },
}
const months = computed(() => groupByMonth(tab.value === 'pays' ? payRows.value : tab.value === 'buys' ? buyRows.value : vatRows.value, (row) => row.date))

const selected = ref<{ doctype: RecordType; name: string } | null>(null)
const entry = ref<'purchase' | 'vat' | null>(null)
const newPayment = ref(false)
function open(doctype: RecordType, name: string) {
  newPayment.value = false
  selected.value = { doctype, name }
}
function refreshed() {
  window.location.reload()
}
</script>

<template>
  <div class="supplier-controls">
    <ReadBlock :reads="suppliers" label="供应商名单">
      <BusinessSearchField v-model="supplierSearch" placeholder="搜索供应商" @submit="chooseMatch" />
      <select :value="supplier" aria-label="切换供应商" @change="emit('select', ($event.target as HTMLSelectElement).value, year)">
        <option :value="supplier">{{ profile?.doc?.supplier_name || (supplier ? '当前供应商' : '选一家供应商') }}</option>
        <option v-for="row in supplierChoices.filter((item) => item.name !== supplier)" :key="row.name" :value="row.name">{{ row.supplier_name }}</option>
      </select>
      <label><input v-model="suppliers.showDormant" type="checkbox"> 显示无交易与已归档</label>
    </ReadBlock>
    <select :value="year" aria-label="年份" @change="emit('select', supplier, Number(($event.target as HTMLSelectElement).value) || currentYear)">
      <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
    </select>
  </div>
  <p v-if="!supplier" class="supplier-empty">选一家供应商，看它的款项、应付、历史采购和进项发票。</p>

  <ReadBlock v-if="!supplier" :reads="suppliers" label="供应商应付余额">
    <DataView v-if="suppliers.records" :spec="directorySpec" :rows="supplierChoices" :row-key="row => String(row.name)" compact>
      <template #cell-supplier_name="{ row }"><RouterLink :to="supplierLink(row.name)">{{ row.supplier_name }}</RouterLink>
        <UiTag v-if="!row.active" quiet>{{ row.disabled ? '已归档' : '近两年无交易' }}</UiTag></template>
      <template #cell-balance="{ row }"><UiNumberOrigin :value="money(row.balance)" :label="row.supplier_name + '应付余额'"
        @open="openBalance(row.name, row.supplier_name, row.balance)" /></template>
    </DataView>
  </ReadBlock>

  <template v-if="profile && history && payables">
    <div class="supplier-head">
      <h2>{{ profile.doc?.supplier_name || supplier }}</h2>
      <UiButton v-if="erpnextBoot?.bizhub_page_write && profile.doc" variant="primary" @click="selected = null; newPayment = true">补付款</UiButton>
    </div>

    <UiStatRow>
      <div class="ui-stat">
        <span>预付（未分配）</span>
        <ReadBlock :reads="payables.report" label="未分配付款"><b>{{ money(balance?.advance) }}</b></ReadBlock>
      </div>
      <div class="ui-stat">
        <span>{{ year }} 年付款</span>
        <ReadBlock :reads="history.paid" label="年度付款合计"><b>{{ money(history.paid.data?.[0]?.total) }}</b></ReadBlock>
        <small>{{ history.paid.data?.[0]?.n ?? 0 }} 笔</small>
      </div>
      <div class="ui-stat">
        <span>未付</span>
        <ReadBlock :reads="payables.unpaid" label="未付金额"><b><UiNumberOrigin :value="payables.unpaid.data ? money(payables.unpaid.data[0]?.total || 0) : null" label="未付金额"
          @open="origin.open({ kind: 'open', doctype: 'Purchase Invoice', label: '未付采购单', filters: payables.filters, expected: Number(payables.unpaid.data?.[0]?.total || 0) })" /></b></ReadBlock>
        <small>{{ payables.unpaid.data?.[0]?.n ?? 0 }} 张采购应付单</small>
      </div>
      <!-- 净欠/多付原来挤在“未付”下面那行小字里（所有者 12-09：数字下面只放一个补充数），单列一格。 -->
      <div class="ui-stat">
        <span>{{ Number(balance?.outstanding || 0) < 0 ? '多付' : '净欠' }}</span>
        <ReadBlock :reads="payables.report" label="应付余额"><b><UiNumberOrigin :value="payables.report.data ? money(Math.abs(balance?.outstanding || 0)) : null" label="应付余额"
          @open="openBalance(supplier, profile.doc?.supplier_name || supplier, Number(balance?.outstanding || 0))" /></b></ReadBlock>
      </div>
      <div class="ui-stat">
        <span>{{ year }} 年采购</span>
        <ReadBlock :reads="history.purchaseTotals" label="年度采购合计"><b>{{ money(history.purchaseTotals.data?.[0]?.total) }}</b></ReadBlock>
        <small>{{ history.purchaseTotals.data?.[0]?.n ?? 0 }} 张采购应付单</small>
      </div>
      <div class="ui-stat">
        <span>收到进项发票</span>
        <ReadBlock :reads="history.vatTotals" label="年度进项发票合计"><b>{{ money(history.vatTotals.data?.[0]?.total) }}</b></ReadBlock>
        <small>{{ history.vatTotals.data?.[0]?.n ?? 0 }} 张</small>
      </div>
    </UiStatRow>

    <div class="supplier-controls supplier-tabs-row">
      <UiTabs :tabs="tabs" :model-value="tab" aria-label="分段" @update:model-value="tab = $event" />
      <UiButton v-if="tab === 'vat' && erpnextBoot?.bizhub_page_write" @click="entry = 'vat'">登记进项发票</UiButton>
    </div>

    <section v-if="tab === 'info'" class="supplier-section" aria-label="资料">
      <ReadBlock :reads="profileRead" label="供应商资料">
        <dl v-if="profile.doc" class="supplier-facts">
          <dt>全称</dt><dd>{{ profile.doc.supplier_name }}</dd>
          <dt>分组</dt><dd>{{ profile.doc.supplier_group || '—' }}</dd>
          <dt>国家</dt><dd>{{ profile.doc.country || '—' }}</dd>
          <dt>账期</dt><dd>{{ profile.doc.payment_terms || '—' }}</dd>
          <dt>税号</dt><dd>{{ profile.doc.tax_id || '—' }}</dd>
        </dl>
        <NativeDocEditPanel doctype="Supplier" :name="supplier" label="改供应商资料" @saved="profile?.reload(); suppliers.reload()" />
      </ReadBlock>
      <!-- 资料核对：挂在供应商上的存档原件（营业执照、合同、开票资料等，第 47 轮起由办公存档带过来）。 -->
      <ErpnextOriginals :key="supplier" doctype="Supplier" :name="supplier" label="资料核对（存档原件）" show-empty
        :source-prefix="SUPPLIER_HOME_CONFIG.archiveSourcePrefix" />
    </section>

    <section v-else class="supplier-section" :aria-label="tabs.find((item) => item.key === tab)?.label">
      <div v-if="tab === 'buys'" class="supplier-controls">
        <BusinessSearchField v-model="search" placeholder="按日期、品名搜采购" @submit="appliedSearch = search.trim()" />
        <UiButton v-if="erpnextBoot?.bizhub_page_write" @click="entry = 'purchase'">补采购</UiButton>
      </div>
      <ReadBlock :reads="tab === 'pays' ? history.payments : tab === 'due' ? payables.bills : tab === 'buys' ? [history.invoices, history.orders] : history.vats"
        :label="tab === 'pays' ? '付款记录' : tab === 'due' ? '未付采购应付单' : tab === 'buys' ? '历史采购' : '进项发票'">
        <DataView v-if="tab === 'due'" :spec="specs.due" :rows="dueRows" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
          empty-text="没有未付的采购应付单" @row-activate="open($event.doctype as RecordType, String($event.name))">
          <template #cell-date="{ row }">{{ String(row.date).slice(5) }}</template>
          <template #cell-arrival="{ row }"><UiTag v-if="row.arrival" :meaning="row.arrival === '已到货' ? 'done' : 'notice'" quiet>{{ row.arrival }}</UiTag></template>
          <template #cell-amount="{ row }">{{ money2(row.amount) }}</template>
          <template #cell-outstanding="{ row }">{{ money2(row.outstanding) }}</template>
        </DataView>
        <MonthFoldList v-else :key="tab" :groups="months" :reference-year="year" :expand-all="tab === 'buys' && !!appliedSearch"
          :empty-text="tab === 'pays' ? '这一年没有付款记录' : tab === 'buys' ? '没有符合条件的采购记录' : '这一年没有进项发票'">
          <template #summary="{ group }">· {{ group.rows.length }} {{ tab === 'vat' ? '张' : '笔' }} · {{ money(sum(group.rows)) }}</template>
          <template #month="{ group }">
            <DataView :spec="specs[tab]" :rows="group.rows" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
              @row-activate="open($event.doctype as RecordType, String($event.name))">
              <template #cell-date="{ row }">{{ String(row.date).slice(5) }}</template>
              <template #cell-mode="{ row }"><span class="supplier-muted">{{ row.mode }}</span></template>
              <template #cell-arrival="{ row }"><UiTag v-if="row.arrival" :meaning="row.arrival === '已到货' ? 'done' : 'notice'" quiet>{{ row.arrival }}</UiTag></template>
              <template #cell-unallocated="{ row }">
                <UiTag v-if="Number(row.unallocated)" meaning="notice" quiet>{{ tab === 'vat' ? '待挂接' : '预付' }} {{ money(Number(row.unallocated)) }}</UiTag>
                <UiTag v-else meaning="done" quiet>{{ tab === 'vat' ? '已挂接' : '已挂完' }}</UiTag>
              </template>
              <template #cell-amount="{ row }">{{ row.amount == null ? '未开采购应付单' : money2(row.amount) }}</template>
              <template #cell-outstanding="{ row }">{{ Number(row.outstanding) ? money2(row.outstanding) : '' }}</template>
            </DataView>
          </template>
        </MonthFoldList>
        <UiButton v-if="tab === 'pays' && history.payments.hasNextPage" :disabled="history.payments.loading" @click="history.payments.next()">读取更多付款</UiButton>
        <UiButton v-if="tab === 'due' && payables.bills.hasNextPage" :disabled="payables.bills.loading" @click="payables.bills.next()">读取更多未付单据</UiButton>
        <UiButton v-if="tab === 'buys' && (history.invoices.hasNextPage || history.orders.hasNextPage)" :disabled="history.invoices.loading || history.orders.loading"
          @click="history.invoices.hasNextPage && history.invoices.next(); history.orders.hasNextPage && history.orders.next()">读取更多采购</UiButton>
        <UiButton v-if="tab === 'vat' && history.vats.hasNextPage" :disabled="history.vats.loading" @click="history.vats.next()">读取更多发票</UiButton>
      </ReadBlock>
    </section>

    <UiDetailPanel v-if="entry" open :title="entry === 'vat' ? '登记进项发票' : '补采购'" @close="entry = null">
      <VatDocumentForm direction="进项" v-if="entry === 'vat'" :supplier="supplier" @close="entry = null" @saved="refreshed" />
      <PurchaseLineForm v-else :supplier="supplier" @close="entry = null" @saved="refreshed" />
    </UiDetailPanel>
    <SupplierRecordDrawer v-if="selected || newPayment" :key="JSON.stringify([selected, newPayment])"
      :supplier="supplier" :supplier-name="profile.doc?.supplier_name || '供应商'" :record="selected" @open="open"
      @close="selected = null; newPayment = false" @saved="refreshed" />
  </template>
  <NumberOriginDrawer :origin="origin" @close="origin.close()" />
</template>

<style scoped>
.supplier-controls { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2) var(--ds-space-3); }
.supplier-controls select { max-width: 18rem; }
.supplier-tabs-row { justify-content: space-between; }
.supplier-empty { margin: 0; padding: var(--ds-space-8) 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }
.supplier-head { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-3); }
.supplier-head h2 { margin: 0; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }
.supplier-section { display: grid; gap: var(--ds-space-3); min-width: 0; border-top: 1px solid var(--ds-line); padding-top: var(--ds-space-3); font-size: var(--ds-fs-caption); }
.supplier-section a { color: var(--ds-link); }
.supplier-facts { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); max-width: 520px; margin: 0 0 var(--ds-space-3); }
.supplier-facts dt { color: var(--ds-muted); }
.supplier-facts dd { margin: 0; overflow-wrap: anywhere; }
.supplier-muted { color: var(--ds-muted); }
</style>
