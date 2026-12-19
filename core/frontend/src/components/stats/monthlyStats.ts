// 按月统计（唯一通用形态骨架）的共用类型、格式化工具与状态组合函数。
// 所有标题、单位、数据集名、字段名、报表读法全部由企业配置传入，通用层不含任何企业专属词。
import { computed, nextTick, onMounted, ref, shallowRef, watch, type ComputedRef, type Ref } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { useDatasetColumns } from '@/composables/useDatasetColumns'
import { decodeTableTransform } from '@/dataView'
import { siteToday, useEarliestYear } from '@/erpnext/documents'
import { ensureErpnextSession } from '@/erpnext/session'

export type ReportRow = Record<string, any>
export type DrilldownRead<T = any> = { data?: { result?: T[]; message?: string | null } | null; error?: unknown; loading?: boolean; reload: () => unknown }
export type MonthlyMetric = { label: string; unit: string }
export type MonthlyChartRow = { month: string; values: [number] | [number, number] }

export interface MonthlyDrilldownConfig {
  title: string; readLabel: string; totalsNoun: string; emptyTitle: string
  inputMetric: MonthlyMetric; outputMetrics: [MonthlyMetric, MonthlyMetric]; extraMetric?: MonthlyMetric & { field: string }
  groupsColumnLabel: string; groupsHeadLabel: string; dailySuffix: string; reportedText: string; unreportedText: string
  specsDataset: string; daysDataset: string
  formatSpec: (value: unknown) => string; transformFor: (datasetId: string) => unknown
  month: Ref<string> | ComputedRef<string>; spec: Ref<string> | ComputedRef<string>
  transform: Ref<string | undefined> | ComputedRef<string | undefined>
  useMonths: (year: Ref<number>) => DrilldownRead; useGroups: (year: Ref<number>) => DrilldownRead
  useDays: (month: Ref<string>, group: Ref<string>) => DrilldownRead
}

export type MonthlyCompletedPayload = {
  summary: ReportRow
  months: { month: string; count: number; items: ReportRow[] }[]
  reconciliation: { summary: ReportRow; months: ReportRow[] }
}

export interface CompletedLedgerConfig {
  title: string; readLabel: string
  readQuery: (viewQuery: Readonly<Ref<LocationQuery>>) => Partial<Pick<LocationQuery, 'year' | 'month' | 't'>>
  earliestDoctype: string; earliestDateField: string; monthAnchorPrefix: string
  itemsDataset: string; reconciliationDataset: string; reconcileSummaryKeys: string[]
  fields: { completedDate: string; station: string; object: string; category: string }
  headings: { station: string; object: string; category: string }
  completedLabel: string; annualSummary: (year: number, formattedTotal: string) => string
  countUnit: string; chartLabel: string; stationSuffix: string
  useData: (year: Ref<number>) => {
    report: { reload: () => unknown; data?: unknown; loading?: boolean; error?: unknown }
    payload: ComputedRef<MonthlyCompletedPayload | null>
  }
}

export function fmtStatDate(value?: string | null) {
  if (!value) return '—'
  const text = String(value).slice(0, 10)
  return text.slice(0, 4) === String(new Date().getFullYear()) ? text.slice(5) : text
}
export const fmtStatMonthDay = (value?: string | null) => (value ? String(value).slice(5, 10) : '—')
export const fmtStatNumber = (value: unknown, digits = 0) => (value == null || value === '' ? '-'
  : Number(value).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits }))
export function inboundStatusMeaning(status?: string | null): TagMeaning {
  if (status === 'matched' || status === 'matched_nearby') return 'done'
  if (status === 'missing' || status === 'ambiguous' || status === 'stale_exact') return 'notice'
  return 'info'
}
export const reconcileIssueMeaning = (issue: ReportRow): TagMeaning => (issue?.severity === 'info' ? 'info' : 'notice')

