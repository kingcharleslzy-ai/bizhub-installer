import { computed, readonly, ref, watch } from 'vue'
import { isBizHubDesktopShell } from '../productSurface'

export type ClientFontSize = BizHubFontSize

export const FONT_SIZE_OPTIONS: ReadonlyArray<{ key: ClientFontSize; label: string }> = [
  { key: 'sm', label: '偏小' },
  { key: 'md', label: '标准' },
  { key: 'lg', label: '偏大' },
  { key: 'xl', label: '超大' },
]

function normalizeFontSize(value: unknown): ClientFontSize {
  return value === 'sm' || value === 'md' || value === 'lg' || value === 'xl' ? value : 'md'
}

type PreferencePatch = Partial<Omit<BizHubDesktopPreferences, 'schemaVersion' | 'effectiveTheme'>>

const WEB_PREFERENCES_KEY = 'bizhub.web.preferences.v1'
const preferences = ref<BizHubDesktopPreferences>({
  schemaVersion: 'bizhub.desktop-preferences.v1',
  theme: 'system',
  effectiveTheme: 'light',
  density: 'standard',
  fontSize: 'md',
  zoomPercent: 100,
  closeBehavior: 'background',
  launchAtLogin: false,
  automaticUpdates: true,
})
const desktopInfo = ref<BizHubDesktopCloudInfo | null>(null)
const busy = ref(false)
const error = ref('')
const isDesktop = isBizHubDesktopShell()
const desktopBridge = isDesktop ? window.bizhubDesktop : undefined
const preferencesSupported = !isDesktop || Boolean(
  desktopBridge?.getPreferences && desktopBridge.updatePreferences && desktopBridge.onPreferencesChange,
)
let systemColor: MediaQueryList | undefined

function applyPreferences(next: BizHubDesktopPreferences) {
  const fontSize = normalizeFontSize(next.fontSize ?? preferences.value.fontSize)
  const resolved = { ...next, fontSize }
  preferences.value = resolved
  document.documentElement.dataset.theme = resolved.effectiveTheme
  document.documentElement.dataset.density = resolved.density
  document.documentElement.dataset.fontScale = fontSize
  document.documentElement.style.colorScheme = resolved.effectiveTheme
  // 浏览器顶栏和 App 状态条按 theme-color 取色、定字色：页面自己选了深色或浅色时也跟着换，不只跟系统（两色同 index.html）。
  for (const meta of document.querySelectorAll<HTMLMetaElement>('meta[name="theme-color"]')) {
    meta.content = resolved.effectiveTheme === 'dark' ? '#16181b' : '#f8f9fa'
  }
}

function applyWebPreferences(patch: PreferencePatch = {}) {
  const merged = { ...preferences.value, ...patch }
  const { theme, density } = merged
  const fontSize = normalizeFontSize(merged.fontSize)
  const effectiveTheme = theme === 'system' ? (systemColor?.matches ? 'dark' : 'light') : theme
  applyPreferences({ ...preferences.value, theme, density, fontSize, effectiveTheme })
}

function readWebPreferences(): PreferencePatch {
  try {
    const saved = JSON.parse(window.localStorage.getItem(WEB_PREFERENCES_KEY) ?? 'null')
    return {
      theme: saved?.theme === 'light' || saved?.theme === 'dark' ? saved.theme : 'system',
      density: saved?.density === 'compact' ? 'compact' : 'standard',
      fontSize: normalizeFontSize(saved?.fontSize),
    }
  } catch {
    return { theme: 'system', density: 'standard', fontSize: 'md' }
  }
}

function persistLocalPreferences(next: Pick<BizHubDesktopPreferences, 'theme' | 'density' | 'fontSize'>) {
  try {
    window.localStorage.setItem(WEB_PREFERENCES_KEY, JSON.stringify({
      theme: next.theme,
      density: next.density,
      fontSize: normalizeFontSize(next.fontSize),
    }))
  } catch {
    // A browser with restricted storage still applies the choice for this page.
  }
}

