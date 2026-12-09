export interface BizHubNativeVoiceBridge {
  warmup?: () => Promise<{ ok: boolean }>
  start: (onPcmChunk: (chunk: ArrayBuffer) => void, onLevel?: (rms0to100: number) => void) => Promise<void>
  stop: () => Promise<void>
  release?: () => Promise<void>
}

export interface BizHubNativeBridge {
  platform: 'ios' | 'android' | 'harmonyos'
  appVersion?: string
  getWorkspaceOrigin?: () => string
  setWorkspaceOrigin?: (origin: string) => Promise<void>
  getAuthToken?: () => Promise<string | null>
  setAuthToken?: (token: string | null) => Promise<void>
  haptic?: (style?: 'light' | 'medium' | 'warning') => void
  switchWorkspace?: () => Promise<void>
  voice?: BizHubNativeVoiceBridge
}

declare global {
  interface Window {
    BizHubNativeBridge?: BizHubNativeBridge
  }
}
