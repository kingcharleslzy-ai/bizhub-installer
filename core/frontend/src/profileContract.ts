// 企业层生成文件（页面目录、列字典）的类型：通用层只认这里，企业层的生成文件按这份类型写出。
// 生成器见 scripts/architecture/view_catalog.py、column_dictionary.py。

export type ViewParam = {
  name: string
  type: 'string' | 'month' | 'date' | 'enum' | 'int' | 'party'
  in: 'path' | 'query'
  required: boolean
  default?: string
  values?: string[]
  aliases?: Record<string, string>
  role?: 'customer' | 'supplier'
  applied_by_page: boolean
}

export type ViewNav = {
  group: '日常' | '业务' | '系统'
  module_order: number
  module_label: string
  icon: string
  active_prefixes: string[]
  section_catalog: string | null
  label: string
  order: number
  match: 'exact' | 'prefix'
  badge_key: string | null
  landing: { rank: number; badge_key: string | null } | null
}

/** 页面取数合同（#4271）：这页的数从哪来。页面和总管读同一份登记；写法见 scripts/architecture/view_catalog.py。 */
export type ViewSourceParam = {
  name: string
  type: 'int' | 'string' | 'month' | 'date' | 'enum' | 'check' | 'list'
  label: string
  required: boolean
  default?: string | number
  values?: string[]
}

/** 来源里的一个值：字符串、数字、变量、`$param.<名>`（可以嵌在字符串里），或它们组成的列表（官方操作符写法）。 */
export type ViewSourceValue = string | number | ViewSourceValue[]

type ViewSourceBase = {
  id: string
  title: string
  filters: Record<string, ViewSourceValue>
  params: ViewSourceParam[]
  dataset?: string
  /** 这条来源读的是消息、日报这类原文：总管只对老板和管理员本人会话照它取数；页面显示不受影响。 */
  owner_only?: boolean
}

/** 两种来源：报表（报表名＋筛选）、单据列表（页面 useList 传给账本的那一份：单据、栏位、筛选、排序、条数）。 */
export type ViewSource =
  | (ViewSourceBase & { kind: 'report'; report_name: string })
  | (ViewSourceBase & {
      kind: 'list'
      doctype: string
      fields: (string | Record<string, string | string[]>)[]
      order_by?: string
      group_by?: string
      /** 任一条件成立即可：[单据或子表, 栏位, 操作符, 值]。 */
      or_filters?: [string, string, string, ViewSourceValue][]
      limit: number
    })

export type ViewCatalogEntry = {
  view_id: string
  title: string
  aliases: string[]
  description: string
  entity: string | null
  module: string
  /** 业务块名（企业配置 enabledBlocks 按它筛）；不写就是 module。人事页是 hr。 */
  block?: string
  kind: 'page' | 'subview' | 'record'
  route: { name: string; params?: Record<string, string>; query?: Record<string, string> }
  route_path: string
  params: ViewParam[]
  discover: { searchable: boolean; voice: boolean; default_for: string[] }
  nav: ViewNav | null
  surface: { web: boolean; desktop: boolean }
  /** 页面取数合同第 6 步（#4271）：没登记来源的页面写明为什么没有账本数字（设置、助手运行状态、规则这类）。 */
  no_sources_reason?: string
  permissions: string[]
  hints: { example_questions: string[]; metrics: string[]; dimensions: string[] }
  parent_view_id?: string
  datasets?: string[]
  sources?: ViewSource[]
}

export type ColumnFormat = 'int' | 'decimal2' | 'percent' | 'date' | 'month' | 'datetime' | 'text'

export type ColumnFieldEntry = {
  label: string
  format?: ColumnFormat
  enum?: Record<string, string>
  hidden_by_default?: boolean
  evidence_kind?: 'wechat_image' | 'mail_attachment'
  aliases?: string[]
}

export type ColumnDataset = {
  title: string
  fields: string[]
  overrides?: Record<string, { label?: string; format?: ColumnFormat; enum?: Record<string, string>; hidden_by_default?: boolean }>
  evidence?: { field: string; kind: 'wechat_image' | 'mail_attachment' }
  sources?: string[]
}

export type ColumnDictionary = {
  dictionary_version: string
  internal_id_patterns: string[]
  fields: Record<string, ColumnFieldEntry>
  datasets: Record<string, ColumnDataset>
}

// 按角色定的落脚页（如只读查看的电视账号进大屏）和它的电视用法；企业在自己的 routes.ts 里配。
export type RoleLanding = {
  path: string
  label: string
  /** 在别的页面闲置这么多分钟自动回落脚页（不配不回）。 */
  idleReturnMinutes?: number
  /** 按住这些键说话、松开执行（KeyboardEvent.key 名，如遥控器语音键）；不配就只能点话筒。 */
  voiceHoldKeys?: string[]
}