/** Start at the app root so the shell and login share the settings panel's appearance. */
export function startClientPreferences() {
  if (!isDesktop) {
    systemColor = window.matchMedia('(prefers-color-scheme: dark)')
    applyWebPreferences(readWebPreferences())
    const onSystemChange = () => applyWebPreferences()
    systemColor.addEventListener('change', onSystemChange)
    const media = systemColor
    return () => media.removeEventListener('change', onSystemChange)
  }

  const initialFontSize = normalizeFontSize(readWebPreferences().fontSize)
  applyPreferences({ ...preferences.value, fontSize: initialFontSize })
  let active = true
  let receivedChange = false
  const unsubscribe = desktopBridge?.onPreferencesChange?.((next) => {
    receivedChange = true
    applyPreferences({ ...next, fontSize: preferences.value.fontSize ?? initialFontSize })
  })
  void desktopBridge?.getPreferences?.().then((next) => {
    if (active && !receivedChange) applyPreferences({ ...next, fontSize: preferences.value.fontSize ?? initialFontSize })
  }).catch(() => {
    // Older clients can still open the workspace when preferences are unavailable.
  })
  return () => {
    active = false
    unsubscribe?.()
  }
}

async function refreshDesktopInfo() {
  if (!desktopBridge || busy.value) return
  busy.value = true
  error.value = ''
  try {
    desktopInfo.value = await desktopBridge.getInfo()
  } catch {
    error.value = '暂时无法读取客户端状态，当前业务仍可正常使用。'
  } finally {
    busy.value = false
  }
}

async function setPreference(patch: PreferencePatch) {
  if (!isDesktop) {
    applyWebPreferences(patch)
    persistLocalPreferences(preferences.value)
    return
  }

  const { fontSize, ...desktopPatch } = patch
  if (fontSize !== undefined) {
    const nextFontSize = normalizeFontSize(fontSize)
    applyPreferences({ ...preferences.value, fontSize: nextFontSize })
    persistLocalPreferences(preferences.value)
  }
  if (!Object.keys(desktopPatch).length) return

  if (busy.value || !desktopBridge?.updatePreferences) return
  busy.value = true
  error.value = ''
  try {
    const updated = await desktopBridge.updatePreferences(desktopPatch)
    applyPreferences({ ...updated, fontSize: preferences.value.fontSize })
    desktopInfo.value = await desktopBridge.getInfo()
  } catch {
    error.value = '客户端设置保存失败，请稍后重试。'
  } finally {
    busy.value = false
  }
}

async function checkDesktopUpdate() {
  if (!desktopBridge || busy.value) return
  busy.value = true
  error.value = ''
  try {
    const update = await desktopBridge.checkUpdate()
    desktopInfo.value = { ...(desktopInfo.value ?? await desktopBridge.getInfo()), update }
  } catch {
    error.value = '暂时无法检查客户端更新，请稍后重试。'
  } finally {
    busy.value = false
  }
}

async function switchDesktopAccount() {
  if (!desktopBridge || busy.value) return
  busy.value = true
  error.value = ''
  try {
    await desktopBridge.switchAccount()
  } catch {
    busy.value = false
    error.value = '暂时无法切换账号，请稍后重试。'
  }
}

function checkWebUpdate() {
  window.dispatchEvent(new CustomEvent('bizhub:pwa-check-update'))
}

const desktopUpdateLabel = computed(() => {
  const update = desktopInfo.value?.update
  if (!update) return '尚未读取'
  if (update.status === 'checking') return '正在检查更新…'
  if (update.status === 'downloading') return `正在下载 ${update.progress || 0}%`
  if (update.status === 'downloaded') return `版本 ${update.version} 已下载，等待重启安装`
  if (update.status === 'available') return `发现新版本 ${update.version}`
  if (update.status === 'up-to-date') return '当前已是最新版本'
  if (update.status === 'error') return '暂时无法检查更新'
  return desktopInfo.value?.automaticUpdates
    ? `每 ${desktopInfo.value.checkIntervalHours} 小时自动检查，也可手动检查`
    : '自动更新未启用，可手动检查'
})

export function useClientPreferences() {
  return {
    isDesktop,
    preferencesSupported,
    preferences: readonly(preferences),
    desktopInfo: readonly(desktopInfo),
    busy: readonly(busy),
    error: readonly(error),
    desktopUpdateLabel,
    refreshDesktopInfo,
    setPreference,
    checkDesktopUpdate,
    switchDesktopAccount,
    checkWebUpdate,
  }
}

/** 按站点和登录账号记在本机，不向桌面偏好桥传手机字段。 */
export function useReducedTransparency(account: () => string) {
  const reduced = ref(false)
  const key = computed(() => WEB_PREFERENCES_KEY + '.solid.' + account())
  watch(key, value => {
    try { reduced.value = localStorage.getItem(value) === '1' }
    catch { reduced.value = true }
  }, { immediate: true, flush: 'sync' })
  return computed({
    get: () => reduced.value,
    set(value: boolean) {
      reduced.value = value
      try { localStorage.setItem(key.value, value ? '1' : '0') } catch { /* 本次仍生效 */ }
    },
  })
}
