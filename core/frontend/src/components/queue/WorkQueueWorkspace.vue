<script lang="ts">
export { sortWorkQueueRows, type WorkQueueColumn, type WorkQueueColumnRole, type WorkQueueMetric, type WorkQueueRow, type WorkQueueSortOption } from './workQueue'
</script>

<script setup lang="ts" generic="T extends WorkQueueRow">
// 在制队列（唯一通用形态骨架）：页头与品类切换 → 汇总条 → 状态分段＋搜索＋排序 → 可选图例 → 唯一在制队列表（DataView + 工序进度条）→ 右侧抽屉。
// 列、说法、品类标签、状态含义、工序顺序全部由企业配置传入，通用骨架内不含任何企业专属词。
import { computed, ref, useSlots, watch } from 'vue'
import { RouterLink } from 'vue-router'
import DataView from '@/components/DataView.vue'
import EmptyState from '@/components/EmptyState.vue'
import StageSequenceInline from '@/components/production/StageSequenceInline.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiTabs, { type UiTabItem } from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import type { PresentRow, PresentSpec } from '@/dataView'
import type { PageSize } from '@/dataView'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { siteToday } from '@/erpnext/documents'
import {
  compareQueueId, fmtQueueNumber, sortWorkQueueRows,
  type WorkQueueColumn, type WorkQueueColumnRole, type WorkQueueMetric, type WorkQueueRow, type WorkQueueSortOption,
} from './workQueue'

const props = defineProps<{
  title: string
  reads: InstanceType<typeof ReadBlock>['$props']['reads']
  computedFrom: unknown[]
  rows: T[]
  metrics?: WorkQueueMetric[]; metricsLabel?: string
  panes?: UiTabItem[]; pane?: string
  segments?: UiTabItem[]; segment?: string; loaded?: boolean
  sorts?: WorkQueueSortOption<T>[]; defaultSort?: string; legend?: boolean
  columns?: WorkQueueColumn[]; datasetId?: string; transform?: unknown; tableClass?: string
  emptyText?: string; emptyStateMode?: 'visible' | 'source' | 'table'
  rowKey?: (item: T) => string | number; rowClickable?: (item: T) => boolean
  pageSize?: PageSize
  newBadgeText?: string
  fields?: { workshopLabel?: string; isNew?: string; stageSteps?: string; statusLabel?: string }
  progressLabel?: (item: T) => string
  statusMeaning?: (status: string) => TagMeaning
  anomalyMeaning?: (code: string) => TagMeaning
  stages?: readonly string[]; allStages?: ReadonlySet<string>
  defaultUnit?: string; sampleMeasure?: string; pendingQuantityText?: string
}>()
const emit = defineEmits<{ pane: [key: string]; segment: [key: string]; open: [item: T]; 'clear-transform': [] }>()

const slots = useSlots()
const search = ref('')
// 收起搜索框时一并清掉词，免得框收了队列还按看不见的词筛着。
const searchOpen = ref(false)
watch(searchOpen, (open) => { if (!open) search.value = '' })
const sort = ref(props.defaultSort || 'smart')
const sortTabs = computed(() => [{ key: 'smart', label: '智能优先' }, { key: 'id', label: '按编号' }, ...(props.sorts || [])])
const segmentTabs = computed(() => (props.segments || []).map((tab) => ({
  ...tab, count: !props.loaded ? '读取中' : tab.key === 'all' ? props.rows.length : props.rows.filter((row) => row.segment === tab.key).length,
})))
const visibleRows = computed(() => {
  const needle = search.value.trim().toLowerCase()
  const rows = props.rows.filter((row) => (!props.segment || props.segment === 'all' || props.segment === row.segment)
    && (!needle || row.searchText.toLowerCase().includes(needle)))
  if (sort.value === 'id') return rows.sort((a, b) => compareQueueId(a.queueId, b.queueId))
  const compare = props.sorts?.find((option) => option.key === sort.value)?.compare
  if (compare) return rows.sort(compare)
  return sortWorkQueueRows(rows, siteToday(), props.sorts?.find((option) => option.key === props.defaultSort)?.compare)
})
const tableRows = computed(() => visibleRows.value as unknown as PresentRow[])
// 筛选栏最右的刷新小图标：队列直读的几份原地再读一次（不整页重载），读着的时候按不动。
const readList = computed(() => (Array.isArray(props.reads) ? props.reads : [props.reads]))
const refreshing = computed(() => readList.value.some((read) => read.loading))
function refresh() {
  void ensureErpnextSession().then((state) => { if (state === 'ready') for (const read of readList.value) void read.reload?.() })
}

