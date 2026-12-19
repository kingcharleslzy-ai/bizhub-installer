// 页面说事（所有者 11-17 定）：每种单据一个说法模板，登记在这一处，所有页面共用；企业要换说法只改这里。
// 模板拿 ERPNext 原样字段直接拼一句“办了什么事”，不是把数据翻成老格式。
// 内部单号（ACC-SINV-…、ACC-PAY-…）只在程序里当钥匙（点开、读详情），不上页面。
// 单据说法模板只有这一份（原 ERPNext 网页版那份已随换版清理删掉）。
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { humanRemarks, sayDay } from './documents'
import { sayUom } from '@/utils/salesDisplay'
import { PRIVACY_MASK_TEXT, maskMoneyText, privacyLocked } from '@/privacyMask'

const money2 = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const plain = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2 })

/** 表格和右边的数：两位小数，千分位，负数用“−”。 */
export function money(value: number | null | undefined): string {
  return maskMoneyText(money2.format(Number(value || 0)).replace('-', '−'))
}

export function purchaseOrderAmount(doc: { grand_total?: number | null }): number | null {
  return doc.grand_total ? Number(doc.grand_total) : null
}

/** 句子里的钱：整万写“万”，其余写“元”；隐私态统一“**** 元”不露量级。 */
export function sayMoney(value: number): string {
  const abs = Math.abs(value)
  if (abs >= 10000 && abs % 10000 === 0) return privacyLocked.value ? `${PRIVACY_MASK_TEXT} 元` : `${plain.format(abs / 10000)} 万`
  return maskMoneyText(`${plain.format(abs)} 元`)
}

function sayQty(value: number): string {
  return plain.format(value)
}

/** 增值税发票的票号：没号的票说“无号票”。 */
export function sayVatNo(invoiceNo: string | null | undefined): string {
  if (!invoiceNo || invoiceNo.startsWith('UNNUMBERED-')) return '无号票'
  return invoiceNo
}

/** 一天的合计里分开加的几项。 */
export const TALLIES = ['销售', '收款', '发货', '开票', '收票', '采购', '付款'] as const
export type Tally = (typeof TALLIES)[number]

export interface GoodsLine {
  item_name: string
  qty: number
  uom: string
}

/** 标签的含义（颜色在 components/ui/tagMeaning.ts 一处定）。 */
export type Tone = TagMeaning
export type Family = 'sell' | 'money' | 'back' | 'buy' | 'stock' | 'make'

export interface Saying {
  /** 这类单据在 ERPNext 里的单据类型。 */
  doctype: string
  /** 业务图标：通用登记（shared-frontend/src/businessIcons.ts，和老前端同一份）里的键。 */
  icon: string
  /** 列表要读的字段：模板用到什么就读什么，各页照这里取，不各写一份。 */
  fields: unknown[]
  /** 第一行：办了什么事（哪类事、什么货）。金额在右边单独一列，这里不写。 */
  say: (doc: any) => string
  /** 第二行：到期、回库、冲了几张这类补充，没有就空。 */
  detail: (doc: any) => string
  /** 被别的单据提到时的短说法（“相关的事”里用），只说办了什么。 */
  short: (doc: any) => string
  /** 金额下面那一小行，和要不要提醒的颜色。 */
  note: (doc: any) => { label: string; tone: Tone }
  /** 按月数件数时的量词：单据是“张”，收付款是“笔”；不给就是“张”。 */
  unit?: '张' | '笔'
  /** 第二个标签（销售单“没开票”这类）；没有就不给。 */
  tag2?: (doc: any) => { label: string; tone: Tone } | null
  /** 外面的人也认的号：放详情最下面，也能按它搜。 */
  outsideNumbers: (doc: any) => [string, string][]
  /** 一天的合计里算进哪一项（销售、收款、发货）；库存单、生产记录不算钱，不给。 */
  tally?: Tally
  /** 冲减类（红字退货、退回），金额标红。 */
  red?: boolean
  /** 这类事属于哪一族：卖（销售、发货、开票）、钱（收款、付款）、退（退货、退回、红字）、买（采购、收票）。
   *  行首图标按族着色（tags.ts 一处定），同一族同一个颜色，扫一眼就分得出是卖、是钱、是退、是买。 */
  family: Family
  /** 对方是供应方（收票这类）：页面上写名字，不链到客户页。 */
  supplierParty?: boolean
  /** 没有往来方的单（库存单、生产记录）右边写谁：经手人、工作站编号这类；不给就空。 */
  who?: (doc: any) => string
  /** 右边那列金额；不给就是 grand_total。 */
  amount?: (doc: any) => number | null
  date?: (doc: any) => string
}

