import { isPwaStandalone } from './pwaUpdate'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import { erpnextBoot } from './erpnext/session'
import { enabledBlocksOf, viewBlockVisible } from './viewCatalogNavigation'

const CONTROL_ROOM_PREFERENCE_KEY = 'bizhub.product-surface.control-room'

const DESKTOP_PRODUCT_SESSION_KEY = 'bizhub.product-surface.desktop'

// Views the catalog marks surface.desktop=false stay off installed clients
// (Desktop shell and installed PWA), including their /legacy aliases.
const WEB_ONLY_PATHS = new Set(
  VIEW_CATALOG
    .filter((view) => !view.surface.desktop)
    .flatMap((view) => [view.route_path, `/legacy${view.route_path}`]),
)

export function selectDesktopProductForSession() {
  if (typeof window === 'undefined') return
  window.sessionStorage.setItem(DESKTOP_PRODUCT_SESSION_KEY, '1')
}

export function hasSelectedDesktopProductForSession() {
  if (typeof window === 'undefined') return false
  return window.sessionStorage.getItem(DESKTOP_PRODUCT_SESSION_KEY) === '1'
}

export function selectControlRoomProduct(selected = true) {
  if (typeof window === 'undefined') return
  try {
    if (selected) window.localStorage.setItem(CONTROL_ROOM_PREFERENCE_KEY, '1')
    else window.localStorage.removeItem(CONTROL_ROOM_PREFERENCE_KEY)
  } catch { /* Storage restrictions must not prevent opening the requested route. */ }
}

export function preferredProductLandingPath(): string | null {
  if (typeof window === 'undefined' || isBizHubDesktopShell()) return null
  try {
    return window.localStorage.getItem(CONTROL_ROOM_PREFERENCE_KEY) === '1' ? '/dashboard/marvis' : null
  } catch { return null }
}

export function isBizHubDesktopShell() {
  return typeof window !== 'undefined' && typeof window.bizhubDesktop?.getInfo === 'function'
}

// 企业配置没开的业务块：这条路径上登记的页全被筛掉才藏（同一路径挂几页时有一页开着就留）。
function hiddenByBlocks(path: string) {
  const views = VIEW_CATALOG.filter((view) => view.route_path === path)
  if (!views.length) return false
  const blocks = enabledBlocksOf(erpnextBoot.value?.bizhub_profile_pack)
  return !views.some((view) => viewBlockVisible(view, blocks))
}

export function canExposePathOnCurrentSurface(path: string) {
  const normalizedPath = path.replace(/\/+$/, '') || '/'
  if (hiddenByBlocks(normalizedPath)) return false
  const installedSurface = isPwaStandalone() || isBizHubDesktopShell()
  return !installedSurface || !WEB_ONLY_PATHS.has(normalizedPath)
    || (!isBizHubDesktopShell() && preferredProductLandingPath() === normalizedPath)
}

// 在线试用版（trial.html，vite.trial.config.ts 把站点根设成 /bizhub/try/app/）：本机只读演示，请求不出浏览器。
// 现场去服务器搜、开麦这类试用包里没录的远程动作，页面看到这里为真就不发（官网试用保持零外部请求）。
const ONLINE_TRIAL = import.meta.env.BASE_URL.startsWith('/bizhub/try/')
export function isOnlineTrial(): boolean {
  return ONLINE_TRIAL
}
