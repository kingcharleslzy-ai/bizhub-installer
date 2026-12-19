<script setup lang="ts">
// 消息：照微信群的样子摆（设计规矩“聊天流”一节，所有者 2026-11-30 批）——左边群列表，中间按时间从上往下的聊天流，右边这条的解读。
// 直读 ERPNext 往来记录（读法和数据在哪见 erpnext/messages.ts）。页面只读：待审的确认、改判在工作台办，这里只给去工作台的入口。
// 地址上的筛选：信息源 group_name / mailbox、状态 status、分类 tag、搜索 q、页 page；也能按往来记录名或老编号点名一条。
// “全部”里“不用记”的（“收到”这类）照样读回来，但连着的几条收成一行“藏了 N 条”，点开才显示。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import { toast } from 'frappe-ui'
import { ATTENTION_LIST_CHANGED_EVENT, applyWorkItemAction, dataVersionSync, getDashboardWorkQueue, liveResourceKey, previewWorkItemAction, runMailAgent } from '@/api'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { createReadResourceCache } from '@bizhub-shared/readResourceCache'
import { hasPermission } from '@/stores/auth'
import { useRoute, useRouter } from 'vue-router'
import { Mail } from '@lucide/vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiListRow from '@/components/ui/UiListRow.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import ChatBubble from '@/components/chat/ChatBubble.vue'
import ChatGroupList from '@/components/chat/ChatGroupList.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import DirectIntakePanel from '@/components/intake/DirectIntakePanel.vue'
import { canDirectIntake } from '@/erpnext/directIntake'
import AttentionReference from '@/components/attention/AttentionReference.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import CrystalProfileLink from '@bizhub-shared/components/CrystalProfileLink.vue'
import { crystalIdOf } from '@/erpnext/lineDetails'
import { isCrystalId, useSharedAttentionBoard } from '@/erpnext/attention'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { humanRemarks, siteToday, thumbHref, useScopedRead, withAttachmentTitles } from '@/erpnext/documents'
import { ensureErpnextSession, erpnextBoot } from '@/erpnext/session'
import {
  DIRECT_FAILURE_LIMIT, MAIL_PREFIX, MESSAGE_TAGS, OPEN_CANDIDATE_LIMIT, failureLines, humanAdvice, isMail, linkedDocuments, messageState, messageTags,
  isContextMessage, messageStockSources, readExplanation, readHeadline, readSkipped, stockMessageSummary, useMessageStockEntries, sourceForMessage, textLines, useDirectParseFailures, useIncomingEmailAccounts, useLinkedMessage,
  useMailboxReplies, useMessageDoc, useMessageImages, useMessagePage, useOpenFailureCandidates, useMessageMatches, useUnnumberedMessageTodos, useParseFailureOf, useParseFailuresAmong,
  useReadComments, useRecentWechat, type MessageDoc, type MessageRow, type MessageSource, type MessageState, type MessageStatus, type ReadComment,
} from '@/erpnext/messages'

const route = useRoute()
const router = useRouter()
const PATH = '/messages/inbox'
const PAGE_SIZE = 100

const STATUS_TABS: { key: MessageStatus; label: string }[] = [
  { key: 'active', label: '全部' }, { key: 'attention', label: '有待办' }, { key: 'reply_required', label: '待回复' },
  { key: 'failed', label: '读单出错' }, { key: 'pending', label: '没读完' },
  { key: 'done', label: '已入账' }, { key: 'ignored', label: '不用记' },
]
// 老链接的状态（老后台的细分状态）认成最接近的一种，认不出的当“全部”。
const OLD_STATUSES: Record<string, MessageStatus> = { needs_review: 'attention', applied: 'done', approved: 'done', skipped: 'ignored', rejected: 'ignored', all: 'all', review_failed: 'failed' }

const status = computed<MessageStatus>(() => {
  const value = String(route.query.status || 'active')
  if (value === 'reply_required' && activeSource.value?.channel !== 'mail') return 'active'
  return STATUS_TABS.some((tab) => tab.key === value) ? value as MessageStatus : OLD_STATUSES[value] || 'active'
})
const groupName = computed(() => String(route.query.group_name || route.query.group || '').trim())
const tagFilter = computed(() => (MESSAGE_TAGS.includes(String(route.query.tag || '')) ? String(route.query.tag) : ''))
const page = computed(() => Math.max(1, Number(route.query.page) || 1))
const linkedMessageId = computed(() => Number(route.query.message_id) || 0)
const linkedMailId = computed(() => Number(route.query.mail_id) || 0)
const linkedReviewId = computed(() => Number(route.query.review_id) || 0)
// 别处（工作台事件卡的“看原消息”）按往来记录名点进来：?msg=<名>。
const namedMessage = computed(() => String(route.query.msg || ''))
// 搜索词记在地址上（?q=），刷新、转发都还在。
const search = computed(() => String(route.query.q || '').trim())
const searchDraft = ref(search.value)
watch(search, (value) => { searchDraft.value = value })

// ---- 读数 ----
const board = useSharedAttentionBoard()
const unnumbered = useScopedRead(() => erpnextBoot.value?.user || '', useUnnumberedMessageTodos)
const configuredGroups = MESSAGE_SOURCE_CONFIG.wechatGroups
const groupReads = useScopedRead(() => '', () => (configuredGroups.length ? configuredGroups : [undefined]).map(useRecentWechat))
const accounts = useScopedRead(() => '', useIncomingEmailAccounts)
const lastAtByGroup = computed(() => {
  const map = new Map<string, string>()
  for (const read of groupReads.value || []) {
    for (const row of read.data || []) {
      if (row.subject?.trim() && !/@chatroom\s*$/i.test(row.subject) && !map.has(row.subject)) map.set(row.subject, row.communication_date)
    }
  }
  return map
})
const sources = computed<MessageSource[]>(() => {
  const groups = configuredGroups.length ? configuredGroups : [...lastAtByGroup.value.keys()]
  const mailboxes = accounts.value?.data || []
  const single = mailboxes[0]
  return [
    ...groups.map((label) => ({ key: `g:${label}`, label, channel: 'wechat' as const })),
    ...(mailboxes.length > 1 ? mailboxes.map((account) => ({
      key: `mail:${account.name}`, label: account.email_account_name || account.email_id || account.name, channel: 'mail' as const, account: account.name,
    })) : [{
      key: 'mail', label: single?.email_account_name || single?.email_id || MESSAGE_SOURCE_CONFIG.mailLabel || '邮件', channel: 'mail' as const,
    }]),
  ]
})

// 点名的往来记录先读详情，来源、选中项和聊天流都认这一条。
const linkScope = computed(() => namedMessage.value ? '' : linkedReviewId.value ? `review:${linkedReviewId.value}` : linkedMailId.value ? `mail:${linkedMailId.value}`
  : linkedMessageId.value ? `wechat:${linkedMessageId.value}` : '')
