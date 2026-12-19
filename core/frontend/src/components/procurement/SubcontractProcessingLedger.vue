<script setup lang="ts">
import { computed, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import DataView from '@/components/DataView.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiTag from '@/components/ui/UiTag.vue'
import type { PresentSpec } from '@/dataView'
import { useTableTransformFilter } from '@/composables/useDatasetColumns'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { siteToday } from '@/erpnext/documents'
import { usePartyOfDocuments, type ProcessingDocLine } from '@/erpnext/subcontractProcessing'
import { supplierLink } from '@/erpnext/procurement'
import { fmtNumber } from '@/utils/salesDisplay'
import SubcontractProcessingDetail from './SubcontractProcessingDetail.vue'
import { closureFormula, day, descriptionLines, unitQuantity, type LedgerConfig, type ProcessingBatch, type ProcessingCommitment, type ProcessingOrder, type ProcessingRow, type UnitQuantity } from './processingLedger'

const props = defineProps<{
  config: LedgerConfig
  params: Partial<Pick<LocationQuery, 'seg' | 'q' | 'sel' | 't'>>
}>()
const route = useRoute()
const router = useRouter()
const reads = computed(() => {
  const config = props.config
  return config.mode === 'batch' && config.commitments ? [config.batches, config.commitments] : [config.batches]
})
function load() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    for (const read of reads.value) void read.reload()
  })
}
onMounted(load)
// 详情里点开的按件货品：同一层换成页面给的件卡（返回回到这批），不叠第二层。
const piece = ref<ProcessingDocLine | null>(null)
watch(() => props.config.key, () => {
  piece.value = null
  load()
})
const loading = computed(() => !props.config.batches.data && !props.config.batches.error)
const year = computed(() => siteToday().slice(0, 4))
const tableTransform = useTableTransformFilter(() => props.config.transformDatasets)
const activeFilter = computed(() => props.params.t ? tableTransform.active.value : null)

function firstQueryValue(value: unknown): string {
  const raw = Array.isArray(value) ? value[0] : value
  return String(raw ?? '').trim()
}

function writeQuery(patch: Record<string, string | undefined>) {
  const next: Record<string, any> = { ...route.query }
  for (const [key, value] of Object.entries(patch)) {
    if (value) next[key] = value
    else delete next[key]
  }
  void router.replace({ query: next })
}

const segment = computed<'out' | 'back'>(() => {
  const seg = firstQueryValue(props.params.seg)
  return seg === 'back' || seg === 'out' ? seg : props.config.defaultSegment
})
const appliedQuery = computed(() => firstQueryValue(props.params.q))
const query = ref(appliedQuery.value)

watch(appliedQuery, (value) => { query.value = value })

function selectSegment(key: string) {
  writeQuery({ seg: key, sel: undefined })
}

function applySearch() {
  writeQuery({ q: query.value.trim() || undefined })
}

function clearSearch() {
  query.value = ''
  writeQuery({ q: undefined })
}

function fmtWeight(value: unknown) {
  if (value == null || value === '') return '-'
  const parsed = Number(value)
  return Number.isFinite(parsed) ? `${fmtNumber(parsed, props.config.digits)} ${props.config.unit}` : '-'
}

// 发了什么：照外发单上记的件名（编号、件型），没记就用原单的数量说明；页面不从备注里猜件型件数。
function batchWhat(batch: ProcessingBatch) {
  return batch.dispatch?.item_summary || batch.dispatch?.quantity_text || props.config.defaultItemLabel
}

function batchRow(batch: ProcessingBatch): ProcessingRow {
  const out = !batch.return_date
  return {
    key: `${props.config.rowKeyPrefix}:${batch.name}`,
    date: day(batch.posting_date),
    to: batch.supplier_name || batch.supplier || '',
    supplier: batch.supplier,
    what: batchWhat(batch),
    back: out ? null : batch.returned_g == null ? null : Number(batch.returned_g),
    // 老页“回来 / 发出”的发出是这批的投入（发出的料加上带入的余料），照这个摆。
    sent: (batch.input_g ?? batch.sent_g) == null ? null : Number(batch.input_g ?? batch.sent_g),
    out,
    backDate: day(batch.return_date),
    raw: batch,
    outbound_date: day(batch.posting_date),
    return_event_date: day(batch.return_date),
    customer_name: batch.supplier_name || batch.supplier || '',
    outbound_weight_g: batch.sent_g,
    status: out ? 'open' : 'closed',
    batch_label: out ? `${day(batch.posting_date)} → 未回` : `${day(batch.posting_date)} → ${day(batch.return_date)}`,
    closing_formula: closureFormula(batch, fmtWeight),
    closing_difference_g: batch.difference_g,
    status_label: out ? '加工在途' : '已闭合',
  }
}

