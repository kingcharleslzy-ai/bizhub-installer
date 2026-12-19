<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import type { Component } from 'vue'
import { computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, provide, ref, shallowRef, watch } from 'vue'
import { RouterLink, RouterView, useRoute, useRouter } from 'vue-router'
import { useI18n } from 'vue-i18n'
import ReadFailureGate from '@bizhub-shared/components/ReadFailureGate.vue'
import PwaNotificationSettings from '@bizhub-shared/components/PwaNotificationSettings.vue'
import {
  Activity,
  Bell,
  Bot,
  BriefcaseBusiness,
  Flame,
  Inbox,
  LogOut,
  Mail,
  ChevronsUpDown,
  PanelLeftClose,
  PanelLeftOpen,
  PanelRightOpen,
  Monitor,
  Package,
  RefreshCw,
  Scissors,
  Search,
  Settings,
  ShoppingCart,
  Sparkles,
  TrendingUp,
  TriangleAlert,
  NotebookPen,
  Truck,
  Waypoints,
} from '@lucide/vue'
import { DESKTOP_HOME_PATH } from '@bizhub-desktop-profile/routes'
import { getSupervisorAlerts, getSupervisorViews } from './api'
import type { ViewCatalogEntry } from './profileContract'
import { sectionBadgeKey, toPositiveCount, useNavBadges, type NavBadge } from './composables/useNavBadges'
import { useDesktopAttention } from './composables/useDesktopAttention'
import { useWindowChrome } from './composables/useWindowChrome'
import UiDetailPanel from './components/ui/UiDetailPanel.vue'
import CrystalProfileLookup from './components/CrystalProfileLookup.vue'
import ReadBlock from './erpnext/ReadBlock.vue'
import { erpnextBoot } from './erpnext/session'
import { activeDesktopCrystal, bindCrystalCardEvents, closeDesktopCrystal } from './adapters/businessCardNavigation'
import { activeErpDocument } from './erpnext/documentCard'
import { canExposePathOnCurrentSurface, isBizHubDesktopShell, isOnlineTrial } from './productSurface'
import { isPwaStandalone } from './pwaUpdate'
import { authEpoch, canAccessPath, currentSiteStage, ENTRY_PERMISSION, getCurrentAccountName, hasPermission, isAuthenticated, isEntryOnlyAccount, isGenericSite, logout, siteBackupWarning } from './stores/auth'
import { desktopNotificationBridge, pausePwaNotifications, type PwaNotificationState } from '@bizhub-shared/pwaNotifications'
import CardActionDialog from './components/CardActionDialog.vue'
import DirectorLauncher from './components/DirectorLauncher.vue'
import SupervisorSidebar from './components/supervisor/SupervisorSidebar.vue'
import { useSupervisorStore } from './composables/useSupervisorStore'
import PrivacyEyeToggle from './components/ui/PrivacyEyeToggle.vue'
import { useScreenAccount } from './composables/useScreenAccount'
import BosMark from './components/BosMark.vue'
import RestoredDataNotice from './components/RestoredDataNotice.vue'
import UiIconButton from './components/ui/UiIconButton.vue'
import { settingsShellKey } from './composables/settingsShell'
import { aiBadgeKey, type AiBadgeAlert } from './components/agent-team/agentTeamDisplay'
import { startClientPreferences, useClientPreferences } from './composables/useClientPreferences'
import { Dropdown, toast, ToastProvider, Tooltip } from 'frappe-ui'
import { clearDockStorage } from './directorSession'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import {
  buildExtHref,
  deriveModuleNavGroups,
  deriveSectionNavItems,
  extractRuntimeExtViews,
  isExtViewPath,
  isSectionItemActive,
  type CatalogModuleNavItem,
  type CatalogSectionNavItem,
} from './viewCatalogNavigation'

// 全站单据卡（#4009）：点开单据才加载。
const ErpnextDocumentCard = defineAsyncComponent(() => import('./components/ErpnextDocumentCard.vue'))
const route = useRoute()
const { t } = useI18n()
const router = useRouter()
const stopCardRoute = bindCrystalCardEvents(router)
onBeforeUnmount(stopCardRoute)
const sidebarOpen = ref(false)