const linked = useScopedRead(() => linkScope.value, () => linkScope.value ? useLinkedMessage({
  reviewId: linkedReviewId.value || undefined, mailId: linkedMailId.value || undefined, messageId: linkedMessageId.value || undefined,
}) : null)
const directName = computed(() => {
  if (namedMessage.value) return namedMessage.value
  const row = linked.value?.data?.[0]
  return (linkedReviewId.value ? row?.reference_name : row?.name) || ''
})
const directDetail = useScopedRead(() => directName.value, () => directName.value ? useMessageDoc(directName.value) : null)
const directDoc = computed(() => {
  const doc = directDetail.value?.doc
  return doc?.name === directName.value ? doc : null
})
const activeSource = computed(() => {
  // 历史群或无法认定邮箱的旧消息仍可看原文，左栏只列实际信息源。
  if (directDoc.value) return sourceForMessage(directDoc.value, sources.value)
  const channel = String(route.query.channel || route.query.queue || '')
  const mailbox = String(route.query.mailbox || '')
  const match = mailbox || channel === 'mail'
    ? sources.value.find((source) => source.channel === 'mail'
      && (!mailbox || (source.account ?? accounts.value?.data?.[0]?.name) === mailbox))
    : sources.value.find((source) => source.channel === 'wechat' && source.label === groupName.value)
  return match || sources.value[0]
})

const reviewByMessage = computed(() => {
  const map = new Map<string, { key: string; label: string; reason: string; legacy?: boolean }[]>()
  if (!board.ready.value) return map
  for (const [name, entries] of board.byMessage.value) map.set(name, [...entries])
  for (const row of unnumbered.value?.data || []) {
    if (!row.reference_name) continue
    const entries = map.get(row.reference_name) || []
    entries.push({ key: row.name, label: '旧待办未编号', reason: row.description || '', legacy: true })
    map.set(row.reference_name, entries)
  }
  return map
})
const reviewsReady = computed(() => board.ready.value && Boolean(unnumbered.value?.data) && !unnumbered.value?.error)
const reviewsTruncated = computed(() => !board.complete.value || (unnumbered.value?.data?.length ?? 0) >= 5000)
const reviewNames = computed(() => [...reviewByMessage.value.keys()].sort())
const needsReviewNames = computed(() => status.value === 'attention' || status.value === 'pending')
const failureScope = () => activeSource.value ? JSON.stringify([activeSource.value.key, search.value, tagFilter.value]) : ''
const directFailures = useScopedRead(failureScope, () => activeSource.value ? useDirectParseFailures(activeSource.value, search.value, tagFilter.value) : null)
const failureCandidates = useScopedRead(failureScope, () => activeSource.value ? useOpenFailureCandidates(activeSource.value, search.value, tagFilter.value) : null)
const needsFailureComment = computed(() => (failureCandidates.value?.data || []).slice(0, OPEN_CANDIDATE_LIMIT).map((row) => row.name).sort())
const failures = useScopedRead(() => needsFailureComment.value.join(','), () => useParseFailuresAmong(needsFailureComment.value))
const failuresReady = computed(() => Boolean(activeSource.value && directFailures.value?.data && failureCandidates.value?.data && (!needsFailureComment.value.length || failures.value?.data)))
const failuresTruncated = computed(() => Boolean(((directFailures.value?.data?.length || 0) > DIRECT_FAILURE_LIMIT) || ((failureCandidates.value?.data?.length || 0) > OPEN_CANDIDATE_LIMIT)))
const failedSet = computed(() => new Set([
  ...(directFailures.value?.data || []).slice(0, DIRECT_FAILURE_LIMIT).map((row) => row.name),
  ...(failures.value?.data || []).map((row) => row.reference_name),
]))
const failedNames = computed(() => [...failedSet.value].sort())
// ---- 待回复邮件（读法例外：办事之前的现场核对）----
// 哪封邮件要回，后端按会话现算（同一会话里我方有没有更晚的回信等，ERPNext 自带筛选做不到），读老后台现成的工作队列“进度”类
// （待回复卡归“进度”，只有值班台在卡下问了才进“要你处理”），只取 reply:mail: 开头的条目（数据说明 company-ops-data-map-20261129.md“待回复邮件和回复卡”）。换成待办要等读单线和总管定。
const REPLY_PARAMS = { category: 'progress', offset: 0, limit: 200 }
const replyRead = useReadResource<any>({
  key: () => (hasPermission('messages.review') || hasPermission('dashboard.read') ? liveResourceKey('dashboard/work-queue', REPLY_PARAMS) : null),
  fetcher: async () => {
    const first = await getDashboardWorkQueue({ params: REPLY_PARAMS })
    const items = [...first.data.items]
    let page = first.data
    while (page.truncated) {
      if (!page.items.length) throw new Error('待回复邮件分页没有返回记录，请刷新重试。')
      page = (await getDashboardWorkQueue({ params: { ...REPLY_PARAMS, offset: items.length } })).data
      items.push(...page.items)
    }
    return { ...first, data: { ...first.data, items } }
  },
  // 跟这页一起按前后台合并刷新，避免全局版本标旧时提前再读一遍。
  cache: createReadResourceCache(),
  background: true,
})
interface ReplyItem { item_key: string; subject_label?: string; reason?: string; source_ref?: string; source_updated_at?: string }
const allReplyItems = computed<ReplyItem[]>(() => ((replyRead.data.value?.data?.items || []) as ReplyItem[])
  .filter((item) => String(item.item_key || '').startsWith('reply:mail:')))
const mailIdOfReply = (item: ReplyItem) => Number(String(item.item_key).slice('reply:mail:'.length)) || 0
const replyAccount = computed(() => activeSource.value?.channel === 'mail' ? activeSource.value.account : undefined)
const replyKeys = computed(() => allReplyItems.value.map((item) => `${MAIL_PREFIX}${mailIdOfReply(item)}`))
const filterReplies = computed(() => Boolean(replyAccount.value || search.value || tagFilter.value))
const mailboxReplies = useScopedRead(() => JSON.stringify([replyAccount.value, replyKeys.value, search.value, tagFilter.value]), () =>
  filterReplies.value && replyKeys.value.length ? useMailboxReplies(replyAccount.value, replyKeys.value, search.value, tagFilter.value) : null)
const replyItems = computed(() => {
  if (!filterReplies.value) return allReplyItems.value
  const keys = new Set(mailboxReplies.value?.data?.map((row) => row.bizhub_source_key))
  return allReplyItems.value.filter((item) => keys.has(`${MAIL_PREFIX}${mailIdOfReply(item)}`))
})
const replyByMail = computed(() => new Map(replyItems.value.map((item) => [mailIdOfReply(item), item])))
const showingReplies = computed(() => status.value === 'reply_required')

