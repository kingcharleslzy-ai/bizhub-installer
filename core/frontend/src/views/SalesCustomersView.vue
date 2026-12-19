<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import DataView from '../components/DataView.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiStatRow from '../components/ui/UiStatRow.vue'
import UiTag from '../components/ui/UiTag.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import type { PresentSpec } from '../dataView'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { useScopedRead } from '../erpnext/documents'
import { customerTarget, includesSearch, useCustomers, usePastYearSettlements, type CustomerRow } from '../erpnext/sales'
import { siteToday as today } from '@/erpnext/documents'
import { formatDecimalMoney as money, sumAmount } from '@/utils/salesDisplay'
import '../erpnext/sales-ledger.css'

const origin = useFinancialNumberOrigin()
const route = useRoute()
const router = useRouter()
const year = computed(() => Number(today().slice(0, 4)))
const search = ref(String(route.query.q || ''))
watch(() => route.query.q, (value) => { search.value = String(value || '') })
const tabs = [{ key: 'owed', label: '按欠款' }, { key: 'recent', label: '按最近交易' }, { key: 'sold', label: '按销售额' }]
const sort = computed(() => tabs.find((tab) => tab.key === route.query.sort)?.key || 'owed')
const directory = useScopedRead(today, () => useCustomers('list', true))
const settled = useScopedRead(() => String(year.value), () => usePastYearSettlements(year.value))
const showArchived = ref(false)
const showDebt = ref(false)
const records = computed(() => directory.value?.records)
const hiddenCount = computed(() => records.value?.filter(row => !row.active).length)
const matching = computed(() => (records.value || []).filter(row => includesSearch([row.customer.name, row.customer_name], String(route.query.q || ''))))
const rows = computed(() => matching.value.filter(row => row.active || showArchived.value || route.query.q)
  .sort((a, b) => sort.value === 'recent' ? b.recent.localeCompare(a.recent) : sort.value === 'sold' ? b.sold - a.sold : b.owed - a.owed))
const active = computed(() => matching.value.filter(row => row.active))
const pastYear = computed(() => settled.value?.byCustomer.value)
const totals = computed(() => ({
  sold: sumAmount(active.value.map(row => row.sold)), paid: sumAmount(active.value.map(row => row.paid)),
  owed: sumAmount(active.value.map(row => row.owed)), past: sumAmount(active.value.map(row => pastYear.value?.get(row.customer.name))),
}))
// 筛选栏最右的刷新小图标：客户名册和往年结清原地再读一次（不整页重载）。
function refresh() {
  void directory.value?.reload()
  void settled.value?.report.reload()
}
function openPeriod(payment: boolean) {
  if (!directory.value) return
  const parties = ['in', active.value.map(row => row.customer.name)]
  void origin.open({ kind: 'sum', doctype: payment ? 'Payment Entry' : 'Sales Invoice',
    expected: payment ? totals.value.paid : totals.value.sold,
    // 口径不写在数字下面（所有者 12-09：数字下面只放数），点开后写在来源卡标题里。
    label: year.value + (payment ? ' 年回款' + (pastYear.value && totals.value.past ? ` · 其中冲往年账 ${money(totals.value.past)}` : '') : ' 年销售'),
    filters: payment ? { ...directory.value.paymentFilters, party: parties } : { ...directory.value.saleFilters, customer: parties } })
}
const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'customer_name', label: '客户' }, { field: 'sold', label: '本年销售额', format: 'decimal2' },
  { field: 'paid', label: '本年已回款', format: 'decimal2' }, { field: 'owed', label: '欠款', format: 'decimal2' },
  { field: 'unbilled', label: '剩余未开票金额', format: 'decimal2' }, { field: 'recent', label: '最近一笔' },
] }
function filter(key: string, value: string) {
  void router.replace({ query: { ...route.query, [key]: value || undefined } })
}
</script>

