// 生长各页直读 ERPNext：每台生产设备对应一个工作站（Workstation，所在车间是它的 Plant Floor，名称写成“车间 · 楼层”），
// 一轮生长是一张生产轮次（Production Run，阶段是它的明细），工作站状态、异常、预计完工由扩展包报表 Growth Anomalies 的工作站模式给。
// 这里只读、只摆：哪个工作站在什么状态、晚没晚、下一批叫什么都是报表定的，页面不推算。
import { PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { DESKTOP_PATH_PERMISSIONS } from '@bizhub-desktop-profile/routes'
import { computed, type Ref } from 'vue'
import { useCall, useList } from 'frappe-ui'
import { canAccessPath, hasPermission } from '@/stores/auth'
import { erpnextBoot } from './session'
import { humanRemarks, shortDate, useViewSource } from './documents'
import type { OriginForecastStatement } from './numberOrigin'

const BUILD_HAS_PRODUCTION = DESKTOP_PATH_PERMISSIONS.some(
  ([prefix]) => prefix === '/mobile/production' || prefix === '/growth' || prefix === '/processing',
)

/** 站点是否配置了生产模块：已加载启动读口时直接读已有的 bizhub_profile_pack.production 键；未连接启动读口时回落构建期路由配置。 */
export function hasProductionProfile(): boolean {
  if (erpnextBoot.value !== null) {
    const pack = erpnextBoot.value.bizhub_profile_pack as Record<string, unknown> | null
    return Boolean(pack?.production)
  }
  return BUILD_HAS_PRODUCTION
}

export function isGrowthModuleEnabled(): boolean {
  return hasProductionProfile() && canAccessPath('/mobile/production') && hasPermission('growth.read')
}

export function isProcessingModuleEnabled(): boolean {
  return hasProductionProfile() && canAccessPath('/mobile/production') && hasPermission('processing.read')
}

export function isProductionModuleEnabled(): boolean {
  return hasProductionProfile() && canAccessPath('/mobile/production')
}

/** 企业配置包里生长页那一段（由私有层下发到站点配置，经启动读口带来）。 */
export interface GrowthPageConfig {
  section: string
  activeStationSuffix: string
  elapsedDaysLabel: string
  workstationSystems: Record<string, string>
  liftSizeOrder: Record<string, string[]>
  liftStage: string
  /** 一轮开始、中途停下的动作词；不给用通用词。 */
  startStage: string
  stopStage: string
}

export function growthPageConfig(): GrowthPageConfig {
  const pack = (erpnextBoot.value?.bizhub_profile_pack || {}) as {
    productionPages?: { growth?: Partial<GrowthPageConfig> }
  }
  const growth = pack.productionPages?.growth || {}
  return {
    section: growth.section || PRODUCTION_PAGE_CONFIG.growthSection,
    activeStationSuffix: growth.activeStationSuffix || PRODUCTION_PAGE_CONFIG.activeStationSuffix,
    elapsedDaysLabel: growth.elapsedDaysLabel || PRODUCTION_PAGE_CONFIG.elapsedDaysLabel,
    workstationSystems: growth.workstationSystems || {},
    liftSizeOrder: growth.liftSizeOrder || {},
    liftStage: growth.liftStage || PRODUCTION_PAGE_CONFIG.liftStage,
    startStage: growth.startStage || PRODUCTION_PAGE_CONFIG.startStage,
    stopStage: growth.stopStage || PRODUCTION_PAGE_CONFIG.stopStage,
  }
}

/** 品类按企业配置里出现的先后排。 */
export function growthSystems(config = growthPageConfig()): string[] {
  return [...new Set(Object.values(config.workstationSystems))]
}

function company() {
  return erpnextBoot.value?.default_company || ''
}

export type BoardState = 'growing' | 'turnover' | 'pending' | 'idle' | 'anomaly'

export interface GrowthBoardRow {
  row_kind: 'station' | 'anomaly' | 'inferred' | 'received' | 'lift' | 'system_count'
  workstation: string
  system: string
  run: string | null
  crystal?: string
  state?: BoardState
  label?: string
  stage?: string
  stage_date?: string
  stage_order?: string[]
  growth_days?: number
  display_action?: string
  planned_start_date?: string
  code?: string
  kind?: string
  description?: string
  action?: string
  evidence?: string
  event_date?: string
  // 预计完工行（row_kind = lift）
  batch?: string | null
  run_size?: string | null
  display_month?: string
  actual?: boolean
  late?: boolean
  received?: boolean
  // 工作站行（row_kind = station）另带：下一步、工序序列；完工后靠入库交接的品类再带上一次完工的去向
  observed_stage?: string
  predicted_stage?: string | null
  stage_steps?: StageStep[]
  handoff_run?: string
  handoff_crystal?: string
  handoff_lift_date?: string
  handoff_inbound_date?: string | null
  handoff_weight_g?: number | null
  // 品类汇总行（row_kind = system_count）
  stage_count?: number
  receipt_count?: number
}

export interface StageStep {
  stage: string
  status: 'observed' | 'current' | 'overdue' | 'pending'
  status_label: string
  planned_start_date: string | null
  observed_date: string | null
  deviation_days: number | null
}

/** 工作站报表：每个工作站一行状态、当前异常、预计完工，都在一次报表里。
 * 这张报表用 ERPNext 自带的“预先算好的报表”：有算好的就用算好的；还没有就后台算，
 * 页面由 ReadBlock 说“正在算”，算好自动换上（和其他慢报表同一条路，见 documents.ts 的 useReport）。 */
export function useGrowthBoard() {
  type BoardResult = { result?: GrowthBoardRow[]; message?: string | null; prepared_report?: boolean }
  // 报表名和条件登记在视图目录（growth.overview 的来源 board，炉台明细页登记的是同一条），总管照同一份取数。
  return useViewSource<BoardResult | null>('growth.overview', 'board', () => ({}), {
    immediate: false,
    cacheKey: ['desktop-growth-board', company()],
  })
}

export interface Workstation {
  name: string
  workstation_name: string | null
  plant_floor: string | null
  workstation_type: string | null
  /** ERPNext 原生标签（逗号分隔），工作站上的“新设备”就在这里。 */
  _user_tags: string | null
}

/** 配置里列了设备型号的工作站。 */
export function useGrowthStations() {
  return useList<Workstation>({
    doctype: 'Workstation',
    fields: ['name', 'workstation_name', 'plant_floor', 'workstation_type', '_user_tags'],
    filters: () => ({ workstation_type: ['in', Object.keys(growthPageConfig().workstationSystems)], disabled: 0 }) as never,
    limit: 2000,
    immediate: false,
    cacheKey: ['desktop-growth-stations', company()],
  })
}

export function usePlantFloors() {
  return useList<{ name: string; floor_name: string | null }>({
    doctype: 'Plant Floor',
    fields: ['name', 'floor_name'],
    filters: () => ({ company: company() }) as never,
    limit: 500,
    immediate: false,
    cacheKey: ['desktop-plant-floors', company()],
  })
}

/** “车间 · 楼层”拆成车间和楼层；没写楼层就只有车间。 */
export function splitFloorName(name: string | null | undefined): { workshop: string; level: string } {
  const [workshop, level] = String(name || '').split(/[·・]/).map((part) => part.trim())
  return { workshop: workshop || '未分车间', level: level || '' }
}

export interface RunSizeRow {
  name: string
  workstation: string
  run_no: string | null
  run_size: string | null
  start_date: string | null
  crystal_system: string | null
}

/** 各工作站历次轮次（大小实物从哪一批起转换）。 */
export function useRunSizes() {
  return useList<RunSizeRow>({
    doctype: 'Production Run',
    fields: ['name', 'workstation', 'run_no', 'run_size', 'start_date', 'crystal_system'],
    // 计划和弃用草稿都不是实际轮次（弃用只留痕，#4589）。
    filters: { docstatus: ['<', 2], status: ['not in', ['计划', '已弃用']] } as never,
    orderBy: 'start_date asc, creation asc',
    limit: 10000,
    immediate: false,
    cacheKey: ['desktop-growth-run-sizes', company()],
  })
}

export interface AttentionRun {
  name: string
  workstation: string
  crystal_system: string
}

/** 挂着异常、关注待办的那几张生产轮次：炉型卡按轮次的品类分卡、按炉筛（#4059）。 */
export function useAttentionRuns(names: string[]) {
  return useList<AttentionRun>({
    doctype: 'Production Run',
    fields: ['name', 'workstation', 'crystal_system'],
    filters: { name: ['in', names] } as never,
    limit: names.length,
    cacheKey: ['desktop-growth-attention-runs', ...names],
  })
}

/** 生产轮次详情：扩展包读口 run_card 一次给齐卡头、关键数、这一轮的工序、本站历次记录。
 * 关键数只给“一轮对一块入库实物”的品类且已完工的轮次，重量是那次入库的克重；仍在生产中或不满足配置条件的轮次不显示。 */
export interface RunCardStage {
  name: string
  stage: string
  date: string
  operator: string | null
  remarks: string | null
  source_label: string
  source_message: string | null
}

export interface RunCardRun {
  run: string
  run_no: string | null
  this: boolean
  crystal: string | null
  melt: string | null
  lift: string | null
  days: number | null
  inbound_date: string | null
  weight_g: number | null
}

export interface RunCard {
  run: string
  workstation: string
  is_current: boolean
  system: string | null
  run_no: string | null
  run_size: string | null
  status: string
  crystal: string | null
  start_date: string | null
  end_date: string | null
  expected_lift_date: string | null
  forecast_basis: string | null
  floor: string | null
  current_stage: string | null
  key_numbers: { weight_g: number | null; growth_days: number | null; lift_date: string } | null
  stages: RunCardStage[]
  runs: RunCardRun[]
}

/** 只解释生产轮次上保存的预测。起点可能是本轮工序、上次完工或上次入库。 */
export function liftForecast(run: string, station: string, date: string, basis?: string | null): OriginForecastStatement {
  const parts = (basis || '').split(/[；;]/).map(part => humanRemarks(part.replace(/ERPNext\s*/g, ''))).filter(Boolean)
  const first = parts[0] || ''
  const anchor = /^(?:锚点[：:]\s*)?(\d{4}-\d{2}-\d{2})\s+(.+?)(?:起算，(.*)|$)/.exec(first)
  const estimate = parts.find(part => /^估算[：:]/.test(part))?.match(/估算[：:]\s*(\d+)\s*天/)
  const lines: OriginForecastStatement['lines'] = []
  let formula = parts.length ? '按原单登记的依据推算' : '原单只登记了预计日期'
  let note: string | undefined
  if (anchor) {
    const [, at, stage, plan] = anchor
    const interval = (Date.parse(date) - Date.parse(at!)) / 86400000
    const days = estimate ? Number(estimate[1]) : interval
    const sample = parts.find(part => part.startsWith('样本'))
    const source = plan || sample
    formula = `＝ ${stage} ${shortDate(at)} ＋ ${days} 天${source ? `（${source}）` : ''}`
    if (days !== interval) note = `原单预计日距起点 ${interval} 天，与登记的 ${days} 天不符。`
    lines.push({ key: 'anchor', at: at!, action: stage! })
  }
  for (const part of parts.slice(anchor ? 1 : 0)) {
    lines.push({ key: part, at: '', action: part })
  }
  lines.push({ key: 'run', at: '', action: `${station} ${PRODUCTION_PAGE_CONFIG.numberedStation} · 本轮记录`, voucher: { doctype: 'Production Run', name: run } })
  return { kind: 'forecast', label: `预计${growthConfig.value.liftStage}日`, result: shortDate(date), formula, note, lines }
}

export function useRunCard(name: string, url: string) {
  return useCall<RunCard, { run: string }>({
    url,
    method: 'GET',
    params: () => ({ run: name }),
    cacheKey: ['desktop-growth-run-card', name],
  })
}

export const growthConfig = computed(() => growthPageConfig())

/** 已完工：某一年的完工明细、按月分组和“完工批次是否已入库”的逐月核对，都由生长报表按年给（lift_output=年份）。 */
export interface LiftOutputRow {
  row_kind: 'summary' | 'lift' | 'reconciliation'
  month?: string
  summary?: Record<string, unknown>
  reconciliation_summary?: Record<string, unknown>
  [key: string]: unknown
}

export function useLiftOutput(year: Ref<number>) {
  // 这张报表平时用“预先算好的结果”，但定时任务只给工作站那种查法算；按年份查当场算（共用读报表入口的默认）。
  return useViewSource<{ result?: LiftOutputRow[]; message?: string | null }>('growth.completed', 'lifts', () => ({ year: year.value }), {
    immediate: false,
    cacheKey: ['desktop-growth-lift-output', company(), year.value],
  })
}

/** 把报表的行拼回老已完工页用的样子：{ summary, months: [{ month, label, count, items }], reconciliation: { summary, months } }。 */
export function liftOutputPayload(rows: LiftOutputRow[] | undefined) {
  if (!rows) return null
  const head = rows.find((row) => row.row_kind === 'summary')
  const months = new Map<string, Record<string, unknown>[]>()
  for (const row of rows) {
    if (row.row_kind !== 'lift' || !row.month) continue
    months.set(row.month, [...(months.get(row.month) || []), row])
  }
  return {
    summary: head?.summary || {},
    months: [...months.entries()].sort(([a], [b]) => b.localeCompare(a)).map(([month, items]) => ({
      month, label: `${month.slice(0, 4)}年${month.slice(5)}月`, count: items.length, items,
    })),
    reconciliation: {
      summary: head?.reconciliation_summary || {},
      months: rows.filter((row) => row.row_kind === 'reconciliation'),
    },
  }
}


/** 合格率：扩展包脚本报表 Growth Qualification（mode = options／overview／records／commission，算法都在报表里）。 */
export function useQualification(mode: 'options' | 'overview' | 'records' | 'commission', params: () => Record<string, unknown> = () => ({})) {
  return useViewSource<{ result?: Record<string, any>[]; message?: string | null }>('growth.qualification', mode, params, {
    immediate: false,
    cacheKey: ['desktop-growth-qualification', company(), mode, JSON.stringify(params())],
  })
}

/** 报表的筛选可选项（一行一个“字段＝值”）拼回老合格率页的下拉可选项。 */
export function qualificationOptions(rows: Record<string, any>[] | undefined) {
  const values = (field: string) => (rows || []).filter((row) => row.field === field).map((row) => row.value)
  return {
    years: values('output_year').map(Number),
    months: values('output_month').map(String),
    floors: values('floor_label').map(String),
    workshops: values('workshop_label').map(String),
    crystal_sizes: values('crystal_size').map(String),
    annual_rounds: values('annual_round_label').map(String),
    furnaces: values('furnace_no').map(Number),
    issue_count: Number(values('issue_count')[0] ?? 0),
    live_supplement_count: Number(values('live_supplement_count')[0] || 0),
  }
}

// 报表给的合格率是百分数（×100），老页面按小数用；这里换回小数。
function asFraction<T extends Record<string, any>>(row: T): T {
  return { ...row, qualification_rate: Number(row.qualification_rate || 0) / 100 }
}

const OVERVIEW_GROUPS: Record<string, string> = {
  output_month: 'by_month', floor_label: 'by_floor', workshop_label: 'by_workshop', crystal_size: 'by_crystal_size',
  annual_round_label: 'by_batch', batch_label: 'by_k_batch', period_id: 'by_period', furnace_no: 'by_furnace',
}

/** 报表“总览”模式的行（一行汇总＋各种分组）拼回老合格率页的 { summary, groups }。 */
export function qualificationOverview(rows: Record<string, any>[] | undefined) {
  if (!rows) return null
  const summary = asFraction(rows.find((row) => row.row_kind === 'summary') || {})
  const groups: Record<string, any[]> = Object.fromEntries([...Object.values(OVERVIEW_GROUPS), 'weight_distribution'].map((key) => [key, []]))
  for (const row of rows) {
    if (row.row_kind !== 'group') continue
    if (row.group === 'weight_band') {
      groups.weight_distribution!.push({ label: row.label, count: row.total_count, full: row.full_count, half: row.half_count,
        fail: row.fail_count, qualified_score: row.qualified_score, qualification_rate: Number(row.qualification_rate || 0) / 100 })
    } else if (OVERVIEW_GROUPS[row.group]) {
      groups[OVERVIEW_GROUPS[row.group]!]!.push(asFraction(row))
    }
  }
  return { summary, groups }
}

/** 参考表对账：保留每条原说明的完整文字。 */
export function qualificationCommission(rows: Record<string, any>[] | undefined, message?: string | null) {
  return {
    items: (rows || []).map((row) => ({ ...row, notes: row.note_items ?? (row.notes ? [String(row.notes)] : []) })),
    principle: '',
    source_note: message || '',
  }
}

export function useCrystalProcessingTasks(batch: string) {
  return useList<{
    name: string
    business_date: string
    spec?: string
    requirement_kind?: string
    target_thickness_mm?: number
    operation: string
    operator?: string
    remarks?: string
    source_detail?: string
    pickup_stock_entry?: string
    seed_quantity?: number
    seed_quantity_confirmed_date?: string
  }>({
    doctype: 'Processing Task',
    fields: ['name', 'business_date', 'spec', 'requirement_kind', 'target_thickness_mm', 'operation',
      'operator', 'remarks', 'source_detail', 'pickup_stock_entry', 'seed_quantity', 'seed_quantity_confirmed_date'],
    filters: { batch, docstatus: ['<', 2], voided: 0 },
    orderBy: 'business_date asc, creation asc, name asc',
    limit: 100, cacheKey: ['desktop-crystal-processing-tasks', batch],
  })
}
