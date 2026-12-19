// 总管确认卡及回读、时间显示和旧会话清理。
import { call } from 'frappe-ui'
import { previewBusinessEdit } from './api'
import { erpnextBoot } from './erpnext/session'
import { dutyCommentMeta } from './erpnext/attention'
import type { PresentedView } from './dataView'
import { BEIJING_TIME_ZONE, parseServerTime } from '@bizhub-shared/snapshotFreshness'

export const DOCK_STORAGE_PREFIX = 'bizhub_director_dock:'

// 总管出的“请所有者确认”卡片：只展示要提交的内容；所有者本人点确认后，
// 页面用当前登录身份调现有待办处理/保存入口，预览指纹与原值由那些入口核对。
export type ConfirmChange = { field: string; label: string; before: unknown; after: unknown }
export type ConfirmCard = {
  card_version: 1
  title: string
  owner_quote: string
  can_confirm: boolean
  // 出卡助手写的一句建议与理由：只显示，确认时不回传。
  advice?: string
} & (
  | {
    kind: 'business_edit'; dataset_key: string; row_key: string; row_label: string
    patch: Record<string, unknown>; expected_original: Record<string, unknown>
    changes: ConfirmChange[]; warnings: string[]
    create?: boolean; reason?: string
  }
  | {
    kind: 'work_item_action'; item_key: string; note: string; preview_hash: string
    action: { action_id: string; label: string; writes: boolean }
    changes?: { label: string; before: string; after: string }[]
  }
)
export type ConfirmState = 'pending' | 'submitting' | 'reading' | 'unverified' | 'done' | 'stale' | 'forbidden' | 'failed' | 'dismissed'
export type ConfirmCardView = { action_id: string; card: ConfirmCard; state: ConfirmState; message?: string; acknowledged?: boolean }

export type DockMessage = {
  role: 'user' | 'assistant'
  content: string
  view?: PresentedView
  confirm?: ConfirmCardView
  id?: number
}

const nonEmpty = (value: unknown) => typeof value === 'string' && value.trim().length > 0
const plainObject = (value: unknown): value is Record<string, unknown> =>
  Boolean(value) && typeof value === 'object' && !Array.isArray(value)

// 卡片只接受这两种形状；缺少提交所需的轮次或原值就不渲染。
export function validateConfirmCard(card: unknown): { ok: true } | { ok: false; reason: string } {
  const value = card as Partial<ConfirmCard> & Record<string, unknown> | null
  if (!value || typeof value !== 'object' || value.card_version !== 1) return { ok: false, reason: 'invalid_card' }
  if (!nonEmpty(value.title) || !nonEmpty(value.owner_quote) || typeof value.can_confirm !== 'boolean') return { ok: false, reason: 'invalid_card' }
  if (value.kind === 'business_edit') {
    const patch = value.patch
    const original = value.expected_original
    if (!nonEmpty(value.dataset_key) || !nonEmpty(value.row_key) || !plainObject(patch) || !plainObject(original)) {
      return { ok: false, reason: 'invalid_card' }
    }
    const fields = Object.keys(patch)
    if (!fields.length) return { ok: false, reason: 'invalid_card' }
    if (value.create === true) {
      if (!nonEmpty(original.create_fingerprint)) return { ok: false, reason: 'invalid_card' }
    } else if (fields.some((field) => !(field in original))) {
      return { ok: false, reason: 'invalid_card' }
    }
    if (!Array.isArray(value.changes) || !Array.isArray(value.warnings)) return { ok: false, reason: 'invalid_card' }
    return { ok: true }
  }
  if (value.kind === 'work_item_action') {
    const action = value.action as Record<string, unknown> | undefined
    return nonEmpty(value.item_key) && nonEmpty(value.preview_hash) && plainObject(action)
      && nonEmpty(action.action_id) && nonEmpty(action.label)
      ? { ok: true } : { ok: false, reason: 'invalid_card' }
  }
  return { ok: false, reason: 'invalid_card' }
}

// 确认时提交的请求：待办处理带卡片上的预览指纹；改账带卡片上的原值与所有者原话。
// 编辑人不填，由保存入口取当前登录身份。
export function confirmRequest(card: ConfirmCard, acknowledged: boolean) {
  if (card.kind === 'work_item_action') {
    return {
      kind: 'work_item_action' as const,
      body: {
        item_key: card.item_key, action_id: card.action.action_id, note: card.note || null,
        expected_preview_hash: card.preview_hash,
      },
    }
  }
  return {
    kind: 'business_edit' as const,
    body: {
      dataset_key: card.dataset_key,
      row_key: card.row_key,
      patch: { ...card.patch },
      expected_original: { ...card.expected_original },
      ...(card.create ? { create: true } : {}),
      reason: (nonEmpty(card.reason) ? card.reason!.trim() : `所有者在总管对话里确认，原话：${card.owner_quote}`).slice(0, 500),
      acknowledge_warnings: card.warnings.length > 0 && acknowledged,
    },
  }
}

