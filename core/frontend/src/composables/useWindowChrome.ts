import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { isBizHubDesktopShell } from '../productSurface'

// 桌面客户端的窗口按钮压在页面顶上那一条里：macOS 窗口态左上角三个按钮、Windows 融合顶栏右上角“- □ ×”。
// 顶栏给它们让多宽，以客户端下发的 windowChrome 为准（客户端全屏、换平台时会推新值）；
// 还没升到会下发的老客户端，macOS 窗口态照旧让 78 像素，全屏时按窗口铺满整块屏判断、让 0，免得全屏顶上空一块（事项 #237）。
const LEGACY_MAC_LEADING_INSET = 78

const isDesktop = isBizHubDesktopShell()
const isMacDesktop = isDesktop && typeof navigator !== 'undefined' && /Mac/.test(navigator.userAgent)

function looksFullScreen() {
  if (window.matchMedia?.('(display-mode: fullscreen)').matches) return true
  return window.screenTop === 0 && window.outerWidth === window.screen.width && window.outerHeight === window.screen.height
}

function inset(value: unknown) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? Math.round(value) : 0
}

export function useWindowChrome() {
  const chrome = ref<BizHubDesktopWindowChrome | null>(null)
  const legacyFullScreen = ref(false)
  const leadingInset = computed(() => {
    if (chrome.value) return inset(chrome.value.leadingInset)
    return isMacDesktop && !legacyFullScreen.value ? LEGACY_MAC_LEADING_INSET : 0
  })
  const trailingInset = computed(() => (chrome.value ? inset(chrome.value.trailingInset) : 0))

  let stopChromeChange: (() => void) | undefined
  const checkLegacyFullScreen = () => { legacyFullScreen.value = looksFullScreen() }

  onMounted(() => {
    if (!isDesktop) return
    const bridge = window.bizhubDesktop
    if (isMacDesktop) {
      checkLegacyFullScreen()
      window.addEventListener('resize', checkLegacyFullScreen)
    }
    stopChromeChange = bridge?.onWindowChromeChange?.((next) => { chrome.value = next ?? null })
    bridge?.getInfo().then((info) => { if (info?.windowChrome && !chrome.value) chrome.value = info.windowChrome }).catch(() => {})
  })
  onBeforeUnmount(() => {
    window.removeEventListener('resize', checkLegacyFullScreen)
    stopChromeChange?.()
  })

  return { leadingInset, trailingInset }
}
