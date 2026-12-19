<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import DataView from '../components/DataView.vue'
import UiButton from '../components/ui/UiButton.vue'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiFilterBar, { type AppliedFilter } from '../components/ui/UiFilterBar.vue'
import UiSearchToggle from '../components/ui/UiSearchToggle.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import UiTag from '../components/ui/UiTag.vue'
import ReadBlock from '../erpnext/ReadBlock.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import { fileHref, useDocumentFiles } from '@/erpnext/documents'
import { useScopedRead } from '../erpnext/documents'
import { includesSearch, isPendingOrderLine, itemLabel, isPlanOrder, orderLineTag, salesOrderLines, useOrders, type SalesOrder, type SalesOrderLine } from '../erpnext/sales'
import { fmtMoney, fmtNumber } from '@/utils/salesDisplay'
import { PLAN_ORDER_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import '../erpnext/sales-ledger.css'

const route = useRoute()
const router = useRouter()
const orders = useScopedRead(() => '', useOrders)
const originals = useScopedRead(() => '', () => useDocumentFiles('Sales Order', undefined, 'sales'))
const sourceFiles = computed(() => {
  const map = new Map<string, NonNullable<NonNullable<typeof originals.value>['data']>>()
  for (const file of originals.value?.data || []) {
    if (!file.attached_to_name || !fileHref(file)) continue
    const attached = map.get(file.attached_to_name) || []
    attached.push(file)
    map.set(file.attached_to_name, attached)
  }
  return map
})
const segments = [
  { key: 'due', label: '到期未发' }, { key: 'scheduled', label: '未到交期' },
  { key: 'fulfilled', label: '已发' }, { key: 'closed', label: '已关闭' }, { key: 'cancelled', label: '已取消' }, { key: 'all', label: '全部' },
]
// 老地址 ?status=all&state=closed|cancelled 照样认成“已关闭”“已取消”。
const segment = computed(() => route.query.status === 'all' && (route.query.state === 'closed' || route.query.state === 'cancelled') ? String(route.query.state)
  : segments.some((tab) => tab.key === route.query.status) ? String(route.query.status) : 'due')
const query = ref(String(route.query.q || ''))
watch(() => route.query.q, (value) => { query.value = String(value || '') })
const active = ref<SalesOrderLine | null>(null)
const showFullOrder = ref(false)
function openLine(line: SalesOrderLine) {
  showFullOrder.value = false
  active.value = line
}
function closeDetail() {
  active.value = null
  showFullOrder.value = false
}
watch(() => route.query, closeDetail)
const sourceOptions = [{ key: '', label: '全部来源' }, { key: 'attached', label: '有原件' }, { key: 'unmarked', label: '已读附件中未找到' }]
// 下单渠道：通用的下单群，加企业配置的其他渠道；按订单上的“下单来源”栏认（一张单可有两个来源）。
const channelOptions = [
  { key: '', label: '全部渠道' }, { key: 'wechat_order_group', label: '下单群' },
  ...PLAN_ORDER_CONFIG.extraSources.map(({ key, label }) => ({ key, label })),
]
const channelsOf = (order: SalesOrder) => new Set((order.bizhub_order_sources || '').split('\n').map((line) => (line.split(':')[0] || '').trim()).filter(Boolean))
const channelLabel = (order: SalesOrder) => channelOptions.filter((option) => option.key && channelsOf(order).has(option.key)).map((option) => option.label).join('、')
const filteredOrders = computed(() => (orders.value?.data || []).filter((row) => {
  const source = route.query.source
  if (!isPlanOrder(row)) return false
  const channel = String(route.query.channel || '')
  if (channel && !channelsOf(row).has(channel)) return false
  return (source !== 'attached' || sourceFiles.value.has(row.name)) && (source !== 'unmarked' || !sourceFiles.value.has(row.name))
}))
const allLines = computed(() => salesOrderLines(filteredOrders.value))
const segmentTabs = computed(() => segments.map((tab) => ({
  ...tab,
  count: orders.value?.hasNextPage
    ? null
    : (tab.key === 'all' ? allLines.value : allLines.value.filter((line) => line.status === tab.key)).length,
})))
const lineFulfillment = (line: SalesOrderLine) => (
  !line.item.item_name && !line.item.description && !line.planned && !line.shipped
    ? ''
    : `${fmtNumber(line.shipped, 3, 'NaN')} / ${fmtNumber(line.planned, 3, 'NaN')} ${line.item.uom || ''}`.trim()
)
const batchMetaOf = (item: SalesOrderLine['item']) => [
  item.bizhub_customer_order_line ? `客户订单行 ${item.bizhub_customer_order_line}` : '',
  item.bizhub_customer_delivery_batch ? `交货批次 ${item.bizhub_customer_delivery_batch}` : '',
].filter(Boolean).join(' · ')
const tableRows = computed(() => (segment.value === 'all' ? allLines.value : allLines.value.filter((line) => line.status === segment.value))
  .filter((line) => includesSearch([
    line.order.customer_name, line.order.po_no, line.item.item_name, line.item.description,
    line.item.bizhub_customer_order_line, line.item.bizhub_customer_delivery_batch,
  ], String(route.query.q || '')))
  .sort((a, b) => (segment.value === 'due' || segment.value === 'scheduled'
    ? (a.due || '9999-99-99').localeCompare(b.due || '9999-99-99') || a.order.name.localeCompare(b.order.name) || a.index - b.index
    : b.order.transaction_date.localeCompare(a.order.transaction_date) || (b.due || '').localeCompare(a.due || '') || a.index - b.index))
  .map((line) => ({
    line,
    order: line.order,
    key: line.key,
    order_no: line.order.po_no || '',
    business_date: line.order.transaction_date,
    requested_delivery_date: line.due,
    customer_name: line.order.customer_name,
    product_name: itemLabel(line.item) || '—',
    fulfillment_text: lineFulfillment(line),
    source_label: sourceFiles.value.has(line.order.name) ? '有下单原件' : '点开查原件',
    status: line.status === 'due' ? (line.shipped > 0 ? 'partial' : 'pending') : line.undated ? 'undated' : line.status,
    lineStatus: line.status,
    undated: line.undated,
  })))
const contractLines = computed(() => (active.value ? salesOrderLines([active.value.order]) : []))
const activeBatchMeta = computed(() => (active.value ? batchMetaOf(active.value.item) : ''))
const activePending = computed(() => Boolean(active.value && isPendingOrderLine(active.value)))
const contractHasRate = computed(() => contractLines.value.some((line) => line.item.rate != null))
const contractHasAmount = computed(() => contractLines.value.some((line) => line.item.amount != null))
function filter(key: string, value: string) {
  void router.replace({ query: { ...route.query, ...(key === 'status' ? { state: undefined } : {}), [key]: value || undefined } })
}
// 收进“筛选 (N)”的来源附件，选了就在筛选栏下面列成可删小标签。
const appliedFilters = computed<AppliedFilter[]>(() => {
  const source = sourceOptions.find((option) => option.key && option.key === route.query.source)
  return source ? [{ key: 'source', label: `来源：${source.label}` }] : []
})
function clearFilters() {
  query.value = ''
  void router.replace({ query: { ...route.query, q: undefined, channel: undefined, source: undefined } })
}
</script>

<template>
  <div class="desktop-sales-page">
    <UiPageHeader title="待发货" />
    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边发货状态和收起的搜索；中间下单渠道下拉；来源附件收进“筛选 (N)”。
         渠道原是第二组分段，展开总管后整行折成两行（12-14 实拍），按规矩改成中间的下拉。 -->
    <UiFilterBar label="待发货筛选" :applied="appliedFilters" :more-count="appliedFilters.length"
      :clearable="['q', 'channel', 'source'].some((key) => route.query[key])" refresh :refreshing="Boolean(orders?.loading)"
      @remove="filter($event, '')" @clear="clearFilters" @refresh="orders?.reload(); originals?.reload()">
      <template #lead>
        <UiTabs :tabs="segmentTabs" :model-value="segment" aria-label="发货状态" @update:model-value="filter('status', $event)" />
        <UiSearchToggle v-model="query" label="搜索待发货" placeholder="搜客户、产品、规格或客户订单号" :applied="String(route.query.q || '')"
          @submit="filter('q', query.trim())" @clear="query = ''; filter('q', '')" />
      </template>
      <select :value="String(route.query.channel || '')" aria-label="下单渠道" @change="filter('channel', ($event.target as HTMLSelectElement).value)">
        <option v-for="option in channelOptions" :key="option.key" :value="option.key">{{ option.label }}</option>
      </select>
      <template #more>
        <ReadBlock :reads="originals || {}" label="来源附件">
          <label>来源附件
            <select :value="String(route.query.source || '')" @change="filter('source', ($event.target as HTMLSelectElement).value)">
              <option v-for="option in sourceOptions" :key="option.key" :value="option.key">{{ option.label }}</option>
            </select>
          </label>
          <UiButton v-if="originals?.hasNextPage" variant="link" @click="originals.next()">读取更多附件</UiButton>
        </ReadBlock>
      </template>
    </UiFilterBar>
    <ReadBlock :reads="orders || {}" label="待发货">
      <section v-if="orders?.data" class="desktop-sales-card">
        <DataView dataset-id="sales.plans.orders" :transform="route.query.t" :rows="tableRows" :row-key="row => String(row.key)" :selected-key="active?.key || null" :row-clickable="() => true" compact
          @row-activate="openLine($event.line as SalesOrderLine)" @clear-transform="filter('t', '')">
          <template #cell-requested_delivery_date="{ row }">
            <UiTag v-if="row.lineStatus === 'due'" meaning="notice">{{ row.requested_delivery_date || '未定' }}</UiTag>
            <template v-else>{{ row.requested_delivery_date || '未定' }}</template>
          </template>
          <template #cell-fulfillment_text="{ row }">
            <UiTag v-if="row.lineStatus === 'closed' || row.lineStatus === 'cancelled' || row.undated" meaning="info">{{ row.lineStatus === 'closed' ? '已关闭' : row.lineStatus === 'cancelled' ? '已取消' : '交期未定' }}</UiTag>
            {{ row.fulfillment_text }}
          </template>
          <template #cell-source_label="{ row }">
            <span v-if="channelLabel(row.order)" class="desktop-sales-note">{{ channelLabel(row.order) }} · </span>
            <UiButton v-if="sourceFiles.has(row.order.name)" variant="link" @click.stop="openLine(row.line)" @keydown.stop>原消息</UiButton>
            <span v-else class="desktop-sales-note">点开查原件</span>
          </template>
        </DataView>
        <UiButton v-if="orders.hasNextPage" :disabled="orders.loading" @click="orders.next()">读取更多订单</UiButton>
      </section>
    </ReadBlock>
    <UiDetailPanel :open="Boolean(active)" :title="active?.order.customer_name || '销售订单'" :subtitle="showFullOrder ? '原合同全部批次' : '交货批次'" @close="closeDetail">
      <div v-if="active" class="desktop-sales-detail">
        <dl>
          <dt>下单日</dt><dd>{{ active.order.transaction_date }}</dd>
          <dt>{{ showFullOrder ? '整单交期' : '本批交期' }}</dt><dd>{{ (showFullOrder ? active.order.delivery_date : active.due) || '未定' }}</dd>
          <template v-if="!showFullOrder && activeBatchMeta"><dt>批次行号</dt><dd>{{ activeBatchMeta }}</dd></template>
          <template v-if="!showFullOrder && activePending"><dt>待发剩余</dt><dd>{{ fmtNumber(active.remaining, 3, 'NaN') }} {{ active.item.uom }}</dd></template>
          <dt v-if="active.order.po_no">客户订单号</dt><dd v-if="active.order.po_no">{{ active.order.po_no }}</dd>
        </dl>
        <table v-if="!showFullOrder">
          <thead>
            <tr>
              <th>货品</th>
              <th>交期</th>
              <th>已发 / 订货</th>
              <th v-if="activePending">待发剩余</th>
              <th v-if="active.item.rate != null">单价</th>
              <th v-if="active.item.amount != null">金额</th>
            </tr>
          </thead>
          <tbody>
            <tr>
              <td>{{ itemLabel(active.item) || '—' }}<small v-if="activeBatchMeta">{{ activeBatchMeta }}</small></td>
              <td>{{ active.due || '未定' }}</td>
              <td>{{ lineFulfillment(active) || '—' }}</td>
              <td v-if="activePending">{{ fmtNumber(active.remaining, 3, 'NaN') }} {{ active.item.uom }}</td>
              <td v-if="active.item.rate != null">{{ fmtMoney(active.item.rate) }}</td>
              <td v-if="active.item.amount != null">{{ fmtMoney(active.item.amount) }}</td>
            </tr>
          </tbody>
        </table>
        <table v-else>
          <thead>
            <tr>
              <th>货品</th>
              <th>交期</th>
              <th>已发 / 订货</th>
              <th>状态</th>
              <th v-if="contractHasRate">单价</th>
              <th v-if="contractHasAmount">金额</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="line in contractLines" :key="line.key" :class="{ 'is-selected': line.key === active.key }">
              <td>{{ itemLabel(line.item) || '—' }}<small v-if="batchMetaOf(line.item)">{{ batchMetaOf(line.item) }}</small></td>
              <td>{{ line.due || '未定' }}</td>
              <td>{{ lineFulfillment(line) || '—' }}</td>
              <td><UiTag :meaning="orderLineTag(line).meaning" quiet>{{ orderLineTag(line).label }}</UiTag></td>
              <td v-if="contractHasRate">{{ fmtMoney(line.item.rate) }}</td>
              <td v-if="contractHasAmount">{{ fmtMoney(line.item.amount) }}</td>
            </tr>
          </tbody>
        </table>
        <div v-if="(active.order.items?.length || 0) > 1">
          <UiButton variant="link" @click="showFullOrder = !showFullOrder">{{ showFullOrder ? '返回当前交货批次' : `查看整张原合同（共 ${active.order.items.length} 批）` }}</UiButton>
        </div>
        <ErpnextOriginals view="sales" :key="active.order.name" doctype="Sales Order" :name="active.order.name" label="下单原消息" />
        <NativeDocEditPanel doctype="Sales Order" :name="active.order.name" label="更正、关闭或作废订单" @saved="closeDetail(); orders?.reload()" />
      </div>
    </UiDetailPanel>
  </div>
</template>

<style scoped>
.desktop-sales-detail tr.is-selected td { background: var(--ds-selected); }
</style>
