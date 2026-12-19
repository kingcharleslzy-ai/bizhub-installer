<script setup lang="ts">
// 客户主页“发票”段（通用骨架）：税票按开票状态分 已开票／未开票／待归属／全部，按月折叠，搜开票日期、票种、票号、收料单号或票面状态；
// 未开票段列货品的剩余未开票和未开票金额。数据直读 ERPNext 的税票台账和销售单台账。
// 货品筛选 key 为 all 表示全部，其余按票面明细或正式分配到的销售单货品名包含匹配（?invoice_q= 搜索）。
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import { useCustomerLedger, type RecordLink } from '@/erpnext/customerSales'
import type { SalesDocument } from '@/erpnext/sales'
import type { CustomerTotalsRow, useCustomerTotals } from '@/erpnext/customerDebt'
import { thisYear } from '@/erpnext/documents'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { fmtMoney, fmtNumber, sumAmount } from '@/utils/salesDisplay'

const props = defineProps<{ customer: string; year?: number; product: string; unbilled: CustomerTotalsRow[]; totals: ReturnType<typeof useCustomerTotals> }>()
const emit = defineEmits<{ open: [record: RecordLink] }>()
const route = useRoute()
const router = useRouter()
const vats = useCustomerLedger('VAT Invoice', props.customer, props.year)
const tabs = [
  { key: 'billed', label: '已开票' }, { key: 'unbilled', label: '未开票' },
  { key: 'all', label: '全部' },
]
const status = computed(() => tabs.some((tab) => tab.key === route.query.status) ? String(route.query.status) : 'billed')
function select(key: string) {
  void router.replace({ query: { ...route.query, section: 'vat', status: key === 'billed' ? undefined : key } })
}
const search = computed(() => String(route.query.invoice_q || '').trim())
const searchDraft = ref(search.value)
watch(search, (value) => { searchDraft.value = value })
function applySearch() {
  void router.replace({ query: { ...route.query, invoice_q: searchDraft.value.trim() || undefined } })
}
onMounted(() => { void vats.reload() })
defineExpose({ reload: () => { void vats.reload() } })

function itemMatches(itemName: string) {
  return props.product === 'all' || itemName.toUpperCase().includes(props.product)
}

// 票面品名去掉税目前缀（“*税目*品名” → “品名”）。
const printedName = (name: string | null | undefined) => (name || '').replace(/^\*[^*]*\*/, '').trim()
const faceLines = (vat: SalesDocument) => (vat.face_lines || []).filter((line) => itemMatches(printedName(line.printed_item_name)))
function faceWeights(vat: SalesDocument) {
  return faceLines(vat).filter((line) => line.weight_g != null && Number(line.weight_g) !== 0)
    .map((line) => `${printedName(line.printed_item_name)} ${fmtNumber(Number(line.weight_g), 2)} 克`).join('、')
}
function receipts(vat: SalesDocument) {
  return [...new Set(faceLines(vat).flatMap((line) => line.receipt_no || line.rt_line
    ? [[line.receipt_no && `收料 ${line.receipt_no}`, line.rt_line && `RT ${line.rt_line}`].filter(Boolean).join(' / ')] : []))].join('；')
}
const productVats = computed(() => {
  const query = search.value.toUpperCase()
  return (vats.data || []).filter((vat) => {
    if (query && ![vat.posting_date, vat.invoice_no, vat.invoice_type, vatStatus(vat),
      ...(vat.face_lines || []).flatMap((line) => [line.receipt_no, line.rt_line])].some((value) => value?.toUpperCase().includes(query))) return false
    return props.product === 'all' || faceLines(vat).length > 0
  })
})
const groups = computed(() => groupByMonth(productVats.value, row => row.posting_date))
const unbilled = computed(() => props.unbilled.filter((row) => itemMatches(row.item_name || row.item_code || '')))
function vatStatus(vat: SalesDocument) {
  return vat.invoice_status || '已归档'
}
</script>

<template>
  <section class="sales-customer-panel" aria-label="发票">
    <UiTabs :tabs="tabs" :model-value="status" aria-label="开票状态" @update:model-value="select" />
    <template v-if="status === 'unbilled' || status === 'all'">
      <h3>未开票</h3>
      <ReadBlock :reads="totals" label="未开票余额">
      <div v-if="unbilled.length" class="sales-customer-scroll">
        <table class="sales-customer-table">
          <thead><tr><th>货品</th><th>剩余未开票</th><th>未开票金额</th></tr></thead>
          <tbody><tr v-for="row in unbilled" :key="row.item_code || row.item_name || ''">
            <td>{{ row.item_name || row.item_code }}</td><td>{{ fmtNumber(row.remaining_qty, 1) }} {{ row.stock_uom }}</td><td>{{ fmtMoney(row.remaining_amount) }}</td>
          </tr></tbody>
        </table>
      </div>
      <p v-else>当前品种没有未开票的记录。</p>
      </ReadBlock>
    </template>
    <template v-if="status !== 'unbilled'">
      <h3 v-if="status === 'all'">已开税票</h3>
      <div class="sales-customer-toolbar">
        <BusinessSearchField v-model="searchDraft" placeholder="搜开票日期、票种、票号、收料单号或票面状态" @submit="applySearch" />
      </div>
      <ReadBlock :reads="vats" label="增值税发票">
        <p v-if="vats.hasNextPage" class="sales-customer-note">发票超过一次读取范围，筛选结果可能只包含部分记录。</p>
        <p v-if="product !== 'all'" class="sales-customer-note">只显示票面明细中含此品种的票，金额为整张票，克重只算此品种。</p>
        <MonthFoldList :groups="groups" :reference-year="year || thisYear()" :reset-key="`${status}:${product}`" :expand-all="Boolean(search)" empty-text="没有符合条件的增值税发票">
          <template #summary="{ group }">{{ group.rows.length }} 张 · {{ fmtMoney(sumAmount(group.rows.map((row) => row.grand_total))) }}</template>
          <template #month="{ group }">
            <div class="sales-customer-scroll">
              <table class="sales-customer-table">
                <colgroup><col style="width: 92px"><col><col style="width: 120px"><col><col><col style="width: 96px"></colgroup>
                <thead><tr><th>开票日期</th><th>业务</th><th>价税合计</th><th>票面克重</th><th>收料单号 / RT</th><th>票面状态</th></tr></thead>
                <tbody>
                  <tr v-for="row in group.rows" :key="row.name">
                    <td>{{ row.posting_date }}</td>
                    <td><button type="button" @click="emit('open', { doctype: 'VAT Invoice', name: row.name })">{{ row.is_return ? '开红字票' : '开票' }} · 查看详情</button></td>
                    <td>{{ fmtMoney(row.grand_total) }}</td><td>{{ faceWeights(row) || '缺货品明细' }}</td><td>{{ receipts(row) || '—' }}</td>
                    <td><UiTag :meaning="row.invoice_status === '已作废' ? 'notice' : 'done'">{{ vatStatus(row) }}</UiTag></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </template>
        </MonthFoldList>
      </ReadBlock>
    </template>
  </section>
</template>