function quantity(rows: UnitQuantity[] | undefined) {
  return unitQuantity(rows, props.config.unit)
}

// 晶片加工报表只给加工方名称；点开供应商主页要编号，按单号从委外单（借片结算是库存单）一次读回。
const orderRecords = computed(() => props.config.mode === 'order' ? props.config.batches.data?.result || [] : [])
const orderParties = usePartyOfDocuments('Subcontracting Order', () => orderRecords.value.filter((order) => !order.borrow_settlement).map((order) => order.name))
const borrowParties = usePartyOfDocuments('Stock Entry', () => orderRecords.value.filter((order) => order.borrow_settlement).map((order) => order.name))
const orderSuppliers = computed(() => new Map([...orderParties.value, ...borrowParties.value]))

function orderRow(order: ProcessingOrder): ProcessingRow {
  // 收齐了，或在 ERPNext 里关闭了（差的不再收），算已回来。
  const out = order.status !== 'Completed' && order.status !== 'Closed'
  const sent = quantity(order.supplied)
  // 工序照委外单上的服务行，和老页一样写在加工成什么前面。
  const process = (order.services || []).map((name) => name.replace(/费$/, '')).join('、')
  const items = (order.items || []).join('、') || props.config.defaultItemLabel
  return {
    key: `${props.config.rowKeyPrefix}:${order.name}`,
    date: day(order.transaction_date),
    to: order.supplier_name || '',
    supplier: orderSuppliers.value.get(order.name) || null,
    what: process ? `${process} · ${items}` : items,
    // 回来 = 发出 − 还在外（还在外照扩展包共用读口按外协仓结存分配，和老页同一口径）。
    back: order.borrow_settlement ? quantity(order.accepted) : sent ? Math.max(sent - Number(order.remaining || 0), 0) : (out ? null : 0),
    sent: sent || null,
    out,
    backDate: day(order.received_date),
    raw: order,
  }
}

function commitmentRow(row: ProcessingCommitment, prefix: string): ProcessingRow {
  const lines = descriptionLines(row)
  const asked = lines.filter((line) => line.startsWith('要做：')).map((line) => line.slice(3).trim()).join('、')
  const settled = row.status === 'Closed'
  return {
    key: `${prefix}:${row.bizhub_todo_key.split(':').pop()}`,
    date: day(row.date),
    to: row.reference_name || '',
    supplier: row.reference_type === 'Supplier' ? row.reference_name : null,
    what: `余料追加加工：${asked || lines[0] || '待补'}`,
    back: null,
    sent: null,
    out: !settled,
    backDate: '',
    raw: row,
    commitment: row,
    amountText: settled ? '已由回库单结算' : '余料重量待结算',
  }
}

const allRows = computed<ProcessingRow[]>(() => {
  const config = props.config
  const rows = config.mode === 'order'
    ? (config.batches.data?.result || []).map(orderRow)
    : [
        ...(config.batches.data?.result || []).map(batchRow),
        ...(config.commitments?.data || []).map((row) => commitmentRow(row, config.commitmentKeyPrefix)),
      ]
  return rows.sort((left, right) => right.date.localeCompare(left.date) || left.key.localeCompare(right.key))
})

const filteredRows = computed(() => {
  const transform = activeFilter.value
  const needle = appliedQuery.value.toLowerCase()
  return allRows.value.filter((row) => {
    if (transform && !tableTransform.apply([row]).length) return false
    if (!needle) return true
    const dispatch = 'dispatch' in row.raw ? row.raw.dispatch : null
    return [row.to, row.what, dispatch?.quantity_text, dispatch?.remarks, row.commitment?.description]
      .some((value) => String(value || '').toLowerCase().includes(needle))
  })
})

const outRows = computed(() => filteredRows.value.filter((row) => row.out))
const backRows = computed(() => filteredRows.value.filter((row) => !row.out))
const segmentTabs = computed(() => [
  { key: 'out', label: '在外面', count: outRows.value.length },
  { key: 'back', label: '已回来', count: backRows.value.length },
])
const filtering = computed(() => Boolean(appliedQuery.value || activeFilter.value))

