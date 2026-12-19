// 桌面版直读 ERPNext 的登录状态和启动数据（当前是谁、公司、企业配置包、能不能写账、站点时区、防伪令牌）。
// ERPNext 的接口和桌面版在同一个网址下（正式由门口网关转发 /api/method、/api/resource、/api/v2、/files、/private/files），
// 所以浏览器自己带 ERPNext 的登录凭证；frappe-ui 的取数从 window.csrf_token 读防伪令牌，这里在启动读口回来后写上。
import { readonly, ref } from 'vue'

export interface BizHubNativeVoiceBridge {
  start: (onPcmChunk: (chunk: ArrayBuffer) => void, onLevel?: (rms0to100: number) => void) => Promise<void>
  stop: () => Promise<void>
  release?: () => Promise<void>
}

export interface BizHubNativeBridge {
  platform: 'ios' | 'android' | 'harmonyos'
  appVersion?: string
  haptic?: (style?: 'light' | 'medium' | 'warning') => void
  switchWorkspace?: () => Promise<void>
  voice?: BizHubNativeVoiceBridge
}

export function getNativeBridge(): BizHubNativeBridge | undefined {
  return typeof window !== 'undefined' ? window.BizHubNativeBridge : undefined
}

export interface ErpnextBoot {
  csrf_token: string
  user: string
  default_company: string | null
  bizhub_profile_pack: unknown
  bizhub_page_write: boolean
  time_zone: string
}

// loading：还在问；ready：已登录 ERPNext；signed_out：没登录（ERPNext 回 401/403）；failed：网络或服务出错。
export type ErpnextSessionState = 'loading' | 'ready' | 'signed_out' | 'failed'

export const SESSION_READ_TIMEOUT_MS = 15_000

// 登录、核身份、退出这几次读取共用的超时：到点中断，读完立刻清掉计时。
// 不用浏览器自带的“到点自动中断”信号：Chrome 103 以前的内核（不少国产手机自带浏览器还是 97）没有它，一调就本地报错、请求根本发不出去。
export async function withSessionTimeout<T>(run: (signal: AbortSignal) => Promise<T>): Promise<T> {
  const controller = new AbortController()
  const timer = window.setTimeout(() => controller.abort(), SESSION_READ_TIMEOUT_MS)
  try {
    return await run(controller.signal)
  } finally {
    window.clearTimeout(timer)
  }
}

const state = ref<ErpnextSessionState>('loading')
const boot = ref<ErpnextBoot | null>(null)
let pending: Promise<ErpnextSessionState> | null = null

declare global {
  interface Window {
    csrf_token?: string
    BizHubNativeBridge?: BizHubNativeBridge
  }
}

async function readBoot(): Promise<ErpnextBoot | 'signed_out' | 'failed'> {
  try {
    return await withSessionTimeout(async (signal) => {
      const response = await fetch('/api/method/bizhub_erp.api.desktop_boot', {
        credentials: 'include',
        headers: { Accept: 'application/json' },
        signal,
      })
      if (response.status === 401 || response.status === 403) return 'signed_out'
      if (!response.ok) return 'failed'
      const payload = (await response.json()) as { message?: ErpnextBoot }
      if (!payload.message?.csrf_token) return 'failed'
      return payload.message
    })
  } catch {
    return 'failed'
  }
}

// 第一次用到 ERPNext 的页面调它；同时多处调用只发一次。失败后再调会重问。
export function ensureErpnextSession(): Promise<ErpnextSessionState> {
  if (state.value === 'ready') return Promise.resolve('ready')
  if (!pending) {
    state.value = 'loading'
    const request = readBoot().then((result) => {
      if (pending !== request) return state.value
      pending = null
      if (typeof result === 'string') {
        state.value = result
      } else {
        boot.value = result
        window.csrf_token = result.csrf_token
        state.value = 'ready'
      }
      return state.value
    })
    pending = request
  }
  return pending
}

const resetListeners = new Set<() => void>()

export function onErpnextSessionReset(listener: () => void) {
  resetListeners.add(listener)
}

// 退出或重新登录后调：下次用到时重问启动读口，拿新会话的防伪令牌。
export function resetErpnextSession() {
  state.value = 'loading'
  boot.value = null
  pending = null
  delete window.csrf_token
  for (const listener of resetListeners) listener()
}

export const erpnextSessionState = readonly(state)
export const erpnextBoot = readonly(boot)