// “全部”读回全部状态（含不用记），不用记的在聊天流里收起来。
const readStatus = computed<MessageStatus>(() => (status.value === 'active' ? 'all' : status.value))
function filtersFor(key: MessageStatus) {
  return { source: activeSource.value!, status: key, search: search.value, tag: tagFilter.value,
    reviewNames: key === 'attention' || key === 'pending' ? reviewNames.value : [],
    failedNames: key === 'failed' ? failedNames.value : [] }
}
function matchingMessages(key: 'attention' | 'failed', ready: () => boolean) {
  const scope = () => activeSource.value && ready() ? JSON.stringify(filtersFor(key)) : ''
  const read = useScopedRead(scope, () => scope() ? useMessageMatches(filtersFor(key)) : null)
  // 标签命中的补充证据不算独立业务。先用同一份读单评论排除，再计数和分页。
  const names = computed(() => tagFilter.value && activeSource.value?.channel === 'wechat'
    ? read.value?.data?.filter(needsRead).map(row => row.name).sort() || [] : [])
  const notes = useScopedRead(() => names.value.join(','), () => names.value.length ? useReadComments(names.value) : null)
  const data = computed(() => {
    if (read.value?.error || (names.value.length && (!notes.value?.data || notes.value.error))) return
    if (!tagFilter.value) return read.value?.data
    const latest = latestComments(notes.value?.data)
    return read.value?.data?.filter(row => messageTags(row, latest.get(row.name)).includes(tagFilter.value))
  })
  return { read, notes, data }
}
const withTasks = matchingMessages('attention', () => reviewsReady.value)
const withFailures = matchingMessages('failed', () => failuresReady.value)
const counted = computed(() => status.value === 'attention' ? withTasks : status.value === 'failed' ? withFailures : null)
const isCounted = computed(() => status.value === 'attention' || status.value === 'failed')
const matchPage = computed(() => counted.value?.data.value?.slice((page.value - 1) * PAGE_SIZE, page.value * PAGE_SIZE).map(row => row.name))
const listScope = computed(() => (!activeSource.value || showingReplies.value || (needsReviewNames.value && !reviewsReady.value)
  || (isCounted.value && !matchPage.value) ? '' : JSON.stringify([filtersFor(readStatus.value), page.value, matchPage.value])))
const list = useScopedRead(() => listScope.value, () => listScope.value ? useMessagePage({
  ...filtersFor(readStatus.value), page: isCounted.value ? 1 : page.value, pageSize: PAGE_SIZE,
  ...(status.value === 'attention' ? { reviewNames: matchPage.value! } : {}),
  ...(status.value === 'failed' ? { failedNames: matchPage.value! } : {}),
}) : null)
const listReads = computed(() => {
  if (list.value) return list.value
  const pending = counted.value?.notes.value || counted.value?.read.value
  if (pending) return pending
  if (needsReviewNames.value) return [board.open, unnumbered.value].filter((item): item is NonNullable<typeof item> => Boolean(item))
  if (status.value === 'failed' && !directDoc.value) {
    return [directFailures.value, failureCandidates.value, failures.value].filter((item): item is NonNullable<typeof item> => Boolean(item))
  }
  return { loading: !directDoc.value }
})
const candidates = computed<MessageRow[]>(() => {
  const pageRows = activeSource.value ? (list.value?.data || []).slice(0, PAGE_SIZE) : []
  const target = directDoc.value
  if (!target || isCounted.value || tagFilter.value || search.value || pageRows.some((row) => row.name === target.name)) return pageRows
  return [...pageRows, target].sort((a, b) => b.communication_date.localeCompare(a.communication_date) || b.name.localeCompare(a.name))
})
const canGoNext = computed(() => isCounted.value ? (counted.value?.data.value?.length || 0) > page.value * PAGE_SIZE
  : (list.value?.data?.length || 0) > PAGE_SIZE)
const loading = computed(() => !list.value || (list.value.loading && !list.value.data))
function needsRead(row: MessageRow) {
  return isMail(row) ? !row.subject?.trim() : row.status === 'Open' || (row.status === 'Linked' && !isContextMessage(row))
}
const commentNames = computed(() => candidates.value.filter(needsRead).map(row => row.name))
const reads = useScopedRead(() => commentNames.value.join(','), () => commentNames.value.length ? useReadComments(commentNames.value) : null)
function latestComments(comments?: ReadComment[] | null) {
  const map = new Map<string, ReadComment>()
  for (const row of comments || []) if (!map.has(row.reference_name)) map.set(row.reference_name, row)
  return map
}
const latestRead = computed(() => latestComments(reads.value?.data))
const rows = computed(() => candidates.value.filter(row => {
  const comment = latestRead.value.get(row.name)
  if (!isCounted.value && tagFilter.value && !messageTags(row, comment).includes(tagFilter.value)) return false
  if (status.value !== 'pending') return true
  const state = messageState(row, { failed: failedSet.value.has(row.name) }, comment)
  return state === '没读完' || state === '读单出错'
}))
// 只有图没有字的那几条：读它们挂的原图画缩略图。
const pictureNames = computed(() => rows.value.filter((row) => !textLines(row.content).length).map((row) => row.name).sort())
const picturesByMessage = shallowRef(new Map<string, { key: string; src: string; title: string }[]>())
watch(erpnextBoot, () => { picturesByMessage.value = new Map() }, { flush: 'sync' })
const pictures = useScopedRead(() => JSON.stringify(pictureNames.value), () => {
  const names = pictureNames.value
  if (!names.length || names.every((name) => picturesByMessage.value.has(name))) return null
  return useMessageImages(names)
})
watch(() => pictures.value?.data, (files) => {
  if (!files?.length || !erpnextBoot.value) return
  const grouped = new Map<string, { key: string; src: string; file_name: string }[]>()
  for (const file of files) {
    const src = thumbHref(file)
    if (!src || !file.attached_to_name) continue
    const list = grouped.get(file.attached_to_name) || []
    list.push({ key: file.name, src, file_name: file.file_name })
    grouped.set(file.attached_to_name, list)
  }
  const remembered = new Map(picturesByMessage.value)
  for (const [name, items] of grouped) {
    remembered.delete(name)
    remembered.set(name, withAttachmentTitles(items))
  }
  for (const name of remembered.keys()) {
    if (remembered.size <= 1500) break
    remembered.delete(name)
  }
  picturesByMessage.value = remembered
})