/** 销售单上的货说成一句：一样货写数量和名字，几样货写“某某等 N 样”。 */
export function sayGoods(items: GoodsLine[] | undefined): string {
  if (!items?.length) return ''
  const names = [...new Set(items.map((item) => item.item_name))]
  const uoms = [...new Set(items.map((item) => item.uom))]
  if (names.length === 1 && uoms.length === 1) {
    const qty = items.reduce((sum, item) => sum + Math.abs(item.qty), 0)
    return `${sayQty(qty)} ${sayUom(uoms[0])} ${names[0]}`
  }
  return `${names[0]} 等 ${names.length} 样`
}

function monthDay(date: string): string {
  const [, m, d] = date.split('-')
  return `${Number(m)}-${Number(d)}`
}

const INVOICE_FIELDS = [
  'name',
  'posting_date',
  'due_date',
  'customer',
  'customer_name',
  'grand_total',
  'outstanding_amount',
  'is_return',
  'return_against',
  'update_stock',
  'po_no',
  'payer_entity',
  { items: ['item_name', 'qty', 'uom', 'rate', 'amount'] },
]

const DELIVERY_FIELDS = [
  'name',
  'posting_date',
  'customer',
  'customer_name',
  'grand_total',
  'is_return',
  'return_against',
  'per_billed',
  'per_returned',
  'status',
  'lr_no',
  'lr_date',
  'transporter_name',
  'po_no',
  { items: ['name', 'item_name', 'qty', 'uom', 'amount', 'billed_amt', 'batch_no'] },
]

const deliveryNumbers = (doc: any): [string, string][] =>
  (
    [
      ['运单号', doc.lr_no],
      ['寄件日', doc.lr_date ? sayDay(doc.lr_date) : ''],
      ['客户订单号', doc.po_no],
    ] as [string, string][]
  ).filter(([, value]) => value)

// 增值税发票号不在销售单上（T5：一张税票一张 VAT Invoice，分配子表连回销售单），详情和搜索另读。
// 增值税发票（T5 的 VAT Invoice）：一张真实税票一张单，分配子表连回销售单或采购应付单。
const VAT_FIELDS = [
  'name',
  'posting_date',
  'direction',
  'party',
  'party_name',
  'party_tax_id',
  'payer_entity',
  'invoice_no',
  'invoice_type',
  'invoice_status',
  'is_return',
  'net_total',
  'tax_amount',
  'grand_total',
  'allocated_total',
  'unallocated_amount',
]

const vatNumbers = (doc: any): [string, string][] =>
  (
    [
      ['票号', sayVatNo(doc.invoice_no)],
      ['对方税号', doc.party_tax_id],
    ] as [string, string][]
  ).filter(([, value]) => value)

function vatNote(doc: any, target: string): { label: string; tone: Tone } {
  if (doc.is_return) return { label: '红字票', tone: 'error' }
  if (!doc.unallocated_amount) return { label: `已分到${target}`, tone: 'done' }
  if (doc.allocated_total) return { label: `还有 ${money(doc.unallocated_amount)} 没分`, tone: 'notice' }
  return { label: `还没分到${target}`, tone: 'notice' }
}

