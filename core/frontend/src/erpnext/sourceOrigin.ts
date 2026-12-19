import { MESSAGE_SOURCE_CONFIG, SOURCE_ORIGIN_PREFIXES } from '@bizhub-desktop-profile/pageConfig'
import { call } from 'frappe-ui'
import { computed, ref, toValue, watch, type ComputedRef, type MaybeRefOrGetter } from 'vue'
import type { RouteLocationRaw } from 'vue-router'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { OTHER_MODULE, messageSourceOf, type AttentionItem } from './attention'
import { MAIL_PREFIX, WECHAT_PREFIX, isMail } from './messages'
import { erpnextBoot } from './session'
import { canExposePathOnCurrentSurface } from '@/productSurface'
import { canAccessPath, hasPermission } from '@/stores/auth'

export type SourceOriginKind =
  | 'wechat'
  | 'im'
  | 'mail'
  | 'office'
  | 'manual'
  | 'ai_dialog'
  | 'system'
  | 'opening'
  | 'history'

export interface SourceOrigin {
  kind: SourceOriginKind
  label: string
  meaning: TagMeaning
  to?: RouteLocationRaw | null
}

type CommLookup =
  | { type: 'name'; value: string }
  | { type: 'sourceKey'; value: string }
  | { type: 'mailKey'; value: string }

interface ResolvedSourceOrigin extends SourceOrigin {
  lookup?: CommLookup
}

export interface SourceOriginInput {
  doc?: Record<string, unknown> | null
  doctype?: string
  sourceKeys?: readonly (string | null | undefined)[]
  todoKey?: string | null
  owner?: string | null
}

export const SOURCE_ORIGIN_LABELS: Readonly<Record<SourceOriginKind, string>> = {
  wechat: '微信群',
  im: '企微 / 飞书 / 钉钉',
  mail: '邮件',
  office: '员工电脑',
  manual: '人工录入',
  ai_dialog: 'AI 对话补登',
  system: '系统自动',
  opening: '历史期初',
  history: '历史记录',
}

function makeOrigin(kind: SourceOriginKind, label = SOURCE_ORIGIN_LABELS[kind], to: RouteLocationRaw | null = null, lookup?: CommLookup): ResolvedSourceOrigin {
  return { kind, label, meaning: 'info', to, ...(lookup ? { lookup } : {}) }
}

function isServiceAccount(owner: string): boolean {
  if (!owner) return true
  const normalized = owner.trim()
  if (!normalized || normalized === 'Administrator' || normalized === 'Guest') return true
  return /@(?:bizhub\.local|example\.test)$/i.test(normalized) || /^bizhub-[a-z0-9_-]+@/i.test(normalized)
}

function isDutyOrDirectorAccount(owner: string): boolean {
  return /^(?:duty-desk|director-agent)@/i.test(owner.trim())
}

function cleanGroupName(rawSubject?: string | null): string {
  let text = String(rawSubject || '').trim()
  if (!text || text === '直投收件' || /@chatroom$/i.test(text)) return ''
  if (/(?:^|:)(?:opening|wechat|mail|bizhub|bos)\b/i.test(text)) return ''
  for (const prefix of MESSAGE_SOURCE_CONFIG.groupPrefixes) {
    if (prefix && text.startsWith(prefix) && text.length > prefix.length + 1) {
      text = text.slice(prefix.length).trim()
      break
    }
  }
  return /[\u4e00-\u9fff]/.test(text) ? text : ''
}

function inboxLink(commName?: string | null): RouteLocationRaw | null {
  const name = String(commName || '').trim()
  if (!name) return null
  if (!canExposePathOnCurrentSurface('/messages/inbox') || !canAccessPath('/messages/inbox')) return null
  return { path: '/messages/inbox', query: { msg: name } }
}

function parseReadChannel(raw?: unknown): string {
  if (typeof raw !== 'string' || !raw.trim().startsWith('{')) return ''
  try {
    const parsed = JSON.parse(raw) as { channel?: unknown }
    return typeof parsed?.channel === 'string' ? parsed.channel.trim().toLowerCase() : ''
  } catch {
    return ''
  }
}

