<script setup lang="ts">
// 物流 · 运单（台账形态）：页头一句全量数 → 方向、业务两排筛选（带数字）和搜索 → 还在路上的运单 → 按寄出月份折叠的流水。
// 一行一单：日期、对方、业务、货物、运费、状态；点一行右侧看运单（ShipmentDetail），确认收到、撤销、标私人件也在那里。
// 页头、月合计与列表共用同一批实时业务归属。
// 页头 = 寄出 + 收到 + 分不出 = “全部”页签；月份标题的单数加起来 = 当前筛选的页签数字。
// 地址参数：?dir=sending|receiving|pending、?kind=sales|coating|platinum|return|private、?q=、?sel=、?t= 总监表格筛选（logistics.shipments）。
import { computed, defineAsyncComponent, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import DataView from '@/components/DataView.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { groupByMonth, monthTitle } from '@/composables/useMonthFold'
import { useTableTransformFilter } from '@/composables/useDatasetColumns'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { siteToday } from '@/erpnext/documents'
import {
  SHIPMENT_KIND_FILTERS, shipmentListRow, shipmentDirection, shipmentDate, shipmentState, useShipmentRows,
  type ShipmentDirectionFilter, type ShipmentListRow,
} from '@/erpnext/logistics'
import type { PresentRow, PresentSpec } from '@/dataView'
import { SHIPMENT_FILTER_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'
import ShipmentDetail from '../components/logistics/ShipmentDetail.vue'

const ModuleHistoryView = defineAsyncComponent(() => import('@/components/attention/ModuleHistoryList.vue'))
const SHIPMENT_DATASET = 'logistics.shipments'

const route = useRoute()
const router = useRouter()
const tableTransform = useTableTransformFilter([SHIPMENT_DATASET])
const thisYear = computed(() => Number(siteToday().slice(0, 4)))

function firstQueryValue(value: unknown): string {
  return String((Array.isArray(value) ? value[0] : value) ?? '').trim()
}
function writeQuery(patch: Record<string, string | undefined>) {
  const next: Record<string, unknown> = { ...route.query }
  for (const [key, value] of Object.entries(patch)) {
    if (value) next[key] = value
    else delete next[key]
  }
  void router.replace({ query: next as Record<string, string> })
}

const direction = computed<ShipmentDirectionFilter>(() => {
  const value = firstQueryValue(route.query.dir)
  return value === 'sending' || value === 'receiving' || value === 'pending' ? value : ''
})
const kind = computed(() => {
  const value = firstQueryValue(route.query.kind)
  return SHIPMENT_KIND_FILTERS[value] ? value : ''
})
const needle = computed(() => firstQueryValue(route.query.q))
const query = ref(needle.value)
watch(needle, (value) => { query.value = value })
const scope = computed(() => `${direction.value}|${kind.value}`)
// 搜索或带总监表格筛选时，整个筛选范围一次读出来在页面按月分；平常只读每月合计，点开哪个月读哪个月。
const listing = computed(() => Boolean(needle.value || tableTransform.active.value))

// ---- 页头和页签：全部运单按方向、业务数单数 ----
const shipments = useShipmentRows()
const rawRows = computed(() => shipments.data || [])
const countRows = computed(() => rawRows.value.map(row => ({ direction: shipmentDirection(row), kind: row.business_kind || '' })))
const totalOf = (test: (row: { direction: string; kind: string }) => boolean) => countRows.value.filter(test).length
const total = computed(() => rawRows.value.length)
const sending = computed(() => totalOf(row => row.direction === 'sending'))
const receiving = computed(() => totalOf(row => row.direction === 'receiving'))
const pending = computed(() => totalOf(row => row.direction === 'pending'))
const since = computed(() => rawRows.value.map(shipmentDate).filter(Boolean).sort()[0] || '')
const directionTabs = computed(() => [
  { key: '', label: '全部', count: total.value },
  { key: 'sending', label: '寄出', count: sending.value },
  { key: 'receiving', label: '收到', count: receiving.value },
  ...(pending.value || direction.value === 'pending' ? [{ key: 'pending', label: '分不出', count: pending.value }] : []),
])
// 业务页签的数字跟着方向走：选了“寄出”，“销售 230”就是寄出的销售单数。
const kindTabs = computed(() => {
  const inDirection = (row: { direction: string }) => !direction.value || row.direction === direction.value
  return [
    { key: '', label: '全部业务' },
    ...Object.entries(SHIPMENT_FILTER_LABELS).map(([key, label]) => ({
      key, label, count: totalOf((row) => inDirection(row) && SHIPMENT_KIND_FILTERS[key]!.includes(row.kind)),
    })),
  ]
})

// ---- 按月：每月合计（平常）或读好的整批（搜索、表格筛选） ----
const groups = computed(() => {
  const term = needle.value.trim().toLocaleLowerCase()
  const selected = rawRows.value.filter(row =>
    (!direction.value || shipmentDirection(row) === direction.value)
    && (!kind.value || SHIPMENT_KIND_FILTERS[kind.value]?.includes(row.business_kind || ''))
    && (!term || [row.awb_number, row.counterparty_name, row.product_summary, row.description_of_content,
                  row.bizhub_logistics_sender, row.bizhub_logistics_receiver]
      .some(value => value?.toLocaleLowerCase().includes(term))))
  const rows = tableTransform.apply(selected.map(row => shipmentListRow(row, thisYear.value)))
    .sort((a, b) => b.date.localeCompare(a.date) || b.key.localeCompare(a.key))
  return groupByMonth(rows, row => row.date).map(group => ({
    ...group, n: group.rows.length, fee: group.rows.reduce((sum, row) => sum + row.fee, 0),
    sending: group.rows.filter(row => row.direction === 'sending').length,
    receiving: group.rows.filter(row => row.direction === 'receiving').length,
    pending: group.rows.filter(row => row.direction === 'pending').length,
  }))
})
type MonthGroup = typeof groups.value[number]
const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'day', label: '日期', width: '92px' }, { field: 'party', label: '对方' }, { field: 'kindLabel', label: '业务', width: '88px' },
  { field: 'goods', label: '货物' }, { field: 'fee', label: '运费', align: 'right', width: '104px' }, { field: 'status', label: '状态', width: '84px' },
] }
const asRow = (row: PresentRow) => row as unknown as ShipmentListRow
const foldResetKey = computed(() => `${scope.value}|${needle.value}|${tableTransform.active.value}`)