// 采购应付单（Purchase Invoice）。日期一律读记账日 posting_date（照抄期老单的记账日已改成真实日期，总管 11-18 定）；
const PURCHASE_FIELDS = [
  'name',
  'posting_date',
  'bill_no',
  'supplier',
  'supplier_name',
  'grand_total',
  'outstanding_amount',
  'per_received',
  'is_return',
  'payer_entity',
  { items: ['item_name', 'qty', 'uom', 'rate', 'amount'] },
]

export function purchaseGoods(doc: any): GoodsLine[] {
  return doc.items || []
}

const invoiceNumbers = (doc: any): [string, string][] =>
  ([['客户订单号', doc.po_no]] as [string, string][]).filter(([, value]) => value)

/** 批次号“前缀:实物编号”只写实物编号。 */
function crystalOf(batch: string | null | undefined) {
  const text = String(batch || '')
  return text.slice(text.lastIndexOf(':') + 1).split('@')[0]
}

const projectedActivity = {
  doctype: '', fields: [], icon: 'inventory', family: 'stock',
  say: () => '', detail: () => '', short: () => '',
  note: () => ({ label: '业务登记', tone: 'info' }),
  outsideNumbers: () => [], amount: () => null,
} satisfies Saying

export const SAYINGS = {
  invoice: {
    doctype: 'Sales Invoice',
    fields: INVOICE_FIELDS,
    icon: 'sales',
    family: 'sell',
    say: (doc) => `销售 ${sayGoods(doc.items)}`.trim(),
    // 第二行写组标题没有的：账期到哪天（和开单同一天就不写）、哪个主体开的。
    detail: (doc) =>
      [doc.outstanding_amount && doc.due_date && doc.due_date !== doc.posting_date ? `账期到 ${monthDay(doc.due_date)}` : '', doc.payer_entity]
        .filter(Boolean)
        .join(' · '),
    short: (doc) => `销售 ${sayGoods(doc.items)}`.trim(),
    note: (doc) => {
      if (!doc.outstanding_amount) return { label: '已收清', tone: 'done' }
      // 逾期 = 开单超过 180 天还没收完（所有者 11-17 定）：页面把应收账款报表按开单日算出来的结果放进 bizhub_overdue，这里不算日期。
      const late = doc.bizhub_overdue ? '逾期 ' : ''
      if (doc.outstanding_amount < doc.grand_total) return { label: `${late}还欠 ${money(doc.outstanding_amount)}`, tone: 'notice' }
      return { label: late ? '逾期未收' : '未收', tone: 'notice' }
    },
    outsideNumbers: invoiceNumbers,
    // 开没开增值税发票：页面把增值税发票分配到这张单上的合计放进 bizhub_vat_allocated（读 VAT Invoice 的分配），没放就不说。
    tag2: (doc) => {
      if (doc.bizhub_vat_allocated === undefined) return null
      if (!doc.bizhub_vat_allocated) return { label: '没开票', tone: 'watch' }
      if (doc.bizhub_vat_allocated < doc.grand_total - 0.005) return { label: '开了一部分票', tone: 'watch' }
      return null
    },
    tally: '销售',
  },
  // 红字退货单在 ERPNext 里也是销售单（Sales Invoice，is_return=1，return_against 指回原销售单）。
  return: {
    doctype: 'Sales Invoice',
    fields: INVOICE_FIELDS,
    icon: 'anomaly',
    family: 'back',
    say: (doc) => `退货 ${sayGoods(doc.items)}`.trim(),
    detail: (doc) => (doc.update_stock ? '已回库' : ''),
    short: (doc) => `退货 ${sayGoods(doc.items)}`.trim(),
    note: () => ({ label: '红字冲减', tone: 'error' }),
    outsideNumbers: invoiceNumbers,
    tally: '销售',
    red: true,
  },
  payment: {
    doctype: 'Payment Entry',
    fields: [
      'name',
      'posting_date',
      'party',
      'party_name',
      'paid_amount',
      'unallocated_amount',
      'mode_of_payment',
      { references: ['reference_name', 'allocated_amount'] },
    ],
    icon: 'payment',
    family: 'money',
    say: (doc) => (doc.mode_of_payment ? `收款（${doc.mode_of_payment}）` : '收款'),
    detail: (doc) => {
      const linked = (doc.references || []).filter((ref: any) => ref.allocated_amount).length
      return linked ? `冲了 ${linked} 张销售单` : ''
    },
    short: (doc) => `收款 ${sayMoney(doc.paid_amount)}`,
    note: (doc) => {
      if (!doc.unallocated_amount) return { label: '已冲完', tone: 'done' }
      if (doc.unallocated_amount >= doc.paid_amount) return { label: '还没挂到销售单上', tone: 'notice' }
      return { label: `还有 ${money(doc.unallocated_amount)} 没挂`, tone: 'notice' }
    },
    outsideNumbers: () => [],
    tally: '收款',
    unit: '笔',
  },
  // 发货单（Delivery Note）：出货那一刻记，单价是当时最可能的价（来源写在备注里），后来记销售单时可能改价。
  delivery: {
    doctype: 'Delivery Note',
    fields: DELIVERY_FIELDS,
    icon: 'logistics',
    family: 'sell',
    say: (doc) => `发货 ${sayGoods(doc.items)}`.trim(),
    detail: (doc) =>
      [doc.transporter_name ? `${doc.transporter_name}发出` : '', doc.lr_no ? `运单尾号 ${String(doc.lr_no).slice(-4)}` : ''].filter(Boolean).join(' · '),
    short: (doc) => `发货 ${sayGoods(doc.items)}`.trim(),
    note: (doc) => {
      if (doc.per_billed >= 100) return { label: '已记销售单', tone: 'done' }
      if (doc.per_billed > 0) return { label: '记了一部分销售单', tone: 'notice' }
      return { label: '还没记销售单', tone: 'notice' }
    },
    outsideNumbers: deliveryNumbers,
    tally: '发货',
  },
  // 退回的发货单（is_return=1，return_against 指回原发货单）：客户把货退回来、回了库。
  deliveryReturn: {
    doctype: 'Delivery Note',
    fields: DELIVERY_FIELDS,
    icon: 'anomaly',
    family: 'back',
    say: (doc) => `退回 ${sayGoods(doc.items)}`.trim(),
    detail: () => '已回库',
    short: (doc) => `退回 ${sayGoods(doc.items)}`.trim(),
    note: () => ({ label: '退回', tone: 'error' }),
    outsideNumbers: deliveryNumbers,
    tally: '发货',
    red: true,
  },
  // 采购应付单：一张一行；还欠多少用原生 outstanding_amount。
  purchase: {
    doctype: 'Purchase Invoice',
    fields: PURCHASE_FIELDS,
    icon: 'procurement',
    family: 'buy',
    say: (doc) => `${doc.is_return ? '退给供应方' : '采购'} ${sayGoods(purchaseGoods(doc))}`.trim(),
    detail: (doc) => (doc.per_received >= 100 ? '已到货' : doc.per_received > 0 ? '到了一部分' : ''),
    short: (doc) => `采购 ${sayGoods(purchaseGoods(doc))}`.trim(),
    note: (doc) => {
      if (!doc.outstanding_amount) return { label: '已付清', tone: 'done' }
      if (doc.outstanding_amount < doc.grand_total) return { label: `还欠 ${money(doc.outstanding_amount)}`, tone: 'notice' }
      return { label: '未付', tone: 'notice' }
    },
    outsideNumbers: (doc) => ([['供应方单号', doc.bill_no]] as [string, string][]).filter(([, v]) => v),
    tally: '采购',
    supplierParty: true,
  },
  purchaseReceipt: {
    doctype: 'Purchase Receipt',
    fields: ['name', 'posting_date', 'supplier', 'supplier_name', 'is_return', 'return_against',
      { items: ['name', 'item_code', 'item_name', 'qty', 'uom', 'purchase_order', 'purchase_order_item',
        'purchase_invoice', 'purchase_invoice_item', 'purchase_receipt_item'] }],
    icon: 'procurement',
    family: 'buy',
    say: (doc) => `${doc.is_return ? '采购退回' : '采购到货'} ${sayGoods(doc.items)}`.trim(),
    detail: () => '',
    short: (doc) => `${doc.is_return ? '采购退回' : '采购到货'} ${sayGoods(doc.items)}`.trim(),
    note: (doc) => ({ label: doc.is_return ? '已退给供应方' : '已到货', tone: 'info' }),
    outsideNumbers: () => [],
    amount: () => null,
    supplierParty: true,
  },
  purchaseOrder: {
    doctype: 'Purchase Order',
    fields: ['name', 'transaction_date', 'supplier', 'supplier_name', 'per_received', 'grand_total', { items: ['item_name', 'qty', 'uom'] }],
    icon: 'procurement',
    family: 'buy',
    say: (doc) => `采购 ${sayGoods(doc.items)}`.trim(),
    detail: (doc) => (doc.per_received >= 100 ? '已到货' : doc.per_received > 0 ? '到了一部分' : ''),
    short: (doc) => `采购 ${sayGoods(doc.items)}`.trim(),
    note: (doc) => purchaseOrderAmount(doc) === null ? { label: '金额未定', tone: 'notice' } : { label: '订单金额', tone: 'info' },
    outsideNumbers: () => [],
    tally: '采购',
    supplierParty: true,
    date: (doc) => doc.transaction_date,
    amount: purchaseOrderAmount,
  },
  // 付给供应方的款（Payment Entry，payment_type=Pay）。
  supplierPayment: {
    doctype: 'Payment Entry',
    fields: [
      'name',
      'posting_date',
      'party',
      'party_name',
      'paid_amount',
      'unallocated_amount',
      'mode_of_payment',
      'reference_no',
      { references: ['reference_name', 'allocated_amount'] },
    ],
    icon: 'payment',
    family: 'money',
    say: (doc) => (doc.mode_of_payment ? `付款（${doc.mode_of_payment}）` : '付款'),
    detail: (doc) => {
      const linked = (doc.references || []).filter((ref: any) => ref.allocated_amount).length
      return linked ? `冲了 ${linked} 张采购应付单` : ''
    },
    short: (doc) => `付款 ${sayMoney(doc.paid_amount)}`,
    note: (doc) => {
      if (!doc.unallocated_amount) return { label: '已冲完', tone: 'done' }
      if (doc.unallocated_amount >= doc.paid_amount) return { label: '还没挂到采购应付单上', tone: 'notice' }
      return { label: `还有 ${money(doc.unallocated_amount)} 没挂`, tone: 'notice' }
    },
    outsideNumbers: (doc) => ([['对方单号', doc.reference_no]] as [string, string][]).filter(([, v]) => v && !/^(?:bizhub|bos):/i.test(v)),
    tally: '付款',
    unit: '笔',
    supplierParty: true,
    amount: (doc) => doc.paid_amount,
  },
  // 开出去的增值税发票（方向“销项”）：分到销售单上。
  vatOut: {
    doctype: 'VAT Invoice',
    fields: VAT_FIELDS,
    icon: 'invoice',
    family: 'sell',
    say: (doc) => (doc.is_return ? '开红字票' : '开票'),
    detail: (doc) => [doc.payer_entity, doc.invoice_type].filter(Boolean).join(' · '),
    short: (doc) => `开票 票号 ${sayVatNo(doc.invoice_no)}`,
    note: (doc) => vatNote(doc, '销售单'),
    outsideNumbers: vatNumbers,
    tally: '开票',
    red: false,
  },
  // 收到的增值税发票（方向“进项”）：分到采购应付单上。
  vatIn: {
    doctype: 'VAT Invoice',
    fields: VAT_FIELDS,
    icon: 'invoice',
    family: 'buy',
    say: (doc) => (doc.is_return ? '收到红字票' : '收票'),
    detail: (doc) => [doc.payer_entity, doc.invoice_type].filter(Boolean).join(' · '),
    short: (doc) => `收票 票号 ${sayVatNo(doc.invoice_no)}`,
    note: (doc) => vatNote(doc, '采购应付单'),
    outsideNumbers: vatNumbers,
    tally: '收票',
    red: false,
    supplierParty: true,
  },
  // 库存单（Stock Entry）：入库、出库、领料、调拨，类型写在单上（原料入库这类企业自定的类型名）。
  projectedActivity,
  inventoryAction: { ...projectedActivity, doctype: 'Stock Entry', note: () => ({ label: '库存业务', tone: 'info' }) },
  // 盘点（Stock Reconciliation）：按盘点数改账上结存。
  stockCount: {
    doctype: 'Stock Reconciliation',
    fields: ['name', 'posting_date', 'purpose', { items: ['item_name', 'qty'] }],
    icon: 'stocktake',
    family: 'stock',
    say: (doc) => {
      const names = [...new Set(((doc.items || []) as { item_name: string }[]).map((item) => item.item_name))]
      return doc.purpose === 'Opening Stock' ? '记期初库存' : names.length ? `盘点 ${names[0]}${names.length > 1 ? ` 等 ${names.length} 样` : ''}` : '盘点'
    },
    detail: () => '',
    short: () => '盘点',
    note: () => ({ label: '盘点', tone: 'info' }),
    outsideNumbers: () => [],
    amount: () => null,
  },
  growthDaily: { ...projectedActivity, doctype: 'Production Run', icon: 'growth', family: 'make' },
  // 加工：一道工序（Processing Task），读单按加工日报登记谁对哪件物料做了什么。
  processingTask: {
    doctype: 'Processing Task',
    fields: ['name', 'business_date', 'batch', 'spec', 'operation', 'operator', 'remarks'],
    icon: 'processing',
    family: 'make',
    say: (doc) => [doc.operation, crystalOf(doc.batch), doc.spec].filter(Boolean).join(' '),
    detail: (doc) => humanRemarks(doc.remarks),
    short: (doc) => [doc.operation, crystalOf(doc.batch)].filter(Boolean).join(' '),
    note: () => ({ label: '加工', tone: 'info' }),
    outsideNumbers: () => [],
    amount: () => null,
    who: (doc) => String(doc.operator || ''),
    date: (doc) => doc.business_date,
  },
} satisfies Record<string, Saying>

