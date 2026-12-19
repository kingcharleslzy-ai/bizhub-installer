import type { RouteRecordRaw } from 'vue-router'
import type { RoleLanding } from '@/profileContract'
export { resolveDesktopRoutes } from './generated/profileRegistry'

// 不带任何企业层的最小电脑端外壳：没有企业自己的页面，
// 落地顺序和首页都用通用页面。企业层的同名出口见 frontend/src/customer/<企业>/routes.ts。
export const PUBLIC_SITE_HOSTNAME = ''
export const ERPNEXT_WEB_ORIGIN = ''
// 电视大屏小应用安装包：企业打包了才有（网址按企业打进去），通用外壳没有就不出下载按钮。
export const TV_SHELL_DOWNLOAD: { url: string; version: string } | null = null
// 首页先进老板五数（经营概况，方案 6.4 第 2 批）；没有经营数字查看权限的账号按下面的顺序找第一个能开的页。
export const DESKTOP_HOME_PATH = '/home'
export const DESKTOP_LANDING_PATHS: string[] = ['/sales/plans']
export const DESKTOP_ROLE_LANDINGS: Record<string, RoleLanding> = {}
export const DESKTOP_PATH_PERMISSIONS: Array<[prefix: string, permissions: string[]]> = [
  ['/home', ['dashboard.read']],
  ['/opening', ['dashboard.read', 'sales.read', 'procurement.read', 'sales.write', 'procurement.write']],
  ['/mobile/entry', ['entry.write']],
  ['/mobile/scan', ['entry.write']],
  ['/hr', ['operations.read']],
]

export function desktopRoutes(): RouteRecordRaw[] {
  return [
    {
      path: '/home',
      name: 'boss-home',
      component: () => import('@/views/BossHomeView.vue'),
    },
    {
      path: '/opening',
      name: 'opening',
      component: () => import('@/views/OpeningView.vue'),
    },
    // 通用商贸版手机手动录入（事项 #220、#268）：只存草稿、拍原件，不出入账按钮。
    {
      path: '/mobile/entry',
      name: 'mobile-entry',
      component: () => import('@/views/mobile/MobileEntry.vue'),
    },
    // 手机扫码办事（第四期 4.1）：查状态、移库、报工、质检；有提交权且企业开了扫码直提才直提，否则存草稿交人。
    {
      path: '/mobile/scan',
      name: 'mobile-scan',
      component: () => import('@/views/mobile/MobileScan.vue'),
    },
    // 人事（第四期 4.2 c）：官方人事应用的请假、排班、报销单；企业配置明确开了 hr 业务块才在导航出现。
    {
      path: '/hr',
      name: 'hr',
      component: () => import('@/views/HrView.vue'),
    },
  ]
}