function monthStats(group: MonthGroup) {
  const parts = [`${group.n} 单`]
  if (!direction.value) {
    parts.push(`寄出 ${group.sending}`, `收到 ${group.receiving}`)
    if (group.pending) parts.push(`分不出 ${group.pending}`)
  }
  if (group.fee) parts.push(`运费 ${money(group.fee)}`)
  return parts.join(' · ')
}

// ---- 还在路上：顺丰没签收、也没人工确认收到的（取消、退回的不算） ----
const movingRows = computed(() => rawRows.value.filter((row) => shipmentState(row) === 'moving').map((row) => shipmentListRow(row, thisYear.value)))
function movingSentence(row: ShipmentListRow) {
  const quiet = row.latest_time ? Math.floor((Date.parse(siteToday()) - Date.parse(row.latest_time.slice(0, 10))) / 86_400_000) : 0
  return [row.day, row.direction === 'receiving' ? `从${row.party}收` : `寄${row.party}`, row.goods, row.status,
    quiet > 0 ? `最后更新 ${quiet} 天前` : ''].filter(Boolean).join(' · ')
}

// ---- 点一行：右侧看运单（选中写进地址；列表可能还没读到它那个月，单读这一张给抽屉标题） ----
const selectedName = computed(() => firstQueryValue(route.query.sel))
const selected = computed(() => {
  const raw = rawRows.value.find(row => row.name === selectedName.value)
  return raw ? shipmentListRow(raw, thisYear.value) : null
})
function open(name: string) { writeQuery({ sel: name }) }
function reread() {
  void shipments.reload()
}
</script>

