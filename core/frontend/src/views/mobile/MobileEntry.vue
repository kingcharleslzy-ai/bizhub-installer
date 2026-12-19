<script setup lang="ts">
// 手机录入（事项 #220，方案 FINAL-PLAN 4.2）：只存草稿、拍原件、交主管，不出入账按钮（所有者 12-13 拍板二）。
// 填完第一行就自动存成服务器草稿，之后边填边更新；本机不存业务数据。玻璃只用在悬浮控件，表单实底；输入字号 16、热区 44。
// 第二期（事项 #225）：拍单据、按住说、贴文字快速预填（只填人没改过的格子）；报销页签只交审批人的待办，不记账。
// 事项 #238：顶上一张“AI 快速填单”卡；往来方、待选货品用 frappe-ui 搜索下拉替掉原生 datalist / select；货品逐行堆叠小卡片；底栏加“存草稿”。
import { computed, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'
import { Camera, ClipboardPaste, Minus, PackageSearch, Plus, Sparkles, Trash2 } from '@lucide/vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileHoldToTalk from '@/components/mobile/MobileHoldToTalk.vue'
import { useEntryPrefill } from '@/composables/useEntryPrefill'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import UiDateField from '@/components/ui/UiDateField.vue'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'
import { siteToday } from '@/erpnext/documents'
import {
  assignEntryDraft, entryError, getEntryBoot, previewEntryFulfillment, saveEntryFulfillmentDraft, saveEntryOrderDraft,
  type EntryScene, type EntrySceneKey,
} from '@/api'
import {
  attachOriginal, dateField, dateLabel, downscaleImage, frequentItems, isOrderScene, itemDefaults, mergePrefillLines, newLine, useOpenOrders,
  orderLines, partyDefaults, partyLabel, PREFILL_ACCEPT, searchLink, submitEntryExpense,
  type EntryBootFull, type EntryLine, type LinkOption, type OpenOrder, type OrderLine, type PrefillResult,
} from '@/erpnext/entry'
import { canAccessPath, isEntryOnlyAccount } from '@/stores/auth'
import { fmtNumber, formatDecimalMoney } from '@/utils/salesDisplay'

const router = useRouter()
const boot = shallowRef<EntryBootFull | null>(null)
const bootError = ref('')
const sceneKey = ref<EntrySceneKey | 'expense' | ''>('')
const scenes = computed(() => (boot.value?.scenes || []).filter(scene => scene.can_create))
const scene = computed<EntryScene | null>(() => scenes.value.find(item => item.key === sceneKey.value) || null)
const expenseMode = computed(() => sceneKey.value === 'expense')
const sceneTabs = computed(() => [
  ...scenes.value.map(item => ({ key: item.key, label: item.label })),
  ...(boot.value?.expense ? [{ key: 'expense', label: '报销' }] : []),
])
const entryOnly = computed(() => isEntryOnlyAccount())
// 扫一扫（第四期 4.1）：录单员落地就在这页，挂了手机扫码路由的档案在这里给入口（权限同录入）。
const showScan = computed(() => router.hasRoute('mobile-scan') && canAccessPath('/mobile/scan'))

const form = reactive({ name: '', modified: '', requestId: '', party: '', partyName: '', priceList: '', currency: '', date: '' })
const lines = ref<EntryLine[]>([])
const order = shallowRef<OpenOrder | null>(null)
const orderRows = ref<OrderLine[]>([])
const voucher = ref('')
const photos = ref<{ blob: Blob; name: string; sent: boolean }[]>([])
const status = ref('')
const problem = ref('')
const saving = ref(false)
const pending = ref(false)
const assignTo = ref('')
// 预填：往来方格子的 AI 标记和人改没改过；人改过的格子 AI 不再动（方案 3.2）。
const partyAi = ref<'' | 'green' | 'yellow' | 'red'>('')
const partyTouched = ref(false)
const partyRaw = ref('')
const partyCandidates = ref<LinkOption[]>([])
const expense = reactive({ amount: '', reason: '', date: '', payee: '', touched: {} as Record<string, boolean> })
const pasteOpen = ref(false)
const pasteText = ref('')

const money = (value: unknown) => formatDecimalMoney(Number(value) || 0)
const total = computed(() => lines.value.reduce((sum, line) => sum + (Number(line.qty) || 0) * (Number(line.rate) || 0), 0))
const ready = computed(() => !expenseMode.value && scene.value && (isOrderScene(scene.value)
  // 交期（采购是要货日期）ERPNext 必填：没填就不自动存，免得存一次被拒。
  ? Boolean(form.party && form.date && lines.value.some(line => line.item_code && Number(line.qty) > 0))
  : Boolean(order.value && voucher.value.trim() && orderRows.value.some(row => Number(row.qty) > 0))))
// 点“存草稿 / 交主管 / 交报销”时逐栏核：错的栏就地标红写原因，滚到第一个错处聚焦（所有者 12-14）。
// 边填边自动存仍只在 ready 时存，不弹红字；只有人点了按钮才把没填好的地方标出来。
const guard = useFormGuard(() => {
  if (expenseMode.value) return {
    expenseAmount: !(Number(expense.amount) > 0) ? '填报销金额。' : '',
    expenseReason: !expense.reason.trim() ? '写一句报销事由。' : '',
    expenseApprover: !assignTo.value ? '选审批人。' : '',
  }
  if (!scene.value) return {}
  const errors: Record<string, string> = {}
  if (isOrderScene(scene.value)) {
    if (!form.party) errors.party = `请选${partyLabel(scene.value)}。`
    if (!form.date) errors.date = `请填${dateLabel(scene.value.doctype)}。`
    for (const line of lines.value) {
      if (!line.item_code) errors[`item:${line.key}`] = line.raw ? `选定货品（原文：${line.raw}）。` : '请选货品。'
      else if (!(Number(line.qty) > 0)) errors[`qty:${line.key}`] = '数量要大于 0。'
    }
    if (!lines.value.some(line => line.item_code && Number(line.qty) > 0) && !Object.keys(errors).some(key => key.startsWith('item:') || key.startsWith('qty:'))) {
      errors.lines = '至少添加一件货品。'
    }
    return errors
  }
  if (!order.value) return { order: '先选一张订单。' }
  for (const row of orderRows.value) if (Number(row.qty) > row.left + 1e-9) errors[`qty:${row.line}`] = `超过还剩的 ${fmtNumber(row.left, 2)}。`
  if (!orderRows.value.some(row => Number(row.qty) > 0) && orderRows.value[0]) errors[`qty:${orderRows.value[0].line}`] = '至少填一行本次数量。'
  if (!voucher.value.trim()) errors.voucher = '填凭证号。'
  return errors
})
function saveClick() { if (guard.check()) void save() }
function handOverClick() { if (guard.check()) void handOver() }
function expenseClick() { if (guard.check()) void submitExpense() }
watch([scene, () => form.requestId], () => guard.reset())

function newRequestId() {
  return typeof crypto !== 'undefined' && 'randomUUID' in crypto ? crypto.randomUUID() : boot.value?.request_id || ''
}
function reset() {
  // 交期（到货日期）默认今天，和电脑端一致（事项 #238）。
  Object.assign(form, { name: '', modified: '', requestId: newRequestId(), party: '', partyName: '', priceList: '', currency: '', date: siteToday() })
  lines.value = []
  order.value = null
  orderRows.value = []
  voucher.value = ''
  photos.value = []
  status.value = ''
  problem.value = ''
  partyAi.value = ''
  partyTouched.value = false
  partyRaw.value = ''
  partyCandidates.value = []
  pasteText.value = ''
  Object.assign(expense, { amount: '', reason: '', date: siteToday(), payee: '', touched: {} })
  assignTo.value = boot.value?.supervisors.length === 1 ? boot.value.supervisors[0]!.user : ''
}
async function loadBoot() {
  bootError.value = ''
  try {
    boot.value = await getEntryBoot()
    sceneKey.value = (sceneTabs.value[0]?.key || '') as typeof sceneKey.value
    reset()
  } catch (error) {
    bootError.value = entryError(error).message
  }
}
onMounted(loadBoot)
watch(sceneKey, (next, previous) => { if (previous) reset() })

// —— 往来方（搜索在 UiLinkPicker 里，走同一个官方 search_link） ——
function pickParty(option: { value: string; label: string }) {
  touchParty()
  form.partyName = option.label
  void choseParty()
}
async function choseParty() {
  if (!scene.value || !boot.value || !form.party) return
  try {
    const defaults = await partyDefaults(scene.value, form.party, boot.value.company)
    Object.assign(form, { priceList: defaults.price_list, currency: defaults.currency, partyName: defaults.party_name })
  } catch (error) {
    problem.value = entryError(error).message
  }
}

// —— ＋选货品：点选清单，每行品名、可卖余量、右侧大热区 − 数量 ＋，一次选完回填 ——
const pickerOpen = ref(false)
const pickerText = ref('')
const pickerOptions = ref<LinkOption[]>([])
const picks = reactive<Record<string, { qty: number; label: string; sellable?: number | null }>>({})
const picked = computed(() => Object.values(picks).some(item => item.qty > 0))
let pickerTimer = 0
async function openPicker() {
  pickerOpen.value = true
  pickerText.value = ''
  pickerOptions.value = scene.value ? await frequentItems(scene.value, form.party, 12).catch(() => []) : []
}
watch(pickerText, () => {
  window.clearTimeout(pickerTimer)
  pickerTimer = window.setTimeout(async () => {
    pickerOptions.value = pickerText.value.trim() ? await searchLink('Item', pickerText.value.trim()).catch(() => [])
      : scene.value ? await frequentItems(scene.value, form.party, 12).catch(() => []) : []
  }, 250)
})
function bump(option: LinkOption, delta: number) {
  const current = picks[option.value] || { qty: 0, label: String(option.description || option.value) }
  current.qty = Math.max(0, current.qty + delta)
  picks[option.value] = current
}
async function putPicks() {
  if (!scene.value) return
  const chosen = Object.entries(picks).filter(([, item]) => item.qty > 0)
  for (const [code, item] of chosen) {
    const same = lines.value.find(line => line.item_code === code)
    if (same) { same.qty = Number(same.qty) + item.qty; continue }
    const line = newLine({ item_code: code, item_name: item.label, qty: item.qty })
    lines.value.push(line)
    try { await itemDefaults(scene.value, line, form.party, form.priceList, form.currency) } catch (error) { problem.value = entryError(error).message }
  }
  for (const key of Object.keys(picks)) delete picks[key]
  pickerOpen.value = false
}
function closePicker(open: boolean) {
  if (open) return
  if (picked.value && !window.confirm('选好的货品还没放进单子，丢开？')) return
  for (const key of Object.keys(picks)) delete picks[key]
  pickerOpen.value = false
}
function step(line: EntryLine, delta: number) {
  line.qty = Math.max(0, (Number(line.qty) || 0) + delta)
}
function removeLine(line: EntryLine) {
  lines.value = lines.value.filter(item => item !== line)
}
// 预填标黄的行：从候选里点一个，带出官方价和单位
async function pickCandidate(line: EntryLine, picked: { value: string; label: string }) {
  const code = picked.value
  if (!code || !scene.value) return
  Object.assign(line, { item_code: code, item_name: picked.label, candidates: undefined, raw: undefined,
    ai: undefined, touched: true, rate: line.rate || 0 })
  try { await itemDefaults(scene.value, line, form.party, form.priceList, form.currency) } catch (error) { problem.value = entryError(error).message }
}

// —— 选未发完订单 ——
const ordersOpen = ref(false)
const { orders, orderSearch, orderLoading, orderError, hasMore, loadOrders } = useOpenOrders(scene)
function openOrderPicker() {
  ordersOpen.value = true
  void loadOrders()
}
async function pickOrder(value: OpenOrder) {
  if (!scene.value) return
  ordersOpen.value = false
  order.value = value
  try { orderRows.value = await orderLines(scene.value, value.name) } catch (error) { problem.value = entryError(error).message }
}
function stepRow(row: OrderLine, delta: number) {
  row.qty = Math.min(row.left, Math.max(0, (Number(row.qty) || 0) + delta))
}

// —— 拍单据：超过 4MB 先缩，存成草稿后挂到草稿上（私有附件） ——
const camera = ref<HTMLInputElement | null>(null)
async function onPhoto(event: Event) {
  const files = Array.from((event.target as HTMLInputElement).files || [])
  ;(event.target as HTMLInputElement).value = ''
  for (const file of files) {
    const blob = await downscaleImage(file)
    photos.value.push({ blob, name: file.name || 'photo.jpg', sent: false })
    await prefill.fromFile(blob, file.name || 'photo.jpg')
  }
  void sendPhotos()
}

// —— 快速预填：只填人没改过的格子 ——
function applyPrefill(result: PrefillResult) {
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
  if (result.lines?.length) lines.value = mergePrefillLines(lines.value, result.lines).filter(line => line.item_code || line.raw)
}
const prefill = useEntryPrefill({
  boot: () => boot.value,
  scene: () => (expenseMode.value ? 'expense' : scene.value && isOrderScene(scene.value) ? scene.value.key as 'sales_order' | 'purchase_order' : null),
  apply: applyPrefill,
  onVoiceText: (text) => { if (expenseMode.value && !expense.touched.reason) expense.reason = text },
})
const showVoice = computed(() => prefill.canVoice.value && (expenseMode.value || prefill.canModel.value))
function onHoldPress() { void prefill.voice.start() }
function onHoldCancel(slid: boolean) { if (slid) prefill.voice.cancel() }
async function sendPaste() {
  const text = pasteText.value
  pasteOpen.value = false
  await prefill.fromText(text)
  pasteText.value = ''
}
function touchParty() {
  partyTouched.value = true
  partyAi.value = ''
}

// —— 报销：只交给审批人的待办，不记账；原件挂在这条待办上 ——
async function submitExpense() {
  if (saving.value) return
  if (!assignTo.value) { problem.value = '选审批人'; return }
  saving.value = true
  problem.value = ''
  try {
    const done = await submitEntryExpense({ request_id: form.requestId, amount: expense.amount.trim(), reason: expense.reason.trim(),
      approver: assignTo.value, ...(expense.date ? { posting_date: expense.date } : {}), ...(expense.payee.trim() ? { payee: expense.payee.trim() } : {}) })
    for (const photo of photos.value.filter(item => !item.sent)) {
      try { await attachOriginal('ToDo', done.todo, photo.blob, photo.name); photo.sent = true } catch { /* 下面统一提示 */ }
    }
    const unsent = photos.value.some(item => !item.sent)
    const who = boot.value?.supervisors.find(item => item.user === done.approver)?.name || done.approver
    reset()
    status.value = done.status === 'already_submitted' ? `已交过，在${who}的待办里` : `已交给${who}审批`
    if (unsent) problem.value = '有原件没传上，请在待办里补'
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    saving.value = false
  }
}
async function sendPhotos() {
  if (expenseMode.value || !scene.value || !form.name) return
  for (const photo of photos.value.filter(item => !item.sent)) {
    try {
      await attachOriginal(scene.value.doctype, form.name, photo.blob, photo.name)
      photo.sent = true
    } catch (error) {
      problem.value = entryError(error).message
    }
  }
}

// —— 自动存草稿：填完第一行就存，之后边填边更新 ——
function orderDoc() {
  const doctype = scene.value!.doctype
  const day = dateField(doctype)
  return {
    [scene.value!.party]: form.party,
    ...(form.date ? { [day]: form.date } : {}),
    ...(form.currency ? { currency: form.currency } : {}),
    ...(form.priceList ? { [doctype === 'Sales Order' ? 'selling_price_list' : 'buying_price_list']: form.priceList } : {}),
    items: lines.value.filter(line => line.item_code && Number(line.qty) > 0).map(line => ({
      item_code: line.item_code, qty: Number(line.qty), rate: Number(line.rate) || 0,
      ...(line.uom ? { uom: line.uom } : {}), ...(line.warehouse ? { warehouse: line.warehouse } : {}),
      ...(form.date ? { [day]: form.date } : {}),
    })),
  }
}
async function save() {
  if (!scene.value || !ready.value || saving.value) return
  saving.value = true
  pending.value = false
  problem.value = ''
  try {
    if (isOrderScene(scene.value)) {
      const saved = await saveEntryOrderDraft({ doctype: scene.value.doctype, doc: orderDoc(),
        ...(form.name ? { name: form.name, expected_modified: form.modified } : { request_id: form.requestId }) })
      Object.assign(form, { name: saved.name, modified: saved.modified })
    } else {
      const movement = {
        record_type: scene.value.key as 'delivery' | 'purchase_receipt', original: order.value!.name, voucher: voucher.value.trim(),
        lines: orderRows.value.filter(row => Number(row.qty) > 0).map(row => ({ line: row.line, qty: String(row.qty),
          ...(row.warehouse ? { warehouse: row.warehouse } : {}) })),
      }
      const checked = await previewEntryFulfillment(movement)
      if (checked.status === 'recorded') { problem.value = `这个凭证号已办过：${checked.document}`; return }
      const saved = await saveEntryFulfillmentDraft(movement, checked.preview_hash)
      if (saved.status === 'recorded') { problem.value = `这个凭证号已办过：${saved.name}`; return }
      Object.assign(form, { name: saved.name, modified: saved.modified })
    }
    status.value = `已存 ${new Date().toTimeString().slice(0, 5)}`
    void sendPhotos()
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    saving.value = false
    if (pending.value) schedule()
  }
}
let saveTimer = 0
function schedule() {
  window.clearTimeout(saveTimer)
  if (saving.value) { pending.value = true; return }
  pending.value = true
  saveTimer = window.setTimeout(() => { void save() }, 1200)
}
watch([lines, orderRows, () => form.party, () => form.date, voucher], () => { if (ready.value) schedule() }, { deep: true })

async function handOver() {
  if (!scene.value) return
  if (pending.value || !form.name) await save()
  if (!form.name) return
  if (!assignTo.value) { problem.value = '选交给谁'; return }
  try {
    await assignEntryDraft({ doctype: scene.value.doctype, name: form.name, assign_to: assignTo.value })
    const who = boot.value?.supervisors.find(item => item.user === assignTo.value)?.name || assignTo.value
    const name = form.name
    reset()
    status.value = `${name} 已交给${who}`
  } catch (error) {
    problem.value = entryError(error).message
  }
}

// 还有没存上的就别让人一滑走了之
const unsaved = computed(() => pending.value || saving.value || photos.value.some(item => !item.sent))
onBeforeRouteLeave(() => !unsaved.value || window.confirm('还有没存上的内容，确定离开？'))
const beforeUnload = (event: BeforeUnloadEvent) => { if (unsaved.value) event.preventDefault() }
onMounted(() => window.addEventListener('beforeunload', beforeUnload))
onBeforeUnmount(() => { window.removeEventListener('beforeunload', beforeUnload); window.clearTimeout(saveTimer) })
</script>

<template>
  <MobilePage class="m-entry">
    <MobilePageHead title="记一笔" :back="!entryOnly" @back="router.push('/mobile')" />
    <UiButton v-if="showScan" variant="secondary" class="m-entry__wide" @click="router.push('/mobile/scan')">扫一扫：查批次、移库、报工、质检</UiButton>
    <p v-if="bootError" class="m-entry__error" role="alert">{{ bootError }} <UiButton variant="link" @click="loadBoot">再读一次</UiButton></p>
    <p v-else-if="boot && !sceneTabs.length" class="m-entry__mute">这个账号还没开录单权限</p>
    <template v-else-if="boot && (scene || expenseMode)">
      <div class="m-entry__tabs"><UiTabs v-model="sceneKey" :tabs="sceneTabs" /></div>
      <!-- AI 快速填单：拍单据、贴文字、按住说；发货收货页签是拍原件、选未发完订单 -->
      <section class="m-entry__aicard">
        <header v-if="prefill.canModel.value || showVoice" class="m-entry__ai-head">
          <Sparkles :size="16" aria-hidden="true" /><b>AI 快速填单</b>
          <span v-if="prefill.note.value" class="m-entry__ai-note" role="status">{{ prefill.note.value }}</span>
        </header>
        <div class="m-entry__ai-actions">
          <button type="button" class="m-entry__ai-btn" @click="camera?.click()"><Camera :size="20" aria-hidden="true" /><span>{{ scene && !isOrderScene(scene) ? '拍原件' : '拍单据' }}</span></button>
          <button v-if="prefill.canModel.value" type="button" class="m-entry__ai-btn" @click="pasteOpen = true">
            <ClipboardPaste :size="20" aria-hidden="true" /><span>贴文字</span>
          </button>
          <button v-if="scene && !isOrderScene(scene)" type="button" class="m-entry__ai-btn" v-bind="guard.bind('order')" @click="openOrderPicker">
            <PackageSearch :size="20" aria-hidden="true" /><span>{{ order ? '换订单' : '选订单' }}</span>
          </button>
        </div>
        <MobileHoldToTalk v-if="showVoice" compact label="按住说" :state="prefill.voice.state.value" :text="prefill.heard.value"
          :disabled="prefill.busy.value" @press="onHoldPress" @release="prefill.voice.stop()" @cancel="onHoldCancel" />
        <FieldError :guard="guard" name="order" />
        <p v-if="photos.length" class="m-entry__mute">原件 {{ photos.length }} 张<template v-if="photos.some(item => !item.sent)"> · {{ expenseMode ? '交报销时挂上' : '存草稿后挂上' }}</template></p>
        <input ref="camera" type="file" :accept="scene && !isOrderScene(scene) ? 'image/*' : PREFILL_ACCEPT" capture="environment" multiple hidden @change="onPhoto" />
      </section>

      <template v-if="expenseMode">
        <MobileSection>
          <label class="m-entry__field">金额<input v-model="expense.amount" inputmode="decimal" :class="{ 'm-entry__ai': expense.amount && !expense.touched.amount }" v-bind="guard.bind('expenseAmount')" @input="expense.touched.amount = true" />
            <FieldError :guard="guard" name="expenseAmount" /></label>
          <label class="m-entry__field">事由<input v-model="expense.reason" maxlength="140" :class="{ 'm-entry__ai': expense.reason && !expense.touched.reason }" v-bind="guard.bind('expenseReason')" @input="expense.touched.reason = true" />
            <FieldError :guard="guard" name="expenseReason" /></label>
          <FieldError :guard="guard" name="expenseApprover" />
          <div class="m-entry__field">日期<UiDateField :size="36" v-model="expense.date" aria-label="日期" @input="expense.touched.date = true" /></div>
          <label class="m-entry__field">收款方<input v-model="expense.payee" @input="expense.touched.payee = true" /></label>
        </MobileSection>
        <p v-if="problem" class="m-entry__error" role="alert">{{ problem }}</p>
      </template>

      <template v-else-if="scene && isOrderScene(scene)">
        <MobileSection>
          <div class="m-entry__field" v-bind="guard.bind('party')">{{ partyLabel(scene) }}
            <UiLinkPicker v-model="form.party" :doctype="scene.party === 'supplier' ? 'Supplier' : 'Customer'" :label="form.partyName"
              :candidates="partyAi === 'yellow' ? partyCandidates : undefined" :tone="partyAi" :aria-label="partyLabel(scene)"
              :placeholder="partyRaw ? `原文：${partyRaw}` : `搜${partyLabel(scene)}名称`" @typed="touchParty" @picked="pickParty" />
            <FieldError :guard="guard" name="party" />
          </div>
          <div class="m-entry__field" v-bind="guard.bind('date')">{{ dateLabel(scene.doctype) }}<UiDateField :size="36" v-model="form.date" :aria-label="dateLabel(scene.doctype)" />
            <FieldError :guard="guard" name="date" /></div>
        </MobileSection>
        <MobileSection :aside="lines.length ? `合计 ${money(total)}` : ''" label="货品">
          <div v-for="(line, index) in lines" :key="line.key" class="m-entry__line" :class="line.ai ? `m-entry__line--${line.ai}` : ''"
            @input="line.touched = true; line.ai = undefined">
            <div class="m-entry__line-top" v-bind="guard.bind(`item:${line.key}`)">
              <span class="m-entry__line-no">{{ index + 1 }}</span>
              <b v-if="line.item_code">{{ line.item_name || line.item_code }}</b>
              <UiLinkPicker v-else class="m-entry__pickone" model-value="" doctype="Item" :candidates="line.candidates" :tone="line.ai"
                :placeholder="line.raw ? `原文：${line.raw}` : '搜货品名称或规格'" :aria-label="`${line.raw || '这一行'} 选货品`"
                @picked="pickCandidate(line, $event)" />
            </div>
            <FieldError :guard="guard" :name="`item:${line.key}`" />
            <div class="m-entry__line-grid">
              <label class="m-entry__cell">数量
                <span class="m-entry__stepper">
                  <button type="button" aria-label="减一" @click="step(line, -1)"><Minus :size="18" /></button>
                  <input v-model.number="line.qty" v-clamp="{ min: 0, decimals: 6 }" type="number" inputmode="decimal" min="0" step="any" :aria-label="`${line.item_name} 数量`" v-bind="guard.bind(`qty:${line.key}`)" />
                  <button type="button" aria-label="加一" @click="step(line, 1)"><Plus :size="18" /></button>
                </span>
                <FieldError :guard="guard" :name="`qty:${line.key}`" />
              </label>
              <span class="m-entry__cell">单位<b class="m-entry__uom" :class="{ 'm-entry__dim': !line.uom }">{{ line.uom || '—' }}</b></span>
              <label class="m-entry__cell">单价
                <input v-model.number="line.rate" v-clamp="{ min: 0, decimals: 6 }" class="m-entry__rate" type="number" inputmode="decimal" min="0" step="any" :aria-label="`${line.item_name} 单价`" />
              </label>
            </div>
            <div class="m-entry__line-foot">
              <span class="m-entry__mute"><template v-if="line.sellable_qty != null">可卖 {{ fmtNumber(line.sellable_qty, 2) }} {{ line.uom }}</template></span>
              <span class="m-entry__sub">小计 ¥{{ money((Number(line.qty) || 0) * (Number(line.rate) || 0)) }}</span>
              <button type="button" class="m-entry__icon" aria-label="删掉这行" @click="removeLine(line)"><Trash2 :size="18" /></button>
            </div>
          </div>
          <button type="button" class="m-entry__add" v-bind="guard.bind('lines')" @click="openPicker"><Plus :size="18" aria-hidden="true" />添加货品</button>
          <FieldError :guard="guard" name="lines" />
        </MobileSection>
      </template>

      <template v-else-if="scene">
        <MobileSection v-if="order" :aside="order.name" :label="order.party_name">
          <div v-for="row in orderRows" :key="row.line" class="m-entry__line">
            <div class="m-entry__line-top"><b>{{ row.item_name }}</b><span class="m-entry__mute">还剩 {{ fmtNumber(row.left, 2) }} {{ row.uom }}</span></div>
            <div class="m-entry__line-bottom">
              <div class="m-entry__stepper">
                <button type="button" aria-label="减一" @click="stepRow(row, -1)"><Minus :size="20" /></button>
                <input v-model.number="row.qty" v-clamp="{ min: 0, max: row.left, decimals: 6 }" type="number" inputmode="decimal" min="0" :max="row.left" step="any" :aria-label="`${row.item_name} 本次数量`"
                  v-bind="guard.bind(`qty:${row.line}`)" />
                <button type="button" aria-label="加一" @click="stepRow(row, 1)"><Plus :size="20" /></button>
              </div>
              <span class="m-entry__mute">{{ row.uom }}</span>
            </div>
            <FieldError :guard="guard" :name="`qty:${row.line}`" />
          </div>
          <label class="m-entry__field">凭证号<input v-model="voucher" :placeholder="scene.key === 'delivery' ? '送货单号或运单号' : '送货单号'" v-bind="guard.bind('voucher')" />
            <FieldError :guard="guard" name="voucher" /></label>
        </MobileSection>
      </template>

      <p v-if="problem" class="m-entry__error" role="alert">{{ problem }}</p>
    </template>

    <MobileSheet :open="pickerOpen" title="选货品" :locked="picked" @update:open="closePicker">
      <label class="m-entry__field m-entry__search">找货品<input v-model="pickerText" type="search" enterkeyhint="search" /></label>
      <div v-for="option in pickerOptions" :key="option.value" class="m-entry__pick">
        <span>{{ String(option.description || option.value).split(/,\s*/)[0] }}</span>
        <div class="m-entry__stepper">
          <button type="button" aria-label="减一" @click="bump(option, -1)"><Minus :size="20" /></button>
          <output>{{ picks[option.value]?.qty || 0 }}</output>
          <button type="button" aria-label="加一" @click="bump(option, 1)"><Plus :size="20" /></button>
        </div>
      </div>
      <template #footer>
        <UiButton variant="primary" class="m-entry__wide" :disabled="!picked" @click="putPicks">放进单子</UiButton>
        <UiButton v-if="picked" variant="link" @click="closePicker(false)">不要了</UiButton>
      </template>
    </MobileSheet>

    <MobileSheet v-model:open="pasteOpen" title="贴文字">
      <label class="m-entry__field m-entry__search">文字<textarea v-model="pasteText" rows="5" class="m-entry__textarea" /></label>
      <template #footer>
        <UiButton variant="primary" class="m-entry__wide" :disabled="!pasteText.trim() || prefill.busy.value" @click="sendPaste">预填</UiButton>
      </template>
    </MobileSheet>

    <MobileSheet v-model:open="ordersOpen" title="选未发完订单">
      <label class="m-entry__field m-entry__search">找{{ scene ? partyLabel(scene) : '' }}<input v-model="orderSearch" type="search" enterkeyhint="search" /></label>
      <MobileRow v-for="item in orders" :key="item.name" :title="item.party_name" :sub="item.name" :right="`${fmtNumber(item.percent, 0)}%`"
        :right-sub="item.date?.slice(5)" clickable @select="pickOrder(item)" />
      <p v-if="orderLoading" role="status">正在查询订单…</p>
      <UiButton v-else-if="orderError" variant="link" @click="loadOrders(orders.length > 0)">查询失败，点此重试</UiButton>
      <p v-else-if="!orders.length">没有未办完的订单</p>
      <UiButton v-else-if="hasMore" variant="link" @click="loadOrders(true)">已显示 {{ orders.length }} 笔，加载更多</UiButton>
    </MobileSheet>

    <Teleport defer to="#mobile-composer">
      <div v-if="boot && expenseMode" class="m-entry__dock">
        <span class="m-entry__state" role="status">{{ saving ? '正在交…' : status }}</span>
        <select v-if="boot.supervisors.length > 1" v-model="assignTo" class="m-entry__who m-glass" aria-label="审批人" v-bind="guard.bind('expenseApprover')">
          <option value="" disabled>审批人</option>
          <option v-for="item in boot.supervisors" :key="item.user" :value="item.user">{{ item.name }}</option>
        </select>
        <button type="button" class="m-entry__go m-glass" :disabled="saving" @click="expenseClick"><span>交报销</span></button>
      </div>
      <div v-else-if="boot && scene" class="m-entry__dock">
        <span class="m-entry__state" role="status">{{ saving ? '正在存…' : pending ? '待存' : status }}</span>
        <button type="button" class="m-entry__save m-glass" :disabled="saving || (!pending && Boolean(form.name))" @click="saveClick">存草稿</button>
        <select v-if="boot.supervisors.length > 1" v-model="assignTo" class="m-entry__who m-glass" aria-label="交给谁">
          <option value="" disabled>交给谁</option>
          <option v-for="item in boot.supervisors" :key="item.user" :value="item.user">{{ item.name }}</option>
        </select>
        <button type="button" class="m-entry__go m-glass" :disabled="saving || !boot.supervisors.length" @click="handOverClick">
          <span>交主管</span>
        </button>
      </div>
    </Teleport>
  </MobilePage>
</template>

<style scoped>
/* align-content: start：内容不满一屏时各行不被拉高（第一期遗留：弹层打开时背后“拍单据 / 选未发完订单”被拉成大圆柱）。 */
.m-entry { display: grid; align-content: start; gap: 12px; padding: 0 16px var(--m-tail); }
.m-entry__tabs { min-width: 0; overflow-x: auto; scrollbar-width: none; }
.m-entry__tabs::-webkit-scrollbar { display: none; }
.m-entry__aicard { display: grid; gap: 10px; padding: 14px; border: 1px dashed var(--ds-line-strong); border-radius: 18px; background: var(--ds-card); }
.m-entry__ai-head { display: flex; align-items: center; gap: 6px; min-width: 0; color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-entry__ai-head b { flex: none; font-weight: var(--ds-weight-medium); }
.m-entry__ai-note { min-width: 0; margin-left: auto; overflow: hidden; color: var(--ds-secondary); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.m-entry__ai-actions { display: grid; grid-auto-columns: minmax(0, 1fr); grid-auto-flow: column; gap: 8px; }
.m-entry__ai-btn { display: grid; justify-items: center; gap: 4px; min-height: 64px; padding: 8px 4px; border: 0; border-radius: 14px; background: var(--ds-card-soft); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); }
.m-entry__ai-btn:active { background: var(--ds-selected); }
.m-entry__field { display: grid; gap: 4px; padding: 8px 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-entry input:not([type='file']), .m-entry__search input {
  box-sizing: border-box; width: 100%; min-height: 44px; padding: 8px 12px; border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px;
}
.m-entry__line { display: grid; gap: 10px; margin-bottom: 10px; padding: 12px; border-radius: 14px; background: var(--ds-card-soft); }
.m-entry__line .m-entry__stepper button { background: var(--ds-card); }
.m-entry :deep(.ui-date) { height: 44px; border-radius: var(--ds-radius); font-size: 16px; }
.m-entry__line-top { display: flex; align-items: center; gap: 8px; min-width: 0; }
.m-entry__line-top b { flex: 1; min-width: 0; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); overflow-wrap: anywhere; }
.m-entry__line-no { display: grid; flex: none; place-items: center; width: 22px; height: 22px; border-radius: 50%; background: var(--ds-card); color: var(--ds-secondary); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }
.m-entry__line-grid { display: grid; grid-template-columns: minmax(0, 1.5fr) 44px minmax(0, 1fr); align-items: end; gap: 8px; }
.m-entry__cell { display: grid; gap: 4px; min-width: 0; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.m-entry__uom { display: grid; place-items: center; height: 44px; color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-regular); }
.m-entry__dim { color: var(--ds-muted) !important; }
.m-entry__line-foot { display: flex; align-items: center; gap: 8px; margin: -4px -6px -6px 0; }
.m-entry__line-foot .m-entry__mute { flex: 1; min-width: 0; font-size: var(--ds-fs-tag); }
.m-entry__sub { color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.m-entry__stepper { display: flex; align-items: center; gap: 2px; min-width: 0; }
.m-entry__stepper button, .m-entry__icon { display: grid; flex: none; place-items: center; width: 44px; height: 44px; border: 0; border-radius: 50%; background: var(--ds-card-soft); color: var(--ds-text); }
.m-entry__stepper input { flex: 1; width: 0 !important; min-width: 0; padding: 8px 4px !important; text-align: center; font-variant-numeric: tabular-nums; }
.m-entry__pick .m-entry__stepper { flex: none; }
.m-entry__stepper output { min-width: 40px; text-align: center; font-size: var(--ds-fs-body); font-variant-numeric: tabular-nums; }
.m-entry__icon { background: transparent; color: var(--ds-muted); }
.m-entry__rate { text-align: right; font-variant-numeric: tabular-nums; }
.m-entry__add { display: inline-flex; align-items: center; justify-content: center; gap: 6px; width: 100%; min-height: 48px; margin-top: 8px; border: 1px dashed var(--ds-line-strong); border-radius: var(--ds-radius); background: transparent; color: var(--ds-link); font: inherit; font-size: var(--ds-fs-body); }
.m-entry__pick { display: flex; align-items: center; justify-content: space-between; gap: 8px; min-height: 56px; border-bottom: 1px solid var(--ds-line); font-size: var(--ds-fs-body); }
.m-entry__search { padding: 0 0 8px; }
.m-entry__wide { width: 100%; min-height: 50px; }
.m-entry__mute { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-entry__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.m-entry__dock { display: flex; align-items: center; gap: 8px; padding: 8px max(16px, env(safe-area-inset-right)) var(--m-clear) max(16px, env(safe-area-inset-left)); }
.m-entry__state { flex: 1; min-width: 0; overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.m-entry__go { flex: none; min-width: 92px; min-height: 50px; padding: 0 16px; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.m-entry__go:disabled { opacity: .5; }
input.m-entry__ai, .m-entry__line--green { background-color: var(--ds-success-bg) !important; }
.m-entry__line--yellow { background-color: var(--ds-warn-bg) !important; }
.m-entry__line--red { background-color: var(--ds-danger-bg) !important; }
.m-entry__pickone { flex: 1; min-width: 0; }
/* 搜索下拉在手机上：热区 44、字号 16（iOS 小于 16 会自动放大页面）。 */
.m-entry :deep(.entry-picker [data-slot='trigger']) { min-height: 44px; border-radius: var(--ds-radius); }
.m-entry :deep(.entry-picker [data-slot='input']) { font-size: 16px; }
.m-entry__save { flex: none; min-height: 50px; padding: 0 14px; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.m-entry__save:disabled { opacity: .5; }
.m-entry__textarea { box-sizing: border-box; width: 100%; padding: 8px 12px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px; }
.m-entry__who { flex: none; min-height: 50px; padding: 0 10px; color: var(--ds-text); font: inherit; font-size: 16px; }
</style>
