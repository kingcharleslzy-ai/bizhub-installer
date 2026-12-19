// 员工手动录入（事项 #220）的账本读法：电脑录入工作台和手机录入页共用。
// 这里的读数都是“办事前核候选、可选项”（页面取数合同的实时例外，见仓库 AGENTS“单据与页面”）：往来方和货品搜索、
// 往来方默认、扫码、合计预览、常用货品、未发完订单，都用本人会话按 ERPNext 官方方法现取，权限由 ERPNext 按本人角色判。
// 左栏“我的草稿 / 待入账”两张单子按视图目录 entry.workbench 登记的来源读（backend/modules/entry/view_catalog_entries.py）。
import { call } from 'frappe-ui'
import { onScopeDispose, ref, watch, type Ref } from 'vue'
import api, { getEntryItemDetails, type EntryBoot, type EntryScene } from '@/api'
import { siteToday } from './documents'

export type LinkOption = { value: string; description?: string; label?: string }

export interface EntryLine {
  key: string
  item_code: string
  item_name: string
  qty: number
  rate: number
  uom: string
  warehouse: string
  batch_no?: string
  sellable_qty?: number | null
  /** 粘贴多行没唯一对上的：原文和候选，页面标黄给下拉。 */
  raw?: string
  candidates?: LinkOption[]
  /** 扫码累加的那一行闪一下。 */
  flash?: number
  /** AI 预填的这一行对上主档的程度：绿=唯一对上，黄=有几个候选，红=没对上。人一改就去掉标记。 */
  ai?: 'green' | 'yellow' | 'red'
  /** 人动过这一行（改货品、数量、单价）：再预填也不覆盖。 */
  touched?: boolean
  /** 这一行来自预填的哪一行原文：再预填同一张单据时据此认出“人已接手的行”，不重复加（原文栏会在选定货品后清掉，这个不清）。 */
  from?: string
}

let lineSeq = 0
export const newLine = (patch: Partial<EntryLine> = {}): EntryLine => ({
  key: `l${Date.now().toString(36)}${(lineSeq++).toString(36)}`,
  item_code: '', item_name: '', qty: 1, rate: 0, uom: '', warehouse: '', ...patch,
})

export const isOrderScene = (scene?: EntryScene | null) => scene?.key === 'sales_order' || scene?.key === 'purchase_order'
export const partyLabel = (scene?: EntryScene | null) => (scene?.party === 'supplier' ? '供应商' : '客户')
export const dateField = (doctype: string) => (doctype === 'Sales Order' ? 'delivery_date' : 'schedule_date')
export const dateLabel = (doctype: string) => (doctype === 'Sales Order' ? '交期' : '到货日期')

/** 往来方、货品搜索：官方 search_link，只列在用的（货品只列能记库存的，订单入账前预检同一口径）。 */
export const linkTargets = ['Customer', 'Supplier', 'Item', 'Warehouse', 'Item Group', 'UOM', 'Employee'] as const
export type LinkTarget = typeof linkTargets[number]
export async function searchLink(doctype: LinkTarget, txt: string, company?: string, stockOnly = true): Promise<LinkOption[]> {
  if (!linkTargets.includes(doctype) || (doctype === 'Warehouse' && !company)) return []
  const filters: Record<string, unknown> = doctype === 'Item' ? { disabled: 0, ...(stockOnly && { is_stock_item: 1 }), has_variants: 0 }
    : doctype === 'Warehouse' ? { is_group: 0, disabled: 0, company }
    : doctype === 'Item Group' ? { is_group: 0 }
    : doctype === 'UOM' ? { enabled: 1 }
    : doctype === 'Employee' ? { status: 'Active' }
    : { disabled: 0 }
  const rows = await call<LinkOption[]>('frappe.desk.search.search_link', { doctype, txt, filters, page_length: 10 })
  return Array.isArray(rows) ? rows : []
}

