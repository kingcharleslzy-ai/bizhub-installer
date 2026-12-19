<script setup lang="ts">
// 客户主页“月度对账”段（通用骨架）：一月一行的五列小表——月份、发货重量、退货／拒收、已开票（重量 · 金额）、本月未开票（所有者 12-03 定）。
// 点月份行在下面展开同列对齐的分品种子行和背后单据，点单据行打开右侧单据详情。数据直读 ERPNext 扩展包报表（Customer Monthly Sales Reconciliation）。
// 跟页头年份走；还没发生任何发货、退货、开票的月份不列（将来的计划在“计划订单”看）。货品筛选 key 为 all 表示全部，其余按货品名包含匹配；
// ?returns=1 只看有拒收退货的月份。
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import LineExpandButton from '@/components/LineExpandButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { humanRemarks } from '@/erpnext/documents'
import { useMonthlySalesReconciliation, type MonthlySalesRow, type RecordLink } from '@/erpnext/customerSales'
import { fmtMoney, fmtNumber, monthTitle } from '@/utils/salesDisplay'

const props = defineProps<{ customer: string; product: string; year: number; configured: boolean }>()
const emit = defineEmits<{ open: [record: RecordLink] }>()
const report = useMonthlySalesReconciliation(props.customer)
onMounted(() => { if (props.configured) void report.reload() })

const route = useRoute()
const router = useRouter()
const onlyReturns = computed({
  get: () => route.query.returns === '1',
  set: enabled => { void router.replace({ query: { ...route.query, section: 'monthly', returns: enabled ? '1' : undefined } }) },
})
const metricLabels: Record<string, string> = {
  shipped_g: '发货', rejected_g: '已入账拒收', reported_g: '退货申报', received_g: '退货复称', invoiced_g: '开票',
}
// 单据行的克重落在对应的列下：发货、退货／拒收、已开票。计划行不列（计划在“计划订单”看）。
const metricColumn: Record<string, number> = { shipped_g: 1, rejected_g: 2, reported_g: 2, received_g: 2, invoiced_g: 3 }
const metricOrder = ['shipped_g', 'rejected_g', 'received_g', 'reported_g', 'invoiced_g']
const returnMetrics = new Set(['rejected_g', 'reported_g', 'received_g'])
const happened = ['shipped_g', 'rejected_g', 'reported_g', 'received_g', 'invoiced_g'] as const

type Totals = Record<'shipped_g' | 'rejected_g' | 'reported_g' | 'received_g' | 'invoiced_g' | 'invoice_amount' | 'unbilled_g', number>
function totalsOf(rows: MonthlySalesRow[]): Totals {
  const sum = (key: keyof Totals) => rows.reduce((total, row) => total + (Number(row[key]) || 0), 0)
  return { shipped_g: sum('shipped_g'), rejected_g: sum('rejected_g'), reported_g: sum('reported_g'), received_g: sum('received_g'),
    invoiced_g: sum('invoiced_g'), invoice_amount: sum('invoice_amount'), unbilled_g: sum('unbilled_g') }
}

const months = computed(() => {
  const byMonth = new Map<string, MonthlySalesRow[]>()
  for (const row of report.data?.result || []) {
    if (!row.month?.startsWith(`${props.year}-`)) continue
    if (props.product !== 'all' && !row.product.toUpperCase().includes(props.product)) continue
    byMonth.set(row.month, [...(byMonth.get(row.month) || []), row])
  }
  return [...byMonth.entries()].sort(([left], [right]) => right.localeCompare(left))
    .map(([month, rows]) => ({ month, rows, totals: totalsOf(rows), active: rows.filter(row => happened.some(key => Number(row[key]) || 0)),
      documents: rows.flatMap(row => (row.documents || []).map(doc => ({ ...doc, product: row.product }))) }))
    .filter(({ active }) => active.length)
    .filter(({ documents }) => !onlyReturns.value || documents.some(doc => returnMetrics.has(doc.metric)))
})
type Month = typeof months.value[number]

const open = ref(new Set<string>())
watch(() => [props.product, props.year], () => { open.value = new Set() })
function toggle(month: string) {
  const next = new Set(open.value)
  if (!next.delete(month)) next.add(month)
  open.value = next
}

const grams = (value: number) => `${fmtNumber(value, 1)} 克`
function returned(totals: Totals) {
  const main = totals.rejected_g ? grams(totals.rejected_g) : totals.received_g ? `复称 ${grams(totals.received_g)}` : ''
  const claim = totals.reported_g > totals.received_g ? `申报 ${grams(totals.reported_g)}` : ''
  return { main: main || (claim ? '' : '—'), claim }
}
function invoiced(totals: Totals) {
  return totals.invoiced_g || totals.invoice_amount ? `${grams(totals.invoiced_g)} · ${fmtMoney(totals.invoice_amount)}` : '—'
}
function documentsOf(month: Month) {
  return month.documents.filter(doc => doc.metric in metricColumn && (!onlyReturns.value || returnMetrics.has(doc.metric)))
    .sort((left, right) => metricOrder.indexOf(left.metric) - metricOrder.indexOf(right.metric) || left.product.localeCompare(right.product))
}
</script>