// 共用按月展开集合与清除总监表格筛选（?t=）。
function useMonthlyState(hasTransform: () => boolean) {
  const route = useRoute()
  const router = useRouter()
  const expandedMonths = ref(new Set<string>())
  const isMonthExpanded = (month: string) => expandedMonths.value.has(month)
  function toggleMonth(month: string, onCollapse?: () => void) {
    const next = new Set(expandedMonths.value)
    if (next.delete(month)) onCollapse?.()
    else next.add(month)
    expandedMonths.value = next
  }
  function clearTableTransform() {
    if (!hasTransform()) return
    const query = { ...route.query }
    delete query.t
    void router.replace({ query })
  }
  return { route, router, expandedMonths, isMonthExpanded, toggleMonth, clearTableTransform }
}

export function useMonthlyDrilldown(config: MonthlyDrilldownConfig) {
  const { route, router, expandedMonths, isMonthExpanded, toggleMonth: baseToggle, clearTableTransform } =
    useMonthlyState(() => config.transform.value !== undefined)
  const year = ref(Number(siteToday().slice(0, 4)))
  const months = config.useMonths(year)
  const groups = config.useGroups(year)
  const dayMonth = ref('')
  const dayGroup = ref('')
  const days = config.useDays(dayMonth, dayGroup)
  const loading = computed(() => !months.data && !months.error)
  const currentMonth = computed(() => siteToday().slice(0, 7))
  const activeGroup = ref<{ month: string; group: string } | null>(null)
  const hasTableTransform = computed(() => Boolean(config.transformFor(config.specsDataset) || config.transformFor(config.daysDataset)))

  const monthRows = computed(() => ((months.data?.result || []) as ReportRow[]).map((row) => ({
    month: row.month,
    label: row.month.slice(0, 4) === String(year.value) ? `${Number(row.month.slice(5))} 月` : `${row.month.slice(0, 4)} 年 ${Number(row.month.slice(5))} 月`,
    inputCount: Number(row.pickup_count || 0),
    outputCounts: [Number(row.cut_quantity || 0), Number(row.quantity || 0)] as [number, number],
    extra: Number(config.extraMetric?.field ? row[config.extraMetric.field] || 0 : 0),
    mainGroups: String(row.main_specs || '').split(' · ').filter(Boolean)
      .map((part) => { const at = part.lastIndexOf(' '); return `${config.formatSpec(part.slice(0, at))} ${fmtStatNumber(part.slice(at + 1))}` }),
  })))

  const totals = computed(() => monthRows.value.reduce((sum, row) => ({
    input: sum.input + row.inputCount,
    outputs: [sum.outputs[0] + row.outputCounts[0], sum.outputs[1] + row.outputCounts[1]] as [number, number],
  }), { input: 0, outputs: [0, 0] as [number, number] }))
  const stats = computed(() => [
    { label: `${year.value} 年${config.inputMetric.label}`, value: fmtStatNumber(totals.value.input), unit: config.inputMetric.unit },
    { label: config.outputMetrics[0].label, value: fmtStatNumber(totals.value.outputs[0]), unit: config.outputMetrics[0].unit },
    { label: config.outputMetrics[1].label, value: fmtStatNumber(totals.value.outputs[1]), unit: config.outputMetrics[1].unit },
  ])
  const chartRows = computed<MonthlyChartRow[]>(() => monthRows.value.map((row) => ({ month: row.month, values: row.outputCounts })))

  const groupRowsByMonth = computed(() => {
    const map = new Map<string, ReportRow[]>()
    for (const row of (groups.data?.result || []) as ReportRow[]) {
      map.set(row.month, [...(map.get(row.month) || []), {
        spec: row.spec, cut_quantity: Number(row.cut_quantity || 0), quantity: Number(row.quantity || 0), row_key: `${row.month}-${row.spec}`,
      }])
    }
    return map
  })
  const dayRows = computed(() => ((days.data?.result || []) as ReportRow[]).map((row) => ({
    business_date: row.business_date, quantity: row.quantity ?? 0, has_report: row.has_report === 'True',
  })))

  watch(() => [activeGroup.value?.month, activeGroup.value?.group], ([month, group]) => {
    if (!month || !group) return
    dayMonth.value = month; dayGroup.value = group; void days.reload()
  })

  function syncExpandQuery() {
    const query: Record<string, string> = {}
    for (const [name, value] of Object.entries(route.query)) {
      if (value != null && name !== 'month' && name !== 'spec' && name !== 't') query[name] = String(value)
    }
    const openMonth = activeGroup.value?.month || (expandedMonths.value.size === 1 ? [...expandedMonths.value][0] : null)
    if (openMonth) query.month = openMonth
    if (activeGroup.value?.group) query.spec = activeGroup.value.group
    if (config.transform.value !== undefined) query.t = config.transform.value
    void router.replace({ query })
  }
  function toggleMonth(month: string) {
    baseToggle(month, () => { if (activeGroup.value?.month === month) activeGroup.value = null })
    syncExpandQuery()
  }
  function toggleGroup(month: string, group: string) {
    activeGroup.value = activeGroup.value?.month === month && activeGroup.value?.group === group ? null : { month, group }
    syncExpandQuery()
  }

  onMounted(async () => {
    void ensureErpnextSession().then((state) => {
      if (state !== 'ready') return
      year.value = Number(siteToday().slice(0, 4))
      void months.reload(); void groups.reload()
    })
    if (loading.value) await new Promise<void>((resolve) => { const stop = watch(loading, (v) => { if (!v) { stop(); resolve() } }) })
    const monthText = config.month.value.trim()
    const month = /^\d{4}-\d{2}$/.test(monthText) ? monthText : null
    const opened = new Set<string>([currentMonth.value, ...(month ? [month] : []), ...(hasTableTransform.value ? monthRows.value.map((r) => r.month) : [])])
    expandedMonths.value = opened
    const spec = config.spec.value.trim()
    if (month && spec) activeGroup.value = { month, group: spec }
    if (month) { await nextTick(); document.getElementById(`monthly-drilldown-${month}`)?.scrollIntoView({ block: 'start' }) }
  })

  return {
    config, reads: [months, groups], alertMessage: computed(() => months.data?.message || null), loading, currentMonth,
    monthRows, stats, statsLabel: computed(() => `${year.value} 年${config.totalsNoun}合计`), chartRows,
    seriesLabels: [config.outputMetrics[0].label, config.outputMetrics[1].label] as [string, string],
    chartLabel: `各月${config.outputMetrics[0].label}和${config.outputMetrics[1].label}${config.outputMetrics[1].unit}数`,
    groupRowsByMonth, dayRows, activeGroup, isMonthExpanded, toggleMonth, clearTableTransform,
    groupRowActivated: (month: string, groupRow: ReportRow) => toggleGroup(month, String(groupRow.spec || '')),
    groupRowKey: (row: ReportRow) => String(row.row_key),
    dayRowKey: (row: ReportRow) => `${activeGroup.value?.month}-${activeGroup.value?.group}-${row.business_date}`,
    alwaysClickable: () => true,
  }
}