const selectedName = computed(() => directName.value || (linkScope.value ? '' : rows.value[0]?.name || ''))
const pageDetail = useScopedRead(() => directName.value ? '' : selectedName.value, () =>
  !directName.value && selectedName.value ? useMessageDoc(selectedName.value) : null)
const detail = computed(() => directName.value ? directDetail.value : pageDetail.value)
const selectedRow = computed(() => rows.value.find((row) => row.name === selectedName.value) || null)
const doc = computed<MessageDoc | null>(() => (detail.value?.doc?.name === selectedName.value ? detail.value.doc : null) || selectedRow.value)
const detailRead = useScopedRead(() => selectedName.value, () => (selectedName.value ? useReadComments([selectedName.value]) : null))
const rememberedReads = shallowRef(new Map<string, ReadComment>())
watch(erpnextBoot, () => { rememberedReads.value = new Map() }, { flush: 'sync' })
watch(() => detailRead.value?.data, (data) => {
  const name = selectedName.value
  if (!data || !name || !erpnextBoot.value) return
  const read = data.find((item) => item.reference_name === name)
  const remembered = new Map(rememberedReads.value)
  remembered.delete(name)
  if (read) remembered.set(name, read)
  if (remembered.size > 200) remembered.delete(remembered.keys().next().value!)
  rememberedReads.value = remembered
})
const currentRead = computed(() => {
  const name = selectedName.value
  const data = detailRead.value?.data
  return data ? data.find((read) => read.reference_name === name) : rememberedReads.value.get(name)
})
const currentReviews = computed(() => reviewByMessage.value.get(selectedName.value) || [])
const explanation = computed(() => readExplanation(currentRead.value))
const skipped = computed(() => readSkipped(currentRead.value))
const advice = computed(() => humanAdvice(currentRead.value))
// 只为当前选中的出错消息读原因。
const selectedFailure = computed(() => failedSet.value.has(selectedName.value) ? selectedName.value : '')
const failureRead = useScopedRead(() => selectedFailure.value, () => selectedFailure.value ? useParseFailureOf(selectedFailure.value) : null)
const currentFailure = computed(() => (doc.value?.status === 'Open' && failureRead.value?.data?.[0] ? failureLines(failureRead.value.data[0]) : null))
const fullBody = ref(false)
// 详情这封邮件要不要回：按邮件号对待回复清单。
const currentReply = computed(() => (activeSource.value?.channel === 'mail' && doc.value?.bizhub_source_key?.startsWith(MAIL_PREFIX)
  ? replyByMail.value.get(Number(doc.value.bizhub_source_key.slice(MAIL_PREFIX.length))) : undefined))
watch(selectedName, () => { fullBody.value = false })
const stockSources = computed(() => messageStockSources(doc.value, currentRead.value))
const stockRead = useScopedRead(() => stockSources.value.join(','), () => stockSources.value.length ? useMessageStockEntries(stockSources.value) : null)
const stocks = computed(() => stockRead.value?.data || [])
const headline = computed(() => readHeadline(currentRead.value, stocks.value))
const documents = computed(() => linkedDocuments(doc.value).filter(link =>
  link.doctype !== 'Stock Entry' || !stocks.value.some(stock => stock.name === link.name)))
function crystalNumbers(items: { batch_no?: string }[]) {
  return [...new Set((items || []).map(item => crystalIdOf(item.batch_no)).filter(isCrystalId))]
}

// ---- 一条怎么说 ----
const STATE_MEANING: Record<MessageState, TagMeaning> = {
  已入账: 'done', 已关联: 'done', 读单出错: 'error', 没读完: 'info', 不用记: 'info', 已撤回: 'info',
}
function stateWord(row: MessageRow): MessageState {
  return messageState(row, { failed: failedSet.value.has(row.name) },
    row.name === selectedName.value ? currentRead.value || latestRead.value.get(row.name) : latestRead.value.get(row.name))
}
function stateTag(row: MessageRow) {
  const text = stateWord(row)
  const labels = [...new Set(reviewByMessage.value.get(row.name)?.map(item => item.label))]
  return { text: [text, ...labels].join(' · '), meaning: labels.length ? 'notice' as const : STATE_MEANING[text] }
}
function who(row: Pick<MessageRow, 'sender_full_name' | 'sender'>) {
  return String(row.sender_full_name || row.sender || '').replace(/\s*<[^>]*>\s*$/, '').trim()
}
function bubbleLines(row: MessageRow) {
  // 邮件在气泡里只写主题和读单标题；群消息写原话。
  if (isMail(row)) return [row.subject?.trim() || readHeadline(latestRead.value.get(row.name)) || '邮件']
  return textLines(row.content)
}
const rowTime = (row: MessageRow) => row.communication_date.slice(11, 16)
const dayKey = (row: MessageRow) => row.communication_date.slice(0, 10)
const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
function dayLabel(day: string) {
  const today = siteToday()
  const label = `${Number(day.slice(5, 7))} 月 ${Number(day.slice(8, 10))} 日 ${WEEKDAYS[new Date(`${day}T12:00:00Z`).getUTCDay()]}`
  const withYear = day.slice(0, 4) === today.slice(0, 4) ? label : `${day.slice(0, 4)} 年 ${label}`
  return day === today ? `今天 · ${withYear}` : withYear
}
// ---- 聊天流：这一页从早到晚，按天分隔；“全部”里连着的不用记收成一行 ----
type FeedItem =
  | { kind: 'day'; key: string; label: string }
  | { kind: 'message'; key: string; row: MessageRow; dimmed: boolean }
  | { kind: 'hidden'; key: string; count: number }
const openRuns = ref(new Set<string>())
const collapseIgnored = computed(() => status.value === 'active')
const feed = computed<FeedItem[]>(() => {
  const items: FeedItem[] = []
  const ordered = [...rows.value].reverse()
  let lastDay = ''
  let run: MessageRow[] = []
  const flush = () => {
    if (!run.length) return
    const key = `hidden:${run[0]!.name}`
    if (openRuns.value.has(key) || run.some((row) => row.name === selectedName.value)) {
      for (const row of run) items.push({ kind: 'message', key: row.name, row, dimmed: true })
    } else {
      items.push({ kind: 'hidden', key, count: run.length })
    }
    run = []
  }
  for (const row of ordered) {
    const day = dayKey(row)
    if (day !== lastDay) {
      flush()
      items.push({ kind: 'day', key: `day:${day}`, label: dayLabel(day) })
      lastDay = day
    }
    if (collapseIgnored.value && !reviewByMessage.value.has(row.name) && stateWord(row) === '不用记') { run.push(row); continue }
    flush()
    items.push({ kind: 'message', key: row.name, row, dimmed: false })
  }
  flush()
  return items
})
function openRun(key: string) { openRuns.value = new Set([...openRuns.value, key]) }
watch(listScope, () => { openRuns.value = new Set() })