interface CommMeta {
  name: string
  subject?: string | null
  communication_medium?: string
  sender_full_name?: string | null
  bizhub_source_key?: string | null
  bizhub_read_result?: string | null
}

function originFromCommunication(comm: CommMeta, fallback?: SourceOrigin): SourceOrigin {
  const to = inboxLink(comm.name)
  const channel = parseReadChannel(comm.bizhub_read_result)
  const sender = String(comm.sender_full_name || '').trim().toLowerCase()
  if (channel === 'direct' || comm.subject === '直投收件') {
    return makeOrigin('manual')
  }
  if (channel === 'wecom' || channel === 'feishu' || channel === 'dingtalk'
    || sender.startsWith('wecom:') || sender.startsWith('feishu:') || sender.startsWith('dingtalk:')) {
    return makeOrigin('im', SOURCE_ORIGIN_LABELS.im, to)
  }
  const keyed = classifySingleKey(comm.bizhub_source_key || '', '')
  if (isMail(comm) || keyed?.kind === 'mail' || ['imap', 'email', 'mail'].includes(channel)) {
    return makeOrigin('mail', SOURCE_ORIGIN_LABELS.mail, to)
  }
  if (channel !== 'wechat' && keyed?.kind !== 'wechat' && fallback?.kind !== 'wechat') {
    return fallback?.kind === 'mail' ? makeOrigin('mail', SOURCE_ORIGIN_LABELS.mail, to) : makeOrigin('history', '消息')
  }
  const group = cleanGroupName(comm.subject)
  return makeOrigin('wechat', group ? `微信群 · ${group}` : SOURCE_ORIGIN_LABELS.wechat, to)
}

function extractMessageNumbers(doc?: Record<string, unknown> | null): string[] {
  if (!doc) return []
  const candidates: unknown[] = [
    doc.bizhub_source_message,
    doc.lift_plan_source_message,
    doc.plan_source_message,
  ]
  if (Array.isArray(doc.stages)) {
    for (const stage of doc.stages) {
      if (stage && typeof stage === 'object' && 'source_message' in stage) {
        candidates.push((stage as { source_message?: unknown }).source_message)
      }
    }
  }
  const ids: string[] = []
  for (const raw of candidates) {
    const match = /^(?:wechat:)?(\d+)$/i.exec(String(raw ?? '').trim())
    if (match?.[1] && Number(match[1]) > 0) ids.push(match[1])
  }
  return ids
}

function collectKeys(input: SourceOriginInput): string[] {
  const doc = input.doc
  const out: string[] = []
  const push = (value: unknown) => {
    const text = String(value ?? '').trim()
    if (text) out.push(text)
  }
  push(doc?.bizhub_source_key)
  push(doc?.bizhub_source)
  for (const key of input.sourceKeys || []) push(key)
  push(doc?.bizhub_todo_key)
  push(input.todoKey)
  for (const remarkField of [doc?.remarks, doc?.user_remark]) {
    const remark = String(remarkField ?? '')
    const match = /BizHub\s*来源\s*[:：]\s*([^\s；;，,。]+)/i.exec(remark)
    if (match?.[1]) push(match[1])
  }
  return out
}

