export interface BizHubWorkspaceLoginResult {
  ok: boolean
  status: number
  errorCode?: string
  origin?: string
  targetUrl?: string
  user?: string
  accountName?: string
}

export interface BizHubNativeVoiceBridge {
  start: (onPcmChunk: (chunk: ArrayBuffer) => void, onLevel?: (rms0to100: number) => void) => Promise<void>
  stop: () => Promise<void>
  release?: () => Promise<void>
}

export interface BizHubNativeBridge {
  platform: 'ios' | 'android' | 'harmonyos'
  appVersion?: string
  getWorkspaceOrigin?: () => string
  setWorkspaceOrigin?: (origin: string) => Promise<void>
  loginWorkspace?: (params: { origin: string; accountId: string; password: string }) => Promise<BizHubWorkspaceLoginResult>
  reconnectWorkspace?: () => Promise<{ ok: boolean }>
  haptic?: (style?: 'light' | 'medium' | 'warning') => void
  switchWorkspace?: () => Promise<void>
  voice?: BizHubNativeVoiceBridge
}

declare global {
  interface Window {
    BizHubNativeBridge?: BizHubNativeBridge
  }
}
