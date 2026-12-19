import { OBJECT_PROFILE_LABELS, SALES_DISPLAY_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { reactive } from 'vue'
import {
  BUSINESS_TEXT_HIDDEN_TECHNICAL_PREFIXES,
  BUSINESS_TEXT_LABELS,
  BUSINESS_TEXT_TOKEN_PATTERNS,
} from '@bizhub-desktop-profile/generated/profileRegistry'

const SOURCE_KIND_LABELS: Record<string, string> = {
  ...SALES_DISPLAY_CONFIG.sourceLabels,
  excel_legacy: '历史表格',
  trade_ledger_agent: '微信消息识别',
  sales_image: '微信消息',
  sales_batch: '微信消息',
  sales_return_inbound: '销售退货入库',
  manual_processing_cutting: '加工切割手工表',
  manual_stocktake: '上午盘点',
  day_close_stocktake: '收盘盘点',
  count_only_stocktake: '数量盘点',
  growth_image_agent: '生长群图片识别',
  processing_chain_agent: '加工群图片识别',
  review: '人工确认',
  manual_growth_backfill: '人工补录',
}

// 异常规则的中文名只来自后端规则清单（导航角标接口随带 rule_labels，见 setAttentionRuleLabels），
// 前端不再自留一份；这里只放不是异常规则的履约状态与数据源状态代码。
const NON_RULE_CODE_LABELS: Record<string, string> = {
  sales_unshipped_overdue: '完全未发货且交期已过',
  unshipped_overdue: '完全未发货且交期已过',
  partial_shipment_review: '部分发货待判断',
  sales_exact_duplicate_review: '疑似重复销售记录',
  fulfillment_deadline_overdue: '订单履约已逾期',
  final_shipment_mismatch: '最终发货单未闭合',
  source_conflict: '来源冲突',
  stale_mirror: 'live 数据刷新延迟',
}
const ANOMALY_TYPE_LABELS: Record<string, string> = reactive({ ...BUSINESS_TEXT_LABELS, ...NON_RULE_CODE_LABELS })

export function setAttentionRuleLabels(labels: Record<string, string> | null | undefined) {
  if (labels && typeof labels === 'object') Object.assign(ANOMALY_TYPE_LABELS, labels)
}

export type SalesFulfillmentRecord = {
  order_received_at?: string | null
  received_at?: string | null
  due_at?: string | null
  delivery_due_at?: string | null
  fulfillment_deadline_at?: string | null
  promised_due_at?: string | null
  due_source?: string | null
  delivery_due_source?: string | null
  fulfillment_deadline_source?: string | null
  fulfillment_status?: string | null
  shipment_status?: string | null
  anomaly_type?: string | null
  type?: string | null
}

function firstBusinessText(...values: unknown[]): string {
  const value = values.find((item) => typeof item === 'string' && item.trim())
  return typeof value === 'string' ? value.trim() : ''
}

function compactBusinessDateTime(value: string): string {
  const normalized = value.trim().replace('T', ' ').replace(/Z$/, '')
  if (!normalized) return ''
  return normalized.length >= 16 ? normalized.slice(0, 16) : normalized.slice(0, 10)
}

export function salesReceivedAt(entry: SalesFulfillmentRecord | null | undefined): string {
  return firstBusinessText(entry?.order_received_at, entry?.received_at)
}

export function salesDueAt(entry: SalesFulfillmentRecord | null | undefined): string {
  return firstBusinessText(
    entry?.due_at,
    entry?.delivery_due_at,
    entry?.fulfillment_deadline_at,
    entry?.promised_due_at,
  )
}

export function hasSalesFulfillmentContext(entry: SalesFulfillmentRecord | null | undefined): boolean {
  if (!entry) return false
  return Boolean(firstBusinessText(
    salesReceivedAt(entry),
    salesDueAt(entry),
    entry.due_source,
    entry.delivery_due_source,
    entry.fulfillment_deadline_source,
    entry.fulfillment_status,
    entry.shipment_status,
    entry.anomaly_type,
    entry.type,
  ))
}

export function salesDueLabel(entry: SalesFulfillmentRecord | null | undefined): string {
  if (!hasSalesFulfillmentContext(entry)) return ''
  const dueAt = salesDueAt(entry)
  if (!dueAt) return '交期未返回'

  const source = firstBusinessText(
    entry?.due_source,
    entry?.delivery_due_source,
    entry?.fulfillment_deadline_source,
  ).toLowerCase()
  const sourceLabel = ['explicit', 'written', 'stated', 'order_due', 'explicit_order_due'].includes(source)
    ? '订单交期'
    : ['next_day', 'next_day_default', 'default_next_day'].includes(source)
      ? '默认次日交期'
      : ['same_day', 'same_day_18', 'same_day_cutoff'].includes(source)
        ? '当日交期'
        : '交期'
  return `${sourceLabel} ${compactBusinessDateTime(dueAt)}`
}

export function salesFulfillmentStatusLabel(entry: SalesFulfillmentRecord | null | undefined): string {
  if (!hasSalesFulfillmentContext(entry)) return ''

  const anomalyType = firstBusinessText(entry?.anomaly_type, entry?.type).toLowerCase()
  if (ANOMALY_TYPE_LABELS[anomalyType]) return ANOMALY_TYPE_LABELS[anomalyType]

  const fulfillmentStatus = firstBusinessText(entry?.fulfillment_status).toLowerCase()
  const shipmentStatus = firstBusinessText(entry?.shipment_status).toLowerCase()
  if (['fulfilled', 'completed', 'closed'].includes(fulfillmentStatus)) return '已按最终发货单闭合'
  if (['cancelled', 'canceled'].includes(fulfillmentStatus)) return '已取消'
  if (['partial', 'partially_shipped', 'partial_shipment_review'].includes(fulfillmentStatus)
    || ['partial', 'partially_shipped'].includes(shipmentStatus)) return '部分发货待判断'
  if (['unshipped_overdue', 'sales_unshipped_overdue', 'overdue'].includes(fulfillmentStatus)) return '完全未发货且交期已过'
  if (['duplicate_review', 'sales_exact_duplicate_review'].includes(fulfillmentStatus)) return '疑似重复销售记录'
  if (['pending_fulfillment', 'pending'].includes(fulfillmentStatus)) return salesDueAt(entry) ? '待发货' : '待判断'
  return salesDueAt(entry) ? '履约中' : '待判断'
}

// 履约小标签含义：到期未发、部分发、待核是橙（没办完），办完是绿。
export function salesFulfillmentMeaning(entry: SalesFulfillmentRecord | null | undefined): 'notice' | 'done' | 'info' {
  const anomalyType = firstBusinessText(entry?.anomaly_type, entry?.type).toLowerCase()
  const status = firstBusinessText(entry?.fulfillment_status).toLowerCase()
  if (['sales_unshipped_overdue', 'unshipped_overdue', 'fulfillment_deadline_overdue'].includes(anomalyType)
    || ['unshipped_overdue', 'sales_unshipped_overdue', 'overdue'].includes(status)) return 'notice'
  if (anomalyType || ['partial', 'partially_shipped', 'partial_shipment_review', 'duplicate_review', 'sales_exact_duplicate_review'].includes(status)) return 'notice'
  if (['fulfilled', 'completed', 'closed', 'cancelled', 'canceled'].includes(status)) return 'done'
  return 'info'
}

const REASON_LABELS: Record<string, string> = {
  same_source_detail: '同一张补发表明细',
  confirmed_isolated_item_from_incomplete_group: '人工确认：原分组不完整，此条单独登记',
  upgrade_existing_confirmed_isolated_supplement: '已补全原人工确认补录',
  no_sales: '不是销售业务',
  pending_review: '待人工确认',
  review_failed: '入库失败',
  agent_pending: '等待机器处理',
  finished_sales: '成品片销售',
  processing_pickup: '加工领料',
  sales_return_inbound: '销售退货入库',
  rough_sale_return_inbound: '销售退货回库',
  processing_tasks: '加工任务',
  procurement_batch: '采购批次',
  sales_batch: '销售批次',
  sales_payment: '客户回款',
  selected_candidate_not_in_server_candidate_set: 'Agent 选择的名称不在服务端正式候选中',
  selected_master_data_entity_not_active: '选中的正式对象已停用',
  no_existing_master_data_entity_selected: '没有唯一可用的正式名称',
  agent_reported_master_data_ambiguity: 'Agent 判断该名称存在歧义',
  master_data_confidence_below_0_95: '名称归一置信度不足',
  strong_business_anchor_missing: '缺少可验证的业务关系依据',
  multiple_reasonable_master_data_candidates: '存在多个合理的正式对象候选',
  alias_mapping_previously_rejected: '该别名映射以前已被人工拒绝',
  zero_receivable_giveaway: '赠品不计应收',
  ...SALES_DISPLAY_CONFIG.reasonLabels,
}

const HIDDEN_TECHNICAL_PREFIXES = [
  // 外发不再估算回库日（09-27）；历史备注里的预计周期标记不展示。
  'auto_receive_after_days=',
  'auto_received_on=',
  'estimated_return_after_days=',
  'label=',
  'warning_',
  'source file=',
  'source=',
  'source_file=',
  'source row=',
  'source_row=',
  'actual_count=',
  'actual_weight_g=',
  'canonical_',
  'match_',
  'inventory_',
  'target_order_reason=',
  'matched_',
  'source_kind=',
  'source_detail=',
  'correction_ref=',
  'prior_return_removed=',
  'raw_lift_date=',
  'sheet_crystal_id=',
  ...SALES_DISPLAY_CONFIG.hiddenNotePrefixes,
  'inbound_date=',
  'windows-codex:',
  'import_',
  'matched_excel_',
  'matched_crystal_',
  'shipment_weight_g=',
  'weight_basis=',
  ...BUSINESS_TEXT_HIDDEN_TECHNICAL_PREFIXES,
  'original_product_name=',
  'stocktake_',
  'shipment_method=',
  'manual_fix_',
  'source_wecom_',
  'wecom_shadow_',
  'manual_truth',
  'second_row_coating_outbound',
]

export function escapeRegExp(value: string): string {
  return value.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
}

function replaceEmbeddedBusinessTokens(value: string): string {
  let result = value
  for (const pattern of BUSINESS_TEXT_TOKEN_PATTERNS) {
    if (!pattern.embeddedInFreeText) continue
    result = result.replace(
      new RegExp(`\\b${escapeRegExp(pattern.tokenKey)}=([a-z0-9_-]+)\\b`, 'gi'),
      `${pattern.prefix}$1${pattern.suffix}`,
    )
  }
  return result
}

function normalizeToken(token: string): string {
  return token.trim().replace(/\s+/g, ' ')
}

function replaceKnownCodes(value: string): string {
  let result = value
  for (const [code, label] of Object.entries({ ...ANOMALY_TYPE_LABELS, ...REASON_LABELS })) {
    result = result.replace(new RegExp(code.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'gi'), label)
  }
  return result
    .replace(/pickup_ids\s*=\s*\[\]/gi, '没有找到对应领料记录')
    .replace(/source_row_keys\s*=\s*\[([^\]]+)\]/gi, (_match, rows) => `来源任务：${String(rows).replace(/['"]/g, '')}`)
    .replace(/\btask:(\d+)\b/gi, '任务#$1')
    .replace(/\bmessage:(\d+)\b/gi, '消息#$1')
}