// ---- 左侧导航收起和拖宽 ----
// 写法照 Frappe CRM（github.com/frappe/crm develop 分支，和 frappe-ui 1.2.0 同期）的两个小零件：
// frontend/src/components/Layouts/SidebarEdge.vue（边缘悬停出按钮、点一下收起）和 frontend/src/components/Resizer.vue
// （按下把手跟着鼠标改宽度、放手存本机、靠近默认值吸附）。它们靠 Tailwind，我们没装，改成自己的类名和设计变量。
// 宽度和收起状态存本机（localStorage），读不到或不在范围内就用默认；窄屏（手机抽屉）不受影响。
// 存本机的键名：纯界面偏好，退出账号时不清。
const SIDEBAR_WIDTH_KEY = 'bizhub.desktop.sidebar-width.v1'
const SIDEBAR_COLLAPSED_KEY = 'bizhub.desktop.sidebar-collapsed.v1'
// 默认 184（所有者 12-06 嫌 212 偏宽；常见桌面应用侧栏约 180～220，取偏窄一档），可拖到 160～320。
const SIDEBAR_DEFAULT = 184
const SIDEBAR_MIN = 160
// 以前“恢复默认”存下的旧默认值，当没拖过处理。
const SIDEBAR_OLD_DEFAULT = 212
const SIDEBAR_MAX = 320
const SIDEBAR_COLLAPSED_WIDTH = 56
function readSidebarWidth() {
  try {
    const value = Number(window.localStorage.getItem(SIDEBAR_WIDTH_KEY))
    return value >= SIDEBAR_MIN && value <= SIDEBAR_MAX && value !== SIDEBAR_OLD_DEFAULT ? value : SIDEBAR_DEFAULT
  } catch {
    return SIDEBAR_DEFAULT
  }
}
function readSidebarCollapsed() {
  try {
    return window.localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === '1'
  } catch {
    return false
  }
}
function saveSidebar(key: string, value: string) {
  try {
    window.localStorage.setItem(key, value)
  } catch {
    // 本机存不了（隐私模式）就只在这次打开里记住。
  }
}
const sidebarWidth = ref(readSidebarWidth())
const sidebarCollapsed = ref(readSidebarCollapsed())
const sidebarResizing = ref(false)
// 按展开后的两栏预留宽度计算，避免自动收合改变测量结果、反复开合。
const shell = ref<HTMLElement | null>(null)
const shellWidth = ref(typeof document === 'undefined' ? 0 : document.documentElement.clientWidth)
watch(shell, (el, _, onCleanup) => {
  if (!el) return
  const observer = new ResizeObserver(([entry]) => { if (entry) shellWidth.value = entry.contentRect.width })
  observer.observe(el)
  onCleanup(() => observer.disconnect())
})
const compactDesktopViewport = computed(() => shellWidth.value - sidebarWidth.value - supervisorWidth.value < 4 * 180 + 56)
const userExpandedInCompact = ref(false)
const effectiveSidebarCollapsed = computed(() => (
  sidebarCollapsed.value
  || (compactDesktopViewport.value && showSupervisorDock.value && !userExpandedInCompact.value)
))
// 顶上那一条给桌面客户端的窗口按钮让位（左：macOS 三个按钮；右：Windows“- □ ×”），宽度见 useWindowChrome。
const { leadingInset: chromeLeadingInset, trailingInset: chromeTrailingInset } = useWindowChrome()
// macOS 窗口态三个按钮比收起后的窄栏还宽：展开按钮只能挪到右边顶栏、紧跟在按钮后面；其他情况它留在窄栏正中，和下面一列图标对齐。
const chromeLeadOverflow = computed(() => chromeLeadingInset.value > SIDEBAR_COLLAPSED_WIDTH)
const layoutStyle = computed(() => ({
  '--sidebar-width': `${effectiveSidebarCollapsed.value ? SIDEBAR_COLLAPSED_WIDTH : sidebarWidth.value}px`,
  // 总管边栏展开时贴着窗口右边：Windows 窗口态整栏再加宽“- □ ×”那 138 像素让给它们，总管顶栏里能用的宽度和其他平台一样。
  '--supervisor-dock-width': showSupervisorDock.value ? `${supervisorWidth.value + chromeTrailingInset.value}px` : '0px',
  '--shell-chrome-left': `${chromeLeadingInset.value}px`,
  '--shell-chrome-right': `${chromeTrailingInset.value}px`,
}))
function toggleSidebarCollapsed() {
  if (!sidebarCollapsed.value && compactDesktopViewport.value && showSupervisorDock.value) {
    userExpandedInCompact.value = !userExpandedInCompact.value
    return
  }
  userExpandedInCompact.value = sidebarCollapsed.value && compactDesktopViewport.value && showSupervisorDock.value
  sidebarCollapsed.value = !sidebarCollapsed.value
  saveSidebar(SIDEBAR_COLLAPSED_KEY, sidebarCollapsed.value ? '1' : '0')
}
function startSidebarResize(event: PointerEvent) {
  if (effectiveSidebarCollapsed.value || event.button !== 0) return
  event.preventDefault()
  const startX = event.clientX
  const startWidth = sidebarWidth.value
  sidebarResizing.value = true
  const move = (moveEvent: PointerEvent) => {
    let next = Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, startWidth + moveEvent.clientX - startX))
    if (Math.abs(next - SIDEBAR_DEFAULT) <= 10) next = SIDEBAR_DEFAULT
    sidebarWidth.value = Math.round(next)
  }
  const stop = () => {
    sidebarResizing.value = false
    saveSidebar(SIDEBAR_WIDTH_KEY, String(sidebarWidth.value))
    window.removeEventListener('pointermove', move)
    window.removeEventListener('pointerup', stop)
    window.removeEventListener('pointercancel', stop)
  }
  window.addEventListener('pointermove', move)
  window.addEventListener('pointerup', stop)
  window.addEventListener('pointercancel', stop)
}
function resetSidebarWidth() {
  sidebarWidth.value = SIDEBAR_DEFAULT
  saveSidebar(SIDEBAR_WIDTH_KEY, String(SIDEBAR_DEFAULT))
}
// 键盘也能拖：把手拿到焦点后左右方向键每次 8 像素。
function nudgeSidebar(delta: number) {
  sidebarWidth.value = Math.min(SIDEBAR_MAX, Math.max(SIDEBAR_MIN, sidebarWidth.value + delta))
  saveSidebar(SIDEBAR_WIDTH_KEY, String(sidebarWidth.value))
}
const supervisorAlert = ref<{ critical_count?: number; warning_count?: number; alerts?: AiBadgeAlert[] } | null>(null)
const supervisorAlertState = ref<'idle' | 'ready' | 'error'>('idle')
let supervisorAlertTimer: number | null = null
const immersiveRouteNames = new Set(['dashboard-marvis', 'legacy-dashboard-marvis'])
const isImmersiveRoute = computed(() => immersiveRouteNames.has(String(route.name || '')))
// 只有录入权的账号开录入页不带侧栏（侧栏的角标、告警读数后端对录单账号一律拒，事项 #220）。
const isStandaloneRoute = computed(() => route.name === 'app-error' || (route.name === 'access-denied' && !isAuthenticated())
  || (route.name === 'opening' && (!isAuthenticated() || (currentSiteStage.value !== null && currentSiteStage.value !== 'live')))
  || (route.name === 'entry-workbench' && isEntryOnlyAccount()))
