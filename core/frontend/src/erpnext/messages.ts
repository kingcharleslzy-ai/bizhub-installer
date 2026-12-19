// 消息（群消息、邮件）直读 ERPNext 往来记录（Communication），数据在哪照消息块第二条线的说明
// （共享笔记 workbench-erpnext-data-map-20261129.md 第 3、5 节）：
// - 群消息来源键 opening:wechat_messages:<号>，邮件 opening:mail_messages:<号>，都是收到（Received）；搬进来的老消息类型栏是空的，只按来源键认。
// - 状态用自带的：Open 没读完、Linked 已入账、Closed 不用记；关联事项另读工作台，不改写读单结果。
// - 标题、建议在这条消息最新那条带 data-bizhub-presentation 标记的【读单】评论：第一行是标题，“建议：”开头那行是建议。
// - 分类是自带标签 _user_tags（固定 11 个词）；原图是挂在它上的私有附件；挂了哪些单在 timeline_links，只挂一张时也写在 reference_doctype/reference_name。
// 声明的例外（消息内容不在本机留存，见 docs/current-contracts/management-access.md）：消息正文和读单评论的读法不带缓存键，每次现读。
import { MESSAGE_FAILURE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { useCall, useDoc, useList } from 'frappe-ui'
import { watch } from 'vue'
import { lineSummary, type DocLine } from './lineDetails'
import { humanRemarks, markedJson, shortDate, sayStatus, useViewList, viewListCall, type DocumentFile } from './documents'
import { erpnextBoot } from './session'

export const WECHAT_PREFIX = 'opening:wechat_messages:'
export const MAIL_PREFIX = 'opening:mail_messages:'
export const MESSAGE_TAGS = ['销售', '采购', '收付款', '库存', '生长', '加工', '外协', '物流', '办公', '闲聊', '其他']
export const DIRECT_FAILURE_LIMIT = 500
export const OPEN_CANDIDATE_LIMIT = 500

export interface MessageRow {
  name: string
  subject: string | null
  sender_full_name?: string | null
  sender?: string | null
  communication_date: string
  status: string
  _user_tags?: string | null
  content?: string | null
  bizhub_source_key?: string | null
  communication_medium?: string
  email_account?: string | null
  reference_doctype?: string | null
  reference_name?: string | null
  /** 读单状态（recalled＝发的人撤回了）。 */
  bizhub_read_state?: string | null
  bizhub_read_result?: string | null
}
export interface MessageDoc extends MessageRow {
  timeline_links?: { link_doctype: string; link_name: string }[]
}
export interface ReadComment { name: string; reference_name: string; content: string; creation: string }
export interface ReviewTodo { name: string; reference_name: string; description?: string | null; bizhub_todo_key?: string | null }

export type MessageSource =
  | { key: string; label: string; channel: 'wechat' }
  | { key: string; label: string; channel: 'mail'; account?: string }
export interface EmailAccount { name: string; email_account_name?: string; email_id?: string }
/** 页面上的状态：active 全部（不含不用记）、attention 有待办、reply_required 待回复（只有邮件，读法见页面）、failed 读单出错、pending 没读完、done 已入账、ignored 不用记、all 全部（含不用记）。 */
export type MessageStatus = 'active' | 'attention' | 'reply_required' | 'failed' | 'pending' | 'done' | 'ignored' | 'all'

const LIST_FIELDS = ['name', 'subject', 'sender_full_name', 'sender', 'communication_date', 'status', '_user_tags', 'content',
  'bizhub_source_key', 'reference_doctype', 'reference_name', 'bizhub_read_state']

export const isMail = (row: Pick<MessageRow, 'bizhub_source_key' | 'communication_medium'>) =>
  row.communication_medium === 'Email' || Boolean(row.bizhub_source_key?.startsWith(MAIL_PREFIX))

export function sourceForMessage(row: MessageRow, sources: MessageSource[]) {
  if (isMail(row)) return sources.find((source) => source.channel === 'mail' && (!source.account || source.account === row.email_account))
  if (row.bizhub_source_key?.startsWith(WECHAT_PREFIX)) return sources.find((source) => source.channel === 'wechat' && source.label === row.subject)
}

/** 无编号旧待办只能就地查看，不伪造工作台编号。 */
export function useUnnumberedMessageTodos() {
  return useList<ReviewTodo>({
    doctype: 'ToDo',
    fields: ['name', 'reference_name', 'description', 'bizhub_todo_key'],
    filters: { reference_type: 'Communication', status: 'Open', bizhub_todo_key: ['is', 'not set'] } as never,
    orderBy: 'creation desc',
    limit: 5000,
  })
}

/** 配置里的每个群各取最新一条。无企业群名单时，用近期可见的有名群。 */
export function useRecentWechat(group?: string) {
  return useList<{ name: string; subject: string; communication_date: string }>({
    doctype: 'Communication',
    fields: ['name', 'subject', 'communication_date'],
    filters: { bizhub_source_key: ['like', `${WECHAT_PREFIX}%`], sent_or_received: 'Received',
      subject: group || ['not like', '%@chatroom'] } as never,
    orderBy: 'communication_date desc, name desc',
    limit: group ? 1 : 300,
    cacheKey: ['desktop-recent-wechat', group || 'named'],
  })
}

export function useIncomingEmailAccounts() {
  return useList<EmailAccount>({
    doctype: 'Email Account',
    fields: ['name', 'email_account_name', 'email_id'],
    filters: { enable_incoming: 1 },
    orderBy: 'name asc',
    limit: 100,
    cacheKey: ['desktop-incoming-email-accounts'],
  })
}

function mailFilters(account?: string) {
  return { communication_medium: 'Email', communication_type: 'Communication', ...(account ? { email_account: account } : {}) }
}

export function useLatestIncomingMail() {
  return useList<MessageRow>({
    doctype: 'Communication', fields: ['name', 'subject', 'communication_date', 'sender_full_name', 'status'],
    filters: { ...mailFilters(), sent_or_received: 'Received' } as never,
    orderBy: 'communication_date desc, name desc', limit: 1, immediate: false,
  })
}

/** 待回复清单用的是老邮件号，多邮箱时按同一个原生账户字段核归属。 */
export function useMailboxReplies(account: string | undefined, keys: string[], search: string, tag: string) {
  return useList<{ name: string; bizhub_source_key: string }>({
    doctype: 'Communication',
    fields: ['name', 'bizhub_source_key'],
    filters: { ...mailFilters(account), bizhub_source_key: ['in', keys],
      ...(search ? { content: ['like', `%${search}%`] } : {}),
      ...(tag ? { _user_tags: ['like', `%${tag}%`] } : {}) } as never,
    limit: keys.length,
  })
}

interface MessageFilter {
  source: MessageSource; status: MessageStatus; tag?: string; search: string; reviewNames: string[]; failedNames: string[]
}

// 页面取数合同（#4271）：消息列表读消息页（messages.review）登记的来源，筛选只写在目录里，总管（老板和管理员本人会话）照同一份取数。
const VIEW = 'messages.review'
function scopeParams(options: Pick<MessageFilter, 'source' | 'search' | 'tag'>): Record<string, unknown> {
  const source = options.source
  return { ...(source.channel === 'mail' ? { mailbox: source.account } : { group: source.label }), q: options.search,
    ...(options.tag && MESSAGE_TAGS.includes(options.tag) ? { tag: options.tag } : {}) }
}

/** 页面上的状态换成登记的哪条来源、带什么条件。“全部”读回全部状态（页面 readStatus），待回复不读这份列表。 */
function messageSource(options: MessageFilter): [sourceId: string, params: Record<string, unknown>] {
  const channel = options.source.channel
  const params = scopeParams(options)
  if (options.status === 'attention') return [`${channel}_named`, { ...params, names: options.reviewNames }]
  // 读单出错：由仍然打开的消息状态和出错评论共同确定。
  if (options.status === 'failed') return [`${channel}_named`, { ...params, state: 'Open', names: options.failedNames }]
  if (options.status === 'pending') return [channel, { ...params, state: 'Open', exclude: options.reviewNames }]
  if (options.status === 'done') return [channel, { ...params, state: 'Linked' }]
  if (options.status === 'ignored') return [channel, { ...params, state: 'Closed' }]
  return [channel, params]
}

/** 只取候选消息名，群、邮箱、状态、搜索和标签都与分页共用（筛选取同一条登记，栏位和条数按要数的名单定）。 */
export function useMessageMatches(options: MessageFilter) {
  const names = options.status === 'attention' ? options.reviewNames : options.failedNames
  const [sourceId, params] = messageSource(options)
  return useList<MessageRow>({
    doctype: 'Communication', fields: options.tag ? [...LIST_FIELDS, ...(options.source.channel === 'wechat' ? ['bizhub_read_result'] : ['communication_medium'])] : ['name'],
    filters: viewListCall(VIEW, sourceId, params).filters as never,
    orderBy: 'communication_date desc, name desc', limit: Math.max(1, names.length),
  })
}

/** 一页 100 条再多一条判断有没有下一页（条数写在登记里）。 */
export function useMessagePage(options: MessageFilter & { page: number; pageSize: number }) {
  const [sourceId, params] = messageSource(options)
  return useViewList<MessageRow>(VIEW, sourceId, () => params, { start: (options.page - 1) * options.pageSize })
}

/** 地址上点名的那一条（群消息号、邮件号、老待审单号）换算成往来记录。 */
export function useLinkedMessage(link: { messageId?: number; mailId?: number; reviewId?: number }) {
  if (link.reviewId) {
    return useList<ReviewTodo>({
      doctype: 'ToDo',
      fields: ['name', 'reference_name', 'description', 'bizhub_todo_key'],
      filters: { reference_type: 'Communication', bizhub_todo_key: ['like', `wechat-review:%:${link.reviewId}`] } as never,
      limit: 1,
      cacheKey: ['desktop-message-review-link', link.reviewId],
    })
  }
  if (link.mailId) {
    return useCall<{ name: string; reference_name?: string }[], { keys: string }>({
      url: '/api/v2/method/bizhub_erp.legacy_refs.mail_communications', method: 'GET',
      params: () => ({ keys: JSON.stringify([`${MAIL_PREFIX}${link.mailId}`]) }),
      cacheKey: ['desktop-message-mail-link', link.mailId],
    })
  }
  const key = `${WECHAT_PREFIX}${link.messageId}`
  return useList<{ name: string; reference_name?: string }>({
    doctype: 'Communication',
    fields: ['name'],
    filters: { bizhub_source_key: key } as never,
    limit: 1,
    cacheKey: ['desktop-message-source-link', key],
  })
}

/** 这几条消息各自最新的【读单】评论（标题、建议）。 */
export function useReadComments(names: string[]) {
  return useList<ReadComment>({
    doctype: 'Comment',
    fields: ['name', 'reference_name', 'content', 'creation'],
    filters: { reference_doctype: 'Communication', comment_type: 'Comment', reference_name: ['in', names.length ? names : ['']],
      content: ['like', '%data-bizhub-presentation%'] } as never,
    orderBy: 'creation desc',
    limit: Math.max(names.length * 3, 20),
  })
}

/** 当前信息源已直接标为读单出错的打开消息，不与普通待读消息抢候选额度。 */
export function useDirectParseFailures(source: MessageSource, search: string, tag: string) {
  return useViewList<{ name: string; bizhub_read_state: string }>(VIEW, `${source.channel}_read_failed`, () => scopeParams({ source, search, tag }))
}

/** 当前信息源仍待读单状态明确的打开消息；只对这批候选补查是否已有出错评论（评论在总管禁查名单里，总管暂取不到这一步）。 */
export function useOpenFailureCandidates(source: MessageSource, search: string, tag: string) {
  return useViewList<{ name: string; bizhub_read_state: string }>(VIEW, `${source.channel}_reading`, () => scopeParams({ source, search, tag }))
}

export interface ParseFailure { name: string; reference_name: string; content?: string; creation: string }
const FAILURE_FILTER = { reference_doctype: 'Communication', comment_type: 'Comment', content: ['like', '%【读单出错】%'] }
export function useParseFailuresAmong(names: string[]) {
  if (!names.length) return null
  return useList<ParseFailure>({
    doctype: 'Comment',
    fields: ['name', 'reference_name', 'creation'],
    filters: { ...FAILURE_FILTER, reference_name: ['in', names] } as never,
    groupBy: 'reference_name',
    orderBy: 'creation desc',
    limit: names.length,
  })
}

/** 这一条消息最近一次读单出错（带原因）。 */
export function useParseFailureOf(message: string) {
  return useList<ParseFailure>({
    doctype: 'Comment',
    fields: ['name', 'reference_name', 'content', 'creation'],
    filters: { ...FAILURE_FILTER, reference_name: message } as never,
    orderBy: 'creation desc',
    limit: 1,
  })
}

/** 详情：整条往来记录（含挂接的单）。 */
export function useMessageDoc(name: string) {
  return useDoc<MessageDoc>({ doctype: 'Communication', name })
}

const unescapeMarkdown = (value: string) => value.replace(/\\([\\`*_{}\[\]()#+.!-])/g, '$1')

const readCommentText = (value: string) => value
  .replace(/图片内容已由 Agent 读取/g, '图片内容已自动识别')
  .replace(/Owner 已确认来源关系/g, '系统已核实来源关联')
  .replace(/Agent 已(?:确认的|明确)上下文关系/g, '系统已核实上下文关联')
  .replace(/正式 Owner 已完成写入和回读/g, '已完成正式入账与核对')
  .replace(/如原文与正式值仍不一致，再从纠错入口处理/g, '如原文与账面仍不一致，可从更正入口处理')
  .replace(/Agent 技术异常/g, '自动读单异常')
  .replace(/Agent 尚未形成可展示的业务理解。/g, '暂未形成可展示的业务摘要。')

// 只在当前登录会话的内存里复用解析结果。
const textLinesCache = new Map<string, readonly string[]>()
const readPresentationCache = new Map<string, { payload: Record<string, any> | null; explanation: ReadExplanation; skipped: SkippedLine[] }>()
watch(erpnextBoot, () => {
  textLinesCache.clear()
  readPresentationCache.clear()
}, { flush: 'sync' })

function remember<T>(cache: Map<string, T>, key: string, limit: number, compute: () => T): T {
  let value: T
  if (cache.has(key)) {
    value = cache.get(key)!
    cache.delete(key)
  } else {
    value = compute()
  }
  cache.set(key, value)
  if (cache.size > limit) cache.delete(cache.keys().next().value!)
  return value
}

/** HTML 拆成几行纯文字：去掉样式、脚本、页头；老邮件搬迁时整段网页被转义过一次（&lt;html&gt;…），先还原再取字。 */
export function textLines(html: string | null | undefined): readonly string[] {
  const key = String(html || '')
  return remember(textLinesCache, key, 1000, () => {
    let raw = key
    if (/&lt;\s*\/?\s*(html|head|body|div|p|br|meta|style|table|span|font)\b/i.test(raw)) {
      raw = new DOMParser().parseFromString(raw, 'text/html').documentElement.textContent || ''
    }
    const page = new DOMParser().parseFromString(
      raw.replace(/<br\s*\/?>/gi, '\n').replace(/<\/(p|div|li|tr|h\d)>/gi, '\n'), 'text/html')
    page.querySelectorAll('style, script, head, title').forEach((node) => node.remove())
    return Object.freeze((page.body.textContent || '').split('\n')
      .map((line) => unescapeMarkdown(line).replace(/\s+/g, ' ').trim()).filter(Boolean))
  })
}

interface MessageStockEntry {
  name: string
  posting_date: string
  stock_entry_type: string
  items: DocLine[]
}

export function stockMessageSummary(entry: MessageStockEntry) {
  return [shortDate(entry.posting_date), sayStatus(entry.stock_entry_type), lineSummary(entry.items)].filter(Boolean).join(' · ')
}

/** 部分入库单只在原单留下来源消息，往来记录自己的时间线没有反向挂接。 */
export function useMessageStockEntries(sourceIds: string[]) {
  return useList<MessageStockEntry>({
    doctype: 'Stock Entry',
    fields: ['name', 'posting_date', 'stock_entry_type', { items: ['item_name', 'qty', 'uom', 'batch_no'] }] as never,
    filters: { docstatus: 1, bizhub_source_message: ['in', sourceIds] } as never,
    cacheKey: ['desktop-message-stock', ...sourceIds], limit: 0,
  })
}

export function readHeadline(read: ReadComment | undefined, stock?: MessageStockEntry[]) {
  if (!read) return ''
  const { payload } = readPresentation(read)
  const formal = payload?.formal_result
  if (payload?.source?.channel === 'wechat' && formal?.status === 'recorded') {
    const sections = formal.sections
    const rows = sections?.length === 1 ? sections[0]?.rows : undefined
    if (stock?.length === 1 && rows?.length === 1 && rows[0].doc_label === '库存单') return stockMessageSummary(stock[0]!)
    const summary = plainLine(formal.summary)
    if (summary) return [payload.business_date && shortDate(payload.business_date), summary].filter(Boolean).join(' · ')
  }
  return plainLine((textLines(read.content)[0] || '').replace(/^【读单】/, ''))
}

export function messageStockSources(doc: MessageRow | null, read?: ReadComment): string[] {
  if (!doc?.bizhub_source_key?.startsWith(WECHAT_PREFIX)) return []
  const pack = read && readPresentation(read).payload?.event_package
  const ids = Array.isArray(pack?.source_ids) ? pack.source_ids : []
  return [...new Set([doc.bizhub_source_key.slice(WECHAT_PREFIX.length), ...ids].map(String).filter(id => /^\d+$/.test(id)))].sort()
}
export function readAdvice(read: ReadComment | undefined) {
  return read ? readCommentText(textLines(read.content).find((line) => line.startsWith('建议：')) || '').slice(3).trim() : ''
}
/** 已入账里的细分：读单明确标成关联上下文、或同包里的补充证据，显示“已关联”。办没办完只看自带状态（后端唯一判定口写的）。 */
export function isContextMessage(row: MessageRow, read?: ReadComment) {
  if (isMail(row)) return false
  if (row.bizhub_read_result) {
    try {
      const type = JSON.parse(row.bizhub_read_result)?.parsed_type
      if (type === 'business_agent_linked_context' || type === 'business_agent_review_context') return true
    } catch { /* 老消息可能没有结构化读单结果，仍可看已确认的同簇展示。 */ }
  }
  const payload = read && readPresentation(read).payload
  if (!payload) return false
  const sourceId = row.bizhub_source_key?.slice(WECHAT_PREFIX.length)
  const role = payload.source_evidence?.find((item: any) => String(item.id) === sourceId)?.context_role
  return (role === 'supporting_evidence' && String(payload.event_package?.canonical_source_id) !== sourceId)
    || Boolean(row.content && read!.content.includes('|c:other|'))
}
export function messageTags(row: MessageRow, read?: ReadComment) {
  if (isContextMessage(row, read)) return []
  return String(row._user_tags || '').split(',').map((item) => item.trim()).filter((item) => MESSAGE_TAGS.includes(item))
}
/** 挂了哪些单：时间线挂接，再加 reference 那一张，去重。 */
export function linkedDocuments(doc: MessageDoc | null | undefined) {
  if (!doc) return []
  const rows = [...(doc.timeline_links || []).map((link) => ({ doctype: link.link_doctype, name: link.link_name }))]
  if (doc.reference_doctype && doc.reference_name) rows.push({ doctype: doc.reference_doctype, name: doc.reference_name })
  const seen = new Set<string>()
  return rows.filter((row) => row.doctype && row.name && row.doctype !== 'Communication' && !seen.has(`${row.doctype}:${row.name}`) && seen.add(`${row.doctype}:${row.name}`))
}

/** 读单评论里藏着的整份展示（读单线照值班台的写法藏成 data-bizhub-presentation 标记，里面的 payload_json 是读单那时的完整判断）。
 * 摆给人看的几段：依据（读单怎么理解这几条、为什么归成一件事）、要核对的地方、人工纠正留痕、技术留痕。读不出就都空着，页面不显示那一段。 */
export interface ReadExplanation { reason: string; basis: string[]; risks: string[]; corrections: string[]; technical: string[] }
const PRESENTATION_MARK = /data-bizhub-presentation="([^"]*)"/
function presentationPayload(content: string): Record<string, any> | null {
  const stored = markedJson(content, PRESENTATION_MARK)
  if (!stored) return null
  try {
    return typeof stored.payload_json === 'string' ? JSON.parse(stored.payload_json) : stored.payload_json || stored
  } catch {
    return null
  }
}
function readPresentation(read: ReadComment) {
  return remember(readPresentationCache, `${read.name}:${read.creation}`, 200, () => {
    const payload = presentationPayload(read.content)
    return { payload, explanation: explainPresentation(payload), skipped: skippedPresentation(payload) }
  })
}
// 程序给每条来源加的“#消息号 ”前缀不给人看。
const plainLine = (value: unknown) => humanRemarks(readCommentText(unescapeMarkdown(String(value ?? '')))
  .replace(/#\d+\s*/g, '').trim())
export function readExplanation(read: ReadComment | undefined): ReadExplanation {
  return read ? readPresentation(read).explanation : explainPresentation(null)
}
function explainPresentation(payload: Record<string, any> | null): ReadExplanation {
  if (!payload) return { reason: '', basis: [], risks: [], corrections: [], technical: [] }
  const understanding = payload.agent_understanding || {}
  const observations: any[] = Array.isArray(understanding.observations) ? understanding.observations : []
  const basis = observations.map((item) => [item.business_type, item.summary].map(plainLine).filter(Boolean).join('：')).filter(Boolean)
  if (!basis.length && understanding.summary) basis.push(plainLine(understanding.summary))
  const pack = payload.event_package || {}
  if (Number(pack.message_count) > 1 && plainLine(pack.relation_basis_label)) basis.push(`这 ${pack.message_count} 条按“${plainLine(pack.relation_basis_label)}”归成一件事`)
  const reviewItems: any[] = Array.isArray(payload.review?.items) ? payload.review.items : []
  const risks = reviewItems.map((item) => plainLine(item.reason || item.summary || item.message)).filter(Boolean)
  const corrections = (Array.isArray(payload.differences) ? payload.differences : [])
    .map((item: any) => [item.business_type, item.status].map(plainLine).filter(Boolean).join('：')).filter(Boolean)
  const tech = payload.technical || {}
  const technical = tech.status === 'ok' ? [] : [plainLine(tech.status_label), plainLine(tech.message)].filter(Boolean)
  const reason = observations.flatMap(item => plainLine(item.summary).split(/[。；]/))
    .find(line => /未证实|不确定|推断|推测|推算|暂按|最可能/.test(line)) || ''
  return { reason, basis: basis.filter(Boolean), risks, corrections, technical }
}

/** 【读单出错】评论 → 第几次、原因（给人看的几行）。 */
export function failureLines(failure: ParseFailure | undefined) {
  if (!failure) return { head: '', reasons: [] as string[] }
  const lines = textLines(failure.content)
  const attempt = lines[0]?.match(/^(?:【读单出错】\s*)?第\s*(\d+)\s*次/)
  const head = attempt ? `第 ${attempt[1]} 次` : ''
  const causes = lines.slice(1).filter((line) => !line.startsWith('读单程序'))
  const reasons = new Set((causes.length ? causes : [lines[0] || '']).map((line) => {
    if (/\bsales_pricing_pair\b/i.test(line)) return '销售单价与开票计价方式核对未通过，等待复核'
    const failureLabel = MESSAGE_FAILURE_LABELS.find(({ pattern }) => pattern.test(line))
    if (failureLabel) return failureLabel.label
    if (/\b(?:ReviewExperienceIdempotencyConflict|review_experience_event_unique_identity_conflict)\b/i.test(line)) {
      return '审核留痕重复，等待自动收尾'
    }
    return '自动读单核对未通过，已交值班台复核'
  }))
  return { head, reasons: [...reasons] }
}

/** 这一页里只有图没有字的消息挂的原图（聊天流里画缩略图）；搬迁留的老系统存档不算。 */
export function useMessageImages(names: string[]) {
  return useList<DocumentFile>({
    doctype: 'File',
    fields: ['name', 'file_name', 'file_url', 'thumbnail_url', 'attached_to_name'],
    filters: { attached_to_doctype: 'Communication', attached_to_name: ['in', names.length ? names : ['']],
      file_name: ['not like', 'legacy-%.json'] } as never,
    orderBy: 'creation asc',
    limit: Math.max(names.length * 4, 20),
    cacheKey: ['desktop-message-images', ...names],
  })
}

/** 明确作为补充证据的消息显示关联状态，仍有待办或读单失败时优先提示。 */
export type MessageState = '已入账' | '读单出错' | '没读完' | '不用记' | '已撤回' | '已关联'
export function messageState(row: MessageRow, open: { failed: boolean }, read?: ReadComment): MessageState {
  if (row.bizhub_read_state === 'recalled') return '已撤回'
  if (row.status === 'Closed') return '不用记'
  if (row.status === 'Linked') return isContextMessage(row, read) ? '已关联' : '已入账'
  return open.failed ? '读单出错' : '没读完'
}

// 读单写给程序看的话（交给哪个负责方、回读、展示版本……）不上页面；一句里有这些词，这句整句不显示。
const PROGRAM_WORDS = /Owner|Agent|回读|展示版本|读单程序|presentation|payload/i
/** 读单建议说成人话：去掉程序话那几句和“#消息号”。 */
export function humanAdvice(read: ReadComment | undefined) {
  const advice = readAdvice(read)
  if (/^已完成正式入账与核对[；;，,。]\s*如原文与账面仍不一致，可从更正入口处理[。.]?$/.test(advice)) return ''
  return advice.split(/(?<=[。；;])/).map((part) => part.replace(/#\d+\s*/g, '').trim())
    .filter((part) => part && !PROGRAM_WORDS.test(part)).map(plainLine).join('')
}

/** 跳过的话：读单结果里写了哪几句没记、为什么（读单线补出来以前是空的，页面不显示这一段）。 */
export interface SkippedLine { text: string; reason: string }
export function readSkipped(read: ReadComment | undefined): SkippedLine[] {
  return read ? readPresentation(read).skipped : []
}
function skippedPresentation(payload: Record<string, any> | null): SkippedLine[] {
  if (!payload) return []
  try {
    const items: any[] = Array.isArray(payload.skipped_lines) ? payload.skipped_lines : Array.isArray(payload.skipped) ? payload.skipped : []
    return items.map((item) => ({ text: plainLine(item.text ?? item.line ?? item), reason: plainLine(item.reason ?? '') }))
      .filter((item) => item.text)
  } catch {
    return []
  }
}
