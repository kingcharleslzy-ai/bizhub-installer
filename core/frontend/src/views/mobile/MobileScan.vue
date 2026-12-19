<script setup lang="ts">
// 手机扫码办事（第四期 4.1，所有者 12-18 拍板题 3A）：查状态、移库、报工、质检，全屏大按钮一步一步走。
// 企业开了扫码直提、本人在账本有这类单的提交权，大字核对后直提；否则存草稿，可交仓管或主管（不推所有者）。
// 没开生产模块的企业不出报工、质检。取码四条路见 useBarcodeScanner；企业码（绑定站点用）和业务码分开，企业码不拿去查账。
// 页面的数：查状态读视图目录 entry.workbench 登记的“可用批次”报表（后端转一手），写单全走 /api/entry/scan/* 的预览→执行→回读。
import { computed, nextTick, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRouter } from 'vue-router'
import { Camera, ClipboardCheck, PackageSearch, ScanLine, Truck, Wrench } from '@lucide/vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiLinkPicker from '@/components/ui/UiLinkPicker.vue'
import {
  entryError, getScanBoot, scanApply, scanLookup, scanPreview,
  type ScanBoot, type ScanLookup, type ScanResult, type ScanSceneKey,
} from '@/api'
import { isEnterpriseCode, useBarcodeScanner } from '@/composables/useBarcodeScanner'
import { hasProductionProfile } from '@/erpnext/production'
import { isEntryOnlyAccount } from '@/stores/auth'

type Action = 'status' | ScanSceneKey
const router = useRouter()
const boot = shallowRef<ScanBoot | null>(null)
const bootError = ref('')
const action = ref<Action | ''>('')
const problem = ref('')
const busy = ref(false)
const manual = ref('')
const manualInput = ref<HTMLInputElement | null>(null)
const photo = ref<HTMLInputElement | null>(null)
const found = shallowRef<ScanLookup | null>(null)
const preview = shallowRef<Record<string, any> | null>(null)
const result = shallowRef<ScanResult | null>(null)
const requestId = ref('')
const assignTo = ref('')

const production = computed(() => hasProductionProfile())
const sceneOf = (key: ScanSceneKey) => boot.value?.scenes.find(scene => scene.key === key)
const actions = computed(() => [
  { key: 'status' as const, label: '查状态', icon: PackageSearch, show: true },
  { key: 'transfer' as const, label: '移库', icon: Truck, show: Boolean(sceneOf('transfer')?.can_create) },
  { key: 'job_card' as const, label: '报工', icon: Wrench, show: production.value && Boolean(sceneOf('job_card')?.can_create) },
  { key: 'quality' as const, label: '质检', icon: ClipboardCheck, show: production.value && Boolean(sceneOf('quality')?.can_create) },
].filter(item => item.show))
const title = computed(() => actions.value.find(item => item.key === action.value)?.label || '扫一扫')
// 直提两样都要：企业开了扫码直提、本人对这类单有提交权（后端提交前还会再问一次账本）。
const canDirect = computed(() => action.value !== 'status' && action.value !== '' && Boolean(boot.value?.direct_submit && sceneOf(action.value)?.can_submit))

// —— 各动作的表 ——
const transfer = reactive({ item_code: '', item_name: '', batch_no: '', uom: '', source: '', target: '', qty: '' })
const job = reactive({ job_card: '', operation: '', employee: '', employee_name: '', from_time: '', to_time: '', completed_qty: '', loss_qty: '', finish: false })
const quality = reactive({ reference_type: '', reference_name: '', item_code: '', batch_no: '', sample_size: '1', status: 'Accepted', remarks: '' })
const readings = ref<{ specification: string; value: string; status: string }[]>([])
const stock = computed(() => found.value?.stock || [])
const num = (value: unknown) => Number(value || 0).toLocaleString('zh-CN', { maximumFractionDigits: 3 })