function classifySingleKey(rawKey: string, owner: string): ResolvedSourceOrigin | null {
  const key = rawKey.trim().split('~', 1)[0] || ''
  if (!key) return null
  const lower = key.toLowerCase()

  for (const entry of SOURCE_ORIGIN_PREFIXES) {
    if (entry.prefix && lower.startsWith(entry.prefix.toLowerCase())) {
      return makeOrigin(entry.kind)
    }
  }

  const configuredMailKeys = MESSAGE_SOURCE_CONFIG.mail.sourceKeys.map(item => item.toLowerCase())
  if (configuredMailKeys.some(k => k && (lower === k || lower.startsWith(`${k}:`)))) {
    return makeOrigin('mail')
  }

  if (/(?:^|:)(?:wecom|feishu|dingtalk):/i.test(key) && !lower.includes('wecom_archive_qa')) {
    return makeOrigin('im')
  }

  const mailMatch = /(?:^|:)(?:opening:mail_messages|mail_messages|mail_message|mail):(\d+)/i.exec(key)
  if (mailMatch?.[1]) {
    return makeOrigin('mail', SOURCE_ORIGIN_LABELS.mail, null, { type: 'mailKey', value: `${MAIL_PREFIX}${mailMatch[1]}` })
  }
  if (/(?:^|:)(?:mail|mail_message|mail_messages|mail-review|mail_review_decisions):/i.test(key) || lower.includes(':mail%3a')) {
    return makeOrigin('mail')
  }

  const wechatIdMatch = /(?:^|:)(?:opening:wechat_messages|bizhub:wechat_messages|wechat_messages|wechat_message|wechat):(\d+)/i.exec(key)
    || /(?:^|:)msg(?::|%3a)(\d+)/i.exec(key)
  if (wechatIdMatch?.[1]) {
    return makeOrigin('wechat', SOURCE_ORIGIN_LABELS.wechat, null, { type: 'sourceKey', value: `${WECHAT_PREFIX}${wechatIdMatch[1]}` })
  }
  if (/(?:^|:)(?:wechat|wechat_message|wechat_messages|wechat_parse_reviews|wechat-review):/i.test(key)) {
    return makeOrigin('wechat')
  }

  if (/(?:^|:)(?:office|office-sync|office_sync|office_archive|office_archive_files|office_daily_reports|office-daily|daily):/i.test(key)) {
    return makeOrigin('office')
  }

  if (/^(?:ai_dialog_agent|ai_dialog|director|migration_backfill):/i.test(key)
    || lower === 'unified_correction'
    || lower.startsWith('bizhub:sales_money:journal:')
    || lower.startsWith('bizhub:inventory_stock:reconciliation:')
    || (lower.startsWith('duty:') && !lower.startsWith('duty:event:wechat:') && !lower.startsWith('duty:wechat:') && !lower.startsWith('duty:mail:'))) {
    return makeOrigin('ai_dialog')
  }

  if (lower.includes(':page:') && isDutyOrDirectorAccount(owner)) {
    return makeOrigin('ai_dialog')
  }

  if (/^(?:manual_entry|page:entry|entry|manual|stocktake-page|consumables-page|expense-claim:entry):/i.test(key)
    || lower.includes(':page:')) {
    return makeOrigin('manual')
  }

  if (/^(?:opening:|bos:sales_opening:|bos:inventory:opening:|bizhub:sales:opening:|remigration:|sales_return_remigration:)/i.test(key)
    || lower.includes(':opening:')) {
    return makeOrigin('opening')
  }

  if (/^(?:bizhub:lift-from-inbound:|bizhub:processing_seed_issue|processing_seed_issue$|logistics:sf|electricity-bill:|tax-invoice:claim:|subcontracting:(?:send|receive)|system:)/i.test(key)
    || lower.startsWith('bizhub:vat_invoice:')
    || lower.startsWith('bizhub:sales_money:invoice:')
    || lower.startsWith('bizhub:procurement_money:receipt:')) {
    return makeOrigin('system')
  }

  return null
}