const useBuiltInTable = computed(() => Boolean(props.columns?.length || props.datasetId))
const tableSpec = computed<PresentSpec | undefined>(() => (!props.datasetId && props.columns?.length
  ? { spec_version: 1, kind: 'table', title: '', columns: props.columns } : undefined))
const customCellSlots = computed(() => Object.keys(slots).filter((name) => name.startsWith('cell-')))
const col = (role: WorkQueueColumnRole) => props.columns?.find((column) => column.role === role)
const hasBuiltinRole = (role: WorkQueueColumnRole) => { const c = col(role); return Boolean(c && !slots[`cell-${c.field}`]) }
const showEmptyState = computed(() => !props.transform && props.emptyStateMode !== 'table'
  && (props.emptyStateMode === 'source' ? !props.rows.length : !visibleRows.value.length))
const resolvedRowKey = (row: any) => (props.rowKey ? props.rowKey(row as T) : String(row.queueId))
const resolvedClickable = (row: any) => (props.rowClickable ? props.rowClickable(row as T) : false)
const fmtMonthDay = (value?: string | null) => {
  if (!value) return ''
  const [, month, day] = String(value).slice(0, 10).split('-')
  return month && day ? `${month}-${day}` : ''
}
</script>

<template>
  <div class="work-queue">
    <UiPageHeader :title="title" :computed-from="computedFrom">
      <template #actions><UiTabs v-if="panes && pane" :tabs="panes" :model-value="pane" @update:model-value="emit('pane', $event)" /></template>
    </UiPageHeader>
    <UiStatRow v-if="metrics?.length" :label="metricsLabel">
      <div v-for="metric in metrics" :key="metric.label" class="ui-stat" :class="{ 'is-notice': metric.notice }">
        <span>{{ metric.label }}</span><b>{{ metric.value }}<small v-if="metric.unit">{{ metric.unit }}</small></b>
      </div>
    </UiStatRow>
    <!-- 一行筛选栏（UiFilterBar）：左边状态分段＋收起的搜索，右边排序。分段和排序都带字，整条搜索框会把右侧总管打开时的这一行挤成两行，
         所以搜索用放大镜（UiSearchToggle），点开原地展开，边打边筛；框里自带 × 和 Esc 清词，再点放大镜收起并清词。
         不另挂“清除”字样、展开的搜索框定宽 160（够输晶体号）：右侧总管开着（内容区约 800 宽）展开搜索时，分段＋搜索＋排序仍排在一行。 -->
    <UiFilterBar label="队列筛选" refresh :refreshing="refreshing" @refresh="refresh">
      <template #lead>
        <UiTabs v-if="segment && segmentTabs.length" :tabs="segmentTabs" :model-value="segment" @update:model-value="emit('segment', $event)" />
        <UiSearchToggle v-model="search" v-model:open="searchOpen" label="搜索队列" placeholder="搜索队列" @submit="search = search.trim()" @clear="search = ''" />
      </template>
      <template #end>
        <UiTabs v-model="sort" :tabs="sortTabs" aria-label="队列排序" />
      </template>
    </UiFilterBar>
    <div v-if="legend" class="work-queue__legend" aria-hidden="true">
      <span><i class="is-observed"></i>做过</span><span><i class="is-current"></i>正在做</span><span><i class="is-overdue"></i>过了计划</span><span><i></i>没到</span>
    </div>
    <ReadBlock :reads="reads" :label="title">
      <div :key="pane || 'default'" class="work-queue__body">
        <slot name="before-table" :rows="visibleRows" />
        <template v-if="useBuiltInTable">
          <EmptyState v-if="showEmptyState" compact icon="box" :title="emptyText || '暂无记录'" />
          <DataView v-else class="work-queue__table" :class="tableClass" :spec="tableSpec" :dataset-id="datasetId" :transform="transform"
            :rows="tableRows" :page-size="pageSize" :row-key="resolvedRowKey" :row-clickable="resolvedClickable" compact :empty-text="emptyText || '暂无记录'"
            @row-activate="emit('open', $event as T)" @clear-transform="emit('clear-transform')">
            <template v-for="slotName in customCellSlots" :key="slotName" #[slotName]="slotProps">
              <slot :name="slotName" v-bind="slotProps" />
            </template>
            <template v-if="hasBuiltinRole('unit')" #[`cell-${col('unit')!.field}`]="{ row }">
              <span class="work-queue__unit"><slot name="icon" /><span><strong>{{ row[col('unit')!.field] }}</strong>
                <UiTag v-if="fields?.isNew && row[fields.isNew] && newBadgeText" meaning="plan">{{ newBadgeText }}</UiTag>
                <small v-if="fields?.workshopLabel">{{ row[fields.workshopLabel] }}</small></span></span>
            </template>
            <template v-if="hasBuiltinRole('item')" #[`cell-${col('item')!.field}`]="{ row }">
              <span class="work-queue__item"><UiTag v-if="row.tag" :category="row.tag.category">{{ row.tag.label }}</UiTag><b>{{ row.id }}</b></span>
            </template>
            <template v-if="hasBuiltinRole('object')" #[`cell-${col('object')!.field}`]="{ row }">
              <span class="work-queue__num">{{ row[col('object')!.field] || '—' }}</span>
            </template>
            <template v-if="hasBuiltinRole('spec')" #[`cell-${col('spec')!.field}`]="{ row }">
              <span class="work-queue__secondary" :title="row.specTitle">{{ row.spec }} · {{ row.weight }}</span>
            </template>
            <template v-if="hasBuiltinRole('progress')" #[`cell-${col('progress')!.field}`]="{ row }">
              <template v-if="fields?.stageSteps">
                <StageSequenceInline v-if="row[fields.stageSteps]?.length" :steps="row[fields.stageSteps]" :label="progressLabel?.(row)" />
                <span v-else class="work-queue__muted">{{ progressLabel?.(row) || '—' }}</span>
              </template>
              <StageSequenceInline v-else-if="stages?.length" :stages="stages" :current="row.stage" :completed="row.completed ? allStages : undefined"
                :label="row.stageWord" :attention="Boolean(row.risk || row.attention)" />
              <span v-else class="work-queue__muted">{{ row.stageWord || '—' }}</span>
            </template>
            <template v-if="hasBuiltinRole('status')" #[`cell-${col('status')!.field}`]="{ row }">
              <UiTag :meaning="statusMeaning?.(String(row[col('status')!.field])) || 'info'">{{ (fields?.statusLabel && row[fields.statusLabel]) || row[col('status')!.field] }}</UiTag>
            </template>
            <template v-if="hasBuiltinRole('next')" #[`cell-${col('next')!.field}`]="{ row }">{{ row[col('next')!.field] || '—' }}</template>
            <template v-if="hasBuiltinRole('observed')" #[`cell-${col('observed')!.field}`]="{ row }">
              <span class="work-queue__muted work-queue__num">{{ fmtMonthDay(row[col('observed')!.field]) || '—' }}</span>
            </template>
            <template v-if="hasBuiltinRole('anomalies')" #[`cell-${col('anomalies')!.field}`]="{ row }">
              <span v-if="row[col('anomalies')!.field]?.length" class="work-queue__badges">
                <UiTag v-for="anomaly in row[col('anomalies')!.field]" :key="anomaly.code" :meaning="anomalyMeaning?.(anomaly.code) || 'notice'">{{ anomaly.label }}</UiTag>
              </span>
            </template>
            <template v-if="hasBuiltinRole('count')" #[`cell-${col('count')!.field}`]="{ row }">
              <span v-if="row.completed" class="work-queue__count">{{ row.completedLabel }}</span>
              <span v-else-if="row.raw?.predicted_quantity != null" class="work-queue__secondary"
                :title="`预估依据：${row.raw.prediction_basis}，${fmtQueueNumber(row.raw.prediction_samples)} ${sampleMeasure || '个'}样本`">
                预估 ~{{ fmtQueueNumber(row.raw.predicted_quantity) }} {{ defaultUnit || '件' }}
                <small>{{ row.raw.prediction_basis }} · {{ fmtQueueNumber(row.raw.prediction_samples) }} {{ sampleMeasure || '个' }}样本</small>
              </span>
              <span v-else class="work-queue__secondary">{{ pendingQuantityText || '待产出' }}</span>
            </template>
            <template v-if="hasBuiltinRole('date')" #[`cell-${col('date')!.field}`]="{ row }">
              <span class="work-queue__secondary work-queue__num">{{ row.dateLabel }}</span>
            </template>
            <template v-if="hasBuiltinRole('follow')" #[`cell-${col('follow')!.field}`]="{ row }">
              <span @click.stop @keydown.stop>
                <UiTag v-if="row.risk" meaning="notice">{{ row.risk }}</UiTag>
                <RouterLink v-if="row.link" class="work-queue__link" :to="row.link.to">{{ row.link.label }}</RouterLink>
              </span>
            </template>
          </DataView>
        </template>
        <slot v-else :rows="visibleRows" />
      </div>
    </ReadBlock>
    <slot name="drawer" />
  </div>