// 两栏都按发出月份折叠（通用台账骨架：默认展开最近一个月，搜索/筛选时和“在外面”一栏全部展开）。
const groups = computed(() => {
  const grouped = new Map<string, ProcessingRow[]>()
  for (const row of segment.value === 'out' ? outRows.value : backRows.value) {
    const month = /^\d{4}-\d{2}/.test(row.date) ? row.date.slice(0, 7) : '未标日期'
    if (!grouped.has(month)) grouped.set(month, [])
    grouped.get(month)!.push(row)
  }
  return [...grouped.entries()].map(([month, rows]) => ({ key: month, rows }))
})

function backSentText(row: ProcessingRow) {
  if (row.sent == null && row.back == null) return row.amountText || '-'
  const digits = props.config.digits
  const back = row.back == null ? '0' : fmtNumber(row.back, digits)
  const sent = row.sent == null ? '—' : fmtNumber(row.sent, digits)
  return `${back} / ${sent} ${props.config.unit}`
}

function daysOut(row: ProcessingRow) {
  const started = Date.parse(row.date)
  if (!Number.isFinite(started)) return ''
  const days = Math.floor((Date.parse(siteToday()) - started) / 86400000)
  return days > 0 ? `已 ${days} 天` : '今天发出'
}

function rowSide(row: ProcessingRow) {
  if (row.out) return row.sent == null ? '' : daysOut(row)
  return row.backDate ? `${String(row.backDate).slice(5)} 回来` : ''
}

const annualSummary = computed(() => {
  if (!props.config.summaryLabel || loading.value) return null
  const summary = props.config.batches.data?.report_summary || []
  const value = (label: string) => summary.find((item) => item.label === `${year.value} 年${label}`)?.value
  // 批数只数加工批次；余料追加加工待结算是一笔约定，单列不算批（照老页）。
  const pending = outRows.value.filter((row) => row.commitment).length
  const sent = value('发出')
  return {
    out: outRows.value.length - pending,
    pending,
    sent: sent == null ? null : fmtWeight(sent),
    carryover: Number(value('带入余料') || 0) > 0 ? fmtWeight(value('带入余料')) : '',
    loss: sent == null ? null : fmtWeight(value('原单报损')),
  }
})

const selectedName = computed(() => firstQueryValue(props.params.sel))
const selected = computed(() => {
  const sel = selectedName.value
  return sel ? allRows.value.find((row) => row.key === sel || row.raw.name === sel) || null : null
})

function openRow(row: ProcessingRow) {
  piece.value = null
  writeQuery({ sel: row.raw.name })
}

function backToBatch() {
  piece.value = null
}

function closeDetail() {
  piece.value = null
  writeQuery({ sel: undefined })
}

const spec = computed<PresentSpec>(() => ({ spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'date', label: props.config.columns.date, width: '92px' }, { field: 'to', label: '给谁加工' },
  { field: 'what', label: props.config.columns.what }, { field: 'num', label: '回来 / 发出', align: 'right', width: '128px' },
  { field: 'side', label: props.config.columns.side, width: '112px' },
] }))
const tableRows = (rows: ProcessingRow[]) => rows.map((row) => ({ ...row, num: backSentText(row), side: rowSide(row) }))

const waitingForReads = computed(() => reads.value.some((read) => read.data == null && !read.error))
// 链接或书签带的 sel 指到的那一行要在当前一栏里看得见：在外面的切到“在外面”，回来了的切到“已回来”；找不到就去掉 sel。
watch([selectedName, allRows, waitingForReads], ([sel]) => {
  if (!sel || !allRows.value.length || waitingForReads.value) return
  const row = selected.value
  if (!row) { writeQuery({ sel: undefined }); return }
  if (row.out !== (segment.value === 'out')) writeQuery({ seg: row.out ? 'out' : 'back' })
}, { immediate: true })
</script>