<template>
  <div class="desktop-sales-page">
    <UiPageHeader title="客户">
      <template #actions>
        <NativeDocEditPanel doctype="Customer" label="新建客户" @saved="name => { directory?.reload(); router.push(customerTarget({ name, customer_name: name })) }" />
      </template>
    </UiPageHeader>
    <UiStatRow label="客户汇总" class="desktop-sales-strip">
      <div class="ui-stat"><span>{{ year }} 年销售</span><b><UiNumberOrigin :value="records ? money(totals.sold) : null" label="本年销售" @open="openPeriod(false)" /></b></div>
      <div class="ui-stat"><span>已回款</span><b><UiNumberOrigin :value="records ? money(totals.paid) : null" label="已回款" @open="openPeriod(true)" /></b></div>
      <div class="ui-stat"><span>欠款</span><b><UiNumberOrigin :value="records ? money(totals.owed) : null" label="欠款" @open="showDebt = true" /></b></div>
    </UiStatRow>
    <UiFilterBar label="客户筛选" refresh @refresh="refresh">
      <template #lead>
        <UiTabs :tabs="tabs" :model-value="sort" aria-label="排序" @update:model-value="filter('sort', $event)" />
        <BusinessSearchField v-model="search" placeholder="搜索客户" @submit="filter('q', search.trim())" />
      </template>
      <template #end>
        <label class="desktop-sales-check"><input v-model="showArchived" type="checkbox" /> 显示无交易与已归档<span v-if="hiddenCount != null">（{{ hiddenCount }}）</span></label>
      </template>
    </UiFilterBar>
    <ReadBlock :reads="directory || {}" label="客户及往来" />
    <ReadBlock :reads="[settled?.report || {}]" label="冲往年账" />
    <section v-if="records" class="desktop-sales-card">
      <DataView :spec="spec" :rows="rows" :row-key="row => (row.customer as CustomerRow).name" :row-clickable="() => true" compact
        @row-activate="router.push(customerTarget($event.customer as CustomerRow))">
        <template #cell-customer_name="{ row }">
          <RouterLink :to="customerTarget(row.customer)" @click.stop @keydown.stop>{{ row.customer_name }}</RouterLink>
          <UiTag v-if="!row.active" quiet>{{ row.customer.disabled ? '已归档' : '近两年无交易' }}</UiTag>
        </template>
        <template #cell-paid="{ row }">
          {{ row.paid == null ? '—' : money(row.paid) }}
          <small v-if="pastYear?.get(row.customer.name)" class="desktop-sales-note">其中冲往年账 {{ money(pastYear?.get(row.customer.name) || 0) }}</small>
        </template>
        <template #cell-owed="{ row }"><component :is="row.owed < 0 ? UiTag : 'span'" :meaning="row.owed < 0 ? 'info' : undefined">
          <UiNumberOrigin :value="row.owed == null ? null : row.owed < 0 ? '预收 ' + money(-row.owed) : money(row.owed)" :label="row.customer_name + '应收余额'"
            @open="origin.open({ kind: 'balance', label: row.customer_name + ' · 应收余额', partyType: 'Customer', party: row.customer.name, partyName: row.customer_name, expected: row.owed })" />
        </component></template>
        <template #cell-unbilled="{ row }">{{ row.unbilled === undefined ? '—' : row.unbilled === null ? '金额待定' : money(row.unbilled) }}</template>
      </DataView>
    </section>
    <UiDetailPanel :open="showDebt && !origin.isOpen" title="欠款构成" subtitle="含往年没收回的" @close="showDebt = false">
      <p>合计 {{ money(totals.owed) }} 元</p>
      <div v-for="row in active.filter(row => row.owed)" :key="row.customer.name" class="customer-balance">
        <span>{{ row.customer_name }}</span>
        <UiNumberOrigin :value="money(row.owed)" :label="row.customer_name + '应收余额'"
          @open="origin.open({ kind: 'balance', label: row.customer_name + ' · 应收余额', partyType: 'Customer',
            party: row.customer.name, partyName: row.customer_name, expected: row.owed })" />
      </div>
    </UiDetailPanel>
    <NumberOriginDrawer :origin="origin" @close="origin.close()" />
  </div>
</template>

<style scoped>
.customer-balance { display: flex; justify-content: space-between; gap: var(--ds-space-4); padding-block: var(--ds-space-2); border-bottom: 1px solid var(--ds-line); }
</style>