// 只切换信息源和详情，保留同一个聊天流和它的滚动位置。
const chatEl = ref<HTMLElement | null>(null)
const chatWidth = ref(0)
const compactSources = computed(() => chatWidth.value < 920)
const useDrawer = computed(() => chatWidth.value < 800)
const detailOpen = ref(false)
watch(directName, (name) => { detailOpen.value = Boolean(name) }, { immediate: true })
watch(chatEl, (el, _, onCleanup) => {
  if (!el) return
  const observer = new ResizeObserver(([entry]) => { if (entry) chatWidth.value = entry.contentRect.width })
  observer.observe(el)
  onCleanup(() => observer.disconnect())
})

// 新读回一页：滚到最底（最新的）；点名了某一条就滚到那一条。
const feedEl = ref<HTMLElement | null>(null)
watch(() => [rows.value.map((row) => row.name).join(','), selectedName.value] as const, async ([names], previous) => {
  await nextTick()
  const box = feedEl.value
  if (!box) return
  const target = box.querySelector('.chat-bubble.is-selected') as HTMLElement | null
  if (previous && previous[0] === names && target) { target.scrollIntoView({ block: 'nearest' }); return }
  if ((namedMessage.value || linkScope.value) && target) target.scrollIntoView({ block: 'center' })
  else if (previous?.[0] !== names) box.scrollTop = box.scrollHeight
})

// ---- 左边的信息源 ----
// 群没起名时群名栏是微信给的群号（…@chatroom），页面写“未命名的群”。
const groupLabel = (subject: string) => (/@chatroom$/i.test(subject) ? '未命名的群' : subject)
const groupItems = computed(() => sources.value.map((source) => ({
  ...source,
  time: source.channel === 'wechat' ? shortDay(lastAtByGroup.value.get(source.label)) : undefined,
})))
function shortDay(value?: string | null) {
  if (!value) return ''
  const day = value.slice(0, 10)
  return day === siteToday() ? value.slice(11, 16) : `${Number(day.slice(5, 7))}-${Number(day.slice(8, 10))}`
}
function chooseFromList(key: string) {
  const source = sources.value.find((item) => item.key === key)
  if (!source) return
  setQuery({ ...sourceQuery(source), status: source.channel === 'wechat' && status.value === 'reply_required' ? undefined : route.query.status as string | undefined })
}
function sourceQuery(source = activeSource.value) {
  return {
    channel: source?.channel === 'mail' ? 'mail' : undefined,
    mailbox: source?.channel === 'mail' ? source.account : undefined,
    group_name: source?.channel === 'wechat' ? source.label : undefined,
    group: undefined,
    queue: undefined,
  }
}

// ---- 筛选：都写进地址 ----
const clearedLinks = { msg: undefined, message_id: undefined, mail_id: undefined, review_id: undefined }
function setQuery(patch: Record<string, string | undefined>) {
  void router.replace({ path: PATH, query: { ...route.query, ...sourceQuery(), ...patch, ...clearedLinks, page: undefined } })
}
function chooseStatus(key: string) { setQuery({ status: key && key !== 'active' ? key : undefined }) }
function changePage(delta: number) {
  void router.replace({ path: PATH, query: { ...route.query, ...sourceQuery(), ...clearedLinks, page: String(page.value + delta) } })
}
function applySearch() { setQuery({ q: searchDraft.value.trim() || undefined }) }
function select(row: MessageRow) {
  if (row.name === directName.value) detailOpen.value = true
  void router.replace({ path: PATH, query: { ...route.query, ...sourceQuery(), ...clearedLinks, msg: row.name } })
}
const LIVE_REFRESH_DELAY_MS = 300
const RETURN_REFRESH_MS = 60_000
let refreshTimer: number | undefined
let dirtyWhenHidden = false
let lastRefresh = Date.now()
let stopVersionChange: (() => void) | undefined

function refreshMessageData() {
  dirtyWhenHidden = false
  lastRefresh = Date.now()
  void replyRead.refresh()
  void mailboxReplies.value?.reload()
  void board.reload().catch(() => {})
  void unnumbered.value?.reload()
  for (const matches of [withTasks, withFailures]) {
    void matches.read.value?.reload()
    void matches.notes.value?.reload()
  }
  void directFailures.value?.reload()
  void failureCandidates.value?.reload()
  void failures.value?.reload()
  void list.value?.reload()
  void reads.value?.reload()
  void detail.value?.reload()
  void detailRead.value?.reload()
  void stockRead.value?.reload()
  void failureRead.value?.reload()
}

function reload() {
  window.clearTimeout(refreshTimer)
  refreshMessageData()
  for (const read of groupReads.value || []) void read.reload()
  void accounts.value?.reload()
}

// 实时消息复用应用壳的推送，只重读当前信息源和页面上的数据。
function refreshLiveData() {
  if (document.visibilityState !== 'visible') {
    dirtyWhenHidden = true
    return
  }
  refreshMessageData()
  const source = activeSource.value
  if (source?.channel !== 'wechat') return
  const groupIndex = configuredGroups.length ? configuredGroups.indexOf(source.label) : 0
  void groupReads.value?.[groupIndex]?.reload()
}

function scheduleLiveRefresh() {
  window.clearTimeout(refreshTimer)
  if (document.visibilityState !== 'visible') {
    dirtyWhenHidden = true
    return
  }
  refreshTimer = window.setTimeout(refreshLiveData, LIVE_REFRESH_DELAY_MS)
}

function refreshOnReturn() {
  if (document.visibilityState === 'visible' && (dirtyWhenHidden || (!dataVersionSync.isTracking() && Date.now() - lastRefresh >= RETURN_REFRESH_MS))) {
    scheduleLiveRefresh()
  }
}

onMounted(() => {
  if (!board.ready.value) void ensureErpnextSession().then(state => {
    if (state === 'ready' && !board.ready.value) return board.reload()
  }).catch(() => {})
  window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, scheduleLiveRefresh)
  stopVersionChange = dataVersionSync.onChange(scheduleLiveRefresh)
  document.addEventListener('visibilitychange', refreshOnReturn)
})
onBeforeUnmount(() => {
  window.clearTimeout(refreshTimer)
  stopVersionChange?.()
  window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, scheduleLiveRefresh)
  document.removeEventListener('visibilitychange', refreshOnReturn)
})

