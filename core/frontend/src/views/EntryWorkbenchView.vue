<script setup lang="ts">
// 员工手动录入工作台（事项 #220，方案 FINAL-PLAN 4.1，工作台形态）：四类场景，员工只存草稿，有入账权的人预览后入账。
// 能不能建、改、入账都由 ERPNext 按本人角色判（页面按钮只是体验）；入账走后端 /api/entry，整单带版本提交、回读。
// 第二期（事项 #225）：拍照、按住说、贴文字、数电票、表格快速预填（只填人没改过的格子）；原件存草稿后挂上；报销页签只交待办不记账。
// 事项 #238（所有者 12-13 嫌界面粗糙）：去掉左右分栏，单据居中当主角；草稿与待入账收进右侧抽屉；往来方、货品用 frappe-ui 搜索下拉替掉原生 datalist。
import { computed, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { call, Tooltip } from 'frappe-ui'
import {
  AlertTriangle, ChevronRight, Copy, FilePlus2, Inbox, OctagonX, Plus, ScanBarcode, Search, Trash2,
} from '@lucide/vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiIconButton from '@/components/ui/UiIconButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import UiDateField from '@/components/ui/UiDateField.vue'
import EntryPrefillCard, { type EntryPhoto } from '@/components/entry/EntryPrefillCard.vue'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { useEntryPrefill } from '@/composables/useEntryPrefill'
import {
  applyEntryFulfillment, applyEntryOrder, assignEntryDraft, discardEntryDraft, entryError, getEntryBoot, previewEntryFulfillment,
  previewEntryOrder, reviewEntryFulfillment, saveEntryFulfillmentDraft, saveEntryOrderDraft,
  type EntryMovement, type EntryScene, type EntrySceneKey,
} from '@/api'
import { siteToday, useScopedRead, useViewList } from '@/erpnext/documents'
import {
  accumulateScan, attachOriginal, composing, copyLastOrder, dateField, dateLabel, downscaleImage, frequentItems, isOrderScene,
  itemDefaults, mergePrefillLines, newLine, useOpenOrders, orderLines, partyDefaults, partyLabel, pasteRows,
  scanBarcode, submitEntryExpense,
  type EntryBootFull, type EntryLine, type LinkOption, type OpenOrder, type OrderLine, type PrefillResult,
} from '@/erpnext/entry'
import { logout, isEntryOnlyAccount } from '@/stores/auth'
import { fmtNumber, formatDecimalMoney } from '@/utils/salesDisplay'
import { useRouter } from 'vue-router'

type DraftRow = Record<string, any> & { name: string; owner: string; modified: string; grand_total?: number }

const router = useRouter()
const boot = shallowRef<EntryBootFull | null>(null)
const bootError = ref('')
const sceneKey = ref<EntrySceneKey | 'expense' | ''>('')
const listTab = ref<'mine' | 'pending'>('mine')
const scenes = computed(() => (boot.value?.scenes || []).filter(scene => scene.can_create || scene.can_submit))
const scene = computed<EntryScene | null>(() => scenes.value.find(item => item.key === sceneKey.value) || null)
const expenseMode = computed(() => sceneKey.value === 'expense')
const sceneTabs = computed(() => [
  ...scenes.value.map(item => ({ key: item.key, label: item.label })),
  ...(boot.value?.expense ? [{ key: 'expense', label: '报销' }] : []),
])
const supervisor = computed(() => Boolean(scene.value?.can_submit))
const entryOnly = computed(() => isEntryOnlyAccount())

async function loadBoot() {
  bootError.value = ''
  try {
    boot.value = await getEntryBoot()
    if (!sceneTabs.value.some(item => item.key === sceneKey.value)) sceneKey.value = (sceneTabs.value[0]?.key || '') as typeof sceneKey.value
  } catch (error) {
    bootError.value = entryError(error).message
  }
}

// —— 草稿抽屉：我的草稿 / 待入账（视图目录 entry.workbench 登记的来源，总管照同一份取） ——
// 两份都读（待入账只给能入账的人），右上按钮角标才数得准；没有草稿时页面上一点地方都不占。
function draftList(tab: 'mine' | 'pending') {
  return useScopedRead(() => (scene.value && boot.value && (tab === 'mine' || supervisor.value) ? `${scene.value.key}:${tab}:${boot.value.user}` : ''), () => {
    if (!scene.value || !boot.value) return null
    return useViewList<DraftRow>('entry.workbench', `${tab}_${scene.value.key}`, () => ({}),
      { cacheKey: ['entry-workbench', tab, scene.value.key, boot.value.user] })
  })
}
const mineList = draftList('mine')
const pendingList = draftList('pending')
const list = computed(() => (listTab.value === 'pending' ? pendingList.value : mineList.value))
const rows = computed(() => list.value?.data || [])
const mineRows = computed(() => mineList.value?.data || [])
const pendingRows = computed(() => (supervisor.value ? pendingList.value?.data || [] : []))
const draftCount = computed(() => new Set([...mineRows.value, ...pendingRows.value].map(row => row.name)).size)
const listTabs = computed(() => [
  { key: 'mine', label: '我的草稿', count: mineRows.value.length },
  ...(supervisor.value ? [{ key: 'pending', label: '待入账', count: pendingRows.value.length }] : []),
])
const drawer = ref(false)
const readAt = ref<number | null>(null)
watch(() => [mineList.value?.data, pendingList.value?.data], ([data]) => { if (data) readAt.value = Date.now() })
const listLoading = computed(() => Boolean(mineList.value?.loading || pendingList.value?.loading))
const reloadList = () => { mineList.value?.reload?.(); pendingList.value?.reload?.() }

// —— 右栏表单 ——
const form = reactive({
  name: '', modified: '', owner: '', requestId: '',
  party: '', partyName: '', priceList: '', currency: '', date: '', poNo: '', warehouse: '',
})
const lines = ref<EntryLine[]>([newLine()])
// 预填：往来方格子的 AI 标记（绿黄红）和人改没改过；人改过的格子 AI 不再动（方案 3.2）。
const partyAi = ref<'' | 'green' | 'yellow' | 'red'>('')
const partyTouched = ref(false)
const partyRaw = ref('')
const partyCandidates = ref<LinkOption[]>([])
const photos = ref<EntryPhoto[]>([])
// AI 刚填过时卡底显示“几处对上 / 待选 / 没对上”，人点叉收起；下一次预填再出来。
const countsDismissed = ref(false)
const pasteText = ref('')
const expense = reactive({ amount: '', reason: '', date: '', payee: '', touched: {} as Record<string, boolean> })
const more = ref(false)
const total = ref<number | null>(null)
const busy = ref(false)
const message = ref('')
const problem = ref('')
const preview = shallowRef<Record<string, any> | null>(null)
// 上次存下（或打开）时的整单：没改过就不再存一遍，主管只预览别人的草稿不写账本。
const savedDoc = ref('')
const assignTo = ref('')
const chips = ref<LinkOption[]>([])
const scanText = ref('')
// 扫码框平时收起，点单据卡右上的扫码图标才展开（不再常驻占表头三分之一）。
const scanOpen = ref(false)
const scanInput = ref<HTMLInputElement | null>(null)
const formRef = ref<HTMLElement | null>(null)
// 抽屉里点开的那张草稿（高亮用）
const selected = ref('')

// 发货出库、到货入库：选订单、填本次数量和凭证号
const { orders, orderSearch, orderLoading, orderError, hasMore, loadOrders } = useOpenOrders(scene)
const order = shallowRef<OpenOrder | null>(null)
const orderRows = ref<OrderLine[]>([])
const voucher = ref('')
const review = shallowRef<Record<string, any> | null>(null)

const localTotal = computed(() => lines.value.reduce((sum, line) => sum + (Number(line.qty) || 0) * (Number(line.rate) || 0), 0))
// 有货品的行和 AI 给了原文还待人选的行都算进行数、总数量（合计金额本来就按每行数量×单价）。
const filledLines = computed(() => lines.value.filter(line => line.item_code || line.raw))
// 总数量只在各行单位相同时合计（不同单位不能相加）。
const totalQty = computed(() => {
  const units = new Set(filledLines.value.map(line => line.uom || ''))
  if (!filledLines.value.length || units.size !== 1) return null
  return { qty: filledLines.value.reduce((sum, line) => sum + (Number(line.qty) || 0), 0), uom: [...units][0] || '' }
})
const aiCounts = computed(() => {
  if (countsDismissed.value) return { green: 0, yellow: 0, red: 0 }
  const marks = [partyAi.value, ...(expenseMode.value ? [] : lines.value.map(line => line.ai || ''))]
  return { green: marks.filter(mark => mark === 'green').length, yellow: marks.filter(mark => mark === 'yellow').length,
    red: marks.filter(mark => mark === 'red').length }
})
const shownTotal = computed(() => total.value ?? localTotal.value)
const dirty = computed(() => Boolean(form.party || lines.value.some(line => line.item_code) || orderRows.value.some(row => row.qty)))

function newRequestId() {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : boot.value?.request_id || ''
}

function dropPhotos() {
  for (const photo of photos.value) if (photo.url) URL.revokeObjectURL(photo.url)
  photos.value = []
}
function resetForm() {
  // 新建单据交期（到货日期）默认今天，不再出一个空白的“年 / 月 / 日”。
  Object.assign(form, { name: '', modified: '', owner: '', requestId: newRequestId(), party: '', partyName: '', priceList: '',
    currency: '', date: siteToday(), poNo: '', warehouse: '' })
  lines.value = [newLine()]
  partyAi.value = ''
  partyTouched.value = false
  partyRaw.value = ''
  partyCandidates.value = []
  countsDismissed.value = false
  dropPhotos()
  pasteText.value = ''
  Object.assign(expense, { amount: '', reason: '', date: siteToday(), payee: '', touched: {} })
  total.value = null
  savedDoc.value = ''
  preview.value = null
  review.value = null
  order.value = null
  orderRows.value = []
  voucher.value = ''
  message.value = ''
  problem.value = ''
  more.value = false
  selected.value = ''
  assignTo.value = boot.value?.supervisors.length === 1 ? boot.value.supervisors[0]!.user : ''
  void loadChips()
  if (scene.value && !isOrderScene(scene.value)) void loadOrders()
}

watch(sceneKey, () => { listTab.value = 'mine'; scanOpen.value = false; resetForm() })

// —— 往来方、货品（搜索在 UiLinkPicker 里，走同一个官方 search_link） ——
function pickParty(option: { value: string; label: string }) {
  form.partyName = option.label
  void choseParty()
}
async function choseParty() {
  if (!scene.value || !boot.value || !form.party) return
  try {
    const defaults = await partyDefaults(scene.value, form.party, boot.value.company)
    Object.assign(form, { priceList: defaults.price_list, currency: defaults.currency, partyName: defaults.party_name })
    for (const line of lines.value) if (line.item_code && !line.rate) await fillItem(line)
  } catch (error) {
    problem.value = entryError(error).message
  }
  void loadChips()
}
async function fillItem(line: EntryLine) {
  if (!scene.value || !line.item_code) return
  line.raw = undefined
  line.candidates = undefined
  try {
    await itemDefaults(scene.value, line, form.party, form.priceList, form.currency)
  } catch (error) {
    problem.value = entryError(error).message
  }
}
async function choseItem(line: EntryLine, option: { value: string; label: string }) {
  touchLine(line)
  line.item_name = option.label
  line.rate = 0
  await fillItem(line)
}
function addLine() {
  lines.value.push(newLine())
  void nextTick(() => formRef.value?.querySelector<HTMLElement>('[data-entry-row]:last-of-type [data-entry-field]')?.focus())
}
async function toggleScan() {
  scanOpen.value = !scanOpen.value
  if (scanOpen.value) { await nextTick(); scanInput.value?.focus() }
}
async function loadChips() {
  if (!scene.value || !isOrderScene(scene.value)) { chips.value = []; return }
  chips.value = await frequentItems(scene.value, form.party).catch(() => [])
}
async function addChip(option: LinkOption) {
  const blank = lines.value.find(line => !line.item_code)
  const line = blank || newLine()
  Object.assign(line, { item_code: option.value, item_name: String(option.description || option.value), qty: 1, rate: 0 })
  if (!blank) lines.value.push(line)
  await fillItem(line)
}
function removeLine(line: EntryLine) {
  lines.value = lines.value.filter(item => item !== line)
  if (!lines.value.length) lines.value = [newLine()]
}

// 扫码：同品同批同仓再扫数量 +1 并高亮
async function scan() {
  const value = scanText.value.trim()
  scanText.value = ''
  if (!value) return
  let hit
  try { hit = await scanBarcode(value) }
  catch {
    if (!scanText.value) scanText.value = value
    problem.value = `条码 ${value} 查询失败，请重试`
    return
  }
  if (!hit) { problem.value = `没认出条码 ${value}`; return }
  problem.value = ''
  const { line, added } = accumulateScan(lines.value, hit)
  if (added) await fillItem(line)
}

// 粘贴多行：表格复制进来逐行对齐
async function paste(event: ClipboardEvent) {
  const text = event.clipboardData?.getData('text/plain') || ''
  if (!text.includes('\t') && !text.trim().includes('\n')) return
  event.preventDefault()
  const pasted = await pasteRows(text)
  lines.value = [...lines.value.filter(line => line.item_code), ...pasted]
  for (const line of pasted) if (line.item_code) await fillItem(line)
}

// 合计：存过草稿用 ERPNext 算好的整单合计；一改明细就按数量×单价。
// 不再在页面上调 ERPNext 的合计方法：它不对页面开放（未登记为可调用），谁调都被拒 403。
watch([lines, () => form.party, () => form.currency], () => { total.value = null }, { deep: true })

function orderDoc(): Record<string, unknown> {
  const doctype = scene.value!.doctype
  const day = dateField(doctype)
  const doc: Record<string, unknown> = {
    [scene.value!.party]: form.party,
    [day]: form.date || undefined,
    ...(form.currency ? { currency: form.currency } : {}),
    ...(form.priceList ? { [doctype === 'Sales Order' ? 'selling_price_list' : 'buying_price_list']: form.priceList } : {}),
    ...(form.warehouse ? { set_warehouse: form.warehouse } : {}),
    // 客户订单号总带上：清空了就传空，后端据此清掉旧值（第一期遗留）。
    ...(doctype === 'Sales Order' ? { po_no: form.poNo } : {}),
    items: lines.value.filter(line => line.item_code).map(line => ({
      item_code: line.item_code, qty: Number(line.qty) || 0, rate: Number(line.rate) || 0,
      ...(line.uom ? { uom: line.uom } : {}),
      ...(line.warehouse || form.warehouse ? { warehouse: line.warehouse || form.warehouse } : {}),
      ...(form.date ? { [day]: form.date } : {}),
    })),
  }
  return doc
}

// —— 点“存草稿 / 预览入账 / 交主管”前逐栏核一遍：错的栏就地标红写原因，滚到第一个错处聚焦（所有者 12-14） ——
// 只核人一眼能改的：往来方、每行货品和数量、发货收货的本次数量和凭证号；单价、仓库等仍由预览入账时后端核。
const guard = useFormGuard(() => {
  if (!scene.value || expenseMode.value) return expenseMode.value ? {
    expenseAmount: !(Number(expense.amount) > 0) ? '填报销金额。' : '',
    expenseReason: !expense.reason.trim() ? '写一句报销事由。' : '',
    expenseApprover: !assignTo.value ? '选审批人。' : '',
  } : {}
  const errors: Record<string, string> = {}
  if (isOrderScene(scene.value)) {
    if (!form.party) errors.party = `请选${partyLabel(scene.value)}。`
    for (const line of lines.value) {
      const qty = Number(line.qty)
      // 没选货品的空行（新加一行默认数量 1）照旧不存不报；只有预填留下原文、还等人选货品的行要标出来。
      if (!line.item_code && line.raw) errors[`item:${line.key}`] = `从下拉里选定货品（原文：${line.raw}）。`
      if (line.item_code && !(qty > 0)) errors[`qty:${line.key}`] = '数量要大于 0。'
    }
    if (!lines.value.some(line => line.item_code) && lines.value[0] && !errors[`item:${lines.value[0].key}`]) errors[`item:${lines.value[0].key}`] = '至少录一行货品。'
    return errors
  }
  if (!order.value) return { order: `先点选一张${scene.value.key === 'delivery' ? '没发完' : '没收完'}的订单。` }
  for (const row of orderRows.value) {
    if (Number(row.qty) > row.left + 1e-9) errors[`qty:${row.line}`] = `超过还剩的 ${fmtNumber(row.left, 2)}。`
  }
  if (!orderRows.value.some(row => Number(row.qty) > 0) && orderRows.value[0]) errors[`qty:${orderRows.value[0].line}`] = '至少填一行本次数量。'
  if (!voucher.value.trim()) errors.voucher = scene.value.key === 'delivery' ? '填送货单号或运单号。' : '填供应商送货单号。'
  return errors
})
// 换场景、新录一张时收起红字，等下次点了再核。
watch([sceneKey, () => form.requestId], () => guard.reset())

// —— 订单：存草稿、交主管、预览入账 ——
async function saveOrder(): Promise<boolean> {
  if (!scene.value) return false
  const saved = await saveEntryOrderDraft({
    doctype: scene.value.doctype, doc: orderDoc(),
    ...(form.name ? { name: form.name, expected_modified: form.modified } : { request_id: form.requestId }),
  })
  Object.assign(form, { name: saved.name, modified: saved.modified, owner: saved.owner || form.owner })
  if (typeof saved.grand_total === 'number') total.value = saved.grand_total
  savedDoc.value = JSON.stringify(orderDoc())
  await sendPhotos(scene.value.doctype, form.name)
  return true
}

// —— 发货、收货：预演后存草稿 ——
function movement(): EntryMovement | null {
  if (!scene.value || !order.value) return null
  const picked = orderRows.value.filter(row => Number(row.qty) > 0)
  if (!picked.length) return null
  return {
    record_type: scene.value.key as EntryMovement['record_type'], original: order.value.name, voucher: voucher.value.trim(),
    lines: picked.map(row => ({ line: row.line, qty: String(row.qty), ...(row.warehouse ? { warehouse: row.warehouse } : {}),
      ...(row.batch_no ? { batch_no: row.batch_no } : {}) })),
  }
}
async function saveMovement(): Promise<boolean> {
  const request = movement()
  if (!request) { problem.value = '先选订单、填本次数量'; return false }
  if (!request.voucher) { problem.value = '填凭证号（送货单号或运单号）'; return false }
  const checked = await previewEntryFulfillment(request)
  if (checked.status === 'recorded') { message.value = `这个凭证号已办过：${checked.document}`; return false }
  const saved = await saveEntryFulfillmentDraft(request, checked.preview_hash)
  if (saved.status === 'recorded') { message.value = `这个凭证号已办过：${saved.name}`; return false }
  Object.assign(form, { name: saved.name, modified: saved.modified, owner: saved.owner || '' })
  await sendPhotos(scene.value!.doctype, form.name)
  return true
}

// —— 原件：存草稿后经官方上传挂到这张单上（私有附件），主管审草稿时看得到 ——
async function sendPhotos(doctype: string, name: string) {
  for (const photo of photos.value.filter(item => !item.sent)) {
    try {
      await attachOriginal(doctype, name, photo.blob, photo.name)
      photo.sent = true
    } catch (error) {
      problem.value = entryError(error).message
    }
  }
}
async function onFiles(files: File[]) {
  for (const file of files) {
    const blob = await downscaleImage(file)
    photos.value.push({ blob, name: file.name || 'photo.jpg', sent: false, ...(blob.type.startsWith('image/') ? { url: URL.createObjectURL(blob) } : {}) })
    await prefill.fromFile(blob, file.name || 'photo.jpg')
  }
}
function removePhoto(index: number) {
  const [gone] = photos.value.splice(index, 1)
  if (gone?.url) URL.revokeObjectURL(gone.url)
}

// —— 快速预填：只填人没改过的格子 ——
function applyPrefill(result: PrefillResult) {
  countsDismissed.value = false
  if (expenseMode.value) {
    const fill = (field: 'amount' | 'reason' | 'date' | 'payee', value: unknown) => {
      if (!expense.touched[field] && value != null && value !== '') expense[field] = String(value)
    }
    fill('amount', result.amount)
    fill('reason', result.remark)
    fill('date', result.date)
    fill('payee', result.party?.text)
    return
  }
  if (!scene.value || !isOrderScene(scene.value)) return
  const party = result.party
  if (party && party.text && !partyTouched.value) {
    partyRaw.value = party.text
    partyAi.value = party.state === 'green' ? 'green' : party.state === 'yellow' ? 'yellow' : 'red'
    partyCandidates.value = party.candidates.map(option => ({ value: option.value, description: option.label }))
    if (party.state === 'green' && party.value !== form.party) {
      form.party = party.value
      form.partyName = party.label || party.value
      void choseParty()
    } else if (party.state !== 'green') {
      form.party = ''
    }
  }
  if (result.lines?.length) lines.value = mergePrefillLines(lines.value, result.lines)
}
const prefill = useEntryPrefill({
  boot: () => boot.value,
  scene: () => (expenseMode.value ? 'expense' : scene.value && isOrderScene(scene.value) && !review.value && !preview.value
    ? scene.value.key as 'sales_order' | 'purchase_order' : null),
  apply: applyPrefill,
  onVoiceText: (text) => {
    if (expenseMode.value) { if (!expense.touched.reason) expense.reason = text }
    else pasteText.value = text
  },
})
function touchParty() {
  partyTouched.value = true
  partyAi.value = ''
}
function touchLine(line: EntryLine) {
  line.touched = true
  line.ai = undefined
}

// —— 报销：只交给审批人的待办，不记账；原件挂在这条待办上 ——
const submitExpense = () => run(async () => {
  if (!guard.check(formRef.value)) return
  const done = await submitEntryExpense({ request_id: form.requestId, amount: expense.amount.trim(), reason: expense.reason.trim(),
    approver: assignTo.value, ...(expense.date ? { posting_date: expense.date } : {}), ...(expense.payee.trim() ? { payee: expense.payee.trim() } : {}) })
  await sendPhotos('ToDo', done.todo)
  const who = boot.value?.supervisors.find(item => item.user === done.approver)?.name || done.approver
  const unsent = photos.value.some(item => !item.sent)
  resetForm()
  message.value = done.status === 'already_submitted' ? `这张报销已交过，在${who}的待办里` : `报销已交给${who}审批`
  if (unsent) problem.value = '有原件没传上，请在待办里补'
})

async function run(action: () => Promise<void>) {
  if (busy.value) return
  busy.value = true
  problem.value = ''
  message.value = ''
  try {
    await action()
  } catch (error) {
    const { message: text, current } = entryError(error)
    problem.value = text
    if (current && preview.value) preview.value = { ...current, preview_hash: undefined }
  } finally {
    busy.value = false
  }
}

const saveDraft = () => run(async () => {
  if (expenseMode.value || !guard.check(formRef.value)) return
  const ok = scene.value && isOrderScene(scene.value) ? await saveOrder() : await saveMovement()
  if (ok) { message.value = `已存草稿 ${form.name}`; reloadList() }
})
const saveAndAssign = () => run(async () => {
  if (!guard.check(formRef.value)) return
  if (!assignTo.value) { problem.value = '选交给谁'; return }
  const ok = scene.value && isOrderScene(scene.value) ? await saveOrder() : await saveMovement()
  if (!ok) return
  await assignEntryDraft({ doctype: scene.value!.doctype, name: form.name, assign_to: assignTo.value })
  const who = boot.value?.supervisors.find(item => item.user === assignTo.value)?.name || assignTo.value
  message.value = `已存草稿 ${form.name}，交给${who}`
  reloadList()
  resetForm()
})
const previewPost = () => run(async () => {
  if (!scene.value || !guard.check(formRef.value)) return
  if (isOrderScene(scene.value)) {
    if ((!form.name || savedDoc.value !== JSON.stringify(orderDoc())) && !(await saveOrder())) return
    preview.value = await previewEntryOrder({ doctype: scene.value.doctype, name: form.name })
  } else {
    if (!form.name && !(await saveMovement())) return
    review.value = await reviewEntryFulfillment({ record_type: scene.value.key, name: form.name })
  }
})
const confirmPost = () => run(async () => {
  if (!scene.value) return
  let result: Record<string, any>
  if (isOrderScene(scene.value)) {
    if (!preview.value?.preview_hash) { problem.value = '请重新预览'; return }
    result = await applyEntryOrder({ doctype: scene.value.doctype, name: form.name, expected_preview_hash: preview.value.preview_hash,
      acknowledge_warnings: Boolean(preview.value.warnings?.length) })
  } else {
    if (!review.value?.preview_hash) { problem.value = '请重新预览'; return }
    result = await applyEntryFulfillment({ record_type: scene.value.key, name: form.name, expected_preview_hash: review.value.preview_hash })
  }
  const done = result.status === 'recorded'
  reloadList()
  resetForm()
  message.value = done ? `已入账 ${result.name}` : `${result.name}：${result.message || '结果待核，请打开单据核对'}`
})
const assignOnly = () => run(async () => {
  if (!scene.value || !form.name || !assignTo.value) { problem.value = '选交给谁'; return }
  await assignEntryDraft({ doctype: scene.value.doctype, name: form.name, assign_to: assignTo.value })
  message.value = `已交给${boot.value?.supervisors.find(item => item.user === assignTo.value)?.name || assignTo.value}`
})
const discard = () => run(async () => {
  if (!scene.value || !form.name || !window.confirm(`丢弃草稿 ${form.name}？`)) return
  await discardEntryDraft({ doctype: scene.value.doctype, name: form.name })
  message.value = `已丢弃 ${form.name}`
  reloadList()
  resetForm()
})
const copyLast = () => run(async () => {
  if (!scene.value || !boot.value) return
  const last = await copyLastOrder(scene.value, boot.value.user)
  if (!last) { problem.value = '还没有上一张'; return }
  resetForm()
  Object.assign(form, { party: last.party, partyName: last.party_name })
  lines.value = last.lines.length ? last.lines : [newLine()]
  await choseParty()
})

// —— 打开左栏一张草稿 ——
async function openRow(row: DraftRow) {
  if (!scene.value) return
  if (dirty.value && !form.name && !window.confirm('丢开正在录的内容？')) return
  drawer.value = false
  resetForm()
  selected.value = row.name
  await run(async () => {
    if (isOrderScene(scene.value)) {
      const doc = await call<Record<string, any>>('frappe.client.get', { doctype: scene.value!.doctype, name: row.name })
      const day = dateField(scene.value!.doctype)
      Object.assign(form, {
        name: doc.name, modified: doc.modified, owner: doc.owner, party: doc[scene.value!.party] || '',
        partyName: doc[`${scene.value!.party}_name`] || '', currency: doc.currency || '', date: doc[day] || '',
        priceList: doc.selling_price_list || doc.buying_price_list || '', poNo: doc.po_no || '', warehouse: doc.set_warehouse || '',
      })
      lines.value = (doc.items || []).map((item: Record<string, any>) => newLine({
        item_code: item.item_code, item_name: item.item_name, qty: Number(item.qty) || 0, rate: Number(item.rate) || 0,
        uom: item.uom || '', warehouse: item.warehouse || '',
      }))
      total.value = typeof doc.grand_total === 'number' ? doc.grand_total : null
      savedDoc.value = JSON.stringify(orderDoc())
    } else {
      Object.assign(form, { name: row.name, modified: row.modified, owner: row.owner })
      review.value = await reviewEntryFulfillment({ record_type: scene.value!.key, name: row.name })
    }
  })
}

// —— 选未发完订单 ——

// 一键按每行还剩的数量填满本次数量（整单一次发完、收完）。
function fillAll() {
  for (const row of orderRows.value) row.qty = row.left
}
async function pickOrder(value: OpenOrder) {
  if (!scene.value) return
  order.value = value
  await run(async () => { orderRows.value = await orderLines(scene.value!, value.name) })
}

// —— 快捷键：回车跳格（末行回车加一行）、Alt+S / ⌘S 存草稿、⌘回车 预览入账；输入法拼字时不响应 ——
function fields(): HTMLElement[] {
  return Array.from(formRef.value?.querySelectorAll<HTMLElement>('[data-entry-field]') || [])
    .filter(el => !(el as HTMLInputElement).disabled && el.offsetParent !== null)
}
async function onFieldEnter(event: KeyboardEvent) {
  if (composing(event) || event.metaKey || event.ctrlKey || event.altKey || event.shiftKey) return
  const target = event.target as HTMLElement
  // 搜索下拉开着时回车是选这一项，不跳格。
  if (event.defaultPrevented || target.getAttribute('aria-expanded') === 'true') return
  if (target.dataset.entryField === undefined) return
  event.preventDefault()
  const all = fields()
  const index = all.indexOf(target)
  if (index >= 0 && index < all.length - 1) { all[index + 1]?.focus(); return }
  if (scene.value && isOrderScene(scene.value)) {
    lines.value.push(newLine())
    await nextTick()
    formRef.value?.querySelector<HTMLElement>('[data-entry-row]:last-of-type [data-entry-field]')?.focus()
  }
}
function onKeydown(event: KeyboardEvent) {
  if (composing(event) || !scene.value) return
  const key = event.key.toLowerCase()
  const inForm = formRef.value?.contains(document.activeElement)
  if ((event.altKey && !event.metaKey && !event.ctrlKey && (key === 's' || event.code === 'KeyS'))
    || ((event.metaKey || event.ctrlKey) && key === 's' && inForm)) {
    event.preventDefault()
    void saveDraft()
  } else if ((event.metaKey || event.ctrlKey) && key === 'enter' && inForm) {
    event.preventDefault()
    if (preview.value?.preview_hash || review.value?.preview_hash) void confirmPost()
    else if (supervisor.value) void previewPost()
    else void saveDraft()
  }
}
onMounted(() => { window.addEventListener('keydown', onKeydown); void loadBoot() })
onBeforeUnmount(() => { window.removeEventListener('keydown', onKeydown); dropPhotos() })

const previewBlocked = computed(() => Boolean(preview.value?.blockers?.length || review.value?.problems?.length))
const previewReady = computed(() => Boolean((preview.value?.preview_hash || review.value?.preview_hash) && !previewBlocked.value))
const money = (value: unknown) => formatDecimalMoney(Number(value) || 0)
const currencyMark = (currency?: string) => (!currency || currency === 'CNY' ? '¥' : `${currency} `)
const sheetTitle = computed(() => {
  if (expenseMode.value) return '新建报销'
  if (form.name) return form.name
  return ({ sales_order: '新建客户订单', purchase_order: '新建采购订单', delivery: '新建发货单', purchase_receipt: '新建收货单' } as Record<string, string>)[scene.value?.key || ''] || scene.value?.label || ''
})
const prefillPlaceholder = computed(() => (expenseMode.value
  ? '贴一段文字或直接输入，如：外出送样打车往返 86 元'
  : scene.value?.key === 'purchase_order'
    ? '贴微信聊天或直接输入，如：向华南供应商订包装纸箱 500 个 每个 2 元 下周五到货；截图、数电票、表格可直接拖进来或 Ctrl+V'
    : '贴微信聊天或直接输入，如：华东客户 标准件 100 件 每件 30 元 下周三交货；截图、数电票、表格可直接拖进来或 Ctrl+V'))
const rowTitle = (row: DraftRow) => String(row.customer_name || row.supplier_name || row.customer || row.supplier || row.name)
const rowTime = (row: DraftRow) => String(row.transaction_date || row.posting_date || row.modified || '').slice(5, 10)
async function signOut() {
  await logout()
  await router.push('/login')
}
</script>

<template>
  <section class="entry-page">
    <div class="entry-page__inner">
      <UiPageHeader title="录入" :reading="listLoading" :read-at="readAt" :refresh="Boolean(mineList)" @refresh="reloadList">
        <template #actions>
          <UiButton v-if="entryOnly" variant="link" @click="signOut">退出</UiButton>
        </template>
      </UiPageHeader>
      <p v-if="bootError" class="entry-banner entry-banner--error" role="alert">{{ bootError }} <UiButton variant="link" @click="loadBoot">再读一次</UiButton></p>
      <UiEmpty v-else-if="boot && !sceneTabs.length" text="这个账号还没开录单权限" />
      <template v-else-if="boot && (scene || expenseMode)">
        <!-- 顶上一行：场景切换 + 草稿与待入账 -->
        <div class="entry-toolbar">
          <UiTabs v-model="sceneKey" :tabs="sceneTabs" />
          <span class="entry-toolbar__spacer" />
          <UiButton v-if="scene" class="entry-toolbar__drafts" :class="{ 'entry-toolbar__drafts--on': drawer }" @click="drawer = true">
            <Inbox :size="15" aria-hidden="true" />{{ supervisor ? '草稿与待入账' : '我的草稿' }}
            <span v-if="draftCount" class="entry-count">{{ draftCount }}</span>
          </UiButton>
        </div>

        <!-- 单据画布 -->
        <article ref="formRef" class="entry-sheet" @keydown.enter="onFieldEnter">
          <header class="entry-sheet__head">
            <h2>{{ sheetTitle }}</h2>
            <UiTag v-if="form.name && !expenseMode" meaning="notice">草稿</UiTag>
            <UiTag v-if="preview || review" meaning="plan">核对中</UiTag>
            <span class="entry-sheet__spacer" />
            <template v-if="scene && !expenseMode && !preview && !review">
              <UiButton v-if="!form.name && isOrderScene(scene)" variant="link" :disabled="busy" @click="copyLast">
                <Copy :size="14" aria-hidden="true" />复制上一张
              </UiButton>
              <UiIconButton v-if="isOrderScene(scene)" class="entry-sheet__icon" :class="{ 'entry-sheet__icon--on': scanOpen }" :pressed="scanOpen"
                label="扫码录货" @click="toggleScan"><ScanBarcode :size="16" /></UiIconButton>
            </template>
            <template v-if="form.name && !expenseMode">
              <UiButton variant="link" :disabled="busy" @click="resetForm"><FilePlus2 :size="14" aria-hidden="true" />新录一张</UiButton>
              <UiIconButton class="entry-sheet__icon entry-sheet__icon--danger" label="丢弃草稿" :disabled="busy" @click="discard"><Trash2 :size="16" /></UiIconButton>
            </template>
          </header>

          <div class="entry-sheet__body">
            <!-- 报销：只交给审批人的待办，不记账 -->
            <template v-if="expenseMode">
              <EntryPrefillCard v-model:text="pasteText" :prefill="prefill" :photos="photos" :placeholder="prefillPlaceholder"
                attach-when="交报销时" @files="onFiles" @remove="removePhoto" />
              <div class="entry-fields entry-fields--two">
                <label class="entry-field">
                  <span class="entry-field__label">报销金额</span>
                  <span class="entry-money" :class="{ 'entry-ai--green': expense.amount && !expense.touched.amount }">
                    <i>¥</i><input v-model="expense.amount" data-entry-field inputmode="decimal" placeholder="0.00" v-bind="guard.bind('expenseAmount')" @input="expense.touched.amount = true" />
                  </span>
                  <FieldError :guard="guard" name="expenseAmount" />
                </label>
                <div class="entry-field">
                  <span class="entry-field__label">发生日期</span>
                  <UiDateField :size="36" v-model="expense.date" data-entry-field aria-label="发生日期" @input="expense.touched.date = true" />
                </div>
                <label class="entry-field">
                  <span class="entry-field__label">收款方</span>
                  <input v-model="expense.payee" class="entry-input" data-entry-field placeholder="谁收的钱，如：滴滴出行" @input="expense.touched.payee = true" />
                </label>
                <label class="entry-field">
                  <span class="entry-field__label">审批人</span>
                  <select v-model="assignTo" class="entry-input" aria-label="审批人" v-bind="guard.bind('expenseApprover')">
                    <option value="" disabled>选审批人</option>
                    <option v-for="item in boot.supervisors" :key="item.user" :value="item.user">{{ item.name }}</option>
                  </select>
                  <FieldError :guard="guard" name="expenseApprover" />
                </label>
                <label class="entry-field entry-field--wide">
                  <span class="entry-field__label">报销事由</span>
                  <input v-model="expense.reason" class="entry-input" :class="{ 'entry-ai--green': expense.reason && !expense.touched.reason }"
                    data-entry-field maxlength="140" placeholder="为什么花的钱，如：送货打车" v-bind="guard.bind('expenseReason')" @input="expense.touched.reason = true" />
                  <FieldError :guard="guard" name="expenseReason" />
                </label>
              </div>
            </template>

            <!-- 订单：往来方、交期、货品明细，其余收进“更多信息” -->
            <template v-else-if="scene && isOrderScene(scene) && !preview">
              <EntryPrefillCard v-model:text="pasteText" :prefill="prefill" :photos="photos" :placeholder="prefillPlaceholder"
                attach-when="存草稿后" :counts="aiCounts" @files="onFiles" @remove="removePhoto" @dismiss-counts="countsDismissed = true" />

              <div class="entry-fields entry-fields--two">
                <div class="entry-field" v-bind="guard.bind('party')">
                  <span class="entry-field__label">{{ partyLabel(scene) }}</span>
                  <UiLinkPicker v-model="form.party" data-entry-field :doctype="scene.party === 'supplier' ? 'Supplier' : 'Customer'"
                    :label="form.partyName" :candidates="partyAi === 'yellow' ? partyCandidates : undefined" :tone="partyAi"
                    :placeholder="partyRaw ? `原文：${partyRaw}` : `搜${partyLabel(scene)}名称`" :aria-label="partyLabel(scene)"
                    @typed="touchParty" @picked="touchParty(); pickParty($event)" />
                  <FieldError :guard="guard" name="party" />
                </div>
                <div class="entry-field">
                  <span class="entry-field__label">{{ dateLabel(scene.doctype) }}</span>
                  <UiDateField :size="36" v-model="form.date" data-entry-field :aria-label="dateLabel(scene.doctype)" />
                </div>
              </div>

              <label v-if="scanOpen" class="entry-scan">
                <ScanBarcode :size="16" aria-hidden="true" />
                <input ref="scanInput" v-model="scanText" data-entry-scan inputmode="text" autocomplete="off" placeholder="扫条码，同一货品再扫数量加 1"
                  @keydown.enter.prevent.stop="scan" />
              </label>

              <button type="button" class="entry-more" :aria-expanded="more" @click="more = !more">
                <ChevronRight :size="15" aria-hidden="true" class="entry-more__arrow" />
                {{ more ? '收起更多信息' : `更多信息（仓库${scene.doctype === 'Sales Order' ? '、客户订单号' : ''}、价目表、币种）` }}
              </button>
              <div v-if="more" class="entry-fields entry-fields--four">
                <div class="entry-field">
                  <span class="entry-field__label">仓库</span>
                  <UiLinkPicker v-model="form.warehouse" doctype="Warehouse" :company="boot?.company" placeholder="默认按货品" aria-label="仓库" />
                </div>
                <label v-if="scene.doctype === 'Sales Order'" class="entry-field">
                  <span class="entry-field__label">客户订单号</span><input v-model="form.poNo" class="entry-input" />
                </label>
                <label class="entry-field">
                  <span class="entry-field__label">价目表</span><input v-model="form.priceList" class="entry-input" readonly placeholder="选了客户自动带" />
                </label>
                <label class="entry-field">
                  <span class="entry-field__label">币种</span><input v-model="form.currency" class="entry-input" readonly placeholder="选了客户自动带" />
                </label>
              </div>

              <div v-if="chips.length" class="entry-chips">
                <span class="entry-chips__label">常用货品</span>
                <button v-for="chip in chips" :key="chip.value" type="button" class="entry-chip" @click="addChip(chip)">
                  <Plus :size="12" aria-hidden="true" />{{ String(chip.description || chip.value).split(/,\s*/)[0] }}
                </button>
              </div>

              <div class="entry-table-wrap">
                <table class="entry-lines" @paste="paste">
                  <colgroup>
                    <col class="entry-col-no" /><col /><col class="entry-col-qty" /><col class="entry-col-uom" /><col class="entry-col-rate" /><col class="entry-col-amount" /><col class="entry-col-del" />
                  </colgroup>
                  <thead>
                    <tr><th class="entry-no">#</th><th>货品</th><th class="num">数量</th><th class="mid">单位</th><th class="num">单价</th><th class="num">金额</th><th /></tr>
                  </thead>
                  <tbody>
                    <tr v-for="(line, index) in lines" :key="line.key" data-entry-row
                      :class="{ 'entry-line--flash': line.flash, [`entry-line--${line.ai}`]: line.ai }"
                      @animationend="line.flash = undefined" @input="touchLine(line)">
                      <td class="entry-no">{{ index + 1 }}</td>
                      <td v-bind="guard.bind(`item:${line.key}`)">
                        <UiLinkPicker v-model="line.item_code" data-entry-field doctype="Item" :label="line.item_name" :candidates="line.candidates"
                          :tone="line.ai" :placeholder="line.raw ? `原文：${line.raw}` : '搜货品名称或规格'" :aria-label="`第 ${index + 1} 行货品`"
                          @picked="choseItem(line, $event)" />
                        <small v-if="line.item_code && (line.sellable_qty != null || form.priceList)" class="entry-line__meta">
                          <template v-if="line.sellable_qty != null">可卖 {{ fmtNumber(line.sellable_qty, 2) }} {{ line.uom }}</template>
                          <template v-if="line.sellable_qty != null && form.priceList && line.rate"> · </template>
                          <template v-if="form.priceList && line.rate">{{ form.priceList }}</template>
                        </small>
                        <FieldError :guard="guard" :name="`item:${line.key}`" />
                      </td>
                      <td class="num"><input v-model.number="line.qty" v-clamp="{ min: 0, decimals: 6 }" class="entry-input entry-input--num" data-entry-field type="number" min="0" step="any" inputmode="decimal" :aria-label="`第 ${index + 1} 行数量`"
                        v-bind="guard.bind(`qty:${line.key}`)" /><FieldError :guard="guard" :name="`qty:${line.key}`" /></td>
                      <td class="mid" :class="{ 'entry-dim': !line.uom }">{{ line.uom || '—' }}</td>
                      <td class="num"><input v-model.number="line.rate" v-clamp="{ min: 0, decimals: 6 }" class="entry-input entry-input--num" data-entry-field type="number" min="0" step="any" inputmode="decimal" :aria-label="`第 ${index + 1} 行单价`" /></td>
                      <td class="num entry-amount">{{ money((Number(line.qty) || 0) * (Number(line.rate) || 0)) }}</td>
                      <td class="mid">
                        <UiIconButton class="entry-del" :label="lines.length > 1 ? '删掉这行' : '清空这行'" @click="removeLine(line)"><Trash2 :size="15" /></UiIconButton>
                      </td>
                    </tr>
                  </tbody>
                </table>
              </div>
              <div class="entry-under">
                <Tooltip text="也可以从 Excel 复制多行（货品、数量、单价），点进表格直接粘贴" :hover-delay="300">
                  <button type="button" class="entry-add" @click="addLine"><Plus :size="15" aria-hidden="true" />添加一行</button>
                </Tooltip>
                <dl class="entry-sum">
                  <div class="entry-sum__line"><dt>共</dt><dd>{{ filledLines.length }} 行</dd>
                    <template v-if="totalQty"><dt>· 总数量</dt><dd>{{ fmtNumber(totalQty.qty, 2) }} {{ totalQty.uom }}</dd></template></div>
                  <div class="entry-sum__total"><dt>合计金额</dt><dd>{{ currencyMark(form.currency) }}{{ money(shownTotal) }}</dd></div>
                </dl>
              </div>
            </template>

            <!-- 预览入账（订单）：结构化核对卡 -->
            <template v-else-if="scene && isOrderScene(scene) && preview">
              <section class="entry-check" aria-label="入账前核对">
                <header class="entry-check__head">
                  <div>
                    <span class="entry-check__eyebrow">入账前核对</span>
                    <strong>{{ preview.party_name || preview.party }}</strong>
                  </div>
                  <UiTag :meaning="previewBlocked ? 'error' : preview.warnings?.length ? 'notice' : 'done'">
                    {{ previewBlocked ? `${preview.blockers.length} 处要改` : preview.warnings?.length ? `${preview.warnings.length} 处留意` : '可以入账' }}
                  </UiTag>
                </header>
                <ul v-if="preview.blockers?.length || preview.warnings?.length" class="entry-check__issues">
                  <li v-for="text in preview.blockers || []" :key="`b-${text}`" class="entry-issue entry-issue--danger"><OctagonX :size="15" aria-hidden="true" />{{ text }}</li>
                  <li v-for="text in preview.warnings || []" :key="`w-${text}`" class="entry-issue entry-issue--warn"><AlertTriangle :size="15" aria-hidden="true" />{{ text }}</li>
                </ul>
                <table class="entry-lines entry-lines--read">
                  <thead><tr><th>货品</th><th class="num">数量</th><th class="mid">单位</th><th class="num">单价</th><th class="num">金额</th></tr></thead>
                  <tbody>
                    <tr v-for="(row, index) in preview.lines || []" :key="index">
                      <td>{{ row.item_name || row.item_code }}<small v-if="row.warehouse" class="entry-line__meta">{{ row.warehouse }}</small></td>
                      <td class="num">{{ fmtNumber(row.qty, 2) }}</td><td class="mid">{{ row.uom || '—' }}</td>
                      <td class="num">{{ money(row.rate) }}</td><td class="num">{{ money(row.amount) }}</td>
                    </tr>
                  </tbody>
                </table>
                <div class="entry-under entry-under--end">
                  <dl class="entry-sum">
                    <div class="entry-sum__line"><dt>共</dt><dd>{{ (preview.lines || []).length }} 行</dd></div>
                    <div class="entry-sum__total"><dt>合计金额</dt><dd>{{ currencyMark(preview.currency) }}{{ money(preview.grand_total) }}</dd></div>
                  </dl>
                </div>
              </section>
            </template>

            <!-- 发货出库、到货入库：选未发完订单 → 本次数量、凭证号 -->
            <template v-else-if="scene && !review">
              <div v-if="!order" class="entry-orders">
                <FieldError :guard="guard" name="order" />
                <label class="entry-search">
                  <Search :size="15" aria-hidden="true" />
                  <input v-model="orderSearch" data-entry-field v-bind="guard.bind('order')" :placeholder="`按${partyLabel(scene)}名称找${scene.key === 'delivery' ? '没发完' : '没收完'}的订单`" />
                </label>
                <!-- 卡上不写内部单号（SAL-ORD-…），客户、下单日和进度就认得出（设计规矩：页面不露内部单号）。 -->
                <div v-if="orders.length" class="entry-order-grid">
                  <button v-for="item in orders" :key="item.name" type="button" class="entry-order" @click="pickOrder(item)">
                    <span class="entry-order__top"><strong>{{ item.party_name }}</strong><span>{{ item.date?.slice(5) }}</span></span>
                    <span class="entry-order__bar"><i :style="{ width: `${Math.min(100, Math.max(0, item.percent))}%` }" /></span>
                    <span class="entry-order__pct">{{ scene.key === 'delivery' ? '已发' : '已收' }} {{ fmtNumber(item.percent, 0) }}%</span>
                  </button>
                </div>
                <p v-if="orderLoading" role="status">正在查询订单…</p>
                <UiButton v-else-if="orderError" variant="link" @click="loadOrders(orders.length > 0)">查询失败，点此重试</UiButton>
                <p v-else-if="!orders.length">没有未办完的订单</p>
                <UiButton v-else-if="hasMore" variant="link" @click="loadOrders(true)">已显示 {{ orders.length }} 笔，加载更多</UiButton>
              </div>
              <template v-else>
                <div class="entry-picked">
                  <div class="entry-picked__text">
                    <strong>{{ order.party_name }}</strong>
                    <span>{{ order.date?.slice(5) }} · {{ scene.key === 'delivery' ? '已发' : '已收' }} {{ fmtNumber(order.percent, 0) }}%</span>
                  </div>
                  <UiButton variant="link" @click="order = null; orderRows = []">换一张订单</UiButton>
                  <UiButton :disabled="!orderRows.length" @click="fillAll">全部按剩余数量填满</UiButton>
                </div>
                <div class="entry-table-wrap">
                  <table class="entry-lines">
                    <thead><tr><th>货品</th><th class="num">订购</th><th class="num">{{ scene.key === 'delivery' ? '已发' : '已收' }}</th><th class="num">还剩</th><th class="num">本次</th><th class="mid">单位</th><th v-if="more">批号</th></tr></thead>
                    <tbody>
                      <tr v-for="row in orderRows" :key="row.line" data-entry-row>
                        <td>{{ row.item_name }}<small v-if="row.warehouse" class="entry-line__meta">{{ row.warehouse }}</small></td>
                        <td class="num">{{ fmtNumber(row.ordered, 2) }}</td>
                        <td class="num entry-dim">{{ fmtNumber(row.done, 2) }}</td>
                        <td class="num">{{ fmtNumber(row.left, 2) }}</td>
                        <td class="num"><input v-model.number="row.qty" v-clamp="{ min: 0, max: row.left, decimals: 6 }" class="entry-input entry-input--num" data-entry-field type="number" min="0" :max="row.left" step="any" inputmode="decimal" :aria-label="`${row.item_name} 本次数量`"
                          v-bind="guard.bind(`qty:${row.line}`)" /><FieldError :guard="guard" :name="`qty:${row.line}`" /></td>
                        <td class="mid">{{ row.uom || '—' }}</td>
                        <td v-if="more"><input v-model="row.batch_no" class="entry-input" :aria-label="`${row.item_name} 批号`" /></td>
                      </tr>
                    </tbody>
                  </table>
                </div>
                <div class="entry-fields entry-fields--two">
                  <label class="entry-field">
                    <span class="entry-field__label">{{ scene.key === 'delivery' ? '送货单号或顺丰运单号' : '供应商送货单号' }}</span>
                    <input v-model="voucher" class="entry-input" data-entry-field :placeholder="scene.key === 'delivery' ? '如 SF1234567890' : '对方送货单上的单号'" v-bind="guard.bind('voucher')" />
                    <FieldError :guard="guard" name="voucher" />
                  </label>
                  <div class="entry-field entry-field--end">
                    <button type="button" class="entry-more" :aria-expanded="more" @click="more = !more">
                      <ChevronRight :size="15" aria-hidden="true" class="entry-more__arrow" />{{ more ? '不填批号' : '填批号' }}
                    </button>
                  </div>
                </div>
              </template>
            </template>

            <!-- 核对（发货、收货草稿） -->
            <section v-if="review" class="entry-check" aria-label="核对">
              <header class="entry-check__head">
                <div>
                  <span class="entry-check__eyebrow">{{ scene?.key === 'delivery' ? '发货前核对' : '收货前核对' }}</span>
                  <strong>{{ review.original }}</strong>
                </div>
                <UiTag :meaning="review.problems?.length ? 'error' : 'done'">{{ review.problems?.length ? `${review.problems.length} 处要改` : '可以入账' }}</UiTag>
              </header>
              <ul v-if="review.problems?.length" class="entry-check__issues">
                <li v-for="text in review.problems" :key="text" class="entry-issue entry-issue--danger"><OctagonX :size="15" aria-hidden="true" />{{ text }}</li>
              </ul>
              <table class="entry-lines entry-lines--read">
                <thead><tr><th>货品</th><th class="num">本次</th><th class="mid">单位</th><th>仓库</th><th class="num">办完还剩</th></tr></thead>
                <tbody>
                  <tr v-for="row in review.lines || []" :key="row.line"><td>{{ row.item_name || row.item_code }}</td><td class="num">{{ fmtNumber(row.qty, 2) }}</td>
                    <td class="mid">{{ row.uom || '—' }}</td><td>{{ row.warehouse }}</td><td class="num">{{ fmtNumber(row.remaining, 2) }}</td></tr>
                </tbody>
              </table>
              <div class="entry-under">
                <span class="entry-dim">凭证 {{ review.movement?.voucher || '—' }}</span>
                <dl class="entry-sum"><div class="entry-sum__total"><dt>合计金额</dt><dd>¥{{ money(review.total) }}</dd></div></dl>
              </div>
            </section>

            <p v-if="problem" class="entry-banner entry-banner--error" role="alert"><OctagonX :size="15" aria-hidden="true" />{{ problem }}</p>
            <p v-if="message" class="entry-banner entry-banner--ok" role="status">{{ message }}</p>
          </div>

          <!-- 底部操作栏：次要在左，主按钮在右 -->
          <footer class="entry-sheet__foot">
            <template v-if="expenseMode">
              <span class="entry-dim">{{ photos.length ? `原件 ${photos.length} 张` : '' }}</span>
              <span class="entry-sheet__spacer" />
              <span v-if="busy" class="entry-dim" role="status">正在处理…</span>
              <UiButton variant="primary" :disabled="busy || !boot.supervisors.length" @click="submitExpense">交给审批人</UiButton>
            </template>
            <template v-else-if="supervisor && (preview || review)">
              <UiButton :disabled="busy" @click="preview = null; review = null">返回修改</UiButton>
              <span class="entry-sheet__spacer" />
              <span v-if="busy" class="entry-dim" role="status">正在处理…</span>
              <UiButton v-if="previewReady" variant="primary" :disabled="busy" @click="confirmPost">确认正式入账</UiButton>
            </template>
            <template v-else-if="supervisor">
              <UiButton :disabled="busy" @click="saveDraft">存草稿</UiButton>
              <span class="entry-sheet__spacer" />
              <span v-if="busy" class="entry-dim" role="status">正在处理…</span>
              <UiButton variant="primary" :disabled="busy" @click="previewPost">预览入账</UiButton>
            </template>
            <template v-else-if="review">
              <span class="entry-sheet__spacer" />
              <select v-if="boot.supervisors.length > 1" v-model="assignTo" class="entry-input entry-input--who" aria-label="交给谁">
                <option value="" disabled>交给谁</option>
                <option v-for="item in boot.supervisors" :key="item.user" :value="item.user">{{ item.name }}</option>
              </select>
              <span v-if="busy" class="entry-dim" role="status">正在处理…</span>
              <UiButton variant="primary" :disabled="busy || !boot.supervisors.length" @click="assignOnly">交主管</UiButton>
            </template>
            <template v-else>
              <UiButton :disabled="busy" @click="saveDraft">存草稿</UiButton>
              <span class="entry-sheet__spacer" />
              <select v-if="boot.supervisors.length > 1" v-model="assignTo" class="entry-input entry-input--who" aria-label="交给谁">
                <option value="" disabled>交给谁</option>
                <option v-for="item in boot.supervisors" :key="item.user" :value="item.user">{{ item.name }}</option>
              </select>
              <span v-if="busy" class="entry-dim" role="status">正在处理…</span>
              <UiButton variant="primary" :disabled="busy || !boot.supervisors.length" @click="saveAndAssign">存好交主管</UiButton>
            </template>
          </footer>
        </article>
      </template>
    </div>

    <!-- 草稿与待入账：右侧抽屉，点一张载入编辑 -->
    <UiDetailPanel :open="drawer" :title="supervisor ? '草稿与待入账' : '我的草稿'" :subtitle="scene?.label" @close="drawer = false">
      <div class="entry-drawer">
        <div class="entry-drawer__bar">
          <UiTabs v-if="listTabs.length > 1" v-model="listTab" :tabs="listTabs" />
          <span class="entry-sheet__spacer" />
          <UiButton :disabled="busy" @click="drawer = false; resetForm()"><Plus :size="14" aria-hidden="true" />新录一张</UiButton>
        </div>
        <UiEmpty v-if="list && !list.loading && !rows.length" :text="listTab === 'pending' ? '没有待入账的' : '没有草稿'" />
        <div v-else class="entry-drawer__list" role="list">
          <button v-for="row in rows" :key="row.name" type="button" role="listitem" class="entry-draft"
            :class="{ 'entry-draft--on': selected === row.name }" @click="openRow(row)">
            <span class="entry-draft__top"><strong>{{ rowTitle(row) }}</strong><span v-if="row.grand_total" class="entry-draft__money">¥{{ money(row.grand_total) }}</span></span>
            <span class="entry-draft__sub">{{ rowTime(row) }} · {{ row.name }}<template v-if="listTab === 'pending' && row.owner !== boot?.user"> · {{ row.owner }}</template></span>
          </button>
        </div>
      </div>
    </UiDetailPanel>
  </section>
</template>

<style scoped>
/* 录入页（事项 #238）：单据居中当主角（最宽 1020），内容之间靠留白和细线；框只给单据白卡、AI 预填卡和浮层。 */
.entry-page { box-sizing: border-box; height: 100%; min-height: 0; overflow-y: auto; }
.entry-page__inner { display: flex; flex-direction: column; gap: var(--ds-space-4); max-width: 1020px; margin: 0 auto; padding-bottom: var(--ds-space-8); }
/* 录单账号不带侧栏（独立版面），页面自己留边。 */
:global(.standalone-layout) .entry-page { height: 100dvh; padding: 24px 28px; }

.entry-toolbar { display: flex; align-items: center; gap: var(--ds-space-3); min-width: 0; }
.entry-toolbar__spacer, .entry-sheet__spacer { flex: 1 1 auto; }
.entry-toolbar__drafts--on { background: var(--ds-selected); }
.entry-count {
  display: inline-grid;
  place-items: center;
  min-width: 18px;
  height: 18px;
  padding: 0 5px;
  border-radius: 9px;
  background: var(--ds-accent);
  color: var(--ds-accent-contrast);
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  line-height: 1;
}

/* 单据白卡 */
.entry-sheet {
  display: flex;
  flex-direction: column;
  min-width: 0;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow);
  font-size: var(--ds-fs-caption);
}
.entry-sheet__head { display: flex; align-items: center; gap: var(--ds-space-2); min-height: 32px; padding: 18px 24px 14px; border-bottom: 1px solid var(--ds-line); }
.entry-sheet__head h2 { margin: 0; color: var(--ds-text); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.entry-sheet__head :deep(.ui-button svg) { flex: none; }
.entry-sheet__icon { width: 32px; height: 32px; }
.entry-sheet__icon--on { background: var(--ds-selected); color: var(--ds-text); }
.entry-sheet__icon--danger:hover { background: var(--ds-danger-bg); color: var(--ds-danger); }
.entry-sheet__body { display: grid; gap: var(--ds-space-4); padding: 20px 24px 24px; min-width: 0; }
.entry-sheet__foot {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  padding: 14px 24px;
  border-top: 1px solid var(--ds-line);
  border-radius: 0 0 var(--ds-radius-card) var(--ds-radius-card);
  background: var(--ds-card-soft);
}
.entry-sheet__foot :deep(.ui-button) { min-height: 36px; padding: 0 18px; }

/* 字段 */
.entry-fields { display: grid; gap: var(--ds-space-4); min-width: 0; }
.entry-fields--two { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.entry-fields--four { grid-template-columns: repeat(4, minmax(0, 1fr)); }
.entry-field { display: grid; align-content: start; gap: 6px; min-width: 0; }
.entry-field--wide { grid-column: 1 / -1; }
.entry-field--end { align-content: end; justify-items: end; }
.entry-field__label { color: var(--ds-secondary); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); }
.entry-input {
  box-sizing: border-box;
  width: 100%;
  min-width: 0;
  height: 36px;
  padding: 0 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), box-shadow var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-input:hover { border-color: color-mix(in oklch, var(--ds-line-strong) 60%, var(--ds-text)); }
.entry-input:focus-visible { outline: none; border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.entry-input[readonly] { background: var(--ds-card-soft); color: var(--ds-secondary); }
.entry-input::placeholder { color: var(--ds-muted); }
.entry-input--num { text-align: right; font-variant-numeric: tabular-nums; }
.entry-input--num::-webkit-inner-spin-button, .entry-input--num::-webkit-outer-spin-button { margin: 0; -webkit-appearance: none; }
.entry-input--num { -moz-appearance: textfield; }
.entry-input--who { width: auto; min-width: 120px; }
.entry-money { display: flex; align-items: center; height: 44px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); }
.entry-money:focus-within { border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.entry-money i { padding: 0 4px 0 12px; color: var(--ds-secondary); font-size: var(--ds-fs-card); font-style: normal; }
.entry-money input { flex: 1; min-width: 0; height: 100%; padding: 0 12px 0 2px; border: 0; background: transparent; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; outline: none; }
.entry-money.entry-ai--green { border-color: color-mix(in oklch, var(--ds-success) 35%, var(--ds-line-strong)); background: var(--ds-success-bg); }
.entry-input.entry-ai--green { border-color: color-mix(in oklch, var(--ds-success) 35%, var(--ds-line-strong)); background: var(--ds-success-bg); }

/* 扫码、更多信息 */
.entry-scan, .entry-search {
  display: flex;
  align-items: center;
  gap: 8px;
  height: 36px;
  padding: 0 12px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-muted);
  animation: entry-rise var(--ds-motion-mid) var(--ds-ease-out);
}
.entry-scan { border-style: dashed; background: var(--ds-card-soft); }
.entry-scan:focus-within, .entry-search:focus-within { border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.entry-scan input, .entry-search input { flex: 1; min-width: 0; height: 100%; border: 0; background: transparent; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); outline: none; }
.entry-search { animation: none; }
@keyframes entry-rise { from { opacity: 0; transform: translateY(-4px); } }
.entry-more {
  display: inline-flex;
  align-items: center;
  justify-self: start;
  gap: 4px;
  min-height: 28px;
  padding: 0 6px 0 2px;
  border: 0;
  border-radius: var(--ds-radius-tag);
  background: transparent;
  color: var(--ds-secondary);
  font: inherit;
  font-size: var(--ds-fs-caption);
  cursor: pointer;
}
.entry-more:hover { background: var(--ds-hover); color: var(--ds-text); }
.entry-more__arrow { transition: transform var(--ds-motion-fast) var(--ds-ease-out); }
.entry-more[aria-expanded='true'] .entry-more__arrow { transform: rotate(90deg); }

/* 常用货品 */
.entry-chips { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.entry-chips__label { margin-right: 4px; color: var(--ds-secondary); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-medium); }
.entry-chip {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 28px;
  padding: 0 10px 0 8px;
  border: 1px solid var(--ds-line-strong);
  border-radius: 14px;
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-tag);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), border-color var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-chip svg { color: var(--ds-muted); }
.entry-chip:hover { border-color: var(--ds-accent); background: var(--ds-hover); }