export type EventKind = keyof typeof SAYINGS

/** 列表里的一行：哪天、办了什么事、多少钱。name 只当钥匙。 */
export interface DocEvent {
  key: string
  kind: EventKind
  doctype: string
  name: string
  date: string
  customer: string
  customerName: string
  text: string
  detail: string
  amount: number | null
  note: string
  tone: Tone
  /** 第二个标签（没开票这类），没有就空。 */
  tag2: { label: string; tone: Tone } | null
  /** 搜索用：客户名、品名、对外的号。 */
  searchText: string
  /** 对方能点进哪一页：客户页或供应方页；对方没写就不能点。 */
  partyPage: 'customer' | 'supplier' | null
}

export function kindOfInvoice(doc: { is_return: 0 | 1 }): EventKind {
  return doc.is_return ? 'return' : 'invoice'
}

export function kindOfVat(doc: { direction: string }): EventKind {
  return doc.direction === '进项' ? 'vatIn' : 'vatOut'
}

export function kindOfDelivery(doc: { is_return: 0 | 1 }): EventKind {
  return doc.is_return ? 'deliveryReturn' : 'delivery'
}

export function toEvent(kind: EventKind, doc: any): DocEvent {
  const saying: Saying = SAYINGS[kind]
  const note = saying.note(doc)
  const customer = doc.customer ?? doc.supplier ?? doc.party
  const customerName = doc.customer_name || doc.supplier_name || doc.party_name || customer || (saying.who ? saying.who(doc) : '')
  const text = saying.say(doc)
  const detail = saying.detail(doc)
  return {
    key: `${saying.doctype}:${doc.name}`,
    kind,
    doctype: saying.doctype,
    name: doc.name,
    date: saying.date ? saying.date(doc) : doc.posting_date,
    customer,
    customerName,
    text,
    detail,
    amount: kind === 'payment' ? doc.paid_amount : saying.amount ? saying.amount(doc) : doc.grand_total,
    note: note.label,
    tone: note.tone,
    tag2: saying.tag2 ? saying.tag2(doc) : null,
    searchText: [customerName, text, detail, ...saying.outsideNumbers(doc).map(([, value]) => value)].join(' '),
    partyPage: customer ? (saying.supplierParty ? 'supplier' : 'customer') : null,
  }
}

