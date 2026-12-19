export type AttentionFormalProgress = {
  status?: string | null
  label?: string | null
  observed_at?: string | null
  evidence_refs?: string[]
}

export type AttentionSubjectItem = {
  source_updated_at?: string
  subject_ref?: string | null
  formal_subject_ref?: string | null
  subject_refs?: string[]
  subject_label?: string | null
  route?: string | null
  original_reason?: string | null
  original_reason_status?: string | null
  reason_source?: string | null
  reason_observed_at?: string | null
  reason_business_date?: string | null
  reason_basis_formal_subject_ref?: string | null
  reason_basis_occurrence_key?: string | null
  reason_basis_rule_id?: string | null
  anomaly_reason?: string | null
  latest_formal_progress?: AttentionFormalProgress | null
  attention_recorded_at?: string | null
  attention_source?: string | null
  action_note?: string | null
  lifecycle_status?: string | null
  lifecycle_label?: string | null
  can_restore?: boolean
  restore_unavailable_reason?: string | null
}

export type AttentionObservation = AttentionSubjectItem & {
  observation_key?: string | null
  module?: string | null
  subject_items?: AttentionSubjectItem[]
  subject_refs?: string[]
  user_priority?: {
    recorded_at?: string | null
    source?: string | null
    note?: string | null
  } | null
}

export type AttentionRow = AttentionSubjectItem & {
  key: string
  observation_key: string
  subject_refs: string[]
}

export type AttentionFormalSubject = {
  subject_ref?: string | null
  subject_label?: string | null
  rule_id?: string | null
  occurrence_key?: string | null
  route?: string | null
  original_reason?: string | null
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return [...new Set(value.map((item) => String(item || '').trim()).filter(Boolean))]
}

function text(value: unknown) {
  return String(value || '').trim()
}

function fallbackSubjectRows(observation: AttentionObservation): AttentionSubjectItem[] {
  const refs = stringList(observation.subject_refs)
  if (refs.length) return refs.map((subject_ref) => ({ ...observation, subject_ref, subject_refs: [subject_ref] }))
  return [{ ...observation }]
}

/** Normalizes the approved subject_items contract while rendering pre-migration rows safely. */
export function attentionRows(observations: AttentionObservation[]): AttentionRow[] {
  const rows: AttentionRow[] = []
  observations.forEach((observation, observationIndex) => {
    const observationKey = text(observation.observation_key)
    const subjectItems = Array.isArray(observation.subject_items) && observation.subject_items.length
      ? observation.subject_items
      : fallbackSubjectRows(observation)
    subjectItems.forEach((subject, subjectIndex) => {
      const subjectRefs = stringList(subject.subject_refs).length
        ? stringList(subject.subject_refs)
        : text(subject.subject_ref)
          ? [text(subject.subject_ref)]
          : stringList(observation.subject_refs)
      const subjectRef = text(subject.subject_ref) || subjectRefs[0]
      const key = [observationKey || `attention-${observationIndex}`, subjectRef || subjectIndex].join(':')
      rows.push({
        ...observation,
        ...subject,
        key,
        observation_key: observationKey,
        subject_refs: subjectRefs,
        subject_ref: subjectRef,
        original_reason: text(subject.original_reason) || text(subject.anomaly_reason) || text(observation.original_reason) || text(observation.anomaly_reason),
        attention_recorded_at: text(subject.attention_recorded_at) || text(observation.attention_recorded_at) || text(observation.user_priority?.recorded_at),
        attention_source: text(subject.attention_source) || text(observation.attention_source) || text(observation.user_priority?.source),
        action_note: text(subject.action_note) || text(observation.action_note) || text(observation.user_priority?.note),
      })
    })
  })
  return rows
}

export function attentionSourceLabel(value?: string | null) {
  if (value === 'auto_rule') return '自动规则'
  if (value === 'answered_review') return '值班台回答'
  if (value) return '手动关注'
  return '关注'
}

export type AttentionRecordLink = { label?: string | null; route?: string | null }

/** 最近人工修改记录：页面编辑审计里与该条目主体匹配上的修改（最新在前，最多 3 条）。 */
export type AttentionManualEditChange = {
  field?: string
  label?: string | null
  before?: string | null
  after?: string | null
}

export type AttentionManualEditRecord = {
  edited_at?: string | null
  editor?: string | null
  reason?: string | null
  dataset_key?: string | null
  dataset_label?: string | null
  row_key?: string | null
  changes?: AttentionManualEditChange[]
}

