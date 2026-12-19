import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { rememberFailedPath, scheduleAutomaticReload } from '../loadRecovery'
import {
  canAccessPath,
  ensureSession,
  hasPermission,
  isAuthenticated,
  isEntryOnlyAccount,
  requiredPermissionsForPath,
  roleLanding,
} from '../stores/auth'
import { desktopDeskRole } from '../components/settings/settingsSurface'
import { deskSiteUrl } from '../erpnext/documents'
import { deskLoginReturn, deskReturnPath, safeLoginReturnPath } from '../loginRedirect'
import { getNativeBridge } from '../erpnext/session'
import AppErrorView from '../views/AppErrorView.vue'
import NotFoundView from '../views/NotFoundView.vue'
import { attentionWorkbenchTarget } from '../components/attention/attentionLinks'
import {
  canExposePathOnCurrentSurface,
  hasSelectedDesktopProductForSession,
  preferredProductLandingPath,
  selectControlRoomProduct,
  isBizHubDesktopShell,
} from '../productSurface'
import { deriveModuleNavGroups } from '../viewCatalogNavigation'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import { DESKTOP_HOME_PATH, DESKTOP_LANDING_PATHS, desktopRoutes, resolveDesktopRoutes } from '@bizhub-desktop-profile/routes'

// 只选当前构建实际登记的业务页，不能把兜底 404 或只需登录的工具页当成获准模块。
function available(path: string) {
  const target = router.resolve(path)
  return target.matched.length > 0 && target.name !== 'not-found' && !target.matched.some(record => record.redirect)
    && canExposePathOnCurrentSurface(path) && canAccessPath(path)
}

// 手机壳最优先，其次是选过的大屏和角色首页；桌面壳和手选电脑版不跟随窄屏。
function prefersMobileProduct() {
  return !isBizHubDesktopShell() && !hasSelectedDesktopProductForSession() && window.innerWidth < 640
}

function productPreference() {
  // 只有录入权的员工：登录直接落到录入页；挂载了手机录入页的档案在手机上进手机录入页（方案 4.2；“今天”页要各模块读权限）。
  if (isAuthenticated() && isEntryOnlyAccount()) {
    return (getNativeBridge() || prefersMobileProduct() || !available('/entry')) && available('/mobile/entry')
      ? '/mobile/entry'
      : '/entry'
  }
  if (hasPermission('desk.open')) return '/settings'
  if (getNativeBridge()) return '/mobile'
  const preferred = preferredProductLandingPath()
  if (preferred && available(preferred)) return preferred
  const role = roleLanding()
  if (role && available(role.path)) return role.path
  return prefersMobileProduct() ? '/mobile' : null
}

function landingPath(preferred = productPreference()): string | null {
  if (!isAuthenticated()) return null
  if (preferred) return preferred === '/mobile' && !available(preferred) ? null : preferred
  const home = [DESKTOP_HOME_PATH, ...DESKTOP_LANDING_PATHS].find(available)
  if (home) return home
  const groups = deriveModuleNavGroups(VIEW_CATALOG, {
    canAccessPath: path => requiredPermissionsForPath(path).length > 0 && canAccessPath(path),
    canExposePath: available,
  })
  return groups[0]?.items[0]?.to ?? null
}

// 手机上打开电脑版的地址，落到手机页对应的页签，并保留兼容查询参数。
function mobileProductTarget(path: string, query: Record<string, any> = {}) {
  if (path.startsWith('/mobile')) return { path, query }
  const keep = Object.fromEntries(Object.entries(query).filter(([k, v]) => k !== 'seg' && v != null && String(v).trim() !== ''))
  if (path.startsWith('/processing')) return { path: '/mobile/production', query: { ...keep, seg: 'processing' } }
  if (path.startsWith('/growth')) return { path: '/mobile/production', query: keep }
  if (path.startsWith('/procurement')) return { path: '/mobile/business', query: { ...keep, seg: 'purchase' } }
  if (path.startsWith('/inventory')) return { path: '/mobile/business', query: { ...keep, seg: 'stock' } }
  if (path.startsWith('/sales')) return { path: '/mobile/business', query: keep }
  if (path.startsWith('/ops/master-data') || path.startsWith('/attention') || path.startsWith('/workbench')) return { path: '/mobile/todo', query: keep }
  if (path.startsWith('/agents')) return { path: '/mobile/agents', query: keep }
  if (path === '/messages' || path.startsWith('/messages/review') || path === '/legacy/messages') return { path: '/messages', query }
  return '/mobile'
}


