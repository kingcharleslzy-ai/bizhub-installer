<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useList } from 'frappe-ui'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import { useStockNumberOrigin } from '@/erpnext/numberOrigin'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { erpnextBoot } from '@/erpnext/session'
import { siteToday as today } from '@/erpnext/documents'
import { useInventoryRoute } from '@/erpnext/inventoryRoute'
import type { ConsumablesConfig, Item, Movement, Warehouse } from '@/erpnext/consumables'
import ConsumablesBalances from './ConsumablesBalances.vue'
import ConsumablesMovementDetail from './ConsumablesMovementDetail.vue'
import ConsumablesMovements from './ConsumablesMovements.vue'
import ConsumablesRegistration from './ConsumablesRegistration.vue'

const { config } = defineProps<{ config: ConsumablesConfig }>()
const company = erpnextBoot.value?.default_company || ''
const asOf = today()
const currentMonth = asOf.slice(0, 7)
const { current, update, search, draft, searchOpen } = useInventoryRoute()
const month = computed(() => {
  const value = current('month')
  return /^\d{4}-(0[1-9]|1[0-2])$/.test(value) && value <= currentMonth ? value : currentMonth
})
const legacySections: Record<string, string> = { 'growth-workshop': '生长', 'processing-workshop': '加工', office: '办公室' }
const selected = computed(() => config.warehouses.find((row) => row.name === current('warehouse')
  || row.label === (current('warehouse') || legacySections[current('section')]))?.name || config.warehouses[0]?.name)
const view = computed(() => tabs.find((tab) => tab.key === current('view'))?.key || 'balance')
const movement = ref<Movement>()
// 结存／期末那格点开看来源（截止页面那天）。
const origin = useStockNumberOrigin()
const pendingAttempt = ref<{ contents: string; sourceKey: string }>()
const balances = ref<InstanceType<typeof ConsumablesBalances>>()
const movements = ref<InstanceType<typeof ConsumablesMovements>>()
// 整库搬迁的站逐月盘点本身就是原生盘点单，旧月结在“按月结存”里看。
const tabs = [
  { key: 'balance', label: '车间余额' },
  { key: 'monthly', label: '按月结存' },
  { key: 'movements', label: '流水' },
]

const warehouses = useList<Warehouse>({
  doctype: 'Warehouse',
  fields: ['name', 'warehouse_name'],
  filters: { company, is_group: 0, warehouse_name: ['in', config.warehouses.map((row) => row.name)] } as never,
  cacheKey: ['desktop-consumables-warehouses', company],
})
const workshopList = computed(() => config.warehouses.flatMap((workshop) => {
  const warehouse = warehouses.data?.find((row) => row.warehouse_name === workshop.name)
  return warehouse ? [{ ...warehouse, label: workshop.label }] : []
}))
const warehouse = computed(() => workshopList.value.find((row) => row.warehouse_name === selected.value))
const targets = computed(() => workshopList.value.filter((row) => row.name !== warehouse.value?.name))
const warehouseNames = computed(() => Object.fromEntries(workshopList.value.map((row) => [row.name, row.label])))


// 办事前现场核对：登记用 ERPNext 现有物料目录，包含新登记物料和已有仓库余额的物料。
const bins = useList<{ name: string; item_code: string }>({
  doctype: 'Bin',
  fields: ['name', 'item_code'],
  filters: () => ({ warehouse: ['in', workshopList.value.map((row) => row.name)] }) as never,
  limit: 5000,
  immediate: false,
  refetch: false,
  cacheKey: ['desktop-consumables-bins', company],
})
watch(workshopList, (rows) => { if (rows.length) bins.fetch() }, { immediate: true })
const binCodes = computed(() => [...new Set((bins.data || []).map((row) => row.item_code))])
const legacy = useList<Item>({
  doctype: 'Item',
  fields: ['name', 'item_name', 'stock_uom', 'disabled'],
  filters: () => ({ name: ['in', binCodes.value], is_stock_item: 1 }) as never,
  limit: 5000,
  immediate: false,
  refetch: false,
  cacheKey: ['desktop-consumables-existing-items', company],
})
watch(binCodes, (codes) => { if (codes.length) legacy.fetch() }, { immediate: true })
const registered = useList<Item>({
  doctype: 'Item',
  fields: ['name', 'item_name', 'stock_uom', 'disabled'],
  filters: { description: ['like', '%"kind": "material"%'], is_stock_item: 1 } as never,
  limit: 5000,
  cacheKey: ['desktop-consumables-registered-items', company],
})
const catalogue = computed(() => Array.from(new Map(
  [...(legacy.data || []), ...(registered.data || [])].map((item) => [item.name, item]),
).values()).sort((left, right) => left.item_name.localeCompare(right.item_name, 'zh')))
const activeItems = computed(() => catalogue.value.filter((item) => !item.disabled && item.stock_uom))
const itemNames = computed(() => Object.fromEntries(catalogue.value.map((item) => [item.name, item.item_name])))

