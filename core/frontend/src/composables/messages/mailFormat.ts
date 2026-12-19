import { MAIL_CANDIDATE_LABELS, MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
export const SUMMARY_PAGE_SIZE = 1
export const MAIL_PAGE_SIZE = 40

export type MailReviewSubmitStatus = 'approved' | 'applied' | 'skipped' | 'rejected'

export const mailCustomerOptions = [
  { value: MESSAGE_SOURCE_CONFIG.mail.key, label: MESSAGE_SOURCE_CONFIG.mail.label },
]

export const mailStatusOptions = [
  { value: 'pending', label: '待处理' },
  { value: 'needs_review', label: '需入库确认' },
  { value: 'agent_processed', label: '待阅读提示' },
  { value: 'failed', label: '失败' },
  { value: 'approved', label: '已确认' },
  { value: 'applied', label: '已入账' },
  { value: 'skipped', label: '已跳过' },
  { value: 'rejected', label: '已排除' },
  { value: 'done', label: '已完成' },
  { value: 'all', label: '全部' },
]

export const mailClassificationLabels: Record<string, string> = {
  quality_reject: '拒收/扣重',
  po_order: 'PO订单',
  customer_statement: '客户对账来件',
  statement_confirmation: '客户对账来件',
  invoice: '开票邮件',
  business_note: '业务邮件',
  unknown: '待判断',
  not_relevant: '非业务邮件',
}

const SHANGHAI_MINUTE = new Intl.DateTimeFormat('sv-SE', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })

// 带时区的时间换成北京时间显示；不带时区的原样截到分钟（微信时间存的就是北京时间）。
export function formatMailDate(raw?: string | null) {
  if (!raw) return '-'
  const text = String(raw).trim()
  if (/(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(text)) {
    const parsed = new Date(text)
    if (!Number.isNaN(parsed.getTime())) return SHANGHAI_MINUTE.format(parsed)
  }
  return text.slice(0, 16).replace('T', ' ')
}

export function mailStatusText(value?: string | null) {
  const text = String(value || '').trim()
  const labels: Record<string, string> = {
    needs_review: '待处理',
    pending: '待处理',
    agent_processed: '待阅读',
    failed: '处理失败',
    approved: '已确认',
    applied: '已应用',
    skipped: '已跳过',
    rejected: '已排除',
  }
  return labels[text] || text || '-'
}

export function mailClassText(value?: string | null) {
  const text = String(value || '').trim()
  return mailClassificationLabels[text] || text || '待判断'
}

export function businessLinkTypeText(value?: string | null) {
  const text = String(value || '').trim()
  return MAIL_CANDIDATE_LABELS[text] || text || '业务候选'
}

export function businessLinkStatusText(value?: string | null) {
  const text = String(value || '').trim()
  const labels: Record<string, string> = {
    candidate: '待人工确认',
    approved: '已确认',
    applied: '已入账',
    skipped: '已跳过',
    rejected: '已排除',
  }
  return labels[text] || text || '-'
}

export function parsedBusinessPayload(link: any) {
  const raw = String(link?.payload_json || '').trim()
  if (!raw) return {}
  try {
    const parsed = JSON.parse(raw)
    return parsed && typeof parsed === 'object' ? parsed : {}
  } catch {
    return {}
  }
}

export function businessLinkSubtitle(link: any) {
  const payload = parsedBusinessPayload(link)
  const parts = [
    payload.received ? formatMailDate(payload.received) : '',
    payload.attachment_name || '',
    payload.evidence_type || '',
  ].filter(Boolean)
  return parts.join(' · ') || '邮件正文候选'
}

export function businessLinkReason(link: any) {
  const payload = parsedBusinessPayload(link)
  const candidate = payload.agent_candidate && typeof payload.agent_candidate === 'object' ? payload.agent_candidate : {}
  return candidate.ai_advice_zh
    || candidate.business_summary_zh
    || candidate.human_review_hint_zh
    || candidate.suggested_action_zh
    || payload.action_hint
    || payload.agent_summary
    || `需要人工判断是否进入${MESSAGE_SOURCE_CONFIG.mail.evidenceLabel}链路。`
}

export function mailSender(message: any) {
  if (message?.display_sender) return message.display_sender
  const name = String(message?.from_name || '').trim()
  const email = String(message?.from_email || '').trim()
  if (name && email && name !== email) return `${name} <${email}>`
  return name || email || '未知发件人'
}

export function mailThreadLabel(message: any) {
  const count = Number(message?.thread_group_count || 0)
  if (!Number.isFinite(count) || count <= 1) return ''
  const attachments = Number(message?.thread_group_attachment_count || 0)
  return `同会话 ${count} 封 · ${attachments} 个附件`
}

export function mailDirectionText(message: any) {
  const direction = String(message?.mail_direction || '')
  if (direction === 'outgoing_self') return '我方发出'
  if (direction || message?.from_email || message?.source_label) return '对方来信'
  return '方向待确认'
}

export function attachmentLabel(attachment: any) {
  return attachment?.attachment_name || `附件 ${attachment?.id || ''}`.trim()
}

export function isPreviewableMailAttachment(attachment: any) {
  const contentType = String(attachment?.content_type || '').toLowerCase()
  const name = String(attachment?.attachment_name || '').toLowerCase()
  return contentType.startsWith('image/') || /\.(png|jpe?g|webp|gif|bmp)$/i.test(name)
}

export function parsedAgentSuggestion(message: any) {
  const raw = String(message?.agent_suggestion_json || '').trim()
  if (!raw) return null
  try {
    return JSON.parse(raw)
  } catch {
    return null
  }
}

export function latestMailFinalData(message: any) {
  const decisions = Array.isArray(message?.review_decisions) ? message.review_decisions : []
  return decisions
    .filter((item: any) => String(item?.final_data_json || '').trim())
    .sort((a: any, b: any) => {
      const left = Date.parse(String(a?.reviewed_at || a?.created_at || '')) || 0
      const right = Date.parse(String(b?.reviewed_at || b?.created_at || '')) || 0
      return right - left
    })[0]?.final_data_json || null
}

export function mailStructuredDraftSource(message: any) {
  const canonical = String(message?.canonical_data_json || '').trim()
  if (canonical) return canonical
  return latestMailFinalData(message) || parsedAgentSuggestion(message)
}

export function agentSuggestionText(message: any) {
  const failure = message?.canonical_projection?.detail?.technical_failure_detail
  if (failure && typeof failure === 'object') {
    return `${failure.category || 'runtime_failure'}：${failure.reason || 'Agent 技术故障'}。该邮件已隔离，未作为正常完成或业务 Review。`
  }
  return message?.presentation?.ai_advice || message?.agent_summary || '请查看原文和附件，确认是否需要后续业务处理。'
}

export function agentSectionKey(section: any, index: string | number) {
  return `${section?.type || 'section'}-${section?.title || index}-${index}`
}

export function compactText(value: any) {
  return String(value ?? '').replace(/\s+/g, ' ').trim()
}

export function mailImportantCards(section: any) {
  const cards = Array.isArray(section?.cards) ? section.cards : []
  if (!cards.length) return []
  const type = String(section?.type || '')
  const priority: Record<string, string[]> = {
    customer_statement_summary: ['客户可开票', '已收未确认', '客户口径合计'],
    customer_statement_candidate: ['识别重量', '识别 PO', '识别 NUM'],
    quality_reject_candidate: ['产品判断', '候选扣重', '扣重依据', '证据缺口', '识别 PO', '识别 NUM', '附件数量'],
    po_order_plan: ['PO', '产品', '订单总重', '排期总重', 'NUM数量', '录入状态'],
    invoice_report: ['发票号', '产品', 'PDF总重', '明细总重', '含税金额'],
    invoice_candidate: ['发票号', '识别 PO', '识别重量', '附件数量'],
    mail_triage_boundary: ['是否入库', '附件数量'],
  }
  const allowed = priority[type]
  const visible = cards
    .map((card: any) => ({ label: compactText(card?.label), value: compactText(card?.value) }))
    .filter((card: any) => card.label && card.value && card.value !== '-')
    .filter((card: any) => {
      if (allowed) return allowed.includes(card.label)
      return !['AI判断', '系统判断', '邮件方向', '置信度', '建议动作', '是否入库', '证据边界', '明细行数', '匹配依据', '发件人', '下单邮件时间'].includes(card.label)
    })
  if (allowed) {
    visible.sort((a: any, b: any) => allowed.indexOf(a.label) - allowed.indexOf(b.label))
  }
  return visible.slice(0, 6)
}

export function mailHumanTask(message: any) {
  const classification = String(message?.agent_classification || '')
  const projectionDetail = message?.canonical_projection?.detail || {}
  if (projectionDetail.technical_failure || projectionDetail.technical_failure_detail) {
    return '这是代码、合同或集成故障，不是业务事实不清；等待代码或来源变化后按 SourceCluster 重试，不要人工伪造业务结论。'
  }
  if (String(projectionDetail.communication_status || '') === 'reply_required') {
    return compactText(projectionDetail.requested_action_zh || projectionDetail.counterparty_intent_zh || `这封邮件的数据处理已完成，但${MESSAGE_SOURCE_CONFIG.mail.customerLabel}仍在等我方回复；回复后可标记已回复/无需回复。`)
  }
  if (String(message?.review_status || '') === 'agent_processed') {
    return '这条已经归纳成提示，不会自动入库；看完可标记已读，若判断有误再切到人工确认处理。'
  }
  if (classification === 'customer_statement') {
    return `核对客户口径合计和${MESSAGE_SOURCE_CONFIG.mail.statementPage}的未开票差异；对账单只生成差异提示，不直接改公式。`
  }
  if (classification === 'quality_reject') {
    return '只判断证据是否能闭合：客户来件、产品唯一、扣重唯一、附件原图可打开；缺一项就先不入拒收。'
  }
  if (classification === 'po_order') {
    return '核对 PO、NUM、要求交期和计划克重；已被正式计划证据消费的邮件可确认完成。'
  }
  if (classification === 'invoice') {
    return '核对发票原件和同封订单明细是否闭合；闭合后才算订单已开票证据。'
  }
  if (classification === 'not_relevant') {
    return `确认不是${MESSAGE_SOURCE_CONFIG.mail.evidenceLabel}邮件后跳过。`
  }
  const candidate = parsedAgentSuggestion(message) || {}
  return compactText(message?.action_hint || candidate.human_review_hint_zh || candidate.suggested_action_zh || '看结论、来源和原始凭证，决定确认、跳过或排除。')
}

export function mailSectionRowsLabel(section: any) {
  const count = Array.isArray(section?.rows) ? section.rows.length : 0
  if (String(section?.type || '') === 'customer_statement_summary') return `查看核对明细 ${count} 行`
  if (String(section?.type || '') === 'quality_reject_candidate') return `查看扣重计算 ${count} 行`
  if (String(section?.type || '') === 'po_order_plan') return `查看 NUM 排期 ${count} 行`
  if (String(section?.type || '') === 'invoice_report') return `查看开票订单明细 ${count} 行`
  return `查看明细 ${count} 行`
}

export function formatJsonDraft(raw: any) {
  if (!raw) return ''
  if (typeof raw === 'string') {
    try {
      return JSON.stringify(JSON.parse(raw), null, 2)
    } catch {
      return raw
    }
  }
  return JSON.stringify(raw, null, 2)
}