function fallbackBusinessCodeLabel(value: string, fallback = '-'): string {
  const text = value.trim()
  if (!text) return fallback
  const lower = text.toLowerCase()
  if (SOURCE_KIND_LABELS[lower]) return SOURCE_KIND_LABELS[lower]

  const readable = replaceKnownCodes(text)
  if (readable !== text) return readable
  const sourceFragment = Object.entries(SALES_DISPLAY_CONFIG.sourceFragments).find(([key]) => lower.includes(key))
  if (sourceFragment) return sourceFragment[1]
  if (lower.startsWith('manual_')) return '人工表'
  if (lower.includes('wechat') || lower.includes('message')) return '微信消息'
  if (lower.includes('stocktake')) return '盘点记录'
  if (lower.includes('processing')) return '加工记录'
  if (lower.includes('sales')) return '销售记录'
  if (lower.includes('procurement')) return '采购记录'
  if (lower.includes('inventory')) return '库存记录'
  if (lower.includes('growth')) return '生长记录'
  if (/\b[a-z]+_[a-z0-9_]+\b/i.test(text)) return fallback
  return readable || fallback
}

function humanizeReturnReason(value: string): string {
  const normalized = value.trim().toLowerCase()
  return REASON_LABELS[normalized] || replaceKnownCodes(value)
}

