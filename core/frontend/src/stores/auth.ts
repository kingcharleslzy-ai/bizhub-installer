import { computed, readonly, ref } from 'vue'
import { resolveApiBase } from '../api/base'
import { clearUserScopedBrowserState } from '../clientState'
import { ensureErpnextSession, resetErpnextSession, withSessionTimeout } from '../erpnext/session'
import { DESKTOP_PATH_PERMISSIONS, DESKTOP_ROLE_LANDINGS, PUBLIC_SITE_HOSTNAME } from '@bizhub-desktop-profile/routes'
import type { RoleLanding } from '@/profileContract'

export type SiteStage =
  | 'new_install'
  | 'backup_pending_drill'
  | 'backup_lease_expired'
  | 'recovered_paused'
  | 'live'
export type EffectiveSiteStage = SiteStage | 'blocked' | null

const VALID_SITE_STAGES = new Set<SiteStage>([
  'new_install',
  'backup_pending_drill',
  'backup_lease_expired',
  'recovered_paused',
  'live',
])

const ACCOUNT_NAME_STORAGE_KEY = 'bizhub_account_name'
const ACCESS_PROFILE_STORAGE_KEY = 'bizhub_access_profile'
export const ACCESS_PROFILE_VERSION = 1
export const DEFAULT_ACCOUNT_NAME = 'Charles'

// 权限名由后端账号资料给出；通用外壳不列企业专有的权限名。
export type AppPermission = string

export type AccessProfile = {
  version: number
  roles: string[]
  permissions: string[]
}

const EMPTY_ACCESS_PROFILE: AccessProfile = {
  version: ACCESS_PROFILE_VERSION,
  roles: [],
  permissions: [],
}

// 通用页面要求的权限（前缀匹配）；企业页面的由企业定制层声明，按路径前缀从长到短优先匹配（同长时企业层优先）。
const PATH_PERMISSIONS: Array<[prefix: string, permissions: AppPermission[]]> = [
  // 员工手动录入（事项 #220）：电脑录入工作台只认录入权；手机记一笔由挂载该路由的档案声明；录入开关关着谁都没有这项权（所有者 12-13 拍板一）。
  ['/entry', ['entry.write']],
  ['/mobile/production', ['growth.read', 'processing.read']],
  ['/mobile/business', ['sales.read', 'procurement.read', 'inventory.read']],
  ['/mobile/todo', ['alerts.read', 'messages.review']],
  ['/mobile/agents', ['alerts.read']],
  ['/mobile/ask', ['alerts.read']],
  ['/mobile', [
    'sales.read',
    'procurement.read',
    'inventory.read',
    'messages.review',
    'operations.read',
    'alerts.read',
    'dashboard.read',
  ]],
  ['/logistics', ['operations.read']],
  ['/supervisor', ['alerts.read']],
  ['/agents', ['alerts.read']],
  ['/messages', ['dashboard.read', 'messages.review']],
  ['/procurement', ['procurement.read']],
  ['/sales', ['sales.read']],
  ['/inventory', ['inventory.read']],
  ['/ops', ['operations.read']],
  ['/attendance', ['operations.read']],
  ['/office', ['operations.read']],
]

const ROUTE_PERMISSIONS = [...DESKTOP_PATH_PERMISSIONS, ...PATH_PERMISSIONS]
  .sort((a, b) => b[0].length - a[0].length)

// 登录只认 ERPNext（拿掉老库第 4 块）：浏览器带着 ERPNext 的登录凭证（同网址下的小饼干）调我们后端，后端转问 ERPNext 是谁。
// 本地只留后端回的账号资料（/api/auth/me，给页面同步判断能开哪些页），不留任何凭证。
const CSRF_HEADER = 'X-Frappe-CSRF-Token'
export const realtimeSite = ref('')
const currentDeskRole = ref('')
export const deskRole = readonly(currentDeskRole)
// 本人能不能自己改密码：只认后端 /api/auth/me 核过的结果（没挂接口钥匙、不是程序号和电视共用号，事项 #241）。
// 前端读不到普通员工的钥匙栏，不自己猜；拿不到就当不能改。
const selfPasswordChange = ref(false)
export const selfPasswordChangeAllowed = readonly(selfPasswordChange)
const siteStage = ref<EffectiveSiteStage>(null)
export const currentSiteStage = readonly(siteStage)
const backupFailedInLive = ref(false)
export const siteBackupWarning = readonly(backupFailedInLive)
const genericRuntime = ref(!PUBLIC_SITE_HOSTNAME)
export const isGenericSite = readonly(genericRuntime)
let siteStageAbsent = Boolean(PUBLIC_SITE_HOSTNAME)

let sessionMode: 'erpnext' | null = null
export type SessionStatus = AccountReadResult['status'] | 'site_staged'
let sessionPromise: Promise<SessionStatus> | null = null
let sessionRevision = 0

