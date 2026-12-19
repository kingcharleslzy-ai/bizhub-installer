// 在制队列（唯一通用形态骨架）的类型、排序与按工序队列适配。
// 列名、品类标签、工序顺序、单位与跳转路径全部由企业配置传入，通用层不含任何企业专属词。
import { computed, onMounted, ref } from 'vue'
import type { BusinessCardType } from '@bizhub-shared/types/business-card'
import type { PresentColumn } from '@/dataView'
import type { ReportReply } from '@/erpnext/documents'
import { ensureErpnextSession } from '@/erpnext/session'
import { groupTodos, useOpenTodos } from '@/erpnext/attention'
import { formatSpecText, normalizeSpec } from '@/utils/spec'

export interface WorkQueueRow {
  queueId: string
  changedOn?: string
  attention?: boolean
  overdue?: boolean
  dueOn?: string
  segment?: string
  searchText: string
}

export type WorkQueueColumnRole =
  | 'unit' | 'object' | 'progress' | 'status' | 'next' | 'observed' | 'anomalies'
  | 'item' | 'spec' | 'count' | 'date' | 'follow'

export type WorkQueueColumn = PresentColumn & { role?: WorkQueueColumnRole }
export type WorkQueueMetric = { label: string; value: string; unit?: string; notice?: boolean }
export type WorkQueueSortOption<T extends WorkQueueRow = WorkQueueRow> = { key: string; label: string; compare: (a: T, b: T) => number }

const byId = new Intl.Collator('zh-CN', { numeric: true })
export const compareQueueId = (a: string, b: string) => byId.compare(a, b)

export function sortWorkQueueRows<T extends WorkQueueRow>(rows: T[], today: string, sameDateOrder?: (a: T, b: T) => number) {
  const cutoff = Date.parse(today) + 3 * 86400000
  const priority = (row: T) => (row.attention ? 0 : row.overdue || (row.dueOn && Date.parse(row.dueOn) <= cutoff) ? 1 : 2)
  return [...rows].sort((a, b) => priority(a) - priority(b)
    || (b.changedOn || '').localeCompare(a.changedOn || '')
    || sameDateOrder?.(a, b)
    || byId.compare(a.queueId, b.queueId))
}

export interface StageQueueRecord {
  batch: string; pickup_date: string; weight_g: number | null; spec: string
  operation: string | null; operation_date: string | null; stage_index: number
  completed: number | boolean; quantity: number | null; unit: string | null; finished_date: string | null
  predicted_quantity?: number; prediction_basis?: string; prediction_samples?: number; reference_name: string
}

export interface StageQueueLedgerConfig<T extends StageQueueRecord = StageQueueRecord> {
  title?: string
  queue: { data: ReportReply<T> | null; error: unknown; reload: () => unknown }
  stages: readonly string[]
  itemCode: (row: T) => string
  categoryTag?: (id: string, row: T) => string | { label: string; category?: string | null } | null
  completedStageLabel?: (unit: string, row: T) => string
  defaultUnit?: string; sampleMeasure?: string; pendingQuantityText?: string; missingSpecText?: string; weightUnit?: string
  activeSegmentLabel?: string; completedSegmentLabel?: string; allSegmentLabel?: string
  stageSortLabel?: string; pickupSortLabel?: string
  columns?: { item?: string; spec?: string; progress?: string; count?: string; date?: string; follow?: string }
  emptyText?: string; metricsLabel?: string; metrics?: readonly { label: string; unit?: string }[]
  attentionModule?: string; monthlyRoute?: string
  card?: { cardType: BusinessCardType; defaultSection?: string }
}

const MULTI_SPEC_SPLIT_RE = /[,，、;；]/
function isMultiSpecText(text: string): boolean {
  const parts = text.split(MULTI_SPEC_SPLIT_RE).map((part) => part.trim()).filter(Boolean)
  return parts.length > 1 && parts.every((part) => /\d/.test(part))
}
function specDisplayText(value: unknown, fallback = '-'): string {
  const raw = String(value ?? '').trim()
  if (!raw) return fallback
  return isMultiSpecText(raw) ? '多规格' : (formatSpecText(normalizeSpec(raw)) || fallback)
}
const fmtIsoDate = (value?: string | null) => (value ? String(value).slice(0, 10) : '-')
const fmtMonthDay = (value?: string | null) => (value ? String(value).slice(5, 10) : '—')
export const fmtQueueNumber = (value: unknown) => (value == null || value === '' ? '-' : Number(value).toLocaleString('zh-CN'))