/** 同步解析单据或记录的数据来源（零猜测、绝不返回英文前缀；无明确标记时诚实返回“历史记录”）。 */
export function resolveSourceOrigin(input: SourceOriginInput): ResolvedSourceOrigin {
  const doc = input.doc
  if (doc && (doc.doctype === 'Communication' || typeof doc.communication_medium === 'string')) {
    return originFromCommunication({
      name: String(doc.name || ''),
      subject: (doc.subject as string | null) ?? null,
      communication_medium: (doc.communication_medium as string | undefined),
      sender_full_name: (doc.sender_full_name as string | null) ?? null,
      bizhub_source_key: (doc.bizhub_source_key as string | null) ?? null,
      bizhub_read_result: (doc.bizhub_read_result as string | null) ?? null,
    })
  }

  const owner = String(doc?.owner ?? input.owner ?? '').trim()
  for (const key of collectKeys(input)) {
    const matched = classifySingleKey(key, owner)
    if (matched) return matched
  }

  const messageNumbers = extractMessageNumbers(doc)
  if (messageNumbers[0]) {
    return makeOrigin('wechat', SOURCE_ORIGIN_LABELS.wechat, null, {
      type: 'sourceKey',
      value: `${WECHAT_PREFIX}${messageNumbers[0]}`,
    })
  }

  if (doc?.is_opening === 'Yes' || doc?.voucher_type === 'Opening Entry' || Boolean(doc?.historical_inbound_date)) {
    return makeOrigin('opening')
  }

  if (owner && !isServiceAccount(owner)) {
    return makeOrigin('manual')
  }

  return makeOrigin('history')
}

// ---- 按需单条去重补读 Communication 群名与原消息跳转（无 N+1 列表风暴） ----
const commCache = new Map<string, CommMeta | null>()
const commInflight = new Map<string, Promise<CommMeta | null>>()

async function fetchCommMeta(lookup: CommLookup): Promise<CommMeta | null> {
  const scope = `${location.host}:${erpnextBoot.value?.user || ''}:${lookup.type}:${lookup.value}`
  if (commCache.has(scope)) return commCache.get(scope) ?? null
  const running = commInflight.get(scope)
  if (running) return running

  const task = (async (): Promise<CommMeta | null> => {
    try {
      let commName = lookup.type === 'name' ? lookup.value : ''
      if (lookup.type === 'mailKey') {
        const linked = await call<{ name: string }[]>('bizhub_erp.legacy_refs.mail_communications', {
          keys: JSON.stringify([lookup.value]),
        })
        commName = linked?.[0]?.name || ''
        if (!commName) {
          commCache.set(scope, null)
          return null
        }
      }
      const filters = commName ? { name: commName } : { bizhub_source_key: lookup.value }
      const rows = await call<CommMeta[]>('frappe.client.get_list', {
        doctype: 'Communication',
        fields: ['name', 'subject', 'communication_medium', 'sender_full_name', 'bizhub_source_key', 'bizhub_read_result'],
        filters,
        limit_page_length: 1,
      })
      const found = Array.isArray(rows) && rows[0]?.name ? rows[0] : null
      commCache.set(scope, found)
      return found
    } catch {
      commCache.set(scope, null)
      return null
    } finally {
      commInflight.delete(scope)
    }
  })()

  commInflight.set(scope, task)
  return task
}

/** 详情卡与抽屉共用的响应式来源标签：立即给出确定分类，有消息读权时异步补齐微信群名与原消息跳转链接。 */
export function useDocumentSourceOrigin(input: MaybeRefOrGetter<SourceOriginInput | null | undefined>): ComputedRef<SourceOrigin | null> {
  const resolved = ref<SourceOrigin | null>(null)
  let token = 0

  watch(
    () => {
      const value = toValue(input)
      if (!value) return null
      const doc = value.doc
      return {
        value,
        sig: JSON.stringify([
          value.doctype || doc?.doctype || '',
          doc?.name || '',
          doc?.bizhub_source_key || '',
          doc?.bizhub_source || '',
          doc?.bizhub_source_message || '',
          doc?.bizhub_todo_key || value.todoKey || '',
          doc?.owner || value.owner || '',
          doc?.is_opening || '',
          doc?.voucher_type || '',
          value.sourceKeys || [],
          erpnextBoot.value?.user || '',
        ]),
      }
    },
    (state) => {
      const currentToken = ++token
      if (!state) {
        resolved.value = null
        return
      }
      const base = resolveSourceOrigin(state.value)
      resolved.value = { kind: base.kind, label: base.label, meaning: base.meaning, to: base.to ?? null }
      if (!base.lookup || !hasPermission('messages.review')) return
      void fetchCommMeta(base.lookup).then((comm) => {
        if (currentToken !== token || !comm) return
        resolved.value = originFromCommunication(comm, base)
      })
    },
    { immediate: true },
  )

  return computed(() => resolved.value)
}