// 同步判断（导航栏、角标等）：后端确认过的账号资料还在就算登录着；每次打开页面路由守卫先 ensureSession() 向后端核一次。
export function isAuthenticated(): boolean {
  return !!storedAccessProfile()
}

// 调我们后端时统一加的头（唯一一处）：ERPNext 登录着就带防伪令牌（写入类请求后端要它，别的网站发不出这个头）。
export function authHeaders(): Record<string, string> {
  return window.csrf_token ? { [CSRF_HEADER]: window.csrf_token } : {}
}

function accountNameFromLoginPayload(payload: unknown): string {
  if (!payload || typeof payload !== 'object') return DEFAULT_ACCOUNT_NAME
  const source = payload as Record<string, unknown>
  const account = source.account && typeof source.account === 'object'
    ? source.account as Record<string, unknown>
    : null
  const candidates = [source.account_name, source.display_name, source.username, account?.name]
  const accountName = candidates.find((value) => typeof value === 'string' && value.trim())
  return typeof accountName === 'string' ? accountName.trim() : DEFAULT_ACCOUNT_NAME
}

function stringList(value: unknown): string[] {
  if (!Array.isArray(value)) return []
  return value
    .map((item) => String(item || '').trim())
    .filter(Boolean)
    .filter((item, index, values) => values.indexOf(item) === index)
}

function accessProfileFromLoginPayload(payload: unknown): AccessProfile | null {
  if (!payload || typeof payload !== 'object') return null
  const source = payload as Record<string, unknown>
  const account = source.account && typeof source.account === 'object'
    ? source.account as Record<string, unknown>
    : null
  const rawPermissions = Array.isArray(source.permissions) ? source.permissions : account?.permissions
  const rawRoles = Array.isArray(source.roles) ? source.roles : account?.roles
  const version = Number(source.access_profile_version ?? account?.access_profile_version)
  const roles = stringList(rawRoles)
  const permissions = stringList(rawPermissions)
  if (version !== ACCESS_PROFILE_VERSION || !roles.length || !permissions.length) return null
  return { version, roles, permissions }
}

function saveAccountProfile(payload: unknown): boolean {
  const accessProfile = accessProfileFromLoginPayload(payload)
  if (!accessProfile) return false
  const raw = JSON.stringify(accessProfile)
  // 资料真的变了（新登录、换账号）版本才前进；同一账号后台重核回来的一样，不算换账号。
  if (localStorage.getItem(ACCESS_PROFILE_STORAGE_KEY) !== raw) {
    localStorage.setItem(ACCESS_PROFILE_STORAGE_KEY, raw)
    accessProfileVersion.value += 1
  }
  localStorage.setItem(ACCOUNT_NAME_STORAGE_KEY, accountNameFromLoginPayload(payload))
  return true
}

export function getCurrentAccountName(): string {
  const accountName = localStorage.getItem(ACCOUNT_NAME_STORAGE_KEY)?.trim()
  if (accountName) return accountName
  return isAuthenticated() ? DEFAULT_ACCOUNT_NAME : ''
}

export function getCurrentAccessProfile(): AccessProfile {
  return storedAccessProfile() || EMPTY_ACCESS_PROFILE
}

function storedAccessProfile(): AccessProfile | null {
  const raw = localStorage.getItem(ACCESS_PROFILE_STORAGE_KEY)
  if (!raw) return null
  try {
    const source = JSON.parse(raw) as Partial<AccessProfile>
    const roles = stringList(source.roles)
    const permissions = stringList(source.permissions)
    if (source.version !== ACCESS_PROFILE_VERSION || !roles.length || !permissions.length) return null
    return { version: ACCESS_PROFILE_VERSION, roles, permissions }
  } catch {
    return null
  }
}

// 账号资料的版本号：登录成功、退出、换账号时前进。localStorage 不是响应式源，放在 computed 里读权限
// （读单故障开不开、导航角标）得靠它才会重算；不然在登录页算成 false 后就一直缓存，登录后不刷新页面就再也读不到。
const accessProfileVersion = ref(0)
export const authEpoch = readonly(accessProfileVersion)
const currentPermissions = computed(() => {
  accessProfileVersion.value
  return getCurrentAccessProfile().permissions
})

export function hasPermission(permission: string): boolean {
  const permissions = currentPermissions.value
  return permissions.includes('*') || permissions.includes(permission)
}

export function requiredPermissionForPath(path: string): AppPermission | null {
  return requiredPermissionsForPath(path)[0] || null
}

export function requiredPermissionsForPath(path: string): AppPermission[] {
  const normalized = path.replace(/^\/legacy(?=\/|$)/, '') || '/'
  const matched = ROUTE_PERMISSIONS.find(([prefix]) => normalized === prefix || normalized.startsWith(`${prefix}/`))
  return matched?.[1] || []
}