const isMobileProductRoute = computed(() => {
  const path = route.path.toLowerCase()
  return path === '/mobile' || path.startsWith('/mobile/') || String(route.name || '').startsWith('mobile-')
})
watch(() => route.path, () => closeDesktopCrystal(false))
const isContainedScrollRoute = computed(() => route.meta.scrollMode === 'contained')
const isWideContainedScrollRoute = computed(() => route.meta.scrollMode === 'contained-wide')
const activePath = computed(() => normalizeCurrentPath(route.path))
const routeViewport = ref<HTMLElement | null>(null)
const accountName = computed(() => getCurrentAccountName())
const isDesktopShell = isBizHubDesktopShell()
// 新版客户端能弹系统通知：沿用同一个“通知设置”，由客户端弹；老客户端不显示。
const desktopNotificationsSupported = isDesktopShell && desktopNotificationBridge() !== null
const desktopAttention = useDesktopAttention(router)
onBeforeUnmount(startClientPreferences())
const { checkWebUpdate } = useClientPreferences()
const notificationState = ref<PwaNotificationState>({
  phase: 'disabled', message: '开启系统通知', enabled: false, busy: false,
  topics: ['system_critical', 'urgent_attention', 'review_required'],
  allowedTopics: ['system_critical', 'urgent_attention', 'review_required'],
})

type SectionNavItem = CatalogSectionNavItem

type ModuleNavItem = Omit<CatalogModuleNavItem, 'icon'> & {
  icon: Component
  active: () => boolean
}

const {
  navBadges,
  navWatchCounts,
  startNavBadges,
  scheduleInitialNavBadges,
  stopNavBadges,
  resetNavBadges,
} = useNavBadges({ isStandaloneRoute, isImmersiveRoute, isMobileProductRoute })

// 智能助手页按角标同一份读数列出是哪几件事（设备间门牌和卡片）。
provide(aiBadgeKey, computed(() => ({
  alerts: (supervisorAlert.value?.alerts || []).filter((item) => item?.severity === 'critical' || item?.severity === 'warning'),
  sync: navBadges.value['/ops/external-sync'] || null,
  failed: supervisorAlertState.value === 'error',
})))

// 左侧导航的图标：名字由各模块的导航登记给（backend/kernel/ui_shell/view_navigation.py 等），这里只认这几个。
const NAV_ICONS: Record<string, Component> = {
  Activity,
  BriefcaseBusiness,
  Flame,
  Inbox,
  Mail,
  Monitor,
  NotebookPen,
  Package,
  Scissors,
  ShoppingCart,
  Sparkles,
  TrendingUp,
  TriangleAlert,
  Truck,
  Waypoints,
}

const supervisorExtViews = shallowRef<ViewCatalogEntry[] | null>(null)
let extViewsLoadedFor: string | null = null
let extViewsRequestSeq = 0
const runtimeExtViews = computed<ViewCatalogEntry[]>(() => {
  if (supervisorExtViews.value !== null) return supervisorExtViews.value
  const pack = erpnextBoot.value?.bizhub_profile_pack as { customViews?: unknown } | null | undefined
  return extractRuntimeExtViews(pack?.customViews, VIEW_CATALOG)
})
const effectiveViewCatalog = computed<readonly ViewCatalogEntry[]>(() => (
  runtimeExtViews.value.length ? [...VIEW_CATALOG, ...runtimeExtViews.value] : VIEW_CATALOG
))

function canAccessViewPath(path: string): boolean {
  const extView = runtimeExtViews.value.find((item) => item.route_path === path)
  if (!extView) return canAccessPath(path)
  if (hasPermission('desk.open')) return false
  if (isEntryOnlyAccount()) return extView.permissions.includes(ENTRY_PERMISSION)
  return !extView.permissions.length || extView.permissions.some(hasPermission)
}

function canExposeViewPath(path: string): boolean {
  const extView = runtimeExtViews.value.find((item) => item.route_path === path)
  if (!extView) return canExposePathOnCurrentSurface(path)
  const installedSurface = isPwaStandalone() || isBizHubDesktopShell()
  return !installedSurface || extView.surface.desktop
}

const navAccess = { canAccessPath: canAccessViewPath, canExposePath: canExposeViewPath }

function normalizeCurrentPath(path: string) {
  const withoutLegacy = path.replace(/^\/legacy(?=\/|$)/, '') || '/'
  return withoutLegacy === '/' ? DESKTOP_HOME_PATH : withoutLegacy
}

// Sidebar is derived from the generated view catalog (nav fields) plus validated
// runtime /ext/* customViews projected for the current login; badges stay on the badge pipeline below.
const sectionNavItems = computed<SectionNavItem[]>(() => deriveSectionNavItems(effectiveViewCatalog.value, activePath.value, navAccess))

function isSectionActive(prefix: string) {
  return activePath.value === prefix || activePath.value.startsWith(`${prefix}/`)
}

function isAiActive() {
  return isSectionActive('/agents')
}

type ModuleNavGroup = {
  label: string
  items: ModuleNavItem[]
}

// 一级入口按地址最贴近的前缀亮：在 /messages/review（消息）时，/messages（公司动态）不跟着亮。
function longestActivePrefix(groups: ReturnType<typeof deriveModuleNavGroups>) {
  return groups.flatMap((group) => group.items.flatMap((item) => item.activePrefixes))
    .filter((prefix) => isSectionActive(prefix))
    .reduce((longest, prefix) => (prefix.length > longest.length ? prefix : longest), '')
}

const moduleNavGroups = computed<ModuleNavGroup[]>(() => deriveModuleNavGroups(effectiveViewCatalog.value, navAccess)
  .map((group, _index, groups) => ({
    label: group.label,
    items: group.items.map((item) => {
      const icon = Object.prototype.hasOwnProperty.call(NAV_ICONS, item.icon) ? NAV_ICONS[item.icon]! : Waypoints
      return {
        ...item,
        icon,
        active: () => item.activePrefixes.includes(longestActivePrefix(groups)),
      }
    }),
  })))

function isSectionNavItemActive(item: SectionNavItem) {
  return isSectionItemActive(item, activePath.value)
}

const showSectionNav = computed(() => sectionNavItems.value.length > 0)

const supervisorBadgeText = computed(() => {
  if (supervisorAlertState.value === 'error') return '!'
  const critical = Number(supervisorAlert.value?.critical_count || 0)
  const warning = Number(supervisorAlert.value?.warning_count || 0)
  if (critical > 0) return String(critical)
  if (warning > 0) return String(warning)
  return ''
})

