export type PwaNotificationSurface = 'app'
export type PwaNotificationTopic = 'review_required' | 'urgent_attention' | 'system_critical'
export type PwaNotificationPhase =
  | 'unsupported'
  | 'disabled'
  | 'enabling'
  | 'enabled'
  | 'denied'
  | 'error'

export type PwaNotificationState = {
  phase: PwaNotificationPhase
  message: string
  enabled: boolean
  busy: boolean
  topics: PwaNotificationTopic[]
  allowedTopics: PwaNotificationTopic[]
  // BizHub Desktop 客户端：同一个开关和类别，由客户端弹系统通知，不走浏览器推送。
  desktop?: boolean
}

export type PwaNotificationOptions = {
  surface: PwaNotificationSurface
  getAuthToken: () => string | null
}

const STATE_EVENT = 'bizhub:pwa-notification-state'
const TOGGLE_EVENT = 'bizhub:pwa-toggle-notifications'
const INSTALLATION_PREFIX = 'bizhub.pwa.push.installation'
const DESKTOP_PREFERENCE_KEY = 'bizhub.desktop.notifications'
// 客户端默认只弹两类：“要你处理”新增一条、紧急异常。
const DESKTOP_TOPICS: PwaNotificationTopic[] = ['review_required', 'urgent_attention']

// 新版客户端开了“弹通知、设角标”两个动作时才走客户端通知；老客户端照旧。
export function desktopNotificationBridge(): {
  showNotification: (notification: { title: string; path: string }) => Promise<unknown>
  setBadgeCount: (count: number) => Promise<unknown>
} | null {
  if (typeof window === 'undefined') return null
  const bridge = (window as any).bizhubDesktop
  return typeof bridge?.showNotification === 'function' && typeof bridge?.setBadgeCount === 'function' ? bridge : null
}

export function desktopNotificationPreferences(): { enabled: boolean; topics: PwaNotificationTopic[] } {
  try {
    const stored = JSON.parse(localStorage.getItem(DESKTOP_PREFERENCE_KEY) || 'null')
    if (stored && typeof stored === 'object') {
      return { enabled: stored.enabled !== false, topics: normalizedTopics(stored.topics, DESKTOP_TOPICS) }
    }
  } catch { /* 读不到设置时按默认：开启、两类都弹。 */ }
  return { enabled: true, topics: [...DESKTOP_TOPICS] }
}

function saveDesktopPreferences(next: { enabled: boolean; topics: PwaNotificationTopic[] }) {
  try { localStorage.setItem(DESKTOP_PREFERENCE_KEY, JSON.stringify(next)) } catch { /* 存不下时本次仍按所选生效。 */ }
}

function desktopState(message?: string): PwaNotificationState {
  const preferences = desktopNotificationPreferences()
  return {
    phase: preferences.enabled ? 'enabled' : 'disabled',
    message: message || (preferences.enabled ? '系统通知已开启' : '开启系统通知'),
    enabled: preferences.enabled,
    busy: false,
    topics: preferences.topics,
    allowedTopics: [...DESKTOP_TOPICS],
    desktop: true,
  }
}

let activeOptions: PwaNotificationOptions | null = null
let operation: Promise<void> | null = null
let currentState: PwaNotificationState = {
  phase: 'disabled',
  message: '开启系统通知',
  enabled: false,
  busy: false,
  topics: [],
  allowedTopics: [],
}

function allowedTopics(): PwaNotificationTopic[] {
  return ['system_critical', 'urgent_attention', 'review_required']
}

function defaultTopics(): PwaNotificationTopic[] {
  return ['system_critical', 'urgent_attention', 'review_required']
}

function normalizedTopics(value: unknown, allowed: PwaNotificationTopic[]): PwaNotificationTopic[] {
  if (!Array.isArray(value)) return []
  const allowedSet = new Set(allowed)
  return [...new Set(value.map((item) => String(item) as PwaNotificationTopic).filter((item) => allowedSet.has(item)))]
}

function state(
  phase: PwaNotificationPhase,
  message: string,
  payload: { topics?: unknown; allowed_topics?: unknown } = {},
): PwaNotificationState {
  const allowed = normalizedTopics(payload.allowed_topics, allowedTopics())
  const resolvedAllowed = allowed.length ? allowed : allowedTopics()
  const payloadHasTopics = Array.isArray(payload.topics)
  return {
    phase,
    message,
    enabled: phase === 'enabled',
    busy: phase === 'enabling',
    topics: payloadHasTopics
      ? normalizedTopics(payload.topics, resolvedAllowed)
      : currentState.topics.length ? normalizedTopics(currentState.topics, resolvedAllowed) : defaultTopics(),
    allowedTopics: resolvedAllowed,
  }
}

