import './assets/main.css'
// 官方零件的样式最先进来，后面我们自己的样式（含各页面零件）才能盖住它的全站默认值
import './styles/official-ui.css'

import { createApp } from 'vue'

import App from './App.vue'
import EmptyState from './components/EmptyState.vue'
import './styles/fonts.css'
import '@fontsource-variable/noto-sans-sc'
import './styles/tokens.css'
import './styles/workbench-v2.css'
import './styles/shell.css'
import router from './router'
import { i18n } from './i18n'
import { setupPerformanceTelemetry } from './performanceTelemetry'
import { setupPwaLifecycle } from './pwaUpdate'
import { setupPwaNotifications } from '@bizhub-shared/pwaNotifications'
import { registerProfileBusinessIcons } from '@bizhub-profile/businessIcons'
import { registerMoneyMask } from '@bizhub-shared/presentationText'
import { maskMoneyText } from './privacyMask'
import { isAuthenticated } from './stores/auth'
import { authScopeKey, dataVersionSync } from './api'
import { openReadCacheDiskStore } from '@bizhub-shared/readCacheDiskStore'
import { sharedReadCache } from '@bizhub-shared/readResourceCache'
import { clearLoadRecoveryAttempts, rememberFailedPath, scheduleAutomaticReload } from './loadRecovery'

// 本构建企业层的专用业务图标注册进共享图标表；全站金额总阀门挂接全局隐私开关。
registerProfileBusinessIcons()
registerMoneyMask(maskMoneyText)
const app = createApp(App)
app.use(i18n)

function showGlobalError(error: unknown, source: string) {
  console.error(`Frontend ${source} error`, error)
  if (scheduleAutomaticReload(error)) return
  const reference = `${source}-${Date.now().toString(36)}`
  window.sessionStorage.setItem('bizhub.frontend.last-error-ref', reference)
  if (router.currentRoute.value.name !== 'app-error') {
    rememberFailedPath()
    void router.replace({ name: 'app-error', query: { ref: reference } }).catch((navigationError) => {
      console.error('Failed to open frontend error page', navigationError)
    })
  }
}

app.config.errorHandler = (error) => showGlobalError(error, 'vue')

// 苹果 Safari 不认 viewport 的禁缩放：外层页面拦掉双指手势，免得两手拿手机碰到就放大变形。
// 看原图的查看器（data-allow-pinch-zoom）开着时整屏都是原图，照常放大；页面已经放大了也不拦，好缩回来。
// 不按手指落点判断：查看器从手机底部卡里打开时，底下整页不接触控，落点会落到页面上。
function blockOuterPinchZoom(event: Event) {
  if ((window.visualViewport?.scale ?? 1) > 1.01) return
  if (document.querySelector('[data-allow-pinch-zoom]')) return
  event.preventDefault()
}
document.addEventListener('gesturestart', blockOuterPinchZoom, { passive: false })
document.addEventListener('gesturechange', blockOuterPinchZoom, { passive: false })

app.component('EmptyState', EmptyState)
app.use(router)
setupPerformanceTelemetry(router)
setupPwaLifecycle()

// 首个业务版本复核与首页的懒加载并行发出：通常在页面首批读取前就知道版本，
// 这批数据就能按版本复用；没赶上的按 30 秒 TTL，过期后后台换新。
void dataVersionSync.check()

// 本机留存的上次内容（所有者 2026-11-12 定，只开电脑端）：登录着才读回，只读回当前账号和权限范围的那部分，其余删掉；
// 读回的只用来先显示，页面照常向服务器换新。最多等一小会儿，不拖住页面出现。
const restoreLastRead = openReadCacheDiskStore({ buildId: import.meta.url }).then((disk) => {
  if (!disk) return
  // 消息、邮件内容不留在本机（见 docs/current-contracts/management-access.md）；本机只留业务台账类的读取结果。
  sharedReadCache.useStore({
    ...disk.store,
    put: (record) => { if (!record.key.includes('|/api/message-platform/')) disk.store.put(record) },
  })
  if (!isAuthenticated()) return disk.store.clear()
  const scope = authScopeKey()
  for (const record of disk.records) if (!record.key.startsWith(scope)) disk.store.remove(record.key)
  sharedReadCache.restore(disk.records.filter((record) => record.key.startsWith(scope)))
}).catch(() => undefined)

Promise.all([router.isReady(), Promise.race([restoreLastRead, new Promise((resolve) => setTimeout(resolve, 400))])])
  .then(() => clearLoadRecoveryAttempts())
  .catch((error) => showGlobalError(error, 'router-ready'))
  .finally(() => {
    app.mount('#app')
    if (import.meta.env.PROD) {
      // 电脑网页只登 ERPNext，没有浏览器推送要的老凭证：只剩桌面客户端弹系统通知那条路。
      setupPwaNotifications({ surface: 'app', getAuthToken: () => null })
    }
  })