function isTechnicalNoteToken(token: string): boolean {
  const lower = token.toLowerCase()
  if (!lower) return true
  if (lower.startsWith('manual_')) return true
  if (lower.startsWith('source_')) return true
  if (/^[a-z][a-z0-9_]*_ref=\S+$/i.test(token)) return true
  if (lower === 'rough_detail_missing') return true
  if (/^\d+(\.\d+)?$/.test(lower)) return true
  if (/^[是否][。.]?$/.test(token)) return true
  return HIDDEN_TECHNICAL_PREFIXES.some((prefix) => lower.startsWith(prefix))
}

function humanizeKeyValueNote(token: string): string | null {
  const sheetNote = token.match(/^sheet_note=(.+)$/i)
  if (sheetNote) return formatHumanText(sheetNote[1] ?? '')

  const confirmed = token.match(/^user_confirmed_correction=(.+)$/i)
  if (confirmed) return `人工确认：${formatHumanText(confirmed[1] ?? '')}`

  const returnedCrystal = token.match(/^removed_returned_crystal=(.+)$/i)
  if (returnedCrystal) return `退回转售${OBJECT_PROFILE_LABELS.object}：${(returnedCrystal[1] ?? '').trim()}`

  const returnedWeight = token.match(/^removed_weight_g=(.+)$/i)
  if (returnedWeight) return `退回重量：${(returnedWeight[1] ?? '').trim()}g`

  const reason = token.match(/^reason=(.+)$/i)
  if (reason) return `人工确认：${humanizeReturnReason(reason[1] ?? '')}`

  const targetOrderReason = token.match(/^target_order_reason=(.+)$/i)
  if (targetOrderReason) return formatHumanText(targetOrderReason[1] ?? '')

  for (const pattern of BUSINESS_TEXT_TOKEN_PATTERNS) {
    const matched = token.match(new RegExp(`^${escapeRegExp(pattern.tokenKey)}=(.+)$`, 'i'))
    if (matched) return `${pattern.prefix}${(matched[1] ?? '').trim()}${pattern.suffix}`
  }

  const userConfirmedAt = token.match(/^user_confirmed_at=(.+)$/i)
  if (userConfirmedAt) return `人工确认 ${String(userConfirmedAt[1] ?? '').trim().slice(0, 10)}`

  const shipmentMethod = token.match(/^shipment_method=(.+)$/i)
  if (shipmentMethod) {
    const value = (shipmentMethod[1] ?? '').trim().toLowerCase()
    if (value === 'no_sf') return '无顺丰单号'
    if (value === 'sf') return '顺丰发货'
    return '物流方式待确认'
  }

  const excluded = token.match(/^confirmed_return_excluded=([^:;]+).*?(user_confirmed_[^;]+)$/i)
  if (excluded) return `人工确认：${(excluded[1] ?? '').trim()} 已退回转售，不计入原单销售`

  const payment = token.match(/^是否付款[=:：:](.+)$/)
  if (payment) {
    const value = (payment[1] ?? '').trim().replace(/[。.]$/, '')
    if (value === '否') return '未付款'
    if (value === '是') return '已付款'
    return value
  }

  const invoice = token.match(/^是否开票[=:：:](.+)$/)
  if (invoice) {
    const value = (invoice[1] ?? '').trim().replace(/[。.]$/, '')
    if (value === '否') return '不开票'
    if (value === '是') return '需开票'
    return value
  }

  return null
}