const activeFilters = computed(() => {
  const filters: { key: string; label: string }[] = []
  if (status.value !== 'active') filters.push({ key: 'status', label: `状态：${STATUS_TABS.find((item) => item.key === status.value)?.label || '全部（含不用记）'}` })
  if (tagFilter.value) filters.push({ key: 'tag', label: `分类：${tagFilter.value}` })
  if (search.value) filters.push({ key: 'search', label: `搜：${search.value}` })
  return filters
})
function clearFilter(key: string) {
  if (key === 'search') setQuery({ q: undefined })
  else if (key === 'status') chooseStatus('active')
  else setQuery({ [key]: undefined })
}
const statusTabs = computed(() => STATUS_TABS.filter((tab) => tab.key !== 'reply_required' || activeSource.value?.channel === 'mail').map((tab) => ({ ...tab,
  count: tab.key === 'attention' ? (reviewsTruncated.value ? null : withTasks.data.value?.length ?? null)
    : tab.key === 'reply_required' ? (!replyRead.failed.value && !mailboxReplies.value?.error && replyRead.data.value && (!filterReplies.value || !replyKeys.value.length || mailboxReplies.value?.data) ? replyItems.value.length : null)
    : tab.key === 'failed' && !failuresTruncated.value ? (withFailures.data.value?.length ?? null) : null })))
const bodyLines = computed(() => textLines(doc.value?.content))
// 原话先显示前 12 行，长的点“展开全文”。
const BODY_PREVIEW = 12

// 待回复清单里点一封：照点名邮件号打开（地址上 mail_id），详情里出回复卡。
function selectReply(item: ReplyItem) {
  if (linkedMailId.value === mailIdOfReply(item)) detailOpen.value = true
  void router.replace({ path: PATH, query: { ...route.query, ...sourceQuery(), ...clearedLinks, mail_id: String(mailIdOfReply(item)) } })
}
const replyTime = (item: ReplyItem) => String(item.source_updated_at || '').replace('T', ' ').slice(5, 16)

// 回复卡两个按钮：已回复、无需回复。系统不发回信，所有者在自己的邮箱回；这里只把这封标成不再待回复。
// 走现成的待办处理口：先预览拿指纹，再执行；执行回读 status=applied 才算关掉，然后重读清单。
const replyBusy = ref('')
async function closeReply(item: ReplyItem, actionId: 'replied' | 'not_needed') {
  if (replyBusy.value) return
  replyBusy.value = actionId
  try {
    const preview = await previewWorkItemAction({ item_key: item.item_key, action_id: actionId })
    const applied = await applyWorkItemAction({ item_key: item.item_key, action_id: actionId, expected_preview_hash: preview.data.preview_hash })
    if (applied.data?.status !== 'applied') throw new Error('这封还算待回复，没关掉，稍后再试')
    toast.success(actionId === 'replied' ? '已标成已回复' : '已标成无需回复')
    await replyRead.refresh()
  } catch (failure: any) {
    toast.error(failure?.response?.data?.detail || failure?.message || '没办成，稍后再试')
  } finally {
    replyBusy.value = ''
  }
}
const shownBody = computed(() => (fullBody.value ? bodyLines.value : bodyLines.value.slice(0, BODY_PREVIEW)))

// 马上处理新邮件：读单助手平时自动跑，想马上看结果时点一下（照老消息页菜单里那一项，调同一个口子）；跑完重读列表。
const canRunMail = computed(() => MESSAGE_SOURCE_CONFIG.runMailPath && hasPermission('messages.review'))
const mailRunning = ref(false)
// “投一张”：本人直投原件（通用档案才有收件口），右侧抽屉里交、看回执、撤回、逐行确认收发退。
const intakeOpen = ref(false)
async function runMailNow() {
  if (mailRunning.value) return
  mailRunning.value = true
  try {
    const response = await runMailAgent({ limit: 20 })
    toast.success(`新邮件已处理 ${response.data?.processed || 0} 封`)
    reload()
  } catch (failure: any) {
    toast.error(failure?.response?.data?.detail || '这次没处理成，稍后再点一次')
  } finally {
    mailRunning.value = false
  }
}
</script>