export function useStageQueueLedger<T extends StageQueueRecord>(config: StageQueueLedgerConfig<T>) {
  const defaultUnit = config.defaultUnit ?? '件'
  const sampleMeasure = config.sampleMeasure ?? '个'
  const attentionModule = config.attentionModule ?? 'processing'
  const todos = useOpenTodos()

  onMounted(() => {
    void ensureErpnextSession().then((state) => {
      if (state !== 'ready') return
      void config.queue.reload()
      void todos.reload()
    })
  })

  const segment = ref('active')
  const stages = computed(() => [...config.stages])
  const allStages = computed(() => new Set(stages.value))
  const riskByItem = computed(() => {
    const map = new Map<string, string>()
    for (const item of groupTodos(todos.data || [])) {
      if (item.module === attentionModule && item.subject && !map.has(item.subject.toUpperCase())) {
        map.set(item.subject.toUpperCase(), item.label)
      }
    }
    return map
  })

  function recordLink(completed: boolean, row: T, risk: string) {
    if (risk) return { label: '跟进', to: `/messages/attention?m=${encodeURIComponent(attentionModule)}` }
    if (!config.monthlyRoute) return null
    const month = ((completed ? row.finished_date : row.operation_date || row.pickup_date) || '').slice(0, 7)
    return { label: completed ? '查看记录' : '复核', to: month ? `${config.monthlyRoute}?month=${month}` : config.monthlyRoute }
  }

  function buildRow(row: T) {
    const id = String(config.itemCode(row) || '-').trim()
    const completed = Boolean(row.completed)
    const known = row.stage_index >= 0
    const unit = row.unit || defaultUnit
    const stageWord = completed
      ? (config.completedStageLabel?.(unit, row) ?? '已完成')
      : row.operation ? (known ? stages.value[row.stage_index] || row.operation : row.operation) : `已领料 ${fmtMonthDay(row.pickup_date)}`
    const tag = config.categoryTag?.(id, row)
    const rawSpec = String(row.spec || '').trim()
    const risk = riskByItem.value.get(id.toUpperCase()) || ''
    return {
      queueId: id, segment: completed ? 'completed' : 'active', attention: Boolean(risk),
      changedOn: (completed ? row.finished_date : row.operation_date) || row.pickup_date,
      searchText: [id, rawSpec, stageWord, risk].join(' '),
      key: `${row.reference_name}|${row.batch}`, id,
      tag: typeof tag === 'string' ? { label: tag, category: tag } : tag,
      spec: specDisplayText(rawSpec, config.missingSpecText ?? '未写规格'),
      specTitle: isMultiSpecText(rawSpec) ? rawSpec : '',
      weight: row.weight_g == null ? '-' : `${Math.round(Number(row.weight_g))} ${config.weightUnit ?? '克'}`,
      pickupDate: fmtIsoDate(row.pickup_date), stageDate: fmtIsoDate(completed ? row.finished_date : row.operation_date),
      stage: completed ? stages.value.length - 1 : row.operation && known ? row.stage_index : null,
      stageWord, completed,
      completedLabel: completed ? `${fmtQueueNumber(row.quantity)} ${unit}` : '',
      dateLabel: fmtMonthDay(completed ? row.finished_date : row.operation_date || row.pickup_date),
      raw: row, risk, link: recordLink(completed, row, risk),
    }
  }
  type StageQueueRow = ReturnType<typeof buildRow>

  const rows = computed<StageQueueRow[]>(() => (config.queue.data?.result || []).map(buildRow))
  const sorts = computed<WorkQueueSortOption<StageQueueRow>[]>(() => [
    { key: 'stage', label: config.stageSortLabel ?? '按工序时间' },
    { key: 'pickup', label: config.pickupSortLabel ?? '按领料时间' },
  ].map((option) => ({
    ...option,
    compare(a: StageQueueRow, b: StageQueueRow) {
      const date = (row: StageQueueRow) => (option.key === 'pickup' || row.stageDate === '-' ? row.pickupDate : row.stageDate)
      return date(b).localeCompare(date(a)) || b.pickupDate.localeCompare(a.pickupDate) || byId.compare(b.id, a.id)
    },
  })))

  const metrics = computed<WorkQueueMetric[]>(() => {
    const summary = config.queue.data?.report_summary || []
    if (!config.metrics) return summary.map(({ label, value }) => ({ label, value: fmtQueueNumber(value) }))
    return config.metrics.map(({ label, unit }) => ({ label, unit, value: fmtQueueNumber(summary.find((item) => item.label === label)?.value) }))
  })
  const segments = computed(() => [
    { key: 'active', label: config.activeSegmentLabel ?? '在制' },
    { key: 'completed', label: config.completedSegmentLabel ?? '已完结' },
    { key: 'all', label: config.allSegmentLabel ?? '全部' },
  ])
  const columns = computed<WorkQueueColumn[]>(() => [
    { field: 'item', label: config.columns?.item ?? '在制批次', role: 'item' },
    { field: 'spec', label: config.columns?.spec ?? '规格 · 克重', role: 'spec' },
    { field: 'progress', label: config.columns?.progress ?? '工序进度', role: 'progress' },
    { field: 'count', label: config.columns?.count ?? '数量', role: 'count' },
    { field: 'date', label: config.columns?.date ?? '日期', role: 'date' },
    { field: 'follow', label: config.columns?.follow ?? '跟进', role: 'follow' },
  ])

  const workspaceProps = computed(() => ({
    title: config.title ?? '在制批次', reads: config.queue, computedFrom: [config.queue.data],
    rows: rows.value, sorts: sorts.value, defaultSort: 'stage',
    metrics: metrics.value, metricsLabel: config.metricsLabel ?? '本期汇总',
    segments: segments.value, segment: segment.value, loaded: Boolean(config.queue.data),
    columns: columns.value, stages: stages.value, allStages: allStages.value,
    defaultUnit, sampleMeasure, pendingQuantityText: config.pendingQuantityText ?? '待产出',
    emptyText: config.emptyText ?? '暂无记录', emptyStateMode: 'table' as const,
    rowKey: (row: StageQueueRow) => String(row.key), rowClickable: () => Boolean(config.card),
  }))

  function openRow(row: StageQueueRow) {
    if (!config.card || typeof window === 'undefined') return
    const normalized = config.card.cardType === 'crystal'
      ? String(row.id || '').replace(/\s+/g, '').toUpperCase()
      : String(row.id || '').trim()
    if (!normalized) return
    window.dispatchEvent(new CustomEvent('bizhub:open-object-card', {
      detail: {
        cardType: config.card.cardType,
        recordRef: normalized,
        defaultSection: config.card.defaultSection ?? '',
        originLabel: row.id,
      },
    }))
  }

  return { segment, workspaceProps, openRow }
}