function nowLocal(offsetMinutes = 0) {
  const at = new Date(Date.now() + offsetMinutes * 60000)
  return new Date(at.getTime() - at.getTimezoneOffset() * 60000).toISOString().slice(0, 16)
}

function newRequest() { requestId.value = crypto.randomUUID ? crypto.randomUUID() : boot.value?.request_id || '' }

function resetForms() {
  Object.assign(transfer, { item_code: '', item_name: '', batch_no: '', uom: '', source: '', target: '', qty: '' })
  Object.assign(job, { job_card: '', operation: '', from_time: nowLocal(-60), to_time: nowLocal(), completed_qty: '', loss_qty: '', finish: false })
  Object.assign(quality, { reference_type: '', reference_name: '', item_code: '', batch_no: '', sample_size: '1', status: 'Accepted', remarks: '' })
  if (boot.value?.employee) Object.assign(job, { employee: boot.value.employee.name, employee_name: boot.value.employee.employee_name || '' })
  readings.value = []
  found.value = null
  preview.value = null
  problem.value = ''
}

function choose(key: Action) {
  action.value = key
  result.value = null
  resetForms()
  newRequest()
  void nextTick(() => manualInput.value?.focus())
}

// —— 取码：认出来按当前动作填到该填的格子 ——
async function onCode(raw: string) {
  const code = raw.trim()
  manual.value = ''
  if (!code) return
  if (isEnterpriseCode(code)) {
    problem.value = '这是企业绑定码，请回手机首页绑定企业；这里只扫货品、批次、仓库和单据上的码'
    return
  }
  problem.value = ''
  busy.value = true
  try {
    const hit = await scanLookup(code)
    preview.value = null
    if (action.value === 'status' || action.value === '') {
      found.value = hit
    } else if (action.value === 'transfer') {
      if (hit.kind === 'warehouse') {
        if (!transfer.source) transfer.source = hit.warehouse || ''
        else transfer.target = hit.warehouse || ''
      } else if (hit.item_code) {
        found.value = hit
        Object.assign(transfer, { item_code: hit.item_code, item_name: hit.item_name || '', batch_no: hit.batch_no || '', uom: hit.uom || '' })
        if (hit.has_batch_no && !hit.batch_no) problem.value = '这件货按批次管，请扫批次码'
        const rows = hit.stock || []
        if (rows.length === 1 && rows[0]) transfer.source = rows[0].warehouse
      } else problem.value = '移库请扫货品、批次或仓库的码'
    } else if (action.value === 'job_card') {
      if (hit.kind === 'document' && hit.doctype === 'Job Card') pickJobCard(hit.name || '', hit.operation || '')
      else if (hit.kind === 'document' && hit.doctype === 'Work Order') {
        found.value = hit
        const cards = hit.job_cards || []
        if (cards.length === 1 && cards[0]) pickJobCard(cards[0].name, cards[0].operation)
        else if (!cards.length) problem.value = '这张工单还没有工序卡，请在电脑端从工单生成'
      } else problem.value = '报工请扫工单或工序卡上的码'
    } else if (action.value === 'quality') {
      if (hit.kind === 'document' && hit.doctype && hit.doctype !== 'Work Order') {
        Object.assign(quality, { reference_type: hit.doctype, reference_name: hit.name || '' })
        if (hit.doctype === 'Job Card' && hit.production_item) quality.item_code = hit.production_item
      } else if (hit.item_code) Object.assign(quality, { item_code: hit.item_code, batch_no: hit.batch_no || quality.batch_no })
      else problem.value = '质检请扫收货单、发货单、库存单、工序卡，或货品、批次的码'
    }
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    busy.value = false
  }
}
const scanner = useBarcodeScanner(text => { void onCode(text) })

function pickJobCard(name: string, operation: string) {
  Object.assign(job, { job_card: name, operation })
}

async function onPhoto(event: Event) {
  const input = event.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (file) await scanner.decodeImage(file)
}