const supervisorBadgeClass = computed(() => {
  if (supervisorAlertState.value === 'error') return 'unknown'
  return Number(supervisorAlert.value?.critical_count || 0) > 0 ? 'danger' : 'warning'
})

function badgeFor(key?: string) {
  if (!key) return null
  if (key === 'ai') {
    const critical = toPositiveCount(supervisorAlert.value?.critical_count)
    const warning = toPositiveCount(supervisorAlert.value?.warning_count)
    if (critical > 0) return { count: critical, tone: 'danger' as const }
    const syncBadge = navBadges.value['/ops/external-sync']
    if (syncBadge && (syncBadge.count > 0 || syncBadge.partial || syncBadge.tone === 'unknown')) return syncBadge
    if (warning > 0) return { count: warning, tone: 'warning' as const }
    return null
  }
  return navBadges.value[key] || null
}

// “关注 N”小标签只挂在各模块的“异常”导航项上，为 0 不显示。
function watchCountFor(item: SectionNavItem) {
  if (!item.to.endsWith('/anomalies')) return 0
  return toPositiveCount(navWatchCounts.value[item.badgeKey || item.to])
}

function badgeText(badge: NavBadge | null) {
  if (!badge) return ''
  if (badge.tone === 'unknown') return '!'
  if (badge.partial) return '?'
  return badge.count > 99 ? '99+' : String(badge.count)
}

function badgeClass(badge: NavBadge | null) {
  return badge?.tone || 'warning'
}

function badgeTitle(badge: NavBadge | null) {
  if (!badge) return ''
  if (badge.tone === 'unknown') return '异常状态读取失败，当前状态未知'
  return badge.title || `${badge.count} 项需要关注`
}

async function handleLogout() {
  if (notificationState.value.enabled) await pausePwaNotifications()
  try {
    await logout()
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '未能确认退出，请重试。')
    return
  }
  clearDockStorage(window.sessionStorage)
  resetNavBadges()
  desktopAttention.reset()
  supervisorAlert.value = null
  supervisorAlertState.value = 'idle'
  // 手机页退出后，重新登录直接回手机页。
  router.push(isMobileProductRoute.value ? { path: '/login', query: { returnTo: '/mobile' } } : '/login')
}

function syncNotificationState(event: Event) {
  const detail = (event as CustomEvent<PwaNotificationState>).detail
  if (detail?.phase) notificationState.value = detail
}

// 左下角账户名点开的菜单（所有者 11-29：设置、系统通知、退出账号收进这里，像 Claude 客户端那样）。
// 叫法和原来侧边栏按钮上的字是同一份。
const notificationSettings = ref<{ open: () => void } | null>(null)
const notificationsAvailable = !isDesktopShell || desktopNotificationsSupported
provide(settingsShellKey, {
  logout: handleLogout,
  notificationState,
  openNotificationSettings: () => notificationSettings.value?.open(),
})
const accountInitial = computed(() => (accountName.value || '').trim().slice(0, 1) || '我')
const accountMenu = computed(() => [
  { label: '设置', icon: Settings, onClick: () => { closeSidebar(); void router.push('/settings') } },
  ...(notificationsAvailable ? [{ label: notificationButtonText(), icon: Bell, onClick: () => notificationSettings.value?.open() }] : []),
  ...(!isDesktopShell ? [{ label: '检查更新', icon: RefreshCw, onClick: () => { checkWebUpdate() } }] : []),
  { label: '退出账号', icon: LogOut, onClick: () => { void handleLogout() } },
])

function notificationButtonText() {
  if (notificationState.value.busy) return '正在开启通知'
  if (notificationState.value.phase === 'enabled') return '系统通知已开启'
  if (notificationState.value.phase === 'denied') return '通知已被阻止'
  if (notificationState.value.phase === 'unsupported') return '当前不支持通知'
  return notificationState.value.phase === 'error' ? '重新开启通知' : '开启系统通知'
}

function closeSidebar() {
  sidebarOpen.value = false
}

const directorLauncher = ref<InstanceType<typeof DirectorLauncher> | null>(null)
// 电视这类按角色落脚的账号：小眼睛、闲置回大屏、返回键回大屏、左栏“回大屏”。
const { landing: screenLanding } = useScreenAccount()

// 电脑端“始终一个窗口”（事项 #97，所有者 12-10 拍板 #1）：右侧常驻、可收起的总管边栏。
// 只在电脑外壳里摆：登录页、错误页、大屏、手机页、窄于 1024 的窗口、电视这类按角色落脚的账号都不摆（不碰大屏小眼睛）。
// 开合和宽度记在本机（store 里管），⌘J / Ctrl+J 随时显隐。
const supervisor = useSupervisorStore()
const { sidebarOpen: supervisorOpen, sidebarWidth: supervisorWidth } = supervisor
const supervisorResizing = ref(false)
const wideQuery = typeof window !== 'undefined' ? window.matchMedia('(min-width: 1024px)') : null
const wideViewport = ref(wideQuery?.matches ?? false)
const syncWideViewport = (event: MediaQueryListEvent) => { wideViewport.value = event.matches }
wideQuery?.addEventListener('change', syncWideViewport)
onBeforeUnmount(() => {
  wideQuery?.removeEventListener('change', syncWideViewport)
  supervisor.setUiActionNavigator(null)
})
const supervisorDockAvailable = computed(() => route.name !== 'login'
  && !isStandaloneRoute.value
  && !isImmersiveRoute.value
  && !isMobileProductRoute.value
  && wideViewport.value
  && !screenLanding.value
  && supervisor.canAsk.value)
const showSupervisorDock = computed(() => supervisorDockAvailable.value && supervisorOpen.value)
watch([showSupervisorDock, compactDesktopViewport], ([dockOpen, compact]) => {
  if (!dockOpen || !compact) userExpandedInCompact.value = false
})
watch(supervisorDockAvailable, (value) => { supervisor.dockAvailable.value = value }, { immediate: true })
// 官方流式轻展示动作：桌面端与电视大屏受控跳页；手机端“问”页绝不自动跳走，仅在回复下方留轻按钮。
supervisor.setUiActionNavigator((action) => {
  if (isMobileProductRoute.value) return
  if (!navAccess.canAccessPath(action.path) || !navAccess.canExposePath(action.path)) return
  if (isExtViewPath(action.path)) {
    window.location.assign(buildExtHref(action.path, action.query))
    return
  }
  void router.push({ path: action.path, query: action.query || {} })
})
function toggleSupervisorDock() {
  supervisor.setSidebarOpen(!supervisorOpen.value)
}