function resolveAttentionBase(item: AttentionItem, communication?: string | null): ResolvedSourceOrigin {
  const msg = messageSourceOf(item)
  const commName = String(communication || (msg && 'name' in msg ? msg.name : '')).trim()
  const todoSource = classifySingleKey(item.key, '')
  const rows = item.rows.map(row => classifySingleKey(row.bizhub_source_key || '', row.owner || ''))
  // 往来记录的名字只用来查原件，不能据此判定渠道。待审类型比迁入标记更具体。
  const known = [...rows, todoSource].find(source => source?.kind === 'mail' || source?.kind === 'wechat')
  const rowSource = rows.find(Boolean)
  if (rowSource && !known && rowSource.kind !== 'opening') return rowSource
  if (commName) {
    const channel = msg && !('name' in msg) ? ('mailId' in msg ? 'mail' : 'wechat') : 'history'
    const kind = known?.kind ?? channel
    return makeOrigin(kind, kind === 'history' ? '消息' : SOURCE_ORIGIN_LABELS[kind], null, { type: 'name', value: commName })
  }
  if (msg && 'mailId' in msg) {
    return makeOrigin('mail', SOURCE_ORIGIN_LABELS.mail, null, { type: 'mailKey', value: `${MAIL_PREFIX}${msg.mailId}` })
  }
  if (msg && 'messageId' in msg) {
    return makeOrigin('wechat', SOURCE_ORIGIN_LABELS.wechat, null, { type: 'sourceKey', value: `${WECHAT_PREFIX}${msg.messageId}` })
  }
  if (known) return known
  if (msg && 'reviewId' in msg) return makeOrigin('wechat')
  if (rowSource) return rowSource
  if (todoSource) return todoSource

  const rawDescriptions = item.rows.map(row => String(row.description || '')).join('\n')
  if (/\b(?:office_daily_reports|office-sync|office_archive_files):/i.test(rawDescriptions)) {
    return makeOrigin('office')
  }

  if (item.module !== OTHER_MODULE
    || item.scope.endsWith('-watch')
    || ['system', 'duty', 'sales-return-case', 'expense-claim'].includes(item.scope)) {
    return makeOrigin('system')
  }

  for (const row of item.rows) {
    const owner = String((row as unknown as { owner?: string }).owner || '').trim()
    if (owner && !isServiceAccount(owner)) return makeOrigin('manual')
  }

  return makeOrigin('history')
}

/** 工作台与手机待办事件卡的响应式来源标签。 */
export function useAttentionSourceOrigin(
  item: MaybeRefOrGetter<AttentionItem | null | undefined>,
  communication?: MaybeRefOrGetter<string | null | undefined>,
): ComputedRef<SourceOrigin | null> {
  const resolved = ref<SourceOrigin | null>(null)
  let token = 0

  watch(
    () => {
      const current = toValue(item)
      const comm = String(toValue(communication) || '').trim()
      if (!current) return null
      return { current, comm, sig: `${current.key}|${comm}|${erpnextBoot.value?.user || ''}` }
    },
    (state) => {
      const currentToken = ++token
      if (!state) {
        resolved.value = null
        return
      }
      const base = resolveAttentionBase(state.current, state.comm)
      resolved.value = { kind: base.kind, label: base.label, meaning: base.meaning, to: base.to ?? null }
      if (!base.lookup || !hasPermission('messages.review')) return
      void fetchCommMeta(base.lookup).then((comm) => {
        if (currentToken !== token || !comm) return
        resolved.value = originFromCommunication(comm, base)
      })
    },
    { immediate: true },
  )

  return computed(() => resolved.value)
}
