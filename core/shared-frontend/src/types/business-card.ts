import type { ProtectedMediaLoader } from '../composables/useProtectedMedia'

// Card types are declared once by each backend card provider (label, icon, read
// permissions); the client keeps no second list and shows the server label.
export type BusinessCardType = string

export type BusinessCardOpenRequest = {
  cardType: BusinessCardType
  recordRef: string
  defaultSection: string
  originLabel?: string
  crystalRequest?: {
    crystalId: string
    defaultStep: string
    anchorType?: string
    anchorId?: number | null
    // 打开方给的一行当前状态（如“在库 · 入库 9 天”）。
    statusLine?: string | null
    // 这一行要用卡片自己读到的某一步的最后一条记录写（卖给谁 / 哪天领走）：卡片读完该步后自己组这一行，
    // 打开方不再为它预读 manifest 和步骤；读不到时退回 statusLine。
    statusStep?: 'sale' | 'pickup' | null
  }
}

export type BusinessCardSectionSummary = {
  key: string
  label: string
  available: boolean
  item_count: number
  media_count: number
  summary: string
}

// Optional manifest blocks. Both may be absent or empty; the card then renders as before.
export type BusinessCardKeyNumber = {
  key: string
  label: string
  value_text: string
  unit?: string | null
  tone?: string | null
  explain?: { card_type: BusinessCardType; record_ref: string; section: string } | null
}

export type BusinessCardRelated = {
  key: string
  role: string
  label: string
  // Absent for a text-only related fact that has no card to open yet.
  card_type?: BusinessCardType | null
  record_ref?: string | null
  default_section?: string | null
  meta?: string | null
  // 提供方声明的图标键（与 manifest.type_icon 同一套）；缺省时前端按名称文字取图标。
  icon?: string | null
  anchor_type?: string | null
  anchor_id?: number | null
}

export type BusinessCardStatusTone = 'success' | 'warn' | 'danger'

export type BusinessCardManifest = {
  card_type: BusinessCardType
  type_label?: string | null
  type_icon?: string | null
  record_ref: string
  entity_id?: number | null
  title: string
  subtitle?: string | null
  status_label?: string | null
  // 提供方声明的状态色调：完成 / 待人处理 / 异常；缺省为灰。
  status_tone?: BusinessCardStatusTone | null
  // 提供方给出的一句人话摘要（如“寄给广州中辉 663 晶片 200 片，10/18 签收”）。
  headline?: string | null
  key_numbers?: BusinessCardKeyNumber[]
  related?: BusinessCardRelated[]
  sections: BusinessCardSectionSummary[]
  capabilities?: BusinessCardCapability[]
}

// 卡片按钮：提供方声明；edit / arrival 是按钮自带的操作数据（修改字段、到货切换方向）。
export type BusinessCardCapability = {
  key: string
  label: string
  enabled: boolean
  reason?: string | null
  edit?: {
    dataset_key: string
    row_key: string
    fields: Array<{ key: string; label: string; type?: 'text' | 'number' | 'date' | 'textarea' | 'boolean' | 'select'; options?: Array<{ value: string; label: string }> }>
    row: Record<string, any>
    edit_existing_only?: boolean
    policy_label?: string
  } | null
  arrival?: { received: boolean } | null
  stocktake?: { section: string; record_id: string; stocktake_date: string } | null
  return_case?: {
    id: number
    event_type: 'received_pending_weigh' | 'weighed' | 'closed'
    claimed_weight_g: string | null
    actual_received_weight_g: string | null
    items: Array<{ item_index: number; label: string; crystal_id: string; actual_weight_g: string | null }>
  } | null
}

export type BusinessCardMedia = {
  key: string
  title: string
  preview_kind?: 'image' | 'pdf' | 'office_html' | 'unavailable'
  preview_url: string
  original_url: string
  meta?: string | null
}

export type BusinessCardLink = {
  key: string
  label: string
  card_type: BusinessCardType
  record_ref: string
  default_section: string
  meta?: string | null
  icon?: string | null
  anchor_type?: string | null
  anchor_id?: number | null
}

// 段落里的进度节点：done 已完成，current 现在到这一步，todo 还没到。
export type BusinessCardStep = {
  key: string
  label: string
  at?: string | null
  state: 'done' | 'current' | 'todo'
}

export type BusinessCardSection = {
  card_type: BusinessCardType
  record_ref: string
  key: string
  label: string
  summary?: string | null
  fields: Record<string, unknown>
  columns?: Array<{ field: string; label: string; align?: 'left' | 'center' | 'right' }>
  rows: Array<Record<string, unknown>>
  steps?: BusinessCardStep[]
  media: BusinessCardMedia[]
  links?: BusinessCardLink[]
  references?: OfficeReferences
  empty_label?: string | null
}

export type BusinessCardDataSource = {
  loadManifest: (request: BusinessCardOpenRequest, signal: AbortSignal) => Promise<BusinessCardManifest>
  loadSection: (recordRef: string, cardType: BusinessCardType, section: string, signal: AbortSignal) => Promise<BusinessCardSection>
  handleCapability?: (
    capability: BusinessCardCapability,
    manifest: BusinessCardManifest,
    request: BusinessCardOpenRequest,
  ) => void | 'reload' | Promise<void | 'reload'>
  mediaLoader: ProtectedMediaLoader
}


export type OfficeReferences = {
  status: 'available' | 'not_covered' | 'unavailable'
  items: Array<{
    title: string
    group_id: string
    archive_file_id: number
    status: string
    stage?: string
    snapshot_generated_at?: string
    checked_at?: string | null
    employee_name?: string
    employee_code?: string
    source_hash?: string
    scope?: string
    party_id?: string | null
    row_count?: number
    observation_count?: number
    truncated?: boolean
    rows: Array<Record<string, unknown>>
    differences: Array<Record<string, unknown>>
  }>
}
