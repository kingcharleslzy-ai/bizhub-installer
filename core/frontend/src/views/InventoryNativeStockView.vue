<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
// 通用库存页（视图目录 inventory.stock）：没有企业库存页的商贸站，库存首页看 ERPNext 自带库存余额和库存流水，
// 按仓库、货品、日期筛。数和手机“经营 → 库存”、总管同一份（erpnext/nativeStock.ts）；
// 未开账、没权限、没读到分别说，不当成 0（审计 P1-9）。企业有自己库存页的回到企业库存首页。
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useList } from 'frappe-ui'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import DirectIntakePanel from '@/components/intake/DirectIntakePanel.vue'
import { useInventoryRoute } from '@/erpnext/inventoryRoute'
import { inventoryPages } from '@/erpnext/inventoryProfile'
import { siteToday } from '@/erpnext/documents'
import { openErpDocument } from '@/erpnext/documentCard'
import { canDirectIntake } from '@/erpnext/directIntake'
import { nativeStockStateText, useNativeStock } from '@/erpnext/nativeStock'
import { authEpoch } from '@/stores/auth'
import { erpnextBoot } from '@/erpnext/session'
import { formatDecimalMoney as money, fmtNumber, sayUom } from '@/utils/salesDisplay'

const route = useRoute()
const router = useRouter()
onMounted(() => { if (inventoryPages.value.length) void router.replace('/inventory') })

const { update } = useInventoryRoute()
const today = siteToday()
const DATE = /^\d{4}-\d{2}-\d{2}$/
const text = (value: unknown) => String((Array.isArray(value) ? value[0] : value) ?? '').trim()
const tab = computed(() => (text(route.query.tab) === 'ledger' ? 'ledger' : 'balance'))
const to = computed(() => (DATE.test(text(route.query.to)) ? text(route.query.to) : today))
const from = computed(() => (DATE.test(text(route.query.from)) ? text(route.query.from) : `${to.value.slice(0, 4)}-01-01`))
const warehouse = computed(() => text(route.query.warehouse))
const item = computed(() => text(route.query.item))
const filters = computed(() => ({ from: from.value, to: to.value, warehouse: warehouse.value, item: item.value }))
const stock = useNativeStock(tab, filters, () => Boolean(erpnextBoot.value?.default_company))
const stateText = computed(() => nativeStockStateText(stock.state.value, tab.value))

const company = computed(() => erpnextBoot.value?.default_company || '')
const warehouses = useList<{ name: string; warehouse_name: string }>({
  doctype: 'Warehouse', fields: ['name', 'warehouse_name'], filters: () => ({ company: company.value, is_group: 0, disabled: 0 }),
  orderBy: 'warehouse_name asc', limit: 200,
  cacheKey: ['native-stock-warehouses', location.host, erpnextBoot.value?.user, authEpoch.value, company.value],
})
const items = useList<{ name: string; item_name: string }>({
  doctype: 'Item', fields: ['name', 'item_name'], filters: { is_stock_item: 1, disabled: 0 }, orderBy: 'item_name asc', limit: 500,
  cacheKey: ['native-stock-items', location.host, erpnextBoot.value?.user, authEpoch.value],
})
const itemDraft = ref(item.value)
function applyItem() { update({ item: itemDraft.value.trim() || undefined }) }

const stats = computed(() => {
  const totals = stock.totals.value
  if (tab.value !== 'balance' || !totals || stock.state.value !== 'ok') return []
  return [{ label: '结存金额', value: money(totals.value), note: `${stock.balanceRows.value.length} 行` }]
})
const balanceRows = computed(() => stock.balanceRows.value.filter((row) => Number(row.bal_qty) !== 0 || Number(row.bal_val) !== 0))
const ledgerRows = computed(() => [...stock.ledgerRows.value].reverse())
const warehouseLabel = (name?: string) => String(name || '').replace(/ - [^-]+$/, '')
const intakeOpen = ref(false)
</script>