/** 相关的单据用一句话指：“11-08 销售 1,000 片产品 3×3×10”，不写单号。 */
export function sayRelated(kind: EventKind, doc: any): string {
  const saying: Saying = SAYINGS[kind]
  return `${sayDay(saying.date ? saying.date(doc) : doc.posting_date)} ${saying.short(doc)}`
}

/** 按月分组（新的在上），组的日期取那个月 1 号。 */
export function groupByMonth(events: DocEvent[]): { date: string; events: DocEvent[] }[] {
  return groupByDay(events.map((e) => ({ ...e, date: e.date }))).reduce<{ date: string; events: DocEvent[] }[]>((groups, day) => {
    const month = `${day.date.slice(0, 7)}-01`
    const last = groups[groups.length - 1]
    if (last && last.date === month) last.events.push(...day.events)
    else groups.push({ date: month, events: [...day.events] })
    return groups
  }, [])
}

/** 按日期排在一起（新的在上），再按天分组。 */
export function groupByDay(events: DocEvent[]): { date: string; events: DocEvent[] }[] {
  const sorted = [...events].sort((a, b) => (a.date < b.date ? 1 : a.date > b.date ? -1 : 0))
  const groups: { date: string; events: DocEvent[] }[] = []
  for (const event of sorted) {
    const last = groups[groups.length - 1]
    if (last && last.date === event.date) last.events.push(event)
    else groups.push({ date: event.date, events: [event] })
  }
  return groups
}