function emit(next: PwaNotificationState) {
  currentState = next
  window.dispatchEvent(new CustomEvent<PwaNotificationState>(STATE_EVENT, { detail: next }))
}

function supported() {
  return 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
}

function installationId(surface: PwaNotificationSurface): string {
  const key = `${INSTALLATION_PREFIX}.${surface}`
  const existing = localStorage.getItem(key)?.trim()
  if (existing) return existing
  const random = typeof crypto.randomUUID === 'function'
    ? crypto.randomUUID()
    : `${Date.now().toString(36)}-${crypto.getRandomValues(new Uint32Array(4)).join('-')}`
  const value = `${surface}:${random}`
  localStorage.setItem(key, value)
  return value
}

function applicationServerKey(value: string): ArrayBuffer {
  const normalized = value.replace(/-/g, '+').replace(/_/g, '/')
  const decoded = atob(normalized + '='.repeat((4 - normalized.length % 4) % 4))
  const bytes = new Uint8Array(new ArrayBuffer(decoded.length))
  for (let index = 0; index < decoded.length; index += 1) bytes[index] = decoded.charCodeAt(index)
  return bytes.buffer
}

async function requestJson(path: string, init: RequestInit = {}) {
  if (!activeOptions) throw new Error('通知尚未初始化')
  const token = activeOptions.getAuthToken()
  if (!token) throw new Error('请先登录后再开启通知')
  const headers = new Headers(init.headers)
  headers.set('Authorization', `Bearer ${token}`)
  if (init.body) headers.set('Content-Type', 'application/json')
  const response = await fetch(path, { ...init, headers, cache: 'no-store' })
  const payload = await response.json().catch(() => ({}))
  if (!response.ok) {
    const detail = typeof payload?.detail === 'string' ? payload.detail : '通知服务暂时不可用'
    throw new Error(detail)
  }
  return payload
}

function subscriptionBody(subscription: PushSubscription, topics?: PwaNotificationTopic[]) {
  if (!activeOptions) throw new Error('通知尚未初始化')
  const serialized = subscription.toJSON()
  const endpoint = serialized.endpoint || subscription.endpoint
  const p256dh = serialized.keys?.p256dh
  const auth = serialized.keys?.auth
  if (!endpoint || !p256dh || !auth) throw new Error('浏览器没有返回完整通知订阅')
  const body: Record<string, unknown> = {
    installation_id: installationId(activeOptions.surface),
    surface: activeOptions.surface,
    endpoint,
    keys: { p256dh, auth },
  }
  if (topics) body.topics = topics
  return body
}

async function registerSubscription(subscription: PushSubscription, topics?: PwaNotificationTopic[]) {
  return requestJson('/api/pwa-push/subscriptions', {
    method: 'POST',
    body: JSON.stringify(subscriptionBody(subscription, topics)),
  })
}

async function existingSubscription(): Promise<PushSubscription | null> {
  const registration = await navigator.serviceWorker.ready
  return registration.pushManager.getSubscription()
}

export async function refreshPwaNotificationState(options = activeOptions): Promise<PwaNotificationState> {
  if (options) activeOptions = options
  if (desktopNotificationBridge()) {
    const next = desktopState()
    emit(next)
    return next
  }
  if (!supported()) {
    const next = state('unsupported', '当前浏览器不支持系统通知')
    emit(next)
    return next
  }
  if (Notification.permission === 'denied') {
    const next = state('denied', '通知已被浏览器阻止')
    emit(next)
    return next
  }
  const subscription = await existingSubscription().catch(() => null)
  if (Notification.permission === 'granted' && subscription && activeOptions?.getAuthToken()) {
    try {
      const payload = await registerSubscription(subscription)
      const next = state('enabled', '系统通知已开启', payload)
      emit(next)
      return next
    } catch (error) {
      const next = state('error', error instanceof Error ? error.message : '通知同步失败')
      emit(next)
      return next
    }
  }
  const next = state('disabled', '开启系统通知')
  emit(next)
  return next
}