</template>

<style scoped>
.work-queue { display: flex; min-width: 0; flex-direction: column; gap: 18px; }
@media (min-width: 761px) {
  .work-queue :deep(.ui-search-toggle .business-search-field) { flex: none; width: 160px; min-width: 0; grid-template-columns: 18px minmax(0, 1fr) auto; }
}
.work-queue__legend { display: flex; flex-wrap: wrap; gap: 14px; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.work-queue__legend i { display: inline-block; width: 8px; height: 8px; margin-right: 5px; border-radius: 2px; background: var(--ds-card-soft); }
.work-queue__legend .is-observed { background: var(--ds-chart-1); }
.work-queue__legend .is-current { background: var(--ds-plan); }
.work-queue__legend .is-overdue { background: var(--ds-chart-3); }
.work-queue__body { animation: work-queue-fade var(--ds-motion-mid) var(--ds-ease-out); }
@keyframes work-queue-fade { from { opacity: 0; transform: translateY(4px); } }
.work-queue__unit { display: inline-flex; align-items: center; gap: 9px; color: var(--ds-text); }
.work-queue__unit > :slotted(svg) { flex: none; color: var(--ds-muted); }
.work-queue__unit strong { margin-right: 6px; font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.work-queue__unit small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-tag); white-space: nowrap; }
.work-queue__item { display: inline-flex; align-items: center; gap: 8px; }
.work-queue__item b { font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.work-queue__num, .work-queue__count { font-variant-numeric: tabular-nums; white-space: nowrap; }
.work-queue__count { font-weight: var(--ds-weight-medium); }
.work-queue__muted { color: var(--ds-muted); }
.work-queue__secondary { color: var(--ds-secondary); }
.work-queue__secondary small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.work-queue__badges { display: flex; flex-wrap: wrap; gap: var(--ds-space-1); }
.work-queue__link { margin-left: 6px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); text-decoration: underline; text-decoration-color: var(--ds-line-strong); text-underline-offset: 3px; white-space: nowrap; }
.work-queue__link:hover { color: var(--ds-text); }
@media (prefers-reduced-motion: reduce) { .work-queue__body { animation: none; } }
</style>