/** 选往来方带默认：价目表、币种（官方 get_party_details）。不拆税的企业不带税表。 */
export async function partyDefaults(scene: EntryScene, party: string, company: string) {
  const details = await call<Record<string, any>>('erpnext.accounts.party.get_party_details', {
    party, party_type: scene.party === 'supplier' ? 'Supplier' : 'Customer', company, doctype: scene.doctype,
    posting_date: siteToday(),
  })
  return {
    price_list: String(details?.selling_price_list || details?.buying_price_list || ''),
    currency: String(details?.currency || ''),
    party_name: String(details?.customer_name || details?.supplier_name || ''),
  }
}

/** 选货品带价、单位、仓库、可卖余量：后端转一手（官方取价，去掉进价和估价）。 */
export async function itemDefaults(scene: EntryScene, line: EntryLine, party: string, price_list: string, currency: string) {
  const details = await getEntryItemDetails({
    doctype: scene.doctype, item_code: line.item_code, party, qty: line.qty || 1,
    ...(line.uom ? { uom: line.uom } : {}), ...(line.warehouse ? { warehouse: line.warehouse } : {}),
    ...(price_list ? { price_list } : {}), ...(currency ? { currency } : {}),
  })
  line.item_name = String(details.item_name || line.item_name || line.item_code)
  line.uom = String(details.uom || details.stock_uom || line.uom || '')
  line.warehouse = String(details.warehouse || line.warehouse || '')
  // ERPNext 取价回 rate 0、价目表价在 price_list_rate；0 要退到价目表价，不能当成有价。
  if (!line.rate) line.rate = Number(details.rate || details.price_list_rate || 0) || 0
  line.sellable_qty = details.sellable_qty ?? null
  return details
}

/** 扫码：官方 scan_barcode，认条码、批号、序列号。 */
export async function scanBarcode(value: string) {
  const found = await call<Record<string, any>>('erpnext.stock.utils.scan_barcode', { search_value: value })
  return found && found.item_code ? { item_code: String(found.item_code), batch_no: found.batch_no ? String(found.batch_no) : '',
    uom: found.uom ? String(found.uom) : '' } : null
}

/** 扫码累加：同品同批同仓再扫就数量 +1；回这一行（新加的或累加的）。 */
export function accumulateScan(lines: EntryLine[], hit: { item_code: string; batch_no: string; uom: string }) {
  const same = lines.find(line => line.item_code === hit.item_code && (line.batch_no || '') === hit.batch_no)
  if (same) {
    same.qty = Number(same.qty || 0) + 1
    same.flash = Date.now()
    return { line: same, added: false }
  }
  const blank = lines.find(line => !line.item_code)
  const line = blank || newLine()
  Object.assign(line, { item_code: hit.item_code, batch_no: hit.batch_no, uom: hit.uom, qty: 1, flash: Date.now() })
  if (!blank) lines.push(line)
  return { line, added: true }
}

/** 粘贴多行（表格复制，制表符分列：货品、数量、单价）：逐行官方搜索对齐，唯一命中填好，多候选标黄。 */
export async function pasteRows(text: string): Promise<EntryLine[]> {
  const rows = text.split(/\r?\n/).map(row => row.split('\t').map(cell => cell.trim())).filter(cells => cells[0])
  return Promise.all(rows.slice(0, 200).map(async ([name = '', qty = '', rate = '']) => {
    const options = await searchLink('Item', name).catch(() => [])
    const exact = options.filter(option => option.value === name || option.description === name)
    const pick = exact.length === 1 ? exact[0] : options.length === 1 ? options[0] : null
    const quantity = Number(qty.replace(/,/g, ''))
    const price = Number(rate.replace(/,/g, ''))
    return newLine({
      item_code: pick?.value || '', item_name: pick ? String(pick.description || pick.value) : '',
      qty: quantity > 0 ? quantity : 1, rate: price >= 0 && rate ? price : 0,
      ...(pick ? {} : { raw: name, candidates: options }),
    })
  }))
}

