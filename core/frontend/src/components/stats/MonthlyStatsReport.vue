<script setup lang="ts">
// 按月统计（唯一通用形态骨架）：页头与可选年份切换 → 合计条／年度摘要 → 各月对比柱状图 → 一月一行、点开就地展开下一层。
// 支持按月分组逐日下钻（drilldown）与按年完工入库核对（completed），全部说法与报表由企业配置传入。
import { computed } from 'vue'
import { ChevronRight } from '@lucide/vue'
import DataView from '@/components/DataView.vue'
import EmptyState from '@/components/EmptyState.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import {
  fmtStatDate, fmtStatMonthDay, fmtStatNumber, inboundStatusMeaning, reconcileIssueMeaning,
  useCompletedMonthlyLedger, useMonthlyDrilldown,
  type CompletedLedgerConfig, type MonthlyChartRow, type MonthlyDrilldownConfig,
} from './monthlyStats'

const props = defineProps<{ drilldown?: MonthlyDrilldownConfig; completed?: CompletedLedgerConfig }>()
const drill = props.drilldown ? useMonthlyDrilldown(props.drilldown) : null
const comp = props.completed ? useCompletedMonthlyLedger(props.completed) : null

const title = computed(() => drill?.config.title ?? comp?.config.title ?? '')
const readLabel = computed(() => drill?.config.readLabel ?? comp?.config.readLabel ?? '')
const chartRows = computed<MonthlyChartRow[]>(() => drill?.chartRows.value ?? comp?.chartRows.value ?? [])
const currentMonth = computed(() => drill?.currentMonth.value ?? String(comp?.summary.value.current_month || ''))
const seriesLabels = computed<[string, string] | undefined>(() => drill?.seriesLabels)
const chartLabel = computed(() => drill?.chartLabel ?? comp?.config.chartLabel ?? '')
const loading = computed(() => drill?.loading.value ?? comp?.loading.value ?? false)
const emptyTitle = computed(() => drill?.config.emptyTitle ?? comp?.emptyTitle.value ?? '暂无按月统计记录')
const chronological = computed(() => [...chartRows.value].sort((a, b) => a.month.localeCompare(b.month)))
const maximum = computed(() => Math.max(1, ...chartRows.value.flatMap((row) => row.values)))
const chartHeight = (value: number) => Math.round(value / maximum.value * 1000) / 10
// 标题行最右的刷新小图标（这页没有筛选栏）：按月几份原地再读一次，不整页重载。
function refresh() {
  const reads = drill?.reads ?? (comp ? [comp.reads] : [])
  void ensureErpnextSession().then((state) => { if (state === 'ready') for (const read of reads) void read.reload() })
}
</script>

