import { ADMIN_ROLE } from '../../erpnext/accounts'

// 角色名给人看用中文：ERPNext 官方中文翻译（erpnext/locale/zh.po）里有的照它，没有的照同一说法补；
// 账本自带的翻译接口在正式站读不到（12-14 实测返回 417），所以在这里放一张小表。没列到的角色原样显示。
const ROLE_LABELS: Record<string, string> = {
  [ADMIN_ROLE]: '系统管理员',
  'Accounts Manager': '会计经理', 'Accounts User': '会计',
  'Sales Manager': '销售经理', 'Sales Master Manager': '销售主数据管理员', 'Sales User': '销售员',
  'Purchase Manager': '采购经理', 'Purchase Master Manager': '采购主数据管理员', 'Purchase User': '采购员',
  'Stock Manager': '仓库经理', 'Stock User': '仓管员', 'Item Manager': '物料主数据管理员',
  'Manufacturing Manager': '生产经理', 'Manufacturing User': '生产用户', 'Quality Manager': '质量经理',
  'Delivery Manager': '交付经理', 'Delivery User': '交付用户', 'Fulfillment User': '配送员',
  'Maintenance Manager': '维护经理', 'Maintenance User': '维护用户',
  'Projects Manager': '项目经理', 'Projects User': '项目成员',
  'HR Manager': '人资经理', 'HR User': '人资职员', 'Employee': '员工', 'Employee Self Service': '员工自助',
  'Expense Approver': '报销审批人', 'Leave Approver': '请假审批人', 'Auditor': '审计员',
  'Report Manager': '报表管理员', 'Prepared Report User': '报表查看', 'Analytics': '数据分析',
  'Dashboard Manager': '看板管理员', 'Workspace Manager': '工作区管理员', 'Inbox User': '邮件用户',
  'BizHub Ledger Writer': '读单、值班台记账',
}
// 系统自动带给每个账号的角色（人人都有，看了也没用），不显示。
const HIDDEN_ROLES = new Set(['All', 'Guest', 'Desk User'])

export function accountRoleLabel(role: string) {
  return ROLE_LABELS[role] || role
}

export function shownRoles(roles: string[]) {
  return roles.filter((role) => !HIDDEN_ROLES.has(role))
}

export function accountDate(value: string) {
  if (!value) return '未记录'
  const formatted = value.slice(0, 16).replace('T', ' ')
  return formatted.startsWith(`${new Date().getFullYear()}-`) ? formatted.slice(5) : formatted
}

export function accountErrorText(error: unknown, fallback: string) {
  const messages = (error as { messages?: string[] | string } | null)?.messages
  const message = Array.isArray(messages) ? messages[0] : messages
  const raw = message || (error instanceof Error ? error.message : '')
  return raw.replace(/<[^>]+>/g, ' ').replace(/^[A-Za-z]+Error:\s*/, '').trim() || fallback
}