/** 常用货品三级回退：本人可见的同往来方近 90 天 → 本人可见的全部近 90 天 → 最近启用的货品。只取编码品名，不取价。 */
export async function frequentItems(scene: EntryScene, party: string, limit = 8): Promise<LinkOption[]> {
  const child = scene.doctype === 'Sales Order' ? 'Sales Order Item' : scene.doctype === 'Purchase Order' ? 'Purchase Order Item'
    : scene.doctype === 'Delivery Note' ? 'Delivery Note Item' : 'Purchase Receipt Item'
  const day = scene.doctype.endsWith('Order') ? 'transaction_date' : 'posting_date'
  const since = new Date(`${siteToday()}T00:00:00Z`)
  since.setUTCDate(since.getUTCDate() - 89)
  const read = async (byParty: boolean) => {
    const filters: unknown[][] = [[day, '>=', since.toISOString().slice(0, 10)], ['docstatus', '<', 2]]
    if (byParty) filters.push([scene.party, '=', party])
    const rows = await call<{ item_code: string; item_name: string }[]>('frappe.client.get_list', {
      doctype: scene.doctype, filters, limit_page_length: 300, order_by: `${day} desc`,
      fields: [`\`tab${child}\`.item_code as item_code`, `\`tab${child}\`.item_name as item_name`],
    }).catch(() => [])
    const counts = new Map<string, { value: string; description: string; n: number }>()
    for (const row of Array.isArray(rows) ? rows : []) {
      if (!row.item_code) continue
      const hit = counts.get(row.item_code) || { value: row.item_code, description: row.item_name || row.item_code, n: 0 }
      hit.n++
      counts.set(row.item_code, hit)
    }
    return [...counts.values()].sort((a, b) => b.n - a.n).slice(0, limit).map(({ value, description }) => ({ value, description }))
  }
  if (party) {
    const mine = await read(true)
    if (mine.length) return mine
  }
  const all = await read(false)
  if (all.length) return all
  const recent = await call<{ name: string; item_name: string }[]>('frappe.client.get_list', {
    doctype: 'Item', fields: ['name', 'item_name'], filters: [['disabled', '=', 0], ['is_stock_item', '=', 1], ['has_variants', '=', 0]],
    order_by: 'creation desc', limit_page_length: limit,
  }).catch(() => [])
  return (Array.isArray(recent) ? recent : []).map(row => ({ value: row.name, description: row.item_name || row.name }))
}

/** 复制上一张：本人最近一张同类订单，只抄业务栏（往来方、货品、数量、单价、单位、仓库），不抄单号、来源键、状态。
 *  不用官方复制接口：它会把不该复制的栏一并抄过来（第零期核对）。 */
export async function copyLastOrder(scene: EntryScene, user: string) {
  const rows = await call<{ name: string }[]>('frappe.client.get_list', {
    doctype: scene.doctype, filters: [['owner', '=', user], ['docstatus', '<', 2]], fields: ['name'],
    order_by: 'creation desc', limit_page_length: 1,
  })
  const name = Array.isArray(rows) ? rows[0]?.name : ''
  if (!name) return null
  const doc = await call<Record<string, any>>('frappe.client.get', { doctype: scene.doctype, name })
  return {
    party: String(doc[scene.party] || ''), party_name: String(doc[`${scene.party}_name`] || ''),
    lines: (doc.items || []).map((row: Record<string, any>) => newLine({
      item_code: row.item_code, item_name: row.item_name, qty: Number(row.qty) || 1, rate: Number(row.rate) || 0,
      uom: row.uom || '', warehouse: row.warehouse || '',
    })),
  }
}

export interface OpenOrder { name: string; party: string; party_name: string; date: string; percent: number }
export interface OrderLine { line: string; item_code: string; item_name: string; uom: string; warehouse: string; ordered: number; done: number; left: number; qty: number; batch_no: string }

/** 选未发完（未收完）的订单：已提交、没关、没办完的。 */
export async function openOrders(scene: EntryScene, txt = '', start = 0): Promise<OpenOrder[]> {
  const delivery = scene.key === 'delivery'
  const doctype = delivery ? 'Sales Order' : 'Purchase Order'
  const progress = delivery ? 'per_delivered' : 'per_received'
  const filters: unknown[][] = [['docstatus', '=', 1], [progress, '<', 100], ['status', 'not in', ['Closed', 'On Hold', 'Completed']]]
  if (txt) filters.push([delivery ? 'customer_name' : 'supplier_name', 'like', `%${txt}%`])
  const rows = await call<Record<string, any>[]>('frappe.client.get_list', {
    doctype, filters, limit_start: start, limit_page_length: ORDER_PAGE + 1, order_by: 'transaction_date desc, name desc',
    fields: ['name', scene.party, `${scene.party}_name`, 'transaction_date', progress],
  })
  if (!Array.isArray(rows)) throw new Error('订单列表读取失败')
  return rows.map(row => ({
    name: row.name, party: row[scene.party], party_name: row[`${scene.party}_name`] || row[scene.party],
    date: row.transaction_date, percent: Number(row[progress]) || 0,
  }))
}

