<script setup lang="ts">
// 工作台（设计规矩的“工作台”形态）：上面“要你处理的 / 值班台在办 / 异常 / 关注”几个标签带数字和搜索，下面按模块筛，
// 左边列表、右边一直开着的详情（点一行右边换内容）。各模块菜单里的“异常”进来也是这一页，预先筛好那个模块（module），
// 那时只有异常和关注两个标签。
// 全部直读 ERPNext 原生待办（ToDo，带统一编号的）和它下面的评论；模块、规则名、算异常／关注／待审照企业配置包的登记，不在页面写名单。
// 等答复、在办、交开发按同一份任务记录区分。待核对的单归值班台在办，也可以在右侧当场处理。
// 能办的：异常转为关注（写为什么只关注）、关注转为异常（值班台转来的和规则天生默认关注的都行，原因可不写）——
// 两个都走待办的统一处理入口（预览、执行、回读），在待办上当场改分类标签，点一下就换栏；巡检同步不会刷回去。
// 条件解除的待办由 ERPNext 自己关掉，进“历史”。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { toast } from 'frappe-ui'
import CrystalProfileLink from '@bizhub-shared/components/CrystalProfileLink.vue'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import { ATTENTION_CHANGED_EVENT, ATTENTION_LIST_CHANGED_EVENT } from '@/api'
import AttentionMessageEvidence from './AttentionMessageEvidence.vue'
import AttentionReference from './AttentionReference.vue'
import EventCard from '../event/EventCard.vue'
import { eventFromAttention } from '@/erpnext/eventCard'
import { useAttentionSourceOrigin } from '@/erpnext/sourceOrigin'
import EmptyState from '../EmptyState.vue'
import UiSplit from '@/components/ui/UiSplit.vue'
import { RefreshCw } from '@lucide/vue'
import UiButton from '../ui/UiButton.vue'
import UiIconButton from '../ui/UiIconButton.vue'
import UiPageHeader from '../ui/UiPageHeader.vue'
import UiTabs from '../ui/UiTabs.vue'
import UiTag from '../ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { hasPermission } from '@/stores/auth'
import { usePeople } from '@/erpnext/documents'
import {
  DUTY_STALL_LIMIT, OTHER_MODULE, answerDuty, attentionModules, devHandoffLabel, executeAttentionAction, groupTodos, isCrystalId, isMissingWaybill, linkedDocumentsOf,
  isShelveOption, messageSourceOf, modulesOf, nativeActionKey, readable, recommendedOption, replyTodoOf, reviewActionOf, useAttentionTimeline, useDutyReview, useHistoryTodos,
  ATTENTION_LABELS, useSharedAttentionBoard, type AttentionItem, type AttentionTab, type Asking, type DutyWork,
} from '@/erpnext/attention'

const props = withDefaults(defineProps<{
  // 从哪个模块菜单进来（预先筛好）；不给就是总工作台。
  module?: string
  initialSearch?: string
  // 只看某一条规则（老销售异常页 ?anomaly_type= 的入口）。
  ruleCode?: string
  // 地址上选的模块（?m=，all＝全部），由页面从地址读好交进来。
  chosenModule?: string
}>(), { module: '', initialSearch: '', ruleCode: '', chosenModule: '' })

const route = useRoute()
const router = useRouter()

type Tab = AttentionTab
// 总工作台才有“要你处理的”；模块页里只看这个模块的异常和关注。
const withTodo = computed(() => !props.module)

// 和导航角标同一份读数（useSharedAttentionBoard）：标签上的数就是导航上写的数。
const board = useSharedAttentionBoard()
const { open, owner, askings, dutyWorks, stallOf } = board
const historyMode = computed(() => route.query.history === '1')

function readNow() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void board.reload().catch(() => {})
    board.failures.refresh()
    if (historyMode.value) void closed.reload()
  })
}

// 模块筛选：地址 ?m= 优先（all＝全部），没有就用进来的那个模块。
const activeModule = computed(() => {
  const chosen = props.chosenModule || String(route.query.m || '')
  if (chosen === 'all') return ''
  return chosen || props.module
})
function selectModule(key: string) {
  const query: Record<string, unknown> = { ...route.query, m: key || 'all' }
  delete query.sel
  void router.replace({ query: query as typeof route.query })
}

// 标签记在地址上（?tab=）；总工作台默认“要你处理的”，模块页默认“异常”。
const tab = computed<Tab>(() => {
  const value = String(route.query.tab || '')
  if (value === 'watch' || value === 'anomaly') return value
  // 值班台在办只在总工作台看；模块页只看本模块的异常和关注。原来的“待审”栏并进了值班台在办，旧链接 ?tab=review 落到这里。
  if ((value === 'review' || value === 'duty') && withTodo.value) return 'duty'
  if (value === 'todo' && withTodo.value) return 'todo'
  // 从别处点名一件事进来（?sel=编号，没给标签）：落在那件事所在的标签上（消息页“这条变成的事”就是这样进来的）。
  const named = !value && route.query.sel ? board.items.value.find((item) => item.key === String(route.query.sel)) : undefined
  const namedTab = named ? board.tabOf(named, withTodo.value) : null
  if (namedTab) return namedTab
  return withTodo.value ? 'todo' : 'anomaly'
})
function selectTab(value: string) {
  const query: Record<string, unknown> = { ...route.query, tab: value }
  delete query.sel
  void router.replace({ query: query as typeof route.query })
}