export const ledgerPartyVouchers = {
  'Delivery Note': { field: 'customer_name', normal: '销售发货', returned: '销售退回' },
  'Sales Invoice': { field: 'customer_name', normal: '销售发货', returned: '销售退回' },
  'Purchase Receipt': { field: 'supplier_name', normal: '采购入库', returned: '采购退货' },
  'Purchase Invoice': { field: 'supplier_name', normal: '采购入库', returned: '采购退货' },
} as const
export type LedgerPartyVoucher = keyof typeof ledgerPartyVouchers

export interface LedgerParty {
  customer_name?: string
  supplier_name?: string
  is_return?: number | string | boolean
}

export interface LedgerStockEntry {
  stock_entry_type?: string
  purpose?: string
}

const productionDirections = {
  from: (where: string) => `从 ${where} 产出`,
  to: (where: string) => `投入产出至 ${where}`,
}
const stockEntryActions: Record<string, { in: string; out: string; from?: (where: string) => string; to?: (where: string) => string }> = {
  'Material Transfer': { in: '调拨转入', out: '调拨转出', from: (where) => `从 ${where} 转入`, to: (where) => `转去 ${where}` },
  'Send to Subcontractor': { in: '外协收回', out: '外协发出', from: (where) => `从 ${where} 外协回`, to: (where) => `发外协至 ${where}` },
  Manufacture: { in: '生产产出', out: '生产领用', ...productionDirections },
  Repack: { in: '加工折算产出', out: '加工折算消耗', ...productionDirections },
  'Material Receipt': { in: '直接入库', out: '直接入库' },
  'Material Issue': { in: '领用出库', out: '领用出库' },
}
const stockEntryPurposes: Record<string, string> = {
  'Material Transfer for Manufacture': 'Material Transfer',
  'Material Consumption for Manufacture': 'Material Issue',
  库存调拨: 'Material Transfer',
  物料转移: 'Material Transfer',
  重新包装: 'Repack',
}