const ORDER_PAGE = 50
export function useOpenOrders(scene: Readonly<Ref<EntryScene | null>>) {
  const orders = ref<OpenOrder[]>([])
  const orderSearch = ref('')
  const orderLoading = ref(false)
  const orderError = ref(false)
  const hasMore = ref(false)
  let timer = 0
  let sequence = 0
  async function loadOrders(append = false) {
    window.clearTimeout(timer)
    const current = scene.value
    if (!current || isOrderScene(current)) return
    const request = ++sequence
    orderError.value = false
    orderLoading.value = true
    if (!append) orders.value = []
    try {
      const page = await openOrders(current, orderSearch.value.trim(), orders.value.length)
      if (request !== sequence || current !== scene.value) return
      hasMore.value = page.length > ORDER_PAGE
      orders.value.push(...page.slice(0, ORDER_PAGE))
    } catch {
      if (request === sequence) orderError.value = true
    } finally {
      if (request === sequence) orderLoading.value = false
    }
  }
  watch(orderSearch, () => {
    ++sequence
    orders.value = []
    orderLoading.value = true
    window.clearTimeout(timer)
    timer = window.setTimeout(loadOrders, 250)
  })
  onScopeDispose(() => { ++sequence; window.clearTimeout(timer) })
  return { orders, orderSearch, orderLoading, orderError, hasMore, loadOrders }
}

/** 订单逐行余量：订购数 − 已发（已收）。 */
export async function orderLines(scene: EntryScene, name: string): Promise<OrderLine[]> {
  const delivery = scene.key === 'delivery'
  const doc = await call<Record<string, any>>('frappe.client.get', { doctype: delivery ? 'Sales Order' : 'Purchase Order', name })
  return (doc.items || []).map((row: Record<string, any>) => {
    const ordered = Number(row.qty) || 0
    const done = Number(delivery ? row.delivered_qty : row.received_qty) || 0
    return { line: row.name, item_code: row.item_code, item_name: row.item_name || row.item_code, uom: row.uom || '',
      warehouse: row.warehouse || '', ordered, done, left: Math.max(ordered - done, 0), qty: 0, batch_no: '' }
  }).filter((row: OrderLine) => row.left > 0)
}

/** 拍照：超过 4MB 或长边超过 2400 像素，用浏览器自带画布缩到长边 2400 像素再传（JPEG），不引第三方压缩库。 */
export async function downscaleImage(file: File, limitBytes = 4 * 1024 * 1024, edge = 2400): Promise<Blob> {
  if (!file.type.startsWith('image/')) return file
  let bitmap: ImageBitmap
  try {
    bitmap = await createImageBitmap(file)
  } catch {
    return file
  }
  if (file.size <= limitBytes && Math.max(bitmap.width, bitmap.height) <= edge) {
    bitmap.close()
    return file
  }
  const scale = Math.min(1, edge / Math.max(bitmap.width, bitmap.height))
  const canvas = document.createElement('canvas')
  canvas.width = Math.round(bitmap.width * scale)
  canvas.height = Math.round(bitmap.height * scale)
  canvas.getContext('2d')?.drawImage(bitmap, 0, 0, canvas.width, canvas.height)
  bitmap.close()
  return new Promise((resolve) => canvas.toBlob(blob => resolve(blob || file), 'image/jpeg', 0.85))
}

/** 原件挂到草稿：官方上传（私有附件），挂在这张单上。 */
export async function attachOriginal(doctype: string, name: string, blob: Blob, filename: string) {
  const form = new FormData()
  form.append('file', blob, filename)
  form.append('is_private', '1')
  form.append('doctype', doctype)
  form.append('docname', name)
  const response = await fetch('/api/method/upload_file', {
    method: 'POST', credentials: 'include', body: form,
    headers: window.csrf_token ? { 'X-Frappe-CSRF-Token': window.csrf_token } : {},
  })
  if (!response.ok) throw new Error('原件没传上，请再试一次')
}