export type ModuleAttentionItem = {
  observation_key?: string | null
  source_updated_at?: string
  can_restore?: boolean
  item_key: string
  subject_count?: number
  kind?: string | null
  category?: string | null
  title?: string | null
  reason?: string | null
  severity?: string | null
  route?: string | null
  subject_label?: string | null
  subject_refs?: string[]
  occurrence_key?: string | null
  observed_at?: string | null
  anomaly_type?: string | null
  // 规则清单给的中文名与类别（同模块同类的条目合成一组展示）。
  rule_label_zh?: string | null
  family_key?: string | null
  family_label_zh?: string | null
  attention_subject?: (AttentionFormalSubject & { formal_subject_ref?: string | null }) | null
  subject_items?: AttentionSubjectItem[]
  evidence_refs?: string[]
  // Owner 的核查数据与来源追溯（原各模块异常页的“核查数据”“查看原图”）；清单条目带上时才显示。
  evidence?: Record<string, any> | null
  source_trace?: Record<string, any> | null
  retained_context?: (AttentionObservation & { evidence_refs?: unknown[]; business_time?: string | null }) | null
  source_module?: string | null
  source_module_label?: string | null
  what_happened_zh?: string | null
  why_zh?: string | null
  // 关注条目：为什么只关注、在等什么。
  watch_note_zh?: string | null
  // 关注锁定的对象在关注期间又出现的其他异常（已归在关注下，不再单独报异常）。
  new_since_watch_zh?: string | null
  related_record_links?: AttentionRecordLink[]
  close_hint_zh?: string | null
  first_seen_at?: string | null
  incident_started_at?: string | null
  recent_manual_edits?: AttentionManualEditRecord[]
}

export type ModuleAttentionHistoryItem = {
  occurrence_key?: string | null
  incident_seq?: number | null
  title?: string | null
  body?: string | null
  route?: string | null
  source_module?: string | null
  source_module_label?: string | null
  severity?: string | null
  first_seen_at?: string | null
  incident_started_at?: string | null
  resolved_at?: string | null
  recent_manual_edits?: AttentionManualEditRecord[]
}

export type AttentionGroup = {
  group_key: string
  category: string
  owner_module_id?: string
  family_key?: string
  family_label_zh?: string
  title_zh: string
  count: number
  item_keys: string[]
  subject_labels?: string[]
  more_subjects?: number
  severity?: string
}

export type ModuleAttentionView = {
  module?: string
  module_label?: string
  counts?: { anomaly?: number | null; watch?: number | null; severity?: string | null; status?: string | null }
  items?: ModuleAttentionItem[]
  watch_items?: ModuleAttentionItem[]
  // 后端唯一分组：同类别、同模块、同规则类合一组，件数逐主体算；顺序 异常 → 受阻 → 关注。
  groups?: AttentionGroup[]
  history?: { items?: ModuleAttentionHistoryItem[]; total?: number; offset?: number; limit?: number } | null
  pagination?: { offset?: number; limit?: number; total?: number }
}

/**
 * 统一异常计数合同（attention.nav-counts / module-view）：某模块读取失败时
 * count 为 null、status 为 unknown，known_count 是已读到的部分。
 * 真实 0 保持 0；总数未知返回 null，不折成 0。
 */
export function attentionCount(value: unknown, status: unknown, fallback: number): number | null {
  if (String(status || '').toLowerCase() === 'unknown' || value === null) return null
  const parsed = Math.round(Number(value))
  return value !== undefined && value !== '' && Number.isFinite(parsed) && parsed >= 0 ? parsed : fallback
}

/** Watch rows keep the retained observation so restore posts its exact subjects. */
export function watchItemRows(item: ModuleAttentionItem): AttentionRow[] {
  if (item.observation_key) {
    return attentionRows([{
      ...item.retained_context,
      observation_key: item.observation_key,
      source_updated_at: item.source_updated_at,
      subject_items: [{
        subject_ref: item.subject_refs?.[0],
        subject_refs: item.subject_refs,
        subject_label: item.subject_label,
        original_reason: item.reason,
        action_note: item.watch_note_zh,
        can_restore: item.can_restore,
      }],
    }])
  }
  return item.retained_context ? attentionRows([item.retained_context]) : []
}