<template>
  <div class="outsourcing-page">
    <UiPageHeader :title="config.title" />

    <UiStatRow v-if="annualSummary" :label="config.summaryLabel" class="outsourcing-strip">
      <!-- 数字下面只放数（所有者 12-09）：余料待结算、带入余料原来写成“另有…”小字，有数时各占一格。 -->
      <div class="ui-stat"><span>在外面</span><b>{{ fmtNumber(annualSummary.out) }}<small>{{ config.groupCountUnit }}</small></b></div>
      <div v-if="annualSummary.pending" class="ui-stat"><span>余料追加加工待结算</span><b>{{ fmtNumber(annualSummary.pending) }}<small>笔</small></b></div>
      <div v-if="annualSummary.sent != null" class="ui-stat"><span>{{ year }} 年发出</span><b>{{ annualSummary.sent }}</b></div>
      <div v-if="annualSummary.carryover" class="ui-stat"><span>带入余料</span><b>{{ annualSummary.carryover }}</b></div>
      <div v-if="annualSummary.loss != null" class="ui-stat"><span>{{ year }} 年损耗</span><b>{{ annualSummary.loss }}</b></div>
    </UiStatRow>

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边在外面或已回来和搜索。 -->
    <UiFilterBar :label="`${config.title}筛选`" refresh :refreshing="loading" @keydown.esc="clearSearch" @refresh="load">
      <template #lead>
        <UiTabs :tabs="segmentTabs" :model-value="segment" aria-label="在外面或已回来" @update:model-value="selectSegment" />
        <BusinessSearchField v-model="query" placeholder="搜索加工方、编号或物品" :busy="loading" @submit="applySearch" />
        <UiButton v-if="appliedQuery" variant="link" @click="clearSearch">清除搜索</UiButton>
      </template>
    </UiFilterBar>
    <p v-if="activeFilter" class="outsourcing-filter">
      <span>按筛选：{{ tableTransform.description.value }}</span>
      <UiButton variant="link" @click="tableTransform.clear">去掉筛选</UiButton>
    </p>

    <ReadBlock :reads="reads" :label="config.title">
      <section class="outsourcing-card" :aria-label="`${config.title}批次`">
        <MonthFoldList
          :groups="groups"
          :reference-year="Number(year)"
          :reset-key="segment + appliedQuery"
          :expand-all="filtering || segment === 'out'"
          :empty-text="segment === 'out' ? (appliedQuery ? `没有和“${appliedQuery}”相关的在外批次` : '现在没有在外面加工的')
            : (appliedQuery ? `没有和“${appliedQuery}”相关的批次` : '还没有回来的批次')"
          :aria-label="segment === 'out' ? '在外面按月' : '已回来按月'"
        >
          <template #summary="{ group }">· {{ fmtNumber(group.rows.length) }} {{ config.groupCountUnit }}</template>
          <template #month="{ group }">
            <DataView :spec="spec" :rows="tableRows(group.rows)" :row-key="(row) => String(row.key)" :row-clickable="() => true" compact
              :selected-key="selected?.key || null"
              @row-activate="openRow($event as unknown as ProcessingRow)">
              <template #cell-date="{ row }"><time :datetime="String(row.date)">{{ String(row.date).slice(5) || '—' }}</time></template>
              <template #cell-to="{ row }">
                <RouterLink v-if="row.supplier" class="outsourcing-to" :to="supplierLink(String(row.supplier))" @click.stop @keydown.stop>{{ row.to || row.supplier }}</RouterLink>
                <span v-else class="outsourcing-to">{{ row.to || '—' }}</span>
              </template>
              <template #cell-side="{ row }">
                <UiTag v-if="row.commitment" :meaning="row.out ? 'notice' : 'done'" quiet>{{ row.out ? '余料待结算' : '已结算' }}</UiTag>
                <UiTag v-else-if="row.out && row.side" meaning="plan" quiet>{{ row.side }}</UiTag>
                <span v-else class="outsourcing-muted">{{ row.side }}</span>
              </template>
            </DataView>
          </template>
        </MonthFoldList>
      </section>
    </ReadBlock>

    <UiDetailPanel :open="Boolean(selected) && !piece" :title="selected?.to || config.title" :subtitle="selected ? `${config.title} · ${selected.date}` : undefined" @close="closeDetail">
      <SubcontractProcessingDetail v-if="selected" :key="selected.key" :row="selected" :unit="config.unit" :digits="config.digits"
        :document-words="config.documentWords" :borrow-settlement-label="config.borrowSettlementLabel" :item-target="config.itemTarget"
        :event-key-field="config.mode === 'batch' ? config.eventKeyField : undefined"
        @piece="piece = $event" />
    </UiDetailPanel>
    <slot v-if="selected && piece" name="piece" :piece="piece!" :back-label="selected.to || config.title" :back="backToBatch" :close="closeDetail" />
  </div>
</template>

<style scoped>
.outsourcing-page { display: flex; min-width: 0; flex-direction: column; gap: var(--ds-space-4); }
.outsourcing-strip { margin-bottom: var(--ds-space-2); }
.outsourcing-filter { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.outsourcing-card { min-width: 0; border-top: 1px solid var(--ds-line); }
.outsourcing-to { font-weight: var(--ds-weight-medium); }
.outsourcing-muted { color: var(--ds-muted); }
</style>