// 录入权（事项 #220）：录单账号只有这一项，后端除录入接口和本人资料外一律 403（backend/routers/auth.py）。
export const ENTRY_PERMISSION = 'entry.write'

// 只有录入权的账号：页面默认全拒，只开录入页（没登记权限的页如设置、规则地图也不开，那些页的读数后端会拒）。
export function isEntryOnlyAccount(): boolean {
  const permissions = currentPermissions.value
  return permissions.length > 0 && permissions.every(permission => permission === ENTRY_PERMISSION)
}

export function canAccessPath(path: string): boolean {
  const permissions = requiredPermissionsForPath(path)
  if (hasPermission('desk.open')) return path === '/settings'
  if (isEntryOnlyAccount()) return permissions.includes(ENTRY_PERMISSION) || (path === '/settings' && !!deskRole.value)
  return !permissions.length || permissions.some(hasPermission)
}

// 这个账号的角色在企业配置里有专门的落脚页（比如只读查看的电视账号先进大屏）：返回那一页、叫法和电视用法。
export function roleLanding(): RoleLanding | null {
  for (const role of getCurrentAccessProfile().roles) {
    const landing = DESKTOP_ROLE_LANDINGS[role]
    if (landing && canAccessPath(landing.path)) return landing
  }
  return null
}

const authApiBase = resolveApiBase()

type AccountReadResult =
  | { status: 'ok'; account: { desk_role?: string; erpnext_site?: string; self_password_change_allowed?: boolean; generic_runtime?: boolean } }
  | { status: 'unauthorized' }
  | { status: 'forbidden' }
  | { status: 'transient_error' }

type SiteStageProbe = SiteStage | 'blocked' | 'absent' | 'transient_error'

async function readSiteStage(): Promise<SiteStageProbe> {
  if (PUBLIC_SITE_HOSTNAME) {
    siteStage.value = null
    backupFailedInLive.value = false
    return 'absent'
  }
  try {
    return await withSessionTimeout(async (signal): Promise<SiteStageProbe> => {
      const response = await fetch('/backup-status.json', {
        cache: 'no-store',
        credentials: 'omit',
        headers: { Accept: 'application/json' },
        signal,
      })
      if (response.status >= 500 || response.status === 408 || response.status === 429) {
        return 'transient_error'
      }
      const contentType = (response.headers.get('content-type') || '').toLowerCase()
      if (!response.ok || !contentType.includes('application/json')) {
        siteStage.value = 'blocked'
        backupFailedInLive.value = false
        genericRuntime.value = true
        return 'blocked'
      }
      const payload = (await response.json()) as Record<string, unknown> | null
      const rawStage = payload && typeof payload === 'object' ? payload.site_stage : undefined
      if (typeof rawStage === 'string' && VALID_SITE_STAGES.has(rawStage as SiteStage)) {
        const resolved = rawStage as SiteStage
        siteStage.value = resolved
        backupFailedInLive.value = resolved === 'live' && payload?.status === 'failed'
        genericRuntime.value = true
        return resolved
      }
      // 通用站缺少或返回未知 site_stage 一律 fail-closed，绝不误放欢迎页或退回无门禁登录。
      siteStage.value = 'blocked'
      backupFailedInLive.value = false
      genericRuntime.value = true
      return 'blocked'
    })
  } catch {
    return 'transient_error'
  }
}

async function readAccount(): Promise<AccountReadResult> {
  try {
    return await withSessionTimeout(async (signal): Promise<AccountReadResult> => {
      const response = await fetch(`${authApiBase}/api/auth/me`, {
        credentials: 'include',
        headers: { Accept: 'application/json' },
        signal,
      })
      if (response.status === 401) return { status: 'unauthorized' }
      if (response.status === 403) return { status: 'forbidden' }
      if (response.status === 200) return { status: 'ok', account: await response.json() }
      return { status: 'transient_error' }
    })
  } catch {
    return { status: 'transient_error' }
  }
}

async function resolveSession(): Promise<SessionStatus> {
  const revision = sessionRevision
  const stage = siteStageAbsent ? 'absent' : await readSiteStage()
  if (revision !== sessionRevision) return 'transient_error'
  if (stage === 'transient_error') return 'transient_error'
  if (stage !== 'absent' && stage !== 'live') {
    clearSession(true)
    return 'site_staged'
  }
  const [, result] = await Promise.all([ensureErpnextSession(), readAccount()])
  if (revision !== sessionRevision) return 'transient_error'
  // 临时失败保留本机资料供恢复，但不能凭旧权限放行业务页面。重试由错误页统一接管。
  if (result.status === 'transient_error') return result.status
  if (result.status !== 'ok' || !saveAccountProfile(result.account)) {
    clearSession(true)
    return result.status === 'unauthorized' ? 'unauthorized' : 'forbidden'
  }
  realtimeSite.value = result.account.erpnext_site || window.location.hostname
  currentDeskRole.value = result.account.desk_role || ''
  selfPasswordChange.value = result.account.self_password_change_allowed === true
  if (typeof result.account.generic_runtime === 'boolean') {
    genericRuntime.value = result.account.generic_runtime || siteStage.value !== null
  }
  sessionMode = 'erpnext'
  return 'ok'
}