function stripEmbeddedTechnicalFragments(token: string): string {
  const withoutTechnicalPrefixes = token
    .replace(/[,，]?\s*windows-Codex:[^;；\n\r]+/gi, '')
    .replace(/[,，]?\s*source=[^;；\n\r]+/gi, '')
    .replace(/[,，]?\s*target_order_reason=[^;；\n\r]*/gi, '')
    .replace(/\b[a-z]+_[a-z0-9_]+\s*[:：]\s*/gi, '')
    .replace(/\bmsg(\d+):second_row_coating_outbound\b/gi, '消息 #$1 第二行镀膜外加工')
    .replace(/\bmsg(\d+):[a-z0-9_:-]+\b/gi, '消息 #$1')
  return replaceEmbeddedBusinessTokens(withoutTechnicalPrefixes)
    .replace(/\bmatched_excel_legacy_order\b/gi, '')
    .replace(/\bmatched_crystal_[a-z0-9_:-]+\b/gi, '')
    .replace(/\bimport_[a-z0-9_:-]+\b/gi, '')
    .replace(/\bstocktake_[a-z0-9_:-]+\b/gi, '')
    .replace(/\s+/g, ' ')
    .replace(/[;,，·]\s*$/g, '')
    .trim()
}

function humanizeNoteToken(token: string): string {
  const withoutMigrationTrace = stripEmbeddedTechnicalFragments(token)
  if (withoutMigrationTrace && withoutMigrationTrace !== token) return humanizeNoteToken(withoutMigrationTrace)

  if (/rough_items/i.test(token)) {
    const parts: string[] = []
    if (/未付款/.test(token)) parts.push('未付款')
    if (/已付款/.test(token)) parts.push('已付款')
    if (/需开票|待开票/.test(token)) parts.push('需开票')
    if (/不开票/.test(token)) parts.push('不开票')
    parts.push(`未提供具体${OBJECT_PROFILE_LABELS.object}编号，暂不扣具体库存。`)
    return parts.join('，')
  }

  return (humanizeKeyValueNote(token) || replaceKnownCodes(token))
    .replace(/原表货物=/g, '原表货物：')
}

