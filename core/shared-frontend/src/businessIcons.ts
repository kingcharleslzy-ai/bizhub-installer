import {
  Banknote,
  Briefcase,
  Building2,
  CalendarCheck,
  CircleCheck,
  ClipboardCheck,
  Coins,
  Cylinder,
  Droplets,
  Eye,
  Factory,
  FileSpreadsheet,
  FileText,
  Flame,
  FlaskConical,
  Gem,
  HandCoins,
  Image,
  Layers,
  Mail,
  MessageCircle,
  Monitor,
  Package,
  PencilLine,
  Receipt,
  Scissors,
  ShoppingCart,
  Sparkles,
  TriangleAlert,
  Truck,
  Zap,
  type LucideIcon,
} from '@lucide/vue'

// 业务小图标的唯一映射（设计说明见 docs/current-contracts/frontend-design-system.md）。
// 这里只放通用词；客户专用的品名图标（如晶体、坩埚）由客户配置注册进来，
// 页面、业务卡片和员工端都从这一处取图标。
export const genericBusinessIcons = {
  inventory: Package, // 库存
  stocktake: ClipboardCheck, // 盘点
  logistics: Truck, // 物流/运单
  sales: HandCoins, // 销售
  procurement: ShoppingCart, // 采购
  invoice: Receipt, // 发票
  customer: Building2, // 客户
  supplier: Factory, // 供应商
  wechatGroup: MessageCircle, // 微信群
  mail: Mail, // 邮件
  webEntry: Monitor, // 网页录入
  attendance: CalendarCheck, // 考勤
  electricity: Zap, // 电力
  office: Briefcase, // 办公室
  anomaly: TriangleAlert, // 异常
  attention: Eye, // 关注
  done: CircleCheck, // 完成
  manualEdit: PencilLine, // 人工修改
  payment: Banknote, // 付款/回款
  image: Image, // 图片资料
  document: FileText, // 文件 / PDF / 记录
  spreadsheet: FileSpreadsheet, // 表格资料
} as const

export type BusinessIconTextRule = { pattern: RegExp; key: string }
// 小标签的六种含义（通用，见 frontend/src/components/ui/tagMeaning.ts）。
export type TagMeaningName = 'plan' | 'done' | 'notice' | 'error' | 'watch' | 'info'
// 品类专色：企业登记自己有哪些品类（如某种产品）及其颜色；通用层只提供“品类可以有专色”。
export type TagCategory = { key: string; color: string; background: string; darkColor: string; darkBackground: string }
export type BusinessIconPack = {
  icons: Record<string, LucideIcon>
  textRules?: BusinessIconTextRule[]
  // 品类名（不分大小写）→ 专色
  tagCategories?: Record<string, TagCategory>
  // 从编号认品类（如某企业按编号首字母认产品）；认不出返回空串
  tagCategoryOfRef?: (ref: string) => string
  // 企业自己的状态词/工序名 → 含义，按页面用途分组；null 表示这个状态不显示标签
  tagMeanings?: Record<string, Record<string, TagMeaningName | null>>
}

export interface LifecycleConfig {
  sold: string[]
  picked: string[]
  scrapped: string[]
  pickedWarehouses?: string[]
  scrappedWarehouses?: string[]
  internalIssueSources?: string[]
}

// 企业登记也可以写成纯数据（不含代码）：图标只写名字、文字规则写成正则字符串、编号认品类写成规则。
// 这样同一份登记既能在打包时引进来（老前端），也能在部署时注入（新前端的镜像是公开的，企业私有的那份不进镜像）。
export type BusinessIconData = {
  icons?: Record<string, string>
  textRules?: Array<{ pattern: string; flags?: string; key: string }>
  tagCategories?: Record<string, TagCategory>
  categoryRefRules?: Array<{ pattern: string; flags?: string; category: string }>
  tagMeanings?: Record<string, Record<string, TagMeaningName | null>>
}

// 企业登记按名字能用的图标：通用图标库里挑的一批，名字就是图标库里的名字。
export const packIconLibrary: Record<string, LucideIcon> = {
  Coins,
  Cylinder,
  Droplets,
  Flame,
  FlaskConical,
  Gem,
  Layers,
  Scissors,
  Sparkles,
}

export function businessIconPackFromData(data: BusinessIconData): BusinessIconPack {
  const refRules = (data.categoryRefRules || []).map((rule) => ({ re: new RegExp(rule.pattern, rule.flags), category: rule.category }))
  return {
    icons: Object.fromEntries(
      Object.entries(data.icons || {}).flatMap(([key, name]) => (packIconLibrary[name] ? [[key, packIconLibrary[name]]] : [])),
    ),
    textRules: (data.textRules || []).map((rule) => ({ pattern: new RegExp(rule.pattern, rule.flags), key: rule.key })),
    tagCategories: data.tagCategories,
    tagCategoryOfRef: refRules.length ? (ref) => refRules.find((rule) => rule.re.test(ref))?.category || '' : undefined,
    tagMeanings: data.tagMeanings,
  }
}