// 搜索和规则都记在地址上（?q=、?rule=），总监助手按这些现成筛选给链接，不另造一套表格筛选。
const search = ref(String(route.query.q || '') || props.initialSearch)
watch(() => [route.query.q, props.initialSearch], () => { search.value = String(route.query.q || '') || props.initialSearch })
const needle = computed(() => search.value.trim().toLowerCase())
watch(search, (value) => {
  const text = value.trim()
  if (text === String(route.query.q || '')) return
  void router.replace({ query: { ...route.query, q: text || undefined } })
})
const rule = computed(() => String(route.query.rule || '') || props.ruleCode)

// 历史照老各模块异常页能翻全部：按所选模块的编号前缀、规则、搜索词在 ERPNext 里筛，一次 200 条，“再看更早的”往前翻。
const historyLimit = ref(200)
const closed = useHistoryTodos({
  scopes: () => attentionModules.value.find((module) => module.key === activeModule.value)?.scopes || [],
  needle: () => needle.value,
  rule: () => rule.value,
  limit: historyLimit,
})

watch(historyMode, (on) => {
  if (on && !closed.data) readNow()
  if (!on) historyLimit.value = 200
})
let historyTimer: ReturnType<typeof setTimeout> | undefined
watch([activeModule, rule, needle, historyLimit], () => {
  if (!historyMode.value) return
  clearTimeout(historyTimer)
  historyTimer = setTimeout(() => { void closed.reload() }, 300)
})
const historyFull = computed(() => (closed.data?.length || 0) >= historyLimit.value)

// ---- 要你处理的：值班台在开着的待办下问你、还没回的 ----
// 在问你的（askings）、值班台在办的（dutyWorks）认法都在 erpnext/attention.ts 的 useAttentionBoard，手机待办同一份。
const todoReady = board.ready

// 按规则（老异常页的“异常类型”）筛：列出当前模块里出现过的规则，选了写进地址 ?rule=。
const ruleOptions = computed(() => {
  const seen = new Map<string, string>()
  for (const item of pool.value) {
    if (inModule(item) && item.code && !seen.has(item.code)) seen.set(item.code, item.label || item.code)
  }
  if (rule.value && !seen.has(rule.value)) seen.set(rule.value, rule.value)
  return [...seen].map(([code, label]) => ({ code, label })).sort((left, right) => left.label.localeCompare(right.label, 'zh'))
})
function selectRule(code: string) {
  void router.replace({ query: { ...route.query, rule: code || undefined, sel: undefined } })
}

const settledReviews = ref(new Set<string>())
const openItems = computed(() => board.items.value.filter((item) => !settledReviews.value.has(reviewActionOf(item)?.key || '')))
watch(board.items, (items) => {
  const present = new Set(items.map((item) => reviewActionOf(item)?.key))
  settledReviews.value = new Set([...settledReviews.value].filter((key) => present.has(key)))
})
const historyItems = computed(() => groupTodos(closed.data || []))
const pool = computed(() => (historyMode.value ? historyItems.value : openItems.value))

function matches(item: AttentionItem) {
  if (rule.value && item.code !== rule.value) return false
  if (!needle.value) return true
  return [item.label, item.reason, item.subject, item.referenceName, ...Object.values(item.fields)]
    .some((value) => String(value || '').toLowerCase().includes(needle.value))
}
// 模块页只认本模块（登记了“也在本模块里显示”的也算，如器具归库存）；总工作台按地址上选的模块筛（不选就是全部）。
const inModule = (item: { module: string }) => (props.module ? modulesOf(item).includes(props.module) : !activeModule.value || modulesOf(item).includes(activeModule.value))
const isWatch = (item: AttentionItem) => item.watched
// 一条开着的事落在哪个标签：总工作台里，在问你的进“要你处理的”，值班台手上开着的进“值班台在办”；
// 挂着待核对的单归值班台在办（模块页不显示）；其余按待办自带的分类分异常、关注。
function tabOf(item: AttentionItem): Tab | null {
  return board.tabOf(item, withTodo.value)
}
const countOf = (key: Tab) => openItems.value.filter((item) => inModule(item) && matches(item) && tabOf(item) === key).length

const tabs = computed(() => [
  ...(withTodo.value ? [
    { key: 'todo', label: ATTENTION_LABELS.todo, count: todoReady.value ? countOf('todo') : null },
    { key: 'duty', label: ATTENTION_LABELS.duty, count: todoReady.value ? countOf('duty') : null },
  ] : []),
  { key: 'anomaly', label: ATTENTION_LABELS.anomaly, count: todoReady.value && board.failures.ready.value ? countOf('anomaly') : null },
  { key: 'watch', label: ATTENTION_LABELS.watch, count: todoReady.value ? countOf('watch') : null },
])

// 左边列表的一行：模块、标题、状态、一句话、时间。
interface Row {
  key: string
  module: string
  title: string
  tag: { meaning: 'notice' | 'error' | 'watch' | 'done' | 'plan'; text: string }
  line: string
  time: string
  item?: AttentionItem
  asking?: Asking
  work?: DutyWork
}
const dutyTags = {
  working: { meaning: 'plan', text: '值班台在办' },
  // 交开发的叫法看事项本身（读消息入账的才叫“入账受阻”），见 dutyTag
  dev: { meaning: 'error', text: '交开发处理' },
  paused: { meaning: 'error', text: '值班台已暂停' },
  technical: { meaning: 'error', text: '读单出错' },
} satisfies Record<DutyWork['state'], Row['tag']>