function openDirectorLauncher() {
  closeSidebar()
  void directorLauncher.value?.openLauncher()
}

function handleAppKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && sidebarOpen.value) closeSidebar()
  if (event.key.toLowerCase() === 'j' && (event.metaKey || event.ctrlKey) && !event.altKey && !event.shiftKey
    && !event.isComposing && supervisorDockAvailable.value) {
    event.preventDefault()
    toggleSupervisorDock()
  }
}

const alertVisible = computed(() => route.name !== 'login' && !isImmersiveRoute.value
  && !isMobileProductRoute.value && isAiActive() && hasPermission('alerts.read') && isAuthenticated())
watch([alertVisible, authEpoch], () => { void loadSupervisorAlert() })
async function loadSupervisorAlert() {
  if (!alertVisible.value) {
    supervisorAlert.value = null
    supervisorAlertState.value = 'idle'
    return
  }
  try {
    // 不走统一读缓存（声明的例外：本来就要实时）：顶部运行告警角标，跟推送和定时复查走。
    const payload: any = await getSupervisorAlerts()
    supervisorAlert.value = payload
    supervisorAlertState.value = 'ready'
  } catch {
    supervisorAlert.value = null
    supervisorAlertState.value = 'error'
  }
}

async function loadRuntimeExtViews() {
  if (
    !isGenericSite.value
    || isOnlineTrial()
    || route.name === 'login'
    || isStandaloneRoute.value
    || isImmersiveRoute.value
    || isMobileProductRoute.value
    || !isAuthenticated()
  ) {
    if (!isAuthenticated()) {
      extViewsRequestSeq += 1
      supervisorExtViews.value = null
      extViewsLoadedFor = null
    }
    return
  }
  const actor = `${getCurrentAccountName()}:${authEpoch.value}`
  if (extViewsLoadedFor === actor) return
  extViewsLoadedFor = actor
  const seq = ++extViewsRequestSeq
  try {
    const payload = await getSupervisorViews()
    if (seq !== extViewsRequestSeq || `${getCurrentAccountName()}:${authEpoch.value}` !== actor) return
    if (payload?.profile_pack_loaded === false) {
      extViewsLoadedFor = null
      return
    }
    supervisorExtViews.value = extractRuntimeExtViews(payload?.views, VIEW_CATALOG)
  } catch {
    if (seq === extViewsRequestSeq) extViewsLoadedFor = null
  }
}

watch(authEpoch, () => {
  extViewsRequestSeq += 1
  supervisorExtViews.value = null
  extViewsLoadedFor = null
  void loadRuntimeExtViews()
})

onMounted(async () => {
  window.addEventListener('keydown', handleAppKeydown)
  window.addEventListener('bizhub:pwa-notification-state', syncNotificationState)
  // 后台窗口暂停定时读取；回到可见时立即补一次告警（前台 60s 定时节奏不变）；
  // 角标的关注事件、可见性补读由 useNavBadges 负责。
  const refreshShellDataWhenVisible = () => {
    if (document.visibilityState !== 'visible') return
    void loadSupervisorAlert()
  }
  document.addEventListener('visibilitychange', refreshShellDataWhenVisible)
  startNavBadges()
  desktopAttention.start()
  onBeforeUnmount(() => {
    document.removeEventListener('visibilitychange', refreshShellDataWhenVisible)
  })
  void loadRuntimeExtViews()
  await loadSupervisorAlert()
  scheduleInitialNavBadges()
  supervisorAlertTimer = window.setInterval(() => {
    // 后台窗口暂停定时读取；回到可见时 refreshShellDataWhenVisible 立即补一次。
    if (document.hidden) return
    void loadSupervisorAlert()
  }, 60000)
})

watch(
  () => {
    const query = { ...route.query, crystal_card: undefined, ...(route.path === '/inventory' ? { sel: undefined } : {}) }
    return router.resolve({ path: route.path, query, hash: route.hash }).fullPath
  },
  () => {
    void loadRuntimeExtViews()
    void nextTick(() => {
      routeViewport.value?.scrollTo({ top: 0, left: 0 })
    })
  },
)

onBeforeUnmount(() => {
  window.removeEventListener('keydown', handleAppKeydown)
  window.removeEventListener('bizhub:pwa-notification-state', syncNotificationState)
  if (supervisorAlertTimer !== null) {
    window.clearInterval(supervisorAlertTimer)
  }
  stopNavBadges()
  desktopAttention.stop()
})
</script>

