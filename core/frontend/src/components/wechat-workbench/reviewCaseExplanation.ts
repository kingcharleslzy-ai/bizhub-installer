// 审核单的“Agent 亲写说明”（#1295 问题3，后端 #1296 的 case_explanation）与“详情”里的原始材料。
// 说明在后台补写，可能还没有：没有时返回 null，页面照旧用模板文字，不能留白。
// 风险码、原始读数只给“详情”折叠区用，主显示不出现。

export type ReviewCaseExplanation = {
  text: string
  seen: string
  mismatch: string
  checked: string
  recommendation: string
  decisionNeeded: string
}

export type ReviewCaseRead = { label: string; value: string }
export type ReviewCaseRisk = { code: string; fieldLabel: string; current: string; reads: ReviewCaseRead[] }

function text(value: unknown) {
  return typeof value === 'string' ? value.trim() : ''
}

function parseObject(raw: unknown): Record<string, any> | null {
  if (raw && typeof raw === 'object' && !Array.isArray(raw)) return raw as Record<string, any>
  if (typeof raw !== 'string' || !raw.trim()) return null
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null
  } catch {
    return null
  }
}

/** 审核单上的说明：先看接口直接给的 case_explanation，再看审核单原始载荷里的同名字段。 */
export function reviewCaseExplanation(review: any): ReviewCaseExplanation | null {
  if (!review || typeof review !== 'object') return null
  // 正式风险已给出新客户问题与建议名时，展示该动作，避免补写说明丢掉可回答的信息。
  const customerRisk = reviewRisks(review).find((risk) =>
    risk?.field === 'customer_name' && risk?.observed_value?.kind === 'possible_new_customer')
  const customerAction = text(customerRisk?.required_action_zh) || text(customerRisk?.minimum_human_action_zh)
  const candidates = [
    review.case_explanation,
    parseObject(review.suggested_data_json)?.case_explanation,
    parseObject(review.final_data_json)?.case_explanation,
  ]
  for (const candidate of candidates) {
    const raw = parseObject(candidate)
    const main = text(raw?.text_zh)
    if (!raw || !main) continue
    return {
      text: main,
      seen: text(raw.seen_zh),
      mismatch: text(raw.mismatch_zh),
      checked: text(raw.checked_zh),
      recommendation: text(raw.recommendation_zh),
      decisionNeeded: customerAction || text(raw.decision_needed_zh),
    }
  }
  return null
}

// 原始读数的人话名称：不出现主读/盲读/复读这类内部用词。
const READ_LABELS: Array<[string, string]> = [
  ['primary', '第一次读'],
  ['blind', '看原图再读'],
  ['reread', '再读一遍'],
  ['recheck', '再读一遍'],
  ['source_original', '原文'],
  ['corrected', '纠正后'],
  ['compiled', '整理后'],
  ['ledger_candidates', '库存里的候选'],
]

function readValue(value: unknown): string {
  if (value === null || value === undefined || value === '') return ''
  if (Array.isArray(value)) return value.map(readValue).filter(Boolean).join('、')
  if (typeof value === 'object') return Object.entries(value).map(([key, item]) => {
    const shown = readValue(item)
    return shown ? `${key}：${shown}` : ''
  }).filter(Boolean).join('；')
  return String(value).trim()
}

export function plainReadText(value: unknown) {
  return String(value ?? '').trim()
    .replace(/^【[^】]*】\s*/, '')
    .replace(/独立盲读|盲读/g, '看原图再读')
    .replace(/主读/g, '第一次读')
    .replace(/复读/g, '再读一遍')
}

function reviewRisks(review: any): any[] {
  // Match the review editor: formal risk evidence supersedes the old inference suggestion.
  const canonical = parseObject(review?.canonical_data_json)?._business_agent_review_v2
  if (Array.isArray(canonical?.risks)) return canonical.risks
  const raw = parseObject(review?.suggested_data_json)
  if (Array.isArray(raw?.risks)) return raw.risks
  return []
}

/** “详情”里的逐项材料：哪一格、当时读成什么、各次读数与库存候选、异常代码。 */
export function reviewCaseRisks(review: any): ReviewCaseRisk[] {
  return reviewRisks(review)
    .filter((risk) => risk && typeof risk === 'object')
    .map((risk) => {
      const observed = risk.observed_value && typeof risk.observed_value === 'object' ? risk.observed_value : {}
      const labels = [...READ_LABELS, ...Object.keys(observed)
        .filter(key => !READ_LABELS.some(([known]) => known === key) && !/(?:_status|_code)$/.test(key))
        .map(key => [key, key] as [string, string])]
      const reads = labels
        .map(([key, label]) => ({ label, value: readValue(observed[key]) }))
        .filter((read) => read.value)
      return {
        code: text(risk.code),
        fieldLabel: text(risk.field_label_zh),
        current: plainReadText(risk.current_value_zh),
        reads,
      }
    })
    .filter((risk) => risk.code || risk.current || risk.reads.length)
}

/** Identical audit notes in the source detail, decision card and review editor. */
export function reviewCaseAuditNotes(review: any): string[] {
  return [...new Set(reviewRisks(review).map(risk => text(risk?.audit_note_zh)).filter(Boolean))]
}

const warnedStopReasons = new Set<string>()

/** 只展示正式中文停因；未知内部码留在告警里，不交给用户猜。 */
export function reviewCaseStopReasons(review: any, fallbacks: unknown[] = []): string[] {
  const risks = reviewRisks(review)
  const candidates = risks.length
    ? risks.map(risk => risk?.why_not_closed_zh || risk?.reason_zh || risk?.code)
    : fallbacks
  return [...new Set(candidates.map(value => {
    const reason = plainReadText(value)
    if (!reason) return ''
    if (/[\u4e00-\u9fff]/.test(reason) && !/[a-z]+_[a-z_]+|\b[a-z]+:[a-z_]+/i.test(reason)) return reason
    if (!warnedStopReasons.has(reason)) {
      warnedStopReasons.add(reason)
      console.warn('待办停下原因缺少中文说明', reason)
    }
    return '这条记录还有信息需要核对，请查看原始材料后确认。'
  }).filter(Boolean))]
}

type OptionLike = { option_id: string; value?: unknown; recommended?: boolean }

/**
 * 决定按钮的推荐项：后端已标的为准；没标时，系统建议里恰好点到一个选项的值，就把它当推荐。
 * 返回推荐项的 option_id（没有返回空串）。
 */
export function recommendedOptionId(options: OptionLike[], recommendation: string): string {
  const flagged = options.find((option) => option.recommended)
  if (flagged) return flagged.option_id
  const advice = recommendation.trim()
  if (!advice) return ''
  const matches = options.filter((option) => {
    const value = readValue(option.value)
    if (value.length < 2) return false
    // 整词匹配：K17-16 不能算点到 K17-168。
    const escaped = value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
    return new RegExp(`(?<![A-Za-z0-9.-])${escaped}(?![A-Za-z0-9.])`).test(advice)
  })
  return matches.length === 1 ? matches[0]!.option_id : ''
}

/** 推荐项排第一，其余保持原顺序。 */
export function recommendedFirst<T extends OptionLike>(options: T[], recommendedId: string): T[] {
  if (!recommendedId) return options
  const picked = options.filter((option) => option.option_id === recommendedId)
  return picked.length ? [...picked, ...options.filter((option) => option.option_id !== recommendedId)] : options
}