const first = computed(() => `${month.value}-01`)
const last = computed(() => {
  if (month.value >= currentMonth) return asOf
  const year = Number(month.value.slice(0, 4))
  const m = Number(month.value.slice(5, 7))
  return new Date(Date.UTC(year, m, 0)).toISOString().slice(0, 10)
})
watch([selected, month, view], () => { movement.value = undefined })


const registration = computed(() => current('register') === '1' && Boolean(erpnextBoot.value?.bizhub_page_write))
const catalogueReads = computed(() => [registered, ...(workshopList.value.length ? [bins] : []), ...(binCodes.value.length ? [legacy] : [])])
function openRegistration() {
  void registered.reload()
  void bins.reload()
  if (binCodes.value.length) void legacy.reload()
  update({ register: '1' })
}
watch(registration, (open) => {
  if (open) movement.value = undefined
})
function refresh() {
  balances.value?.refresh()
  movements.value?.refresh()
}
</script>

<template>
  <InventoryLedgerFrame title="耗材" card-label="耗材台账"
    search-label="搜索耗材" search-placeholder="搜物料" :applied-query="search" v-model:query="draft" v-model:search-open="searchOpen"
    @apply-search="update({ q: draft.trim() })" @clear-search="update({ q: undefined })" refresh @refresh="refresh">
    <template #actions>
      <UiButton v-if="erpnextBoot?.bizhub_page_write" variant="primary" :disabled="!warehouse" @click="openRegistration">登记耗材</UiButton>
    </template>
    <template #filters>
      <UiTabs :tabs="config.warehouses.map((row) => ({ key: row.name, label: row.label }))" :model-value="selected || ''"
        @update:model-value="update({ warehouse: $event, section: undefined, register: undefined })" />
      <UiTabs :tabs="tabs" :model-value="view" @update:model-value="update({ view: $event })" />
    </template>
    <template v-if="view === 'monthly' || view === 'movements'" #filters-end>
      <input type="month" aria-label="月份" :value="month" :max="currentMonth"
        @change="update({ month: ($event.target as HTMLInputElement).value })" />
    </template>
    <ReadBlock :reads="warehouses" label="耗材仓库">
      <p v-if="!warehouse" class="inv-empty">当前账号读不到这个仓库。</p>
      <ConsumablesBalances v-else-if="view === 'balance'" :key="`${warehouse.name}:${asOf}`" ref="balances"
        :warehouse="warehouse.name" :from="asOf" :to="asOf" :search="search" @origin="origin.open($event)" />
      <ConsumablesBalances v-else-if="view === 'monthly'" :key="`${warehouse.name}:${month}:monthly`" ref="balances"
        :warehouse="warehouse.name" :from="first" :to="last" :search="search" monthly @origin="origin.open($event)" />
      <ConsumablesMovements v-else-if="view === 'movements'" :key="`${warehouse.name}:${month}`" ref="movements"
        :warehouse="warehouse.name" :from="first" :to="last" :item-names="itemNames" :search="search" @select="movement = $event" />
    </ReadBlock>
    <template #after>
      <NumberOriginDrawer :origin="origin" @close="origin.close()" />
      <UiDetailPanel :open="registration && Boolean(warehouse)" :title="`登记耗材 · ${warehouse?.label || ''}`" @close="update({ register: undefined })">
        <ReadBlock v-if="registration && warehouse" :reads="catalogueReads" label="可登记的物料">
          <p v-if="catalogueReads.some((read) => read.loading)" class="inv-empty">正在核对可登记物料…</p>
          <ConsumablesRegistration v-else :key="warehouse.name" v-model:attempt="pendingAttempt" :warehouse="warehouse.name" :targets="targets" :items="activeItems"
            :type-names="config.stockEntryTypes" @submitted="refresh" />
        </ReadBlock>
      </UiDetailPanel>
      <UiDetailPanel :open="Boolean(movement)" title="耗材流水详情" @close="movement = undefined">
        <ConsumablesMovementDetail v-if="movement" :key="movement.name" :movement="movement"
          :item-name="itemNames[movement.item_code] || '物料'" :warehouse-names="warehouseNames" />
      </UiDetailPanel>
    </template>
  </InventoryLedgerFrame>
</template>