<template>
  <div v-if="route.name === 'login'" class="login-layout">
    <RouterView />
  </div>
  <div v-else-if="isStandaloneRoute" class="standalone-layout">
    <RouterView />
  </div>
  <div v-else-if="isImmersiveRoute" class="immersive-layout">
    <RouterView />
  </div>
  <div v-else-if="isMobileProductRoute" class="mobile-product-layout">
    <ReadFailureGate><RouterView /></ReadFailureGate>
  </div>
  <div v-else ref="shell" class="app-layout" :class="{ 'sidebar-collapsed': effectiveSidebarCollapsed, 'sidebar-resizing': sidebarResizing, 'supervisor-resizing': supervisorResizing }" :style="layoutStyle">
    <div class="mobile-header">
      <button
        type="button"
        class="hamburger"
        aria-label="打开或关闭主导航"
        aria-controls="app-sidebar"
        :aria-expanded="sidebarOpen"
        @click="sidebarOpen = !sidebarOpen"
      >
        <span></span><span></span><span></span>
      </button>
      <span class="mobile-title">{{ t('app.shell.mobileTitle') }}</span>
    </div>
    <div v-if="sidebarOpen" class="sidebar-overlay" @click="closeSidebar"></div>
    <aside id="app-sidebar" class="sidebar" :class="{ open: sidebarOpen }">
      <!-- 顶上一条：和右边页面顶上那条同高、分割线对齐；左边给 macOS 三个窗口按钮让位（--shell-chrome-left），开合按钮在它们右边。
           收起后这一条和右边顶栏合成一整条（同一个底色、竖分割线从 44px 下沿才画），展开按钮在窄栏正中；见 shell.css “顶栏”一节 -->
      <div class="sidebar-top">
        <UiIconButton v-if="!effectiveSidebarCollapsed" class="sidebar-toggle" label="收起导航" side="right" @click="toggleSidebarCollapsed">
          <PanelLeftClose :size="16" :stroke-width="1.8" aria-hidden="true" />
        </UiIconButton>
        <UiIconButton v-else-if="!chromeLeadOverflow" class="sidebar-toggle" label="展开导航" side="right" @click="toggleSidebarCollapsed">
          <PanelLeftOpen :size="16" :stroke-width="1.8" aria-hidden="true" />
        </UiIconButton>
      </div>
      <div class="logo" :aria-label="t('app.shell.mobileTitle')">
        <BosMark class="bos-mark" />
        <span class="brand-text">
          <span class="brand-name">{{ t('app.shell.brandName') }}</span>
          <span v-if="t('app.shell.companyName')" class="brand-sub">{{ t('app.shell.companyName') }}</span>
        </span>
      </div>
      <nav class="module-nav" aria-label="模块">
        <div v-for="group in moduleNavGroups" :key="group.label" class="nav-group">
          <div class="nav-group__label" aria-hidden="true">{{ group.label }}</div>
          <Tooltip v-for="item in group.items" :key="item.to" :text="item.label" side="right" :hover-delay="300" :disabled="!effectiveSidebarCollapsed">
          <a
            v-if="isExtViewPath(item.to)"
            :href="item.to"
            class="nav-item"
            :class="{ active: item.active() }"
            :aria-current="item.active() ? 'page' : undefined"
            :aria-label="item.label"
            @click="closeSidebar"
          >
            <component
              :is="item.icon"
              class="nav-icon"
              :size="18"
              :stroke-width="1.8"
              aria-hidden="true"
            />
            <span class="nav-label">
              <strong>{{ item.label }}</strong>
            </span>
            <span
              v-if="badgeFor(item.badgeKey)"
              class="nav-count-badge"
              :class="badgeClass(badgeFor(item.badgeKey))"
              :title="badgeTitle(badgeFor(item.badgeKey))"
            >
              {{ badgeText(badgeFor(item.badgeKey)) }}
            </span>
          </a>
          <RouterLink
            v-else
            :to="item.to"
            class="nav-item"
            :class="{ active: item.active() }"
            :aria-label="item.label"
            @click="closeSidebar"
          >
            <component
              :is="item.icon"
              class="nav-icon"
              :size="18"
              :stroke-width="1.8"
              aria-hidden="true"
            />
            <span class="nav-label">
              <strong>{{ item.label }}</strong>
            </span>
            <span
              v-if="badgeFor(item.badgeKey)"
              class="nav-count-badge"
              :class="badgeClass(badgeFor(item.badgeKey))"
              :title="badgeTitle(badgeFor(item.badgeKey))"
            >
              {{ badgeText(badgeFor(item.badgeKey)) }}
            </span>
          </RouterLink>
          </Tooltip>
        </div>
      </nav>
      <div class="sidebar-footer">
        <RouterLink v-if="screenLanding" class="sidebar-update-btn sidebar-search-btn" :to="screenLanding.path">
          <span class="sidebar-btn-text">回{{ screenLanding.label }}</span>
        </RouterLink>
        <Tooltip text="搜页面、跳单据（⌘K / Ctrl+K）" side="right" :hover-delay="300">
          <button class="sidebar-update-btn sidebar-search-btn" type="button" aria-label="搜页面" @click="openDirectorLauncher">
            <Search :size="15" :stroke-width="1.8" aria-hidden="true" />
            <span class="sidebar-btn-text">搜页面</span>
          </button>
        </Tooltip>
        <!-- 账户名：点开是设置、系统通知、（网页版）检查更新、退出账号 -->
        <Dropdown :options="accountMenu" side="top" align="start" :offset="6">
          <template #trigger>
            <button class="account-trigger" type="button" :aria-label="`${accountName}：设置、通知、退出账号`" :title="effectiveSidebarCollapsed ? accountName : undefined">
              <span class="account-avatar" aria-hidden="true">{{ accountInitial }}</span>
              <span class="account-name">{{ accountName }}</span>
              <ChevronsUpDown class="account-chevron" :size="14" :stroke-width="1.8" aria-hidden="true" />
            </button>
          </template>
        </Dropdown>
        <PwaNotificationSettings v-if="notificationsAvailable" ref="notificationSettings" :state="notificationState" />
      </div>
      <div
        v-if="!effectiveSidebarCollapsed"
        class="sidebar-resizer"
        role="separator"
        aria-orientation="vertical"
        aria-label="拖动改导航宽度，双击恢复默认"
        :aria-valuenow="sidebarWidth"
        :aria-valuemin="SIDEBAR_MIN"
        :aria-valuemax="SIDEBAR_MAX"
        tabindex="0"
        title="拖动改宽度，双击恢复默认"
        @pointerdown="startSidebarResize"
        @dblclick="resetSidebarWidth"
        @keydown.left.prevent="nudgeSidebar(-8)"
        @keydown.right.prevent="nudgeSidebar(8)"
      ></div>
    </aside>
    <main class="main-content main-content--with-section-nav">
      <RestoredDataNotice />
      <p v-if="siteBackupWarning" class="site-backup-banner" role="alert">
        备份没有按时成功（本机每晚备份或异地备份）。记账照常可用，请尽快在服务器修好备份。
      </p>
      <!-- 页面顶上一条：每页都有，分割线和左边导航顶上那条对齐。只有 macOS 窗口态收起导航时，展开按钮紧跟窗口按钮并进这一条；
           总管边栏收起时这一条贴着窗口右边，右边给 Windows“- □ ×”让位（main-topbar--edge） -->
      <header class="main-topbar" :class="{ 'main-topbar--lead': effectiveSidebarCollapsed && chromeLeadOverflow, 'main-topbar--edge': !showSupervisorDock, 'main-topbar--empty': !showSectionNav && !screenLanding }">
        <div v-if="effectiveSidebarCollapsed && chromeLeadOverflow" class="main-topbar__lead">
          <UiIconButton class="sidebar-toggle" label="展开导航" side="bottom" @click="toggleSidebarCollapsed">
            <PanelLeftOpen :size="16" :stroke-width="1.8" aria-hidden="true" />
          </UiIconButton>
        </div>
      <section v-if="showSectionNav" class="section-nav" aria-label="模块页面导航">
        <template v-for="item in sectionNavItems" :key="item.to">
          <a
            v-if="isExtViewPath(item.to)"
            class="section-nav__item"
            :class="{ active: isSectionNavItemActive(item) }"
            :aria-current="isSectionNavItemActive(item) ? 'page' : undefined"
            :href="item.to"
          >
            <span>{{ item.label }}</span>
          </a>
          <RouterLink
            v-else
            class="section-nav__item"
            :class="{ active: isSectionNavItemActive(item) }"
            :to="item.to"
          >
            <span>{{ item.label }}</span>
            <span
              v-if="badgeFor(sectionBadgeKey(item))"
              class="section-nav__badge"
              :class="badgeClass(badgeFor(sectionBadgeKey(item)))"
              :title="badgeTitle(badgeFor(sectionBadgeKey(item)))"
            >
              {{ badgeText(badgeFor(sectionBadgeKey(item))) }}
            </span>
            <span
              v-if="watchCountFor(item)"
              class="section-nav__watch"
              :title="`${watchCountFor(item)} 项持续关注`"
            >
              关注 {{ watchCountFor(item) }}
            </span>
          </RouterLink>
        </template>
      </section>
        <PrivacyEyeToggle v-if="screenLanding" class="main-topbar__privacy" />
        <Tooltip v-if="supervisorDockAvailable" :text="supervisorOpen ? '收起总管（⌘J）' : '展开总管（⌘J）'" :hover-delay="300">
          <button
            type="button"
            class="main-topbar__supervisor"
            :class="{ active: supervisorOpen }"
            :aria-pressed="supervisorOpen"
            aria-label="总管"
            @click="toggleSupervisorDock"
          >
            <PanelRightOpen :size="15" :stroke-width="1.8" aria-hidden="true" />
            <span>总管</span>
          </button>
        </Tooltip>
      </header>
      <div
        ref="routeViewport"
        class="route-viewport"
        :class="{
          'route-viewport--contained': isContainedScrollRoute,
          'route-viewport--contained-wide': isWideContainedScrollRoute,
        }"
        data-scroll-owner="route"
      >
        <ReadFailureGate><RouterView /></ReadFailureGate>
      </div>
    </main>
    <SupervisorSidebar v-if="showSupervisorDock" @resizing="supervisorResizing = $event" />
  </div>
  <UiDetailPanel v-if="!isMobileProductRoute && activeDesktopCrystal && route.name !== 'login'" open :title="`${OBJECT_PROFILE_LABELS.object}档案 · ${/^BOS-INV-/i.test(activeDesktopCrystal.crystal) ? OBJECT_PROFILE_LABELS.object + '详情' : activeDesktopCrystal.crystal}`"
    @close="closeDesktopCrystal()">
    <ReadBlock :reads="[]" :label="OBJECT_PROFILE_LABELS.object + '档案'">
      <CrystalProfileLookup v-if="erpnextBoot" :key="activeDesktopCrystal.crystal" :crystal="activeDesktopCrystal.crystal"
        :step="activeDesktopCrystal.step" :selected-batch="activeDesktopCrystal.batch || ''" :readonly="isMobileProductRoute"
        @select="activeDesktopCrystal.batch = $event" />
      <p v-else role="status">正在连接账本读取档案…</p>
    </ReadBlock>
  </UiDetailPanel>
  <ErpnextDocumentCard v-if="!isMobileProductRoute && activeErpDocument && route.name !== 'login'" />
  <CardActionDialog />
  <!-- 录单专用账号只开录入页，不装“搜页面”（它会读总管视图目录，那里不归录单账号）。 -->
  <DirectorLauncher v-if="!isEntryOnlyAccount() && !hasPermission('desk.open')" ref="directorLauncher" />
  <!-- 办完事右下角浮出一句话：整个客户端只装这一次（frappe-ui 自带），放在最外层，不占页面排版。 -->
  <ToastProvider />