export function useCompletedMonthlyLedger(config: CompletedLedgerConfig) {
  const { route, router, expandedMonths, isMonthExpanded, toggleMonth: baseToggle, clearTableTransform } =
    useMonthlyState(() => params.value.t !== undefined)

  const viewRouteName = route.name
  const viewQuery = shallowRef(route.query)
  watch(() => route.query, (query) => { if (route.name === viewRouteName) viewQuery.value = query }, { flush: 'sync' })
  const params = computed(() => config.readQuery(viewQuery))

  const thisYear = Number(siteToday().slice(0, 4))
  const yearOptions = [thisYear, thisYear - 1, thisYear - 2, thisYear - 3]
  const readUrlYear = () => { const t = String(params.value.year ?? '').trim(); const v = /^\d{4}$/.test(t) ? Number(t) : null; return v !== null && yearOptions.includes(v) ? v : thisYear }
  const readUrlMonth = () => { const t = String(params.value.month ?? '').trim(); return /^\d{4}-\d{2}$/.test(t) ? t : null }

  const selectedYear = ref(readUrlYear())
  const { report, payload } = config.useData(selectedYear)
  const reloadReport = () => { void ensureErpnextSession().then((state) => { if (state === 'ready') void report.reload() }) }
  watch(selectedYear, reloadReport)
  onMounted(reloadReport)

  const loading = computed(() => !payload.value)
  const summary = computed<ReportRow>(() => payload.value?.summary ?? { year: selectedYear.value, current_month: '', current_month_count: 0, year_total: 0 })
  const monthGroups = computed(() => payload.value?.months || [])
  const reconciliation = computed(() => payload.value?.reconciliation || null)
  const reconciliationOpen = ref(false)
  const reconcileIssueCount = computed(() => config.reconcileSummaryKeys.reduce((sum, key) => sum + Number(reconciliation.value?.summary?.[key] || 0), 0))
  const reconciliationMonths = computed(() => reconciliation.value?.months || [])
  const reconciliationIssues = computed(() => reconciliationMonths.value.filter((m) => m.issue_count)
    .flatMap((m) => m.issues.map((issue: ReportRow) => ({ ...issue, monthLabel: m.label }))))
  const chartRows = computed<MonthlyChartRow[]>(() => monthGroups.value.map((group) => ({ month: group.month, values: [group.count] as [number] })))
  const monthIssues = (month: string) => Number(reconciliationMonths.value.find((row) => row.month === month)?.issue_count || 0)

  const earliestYear = useEarliestYear(config.earliestDoctype, config.earliestDateField)
  const yearTabs = computed(() => yearOptions
    .filter((y) => earliestYear.value === null || y >= earliestYear.value || y === selectedYear.value)
    .map((y) => ({ key: String(y), label: `${y} 年` })))

  function selectYearTab(key: string) {
    const year = Number(key)
    if (year === selectedYear.value) return
    selectedYear.value = year
    const query = { ...route.query }
    if (year !== thisYear) query.year = String(year)
    else delete query.year
    if (query.month && !String(query.month).startsWith(String(year))) delete query.month
    void router.replace({ query })
  }

  const itemsColumns = useDatasetColumns(config.itemsDataset)
  const reconciliationColumns = useDatasetColumns(config.reconciliationDataset)
  const directorDataset = computed(() => {
    for (const [datasetId, dataset] of [[config.itemsDataset, itemsColumns.value], [config.reconciliationDataset, reconciliationColumns.value]] as const) {
      if (dataset && decodeTableTransform(params.value.t, datasetId, dataset.columns.map((c) => c.field))) return datasetId
    }
    return null
  })
  const allItemRows = computed(() => monthGroups.value.flatMap((group) => group.items || []))

  watch(() => params.value.year, () => { const next = readUrlYear(); if (next !== selectedYear.value) selectedYear.value = next })

  let appliedReportKey: string | null = null
  let entryMonth = readUrlMonth()
  watch(payload, async (value) => {
    if (!value || appliedReportKey === String(selectedYear.value)) return
    appliedReportKey = String(selectedYear.value)
    const month = entryMonth; entryMonth = null
    expandedMonths.value = new Set([String(summary.value.current_month || ''), month || ''].filter(Boolean))
    if (month) { await nextTick(); document.getElementById(`${config.monthAnchorPrefix}${month}`)?.scrollIntoView({ block: 'start' }) }
  }, { immediate: true })
  onMounted(() => { if (!directorDataset.value) clearTableTransform() })

  return {
    config, params, selectedYear, yearTabs, selectYearTab, reads: report, payload, loading, summary, monthGroups, chartRows,
    summaryLine: computed(() => config.annualSummary(summary.value.year, fmtStatNumber(summary.value.year_total))),
    reconcileIssueCount, reconciliationMonths, reconciliationIssues, reconciliationOpen, monthIssues,
    isMonthExpanded, toggleMonth: (month: string) => baseToggle(month), directorDataset, allItemRows, clearTableTransform,
    stationCell: `cell-${config.fields.station}`, objectCell: `cell-${config.fields.object}`,
    itemRowKey: (row: ReportRow) => String(row.id), monthRowKey: (row: ReportRow) => String(row.month),
    emptyTitle: computed(() => `${selectedYear.value === thisYear ? '今年' : `${selectedYear.value} 年`}还没有可展示的${config.completedLabel}记录`),
  }
}