/** 输入法正在拼字时不响应快捷键（isComposing 或 keyCode 229）。 */
export const composing = (event: KeyboardEvent) => event.isComposing || event.keyCode === 229

// —— 第二期（事项 #225）：快速预填、报销 ——

export interface EntryBootExtras {
  /** model：拍照、语音、贴文字能不能调模型识别（不能就不出这些入口）；数电票、表格不靠模型，总能预填。 */
  prefill?: { model: boolean; rate_limit: number }
  /** 本站语音开了、配了识别钥匙。 */
  voice?: boolean
  /** 本站能在录入页交报销（装了人事模块的站走官方报销单）。 */
  expense?: boolean
}
export type EntryBootFull = EntryBoot & EntryBootExtras

export type PrefillState = 'green' | 'yellow' | 'red' | 'text'
export interface PrefillMatch { text: string; value: string; label: string; state: PrefillState; candidates: { value: string; label: string }[] }
export interface PrefillLine extends PrefillMatch { qty: number | null; rate: number | null; rate_source: string; uom: string; unit_text: string; item_name?: string; sellable_qty?: number | null }
export interface PrefillResult {
  status: 'ok' | 'manual'; source: 'einvoice' | 'table' | 'model'; message: string; elapsed_ms: number
  party?: PrefillMatch; date?: string; amount?: number | null; remark?: string; lines?: PrefillLine[]
}

/** 能预填的文件：照片、数电票（XML、OFD）、表格（CSV、Excel）。 */
export const PREFILL_ACCEPT = 'image/*,.xml,.ofd,.csv,.xlsx'
export const isZeroModelFile = (name: string) => /\.(xml|ofd|csv|xlsx|tsv)$/i.test(name)

/** 一次快速预填（后端 /api/entry/prefill，每人每分钟 6 次；不写账本）。 */
export async function entryPrefill(scene: 'sales_order' | 'purchase_order' | 'expense', input: { text?: string; file?: Blob; name?: string }) {
  const form = new FormData()
  form.append('scene', scene)
  if (input.text) form.append('text', input.text)
  if (input.file) form.append('file', input.file, input.name || 'photo.jpg')
  const response = await api.post<PrefillResult>('/api/entry/prefill', form, { timeout: 20000 })
  return response.data
}

/** 交报销：只生成审批人的待办，不记账（后端 /api/entry/expense）。 */
export async function submitEntryExpense(data: { request_id: string; amount: string; reason: string; approver: string; posting_date?: string; payee?: string }) {
  const response = await api.post<{ status: string; todo: string; claim_ref: string; approver: string }>('/api/entry/expense', data, { timeout: 60000 })
  return response.data
}

/** 把预填结果并进明细：人动过的行一行不动；之前 AI 填的、人没碰过的行和空行换成这次的结果。 */
export function mergePrefillLines(lines: EntryLine[], result: PrefillLine[]): EntryLine[] {
  const kept = lines.filter(line => line.touched || (line.item_code && !line.ai))
  // 同一张单据再预填一次：人改过的那行以人的为准，同一原文行不再重复加。
  const edited = kept.filter(line => line.from).map(line => line.from)
  const fresh = result.filter((row) => {
    const at = edited.indexOf(row.text)
    if (at < 0) return true
    edited.splice(at, 1)
    return false
  }).map(row => newLine({
    item_code: row.state === 'green' ? row.value : '',
    item_name: row.state === 'green' ? String(row.item_name || row.label || row.value) : '',
    qty: row.qty && row.qty > 0 ? row.qty : 1,
    rate: row.rate ?? 0,
    uom: row.uom || '',
    sellable_qty: row.sellable_qty ?? null,
    raw: row.text,
    from: row.text,
    ai: row.state === 'green' ? 'green' : row.state === 'yellow' ? 'yellow' : 'red',
    ...(row.state === 'yellow' ? { candidates: row.candidates.map(option => ({ value: option.value, description: option.label })) } : {}),
  }))
  return [...kept, ...fresh]
}
