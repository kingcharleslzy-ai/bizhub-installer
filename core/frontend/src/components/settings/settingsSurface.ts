// 设置页在手机上打开时只读（FINAL-PLAN 3.2，所有者手机端边界）：团队成员、系统连接、全公司外发开关都不给写，
// 只留本人改密码和本机外观、通知。手机壳（App 桥）一律算手机；浏览器按路由同一口径（不是电脑客户端且窄于 640）。
import { ref } from 'vue'
import { getNativeBridge } from '../../erpnext/session'
import { deskRole } from '../../stores/auth'
import { isBizHubDesktopShell, preferredProductLandingPath } from '../../productSurface'
import type { TeamSurface } from '../../api'

export function isPhoneSettingsSurface(): boolean {
  if (typeof window === 'undefined') return false
  return Boolean(getNativeBridge()) || (!isBizHubDesktopShell() && window.innerWidth < 640)
}

export function settingsSurface(): TeamSurface {
  return isPhoneSettingsSurface() ? 'phone' : 'desktop'
}

// 设置页打开后缩到手机宽度也立即收起入口。
const narrow = typeof window === 'undefined' ? null : window.matchMedia('(max-width: 639px)')
const phoneWidth = ref(narrow?.matches)
narrow?.addEventListener('change', event => { phoneWidth.value = event.matches })

export function isReactivePhoneSurface(): boolean {
  return Boolean((phoneWidth.value && !isBizHubDesktopShell()) || isPhoneSettingsSurface() || preferredProductLandingPath())
}

export function desktopDeskRole() {
  if (isReactivePhoneSurface()) return ''
  return ['System Manager', 'Accounts Manager'].includes(deskRole.value) ? deskRole.value : ''
}
