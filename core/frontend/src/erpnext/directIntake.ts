// “投一张”直投（Wave 1，接 #4279 的正式收件口）：本人登录把原件（图片、PDF、XML、OFD、表格、录音）交给读单，
// 回执只说“已收到，等待读单”和收件编号，绝不说成已入库、已记账。
// 同一次投递认同一个请求号：网断了、没拿到回执点“重试”时复用原请求号，后端按“本人＋请求号”认出是同一批，不会重投；
// 换了文件才换新请求号。读单给出的逐行收发退建议，先预演（看原单已收、剩余可收或可退），本人改好数量再带预演指纹确认。
import * as profilePage from '@bizhub-desktop-profile/pageConfig'
import { computed, ref, shallowRef } from 'vue'
import {
  applyFulfillment, getSubmission, previewFulfillment, recallSubmission, submitOriginals,
  type FulfillmentMovement, type SubmissionDetail, type SubmissionReceipt,
} from '@/api'
import { isAuthenticated } from '@/stores/auth'
import { erpnextBoot, onErpnextSessionReset } from './session'

// 收件口只在通用档案的后端开着（走微信群和邮件收件的企业档案，后端回“未启用通用收件”）。
// 企业档案在自己的页面配置里写 DIRECT_INTAKE_CONFIG = { enabled: true } 才出入口；没写的档案不出，免得给一个点了必错的按钮。
const declared = Reflect.get(profilePage, 'DIRECT_INTAKE_CONFIG') as { enabled?: boolean } | undefined
export const DIRECT_INTAKE_DECLARED = declared?.enabled === true
// 投原件要用本人账号在账本里存附件：没有页面写账资格的只读账号不出入口（否则选完文件才被后端拒）。
// 投原件不是记账，手机上也能投；读单建议的逐行收发退确认才是记账，归页面写账门禁管（手机只看不改）。
export const canDirectIntake = computed(() => DIRECT_INTAKE_DECLARED && isAuthenticated()
  && Boolean(erpnextBoot.value?.default_company) && Boolean(erpnextBoot.value?.bizhub_page_write))

// 和后端收件口同一份限额与格式（message_store.submit_originals、erpnext_attachments.MAX_*）。
export const INTAKE_MAX_FILES = 10
export const INTAKE_MAX_FILE_BYTES = 10 * 1024 * 1024
export const INTAKE_MAX_TOTAL_BYTES = 12 * 1024 * 1024
export const INTAKE_EXTENSIONS = ['.jpg', '.jpeg', '.png', '.webp', '.heic', '.gif', '.bmp', '.tif', '.tiff',
  '.pdf', '.xml', '.ofd', '.xls', '.xlsx', '.csv', '.wav'] as const
export const INTAKE_ACCEPT = ['image/*', ...INTAKE_EXTENSIONS].join(',')

function newRequestId(): string {
  const bytes = new Uint8Array(16)
  crypto.getRandomValues(bytes)
  return `web-${[...bytes].map((byte) => byte.toString(16).padStart(2, '0')).join('')}`
}

const extensionOf = (name: string) => (name.match(/\.[^.]+$/)?.[0] || '').toLowerCase()

/** 挑出不能投的文件，说清是哪一件、为什么。 */
export function intakeProblem(files: File[]): string {
  if (!files.length) return ''
  if (files.length > INTAKE_MAX_FILES) return `一次最多 ${INTAKE_MAX_FILES} 件，这次选了 ${files.length} 件`
  const bad = files.find((file) => !(INTAKE_EXTENSIONS as readonly string[]).includes(extensionOf(file.name)))
  if (bad) return `“${bad.name}”的格式收不了：只收图片、PDF、XML、OFD、表格和 wav 录音`
  const big = files.find((file) => file.size > INTAKE_MAX_FILE_BYTES || !file.size)
  if (big) return big.size ? `“${big.name}”超过 10 MB` : `“${big.name}”是空文件`
  const total = files.reduce((sum, file) => sum + file.size, 0)
  if (total > INTAKE_MAX_TOTAL_BYTES) return '这一批合计超过 12 MB，请分两次投'
  return ''
}

export type IntakePhase = 'idle' | 'sending' | 'received' | 'failed' | 'recalling' | 'recalled'

function failureText(error: any, fallback: string) {
  const detail = error?.response?.data?.detail
  const text = typeof detail === 'string' ? detail : detail?.message
  if (text) return String(text)
  if (!error?.response) return `${fallback}：网络没连上，点“重试”会用同一个请求号再交一次，不会重投`
  return fallback
}

// 这一次投递的状态整页共用一份：关掉抽屉再打开（电脑侧栏、手机底部抽屉都一样）还是同一批、同一个请求号和回执，
// 不会因为关了面板丢掉请求号、重开后按新一批再投；换账号或退出时清掉。
const files = shallowRef<File[]>([])
const note = ref('')
const requestId = ref('')
const phase = ref<IntakePhase>('idle')
const receipt = shallowRef<SubmissionReceipt | null>(null)
const error = ref('')
const problem = computed(() => intakeProblem(files.value))
const busy = computed(() => phase.value === 'sending' || phase.value === 'recalling')

