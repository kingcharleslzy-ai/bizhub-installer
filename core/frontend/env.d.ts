/// <reference types="vite/client" />

/** 本页代码构建时的提交号（和 /app/version.json 的 git.commit 同值）；本机开发为 null。 */
declare const __BIZHUB_BUILD_COMMIT__: string | null

type BizHubDesktopUpdateState = {
  appVersion: string
  status: string
  version: string
  progress: number
  error: string
  downloaded: boolean
  lastCheckedAt: string
}

type BizHubFontSize = 'sm' | 'md' | 'lg' | 'xl'

type BizHubDesktopPreferences = {
  schemaVersion: 'bizhub.desktop-preferences.v1'
  theme: 'system' | 'light' | 'dark'
  effectiveTheme: 'light' | 'dark'
  density: 'standard' | 'compact'
  fontSize?: BizHubFontSize
  zoomPercent: 90 | 100 | 110
  closeBehavior: 'background' | 'quit'
  launchAtLogin: boolean
  automaticUpdates: boolean
}

/** 桌面客户端窗口按钮占的位置（和 bizhub-bos 桌面外壳约定的只读结构，老客户端没有）：页面顶栏照它给窗口按钮让位。 */
type BizHubDesktopWindowChrome = {
  platform?: string
  titleBarStyle?: string
  titleBarHeight?: number
  isFullScreen?: boolean
  /** 左边让多宽：macOS 窗口态 78，其余 0 */
  leadingInset?: number
  /** 右边让多宽：Windows 融合顶栏窗口态 138，其余 0 */
  trailingInset?: number
}

type BizHubDesktopCloudInfo = {
  schemaVersion: 'bizhub.desktop-cloud-info.v1'
  appVersion: string
  mode: 'cloud'
  rememberedLogin: boolean
  automaticUpdates: boolean
  checkIntervalHours: number
  update: BizHubDesktopUpdateState
  preferences?: BizHubDesktopPreferences
  windowChrome?: BizHubDesktopWindowChrome
}

interface Window {
  bizhubDesktop?: {
    getInfo: () => Promise<BizHubDesktopCloudInfo>
    getPreferences?: () => Promise<BizHubDesktopPreferences>
    updatePreferences?: (patch: Partial<Omit<BizHubDesktopPreferences, 'schemaVersion' | 'effectiveTheme'>>) => Promise<BizHubDesktopPreferences>
    onPreferencesChange?: (listener: (preferences: BizHubDesktopPreferences) => void) => () => void
    onWindowChromeChange?: (listener: (chrome: BizHubDesktopWindowChrome) => void) => () => void
    checkUpdate: () => Promise<BizHubDesktopUpdateState>
    switchAccount: () => Promise<{ status: 'switching' }>
  }
}
