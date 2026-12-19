// 规则地图读口（/api/attention/rule-map）的形状：后端 backend/modules/platform/operations/rule_map_view.py。
// 四类真源（所有者 12-12）：账本自带设置、账本事务防线、AI 技能与阈值、企业厂规与词典。
export type RuleSourceKey = 'official' | 'guard' | 'skill' | 'enterprise'

export type RuleSource = {
  key: RuleSourceKey
  name_zh: string
  count: number
  // 这一类这次没读到（账本连不上等）：页面如实说读不到，不当成“没有”。
  unreadable: boolean
}

export type RuleItem = {
  id: string
  source: RuleSourceKey
  title: string
  // 一句说明（防线和技能的原话、词表的取值）；没有就空。
  say: string
  // 当前生效值（开/关、比例、阈值数）；没有就空。
  value: string
  // 出处小标签：库存设置、表单定制、通用扩展包、技能手册、自定义厂规……
  tag: string
  // 在 ERPNext 里的去处：有单据类型才给链接；name 为空时是设置单本身或列表。
  doctype: string
  name: string
}

export type RuleMap = {
  contract: string
  sources: RuleSource[]
  rules: RuleItem[]
}