<template>
  <InventoryLedgerFrame title="库存" card-label="库存" :stats="stats" refresh :refreshing="stock.refreshing.value" @refresh="stock.refresh()">
    <template #filters>
      <UiTabs :tabs="[{ key: 'balance', label: '结存' }, { key: 'ledger', label: '流水' }]" :model-value="tab" aria-label="结存或流水"
        @update:model-value="update({ tab: $event === 'ledger' ? 'ledger' : undefined })" />
    </template>
    <template #filters-main>
      <select :value="warehouse" aria-label="仓库" @change="update({ warehouse: ($event.target as HTMLSelectElement).value || undefined })">
        <option value="">全部仓库</option>
        <option v-for="row in warehouses.data || []" :key="row.name" :value="row.name">{{ row.warehouse_name }}</option>
      </select>
      <input v-model="itemDraft" class="native-stock__item" list="native-stock-items" aria-label="货品" placeholder="全部货品"
        @change="applyItem" @keydown.enter="applyItem" />
      <datalist id="native-stock-items">
        <option v-for="row in items.data || []" :key="row.name" :value="row.name">{{ row.item_name }}</option>
      </datalist>
    </template>
    <template #filters-end>
      <label class="native-stock__date">从 <UiDateField :model-value="from" :max="to" @change="update({ from: ($event.target as HTMLInputElement).value || undefined })" compact /></label>
      <label class="native-stock__date">到 <UiDateField :model-value="to" :min="from" :max="today" @change="update({ to: ($event.target as HTMLInputElement).value || undefined })" compact /></label>
    </template>

    <div v-if="stock.state.value === 'loading'" class="native-stock__loading" aria-busy="true" aria-label="正在读库存"><i></i><i></i><i></i></div>
    <div v-else-if="stock.state.value !== 'ok'" class="native-stock__state" :class="`is-${stock.state.value}`" role="status">
      <p>{{ stateText }}</p>
      <UiButton v-if="stock.state.value === 'failed'" @click="stock.refresh()">再读一次</UiButton>
      <UiButton v-if="stock.state.value === 'unopened' && canDirectIntake" variant="primary" @click="intakeOpen = true">投一张送货单</UiButton>
    </div>
    <div v-else-if="tab === 'balance'" class="inventory-table-scroll">
      <table class="inventory-table" aria-label="库存结存">
        <thead><tr><th>货品</th><th>仓库</th><th class="inv-num">结存</th><th class="inv-num">金额</th></tr></thead>
        <tbody>
          <tr v-for="row in balanceRows" :key="`${row.item_code}|${row.warehouse}`">
            <td><button type="button" class="native-stock__link" @click="openErpDocument('Item', row.item_code)">{{ row.item_name || row.item_code }}</button></td>
            <td>{{ warehouseLabel(row.warehouse) }}</td>
            <td class="inv-num">{{ fmtNumber(Number(row.bal_qty), 6) }} {{ sayUom(row.stock_uom) }}</td>
            <td class="inv-num">{{ money(Number(row.bal_val)) }}</td>
          </tr>
        </tbody>
      </table>
    </div>
    <div v-else class="inventory-table-scroll">
      <table class="inventory-table" aria-label="库存流水">
        <thead><tr><th>日期</th><th>货品</th><th>仓库</th><th class="inv-num">进</th><th class="inv-num">出</th><th class="inv-num">之后结存</th><th>单据</th></tr></thead>
        <tbody>
          <tr v-for="(row, index) in ledgerRows" :key="`${row.voucher_no}|${row.item_code}|${index}`">
            <td class="inv-row__date">{{ String(row.date || row.posting_date || '').slice(0, 10) }}</td>
            <td><button v-if="row.item_code" type="button" class="native-stock__link" @click="openErpDocument('Item', row.item_code!)">{{ row.item_name || row.item_code }}</button></td>
            <td>{{ warehouseLabel(row.warehouse) }}</td>
            <td class="inv-num">{{ Number(row.in_qty) ? fmtNumber(Number(row.in_qty), 6) : '' }}</td>
            <td class="inv-num">{{ Number(row.out_qty) ? fmtNumber(Math.abs(Number(row.out_qty)), 6) : '' }}</td>
            <td class="inv-num">{{ row.qty_after_transaction == null ? '—' : fmtNumber(Number(row.qty_after_transaction), 6) }} {{ sayUom(row.stock_uom) }}</td>
            <td><button v-if="row.voucher_type && row.voucher_no" type="button" class="native-stock__link" @click="openErpDocument(row.voucher_type!, row.voucher_no!)">{{ row.voucher_no }}</button></td>
          </tr>
        </tbody>
      </table>
    </div>

    <template #after>
      <UiDetailPanel v-if="canDirectIntake" :open="intakeOpen" title="投一张" @close="intakeOpen = false">
        <DirectIntakePanel />
      </UiDetailPanel>
    </template>
  </InventoryLedgerFrame>
</template>

<style scoped>
.native-stock__item { width: 180px; }
.native-stock__date { display: inline-flex; align-items: center; gap: 6px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.native-stock__state { display: grid; justify-items: center; gap: var(--ds-space-3); min-height: 180px; align-content: center; padding: var(--ds-space-6) var(--ds-space-4); color: var(--ds-secondary); text-align: center; }
.native-stock__state p { margin: 0; font-size: var(--ds-fs-body); }
.native-stock__state.is-failed p { color: var(--ds-danger); }
.native-stock__loading { display: grid; gap: 12px; min-height: 180px; padding: var(--ds-space-4); }
.native-stock__loading i { display: block; height: 14px; border-radius: 5px; background: var(--ds-card-soft); }
.native-stock__loading i:nth-child(2) { width: 84%; }
.native-stock__loading i:nth-child(3) { width: 60%; }
.native-stock__link { padding: 0; border: 0; background: none; color: var(--ds-link); font: inherit; text-align: left; cursor: pointer; }
.native-stock__link:hover, .native-stock__link:focus-visible { text-decoration: underline; }
</style>