// 改完自己的密码或重核站点状态时调：重取备份阶段、启动读口和 /api/auth/me 再核一次身份。
export function reverifySession(): Promise<SessionStatus> {
  siteStageAbsent = Boolean(PUBLIC_SITE_HOSTNAME)
  sessionRevision += 1
  sessionPromise = null
  sessionMode = null
  resetErpnextSession()
  return ensureSession()
}

// 路由守卫和登录共用同一次核验，只有正式确认身份和权限后才放行。
export function ensureSession(): Promise<SessionStatus> {
  if (sessionMode) return Promise.resolve('ok')
  if (!sessionPromise) {
    const pending = resolveSession().finally(() => {
      if (sessionPromise === pending) sessionPromise = null
    })
    sessionPromise = pending
  }
  return sessionPromise
}

async function confirmLogin() {
  clearSession()
  resetErpnextSession()
  const status = await ensureSession()
  if (status === 'ok') return
  if (status === 'transient_error') throw new Error('登录已提交，但核对账号身份时网络中断，请重试')
  throw new Error('这个账号没有 BizHub 的使用权限')
}

// 用 ERPNext 自带的登录接口登录（账号＋密码），成功后再向后端核一次账号资料。
export async function loginWithErpnext(account: string, password: string): Promise<void> {
  let response: Response
  try {
    response = await fetch('/api/method/login', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json' },
      body: JSON.stringify({ usr: account, pwd: password }),
    })
  } catch {
    throw new Error('连不上服务器，请检查网络后再试')
  }
  if (response.status === 401 || response.status === 403) throw new Error('账号或密码不对')
  if (response.status === 429) throw new Error('登录尝试过多，请稍后再试')
  if (!response.ok) throw new Error('登录失败，请稍后再试')
  await confirmLogin()
}

// 扫码登录：已登录手机出示的一次性登录码，在确认页点“确认登录”时调（后端 bizhub_erp.api.device_login，议题 #3990）。
// 成功后和输密码登录一样，再向后端核一次账号资料。
export async function loginWithDeviceCode(key: string): Promise<void> {
  let response: Response
  try {
    response = await fetch('/api/method/bizhub_erp.api.device_login', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', Accept: 'application/json', ...authHeaders() },
      body: JSON.stringify({ key }),
    })
  } catch {
    throw new Error('连不上服务器，请检查网络后再试')
  }
  if (response.status === 401 || response.status === 403) throw new Error('这张码已失效，请在手机上换一张再扫')
  if (response.status === 429) throw new Error('扫码登录次数过多，请稍后再试')
  if (!response.ok) throw new Error('登录失败，请稍后再试')
  await confirmLogin()
}

// 登录失效（后端回 401／403）时只清本地，不去退 ERPNext。
export function clearSession(preserveStage = false) {
  realtimeSite.value = ''
  currentDeskRole.value = ''
  selfPasswordChange.value = false
  if (!preserveStage) {
    siteStage.value = null
    backupFailedInLive.value = false
  }
  sessionRevision += 1
  sessionPromise = null
  sessionMode = null
  localStorage.removeItem(ACCOUNT_NAME_STORAGE_KEY)
  localStorage.removeItem(ACCESS_PROFILE_STORAGE_KEY)
  accessProfileVersion.value += 1
  clearUserScopedBrowserState()
}

// 点“退出”：先让后端立即作废这张 ERPNext 凭证，再调 ERPNext 自带退出。
export async function logout() {
  const headers = authHeaders()
  async function confirmLogout(url: string) {
    let response: Response
    try {
      response = await withSessionTimeout((signal) => fetch(url, {
        method: 'POST', credentials: 'include', headers, redirect: 'error', signal,
      }))
    } catch {
      throw new Error('未能确认退出，请检查网络后再试。')
    }
    if (response.status === 403 && (await readAccount()).status === 'unauthorized') return
    if (!response.ok && response.status !== 401) {
      throw new Error('服务器未确认退出，请稍后重试。')
    }
  }
  await confirmLogout(`${authApiBase}/api/auth/logout`)
  await confirmLogout('/api/method/logout')
  clearSession()
  resetErpnextSession()
}
