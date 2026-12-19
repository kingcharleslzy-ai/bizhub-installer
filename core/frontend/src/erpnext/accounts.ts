// 设置里的“账号和密码”：账号就是 ERPNext 自带的账号记录（User），不另造一套。
// - 本人资料直读本人会话能看到的 User；改自己的密码走 ERPNext 自带的 update_password（要输旧密码）。
//   能不能改只认后端 /api/auth/me 给的 self_password_change_allowed：ERPNext 改密码会整单保存 User，
//   带接口钥匙的程序账号一保存，搬迁时直写的钥匙密文就被删、程序连不上（11-26 出过一次），
//   前端读不到普通员工的钥匙栏，所以由后端拿证据判，这里不拆保护、不自己猜（事项 #241，FINAL-PLAN 3.3）。
// - 团队成员（建号、停用、改登录名、重置密码、换岗位）一律交后端 /api/ops/team-accounts/*：后端用管理员本人会话、
//   先核护栏再写、带修改时间防并发、写后回读；页面不直调 ERPNext 改别人的账号。
import { call } from 'frappe-ui'
import { reverifySession, selfPasswordChangeAllowed } from '../stores/auth'
import { erpnextBoot } from './session'

export const ADMIN_ROLE = 'System Manager'

export interface OwnAccount {
  name: string
  fullName: string
  email: string
  username: string
  lastLogin: string
  roles: string[]
}

type UserRecord = {
  name: string
  full_name?: string | null
  email?: string | null
  username?: string | null
  last_login?: string | null
}

export function currentUser() {
  return erpnextBoot.value?.user || ''
}

export function readCurrentRoles() {
  return call<string[]>('frappe.core.doctype.user.user.get_current_user_roles')
}

// 当前登录的人是不是系统管理员：从当前会话取角色，读不到就不开放团队管理。
export async function currentUserIsAdmin(): Promise<boolean> {
  const user = currentUser()
  if (!user) return false
  try {
    const roles = await readCurrentRoles()
    return currentUser() === user && roles.includes(ADMIN_ROLE)
  } catch {
    return false
  }
}

/** 本人资料走 Frappe 自动共享给本人的 User 单据（普通员工也读得到自己的基本栏）。 */
export async function readOwnAccount(): Promise<OwnAccount> {
  const name = currentUser()
  if (!name) throw new Error('没有读到当前登录的账号。')
  const [roles, user] = await Promise.all([
    readCurrentRoles(),
    call<UserRecord>('frappe.client.get', { doctype: 'User', name }),
  ])
  if (currentUser() !== name || user?.name !== name) throw new Error('没有读到当前登录的账号，请重新读取。')
  return {
    name,
    fullName: String(user.full_name || '').trim() || name,
    email: String(user.email || ''),
    username: String(user.username || ''),
    lastLogin: String(user.last_login || ''),
    roles: [...roles].sort(),
  }
}

/** 改自己的密码。改完 ERPNext 换了新会话：重取启动读口和 /api/auth/me；站点要求改密后全部退出时回 'relogin'。 */
export async function changeOwnPassword(oldPassword: string, newPassword: string): Promise<'ok' | 'relogin'> {
  if (!selfPasswordChangeAllowed.value) throw new Error('这个账号的密码请联系管理员修改。')
  const user = currentUser()
  if (!user) throw new Error('没有读到当前登录的账号。')
  await call('frappe.core.doctype.user.user.update_password', {
    old_password: oldPassword, new_password: newPassword, logout_all_sessions: 0,
  })
  const status = await reverifySession()
  if (status === 'unauthorized') return 'relogin'
  if (status !== 'ok') throw new Error('密码已更新，但重新连接没成功，请用新密码重新登录确认。')
  if (currentUser() !== user) throw new Error('密码已更新，但登录账号有变化，请重新登录确认。')
  return 'ok'
}