function dutyTag(work: DutyWork): Row['tag'] {
  return work.state === 'dev' ? { meaning: 'error', text: devHandoffLabel(work) } : dutyTags[work.state]
}

function attentionRow(item: AttentionItem): Row {
  const asking = historyMode.value ? undefined : askings.value.get(item.key)
  const queued = historyMode.value || asking ? undefined : dutyWorks.value.get(item.key)
  const work = queued
  const tag: Row['tag'] = historyMode.value
    ? { meaning: 'done', text: item.status === 'Cancelled' ? '已撤' : '已关' }
    : asking ? { meaning: 'notice', text: ATTENTION_LABELS.todo }
      : work ? dutyTag(work)
        : isWatch(item) ? { meaning: 'watch', text: '关注' }
          : item.review ? { meaning: 'plan', text: ATTENTION_LABELS.duty }
            : { meaning: item.rows.some((row) => row.priority === 'High') ? 'error' : 'notice', text: ATTENTION_LABELS.anomaly }
  const firstLine = item.reason.split('\n')[0] || ''
  return {
    key: item.key,
    module: item.module,
    title: item.label,
    tag,
    line: asking ? readable(asking.question).trim().split('\n')[0] || ''
      : work?.text ? work.text.split('\n')[0] || ''
        : item.subject && !firstLine.startsWith(item.subject) ? `${item.subject} · ${firstLine}` : firstLine,
    time: historyMode.value ? item.modified : asking ? asking.at : work?.at || item.since,
    item,
    asking,
    work,
  }
}

const tabRows = computed<Row[]>(() => {
  if (historyMode.value) return pool.value.filter(matches).map(attentionRow)
  return openItems.value.filter((item) => matches(item) && tabOf(item) === tab.value).map(attentionRow)
})
const visible = computed(() => tabRows.value.filter(inModule))
// 左边读完（读到或明确没读到）才在右边说“没有”：读着的时候不说空（读失败左边 ReadBlock 给重试）。
const listSettled = computed(() => {
  const reads = historyMode.value ? [closed] : [open]
  return reads.every((read) => read.data != null || Boolean(read.error))
})
const emptyText = computed(() => ({ todo: '现在没有要你处理的事', duty: '值班台手上没有在办的事',
  anomaly: board.failures.ready.value ? '现在没有异常' : '读单异常尚未核对', watch: '现在没有关注' })[tab.value])

// 模块筛选带数：数的是当前标签里的条目（按 inModule 同一个认法，归入库存的子模块也参与计数）。
const moduleTabs = computed(() => {
  const countIn = (key: string) => tabRows.value.filter((row) => modulesOf(row).includes(key)).length
  const chips = attentionModules.value.map((module) => ({ key: module.key, label: module.label, count: countIn(module.key) }))
  if (countIn(OTHER_MODULE)) chips.push({ key: OTHER_MODULE, label: '其他', count: countIn(OTHER_MODULE) })
  // 只列这个标签里有条目的模块（加上正选着的那个）；看历史时没有数，模块全列出来好往回翻。
  const shown = historyMode.value ? chips : chips.filter((chip) => chip.count || chip.key === activeModule.value)
  return [{ key: 'all', label: '全部', count: tabRows.value.length }, ...shown]
    .map((chip) => ({ ...chip, count: historyMode.value ? null : chip.count }))
})
const moduleLabel = (key: string) => attentionModules.value.find((module) => module.key === key)?.label || '其他'
const pageTitle = computed(() => {
  const base = activeModule.value && props.module ? `${moduleLabel(activeModule.value)} · 异常和关注` : '工作台'
  return historyMode.value ? `${base} · 历史` : base
})

// 选中一条在右边看：选中项写进地址（?sel=编号），刷新、转发都还在；没选就看第一条，右边不空着。
const selectedKey = computed(() => String(route.query.sel || ''))
const current = computed<Row | null>(() => visible.value.find((row) => row.key === selectedKey.value
  || row.item?.rows.some((item) => item.bizhub_todo_key === selectedKey.value)) || visible.value[0] || null)
const selected = computed(() => current.value?.item || null)
const reviewAction = computed(() => selected.value && hasPermission('messages.review') ? reviewActionOf(selected.value) : null)
const timeline = useAttentionTimeline(() => selected.value, () => owner.value)
const timelineReads = computed(() => [timeline.copies.value, timeline.comments.value].filter((read) => read !== null && read !== undefined))
function select(row: Row) {
  void router.replace({ query: { ...route.query, sel: row.key } })
}

function shortTime(value?: string | null) {
  if (!value) return ''
  const text = String(value).replace('T', ' ')
  const year = text.slice(0, 4)
  return `${year === String(new Date().getFullYear()) ? '' : `${year}-`}${text.slice(5, 16)}`
}

// 派给谁：写账号自带的全名（值班台、读单这类服务账号的全名就是这两个字），不写邮箱。
const people = usePeople(() => selected.value?.assignees || [])

// 右边那张事件卡（六行写法照 erpnext/eventCard.ts）：说明只有一行的，经过取待办下的评论。
// 这件事是哪条消息变成的（挂的往来记录，或说明原文里的消息号）：卡里“来源”一行摆原消息证据卡，不再单列“看原消息”链接。
const dutyReview = useDutyReview(() => selected.value)
const attentionSource = useAttentionSourceOrigin(() => selected.value, () => dutyReview.value?.communication)
const messageSource = computed(() => selected.value && (messageSourceOf(selected.value)
  || (dutyReview.value?.communication ? { name: dutyReview.value.communication } : null)))