const genericTextRules: BusinessIconTextRule[] = [
  { pattern: /盘点|盘库/i, key: 'stocktake' },
  { pattern: /物流|运单|顺丰|发货|快递/i, key: 'logistics' },
  { pattern: /回款|付款|收款/i, key: 'payment' },
  { pattern: /发票|开票/i, key: 'invoice' },
  { pattern: /销售|出货|订单|应收|客户(?!群)/i, key: 'sales' },
  { pattern: /采购|入库单(?=.*采)?/i, key: 'procurement' },
  { pattern: /供应商/i, key: 'supplier' },
  { pattern: /微信群|群消息/i, key: 'wechatGroup' },
  { pattern: /邮件|email/i, key: 'mail' },
  { pattern: /网页录入|手工录入/i, key: 'webEntry' },
  { pattern: /考勤|上班|到岗/i, key: 'attendance' },
  { pattern: /电力|电费|用电/i, key: 'electricity' },
  { pattern: /异常|风险|超期|冲突|倒挂|退货|报废/i, key: 'anomaly' },
  { pattern: /关注|保留|跟踪/i, key: 'attention' },
  { pattern: /照片|图片/i, key: 'image' },
  { pattern: /证据|资料|来源|单据|计划/i, key: 'document' },
  { pattern: /完成|已入库|已提炉|闭环/i, key: 'done' },
  { pattern: /库存|结存|在库|入库|出库/i, key: 'inventory' },
]

const icons = new Map<string, LucideIcon>(Object.entries(genericBusinessIcons))
let customerTextRules: BusinessIconTextRule[] = []

const tagCategories = new Map<string, TagCategory>()
let categoryOfRef: ((ref: string) => string) | null = null
const tagMeanings = new Map<string, Record<string, TagMeaningName | null>>()

// 品类专色写成页面变量 --ds-<key> / --ds-<key>-bg（浅色、深色各一套），只由企业登记生成。
function installTagCategoryColors(): void {
  if (typeof document === 'undefined') return
  const light = [...tagCategories.values()].map((c) => `--ds-${c.key}:${c.color};--ds-${c.key}-bg:${c.background};`).join('')
  const dark = [...tagCategories.values()].map((c) => `--ds-${c.key}:${c.darkColor};--ds-${c.key}-bg:${c.darkBackground};`).join('')
  let style = document.getElementById('bizhub-tag-categories') as HTMLStyleElement | null
  if (!style) {
    style = document.createElement('style')
    style.id = 'bizhub-tag-categories'
    document.head.appendChild(style)
  }
  style.textContent = `:root{${light}}:root[data-theme='dark']{${dark}}`
}

// 客户配置在应用启动时注册一次；同名键以客户配置为准，客户文字规则排在通用规则之前。
export function registerBusinessIcons(pack: BusinessIconPack): void {
  for (const [key, icon] of Object.entries(pack.icons)) icons.set(key, icon)
  customerTextRules = [...(pack.textRules || []), ...customerTextRules.filter((rule) => !(pack.textRules || []).includes(rule))]
  if (pack.tagCategories) {
    for (const [name, category] of Object.entries(pack.tagCategories)) tagCategories.set(name.trim().toUpperCase(), category)
    installTagCategoryColors()
  }
  if (pack.tagCategoryOfRef) categoryOfRef = pack.tagCategoryOfRef
  for (const [group, words] of Object.entries(pack.tagMeanings || {})) tagMeanings.set(group, { ...tagMeanings.get(group), ...words })
}

// 登记过的品类返回它的专色键（用于小标签），没登记的返回空串。
export function tagCategoryKey(name: string | null | undefined): string {
  return tagCategories.get(String(name || '').trim().toUpperCase())?.key || ''
}

// 从一段文字（品名这类）认品类：文字里含哪个登记过的品类名，就是哪个；认不出返回空串。
export function tagCategoryOfText(text: string | null | undefined): string {
  const value = String(text || '').toUpperCase()
  for (const name of tagCategories.keys()) if (value.includes(name)) return name
  return ''
}

export function tagCategoryOfRef(ref: string | null | undefined): string {
  return categoryOfRef ? categoryOfRef(String(ref || '').trim()) : ''
}

// 企业登记的状态词含义；没登记的用调用方给的通用缺省。
export function registeredTagMeaning(group: string, value: string | null | undefined, fallback: TagMeaningName | null = 'info'): TagMeaningName | null {
  const words = tagMeanings.get(group)
  const key = String(value ?? '')
  return words && key in words ? words[key] ?? null : fallback
}

export function businessIconFor(key: string | null | undefined): LucideIcon | null {
  const value = String(key || '').trim()
  return value ? icons.get(value) || null : null
}

// 按业务种类/品名文字匹配图标：返回最匹配的小图标，未命中返回 null
export function iconForText(text: string | null | undefined): LucideIcon | null {
  const value = String(text || '').trim()
  if (!value) return null
  for (const rule of [...customerTextRules, ...genericTextRules]) {
    if (rule.pattern.test(value)) return icons.get(rule.key) || null
  }
  return null
}
