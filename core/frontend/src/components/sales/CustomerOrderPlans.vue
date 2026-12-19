<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import DataView from '@/components/DataView.vue'
import type { PresentSpec } from '@/dataView'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import type { useOpenSalesOrders, RecordLink } from '@/erpnext/customerSales'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { itemLabel, orderLineTag, salesOrderLines } from '@/erpnext/sales'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'

const props = defineProps<{ orders: ReturnType<typeof useOpenSalesOrders>; product: string; q: string; year: number }>()
const emit = defineEmits<{ open: [record: RecordLink] }>()
const router = useRouter()
const route = useRoute()
const quantities = ['planned', 'shipped', 'remaining'] as const
const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'order', label: '客户订单号／行次' }, { field: 'item', label: '货品规格' }, { field: 'due', label: '交期', width: '92px' },
  { field: 'planned', label: '计划量', width: '96px' }, { field: 'shipped', label: '已发量', width: '96px' }, { field: 'remaining', label: '待履约剩余', width: '104px' },
  { field: 'status', label: '状态', width: '84px' },
] }
const gramUnits = new Set(['Gram', 'g', '克'])
const planRows = computed(() => salesOrderLines(props.orders.data || [], ['due', 'scheduled']).flatMap((line) => {
  const { order, item } = line
  if (!(props.product === 'all' || (item.item_name || item.item_code).toUpperCase().includes(props.product))) return []
  const gramsPerUnit = gramUnits.has(item.uom) ? 1 : gramUnits.has(item.stock_uom || '') ? Number(item.conversion_factor || 0) : 0
  return [{ ...line, id: line.key, orderName: order.name, monthDate: line.due || order.transaction_date || '', gramsPerUnit }]
}))
type PlanRow = typeof planRows.value[number]
function weight(rows: PlanRow[], field: 'planned' | 'shipped' | 'remaining') {
  const grams = rows.filter((row) => row.gramsPerUnit).reduce((sum, row) => sum + row[field] * row.gramsPerUnit, 0)
  if (rows.length && !rows.some((row) => row.gramsPerUnit)) return '—'
  return `${fmtNumber(grams, 1)} 克${rows.some((row) => !row.gramsPerUnit) ? '（另有非克重行）' : ''}`
}
const planSearch = ref(props.q)
watch(() => props.q, (value) => { planSearch.value = value })
function applySearch() {
  void router.replace({ query: { ...route.query, q: planSearch.value.trim() || undefined } })
}
const planGroups = computed(() => {
  const q = props.q.trim().toUpperCase()
  const rows = planRows.value.filter(({ order, item, due }) => !q || [
    due, order.po_no, item.item_name, item.bizhub_customer_delivery_batch, item.bizhub_customer_order_line,
  ].some((value) => value?.toUpperCase().includes(q)))
  return groupByMonth(rows, (row) => row.monthDate).sort((a, b) => a.key.localeCompare(b.key))
})
</script>

<template>
  <section class="sales-customer-panel" aria-label="订单履约">
    <div class="sales-customer-toolbar">
      <h3 v-if="orders.data && !orders.error">{{ orders.hasNextPage ? '已读取的' : '' }}待履约 {{ weight(planGroups.flatMap(group => group.rows), 'remaining') }} · {{ planGroups.reduce((sum, group) => sum + group.rows.length, 0) }} 行</h3>
      <BusinessSearchField v-model="planSearch" placeholder="搜货品、交期、客户订单号或批号" @submit="applySearch" />
    </div>
    <ReadBlock :reads="orders" label="待履约订单">
      <UiButton v-if="orders.hasNextPage" @click="orders.next()">读取更多待履约订单</UiButton>
      <MonthFoldList :groups="planGroups" :reference-year="year" :reset-key="product"
        :expand-all="Boolean(props.q)" empty-text="当前品种没有待履约的订单">
        <template #summary="{ group }">
          {{ group.rows.length }} 行 · 计划 {{ weight(group.rows, 'planned') }} · 已发 {{ weight(group.rows, 'shipped') }}
          · 待履约剩余 {{ weight(group.rows, 'remaining') }}
        </template>
        <template #month="{ group }">
          <DataView :spec="spec" :rows="group.rows" :row-key="row => String(row.id)" compact
            :row-clickable="() => true" @row-activate="emit('open', { doctype: 'Sales Order', name: String($event.orderName), itemName: ($event.item as { name?: string })?.name || undefined, itemIndex: Number($event.index) })">
            <template #cell-order="{ row }">{{ row.order.po_no || '—' }}<small class="order-line">{{ [row.item.bizhub_customer_order_line, row.item.bizhub_customer_delivery_batch].filter(Boolean).join(' · ') }}</small></template>
            <template #cell-item="{ row }">{{ itemLabel(row.item) || row.item.item_name }}</template>
            <template v-for="key in quantities" :key="key" #[`cell-${key}`]="{ row }">{{ fmtNumber(row[key], 1) }} {{ gramUnits.has(row.item.uom) ? '克' : sayUom(row.item.uom) }}</template>
            <template #cell-status="{ row }"><UiTag :meaning="orderLineTag(row).meaning" quiet>{{ row.status === 'due' ? '到期未发' : row.undated ? '交期未定' : '待履约' }}</UiTag></template>
          </DataView>
        </template>
      </MonthFoldList>
    </ReadBlock>
  </section>
</template>

<style scoped>
.order-line { display: block; color: var(--ds-muted); }
</style>