async function enableNotifications() {
  if (!activeOptions) throw new Error('通知尚未初始化')
  emit(state('enabling', '正在开启通知'))
  const permission = await Notification.requestPermission()
  if (permission === 'denied') {
    emit(state('denied', '通知已被浏览器阻止'))
    return
  }
  if (permission !== 'granted') {
    emit(state('disabled', '未开启系统通知'))
    return
  }
  const config = await requestJson('/api/pwa-push/config')
  if (!config?.enabled || !config?.public_key) throw new Error('系统通知尚未在服务器启用')
  const registration = await navigator.serviceWorker.ready
  const subscription = await registration.pushManager.getSubscription() || await registration.pushManager.subscribe({
    userVisibleOnly: true,
    applicationServerKey: applicationServerKey(String(config.public_key)),
  })
  const payload = await registerSubscription(subscription)
  emit(state('enabled', '系统通知已开启', payload))
  try {
    const body = subscriptionBody(subscription)
    await requestJson('/api/pwa-push/test', {
      method: 'POST',
      body: JSON.stringify({ installation_id: body.installation_id, endpoint: body.endpoint }),
    })
  } catch {
    // The subscription remains valid. A transient test-delivery failure must
    // not revoke user permission or create a second browser subscription.
  }
}

async function disableNotifications({ unsubscribeBrowser = true } = {}) {
  if (!activeOptions) return
  const subscription = await existingSubscription().catch(() => null)
  if (subscription && activeOptions.getAuthToken()) {
    await requestJson('/api/pwa-push/subscriptions', {
      method: 'DELETE',
      body: JSON.stringify({
        installation_id: installationId(activeOptions.surface),
        endpoint: subscription.endpoint,
      }),
    })
  }
  if (subscription && unsubscribeBrowser) await subscription.unsubscribe()
  emit(state('disabled', '开启系统通知'))
}

export function togglePwaNotifications() {
  if (operation) return operation
  operation = (async () => {
    if (desktopNotificationBridge()) {
      const current = desktopNotificationPreferences()
      saveDesktopPreferences({ ...current, enabled: !current.enabled })
      emit(desktopState())
      return
    }
    if (!supported()) {
      emit(state('unsupported', '当前浏览器不支持系统通知'))
      return
    }
    if (currentState.enabled) {
      await disableNotifications()
    } else {
      await enableNotifications()
    }
  })()
    .catch((error) => emit(state('error', error instanceof Error ? error.message : '通知设置失败')))
    .finally(() => { operation = null })
  return operation
}

export function updatePwaNotificationTopics(topics: PwaNotificationTopic[]) {
  if (operation) return operation
  operation = (async () => {
    if (desktopNotificationBridge()) {
      const current = desktopNotificationPreferences()
      saveDesktopPreferences({ ...current, topics: normalizedTopics(topics, DESKTOP_TOPICS) })
      emit(desktopState('通知类别已更新'))
      return
    }
    if (!currentState.enabled) throw new Error('请先开启系统通知')
    const subscription = await existingSubscription()
    if (!subscription) throw new Error('当前设备没有有效通知订阅')
    const selected = normalizedTopics(topics, currentState.allowedTopics)
    const payload = await registerSubscription(subscription, selected)
    emit(state('enabled', '通知类别已更新', payload))
  })()
    .catch((error) => emit(state('enabled', error instanceof Error ? error.message : '通知类别更新失败')))
    .finally(() => { operation = null })
  return operation
}

export async function pausePwaNotifications() {
  // 客户端的开关是这台电脑的偏好，退出账号不改它；角标由客户端在退出时清零。
  if (desktopNotificationBridge()) return
  try {
    await disableNotifications({ unsubscribeBrowser: false })
  } catch {
    // Logout remains authoritative. The backend also expires subscriptions by
    // auth session and disables the current session in /api/auth/logout.
  }
}

export function setupPwaNotifications(options: PwaNotificationOptions) {
  activeOptions = options
  currentState = desktopNotificationBridge() ? desktopState() : state('disabled', '开启系统通知', {
    topics: defaultTopics(),
    allowed_topics: allowedTopics(),
  })
  window.addEventListener(TOGGLE_EVENT, () => { void togglePwaNotifications() })
  window.addEventListener('online', () => { void refreshPwaNotificationState() })
  window.addEventListener('focus', () => { void refreshPwaNotificationState() })
  void refreshPwaNotificationState()
}