// 入口的回应 → 卡片状态：409 是待办刚变过或原值变了，不会盖掉别人的修改。
export function confirmOutcome(
  kind: ConfirmCard['kind'],
  error: { status?: number; detail?: unknown } | null,
  created = false,
): { state: ConfirmState; message: string } {
  if (!error) {
    if (kind === 'work_item_action') return { state: 'done', message: '已按你的选择处理并回读，这条待办会从“要你处理”里消失。' }
    if (created) return { state: 'done', message: '已新建并回读，单据时间线已留痕。' }
    return { state: 'done', message: '已保存并回读，页面上能看到这次修改留痕。' }
  }
  const detail = plainObject(error.detail) ? String(error.detail.message || '') : String(error.detail || '')
  if (error.status === 403) return { state: 'forbidden', message: '当前账号没有这项权限，没有写入任何数据。' }
  if (error.status === 409) {
    const fallback = kind === 'work_item_action'
      ? '这条待办刚变过或已经处理了。'
      : created
        ? '这张单据已经建过或内容已变化。'
        : '这条记录刚被改过。'
    return {
      state: 'stale',
      message: `${detail || fallback}请再问一次总管，按最新情况重新出卡。`,
    }
  }
  return { state: 'failed', message: detail || '提交失败，没有写入任何数据，请稍后重试。' }
}

export function newDockId(prefix: string) {
  const random = typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID().replace(/-/g, '')
    : `${Date.now().toString(36)}${Math.random().toString(36).slice(2)}`
  return `${prefix}_${random.slice(0, 24)}`
}

export const activeReadbacks = new Set<() => Promise<void>>()