// —— 核对：后端预览，出大字核对条 ——
const ready = computed(() => {
  if (action.value === 'transfer') return Boolean(transfer.item_code && transfer.source && transfer.target && Number(transfer.qty) > 0)
  if (action.value === 'job_card') return Boolean(job.job_card && job.employee && job.from_time && job.to_time)
  if (action.value === 'quality') return Boolean(quality.reference_type && quality.reference_name && quality.item_code && Number(quality.sample_size) > 0)
  return false
})
const apiAction = computed(() => (action.value === 'job_card' ? 'job-card' : action.value) as 'transfer' | 'job-card' | 'quality')
function payload(): Record<string, unknown> {
  if (action.value === 'transfer') {
    const { item_name: _name, uom: _uom, ...rest } = transfer
    return rest
  }
  if (action.value === 'job_card') {
    const { operation: _op, employee_name: _who, ...rest } = job
    return { ...rest, completed_qty: rest.completed_qty || '0', loss_qty: rest.loss_qty || '0' }
  }
  return { ...quality, readings: readings.value.filter(row => row.value) }
}

async function check() {
  problem.value = ''
  busy.value = true
  try {
    preview.value = await scanPreview(apiAction.value, payload())
    if (action.value === 'quality' && !readings.value.length) {
      readings.value = (preview.value.parameters || []).map((row: { specification: string }) => ({ specification: row.specification, value: '', status: 'Accepted' }))
    }
  } catch (error) {
    problem.value = entryError(error).message
  } finally {
    busy.value = false
  }
}

function clearPreview() { preview.value = null }

async function confirm() {
  const view = preview.value
  if (!view) return
  problem.value = ''
  busy.value = true
  try {
    // 断线后再点同一个确认用同一个请求号，后端认回同一张单，不会重复扣库。
    result.value = await scanApply(apiAction.value, {
      ...payload(), request_id: requestId.value, expected_preview_hash: view.preview_hash,
      submit: canDirect.value, assign_to: canDirect.value ? '' : assignTo.value,
    })
    clearPreview()
    newRequest()
  } catch (error) {
    const reason = entryError(error)
    problem.value = reason.message
    if (reason.current) clearPreview()
  } finally {
    busy.value = false
  }
}
const confirmLine = computed(() => {
  const view = preview.value
  if (!view) return ''
  if (action.value === 'transfer') return `从 ${view.source} 移到 ${view.target}：${view.item_name || view.item_code}${view.batch_no ? ` · 批次 ${view.batch_no}` : ''} · ${view.qty} ${view.uom || ''}`
  if (action.value === 'job_card') return `${view.operation} · ${view.log.from_time.slice(5, 16)} 至 ${view.log.to_time.slice(11, 16)} · 完成 ${view.log.completed_qty}${Number(view.loss_qty) ? ` · 损耗 ${view.loss_qty}` : ''}${view.finish ? ' · 本工序做完' : ''}`
  return `${view.item_name || view.item_code}${view.batch_no ? ` · 批次 ${view.batch_no}` : ''} · 抽 ${view.sample_size} · ${view.status === 'Rejected' ? '不合格' : '合格'}`
})
const resultLine = computed(() => {
  const done = result.value
  if (!done) return ''
  const word = done.status === 'recorded' ? '已提交' : done.status === 'logged' ? '已记上' : done.status === 'needs_review' ? '已交，请在电脑端核对' : '已存草稿'
  return `${word}：${done.name}${done.assigned_to ? `，已交 ${boot.value?.supervisors.find(row => row.user === done.assigned_to)?.name || done.assigned_to}` : ''}${done.reason ? `（${done.reason}）` : ''}`
})

watch(() => [transfer.item_code, transfer.source, transfer.target, transfer.qty, job.job_card, job.employee, job.from_time, job.to_time,
  job.completed_qty, job.loss_qty, job.finish, quality.reference_name, quality.item_code, quality.status, quality.sample_size], () => { preview.value = null })

