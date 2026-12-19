// 应用壳唯一一条推送连接的生命周期（纯模块，不依赖 Vue / 接口）。
// - wanted() 为真才连接；断线指数退避重连，连够 healthyMs 后下一次重连从最短间隔开始。
// - 心跳超过 idleMs 没到视为死链，主动断开重连；认证失败（401/403）退到最长间隔，等下次登录或可见时再同步。
// - 收到任何数据即“健康”；断开即不健康。健康时调用方不轮询。
export type LiveStreamHandle = { done: Promise<void>; cancel: () => void }

export const LIVE_STREAM_IDLE_MS = 50_000
export const LIVE_STREAM_RETRY_MIN_MS = 2_000
export const LIVE_STREAM_RETRY_MAX_MS = 300_000
export const LIVE_STREAM_HEALTHY_MS = 30_000

export function createLiveStream(deps: {
  open: (handlers: { onEvent: (event: string, data: any) => void; onChunk: () => void }) => LiveStreamHandle
  wanted: () => boolean
  onEvent: (event: string, data: any) => void
  onHealthChange?: (healthy: boolean) => void
  isAuthFailure?: (reason: unknown) => boolean
}) {
  let stream: LiveStreamHandle | null = null
  let healthy = false
  let openedAt = 0
  let retryTimer: ReturnType<typeof setTimeout> | null = null
  let retryDelay = LIVE_STREAM_RETRY_MIN_MS
  let idleTimer: ReturnType<typeof setTimeout> | null = null

  function setHealthy(next: boolean) {
    if (healthy === next) return
    healthy = next
    deps.onHealthChange?.(next)
  }

  function clearIdleTimer() {
    if (idleTimer !== null) clearTimeout(idleTimer)
    idleTimer = null
  }

  function armIdleTimer() {
    clearIdleTimer()
    idleTimer = setTimeout(() => {
      idleTimer = null
      stream?.cancel()
    }, LIVE_STREAM_IDLE_MS)
  }

  function close() {
    clearIdleTimer()
    if (retryTimer !== null) clearTimeout(retryTimer)
    retryTimer = null
    const current = stream
    stream = null
    setHealthy(false)
    current?.cancel()
  }

  function scheduleRetry() {
    if (retryTimer !== null || !deps.wanted()) return
    const delay = retryDelay
    retryDelay = Math.min(retryDelay * 2, LIVE_STREAM_RETRY_MAX_MS)
    retryTimer = setTimeout(() => {
      retryTimer = null
      open()
    }, delay)
  }

  function open() {
    if (stream || !deps.wanted()) return
    const current = deps.open({
      onEvent: (event, data) => {
        if (stream === current) deps.onEvent(event, data)
      },
      onChunk: () => {
        if (stream !== current) return
        setHealthy(true)
        armIdleTimer()
      },
    })
    stream = current
    openedAt = Date.now()
    armIdleTimer()
    current.done
      .catch((reason) => {
        if (deps.isAuthFailure?.(reason)) retryDelay = LIVE_STREAM_RETRY_MAX_MS
      })
      .finally(() => {
        if (stream !== current) return
        stream = null
        setHealthy(false)
        clearIdleTimer()
        if (Date.now() - openedAt >= LIVE_STREAM_HEALTHY_MS) retryDelay = LIVE_STREAM_RETRY_MIN_MS
        scheduleRetry()
      })
  }

  // 条件变化（路由、可见性、登录）后调用：需要就连，不需要就断。
  function sync() {
    if (!deps.wanted()) {
      close()
      return
    }
    open()
  }

  function reset() {
    close()
    retryDelay = LIVE_STREAM_RETRY_MIN_MS
  }

  return { sync, close, reset, isHealthy: () => healthy }
}