<template>
  <div class="monthly-stats-page" :class="{ 'is-completed': Boolean(comp) }">
    <UiPageHeader :title="title" refresh :refreshing="loading" @refresh="refresh">
      <template v-if="comp" #actions>
        <UiTabs :tabs="comp.yearTabs.value" :model-value="String(comp.selectedYear.value)" @update:model-value="comp.selectYearTab" />
      </template>
    </UiPageHeader>

    <ReadBlock v-if="comp && !comp.payload.value" :reads="comp.reads" :label="readLabel" />

    <template v-if="comp && !comp.loading.value && !comp.directorDataset.value && comp.reconcileIssueCount.value">
      <button type="button" class="monthly-reconcile-toggle" :aria-expanded="comp.reconciliationOpen.value" @click="comp.reconciliationOpen.value = !comp.reconciliationOpen.value">
        <ChevronRight :size="14" aria-hidden="true" />{{ comp.config.completedLabel }}与入库对不上 {{ fmtStatNumber(comp.reconcileIssueCount.value) }} 条
      </button>
      <section v-if="comp.reconciliationOpen.value" class="monthly-reconcile-issues">
        <div v-for="issue in comp.reconciliationIssues.value" :key="`${issue.monthLabel}-${issue.type}-${issue.event_id || issue.stock_id}-${issue[comp.config.fields.object]}`" class="monthly-reconcile-issue">
          <UiTag :meaning="reconcileIssueMeaning(issue)">{{ issue.label }}</UiTag>
          <slot v-if="issue[comp.config.fields.object]" name="issue-object" :row="issue" />
          <strong v-else>{{ issue[comp.config.fields.station] ? `${issue[comp.config.fields.station]}${comp.config.stationSuffix}` : issue.monthLabel }}</strong>
          <small>{{ comp.config.completedLabel }} {{ fmtStatDate(issue[comp.config.fields.completedDate]) }} · 入库 {{ fmtStatDate(issue.inbound_date) }}</small>
          <p>{{ issue.detail }}</p>
        </div>
      </section>
    </template>

    <DataView v-if="comp && !comp.loading.value && comp.directorDataset.value === comp.config.itemsDataset"
      :dataset-id="comp.config.itemsDataset" :rows="comp.allItemRows.value" :transform="comp.params.value.t" :row-key="comp.itemRowKey" @clear-transform="comp.clearTableTransform">
      <template #[comp.stationCell]="{ row }"><strong>{{ row[comp.config.fields.station] || '-' }}</strong></template>
      <template #[comp.objectCell]="{ row }"><slot v-if="row[comp.config.fields.object]" name="item-object" :row="row" /><template v-else>{{ row.batch_no || '-' }}</template></template>
      <template #cell-inbound_status="{ row }"><UiTag :meaning="inboundStatusMeaning(row.inbound_status)">{{ row.inbound_status_label || '-' }}</UiTag></template>
    </DataView>

    <DataView v-else-if="comp && !comp.loading.value && comp.directorDataset.value === comp.config.reconciliationDataset"
      :dataset-id="comp.config.reconciliationDataset" :rows="comp.reconciliationMonths.value" :transform="comp.params.value.t" :row-key="comp.monthRowKey" @clear-transform="comp.clearTableTransform">
      <template #cell-month="{ row }"><strong>{{ row.label }}</strong></template>
    </DataView>

    <component :is="drill ? ReadBlock : 'div'" v-else :reads="drill?.reads" :label="readLabel" :class="drill ? undefined : 'monthly-stats-body'">
      <p v-if="drill?.alertMessage.value" class="monthly-stats-alert">{{ drill.alertMessage.value }}</p>
      <div v-if="!loading && !chartRows.length" class="monthly-stats-empty"><EmptyState icon="calendar" :title="emptyTitle" /></div>

      <template v-else-if="!loading && chartRows.length">
        <UiStatRow v-if="drill" :label="drill.statsLabel.value">
          <div v-for="item in drill.stats.value" :key="item.label" class="ui-stat"><span>{{ item.label }}</span><b>{{ item.value }}<small>{{ item.unit }}</small></b></div>
        </UiStatRow>
        <p v-else-if="comp" class="monthly-stats-summary">{{ comp.summaryLine.value }}</p>

        <div class="month-chart" :class="{ 'with-legend': seriesLabels }" role="img" :aria-label="chartLabel">
          <div v-if="seriesLabels" class="month-legend"><span v-for="(label, i) in seriesLabels" :key="i"><i :class="{ secondary: i === 1 }"></i>{{ label }}</span></div>
          <div class="month-bars">
            <div v-for="(row, index) in chronological" :key="row.month" class="month-bar" :class="{ 'is-now': row.month === currentMonth }" :style="{ '--i': index }">
              <div><i v-for="(value, i) in row.values" :key="i" :class="{ secondary: i === 1 }" :style="{ height: chartHeight(value) + '%' }" :title="seriesLabels && seriesLabels[i] + ' ' + fmtStatNumber(value)"></i></div>
              <span><b v-if="!seriesLabels">{{ fmtStatNumber(row.values[0]) }}</b>{{ Number(row.month.slice(5)) }} 月</span>
            </div>
          </div>
        </div>

        <section v-if="drill" class="monthly-drilldown-table-wrap">
          <table class="monthly-drilldown-table">
            <thead>
              <tr>
                <th aria-hidden="true"></th><th>月份</th><th class="num">{{ drill.config.inputMetric.label }}</th>
                <th class="num num--paren">{{ drill.config.outputMetrics[0].label }}（{{ drill.config.outputMetrics[0].unit }}）</th>
                <th class="num num--paren">{{ drill.config.outputMetrics[1].label }}（{{ drill.config.outputMetrics[1].unit }}）</th>
                <th v-if="drill.config.extraMetric" class="num num--paren">{{ drill.config.extraMetric.label }}（{{ drill.config.extraMetric.unit }}）</th>
                <th>{{ drill.config.groupsColumnLabel }}</th>
              </tr>
            </thead>
            <tbody v-for="row in drill.monthRows.value" :id="'monthly-drilldown-' + row.month" :key="row.month">
              <tr class="monthly-drilldown-row" :class="{ 'is-open': drill.isMonthExpanded(row.month) }" @click="drill.toggleMonth(row.month)">
                <td class="monthly-caret" aria-hidden="true"><ChevronRight :size="14" /></td>
                <td><button type="button" class="monthly-drilldown-toggle" :aria-expanded="drill.isMonthExpanded(row.month)" :aria-controls="'monthly-drilldown-detail-' + row.month" @click.stop="drill.toggleMonth(row.month)"><strong>{{ row.label }}</strong></button></td>
                <td class="num">{{ fmtStatNumber(row.inputCount) }} {{ drill.config.inputMetric.unit }}</td>
                <td class="num">{{ fmtStatNumber(row.outputCounts[0]) }}<i class="monthly-drilldown-dbar" :style="{ width: `${chartHeight(row.outputCounts[0])}%` }"></i></td>
                <td class="num">{{ fmtStatNumber(row.outputCounts[1]) }}<i class="monthly-drilldown-dbar is-finished" :style="{ width: `${chartHeight(row.outputCounts[1])}%` }"></i></td>
                <td v-if="drill.config.extraMetric" class="num">{{ row.extra ? fmtStatNumber(row.extra) : '—' }}</td>
                <td class="monthly-drilldown-specs">{{ row.mainGroups.join(' · ') || '—' }}</td>
              </tr>
              <tr v-if="drill.isMonthExpanded(row.month)" :id="'monthly-drilldown-detail-' + row.month" class="monthly-drilldown-detail">
                <td :colspan="drill.config.extraMetric ? 7 : 6">
                  <div class="monthly-drilldown-detail__head"><strong>{{ drill.config.groupsHeadLabel }}</strong></div>
                  <DataView :dataset-id="drill.config.specsDataset" :rows="drill.groupRowsByMonth.value.get(row.month) || []" :transform="drill.config.transform.value"
                    :row-key="drill.groupRowKey" :row-clickable="drill.alwaysClickable" compact empty-text="-"
                    @row-activate="drill.groupRowActivated(row.month, $event)" @clear-transform="drill.clearTableTransform">
                    <template #cell-spec="{ row: groupRow }"><strong>{{ drill.config.formatSpec(groupRow.spec) || '-' }}</strong></template>
                    <template #cell-cut_quantity="{ row: groupRow }">{{ fmtStatNumber(groupRow.cut_quantity) }} {{ drill.config.outputMetrics[0].unit }}</template>
                    <template #cell-quantity="{ row: groupRow }">{{ fmtStatNumber(groupRow.quantity) }} {{ drill.config.outputMetrics[1].unit }}</template>
                  </DataView>
                  <template v-if="drill.activeGroup.value && drill.activeGroup.value.month === row.month">
                    <div class="monthly-drilldown-detail__head"><strong>{{ row.label }} · {{ drill.config.formatSpec(drill.activeGroup.value.group) }} {{ drill.config.dailySuffix }}</strong></div>
                    <DataView :dataset-id="drill.config.daysDataset" :rows="drill.dayRows.value" :transform="drill.config.transform.value" :row-key="drill.dayRowKey" compact empty-text="-" @clear-transform="drill.clearTableTransform">
                      <template #cell-business_date="{ row: dayRow }">{{ fmtStatMonthDay(dayRow.business_date) }}</template>
                      <template #cell-quantity="{ row: dayRow }">{{ dayRow.has_report ? `${fmtStatNumber(dayRow.quantity)} ${drill.config.outputMetrics[1].unit}` : '—' }}</template>
                      <template #cell-has_report="{ row: dayRow }"><UiTag :meaning="dayRow.has_report ? 'done' : 'error'" quiet>{{ dayRow.has_report ? drill.config.reportedText : drill.config.unreportedText }}</UiTag></template>
                    </DataView>
                  </template>
                </td>
              </tr>
            </tbody>
          </table>
        </section>

        <template v-else-if="comp">
          <section v-for="group in comp.monthGroups.value" :id="comp.config.monthAnchorPrefix + group.month" :key="group.month" class="monthly-group">
            <button type="button" class="monthly-group__head" :class="{ 'is-open': comp.isMonthExpanded(group.month) }" :aria-expanded="comp.isMonthExpanded(group.month)" @click="comp.toggleMonth(group.month)">
              <ChevronRight class="monthly-group__chev" :size="14" aria-hidden="true" />
              <b>{{ Number(group.month.slice(5)) }} 月</b><span>{{ fmtStatNumber(group.count) }} {{ comp.config.countUnit }}</span>
              <UiTag v-if="comp.monthIssues(group.month)" meaning="notice" quiet>对不上 {{ comp.monthIssues(group.month) }} 条</UiTag>
            </button>
            <div v-if="comp.isMonthExpanded(group.month)" class="monthly-group__scroll">
              <table class="monthly-completed-table">
                <thead><tr><th>日期</th><th>{{ comp.config.headings.station }}</th><th>{{ comp.config.headings.object }}</th><th>{{ comp.config.headings.category }}</th><th>入库状态</th></tr></thead>
                <tbody>
                  <tr v-for="row in group.items" :key="row.id">
                    <td class="monthly-completed-date">{{ fmtStatMonthDay(row[comp.config.fields.completedDate]) }}</td>
                    <td><strong>{{ row[comp.config.fields.station] || '-' }}</strong></td>
                    <td><slot v-if="row[comp.config.fields.object]" name="item-object" :row="row" /><template v-else>{{ row.batch_no || '-' }}</template></td>
                    <td><UiTag v-if="row[comp.config.fields.category]" :category="row[comp.config.fields.category]">{{ row[comp.config.fields.category] }}</UiTag><template v-else>-</template></td>
                    <td><div class="monthly-completed-inbound"><UiTag :meaning="inboundStatusMeaning(row.inbound_status)" quiet>{{ row.inbound_status_label || '—' }}</UiTag><small v-if="row.inbound_date">{{ fmtStatMonthDay(row.inbound_date) }}</small></div></td>
                  </tr>
                </tbody>
              </table>
            </div>
          </section>
        </template>
      </template>
    </component>
  </div>
