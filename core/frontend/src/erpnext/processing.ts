// 加工各页直读 ERPNext：按月、出片规律都是扩展包脚本报表（Processing Monthly、Processing Yield，#2728），
// 领料、切出、成品怎么认、一个月一个规格取哪一路成品数都在报表里定，页面只摆。
import { type Ref } from 'vue'
import { erpnextBoot } from './session'
import { useViewSource, type ReportReply } from './documents'

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

// 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
function useMonthlyReport<T>(sourceId: string, params: () => Record<string, unknown>, key: string) {
  return useViewSource<ReportReply<T>>('processing.monthly', sourceId, params, {
    immediate: false,
    cacheKey: [key, company()],
  })
}

export interface ProcessingMonthRow {
  month: string
  pickup_count: number
  cut_quantity: number
  quantity: number
  /** 切种子条数（按确认日归月，正式产出但不是规格成品片）。 */
  seed_quantity: number
  main_specs: string
}

export interface ProcessingSpecRow {
  month: string
  spec: string
  cut_quantity: number
  quantity: number
}

export interface ProcessingDayRow {
  business_date: string
  cut_quantity: number | null
  quantity: number | null
  has_report: 'True' | 'False'
}

/** 按月：一年里每月的领料块数、切出片数、成品片数和主要切出规格。 */
export function useProcessingMonths(year: Ref<number>) {
  return useMonthlyReport<ProcessingMonthRow>('months', () => ({ year: year.value }), 'desktop-processing-months')
}

/** 按月×规格：一年里每月各规格的切出和成品（报表 mode=specs，一次给全年）。 */
export function useProcessingSpecs(year: Ref<number>) {
  return useMonthlyReport<ProcessingSpecRow>('specs', () => ({ year: year.value }), 'desktop-processing-specs')
}

/** 某月某规格逐日：每天切出、成品，成品没报的日子标出来。 */
export function useProcessingDays(month: Ref<string>, spec: Ref<string>) {
  return useMonthlyReport<ProcessingDayRow>('days', () => ({ month: month.value, spec: spec.value }), 'desktop-processing-days')
}

export interface ProcessingYieldRow {
  spec: string
  weight_bucket: string
  sample_count: number
  avg_weight_g: number
  avg_quantity: number
  median_quantity: number
  min_quantity: number
  max_quantity: number
  avg_pieces_per_100g: number
  confidence: 'high' | 'medium' | 'low' | 'none'
  sample_crystal_ids: string[]
}

/** 出片规律：一年里已切完样本按规格、重量段的出片（样本怎么挑、怎么分段、置信度都在报表 Processing Yield 里）。 */
export function useProcessingYield(year: Ref<number>) {
  return useViewSource<ReportReply<ProcessingYieldRow>>('processing.yield', 'stats', () => ({ year: year.value }), {
    immediate: false,
    cacheKey: ['desktop-processing-yield', company()],
  })
}