export function directorCards(
  messages: () => DockMessage[],
  isStreaming: () => boolean,
  persist: () => void,
  scrollToEnd: () => void,
  applyBusinessEdit: typeof import('./api').applyBusinessEdit,
  applyWorkItemAction: typeof import('./api').applyWorkItemAction,
) {
  function insertCard(content: { confirm: ConfirmCardView }) {
    const thread = messages()
    const last = thread[thread.length - 1]
    const card: DockMessage = { role: 'assistant', content: '', ...content }
    if (isStreaming() && last?.role === 'assistant' && !last.confirm) {
      thread.splice(thread.length - 1, 0, card)
    } else {
      thread.push(card)
    }
    persist()
    scrollToEnd()
  }

  function updateConfirm(actionId: string, patch: Partial<ConfirmCardView>) {
    const message = messages().find((item) => item.confirm?.action_id === actionId)
    if (!message?.confirm) return
    message.confirm = { ...message.confirm, ...patch }
    persist()
  }

  // 回执只在当前卡片的生命周期内使用。结果不明时只允许重读，绝不再次调用写口。
  const receipts = new WeakMap<ConfirmCard, Record<string, any>>()
  const latest = (view: ConfirmCardView) => messages().find(m => m.confirm?.action_id === view.action_id)?.confirm

  async function verify(card: ConfirmCard) {
    const result = receipts.get(card)
    if (card.kind === 'work_item_action') {
      if (result?.item_key !== card.item_key || result?.action?.action_id !== card.action.action_id) return false
      const read = result.readback
      if (result.status === 'handed_off' && read?.owner_words?.feedback_id) {
        const reply = await call<{ content: string }>('frappe.client.get', {
          doctype: 'Comment', name: read.owner_words.feedback_id,
        })
        const meta = dutyCommentMeta(reply.content)
        return !!result.actor && meta?.actor === result.actor && meta?.item_key === card.item_key
          && meta?.event_key === read.owner_words.event_key && meta?.text === card.note.trim()
      }
      return result.status === 'applied' && (read?.verified === true || read?.formal_readback_verified === true)
    }
    if (result && (!result.saved || result.dataset_key !== card.dataset_key || (!card.create && result.row_key !== card.row_key))) return false
    const patch = result?.preview?.normalized_patch || card.patch
    // 自动编号的新单不能靠名称片段、备注或近似金额认领。回执丢失只凭明确主键查证。
    const explicit = patch.doctype && patch.fields?.name ? patch.doctype + ':' + patch.fields.name : ''
    const row = card.create ? result?.row_key || explicit : card.row_key
    if (!row) return false
    // 新建预览不是落账结果。用回执中的单据地址直接读原单，对照提交的字段和子表。
    if (card.dataset_key === 'erpnext.document') {
      const key = String(row).replace(/^erpnext\.document:/, '')
      const pos = key.indexOf(':')
      if (pos < 1 || !key.slice(pos + 1)) return false
      const doctype = key.slice(0, pos), name = key.slice(pos + 1)
      const doc = await call<Record<string, unknown>>('frappe.client.get', { doctype, name })
      if (doc.doctype !== doctype || doc.name !== name || doc.docstatus === 2) return false
      const matches = (actual: unknown, fields: unknown): boolean => plainObject(actual) && plainObject(fields)
        && Object.entries(fields).every(([k, v]) => Object.prototype.hasOwnProperty.call(actual, k) && actual[k] === v)
      if (patch.fields && !matches(doc, patch.fields)) return false
      if (card.create) {
        if (patch.doctype !== doctype || !patch.fields || (patch.submit != null && doc.docstatus !== Number(patch.submit))) return false
        return Object.entries(patch.tables || {}).every(([table, values]) => {
          const records = doc[table]
          return Array.isArray(values) && Array.isArray(records) && records.length === values.length
            && values.every((fields, i) => matches(records[i], fields))
        })
      }
      if (patch.docstatus != null && doc.docstatus !== patch.docstatus) return false
      if (patch.status != null && doc.status !== patch.status) return false
      if (!patch.rows?.length) return Boolean(patch.fields && Object.keys(patch.fields).length || patch.docstatus != null || patch.status != null)
      const children = Object.values(doc).filter(Array.isArray).flat().filter(plainObject)
      return patch.rows.every(({ row, ...fields }: Record<string, unknown>) => {
        const line = children.find(child => child.name === row)
        return Boolean(line) && matches(line, fields)
      })
    }
    const { data } = await previewBusinessEdit({ dataset_key: card.dataset_key, row_key: row, patch })
    if (data?.row_key !== row || data?.dataset_key !== card.dataset_key || !data?.original_row) return false
    const original = data.original_row
    return Object.keys(patch).every(field => Object.prototype.hasOwnProperty.call(original, field)
      && JSON.stringify(original[field]) === JSON.stringify(patch[field]))
  }

  async function confirmCard(view: ConfirmCardView, acknowledged: boolean) {
    const confirm = latest(view)
    if (!confirm || confirm !== view || !confirm.card.can_confirm || !erpnextBoot.value?.user) return
    const { action_id: id, card } = confirm
    const retryRead = confirm.state === 'unverified'
    if (!retryRead && !erpnextBoot.value.bizhub_page_write) return
    if (!retryRead && confirm.state !== 'pending' && confirm.state !== 'failed') return
    if (!retryRead && card.kind === 'business_edit' && card.warnings.length && !acknowledged) return
    const account = erpnextBoot.value
    const current = () => erpnextBoot.value === account && latest(view)?.card === card
    if (!retryRead) {
      updateConfirm(id, { state: 'submitting', acknowledged })
      const request = confirmRequest(card, acknowledged)
      try {
        const response = request.kind === 'work_item_action' ? await applyWorkItemAction(request.body) : await applyBusinessEdit(request.body)
        if (!current()) return
        receipts.set(card, response.data)
      } catch (reason: any) {
        if (!current()) return
        const status = reason?.response?.status
        if ([400, 403, 409, 422].includes(status)) {
          updateConfirm(id, confirmOutcome(card.kind, { status, detail: reason.response.data?.detail }, card.kind === 'business_edit' && !!card.create))
          return
        }
      }
    }
    if (!current()) return
    updateConfirm(id, { state: 'reading', message: '正在回读…' })
    let verified = false
    try {
      const [matches] = await Promise.all([verify(card), ...Array.from(activeReadbacks, refresh => refresh())])
      verified = matches
    } catch { /* 保持待核对，重读不触发提交 */ }
    if (!current()) return
    if (verified) {
      receipts.delete(card)
      updateConfirm(id, { state: 'done', message: card.kind === 'work_item_action' ? '已处理，结果已核对。' : '已保存，结果已核对。' })
    } else updateConfirm(id, { state: 'unverified', message: card.kind === 'business_edit' && card.create && !receipts.has(card)
      ? '没收到新单号，请先核对原单，切勿重复新建。' : '结果待核对' })
  }

  function dismissCard(confirm: ConfirmCardView) {
    if (latest(confirm) !== confirm || !confirm.card.can_confirm || (confirm.state !== 'pending' && confirm.state !== 'failed')) return
    updateConfirm(confirm.action_id, { state: 'dismissed', message: '你选了不提交，没有写入任何数据。' })
  }

  return { insertCard, confirmCard, dismissCard }
}

type DockStorage = Pick<Storage, 'getItem' | 'setItem' | 'removeItem' | 'key' | 'length'>

export function dockStorageKey(account: string) {
  return `${DOCK_STORAGE_PREFIX}${account}`
}

// Logout clears legacy per-account dock cache cleanly.
export function clearDockStorage(storage: DockStorage, keepAccount: string | null = null) {
  const keep = keepAccount === null ? null : dockStorageKey(keepAccount)
  const keys: string[] = []
  for (let index = 0; index < storage.length; index += 1) {
    const key = storage.key(index)
    if (key && key.startsWith(DOCK_STORAGE_PREFIX) && key !== keep) keys.push(key)
  }
  keys.forEach((key) => storage.removeItem(key))
}

// 北京时间到分钟：2026-09-25 10:00（全站北京时间口径，不随电脑时区变，#3880）。
const BEIJING_MINUTE = new Intl.DateTimeFormat('sv-SE', {
  timeZone: BEIJING_TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
export function formatMinute(iso: string) {
  const value = parseServerTime(iso)
  return value ? BEIJING_MINUTE.format(value) : ''
}

export function snapshotLabel(generatedAt: string) {
  const text = formatMinute(generatedAt)
  return text ? `截至 ${text}（快照）` : '快照'
}