<template>
  <section class="sales-customer-panel" aria-label="月度对账">
    <p v-if="!configured">本站还没配置该客户的月报货品，暂时读不到月度对账。</p>
    <ReadBlock v-else :reads="report" label="月度对账">
      <div class="sales-customer-toolbar">
        <label><input v-model="onlyReturns" type="checkbox" /> 只看有拒收退货的月份</label>
      </div>
      <p v-if="report.data && !months.length" class="sales-customer-note">{{ year }} 年没有符合条件的月度对账记录</p>
      <div v-else-if="months.length" class="sales-customer-scroll">
        <table class="sales-customer-table monthly-table">
          <colgroup><col class="monthly-table__month" /><col /><col /><col /><col /></colgroup>
          <thead>
            <tr><th>月份</th><th class="num">发货重量</th><th class="num">退货／拒收</th><th class="num">已开票（重量 · 金额）</th><th class="num">本月未开票</th></tr>
          </thead>
          <tbody>
            <template v-for="month in months" :key="month.month">
              <tr class="is-clickable monthly-table__row" :class="{ 'is-open': open.has(month.month) }" tabindex="0" :aria-expanded="open.has(month.month)"
                @click="toggle(month.month)" @keydown.enter.self="toggle(month.month)">
                <td class="monthly-table__label"><LineExpandButton trailing :open="open.has(month.month)" @toggle="toggle(month.month)" />
                  <b>{{ monthTitle(month.month) }}</b></td>
                <td class="num">{{ grams(month.totals.shipped_g) }}</td>
                <td class="num">{{ returned(month.totals).main }}<small v-if="returned(month.totals).claim">{{ returned(month.totals).claim }}</small></td>
                <td class="num">{{ invoiced(month.totals) }}</td>
                <td class="num">
                  <span v-if="month.totals.unbilled_g > 0.05" class="monthly-table__due">{{ grams(month.totals.unbilled_g) }}</span>
                  <UiTag v-else-if="month.totals.unbilled_g > -0.05" meaning="done" quiet>已清</UiTag>
                  <span v-else class="monthly-table__muted">补开 {{ grams(-month.totals.unbilled_g) }}</span>
                </td>
              </tr>
              <template v-if="open.has(month.month)">
                <tr v-for="row in month.active" :key="`${month.month}:${row.product}`" class="monthly-table__product">
                  <td><UiTag :category="row.product">{{ row.product }}</UiTag></td>
                  <td class="num">{{ grams(totalsOf([row]).shipped_g) }}</td>
                  <td class="num">{{ returned(totalsOf([row])).main }}<small v-if="returned(totalsOf([row])).claim">{{ returned(totalsOf([row])).claim }}</small></td>
                  <td class="num">{{ invoiced(totalsOf([row])) }}</td>
                  <td class="num">
                    <span v-if="row.unbilled_g > 0.05" class="monthly-table__due">{{ grams(row.unbilled_g) }}</span>
                    <span v-else-if="row.unbilled_g > -0.05" class="monthly-table__muted">0 克</span>
                    <span v-else class="monthly-table__muted">补开 {{ grams(-row.unbilled_g) }}</span>
                  </td>
                </tr>
                <tr v-for="(doc, index) in documentsOf(month)" :key="`${month.month}:doc:${index}`" class="is-clickable monthly-table__doc" tabindex="0"
                  @click="emit('open', doc)" @keydown.enter.self="emit('open', doc)">
                  <td>{{ doc.product }} {{ doc.doctype === 'ToDo' ? '退货审核' : metricLabels[doc.metric] }}
                    <small v-if="doc.doctype !== 'ToDo' && humanRemarks(doc.note)">{{ humanRemarks(doc.note) }}</small></td>
                  <td v-for="column in [1, 2, 3]" :key="column" class="num">{{ metricColumn[doc.metric] === column ? grams(doc.weight_g) : '' }}</td>
                  <td class="num monthly-table__open">查看 ›</td>
                </tr>
              </template>
            </template>
          </tbody>
        </table>
      </div>
      <p v-if="report.data?.message" class="sales-customer-note">{{ report.data.message }}</p>
    </ReadBlock>
  </section>
</template>

<style scoped>
.monthly-table { table-layout: fixed; }
.monthly-table__month { width: 200px; }
.monthly-table :is(th, td) { vertical-align: middle; }
.monthly-table__label { white-space: nowrap; }
.monthly-table .num small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.monthly-table__due { color: var(--ds-warn); font-weight: var(--ds-weight-medium); }
.monthly-table__muted { color: var(--ds-muted); }
.monthly-table__product td { color: var(--ds-secondary); background: var(--ds-card-soft); }
.monthly-table__product td:first-child { padding-left: var(--ds-space-4); }
.monthly-table__doc td { padding-block: var(--ds-space-1); color: var(--ds-secondary); }
.monthly-table__doc td:first-child { padding-left: var(--ds-space-4); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.monthly-table__doc small { display: inline; margin-left: var(--ds-space-2); color: var(--ds-muted); }
.monthly-table__open { color: var(--ds-muted); }
.monthly-table__doc:hover .monthly-table__open { color: var(--ds-text); }
</style>