<template>
  <main class="messages-page">
    <UiPageHeader title="消息">
      <template v-if="canRunMail || canDirectIntake" #actions>
        <UiButton v-if="canRunMail" :disabled="mailRunning" @click="runMailNow">{{ mailRunning ? '正在处理…' : '马上处理新邮件' }}</UiButton>
        <UiButton v-if="canDirectIntake" variant="primary" @click="intakeOpen = true">投一张</UiButton>
      </template>
    </UiPageHeader>
    <UiDetailPanel v-if="canDirectIntake" :open="intakeOpen" title="投一张" @close="intakeOpen = false">
      <DirectIntakePanel />
    </UiDetailPanel>

    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边状态和搜索；中间分类；最右刷新小图标。 -->
    <UiFilterBar label="消息筛选" refresh @refresh="reload">
      <template #lead>
        <UiTabs class="messages-status" :tabs="statusTabs" :model-value="status === 'all' ? '' : status" aria-label="状态" @update:model-value="chooseStatus" />
        <UiSearchToggle v-model="searchDraft" label="搜索消息" :applied="search" @clear="searchDraft = ''; applySearch()" placeholder="搜消息内容" @submit="applySearch" />
      </template>
      <select :value="tagFilter" aria-label="分类" @change="setQuery({ tag: ($event.target as HTMLSelectElement).value || undefined, page: undefined })">
        <option value="">全部分类</option>
        <option v-for="item in MESSAGE_TAGS" :key="item" :value="item">{{ item }}</option>
      </select>
    </UiFilterBar>

    <div ref="chatEl" class="messages-chat" :class="{ 'is-compact': compactSources, 'has-drawer': useDrawer }">
      <select v-if="compactSources" class="messages-source" aria-label="信息源" :value="activeSource?.key || ''" @change="chooseFromList(($event.target as HTMLSelectElement).value)">
        <option v-for="item in groupItems" :key="item.key" :value="item.key">{{ item.label }} {{ item.time }}</option>
      </select>
      <ChatGroupList v-else class="messages-groups" :items="groupItems" :model-value="activeSource?.key || ''" label="信息源" @update:model-value="chooseFromList" />

      <section ref="feedEl" class="messages-feed" aria-label="聊天">
        <template v-if="showingReplies">
          <p v-if="replyRead.failed.value || mailboxReplies?.error" class="messages-line" role="alert">待回复的邮件这次没读到，点刷新图标再读一次。</p>
          <p v-else-if="!replyRead.data.value || (filterReplies && replyKeys.length && !mailboxReplies?.data)" class="messages-line">正在读</p>
          <UiEmpty v-else-if="!replyItems.length" text="现在没有要回的邮件" />
          <UiListRow v-for="item in replyItems" :key="item.item_key" :time="replyTime(item)" :icon="Mail"
            :title="item.subject_label || '邮件'" :source="item.reason || ''" :selected="Number(route.query.mail_id) === mailIdOfReply(item)"
            @select="selectReply(item)">
            <template #tags><UiTag meaning="notice">待回复</UiTag></template>
          </UiListRow>
        </template>
        <template v-else>
          <p v-if="needsReviewNames && reviewsReady && reviewsTruncated" class="messages-line">待办尚未读全，当前只显示已核到的消息。</p>
          <p v-if="status === 'failed' && failuresTruncated" class="messages-line">未读完的消息较多，当前仅显示最近一部分出错记录。</p>
          <UiButton v-if="canGoNext" variant="link" class="messages-more-link" :disabled="loading" @click="changePage(1)">看更早的</UiButton>
          <ReadBlock :reads="listReads" label="消息">
            <UiEmpty v-if="!rows.length" :text="activeFilters.length ? '没有符合条件的消息' : '这段时间没有消息'">
              <div v-if="activeFilters.length" class="messages-empty__filters">
                <button v-for="filter in activeFilters" :key="filter.key" type="button" class="messages-chip" @click="clearFilter(filter.key)">{{ filter.label }} ×</button>
              </div>
            </UiEmpty>
            <template v-for="item in feed" :key="item.key">
              <div v-if="item.kind === 'day'" class="messages-day"><span>{{ item.label }}</span></div>
              <button v-else-if="item.kind === 'hidden'" type="button" class="messages-hidden" @click="openRun(item.key)">藏了 {{ item.count }} 条不用记的 · 展开</button>
              <ChatBubble
                v-else
                :sender="isMail(item.row) ? who(item.row) || '邮件' : who(item.row)"
                :time="rowTime(item.row)"
                :lines="bubbleLines(item.row)"
                :images="picturesByMessage.get(item.row.name)"
                :tags="messageTags(item.row, latestRead.get(item.row.name))"
                :state="stateTag(item.row)"
                :selected="item.row.name === selectedName"
                :dimmed="item.dimmed"
                @select="select(item.row)"
              />
            </template>
          </ReadBlock>
          <UiButton v-if="activeSource && page > 1" variant="link" class="messages-more-link" :disabled="loading" @click="changePage(-1)">看更新的</UiButton>
        </template>
      </section>

      <component :is="useDrawer ? UiDetailPanel : 'div'" v-if="selectedName"
        v-bind="useDrawer ? { open: detailOpen, title: '消息详情' } : { class: 'messages-inline' }"
        @close="detailOpen = false">
      <article :key="selectedName" class="messages-detail">
        <ReadBlock :reads="doc ? { data: doc } : detail || { loading: true }" label="这条消息">
          <template v-if="doc">
            <header>
              <p class="messages-kicker">{{ isMail(doc) ? activeSource?.label || '邮件' : groupLabel(doc.subject || '') }}<template v-if="who(doc)"> · {{ who(doc) }}</template> · {{ doc.communication_date.slice(0, 16) }}</p>
              <h2 v-if="isMail(doc) && doc.subject">{{ doc.subject }}</h2>
              <p class="messages-tags">
                <UiTag v-for="tag in messageTags(doc, currentRead)" :key="tag" meaning="info" quiet>{{ tag }}</UiTag>
                <UiTag :meaning="STATE_MEANING[stateWord(doc)]">{{ stateWord(doc) }}</UiTag>
              </p>
            </header>

            <section aria-label="原话">
              <h3>原话</h3>
              <pre class="messages-body">{{ shownBody.join('\n') || '（没有文字，看下面的原图）' }}</pre>
              <UiButton v-if="bodyLines.length > BODY_PREVIEW" variant="link" @click="fullBody = !fullBody">{{ fullBody ? '收起' : `展开全文（共 ${bodyLines.length} 行）` }}</UiButton>
            </section>

            <section v-for="item in currentReviews" :key="item.key" class="messages-review" aria-label="关联待办">
              <details v-if="item.legacy">
                <summary>{{ item.label }} · 查看原待办</summary>
                <p v-for="(line, index) in textLines(item.reason)" :key="index">{{ line }}</p>
              </details>
              <template v-else>
                <h3>{{ item.label }}</h3>
                <p v-for="(line, index) in textLines(item.reason).map(line => humanRemarks(line)).filter(Boolean).slice(0, 4)" :key="index">{{ line }}</p>
                <UiButton :to="{ path: '/messages/attention', query: { sel: item.key } }">在工作台看这件事</UiButton>
              </template>
            </section>

            <section v-if="currentReply" class="messages-review" aria-label="待回复">
              <h3>这封还没回复对方</h3>
              <p v-if="currentReply.reason">{{ currentReply.reason }}</p>
              <p class="messages-muted">系统不发回信，在你自己的邮箱里回；回了以后这张卡下一轮自己消失。也可以在这里直接标掉：</p>
              <div class="messages-actions">
                <UiButton variant="primary" :disabled="Boolean(replyBusy)" @click="closeReply(currentReply, 'replied')">{{ replyBusy === 'replied' ? '正在办…' : '已回复' }}</UiButton>
                <UiButton :disabled="Boolean(replyBusy)" @click="closeReply(currentReply, 'not_needed')">{{ replyBusy === 'not_needed' ? '正在办…' : '无需回复' }}</UiButton>
              </div>
            </section>

            <section v-if="currentFailure && (currentFailure.head || currentFailure.reasons.length)" class="messages-failure" aria-label="读单出错">
              <h3>读单出错<template v-if="currentFailure.head"> · {{ currentFailure.head }}</template></h3>
              <p v-for="(line, index) in currentFailure.reasons" :key="index">{{ line }}</p>
            </section>

            <section aria-label="记成了什么">
              <h3>记成了什么</h3>
              <ReadBlock :reads="currentRead ? { data: currentRead } : detailRead || { loading: true }" label="读单结果">
                <template v-if="currentRead">
                  <p>{{ headline }}</p>
                  <p v-if="advice" class="messages-muted">建议：{{ advice }}</p>
                </template>
                <p v-else class="messages-muted">{{ stateWord(doc) === '不用记' ? '这条没有要记的业务。' : '读单结果没有留在这条消息上。' }}</p>
              </ReadBlock>
            </section>

            <section v-if="stocks.length || documents.length || stockRead?.error" aria-label="挂了哪些单">
              <h3>挂了哪些单</h3>
              <ReadBlock v-if="stockRead" :reads="stockRead" label="入账单据">
                <p v-for="entry in stocks" :key="entry.name" class="messages-voucher">
                  {{ stockMessageSummary(entry) }}
                  <CrystalProfileLink v-for="crystal in crystalNumbers(entry.items)" :key="crystal" :crystal-id="crystal" default-step="inbound" />
                  <NativeDocEditPanel view doctype="Stock Entry" :name="entry.name" label="看原单" @saved="reload()" />
                </p>
              </ReadBlock>
              <AttentionReference compact v-for="item in documents" :key="`${item.doctype}:${item.name}`" :doctype="item.doctype" :name="item.name" />
            </section>

            <section v-if="skipped.length" aria-label="跳过的话">
              <h3>跳过的话</h3>
              <p v-for="(line, index) in skipped" :key="index" class="messages-skip"><s>{{ line.text }}</s><template v-if="line.reason">：{{ line.reason }}</template></p>
            </section>

            <section v-if="explanation.reason" aria-label="判断依据">
              <h3>系统怎么判断的</h3>
              <p>{{ explanation.reason }}</p>
            </section>

            <section v-if="explanation.risks.length" aria-label="要核对的地方">
              <h3>要核对的地方</h3>
              <p v-for="(line, index) in explanation.risks" :key="index">{{ line }}</p>
            </section>

            <details v-if="explanation.basis.length || explanation.corrections.length || explanation.technical.length" class="messages-more">
              <summary>更多依据</summary>
              <p v-for="(line, index) in explanation.basis" :key="index">{{ line }}</p>
              <section v-if="explanation.corrections.length" aria-label="审核留痕">
                <h3>审核留痕</h3>
                <p v-for="(line, index) in explanation.corrections" :key="index">{{ line }}</p>
              </section>
              <section v-if="explanation.technical.length" aria-label="技术留痕">
                <h3>技术留痕</h3>
                <p v-for="(line, index) in explanation.technical" :key="index">{{ line }}</p>
              </section>
            </details>

            <ErpnextOriginals doctype="Communication" :name="doc.name" view="photos" label="原图和附件" />
          </template>
        </ReadBlock>
      </article>
      </component>
      <p v-else-if="!useDrawer || linkScope" class="messages-placeholder">{{ linkScope && linked?.data && !directName ? '地址上点名的这条消息没找到' : '点一条，在这里看它记成了什么、挂了哪些单' }}</p>
    </div>
  </main>