async function loadBoot() {
  bootError.value = ''
  try {
    boot.value = await getScanBoot()
    newRequest()
  } catch (error) {
    bootError.value = entryError(error).message
  }
}
onMounted(loadBoot)
</script>

<template>
  <MobilePage class="m-scan">
    <MobilePageHead :title="title" back @back="action ? (action = '', scanner.stop()) : router.push(isEntryOnlyAccount() ? '/mobile/entry' : '/mobile')" />
    <p v-if="bootError" class="m-scan__error" role="alert">{{ bootError }} <UiButton variant="link" @click="loadBoot">再读一次</UiButton></p>

    <div v-else-if="boot && !action" class="m-scan__actions">
      <button v-for="item in actions" :key="item.key" type="button" class="m-scan__big" @click="choose(item.key)">
        <component :is="item.icon" :size="28" aria-hidden="true" /><span>{{ item.label }}</span>
      </button>
    </div>

    <template v-else-if="boot">
      <!-- 取码：摄像头（自带识别或 jsQR）、拍照识别、扫码枪或手输 -->
      <section class="m-scan__reader">
        <video v-show="scanner.live.value" :ref="el => { scanner.video.value = el as HTMLVideoElement | null }" class="m-scan__video" muted playsinline />
        <div class="m-scan__tools">
          <UiButton v-if="!scanner.live.value" variant="secondary" class="m-scan__tool" @click="scanner.start()"><ScanLine :size="18" aria-hidden="true" />开摄像头</UiButton>
          <UiButton v-else variant="secondary" class="m-scan__tool" @click="scanner.stop()">关摄像头</UiButton>
          <UiButton variant="secondary" class="m-scan__tool" @click="photo?.click()"><Camera :size="18" aria-hidden="true" />拍照识别</UiButton>
        </div>
        <input ref="photo" type="file" accept="image/*" capture="environment" hidden @change="onPhoto" />
        <label class="m-scan__field">扫码枪或手输，回车查
          <input ref="manualInput" v-model="manual" enterkeyhint="search" autocomplete="off" :disabled="busy" @keydown.enter.prevent="onCode(manual)" />
        </label>
        <p v-if="scanner.problem.value" class="m-scan__mute" role="status">{{ scanner.problem.value }}</p>
      </section>
      <p v-if="problem" class="m-scan__error" role="alert">{{ problem }}</p>

      <!-- 查状态 -->
      <MobileSection v-if="action === 'status' && found" :label="found.item_name || found.warehouse || found.name || found.code"
        :aside="found.batch_no ? `批次 ${found.batch_no}` : found.doctype || ''">
        <template v-if="found.stock">
          <MobileRow v-for="row in found.stock" :key="row.warehouse" :title="row.warehouse" :right="`${num(row.qty)} ${found.uom || ''}`" />
          <p v-if="!found.stock.length" class="m-scan__mute">各仓都没有现货</p>
        </template>
        <MobileRow v-else-if="found.kind === 'document'" :title="`${found.doctype} ${found.name}`" :sub="found.operation || found.production_item || ''" :right="String(found.status || '')" />
        <MobileRow v-else-if="found.kind === 'warehouse'" title="仓库" :right="found.warehouse" />
      </MobileSection>

      <!-- 移库 -->
      <MobileSection v-if="action === 'transfer'" label="移库">
        <MobileRow title="货品" :right="transfer.item_name || transfer.item_code || '先扫货品或批次'" :sub="transfer.batch_no ? `批次 ${transfer.batch_no}` : ''" />
        <div v-if="stock.length > 1" class="m-scan__chips">
          <button v-for="row in stock" :key="row.warehouse" type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': transfer.source === row.warehouse }" @click="transfer.source = row.warehouse">
            {{ row.warehouse }} · {{ num(row.qty) }}
          </button>
        </div>
        <div class="m-scan__field">来源仓<UiLinkPicker v-model="transfer.source" doctype="Warehouse" :company="boot.company" :label="transfer.source" aria-label="来源仓" placeholder="扫仓库码或搜仓库" /></div>
        <div class="m-scan__field">目的仓<UiLinkPicker v-model="transfer.target" doctype="Warehouse" :company="boot.company" :label="transfer.target" aria-label="目的仓" placeholder="扫仓库码或搜仓库" /></div>
        <label class="m-scan__field">数量{{ transfer.uom ? `（${transfer.uom}）` : '' }}<input v-model="transfer.qty" inputmode="decimal" /></label>
      </MobileSection>

      <!-- 报工 -->
      <MobileSection v-if="action === 'job_card'" label="报工">
        <MobileRow title="工序卡" :right="job.job_card ? `${job.operation} · ${job.job_card}` : '先扫工单或工序卡'" />
        <div v-if="found?.job_cards && found.job_cards.length > 1" class="m-scan__chips">
          <button v-for="card in found.job_cards" :key="card.name" type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': job.job_card === card.name }" @click="pickJobCard(card.name, card.operation)">
            {{ card.operation }} · {{ num(card.total_completed_qty) }}/{{ num(card.for_quantity) }}
          </button>
        </div>
        <div class="m-scan__field">人员<UiLinkPicker v-model="job.employee" doctype="Employee" :label="job.employee_name" aria-label="人员" placeholder="搜员工" @picked="job.employee_name = $event.label || ''" /></div>
        <label class="m-scan__field">开始<input v-model="job.from_time" type="datetime-local" /></label>
        <label class="m-scan__field">结束<input v-model="job.to_time" type="datetime-local" /></label>
        <div class="m-scan__pair">
          <label class="m-scan__field">完成数<input v-model="job.completed_qty" inputmode="decimal" /></label>
          <label class="m-scan__field">损耗数<input v-model="job.loss_qty" inputmode="decimal" /></label>
        </div>
        <label class="m-scan__check"><input v-model="job.finish" type="checkbox" />这道工序做完了</label>
      </MobileSection>

      <!-- 质检 -->
      <MobileSection v-if="action === 'quality'" label="质检">
        <MobileRow title="参考单" :right="quality.reference_name ? `${quality.reference_type} ${quality.reference_name}` : '先扫收货单、库存单或工序卡'" />
        <div class="m-scan__field">货品<UiLinkPicker v-model="quality.item_code" doctype="Item" :label="quality.item_code" aria-label="货品" placeholder="扫货品码或搜货品" /></div>
        <label class="m-scan__field">批次<input v-model="quality.batch_no" /></label>
        <label class="m-scan__field">抽样数<input v-model="quality.sample_size" inputmode="decimal" /></label>
        <div class="m-scan__chips" role="radiogroup" aria-label="判定">
          <button type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': quality.status === 'Accepted' }" role="radio" :aria-checked="quality.status === 'Accepted'" @click="quality.status = 'Accepted'">合格</button>
          <button type="button" class="m-scan__chip" :class="{ 'm-scan__chip--on': quality.status === 'Rejected' }" role="radio" :aria-checked="quality.status === 'Rejected'" @click="quality.status = 'Rejected'">不合格</button>
        </div>
        <label v-for="row in readings" :key="row.specification" class="m-scan__field">{{ row.specification }}<input v-model="row.value" /></label>
        <label class="m-scan__field">备注<input v-model="quality.remarks" maxlength="500" /></label>
      </MobileSection>

      <!-- 大字核对条：人点确认才交 -->
      <section v-if="preview" class="m-scan__confirm" aria-live="polite">
        <p class="m-scan__confirm-line">{{ confirmLine }}</p>
        <p v-if="preview.impact" class="m-scan__mute">{{ preview.impact }}</p>
        <p v-if="preview.already" class="m-scan__mute">这一条已经记过，确认只会认回原来那条</p>
        <p v-for="text in preview.blockers" :key="text" class="m-scan__error" role="alert">{{ text }}</p>
        <label v-if="!canDirect && boot.supervisors.length" class="m-scan__field">交给谁（可不选）
          <select v-model="assignTo"><option value="">先不交</option><option v-for="row in boot.supervisors" :key="row.user" :value="row.user">{{ row.name }}</option></select>
        </label>
        <p class="m-scan__mute">{{ canDirect ? '你有提交权，确认后直接提交' : '确认后存成草稿，由有提交权的人提交' }}</p>
      </section>
      <p v-if="resultLine" class="m-scan__done" role="status">{{ resultLine }}</p>

      <div v-if="action !== 'status'" class="m-scan__dock">
        <UiButton v-if="!preview" variant="primary" class="m-scan__go" :disabled="busy || !ready" @click="check">{{ busy ? '正在核对…' : '核对' }}</UiButton>
        <UiButton v-else variant="primary" class="m-scan__go" :disabled="busy || preview.blockers?.length" @click="confirm">
          {{ busy ? '正在办理…' : canDirect ? '确认提交' : '存草稿' }}
        </UiButton>
      </div>
    </template>
    <p v-else class="m-scan__mute">正在读取…</p>
  </MobilePage>