function appRoutes(): RouteRecordRaw[] {
  return [
    {
      path: '/login',
      name: 'login',
      component: () => import('../views/LoginView.vue'),
      meta: { public: true },
    },
    {
      path: '/error',
      name: 'app-error',
      component: AppErrorView,
      meta: { public: true },
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('../views/SettingsView.vue'),
    },
    {
      path: '/access-denied',
      name: 'access-denied',
      component: NotFoundView,
      props: () => ({ status: 403, landing: landingPath() }),
    },
    {
      path: '/',
      // 根地址先走登录入口核身份。守卫放行前不挂载登录页，也不预选业务页。
      redirect: '/login',
    },
    {
      path: '/index.html',
      redirect: '/',
    },
    // 视图目录按完整地址校验，校验通过后再把页面装入同一个手机壳。
    {
      path: '/mobile',
      name: 'mobile-today',
      component: () => import('../views/mobile/MobileToday.vue'),
    },
    // 员工手动录入（事项 #220）：电脑录入工作台；每个档案都挂，靠录入权门控（开关关着谁都没有，见 stores/auth.ts）。
    {
      path: '/entry',
      name: 'entry-workbench',
      component: () => import('../views/EntryWorkbenchView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/mobile/todo',
      name: 'mobile-todo',
      component: () => import('../views/mobile/MobileTodo.vue'),
    },
    {
      path: '/mobile/ask',
      name: 'mobile-ask',
      component: () => import('../views/mobile/MobileAsk.vue'),
    },
    {
      path: '/mobile/production',
      name: 'mobile-production',
      component: () => import('../views/mobile/MobileProduction.vue'),
    },
    {
      path: '/mobile/business',
      name: 'mobile-business',
      component: () => import('../views/mobile/MobileBusiness.vue'),
    },
    // 智能助手的手机只读页（从“问”页进入，不占底部页签）。
    {
      path: '/mobile/agents',
      name: 'mobile-agents',
      component: () => import('../views/mobile/MobileAgents.vue'),
    },
    {
      path: '/mobile/review',
      redirect: { path: '/mobile/todo', query: { seg: 'duty' } },
    },
    {
      path: '/mobile/operations',
      redirect: '/mobile',
    },
    {
      path: '/mobile/alerts',
      redirect: '/mobile',
    },
    {
      path: '/sales/customer',
      name: 'sales-customer',
      component: () => import('../views/SalesCustomerView.vue'),
    },
    {
      path: '/sales',
      alias: '/legacy/sales',
      name: 'sales',
      component: () => import('../views/SalesView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/plans',
      alias: '/legacy/sales/plans',
      name: 'sales-plan-orders',
      component: () => import('../views/SalesPlanOrdersView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/customers',
      alias: '/legacy/sales/customers',
      name: 'sales-customers',
      component: () => import('../views/SalesCustomersView.vue'),
    },
    {
      path: '/sales/anomalies',
      alias: '/legacy/sales/anomalies',
      name: 'sales-anomalies',
      component: () => import('../views/SalesAnomalyDetailView.vue'),
    },
    {
      path: '/procurement',
      name: 'procurement',
      component: () => import('../views/ProcurementView.vue'),
      beforeEnter: (to) => to.query.section === 'anomalies'
        ? { path: '/procurement/anomalies', query: { ...to.query, section: undefined } }
        : true,
    },
    {
      path: '/procurement/history',
      redirect: (to) => ({ path: '/procurement', query: to.query, hash: to.hash }),
    },
    {
      path: '/procurement/invoices',
      name: 'procurement-invoices',
      component: () => import('../views/ProcurementView.vue'),
      props: { invoices: true },
    },
    {
      path: '/sales/invoices',
      name: 'sales-invoices',
      component: () => import('../views/SalesGenericInvoiceView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/sales/history',
      alias: '/legacy/sales/history',
      name: 'sales-history',
      redirect: (to) => ({ path: '/sales', query: { ...to.query } }),
    },
    {
      path: '/procurement/anomalies',
      name: 'procurement-anomalies',
      component: () => import('../views/ProcurementAnomalyDetailView.vue'),
    },
    // 通用库存（视图目录 inventory.stock）：没有企业库存页的站，库存首页看原生结存和流水。
    {
      path: '/inventory/balance',
      name: 'inventory-balance',
      component: () => import('../views/InventoryNativeStockView.vue'),
    },
    {
      path: '/inventory/stocktake',
      name: 'inventory-stocktake',
      component: () => import('../views/InventoryStocktakeDemoView.vue'),
    },
    {
      path: '/inventory/anomalies',
      alias: '/legacy/inventory/anomalies',
      name: 'inventory-anomalies',
      component: () => import('../views/InventoryAnomalyDetailView.vue'),
    },
    {
      path: '/inventory/misc',
      alias: '/legacy/inventory/misc',
      name: 'inventory-misc',
      component: () => import('../views/InventoryMiscView.vue'),
    },
    {
      path: '/messages',
      name: 'ai-patrol',
      component: () => import('../views/CompanyOperationsView.vue'),
      meta: { scrollMode: 'contained' },
      beforeEnter: (to) => attentionWorkbenchTarget(to.query) || true,
    },
    // 公司动态的“异常与关注”：异常和关注工作台，不预先筛模块（看全部）。
    {
      path: '/messages/attention',
      name: 'attention-workbench',
      component: () => import('../views/AttentionWorkbenchView.vue'),
    },
    {
      path: '/messages/review',
      alias: '/legacy/messages',
      name: 'messages-review',
      redirect: to => ({ path: '/messages', query: { ...to.query, source: 'true' } }),
    },
    {
      path: '/messages/inbox',
      name: 'messages-inbox',
      component: () => import('../views/MessagesView.vue'),
      meta: { scrollMode: 'contained' },
    },
    {
      path: '/attendance',
      alias: '/legacy/attendance',
      name: 'attendance',
      component: () => import('../views/AttendanceView.vue'),
    },
    // W54 考勤记录并进考勤页（每天明细在每个人的详情里）；旧地址带着日期等参数转过去。
    {
      path: '/attendance/records',
      alias: '/legacy/attendance/records',
      name: 'attendance-records',
      redirect: (to) => ({ path: '/attendance', query: { ...to.query } }),
    },
    {
      path: '/office',
      alias: '/legacy/office',
      name: 'office',
      component: () => import('../views/OfficeDailyReportsView.vue'),
    },
    // 12-06 运行预警并进智能助手：运行状态转到设备间，微信推送转到总监室，带着 sel / type / history 等参数。
    {
      path: '/supervisor',
      alias: '/legacy/supervisor',
      name: 'supervisor',
      redirect: (to) => ({ path: '/agents', query: { ...to.query, agent: to.query.history ? undefined : 'models' } }),
    },
    {
      path: '/supervisor/wechat',
      name: 'supervisor-wechat',
      redirect: (to) => ({ path: '/agents', query: { ...to.query, agent: 'director' } }),
    },
    // 智能助手：在岗助手（办公楼，含原运行预警）、主备模型、模型渠道与每日用量；手机上打开转到只读页。
    {
      path: '/agents',
      name: 'agent-team',
      component: () => import('../views/AgentTeamView.vue'),
    },
    // W54 起外部同步并进运行状态，12-06 起在智能助手的设备间；旧地址（含 legacy 别名）带参数路由转址。
    {
      path: '/ops/external-sync',
      alias: '/legacy/ops/external-sync',
      name: 'ops-external-sync',
      redirect: to => ({ path: '/agents', query: { ...to.query, agent: 'models' } }),
    },
    {
      path: '/ops/electricity',
      alias: '/legacy/ops/electricity',
      name: 'ops-electricity',
      component: () => import('../views/OpsElectricityView.vue'),
    },
    {
      path: '/ops/master-data',
      redirect: { path: '/messages/review', query: { status: 'pending' } },
    },
    {
      path: '/legacy',
      redirect: DESKTOP_HOME_PATH,
    },
    {
      path: '/procurement/supplier',
      name: 'procurement-supplier',
      component: () => import('../views/SupplierHomeView.vue'),
    },
    {
      path: '/inventory/crystal/:crystal',
      name: 'crystal-profile',
      component: () => import('../views/CrystalProfileView.vue'),
    },
    {
      path: '/logistics',
      alias: '/legacy/logistics',
      name: 'logistics',
      component: () => import('../views/LogisticsView.vue'),
    },
    {
      path: '/logistics/anomalies',
      alias: '/legacy/logistics/anomalies',
      name: 'logistics-anomalies',
      component: () => import('../views/LogisticsAnomaliesView.vue'),
    },
    // 规则地图（所有者 12-06）：全站一个规则页；各模块原来的“规则”地址（如 /sales/rules）带着模块跳过来。
    {
      path: '/rules',
      name: 'module-rules',
      component: () => import('../views/RuleMapView.vue'),
    },
    {
      path: '/:module/rules',
      name: 'module-rules-legacy',
      redirect: (to) => ({ name: 'module-rules', query: { ...to.query, module: String(to.params.module) } }),
    },
    // 企业定制层自己的页面（经 @bizhub-desktop-profile 出口交来；通用页面写在本文件）。
    ...desktopRoutes(),
    {
      path: '/:pathMatch(.*)*',
      name: 'not-found',
      component: NotFoundView,
      props: to => ({ status: 404, landing: landingPath(),
        desk: desktopDeskRole() && deskReturnPath('/desk' + to.path) ? deskSiteUrl('/desk' + to.path) : '' }),
    },
  ]
}

function withMobileFrame(routes: RouteRecordRaw[]): RouteRecordRaw[] {
  const mobile = (route: RouteRecordRaw) => String(route.name || '').startsWith('mobile-')
  const children = routes.filter(mobile).map(route => ({ ...route, path: route.path.slice('/mobile/'.length) }))
  return [
    ...routes.filter(route => !mobile(route)),
    { path: '/mobile', component: () => import('../components/mobile/MobileFrame.vue'), children },
  ]
}

const router = createRouter({
  history: createWebHistory(import.meta.env.BASE_URL),
  scrollBehavior: () => ({ top: 0 }),
  routes: withMobileFrame(resolveDesktopRoutes(appRoutes())),
})

router.onError((error, to) => {
  console.error('Router navigation failed', error)
  if (to.name === 'app-error') return
  if (scheduleAutomaticReload(error)) return
  const reference = `route-${Date.now().toString(36)}`
  window.sessionStorage.setItem('bizhub.frontend.last-error-ref', reference)
  rememberFailedPath()
  void router.replace({ name: 'app-error', query: { ref: reference } }).catch((navigationError) => {
    console.error('Failed to open route error page', navigationError)
  })
})

router.beforeEach(async (to) => {
  if (to.name === 'dashboard-marvis' && window.innerWidth > 900 && !isBizHubDesktopShell() && !getNativeBridge()
    && (navigator.maxTouchPoints > 0 || window.matchMedia('(pointer: coarse)').matches)) {
    selectControlRoomProduct()
  } else if (to.path === '/mobile' || to.path.startsWith('/mobile/')) {
    selectControlRoomProduct(false)
  }
  if (to.name === 'app-error') return true
  const home = to.name === 'login' && to.redirectedFrom && ['/', '/index.html'].includes(to.redirectedFrom.path)
    ? to.redirectedFrom : null
  const status = await ensureSession()
  if (status === 'site_staged') {
    if (router.hasRoute('opening')) {
      return to.name === 'opening' && !Object.keys(to.query).length ? true : { path: '/opening', replace: true }
    }
    return to.name === 'access-denied' && !Object.keys(to.query).length ? true : { name: 'access-denied', replace: true }
  }
  if (status !== 'ok') {
    if (to.meta.public && (!home || status === 'unauthorized')) return true
    if (status === 'forbidden') return to.name === 'access-denied' || { name: 'access-denied' }
    if (status === 'transient_error') return { name: 'app-error', query: { retry: home?.fullPath || to.fullPath }, replace: true }
    return { path: '/login', query: { returnTo: to.fullPath } }
  }
  if (to.name === 'access-denied') return true
  // 已登录时扫别人出的登录码：留在确认页，不吞码。
  if (to.name === 'login' && typeof to.query.device_key === 'string' && to.query.device_key) return true
  const preferred = productPreference()
  const desk = to.name === 'login' && deskLoginReturn(to.hash)
  if (desk) {
    window.location.replace(desk)
    return false
  }
  if (to.name === 'not-found') {
    if (desktopDeskRole() && deskReturnPath('/desk' + to.path)) return true
    return landingPath(preferred) || '/access-denied'
  }
  if (home) return { path: landingPath(preferred) || '/access-denied', query: to.query, hash: to.hash }
  if (to.name === 'login') return safeLoginReturnPath(to.query.returnTo) || landingPath(preferred) || true
  if (!canExposePathOnCurrentSurface(to.path)) return landingPath(preferred) || '/access-denied'
  if (preferred === '/mobile' && !to.path.startsWith('/mobile') && to.name !== 'settings' && to.name !== 'dashboard-marvis' && to.name !== 'ai-patrol' && to.name !== 'messages-inbox') {
    return mobileProductTarget(to.path, to.query)
  }
  return canAccessPath(to.path) || landingPath(preferred) || '/access-denied'
})

export default router