</template>

<style scoped>
.messages-page{position:relative;display:flex;flex-direction:column;gap:var(--ds-space-3);height:100%;min-height:0;overflow:hidden;color:var(--ds-text)}
.messages-page :deep(.ui-page-header){margin:0}
.messages-status :deep(.ui-tabs__tab){font-size:var(--ds-fs-caption)}
.messages-chat{display:grid;grid-template-columns:180px minmax(0,1.25fr) minmax(320px,1fr);flex:1;min-height:0;border-top:1px solid var(--ds-line)}
.messages-chat.is-compact{grid-template-columns:minmax(0,1.25fr) minmax(320px,1fr);grid-template-rows:auto minmax(0,1fr)}
.messages-source{grid-column:1/-1;justify-self:start;max-width:100%;margin:var(--ds-space-2) 0}
.messages-chat.has-drawer{grid-template-columns:minmax(0,1fr)}
.has-drawer .messages-feed{border-right:0}
.messages-inline{display:grid;min-height:0;min-width:0}
.messages-feed{display:flex;flex-direction:column;gap:12px;min-height:0;overflow-y:auto;padding:var(--ds-space-3) var(--ds-space-4);border-right:1px solid var(--ds-line);background:var(--ds-page, transparent)}
.messages-feed :deep(.read-block){display:flex;flex-direction:column;gap:12px}
.messages-line{margin:0;font-size:var(--ds-fs-caption);color:var(--ds-muted)}
.messages-day{display:flex;justify-content:center}
.messages-day span{padding:1px 10px;border-radius:10px;background:var(--ds-hover);color:var(--ds-muted);font-size:var(--ds-fs-tag)}
.messages-hidden{align-self:center;border:0;background:none;color:var(--ds-muted);font:inherit;font-size:var(--ds-fs-tag);cursor:pointer}
.messages-hidden:hover,.messages-hidden:focus-visible{color:var(--ds-link)}
.messages-more-link{flex:none;align-self:center}
.messages-empty__filters{display:flex;gap:var(--ds-space-2);flex-wrap:wrap;margin-top:var(--ds-space-2)}
.messages-chip{font:inherit;font-size:var(--ds-fs-tag);height:22px;padding:0 8px;border-radius:var(--ds-radius-tag);border:1px solid var(--ds-line-strong);background:transparent;color:var(--ds-secondary);cursor:pointer}
.messages-detail{display:flex;flex-direction:column;gap:var(--ds-space-4);min-height:0;overflow-y:auto;padding:var(--ds-space-3) var(--ds-space-4);font-size:var(--ds-fs-body)}
.messages-detail h2{margin:2px 0 0;font-size:var(--ds-fs-title);font-weight:var(--ds-weight-strong);overflow-wrap:anywhere}
.messages-detail h3{margin:0 0 6px;font-size:var(--ds-fs-caption);font-weight:var(--ds-weight-medium);color:var(--ds-muted)}
.messages-detail section{display:grid;gap:4px}
.messages-detail p{margin:0;overflow-wrap:anywhere}
.messages-kicker{color:var(--ds-muted);font-size:var(--ds-fs-tag)}
.messages-tags{display:flex;gap:6px;flex-wrap:wrap;margin-top:6px!important}
.messages-muted{color:var(--ds-secondary);font-size:var(--ds-fs-caption)}
.messages-skip s{color:var(--ds-muted)}
.messages-actions{display:flex;gap:var(--ds-space-2);margin-top:4px}
.messages-failure{padding:var(--ds-space-3) var(--ds-space-4);border-radius:var(--ds-radius);background:var(--ds-danger-bg)}
.messages-failure h3{color:var(--ds-danger)}
.messages-more{font-size:var(--ds-fs-caption);color:var(--ds-secondary)}
.messages-voucher{display:flex;align-items:baseline;gap:4px 10px;flex-wrap:wrap}
.messages-more summary{cursor:pointer;color:var(--ds-muted)}
.messages-more section{margin-top:var(--ds-space-2)}
.messages-detail :deep(.ui-button--link){justify-self:start}
.messages-review{padding:var(--ds-space-3) var(--ds-space-4);border-radius:var(--ds-radius);background:var(--ds-warn-bg)}
.messages-review h3{color:var(--ds-warn)}
.messages-review :deep(.ui-button){justify-self:start;margin-top:4px}
.messages-body{margin:0;padding:8px 12px;border-radius:var(--ds-radius);background:var(--ds-hover);white-space:pre-wrap;overflow-wrap:anywhere;font:inherit;font-size:var(--ds-fs-body);line-height:1.6}
.messages-placeholder{margin:auto;padding:var(--ds-space-4);font-size:var(--ds-fs-body);color:var(--ds-muted)}
.has-drawer .messages-placeholder{padding:var(--ds-space-2)}
</style>