</template>

<style>
@import './styles/module-dashboard.css';

:root {
  --sidebar-width: 184px;
  /* 统一设计变量（styles/tokens.css）：旧页面经这套别名自动换到新底色与语义色 */
  --bg-page: var(--ds-bg);
  --bg-card: var(--ds-card);
  --bg-card-hover: var(--ds-card-soft);
  --bg-sidebar: var(--ds-sidebar);
  --text-primary: var(--ds-text);
  --text-secondary: var(--ds-secondary);
  --text-tertiary: var(--ds-muted);
  --border: var(--ds-line-strong);
  --border-light: var(--ds-line);
  --primary: var(--ds-accent);
  --primary-hover: var(--ds-accent-hover);
  --primary-light: var(--ds-accent-bg);
  --primary-on-dark: var(--ds-sidebar-accent);
  --accent-gold: var(--ds-link);
  --accent-gold-ink: var(--ds-link);
  --success: var(--ds-success);
  --success-light: var(--ds-success-bg);
  --warning: var(--ds-warn);
  --warning-light: var(--ds-warn-bg);
  --danger: var(--ds-danger);
  --danger-light: var(--ds-danger-bg);
  --radius-sm: 8px;
  --radius-md: 8px;
  --radius-lg: 12px;
  --shadow-card: var(--ds-shadow);
  --shadow-md: 0 2px 8px rgba(32, 27, 20, 0.06);
  --transition: var(--ds-motion-fast) var(--ds-ease-out);
}

