import { OBJECT_PROFILE_LABELS, MESSAGE_SOURCE_CONFIG, PROCESSING_REVIEW_LABELS, SALES_DISPLAY_CONFIG, SUBCONTRACT_REVIEW_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { formatHumanText } from '../../utils/businessText'

export const WORKBENCH_GROUPS = MESSAGE_SOURCE_CONFIG.wechatGroups
const sliceCountLabel = SALES_DISPLAY_CONFIG.reasonLabels.processing_slice_count || '切片计数'

export const WORKBENCH_STATUS_OPTIONS = [
  { value: 'pending', label: '待处理' },
  { value: 'done', label: '已完成' },
]

export const REVIEW_TYPE_LABELS: Record<string, string> = {
  office_daily_report: '办公室日报原图',
  growth_daily_log: SALES_DISPLAY_CONFIG.reasonLabels.growth_daily_log || '生产日志',
  growth_crystal_prep: SALES_DISPLAY_CONFIG.reasonLabels.growth_crystal_prep || '生产入库图',
  procurement_batch: '采购批次',
  procurement_payment_evidence: '采购付款凭证',
  sales_batch: '销售批次',
  sales_payment: '客户回款',
  sales_return_inbound: '销售退货入库',
  coating_outbound_processing: SALES_DISPLAY_CONFIG.reasonLabels.coating_outbound_processing || '外协加工',
  ...SUBCONTRACT_REVIEW_LABELS,
  no_sales: '未销售',
  processing_pickup: '加工领料批次',
  processing_slice_count: sliceCountLabel,
  ...PROCESSING_REVIEW_LABELS,
  processing_tasks: '加工任务',
  finished_product: '成品记录',
  correction_note: '修正说明',
  business_agent_review_context: '待确认事项的补充证据',
  return_dispatch: '退货发出',
  source_recall: '来源补充说明',
  processing_image: '加工图片',
  processing_image_unknown: '加工图片未知',
  sales_image: '销售图片',
  crystal_pickup: '领取下发',
  unknown: '未分类',
  json: '原始数据兜底',
}

const ENGLISH_REASON_LABELS: Record<string, string> = {
  agent_missing_output: '自动识别还没返回正式结果，建议先人工确认再提交。',
  posthoc_correction: '这条消息疑似修正前序识别或人工登记结果，不作为新业务直接入库。',
  purpose_context_conflict: '同簇文字和图片用途存在冲突，请按原图确认业务类型。',
  id_not_in_pickup_records: '批次编号未命中正式加工领料库，请核对是否识别错批次。',
  slice_count_active_reference_conflict: `${sliceCountLabel}批次号与未完结领料或近期工序参考冲突，请核对原图编号。`,
  slice_count_uncertain_digit: `${sliceCountLabel}图片存在未确认数字，请复核图面片数。`,
}

const ENGLISH_REASON_TOKEN_LABELS: Record<string, string> = {
  agent: '自动识别',
  missing: '缺少',
  output: '结果',
  unknown: '未识别',
  image: '图片',
  review: '复核',
  processing: '加工',
  growth: '生长',
  sales: '销售',
  procurement: '采购',
  task: '任务',
  tasks: '任务',
  pickup: '领料',
  count: '计数',
  draft: '草稿',
  manual: '人工',
  confirm: '确认',
  failed: '失败',
  failure: '失败',
  parse: '解析',
  parsed: '已解析',
  ocr: '识别结果',
  low: '偏低',
  confidence: '置信度',
  final: '最终',
  data: '数据',
  date: '日期',
  batch: '批次',
  type: '类型',
  match: '匹配',
  mismatch: '不一致',
  invalid: '无效',
  blocked: '阻断',
  block: '阻断',
  apply: '入库',
  live: '正式写库',
  crystal: OBJECT_PROFILE_LABELS.object,
  id: '编号',
  empty: '为空',
  incomplete: '不完整',
  unclear: '不清晰',
  sender: '发送人',
  content: '正文',
}

export const WORKBENCH_STATUS_META: Record<string, { label: string; tone: string }> = {
  pending: { label: '待处理', tone: 'orange' },
  review_pending: { label: '待处理', tone: 'orange' },
  agent_draft_pending: { label: '待处理', tone: 'orange' },
  machine_failed: { label: 'Agent 技术故障', tone: 'red' },
  done: { label: '已完成', tone: 'green' },
}

export const PARSE_STATUS_META: Record<string, { label: string; tone: string }> = {
  pending: { label: '待解析', tone: 'orange' },
  agent_pending: { label: '等待日审', tone: 'orange' },
  parsed: { label: '已解析', tone: 'green' },
  failed: { label: '失败', tone: 'red' },
  semantic_quarantined: { label: '技术故障已隔离', tone: 'red' },
  pending_review: { label: '待确认', tone: 'blue' },
  reviewed: { label: '已确认', tone: 'gray' },
  skipped: { label: '已跳过', tone: 'gray' },
  imported: { label: '已入库', tone: 'green' },
  review_failed: { label: '入库失败', tone: 'red' },
}

export const REVIEW_STATUS_META: Record<string, { label: string; tone: string }> = {
  pending: { label: '待处理', tone: 'orange' },
  approved: { label: '已确认', tone: 'green' },
  rejected: { label: '已跳过', tone: 'gray' },
  retracted: { label: '已撤回', tone: 'red' },
  modified: { label: '人工修改', tone: 'blue' },
  review_failed: { label: '入库失败', tone: 'red' },
}

const FINAL_TYPE_KEYS = [
  'office_daily_report', 'growth_daily_log', 'growth_crystal_prep', 'procurement_batch',
  'sales_batch', 'sales_payment', 'sales_return_inbound', 'coating_outbound_processing',
  ...Object.keys(SUBCONTRACT_REVIEW_LABELS), 'no_sales', 'processing_pickup',
  'processing_slice_count', ...Object.keys(PROCESSING_REVIEW_LABELS), 'processing_tasks',
  'finished_product', 'correction_note',
] as const

const CREATE_REVIEW_TYPE_KEYS = [
  'office_daily_report', 'growth_daily_log', 'growth_crystal_prep', 'procurement_batch',
  'sales_batch', 'sales_payment', 'sales_return_inbound', 'coating_outbound_processing',
  ...Object.keys(SUBCONTRACT_REVIEW_LABELS), 'no_sales', 'processing_image',
  'processing_image_unknown', 'sales_image', 'crystal_pickup', 'unknown', 'processing_pickup',
  'processing_slice_count', ...Object.keys(PROCESSING_REVIEW_LABELS), 'processing_tasks',
  'finished_product', 'correction_note',
] as const

export const FINAL_TYPE_OPTIONS = FINAL_TYPE_KEYS.map(value => ({ value, label: REVIEW_TYPE_LABELS[value] || value }))
export const CREATE_REVIEW_TYPE_OPTIONS = CREATE_REVIEW_TYPE_KEYS.map(value => ({ value, label: REVIEW_TYPE_LABELS[value] || value }))

export function parseJsonSafe(raw?: string | null): any | null {
  if (!raw) return null
  try {
    return JSON.parse(raw)
  } catch {
    return null
  }
}

export function formatJson(raw?: string | null): string {
  if (!raw) return ''
  const parsed = parseJsonSafe(raw)
  return parsed ? JSON.stringify(parsed, null, 2) : String(raw)
}

export function displayDateTime(raw?: string | null): string {
  if (!raw) return '-'
  return String(raw).slice(0, 16).replace('T', ' ')
}

export function displayMessageSummary(message: any): string {
  if (!message) return ''
  if (message.msg_type === 'image') return '图片消息'
  const content = String(message.content || '').trim()
  return content || '-'
}

export function displayReviewType(review: any): string {
  const key = String(review?.final_type || review?.suggested_final_type || review?.suggested_type || review?.editor_type || '').trim()
  return REVIEW_TYPE_LABELS[key] || key || '待确认'
}

export function displayReviewDate(review: any): string {
  const parsed = parseJsonSafe(review?.canonical_data_json || review?.final_data_json || review?.suggested_data_json) || {}
  return parsed.business_date || parsed.event_date || parsed.wechat_date || parsed.date || parsed.date_hint || '-'
}

export function hasChineseText(raw?: string | null): boolean {
  return /[\u3400-\u9fff]/.test(String(raw || ''))
}

function humanizeEnglishReason(raw: string): string {
  const tokens = raw
    .split(/[^A-Za-z0-9]+/)
    .map((item) => item.trim().toLowerCase())
    .filter(Boolean)

  if (!tokens.length) return ''

  const translated = tokens.map((token) => ENGLISH_REASON_TOKEN_LABELS[token] || token.toUpperCase())
  return translated.join(' ')
}

export function normalizeAgentSuggestion(raw?: string | null, prefix = '自动识别建议人工确认'): string {
  const text = String(raw || '').trim()
  if (!text) return ''
  if (hasChineseText(text)) return formatHumanText(text)
  if (ENGLISH_REASON_LABELS[text]) return ENGLISH_REASON_LABELS[text]

  const humanized = humanizeEnglishReason(text)
  if (humanized) {
    return `${prefix}：${humanized}，请结合原消息和机器草稿复核。`
  }
  return `${prefix}：当前机器原因未中文化，请结合原消息和机器草稿复核。`
}

export function normalizeAgentSuggestionList(items: Array<string | null | undefined>, prefix = '自动识别建议人工确认'): string[] {
  const result: string[] = []
  const seen = new Set<string>()
  for (const item of items) {
    const text = normalizeAgentSuggestion(item, prefix)
    if (!text || seen.has(text)) continue
    seen.add(text)
    result.push(text)
  }
  return result
}

export function getBadgeTone(meta?: { tone?: string } | null): string {
  return meta?.tone || 'gray'
}

export function hasAiCorrectedFields(review: any): boolean {
  const aiReview = parseJsonSafe(review?.canonical_data_json || review?.suggested_data_json)?._ai_review
  return !!(aiReview?.corrected_fields && Object.keys(aiReview.corrected_fields).length)
}

function setDeepValue(target: any, path: string, value: any) {
  const tokens = path.split('.').filter(Boolean)
  if (!tokens.length) return
  let cursor = target
  for (let index = 0; index < tokens.length - 1; index += 1) {
    const token = tokens[index]!
    const nextToken = tokens[index + 1]!
    const normalizedToken: string | number = /^\d+$/.test(token) ? Number(token) : token
    if (cursor[normalizedToken] == null) {
      cursor[normalizedToken] = /^\d+$/.test(nextToken) ? [] : {}
    }
    cursor = cursor[normalizedToken]
  }
  const lastToken = tokens[tokens.length - 1]!
  cursor[/^\d+$/.test(lastToken) ? Number(lastToken) : lastToken] = value
}

export function buildAiCorrectedJson(review: any): string | null {
  const parsed = parseJsonSafe(review?.canonical_data_json || review?.suggested_data_json)
  const aiReview = parsed?._ai_review
  if (!parsed || !aiReview?.corrected_fields || !Object.keys(aiReview.corrected_fields).length) {
    return null
  }
  const next = JSON.parse(JSON.stringify(parsed))
  for (const [key, value] of Object.entries(aiReview.corrected_fields)) {
    if (key.includes('.')) {
      setDeepValue(next, key, value)
    } else {
      next[key] = value
    }
  }
  return JSON.stringify(next, null, 2)
}

export function formatAiIssue(issue: any): string {
  const reason = normalizeAgentSuggestion(issue?.reason || '待人工确认', '系统提示')
  const original = String(issue?.original || '').trim()
  const suggested = String(issue?.suggested || '').trim()
  return [original ? `原值 ${original}` : '', suggested ? `建议 ${suggested}` : '', reason]
    .filter(Boolean)
    .join('；')
}

export function reviewAiSummary(review: any): string | null {
  const aiReview = parseJsonSafe(review?.canonical_data_json || review?.suggested_data_json)?._ai_review
  if (!aiReview) return null
  const decision = {
    accept_observation: '建议保留观测',
    reject_ocr: '建议按识别错误处理',
    needs_manual_confirm: '建议继续人工确认',
  }[String(aiReview.decision || '')]
  const applyRecommendation = {
    write_stage_events_only: '先保留观测，暂缓正式归档',
    block_apply: '先暂停提交',
    needs_manual_confirm: '继续人工确认',
  }[String(aiReview.apply_recommendation || '')]
  return [decision, applyRecommendation].filter(Boolean).join('；') || null
}

export function cloneJson(value: any): any {
  return value == null ? value : JSON.parse(JSON.stringify(value))
}

// 审核“要你确认的那一格”：后端 _business_agent_review_v2.minimum_edit_fields 给的是载荷路径
// （items[4].weight_g、entries[2].stage、supplier_name），各编辑器按同一路径问这一个函数。
export function normalizeReviewFieldPath(path: unknown): string {
  return String(path ?? '')
    .replace(/\s+/g, '')
    .replace(/^\$\.?/, '')
    .replace(/\.(\d+)(?=\.|\[|$)/g, '[$1]')
}

export function reviewConfirmFieldSet(fields: unknown): Set<string> {
  return new Set((Array.isArray(fields) ? fields : []).map(normalizeReviewFieldPath).filter(Boolean))
}

/** 任一候选路径被点名即需要标“请确认”（同一格在不同载荷形状下可能有多个路径名）。 */
export function reviewFieldNeedsConfirm(fieldSet: Set<string>, paths: string[]): boolean {
  if (!fieldSet.size) return false
  return paths.some((path) => fieldSet.has(normalizeReviewFieldPath(path)))
}

/** 原因主句“<标题>：<细节>”拆成两层；去掉旧格式的“【读不清】”类前缀，没有“：”时整句当标题。 */
export function splitReviewReason(raw: unknown): { title: string; detail: string } {
  const text = String(raw ?? '').trim().replace(/^(?:\s*【[^】]*】\s*)+/, '').trim()
  const cut = text.indexOf('：')
  if (cut <= 0) return { title: text, detail: '' }
  return { title: text.slice(0, cut).trim(), detail: text.slice(cut + 1).trim() }
}