</template>

<style scoped>
.monthly-stats-page { display: flex; min-width: 0; flex-direction: column; gap: 22px; }
.monthly-stats-page.is-completed { gap: 18px; }
.monthly-stats-body { display: flex; min-width: 0; flex-direction: column; gap: 18px; }
.monthly-stats-summary { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.monthly-stats-alert { margin: 0; color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.monthly-stats-empty { padding: var(--ds-space-8) var(--ds-space-4); color: var(--ds-muted); text-align: center; }

.month-chart { margin-bottom: 8px; }
.month-chart.with-legend { display: grid; gap: 8px; margin-bottom: 22px; }
.month-legend { display: flex; justify-content: flex-end; gap: 14px; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.month-legend i { display: inline-block; width: 8px; height: 8px; margin-right: 5px; border-radius: 2px; background: var(--ds-chart-bar); }
.month-bars { display: grid; grid-auto-columns: minmax(0, 1fr); grid-auto-flow: column; gap: 10px; align-items: end; height: 150px; }
.month-bar { display: grid; grid-template-rows: minmax(0, 1fr) auto; gap: 6px; height: 100%; color: var(--ds-muted); font-size: 11px; text-align: center; }
.month-bar > div { display: flex; align-items: flex-end; justify-content: center; gap: 3px; min-height: 0; }
.month-bar i { display: block; width: 42%; max-width: 22px; border-radius: 3px 3px 0 0; background: var(--ds-chart-bar); transform-origin: bottom; animation: month-grow var(--ds-motion-slide) var(--ds-ease-out) both; animation-delay: calc(var(--i, 0) * 34ms); }
.month-chart i.secondary { background: var(--ds-chart-1); }
.month-bar b { display: block; color: var(--ds-secondary); font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.month-bar.is-now { color: var(--ds-text); font-weight: var(--ds-weight-medium); }

.monthly-reconcile-toggle { display: inline-flex; align-items: center; gap: 8px; justify-self: start; width: fit-content; padding: 7px 12px; border: 0; border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font: inherit; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); cursor: pointer; }
.monthly-reconcile-toggle svg, .monthly-caret svg, .monthly-group__chev { transition: transform var(--ds-motion-mid) var(--ds-ease-out); }
.monthly-reconcile-toggle[aria-expanded='true'] svg, .monthly-drilldown-row.is-open .monthly-caret svg, .monthly-group__head.is-open .monthly-group__chev { transform: rotate(90deg); }
.monthly-reconcile-issues { display: grid; border-top: 1px solid var(--ds-line); }
.monthly-reconcile-issue { display: grid; grid-template-columns: auto minmax(110px, 160px) minmax(160px, auto) 1fr; align-items: center; gap: var(--ds-space-3); padding: var(--ds-space-2) 4px; border-bottom: 1px solid var(--ds-line); font-size: var(--ds-fs-caption); }
.monthly-reconcile-issue small { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.monthly-reconcile-issue p { margin: 0; color: var(--ds-secondary); }

.monthly-drilldown-table-wrap { min-width: 0; overflow-x: auto; }
.monthly-drilldown-table, .monthly-completed-table { width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); }
.monthly-drilldown-table th, .monthly-drilldown-table td, .monthly-completed-table th, .monthly-completed-table td { background: none; }
.monthly-drilldown-table th { height: 32px; padding: 0 var(--ds-space-3); border-bottom: 1px solid var(--ds-line); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); text-align: left; white-space: nowrap; }
.monthly-drilldown-table th.num, .monthly-drilldown-table td.num { text-align: right; font-variant-numeric: tabular-nums; }
/* 表头以全角“）”结尾时，括号右边自带约半个字的空白，表头看着比下面的数字靠左（12-14 实拍差 5～7 像素）：右边少留半个字。 */
.monthly-drilldown-table th.num--paren { padding-right: calc(var(--ds-space-3) - 0.5em); }
.monthly-drilldown-row { cursor: pointer; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.monthly-drilldown-row:hover, .monthly-group__head:hover { background: var(--ds-hover); }
.monthly-drilldown-row td { height: 44px; padding: 0 var(--ds-space-3); border-bottom: 1px solid var(--ds-line); white-space: nowrap; }
.monthly-drilldown-toggle { padding: 0; border: 0; background: transparent; color: inherit; font: inherit; cursor: pointer; }
.monthly-drilldown-row strong, .monthly-completed-table strong { font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.monthly-drilldown-specs { overflow: hidden; max-width: 420px; color: var(--ds-muted); font-size: var(--ds-fs-tag); text-overflow: ellipsis; }
.monthly-caret { width: 16px; color: var(--ds-muted); }
.monthly-caret svg { display: block; }
.monthly-drilldown-dbar { display: block; height: 3px; margin: 5px 0 0 auto; border-radius: 2px; background: var(--ds-chart-bar); opacity: 0.3; transform-origin: right; animation: monthly-grow-x var(--ds-motion-slide) var(--ds-ease-out) both; }
.monthly-drilldown-dbar.is-finished { background: var(--ds-chart-1); opacity: 1; }
.monthly-drilldown-detail > td { padding: 2px 0 14px 30px; border-bottom: 1px solid var(--ds-line); }
.monthly-drilldown-detail > td > * { padding-left: 16px; border-left: 2px solid var(--ds-line); }
.monthly-drilldown-detail > td > :deep(.data-view--page) { margin: 0; }
.monthly-drilldown-detail__head { padding-top: 8px; padding-bottom: 6px; }
.monthly-drilldown-detail__head strong { color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }

.monthly-group { min-width: 0; border-bottom: 1px solid var(--ds-line); }
.monthly-group:first-of-type { border-top: 1px solid var(--ds-line); }
.monthly-group__head { display: flex; align-items: center; gap: 10px; width: 100%; min-height: 44px; padding: 0 4px; border: 0; background: none; color: var(--ds-muted); font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.monthly-group__head b { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.monthly-group__head span { font-variant-numeric: tabular-nums; }
.monthly-group__chev { flex: none; }
.monthly-group__scroll { min-width: 0; margin: 2px 0 14px 30px; padding-left: 16px; overflow-x: auto; border-left: 2px solid var(--ds-line); }
.monthly-completed-table th { height: 28px; padding: 0 var(--ds-space-3) 0 0; border-bottom: 1px solid var(--ds-line); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); text-align: left; white-space: nowrap; }
.monthly-completed-table td { padding: 7px var(--ds-space-3) 7px 0; border-bottom: 1px solid var(--ds-line); vertical-align: middle; white-space: nowrap; }
.monthly-completed-table tr:last-child td { border-bottom: 0; }
.monthly-completed-date { color: var(--ds-muted); font-variant-numeric: tabular-nums; }
.monthly-completed-inbound { display: flex; align-items: center; gap: var(--ds-space-2); }
.monthly-completed-inbound small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }

@keyframes month-grow { from { transform: scaleY(0); } }
@keyframes monthly-grow-x { from { transform: scaleX(0); } }
@media (prefers-reduced-motion: reduce) {
  .month-bar i, .monthly-drilldown-dbar, .monthly-caret svg, .monthly-group__chev, .monthly-reconcile-toggle svg { animation: none; transition: none; }
}
</style>