export function useDirectIntake() {

  function choose(list: File[]) {
    if (busy.value) return
    files.value = list
    // 换了文件就是新的一次投递；没换文件的重试一直沿用原请求号。
    requestId.value = ''
    receipt.value = null
    phase.value = 'idle'
    error.value = ''
  }
  function add(list: File[]) { choose([...files.value, ...list]) }
  function remove(index: number) { choose(files.value.filter((_, at) => at !== index)) }

  async function submit() {
    if (busy.value || !files.value.length || problem.value || phase.value === 'received' || phase.value === 'recalled') return
    if (!requestId.value) requestId.value = newRequestId()
    phase.value = 'sending'
    error.value = ''
    const form = new FormData()
    form.append('request_id', requestId.value)
    if (note.value.trim()) form.append('note', note.value.trim())
    for (const file of files.value) form.append('files', file, file.name)
    try {
      receipt.value = (await submitOriginals(form)).data
      phase.value = receipt.value.media_status === 'recalled' ? 'recalled' : 'received'
    } catch (failure) {
      error.value = failureText(failure, '这次没交上')
      phase.value = 'failed'
    }
  }

  async function recall() {
    if (busy.value || !requestId.value || phase.value !== 'received') return
    phase.value = 'recalling'
    error.value = ''
    try {
      receipt.value = (await recallSubmission(requestId.value)).data
      phase.value = receipt.value.media_status === 'recalled' ? 'recalled' : 'received'
    } catch (failure) {
      error.value = failureText(failure, '这次没撤回')
      phase.value = 'received'
    }
  }

  function reset() {
    if (busy.value) return
    files.value = []
    note.value = ''
    requestId.value = ''
    receipt.value = null
    phase.value = 'idle'
    error.value = ''
  }

  return { files, note, requestId, phase, receipt, error, problem, busy, choose, add, remove, submit, recall, reset }
}

onErpnextSessionReset(() => {
  files.value = []
  note.value = ''
  requestId.value = ''
  receipt.value = null
  phase.value = 'idle'
  error.value = ''
})

/** 回执上的“下一步”：后端原话（等待读单、待启用读单、请用原请求号补投、已撤回、查看处理结果）。 */
export function receiptHeadline(receipt: SubmissionReceipt | null): string {
  if (!receipt) return ''
  if (receipt.media_status === 'recalled') return '已撤回'
  if (receipt.media_status !== 'ready') return '原件没收齐'
  return '已收到，等待读单'
}

// ---- 收件详情和逐行收发退 ----
export const MOVEMENT_LABELS: Record<string, string> = {
  purchase_receipt: '采购收货', delivery: '销售发货', sales_return: '销售退货', allowance: '销售折让',
}
export const SUBMISSION_STATUS_LABELS: Record<string, string> = {
  pending: '没读完', agent_pending: '等待读单', pending_review: '等你确认', recalled: '已撤回', recalled_review: '已撤回',
}

export function useSubmissionDetail() {
  const detail = shallowRef<SubmissionDetail | null>(null)
  const loading = ref(false)
  const error = ref('')
  async function load(receipt: number) {
    loading.value = true
    error.value = ''
    try {
      detail.value = (await getSubmission(receipt)).data
    } catch (failure) {
      error.value = failureText(failure, '收件详情没读到')
    } finally {
      loading.value = false
    }
  }
  return { detail, loading, error, load }
}

export interface MovementPreviewLine {
  line: string
  item_code: string
  uom: string
  ordered?: string
  available?: string
  remaining?: string
  qty: string
  rejected_qty?: string
  warehouse?: string | null
  rate?: string
  amount?: string
}
export interface MovementPreview {
  status: 'preview' | 'recorded'
  doctype?: string
  original?: string
  document?: string
  party?: string
  currency?: string
  lines?: MovementPreviewLine[]
  taxes?: string
  total?: string
  preview_hash?: string
  movement?: FulfillmentMovement
}
export interface MovementResult { status: 'recorded'; document: string; doctype: string; evidence: string; already_recorded: boolean }

/** 一份建议的预演和确认：改数量后必须重新预演，确认时带回预演指纹，原单或余量变了后端会退回重核。 */
export function useMovementConfirm() {
  const preview = shallowRef<MovementPreview | null>(null)
  const result = shallowRef<MovementResult | null>(null)
  const busy = ref<'' | 'preview' | 'apply'>('')
  const error = ref('')
  // 每次改数量或重新预演都换一代：晚回来的旧预演不再点亮确认（否则会显示新数量配旧指纹）。
  let generation = 0
  async function runPreview(receipt: number, movement: FulfillmentMovement) {
    const mine = ++generation
    busy.value = 'preview'
    error.value = ''
    result.value = null
    preview.value = null
    try {
      const data = (await previewFulfillment({ receipt, movement })).data as MovementPreview
      if (mine === generation) preview.value = data
    } catch (failure) {
      if (mine === generation) error.value = failureText(failure, '预演没办成')
    } finally {
      if (mine === generation) busy.value = ''
    }
  }
  async function apply(receipt: number, movement: FulfillmentMovement) {
    const hash = preview.value?.preview_hash
    if (!hash || preview.value?.status !== 'preview') return
    busy.value = 'apply'
    error.value = ''
    try {
      result.value = (await applyFulfillment({ receipt, movement, expected_preview_hash: hash })).data as MovementResult
    } catch (failure: any) {
      // 没确认成就作废这次预演指纹（原单或余量变了、网络断了都一样），必须重新预演才能再确认。
      const current = failure?.response?.data?.detail?.current
      preview.value = current ? { ...current, preview_hash: undefined } : preview.value && { ...preview.value, preview_hash: undefined }
      error.value = failureText(failure, '这次没确认成')
    } finally {
      busy.value = ''
    }
  }
  function clear() { generation += 1; busy.value = busy.value === 'preview' ? '' : busy.value; preview.value = null; result.value = null; error.value = '' }
  return { preview, result, busy, error, runPreview, apply, clear }
}