.main-content :where(
  .dashboard-page,
  .messages-page,
  .logistics-page,
  .logistics-anomalies-page,
  .wechat-supervisor-shell
) {
  width: 100%;
  min-width: 0;
  max-width: 100%;
}

.main-content :where(
  .dashboard-card,
  .dashboard-panel,
  .dashboard-table-card,
  .dashboard-detail-card,
  .dashboard-kpi-card,
  .dashboard-inventory-block,
  .card,
  .workbench-topbar,
  .logistics-panel
) {
  min-width: 0;
}

.main-content :where(
  .dashboard-summary,
  .dashboard-panel__subtitle,
  .dashboard-inline-alert,
  .dashboard-ai-card__summary,
  .dashboard-ai-issue__reason,
  .dashboard-inventory-block__note,
  .topbar-summary,
  .logistics-header p
) {
  overflow-wrap: anywhere;
}

.main-content :where(
  .logistics-page,
  .logistics-anomalies-page
) {
  min-height: auto !important;
  padding: 0 !important;
  background: transparent !important;
  color: var(--text-primary) !important;
}

.main-content :where(
  .logistics-header,
  .page-header,
  .workbench-topbar
) {
  width: 100% !important;
  max-width: none !important;
  margin: 0 0 14px !important;
  padding: 2px 2px 12px !important;
  border: 0 !important;
  border-radius: 0 !important;
  background: transparent !important;
  box-shadow: none !important;
}

.main-content :where(
  .logistics-header h1,
  .page-header h1,
  .topbar-title
) {
  margin: 0 !important;
  color: var(--text-primary) !important;
  font-size: 26px !important;
  line-height: 1.18 !important;
  letter-spacing: 0 !important;
}

.main-content :where(
  .logistics-kicker,
  .topbar-kicker
) {
  color: var(--text-tertiary) !important;
  font-size: 12px !important;
  font-weight: 750 !important;
  letter-spacing: 0 !important;
}

.main-content :where(
  .logistics-header p,
  .page-header p,
  .topbar-summary,
  .topbar-status
) {
  max-width: 860px !important;
  margin-top: 8px !important;
  color: var(--text-secondary) !important;
  font-size: 13px !important;
  line-height: 1.65 !important;
}

.main-content :where(
  .logistics-filters,
  .logistics-metrics,
  .logistics-split,
  .metric-grid,
  .action-grid
) {
  width: 100% !important;
  max-width: none !important;
  margin-left: 0 !important;
  margin-right: 0 !important;
}

.main-content :where(
  .logistics-metric,
  .logistics-panel,
  .panel,
  .summary-card,
  .mail-evidence-panel,
  .mail-summary-card,
  .invoice-panel,
  .invoice-detail-panel,
  .invoice-summary-card
) {
  min-width: 0 !important;
  border-color: rgba(168, 162, 158, 0.16) !important;
  border-radius: var(--radius-lg) !important;
  background: var(--bg-card) !important;
  box-shadow: var(--shadow-card) !important;
}

.main-content :where(
  .logistics-button,
  .logistics-message-link,
  .dashboard-history-link,
  .dashboard-inline-button
) {
  min-height: 34px !important;
  display: inline-flex !important;
  align-items: center !important;
  justify-content: center !important;
  border-radius: var(--radius-md) !important;
  font-size: 12px !important;
  font-weight: 750 !important;
  line-height: 1.2 !important;
  white-space: nowrap !important;
}

.main-content :where(
  .logistics-button--primary,
  .btn.primary
) {
  border-color: var(--primary) !important;
  background: var(--primary) !important;
  color: var(--ds-accent-contrast) !important;
}

.main-content :where(
  .dashboard-table-scroll,
  .table-wrap,
  .logistics-table-wrap
) {
  width: 100% !important;
  max-width: 100% !important;
  overflow-x: auto !important;
  overflow-y: visible !important;
  overscroll-behavior-x: contain;
}

.main-content :where(.scroll-pane-y) {
  min-height: 0 !important;
  overflow-y: auto !important;
  overscroll-behavior-y: contain;
  scrollbar-gutter: stable;
}

.main-content :where(table) {
  font-variant-numeric: tabular-nums;
}

.main-content :where(th) {
  letter-spacing: 0 !important;
}

/* ===== Cards ===== */
.card {
  background: var(--bg-card);
  border-radius: var(--radius-lg);
  padding: 20px;
  margin-bottom: 16px;
  box-shadow: var(--shadow-card);
  border: 1px solid var(--border-light);
  transition: box-shadow var(--transition);
}

.card:hover { box-shadow: var(--shadow-md); }
.site-backup-banner {
  margin: 0;
  padding: 6px 14px;
  border-bottom: 1px solid var(--ds-line);
  background: var(--ds-warn-bg);
  color: var(--ds-warn);
  font-size: var(--ds-fs-caption);
}

/* ===== Tables ===== */
table {
  width: 100%;
  border-collapse: collapse;
}

thead { background: var(--bg-page); }

th {
  text-align: left;
  padding: 9px 14px;
  font-size: 11px;
  font-weight: 650;
  color: var(--text-tertiary);
  text-transform: none;
  letter-spacing: 0.3px;
  border-bottom: 1px solid var(--border);
}

td {
  text-align: left;
  padding: 10px 14px;
  font-size: 13px;
  border-bottom: 1px solid var(--border-light);
  color: var(--text-primary);
}

tbody tr {
  transition: background var(--transition);
}

tbody tr:hover td { background: var(--bg-card-hover); }
tbody tr:nth-child(even) td { background: rgba(31,26,19,0.014); }
tbody tr:nth-child(even):hover td { background: var(--bg-card-hover); }

/* ===== Empty State ===== */
.empty-state {
  text-align: center;
  padding: 48px 20px;
  color: var(--text-tertiary);
  font-size: 13px;
}

@media (max-width: 768px) {

  .card {
    padding: 14px;
    border-radius: var(--radius-md);
    overflow-x: auto;
  }

  table { min-width: 500px; }
}
</style>
