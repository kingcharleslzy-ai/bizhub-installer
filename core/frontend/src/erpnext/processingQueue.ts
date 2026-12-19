// 在制实物直读 ERPNext：扩展包报表 Processing Yield 的 queue 查法给今年每次领料一行（一件物料一个领料周期），
// 带最近一道工序（加工任务）、走到第几个进度点、完没完结和正式数量（产出凭证的数量或已登记的完工条数）、没完结的产出预估；
// 这些都是报表按企业配置算的，页面只摆。
import { PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { erpnextBoot } from './session'
import { useViewSource, type ReportReply } from './documents'

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

export interface ProcessingQueueRow {
  crystal: string
  batch: string
  pickup_date: string
  weight_g: number | null
  spec: string
  operation: string | null
  operation_date: string | null
  /** 进度点序号（企业配置的真实工序顺序）；-1 是认不出的工序词，页面照原词显示。 */
  stage_index: number
  /** 已完结：有产出凭证或已登记完工条数（同一个口径，报表定）。 */
  completed: 0 | 1
  /** 正式数量（片或条，看 unit）；没完结为 null。 */
  quantity: number | null
  unit: '片' | '条' | null
  seed_quantity: number
  finished_date: string | null
  predicted_quantity?: number
  prediction_basis?: string
  prediction_samples?: number
  reference_doctype: string
  reference_name: string
  /** 挂了这张领料凭证的最近一道工序单号（没工序、或工序没挂凭证为 null）；页面补录切种子条数按它打开统一更正入口。 */
  task: string | null
}

/** 进度点的名字（企业配置 productionStatistics.processing.stages，报表认工序用的同一份）。 */
export function processingStages(): string[] {
  const pack = (erpnextBoot.value?.bizhub_profile_pack || {}) as {
    productionStatistics?: { processing?: { stages?: string[] } }
  }
  return pack.productionStatistics?.processing?.stages || []
}

/** 手机生产页加工段的叫法（企业配置 productionPages.processing；回退企业/通用 pageConfig）。 */
export interface ProcessingPageTerms {
  section?: string
  /** 在制的那一件叫什么。 */
  batchLabel?: string
  /** 这一件的量词。 */
  batchMeasure?: string
  /** 计数单位。 */
  pieceUnit?: string
  /** 在制的说法。 */
  inProcessWord?: string
  /** 投入重量一栏的名字。 */
  inputWeightLabel?: string
  pickupLabel?: string
  monthlyPickupLabel?: string
  outputLabel?: string
  monthlyOutputLabel?: string
  predictedOutputLabel?: string
  outputUnit?: string
  targetSpecLabel?: string
}

export function processingPageTerms(): Required<ProcessingPageTerms> {
  const pack = (erpnextBoot.value?.bizhub_profile_pack || {}) as {
    productionPages?: { processing?: ProcessingPageTerms }
  }
  const terms = pack.productionPages?.processing || {}
  return {
    section: terms.section || PRODUCTION_PAGE_CONFIG.processingSection,
    batchLabel: terms.batchLabel || PRODUCTION_PAGE_CONFIG.batchLabel,
    batchMeasure: terms.batchMeasure || PRODUCTION_PAGE_CONFIG.batchMeasure,
    pieceUnit: terms.pieceUnit || PRODUCTION_PAGE_CONFIG.pieceUnit,
    inProcessWord: terms.inProcessWord || PRODUCTION_PAGE_CONFIG.inProcessWord,
    inputWeightLabel: terms.inputWeightLabel || PRODUCTION_PAGE_CONFIG.inputWeightLabel,
    pickupLabel: terms.pickupLabel || PRODUCTION_PAGE_CONFIG.pickupLabel,
    monthlyPickupLabel: terms.monthlyPickupLabel || PRODUCTION_PAGE_CONFIG.monthlyPickupLabel,
    outputLabel: terms.outputLabel || PRODUCTION_PAGE_CONFIG.outputLabel,
    monthlyOutputLabel: terms.monthlyOutputLabel || PRODUCTION_PAGE_CONFIG.monthlyOutputLabel,
    predictedOutputLabel: terms.predictedOutputLabel || PRODUCTION_PAGE_CONFIG.predictedOutputLabel,
    outputUnit: terms.outputUnit || PRODUCTION_PAGE_CONFIG.outputUnit,
    targetSpecLabel: terms.targetSpecLabel || PRODUCTION_PAGE_CONFIG.targetSpecLabel,
  }
}

export function useProcessingQueue() {
  // 报表名和条件登记在视图目录（processing.overview 的来源 queue），总管照同一份取数。
  return useViewSource<ReportReply<ProcessingQueueRow> | null>('processing.overview', 'queue', () => ({}), {
    immediate: false,
    cacheKey: ['desktop-processing-queue', company()],
  })
}