const messageKey = computed(() => JSON.stringify(messageSource.value))
const card = computed(() => {
  if (!selected.value) return null
  const model = eventFromAttention(selected.value, timeline.records.value)
  if (dutyReview.value?.reason) model.why = dutyReview.value.reason
  if (messageSource.value && model.source?.link) {
    model.source = model.source.text === '原来那条消息' ? null : { text: model.source.text }
  }
  return model
})
// 涉及的原单据：待办和原消息挂的单据、退货明细上的原发货单，加上说明里写的单号。
const messageDocs = ref<{ doctype: string; name: string }[]>([])
watch([() => current.value?.key, messageKey], () => { messageDocs.value = [] })
const linkedDocs = computed(() => selected.value ? linkedDocumentsOf(selected.value, messageDocs.value) : [])
const stall = computed(() => (selected.value && !historyMode.value ? stallOf(selected.value) : 0))

const reply = ref('')
const busy = ref(false)
const message = ref('')
const messageItem = ref('')
const failed = ref(false)
const replyBox = ref<HTMLTextAreaElement | null>(null)
let lastCompositionEndAt: number | null = null
// 待办详情做减法（所有者 12-10 拍板 #2）：不再常驻大输入框。点“自己写一句”或需要写原因的快捷按钮（转为关注、结案）才就地展开多行输入框。
type ComposeMode = 'reply' | 'watch' | 'close'
const composeMode = ref<ComposeMode | null>(null)
function resizeReplyBox() {
  const el = replyBox.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(Math.max(el.scrollHeight, 78), 220)}px`
}
function onComposeEnd(event: CompositionEvent) {
  lastCompositionEndAt = event.timeStamp
}
watch(() => current.value?.key, () => { reply.value = ''; composeMode.value = null })
watch([reply, composeMode], () => { void nextTick(resizeReplyBox) })
watch(() => route.fullPath, () => { message.value = ''; failed.value = false })
function openCompose(mode: ComposeMode, keep = false) {
  if (!keep && composeMode.value !== mode) reply.value = ''
  composeMode.value = mode
  void nextTick(() => {
    resizeReplyBox()
    replyBox.value?.focus()
  })
}
function closeCompose() {
  composeMode.value = null
  reply.value = ''
}
const composeCopy = computed(() => {
  if (composeMode.value === 'watch') return { label: '为什么只关注', placeholder: '写一句为什么只关注', action: '确认转为关注' }
  if (composeMode.value === 'close') return { label: '为什么结案', placeholder: '写一句为什么结案', action: '确认结案' }
  return current.value?.asking
    ? { label: '你的回答', placeholder: '自己写一句回答', action: '回答' }
    : { label: '交代怎么处理', placeholder: '例如：这单是自提，无需快递单号', action: '交给值班台' }
})
function submitCompose(item: AttentionItem, asking?: Asking) {
  if (composeMode.value === 'watch') void act(item, 'watch')
  else if (composeMode.value === 'close') void act(item, 'close')
  else sendInstruction(item, asking)
}
function onComposeEnter(event: KeyboardEvent, item: AttentionItem, asking?: Asking) {
  if (event.shiftKey) return
  if (event.isComposing || event.keyCode === 229) return
  if (lastCompositionEndAt !== null && Math.abs(event.timeStamp - lastCompositionEndAt) < 50) return
  event.preventDefault()
  if (reply.value.trim() && !busy.value) submitCompose(item, asking)
}
function pickSuggestion(option: string) {
  reply.value = option
  if (selected.value && current.value?.asking && isMissingWaybill(selected.value)
    && option === '确认无需快递单号（客户自提或专车，结案）') {
    sendInstruction(selected.value, current.value.asking)
    return
  }
  openCompose('reply', true)
}

async function say(item: AttentionItem, text: string, done: string, asking?: Asking) {
  if (busy.value) return
  const from = route.fullPath
  busy.value = true
  message.value = ''
  messageItem.value = item.key
  failed.value = false
  try {
    const actionKey = reviewActionOf(item)?.key || item.actionKey || nativeActionKey(item, true)
    if (actionKey) {
      const action = asking && actionKey.includes(':erpnext:') ? 'answer_duty' : 'handoff'
      const result = await executeAttentionAction(actionKey, action, text)
      if (result?.status !== 'handed_off') throw new Error('值班台暂时没收到，请刷新后再试。')
    } else {
      const target = asking?.todo || replyTodoOf(item, owner.value)
      if (!target) throw new Error('这条没有待办可以回话')
      await answerDuty(target, text)
    }
    if (current.value?.key === item.key) {
      reply.value = ''
      composeMode.value = null
    }
    toast.success(done)
    void board.reload().catch(() => {})
    void timeline.comments.value?.reload().catch(() => {})
  } catch (reason: any) {
    if (route.fullPath === from) {
      failed.value = true
      const detail = actionError(reason)
      message.value = /[\u4e00-\u9fff]/.test(detail) ? detail : '没记上，请再试一次。'
    }
  } finally {
    busy.value = false
  }
}

function actionError(reason: any) {
  const detail = reason?.response?.data?.detail
  return readable(String(detail?.message || (typeof detail === 'string' ? detail : '')
    || reason?.messages?.join('；') || reason?.message || '')).trim()
}

async function settleReview(item: AttentionItem, actionId: string) {
  const action = reviewActionOf(item)
  if (!action || busy.value) return
  busy.value = true
  message.value = ''
  messageItem.value = item.key
  failed.value = false
  try {
    const result = await executeAttentionAction(action.key, actionId)
    if (result?.status !== 'applied' || !(result.readback?.verified ?? result.readback?.formal_readback_verified)) {
      throw new Error('正式记录还没确认办结，这条待审仍保留。')
    }
    settledReviews.value = new Set([...settledReviews.value, action.key])
    toast.success(actionId === 'apply_as_is' ? '已入账，已核对正式记录。' : '已跳过，待审已结案。')
    void board.reload().catch(() => {})
  } catch (reason) {
    failed.value = true
    message.value = actionError(reason) || '这次没办成，请刷新后再试。'
    void board.reload().catch(() => {})
  } finally {
    busy.value = false
  }
}

// 主按钮：把写的这句话原样交给值班台（在问你时就是回答它）。
function sendInstruction(item: AttentionItem, asking?: Asking) {
  const text = reply.value.trim()
  if (!text) return
  void say(item, text, '已提交，等待值班台接手。', asking)
}

function askForManualReview(item: AttentionItem) {
  void say(item, '这件事先放着，请转人工核对，等我确认以后再继续处理。', '已请值班台转人工核对。')
}

// 转关注、结案都要写一句原因（就地展开的那一行里写）；关注的快捷结案带固定说法，那一行里写了就接在后面。
// 转关注、转异常、结案都走待办的统一处理入口当场办；转为异常没有统一入口的（不在登记规则里的待办）直接提示，不交值班台。
async function act(item: AttentionItem, kind: 'watch' | 'restore' | 'close' | 'no_waybill' | 'acknowledged') {
  const note = reply.value.trim()
  if ((kind === 'watch' || kind === 'close') && !note) {
    openCompose(kind)
    return
  }
  const extra = note ? `；${note}` : ''
  const text = kind === 'watch' ? `转为关注，原因：${note}`
    : kind === 'close' ? `结案，原因：${note}`
      : kind === 'no_waybill' ? `结案，原因：确认这单无需快递单号${extra}`
        : kind === 'acknowledged' ? `结案，原因：已知悉${extra}` : ''
  const actionKey = nativeActionKey(item)
  if (kind === 'restore' && !actionKey) {
    messageItem.value = item.key
    failed.value = true
    message.value = '这条待办没有统一处理入口，请从原单据办理。'
    return
  }
  if (actionKey && (kind === 'watch' || kind === 'restore' || kind === 'close' || kind === 'acknowledged')) {
    if (busy.value) return
    busy.value = true
    try {
      // 转为异常原因可不写：留空交给统一入口补默认留痕；结案没写就按“已知悉”。
      const result = await executeAttentionAction(
        actionKey, kind === 'watch' ? 'as_is' : kind === 'restore' ? 'restore' : 'close',
        kind === 'restore' ? note : note || '已知悉')
      if (result?.status !== 'applied' || !result.readback?.verified) throw new Error('正式记录还没确认处理结果。')
      toast.success(kind === 'watch' ? '已转为关注' : kind === 'restore' ? '已转为异常' : '已结案')
      if (current.value?.key === item.key) closeCompose()
      await board.reload()
      void timeline.comments.value?.reload().catch(() => {})
    } catch (reason) {
      messageItem.value = item.key
      failed.value = true
      message.value = actionError(reason) || '这次没办成，请刷新后再试。'
    } finally {
      busy.value = false
    }
    return
  }
  await say(item, text, '已交给值班台办，改好后这条会自己换到对应标签。')
}

function refreshOpen() {
  return board.reload()
}

// 工具条最右的刷新小图标：在办、失败和（看历史时）已结的原地再读一次，读回来之前按不动（不整页重载）。
const refreshing = ref(false)
async function refreshNow() {
  if (refreshing.value) return
  refreshing.value = true
  try {
    if (await ensureErpnextSession() !== 'ready') return
    board.failures.refresh()
    await Promise.allSettled([board.reload(), ...(historyMode.value ? [closed.reload()] : [])])
  } finally {
    refreshing.value = false
  }
}

function toggleHistory() {
  const query = { ...route.query }
  if (historyMode.value) delete query.history
  else {
    query.history = '1'
    if (query.tab === 'todo' || query.tab === 'duty' || (!query.tab && withTodo.value)) query.tab = 'anomaly'
  }
  delete query.sel
  void router.replace({ query })
}

// 值班台、待审单有变化时（推送）重读待办和评论。
function refreshTodo() { readNow() }
onMounted(() => {
  readNow()
  window.addEventListener(ATTENTION_CHANGED_EVENT, refreshTodo)
  window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshTodo)
})
onBeforeUnmount(() => {
  window.removeEventListener(ATTENTION_CHANGED_EVENT, refreshTodo)
  window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshTodo)
})
</script>

<template>
  <div class="attention-workbench">
    <UiPageHeader :title="pageTitle" />

    <div class="attention-workbench__bar">
      <UiTabs v-if="!historyMode" :tabs="tabs" :model-value="tab" aria-label="要你处理的、异常、关注" @update:model-value="selectTab" />
      <div class="attention-workbench__tools">
        <BusinessSearchField v-model="search" class="attention-workbench__search" :placeholder="tab === 'todo' && !historyMode ? '搜要你处理的事' : '搜规则、对象、说明'" />
        <select
          v-if="ruleOptions.length && (tab !== 'todo' || historyMode)"
          class="attention-workbench__rule"
          :value="rule"
          aria-label="按规则看"
          @change="selectRule(($event.target as HTMLSelectElement).value)"
        >
          <option value="">全部规则</option>
          <option v-for="option in ruleOptions" :key="option.code" :value="option.code">{{ option.label }}</option>
        </select>
        <UiButton v-if="tab !== 'todo' || historyMode" variant="link" @click="toggleHistory">
{{ historyMode ? '回到当前' : '历史' }}
        </UiButton>
        <UiIconButton label="再读一次" :disabled="refreshing" @click="refreshNow">
          <RefreshCw :size="15" aria-hidden="true" />
        </UiIconButton>
      </div>
    </div>

    <UiTabs
      v-if="!props.module && moduleTabs.length > 1"
      class="attention-workbench__modules"
      :tabs="moduleTabs"
      :model-value="activeModule || 'all'"
      aria-label="按模块看"
      @update:model-value="selectModule($event === 'all' ? '' : $event)"
    />
    <slot name="notice" />

    <UiSplit list-class="attention-workbench__list">
      <template #list>
        <div v-if="!historyMode && tab === 'anomaly' && board.failures.error.value" role="alert">
          读单异常暂时没读到。<UiButton variant="link" @click="board.failures.refresh()">再读一次</UiButton>
        </div>
        <ReadBlock :reads="historyMode ? closed : open" :label="historyMode ? '历史' : tab === 'todo' ? '要你处理的事' : '待办'">
          <!-- 空了只在右边说一次结果和一个能办的动作（审计 P2-5），左边不再重复。 -->
        </ReadBlock>
        <button
          v-for="row in visible"
          :key="row.key"
          type="button"
          class="attention-workbench__row"
          :class="{ selected: row.key === current?.key }"
          :aria-current="row.key === current?.key"
          @click="select(row)"
        >
          <span class="attention-workbench__row-head">
            <UiTag v-if="!activeModule" meaning="info" quiet>{{ moduleLabel(row.module) }}</UiTag>
            <strong>{{ row.title }}</strong>
            <UiTag :meaning="row.tag.meaning">{{ row.tag.text }}</UiTag>
          </span>
          <span v-if="row.line" class="attention-workbench__row-text">{{ row.line }}</span>
          <time class="attention-workbench__row-time">{{ shortTime(row.time) }}</time>
        </button>
        <UiButton
          v-if="historyMode && historyFull"
          variant="link"
          class="attention-workbench__more"
          @click="historyLimit += 200"
        >再看更早的</UiButton>
      </template>

        <p v-if="message && messageItem !== current?.key" class="attention-workbench__message" :class="{ failed }" role="status">{{ message }}</p>
        <template v-if="!current">
          <EmptyState v-if="listSettled" icon="check" tone="good"
            :title="needle ? `没有“${search}”相关的条目` : historyMode ? '还没有关掉的条目' : emptyText"
            :action-label="historyMode ? undefined : '看已办历史'" @action="toggleHistory" />
        </template>

        <div v-else-if="selected && card" :key="current.key" class="attention-workbench__detail">
          <EventCard :model="card" :kicker="moduleLabel(selected.module)" :source-tag="attentionSource" :source-linkable="!messageSource">
            <template #tags>
              <UiTag v-if="selected.status !== 'Open'" meaning="done">{{ selected.status === 'Cancelled' ? '已撤' : '已关' }}</UiTag>
              <UiTag v-else :meaning="current.tag.meaning">{{ ATTENTION_LABELS[tab] }}</UiTag>
            </template>

            <template #lead>
              <section v-if="current.work" class="attention-workbench__work" aria-label="值班台在办">
                <p class="attention-workbench__kicker">
                  <template v-if="current.work.state === 'working'">
                    {{ current.work.at ? `值班台正在处理 · ${shortTime(current.work.at)} 接手` : '等值班台接手' }}
                  </template>
                  <template v-else-if="current.work.state === 'dev'">程序在修 · {{ shortTime(current.work.at) }} 转交</template>
                  <template v-else>值班台已暂停</template>
                </p>
                <p v-if="current.work.text" class="attention-workbench__question">{{ current.work.text }}</p>
                <p v-else class="attention-workbench__mute">值班台还没记进度。</p>
                <UiButton variant="link" @click="openCompose('reply')">自己写一句交代</UiButton>
              </section>

              <section v-if="current.asking" class="attention-workbench__ask" aria-label="值班台问你">
                <p class="attention-workbench__kicker">值班台问你 · {{ shortTime(current.asking.at) }}</p>
                <p class="attention-workbench__question">{{ readable(current.asking.question) || '请核对这件事后回复。' }}</p>
                <!-- 现成答案竖排一项一行：第一个实质选项标“推荐”，“先挂着”画成文字链接（所有者 12-16：横排折行的长按钮一眼看不出区别）。 -->
                <div v-if="current.asking.suggestions.length" class="attention-workbench__suggestions" role="group" aria-label="现成的答案">
                  <UiButton v-for="option in current.asking.suggestions" :key="option" :variant="isShelveOption(option) ? 'link' : 'secondary'" :disabled="busy" @click="pickSuggestion(option)">
                    <span>{{ readable(option) || '采用建议' }}</span>
                    <UiTag v-if="option === recommendedOption(current.asking.suggestions)">推荐</UiTag>
                  </UiButton>
                </div>
              </section>
            </template>

            <template #fact="{ value }">
              <CrystalProfileLink v-if="isCrystalId(value)" :crystal-id="value" default-step="photos" />
              <template v-else>{{ value }}</template>
            </template>

            <template v-if="linkedDocs.length" #involves>
              <AttentionReference
                v-for="doc in linkedDocs"
                :key="`${doc.doctype}:${doc.name}`"
                :doctype="doc.doctype"
                :name="doc.name"
              />
            </template>

            <template v-if="messageSource" #source>
              <AttentionMessageEvidence :key="messageKey" :source="messageSource" @documents="messageDocs = $event" />
            </template>

            <template v-if="selected.status === 'Open' && !historyMode" #actions>
              <div v-if="reviewAction" class="attention-workbench__reply">
                <UiButton variant="primary" :disabled="busy" @click="settleReview(selected, 'apply_as_is')">确认按建议入账</UiButton>
                <UiButton :disabled="busy" @click="settleReview(selected, reviewAction.skip)">跳过不用记</UiButton>
              </div>
              <p v-if="current.work?.state !== 'paused' && stall >= DUTY_STALL_LIMIT" class="attention-workbench__stall" role="status">
                值班台已经连续 {{ stall }} 次接手这件事都没办下去。可以自己写一句交给值班台继续办。
              </p>
              <div class="attention-workbench__reply">
                <UiButton v-if="current.work" :disabled="busy" @click="askForManualReview(selected)">请转人工核对</UiButton>
                <!-- 待审和关注都能快捷结案；关注（值班台转来的、规则天生默认的都算）能转为异常，和异常那栏的“转为关注”对称。 -->
                <template v-if="isWatch(selected) || (selected.review && !reviewAction)">
                  <UiButton v-if="isMissingWaybill(selected)" :disabled="busy" @click="act(selected, 'no_waybill')">确认无需快递单号</UiButton>
                  <UiButton v-else :disabled="busy" @click="act(selected, 'acknowledged')">已知悉结案</UiButton>
                  <UiButton v-if="isWatch(selected)" :disabled="busy" @click="act(selected, 'restore')">转为异常</UiButton>
                </template>
                <template v-else>
                  <UiButton :disabled="busy" @click="openCompose('watch')">转为关注</UiButton>
                  <UiButton :disabled="busy" @click="openCompose('close')">让值班台结案</UiButton>
                </template>
                <UiButton variant="link" :disabled="busy" @click="openCompose('reply')">自己写一句</UiButton>
              </div>
              <!-- 点了“自己写一句”或要写原因的按钮才就地展开的多行回复框，按钮区独立在下方。 -->
              <div v-if="composeMode" class="attention-workbench__compose">
                <textarea
                  ref="replyBox"
                  v-model="reply"
                  rows="3"
                  class="attention-workbench__line-input"
                  :disabled="busy"
                  :aria-label="composeCopy.label"
                  :placeholder="composeCopy.placeholder"
                  @input="resizeReplyBox"
                  @compositionend="onComposeEnd"
                  @keydown.enter="onComposeEnter($event, selected, current.asking)"
                  @keydown.esc.prevent="closeCompose"
                />
                <div class="attention-workbench__compose-bar">
                  <span class="attention-workbench__compose-hint">回车发送，Shift+回车换行</span>
                  <div class="attention-workbench__compose-actions">
                    <UiButton variant="primary" :disabled="busy || !reply.trim()" @click="submitCompose(selected, current.asking)">
                      {{ busy ? '正在记…' : composeCopy.action }}
                    </UiButton>
                    <UiButton variant="link" :disabled="busy" @click="closeCompose">取消</UiButton>
                  </div>
                </div>
              </div>
              <!-- 模块自己的处理动作（比如物流的“这是私人件”），由该模块的入口页放进来；办完调 refresh 重读。 -->
              <slot name="item-actions" :item="selected" :refresh="refreshOpen" />
              <p v-if="message && messageItem === current.key" class="attention-workbench__message" :class="{ failed }" role="status">{{ message }}</p>
            </template>

            <template #footer>
              {{ shortTime(selected.since) }} 出现 · 最后变化 {{ shortTime(selected.modified) }}<template v-if="selected.assignees.length"> · 派给 {{ selected.assignees.map(people.say).join('、') }}</template>
            </template>
          </EventCard>
          <section class="attention-workbench__timeline" aria-label="处理时间线">
            <h3>处理时间线</h3>
            <ReadBlock :reads="timelineReads" label="处理时间线">
              <ol v-if="timeline.entries.value.length">
                <li v-for="entry in timeline.entries.value" :key="entry.key">
                  <div><strong>{{ entry.label }}</strong><time>{{ shortTime(entry.at) }}</time></div>
                  <p>{{ entry.text }}</p>
                </li>
              </ol>
              <p v-else class="attention-workbench__mute">还没有处理记录。</p>
              <UiButton v-if="timeline.comments.value?.hasNextPage" variant="link"
                @click="timeline.comments.value?.next()">翻看更早记录</UiButton>
            </ReadBlock>
          </section>
        </div>
    </UiSplit>
  </div>
</template>

<style scoped>
.attention-workbench__timeline { margin-top: var(--ds-space-4); padding: var(--ds-space-3) var(--ds-space-4); border-top: 1px solid var(--ds-line); }
.attention-workbench__timeline h3 { margin: 0 0 var(--ds-space-2); font-size: var(--ds-fs-body); }
.attention-workbench__timeline ol { margin: 0; padding: 0; list-style: none; }
.attention-workbench__timeline li { padding: var(--ds-space-2) 0 var(--ds-space-2) var(--ds-space-3); border-left: 2px solid var(--ds-line); }
.attention-workbench__timeline time { margin-inline-start: var(--ds-space-2); color: var(--ds-secondary); }
.attention-workbench__timeline p { margin: var(--ds-space-1) 0 0; white-space: pre-wrap; overflow-wrap: anywhere; }

.attention-workbench {
  display: grid;
  gap: var(--ds-space-3);
  align-content: start;
}

.attention-workbench__bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-3) var(--ds-space-4);
}

.attention-workbench__tools {
  display: flex;
  flex-wrap: nowrap;
  align-items: center;
  gap: var(--ds-space-3);
}

.attention-workbench__search {
  width: 300px;
}

.attention-workbench__rule {
  max-width: 12rem;
  height: 32px;
  padding: 0 var(--ds-space-2);
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
}

.attention-workbench__modules {
  justify-self: start;
}

.attention-workbench__mute {
  margin: 0;
  padding: var(--ds-space-4) var(--ds-space-2);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.attention-workbench__more {
  display: block;
  margin: var(--ds-space-3) auto;
}

.attention-workbench__row {
  position: relative;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 3px;
  width: 100%;
  padding: var(--ds-space-3) var(--ds-space-4) var(--ds-space-3) 6px;
  border: 0;
  border-bottom: 1px solid var(--ds-line);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}

.attention-workbench__row:hover {
  background: var(--ds-hover);
}

.attention-workbench__row.selected {
  background: var(--ds-selected);
}

/* 选中行左边的绿色细线（532 绿的四处之一）。 */
.attention-workbench__row.selected::before {
  content: "";
  position: absolute;
  top: 0;
  bottom: 0;
  left: -12px;
  width: 2px;
  border-radius: 1px;
  background: var(--ds-beam);
}

.attention-workbench__row-head {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}

.attention-workbench__row-head strong {
  font-size: var(--ds-fs-body);
  font-weight: var(--ds-weight-medium);
}

.attention-workbench__row-text {
  /* 列表里一件事最多两行，全文在右边事件卡里。 */
  display: -webkit-box;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  color: var(--ds-secondary);
  overflow-wrap: anywhere;
}

.attention-workbench__row-time {
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
  font-variant-numeric: tabular-nums;
}

.attention-workbench__detail {
  display: grid;
  gap: var(--ds-space-4);
  width: 100%;
  max-width: 880px;
}

.attention-workbench__kicker {
  margin: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

/* 就地展开的多行回复框（自己写一句、转关注或结案的原因）：平时不占地方，按钮独立在下方一行。 */
.attention-workbench__compose {
  display: grid;
  gap: var(--ds-space-2);
  width: 100%;
}

.attention-workbench__line-input {
  box-sizing: border-box;
  width: 100%;
  min-height: 78px;
  max-height: 220px;
  padding: 8px 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-body);
  line-height: 1.5;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
  overflow-y: auto;
  resize: vertical;
  field-sizing: content;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out);
}

.attention-workbench__compose-bar {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-2);
  width: 100%;
}

.attention-workbench__compose-hint {
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

.attention-workbench__compose-actions {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  flex-shrink: 0;
  margin-inline-start: auto;
}

.attention-workbench__line-input:focus {
  border-color: var(--ds-accent);
  outline: none;
}

.attention-workbench__line-input:disabled {
  opacity: 0.7;
}

.attention-workbench__message {
  margin: 0;
  color: var(--ds-success);
  font-size: var(--ds-fs-caption);
}

/* 值班台连续接手没推进：克制的琥珀色提示条。 */
.attention-workbench__stall {
  margin: 0;
  padding: var(--ds-space-2) var(--ds-space-3);
  border-left: 2px solid var(--ds-warn);
  border-radius: var(--ds-radius);
  background: var(--ds-warn-bg);
  color: var(--ds-text);
  font-size: var(--ds-fs-caption);
  overflow-wrap: anywhere;
}

.attention-workbench__message.failed {
  color: var(--ds-danger);
}

.attention-workbench__work {
  display: grid;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3) var(--ds-space-4);
  border-left: 2px solid var(--ds-plan);
  background: var(--ds-card-soft);
  border-radius: var(--ds-radius);
}

.attention-workbench__ask {
  display: grid;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3) var(--ds-space-4);
  border-left: 2px solid var(--ds-warn);
  background: var(--ds-card-soft);
  border-radius: var(--ds-radius);
}

.attention-workbench__question {
  margin: 0;
  font-size: var(--ds-fs-body);
  line-height: 1.6;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.attention-workbench__suggestions {
  display: flex;
  flex-direction: column;
  align-items: stretch;
  gap: var(--ds-space-2);
  max-width: 560px;
}

.attention-workbench__suggestions .ui-button--secondary {
  justify-content: space-between;
  gap: var(--ds-space-3);
  min-height: 40px;
  padding: var(--ds-space-2) var(--ds-space-3);
  font-size: var(--ds-fs-body);
  line-height: 1.5;
  text-align: left;
  white-space: normal;
  overflow-wrap: anywhere;
}

.attention-workbench__suggestions .ui-button--link {
  align-self: flex-start;
  color: var(--ds-secondary);
}

.attention-workbench__suggestions .ui-tag { flex: none; }

.attention-workbench__reply {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-2);
}

@media (max-width: 820px) {
  .attention-workbench__tools { flex-wrap: wrap; }
  .attention-workbench__search { width: 100%; }
  .attention-workbench__row.selected::before { left: -8px; }
}

</style>