export function stockEntryPurpose(entry?: LedgerStockEntry) {
  const type = entry?.stock_entry_type || ''
  const purpose = entry?.purpose || ''
  const standard = stockEntryPurposes[purpose] || purpose
  return stockEntryActions[standard] ? standard : stockEntryPurposes[type] || type
}

const hasChinese = (word: string) => /[一-鿿]/.test(word)

/** 库存流水：小计按业务大类或跨仓方向归并，往来方只加在逐笔明细。 */
export function sayLedgerMove(move: {
  voucherType: string
  qty: number
  entry?: LedgerStockEntry
  party?: LedgerParty
  counterparts?: string[]
  opening?: boolean
  repackLabel?: string
}, translate: (word: string) => string): { groupAction: string; action: string } {
  const { voucherType, qty, entry, party, counterparts, opening, repackLabel } = move
  const inward = qty >= 0
  const fallback = inward ? '其他入库' : '其他出库'
  const partyWords = Object.prototype.hasOwnProperty.call(ledgerPartyVouchers, voucherType)
    ? ledgerPartyVouchers[voucherType as LedgerPartyVoucher]
    : undefined
  if (partyWords) {
    // 名称还没读到时，可按库存增减辨别退货方向。
    const returned = party?.is_return == null ? inward === (partyWords.field === 'customer_name') : Number(party.is_return) === 1
    const groupAction = returned ? partyWords.returned : partyWords.normal
    const name = party?.[partyWords.field]
    return { groupAction, action: name ? `${groupAction} · ${name}` : groupAction }
  }

  let action: string
  if (voucherType === 'Stock Entry') {
    const type = entry?.stock_entry_type || ''
    const standard = stockEntryPurpose(entry)
    const words = stockEntryActions[standard]
    const direction = inward ? words?.from : words?.to
    if (direction && counterparts?.length) action = direction(counterparts.join('、'))
    else if (standard === 'Repack' && repackLabel) action = repackLabel
    else if (words && standard === 'Material Transfer' && counterparts) action = inward ? words.in : words.out
    else if (hasChinese(type) && !stockEntryPurposes[type]) action = type
    else if (words) action = inward ? words.in : words.out
    else action = type ? translate(type) : ''
  } else if (voucherType === 'Stock Reconciliation') {
    action = opening ? '期初' : '盘点'
  } else {
    action = voucherType === 'Subcontracting Receipt' ? '外协收回' : translate(voucherType)
  }
  const label = hasChinese(action) ? action : fallback
  return { groupAction: label, action: label }
}

/** 财务明细的单据大类，沿用公司动态的说法；冲红和收付款按实际入账方向显示。 */
export function sayFinancialVoucher(doctype: string, returned: boolean, received: boolean) {
  if (doctype === 'Sales Invoice') return SAYINGS[returned ? 'return' : 'invoice'].say({})
  if (doctype === 'Purchase Invoice') return SAYINGS.purchase.say({ is_return: returned })
  if (doctype === 'Payment Entry') return SAYINGS[received ? 'payment' : 'supplierPayment'].say({})
  return doctype === 'Journal Entry' ? '记账凭证' : '往来凭证'
}