/* 明细表：列宽固定，格子垂直居中，数字等宽右对齐 */
.entry-table-wrap { min-width: 0; overflow-x: auto; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.entry-lines { width: 100%; border-collapse: collapse; table-layout: fixed; font-variant-numeric: tabular-nums; }
.entry-col-no { width: 36px; }
.entry-col-qty { width: 104px; }
.entry-col-uom { width: 56px; }
.entry-col-rate { width: 112px; }
.entry-col-amount { width: 120px; }
.entry-col-del { width: 44px; }
.entry-lines th {
  height: 36px;
  padding: 0 10px;
  border-bottom: 1px solid var(--ds-line);
  background: var(--ds-card-soft);
  color: var(--ds-secondary);
  font-size: var(--ds-fs-tag);
  font-weight: var(--ds-weight-medium);
  text-align: left;
  vertical-align: middle;
  white-space: nowrap;
}
.entry-lines td { height: 52px; padding: 8px 10px; border-bottom: 1px solid var(--ds-line); color: var(--ds-text); vertical-align: middle; }
.entry-lines tbody tr:last-child td { border-bottom: 0; }
.entry-lines tbody tr { transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.entry-lines tbody tr:hover { background: color-mix(in oklch, var(--ds-hover) 60%, transparent); }
.entry-lines .num { text-align: right; }
.entry-lines .mid { text-align: center; }
.entry-no { color: var(--ds-muted); text-align: center !important; font-size: var(--ds-fs-tag); }
.entry-amount { font-weight: var(--ds-weight-medium); }
.entry-line__meta { display: block; margin-top: 4px; overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-tag); text-overflow: ellipsis; white-space: nowrap; }
.entry-del { width: 30px; height: 30px; }
.entry-del:hover { background: var(--ds-danger-bg); color: var(--ds-danger); }
.entry-dim { color: var(--ds-muted); }
.entry-lines--read { border: 1px solid var(--ds-line); border-radius: var(--ds-radius); border-collapse: separate; border-spacing: 0; overflow: hidden; table-layout: auto; }
.entry-lines--read td { height: 44px; }
.entry-line--flash { animation: entry-flash var(--ds-motion-slide) var(--ds-ease-out); }
@keyframes entry-flash { from { background: var(--ds-success-bg); } to { background: transparent; } }
@media (prefers-reduced-motion: reduce) { .entry-line--flash, .entry-scan { animation: none; } }

.entry-under { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--ds-space-4); margin-top: calc(-1 * var(--ds-space-2)); }
.entry-under--end { justify-content: flex-end; margin-top: 0; }
.entry-add {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  height: 32px;
  padding: 0 10px 0 6px;
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-link);
  font: inherit;
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-medium);
  cursor: pointer;
}
.entry-add:hover { background: var(--ds-hover); color: var(--ds-text); }
.entry-sum { display: grid; justify-items: end; gap: 4px; margin: 0; padding-top: 4px; font-variant-numeric: tabular-nums; }
.entry-sum > div { display: flex; align-items: baseline; gap: 6px; }
.entry-sum dt { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.entry-sum dd { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.entry-sum__total { gap: 12px !important; }
.entry-sum__total { margin-top: 2px; }
.entry-sum__total dt { color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.entry-sum__total dd { color: var(--ds-text); font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); }

/* 核对卡 */
.entry-check { display: grid; gap: var(--ds-space-4); }
.entry-check__head { display: flex; align-items: flex-start; justify-content: space-between; gap: var(--ds-space-3); }
.entry-check__head > div { display: grid; gap: 2px; }
.entry-check__eyebrow { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.entry-check__head strong { color: var(--ds-text); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.entry-check__issues { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
.entry-issue { display: flex; align-items: flex-start; gap: 8px; padding: 10px 12px; border-radius: var(--ds-radius); line-height: 1.45; }
.entry-issue svg { flex: none; margin-top: 2px; }
.entry-issue--danger { background: var(--ds-danger-bg); color: var(--ds-danger); }
.entry-issue--warn { background: var(--ds-warn-bg); color: var(--ds-warn); }

/* 发货、收货选订单 */
.entry-orders { display: grid; gap: var(--ds-space-3); }
.entry-order-grid { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--ds-space-3); }
.entry-order {
  display: grid;
  gap: 6px;
  padding: 14px 16px;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), box-shadow var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-order:hover { border-color: var(--ds-line-strong); box-shadow: var(--ds-shadow-float); }
.entry-order__top { display: flex; align-items: baseline; justify-content: space-between; gap: 8px; }
.entry-order__top strong { overflow: hidden; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); text-overflow: ellipsis; white-space: nowrap; }
.entry-order__top span, .entry-order__pct { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }
.entry-order__bar { display: block; height: 4px; overflow: hidden; border-radius: 2px; background: var(--ds-card-soft); }
.entry-order__bar i { display: block; height: 100%; border-radius: 2px; background: var(--ds-success); transform-origin: left; animation: entry-grow var(--ds-motion-slide) var(--ds-ease-out); }
@keyframes entry-grow { from { transform: scaleX(0); } }
.entry-picked { display: flex; align-items: center; gap: var(--ds-space-3); padding: 12px 16px; border-radius: var(--ds-radius); background: var(--ds-card-soft); }
.entry-picked__text { display: grid; flex: 1 1 auto; gap: 2px; min-width: 0; }
.entry-picked__text strong { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.entry-picked__text span { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }

/* 提示条 */
.entry-banner { display: flex; align-items: center; gap: 8px; margin: 0; padding: 10px 12px; border-radius: var(--ds-radius); font-size: var(--ds-fs-caption); }
.entry-banner--error { background: var(--ds-danger-bg); color: var(--ds-danger); }
.entry-banner--ok { background: var(--ds-success-bg); color: var(--ds-success); }

/* 草稿抽屉 */
.entry-drawer { display: grid; gap: var(--ds-space-3); }
.entry-drawer__bar { display: flex; align-items: center; gap: var(--ds-space-2); }
.entry-drawer__list { display: grid; gap: 2px; }
.entry-draft {
  display: grid;
  gap: 4px;
  padding: 12px;
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-text);
  font: inherit;
  text-align: left;
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-draft + .entry-draft { box-shadow: 0 -1px 0 var(--ds-line); }
.entry-draft:hover { background: var(--ds-hover); }
.entry-draft--on { background: var(--ds-selected); box-shadow: inset 2px 0 0 var(--ds-beam) !important; }
.entry-draft__top { display: flex; align-items: baseline; justify-content: space-between; gap: 12px; min-width: 0; }
.entry-draft__top strong { min-width: 0; overflow: hidden; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); text-overflow: ellipsis; white-space: nowrap; }
.entry-draft__money { flex: none; font-size: var(--ds-fs-body); font-variant-numeric: tabular-nums; }
.entry-draft__sub { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }

@media (max-width: 860px) {
  .entry-fields--four { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .entry-order-grid { grid-template-columns: minmax(0, 1fr); }
}
</style>