<template>
  <ModuleHistoryView v-if="route.query.history === 'logistics'" />
  <div v-else class="logistics-page">
    <UiPageHeader title="物流" />

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边寄出或收到和收起的搜索；中间业务下拉。
         业务原是第二组分段，展开总管后整行折成两行（12-14 实拍），按规矩改成中间的下拉。 -->
    <UiFilterBar label="物流筛选" refresh :refreshing="Boolean(shipments.loading)" @refresh="reread">
      <template #lead>
        <UiTabs :tabs="directionTabs" :model-value="direction" aria-label="寄出或收到" @update:model-value="writeQuery({ dir: $event || undefined })" />
        <UiSearchToggle v-model="query" label="搜索运单" placeholder="搜索运单号、对方或货物" :applied="needle"
          @submit="writeQuery({ q: query.trim() || undefined })" @clear="query = ''; writeQuery({ q: undefined })" />
      </template>
      <select :value="kind" aria-label="业务" @change="writeQuery({ kind: ($event.target as HTMLSelectElement).value || undefined })">
        <option v-for="tab in kindTabs" :key="tab.key" :value="tab.key">{{ 'count' in tab ? `${tab.label} ${tab.count}` : tab.label }}</option>
      </select>
    </UiFilterBar>
    <p v-if="route.query.t && tableTransform.active.value" class="logistics-note">
      按筛选：{{ tableTransform.description.value }} <UiButton variant="link" @click="tableTransform.clear">去掉筛选</UiButton>
    </p>

    <ReadBlock :reads="shipments" label="还在路上的运单">
      <section v-if="movingRows.length" class="logistics-moving" aria-label="还在路上的运单">
        <h2>还在路上 {{ movingRows.length }} 单</h2>
        <button v-for="row in movingRows" :key="row.key" type="button" class="logistics-moving__row" @click="open(row.key)">
          <UiTag meaning="notice">还在路上</UiTag>
          <span class="logistics-moving__text">{{ movingSentence(row) }}</span>
          <span class="logistics-moving__link">已收到？去确认 →</span>
        </button>
      </section>
    </ReadBlock>

    <section class="logistics-list" aria-label="运单按月流水">
      <ReadBlock :reads="shipments" label="运单">
        <MonthFoldList :groups="groups" :reference-year="thisYear" :reset-key="foldResetKey" :expand-all="listing"
          :empty-text="needle ? `没有和“${needle}”相关的运单` : `没有符合条件的运单${since ? `（运单从${monthTitle(since.slice(0, 7), thisYear)}起有）` : ''}`" aria-label="运单按月">
          <template #summary="{ group }">· {{ monthStats(group) }}</template>
          <template #month="{ group }">
              <DataView :spec="spec" :rows="group.rows as unknown as PresentRow[]" :row-key="row => String(row.key)" :row-clickable="() => true" compact
                empty-text="这个月没有符合的运单" @row-activate="open(String($event.key))">
                <template #cell-party="{ row }"><span :class="{ 'logistics-unknown': !asRow(row).partyKnown }">{{ asRow(row).party }}</span></template>
                <template #cell-kindLabel="{ row }"><UiTag :meaning="asRow(row).kindMeaning" :quiet="asRow(row).kindQuiet">{{ asRow(row).kindLabel }}</UiTag></template>
                <template #cell-fee="{ row }">{{ asRow(row).fee ? money(asRow(row).fee) : '' }}</template>
                <template #cell-status="{ row }"><UiTag :meaning="asRow(row).statusMeaning" quiet>{{ asRow(row).status }}</UiTag></template>
              </DataView>
          </template>
        </MonthFoldList>
      </ReadBlock>
    </section>

    <UiDetailPanel :open="Boolean(selectedName)" :title="selected?.party || '运单'" :subtitle="selected ? `${selected.day} · 顺丰运单` : ''" @close="writeQuery({ sel: undefined })">
      <ShipmentDetail v-if="selectedName" :key="selectedName" :name="selectedName" @changed="reread" />
    </UiDetailPanel>
  </div>
</template>

<style scoped>
/* 台账形态：不套框，一块和一块之间靠留白和细线分开；颜色、字号全部来自 tokens.css。 */
.logistics-page { display: flex; flex-direction: column; gap: var(--ds-space-6); min-width: 0; }
.logistics-note { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.logistics-list { min-width: 0; border-top: 1px solid var(--ds-line); }
.logistics-unknown { color: var(--ds-muted); }

.logistics-moving { display: grid; min-width: 0; }
.logistics-moving h2 { margin: 0 0 var(--ds-space-1); color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.logistics-moving__row {
  display: flex; align-items: center; gap: var(--ds-space-3); min-width: 0; min-height: 44px; padding: 0 var(--ds-space-1);
  border: 0; border-bottom: 1px solid var(--ds-line); background: transparent; color: var(--ds-text);
  font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.logistics-moving__row:first-of-type { border-top: 1px solid var(--ds-line); }
.logistics-moving__row:hover, .logistics-moving__row:focus-visible { background: var(--ds-hover); }
.logistics-moving__text { flex: 1 1 auto; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-variant-numeric: tabular-nums; }
.logistics-moving__link { flex: none; color: var(--ds-link); }
</style>