// 给开发看的内部说明（字段路径、英文键名、识别过程用语、PR/W 编号）按句去掉，只留人话（W36）。
const DEVELOPER_NOTE_PATTERNS: RegExp[] = [
  /[A-Za-z_]+\[\d+\]/, // items[0]
  /\b[a-z][a-z0-9]*(?:[._][a-z0-9]+)+\b/, // item_name、items.item_name
  /\b[a-z]{4,}\b/, // 小写英文词
  /\b(?:PR|W)\s?#?\d{2,}\b/, // PR #860、W36
  /\b(?:REV|OBS)-\d+/, // 复核单内部编号
  /主读|盲读|回读|Owner|Agent|Codex|Claude|payload|schema/i,
]

function dropDeveloperSentences(text: string): string {
  return text
    .split(/(?<=[。！？!?])/)
    .filter((sentence) => sentence.trim() && !DEVELOPER_NOTE_PATTERNS.some((pattern) => pattern.test(sentence)))
    .join('')
    .trim()
}

export function displayBusinessNoteItems(value: unknown, limit = 4): string[] {
  const notes = typeof value === 'object' && value !== null && 'notes' in value
    ? String((value as Record<string, unknown>).notes || '')
    : String(value || '')
  if (!notes) return []

  const result: string[] = []
  const seen = new Set<string>()
  for (const rawToken of notes.split(/[;；\n\r]+/)) {
    const token = stripEmbeddedTechnicalFragments(normalizeToken(rawToken))
    if (!token) continue
    const readable = dropDeveloperSentences(humanizeNoteToken(token))
    if (isTechnicalNoteToken(token) && readable === token) continue
    if (!readable || seen.has(readable)) continue
    seen.add(readable)
    result.push(readable)
  }
  return result.slice(0, limit)
}

export function formatHumanText(value: unknown, fallback = '-'): string {
  const text = String(value || '').trim()
  if (!text) return fallback
  const noteItems = displayBusinessNoteItems(text, 8)
  if (noteItems.length && noteItems.join('；') !== text) return noteItems.join('；')
  return fallbackBusinessCodeLabel(text, fallback)
}

export function businessSourceLabel(entry: any): string {
  const sourceKind = String(entry?.source_kind || '')
  if (SOURCE_KIND_LABELS[sourceKind]) return SOURCE_KIND_LABELS[sourceKind]
  if (entry?.source_wechat_message_id) return '微信消息'
  if (sourceKind.startsWith('manual_')) return '人工表'
  return sourceKind ? fallbackBusinessCodeLabel(sourceKind, '来源') : '-'
}

export function businessSourceDetailLabel(entry: any): string {
  const sourceKind = String(entry?.source_kind || '')
  const noteText = String(entry?.notes || '')
  const sourceDetail = String(entry?.source_detail || '')
  const rowMatch = noteText.match(/source_row=(\d+)/i) || sourceDetail.match(/row\s*[:#]?\s*(\d+)/i)

  const configured = SALES_DISPLAY_CONFIG.sourceDetailLabels[sourceKind]
  if (configured) return configured.showRow && rowMatch ? `${configured.label} · 第 ${rowMatch[1]} 行` : configured.label
  if (entry?.source_wechat_message_id) return `消息 #${entry.source_wechat_message_id}`
  if (sourceDetail && sourceDetail.length <= 24 && !/[=;]/.test(sourceDetail)) {
    return formatHumanText(sourceDetail, '')
  }
  return ''
}

export function formatSourceTraceLabel(trace: any): string {
  const raw = String(trace?.source_label || trace?.source_type || '').trim()
  if (!raw) return '来源'
  return SOURCE_KIND_LABELS[raw] || fallbackBusinessCodeLabel(raw, '来源')
}

export function formatInventoryAnomalyType(value: unknown): string {
  const text = String(value || '').trim()
  if (!text) return '-'
  return ANOMALY_TYPE_LABELS[text] || replaceKnownCodes(text)
}

export function formatSeverityLabel(value: unknown): string {
  const text = String(value || '').trim()
  if (text === 'critical') return '严重'
  if (text === 'warning') return '待复核'
  if (text === 'info') return '提示'
  if (text === 'ok') return '正常'
  return text || '-'
}

// 页面上不出现内部账号 id：有可读用户名就原样显示，内部管理端
// 账号引用统一显示“管理员”，自动处理身份显示“AI 处理”。
export function actorDisplayName(value: unknown): string {
  const text = String(value || '').trim()
  if (!text) return ''
  if (/^management:/i.test(text) || /^(management_user|user)$/i.test(text)) return '管理员'
  if (/(codex|autopilot)/i.test(text) && !/[一-鿿]/.test(text)) return 'AI 处理'
  return text
}