</template>

<style scoped>
.m-scan { display: grid; align-content: start; gap: 12px; padding: 0 16px var(--m-tail); }
.m-scan__actions { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 12px; }
.m-scan__big { display: grid; justify-items: center; align-content: center; gap: 8px; min-height: 120px; border: 0; border-radius: 18px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 20px; font-weight: var(--ds-weight-medium); }
.m-scan__big:active { background: var(--ds-selected); }
.m-scan__reader { display: grid; gap: 10px; padding: 14px; border-radius: 18px; background: var(--ds-card); }
.m-scan__video { width: 100%; max-height: 40vh; border-radius: 12px; background: #000; object-fit: cover; }
.m-scan__tools { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.m-scan__tool { min-height: 48px; }
.m-scan__field { display: grid; gap: 4px; padding: 6px 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-scan input:not([type='file']):not([type='checkbox']), .m-scan select {
  box-sizing: border-box; width: 100%; min-height: 44px; padding: 8px 12px; border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px;
}
.m-scan :deep(.entry-picker [data-slot='trigger']) { min-height: 44px; border-radius: var(--ds-radius); }
.m-scan :deep(.entry-picker [data-slot='input']) { font-size: 16px; }
.m-scan__pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
.m-scan__check { display: flex; align-items: center; gap: 8px; min-height: 44px; color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-scan__check input { width: 22px; height: 22px; }
.m-scan__chips { display: flex; flex-wrap: wrap; gap: 8px; padding: 6px 0; }
.m-scan__chip { min-height: 44px; padding: 0 14px; border: 1px solid var(--ds-line-strong); border-radius: 22px; background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.m-scan__chip--on { border-color: var(--ds-text); background: var(--ds-selected); font-weight: var(--ds-weight-medium); }
.m-scan__confirm { display: grid; gap: 8px; padding: 16px; border: 2px solid var(--ds-text); border-radius: 18px; background: var(--ds-card); }
.m-scan__confirm-line { margin: 0; color: var(--ds-text); font-size: 22px; font-weight: var(--ds-weight-strong); line-height: 1.4; overflow-wrap: anywhere; }
.m-scan__done { margin: 0; padding: 12px 14px; border-radius: 14px; background: var(--ds-success-bg); color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-scan__mute { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-scan__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.m-scan__dock { position: sticky; bottom: 0; padding: 8px 0 var(--m-clear); background: linear-gradient(transparent, var(--ds-bg) 30%); }
.m-scan__go { width: 100%; min-height: 56px; font-size: 18px; }
</style>
