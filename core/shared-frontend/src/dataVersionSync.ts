// 业务版本复核（纯模块，不依赖 Vue / 接口；应用壳只装一份）。
// - 推送流健康时只听推送里的 data_version，不轮询。
// - 首次加载、回到可见、重新聚焦、路由返回都调用 check()：短时间内只发一次 GET /api/data-versions。
// - 推送断开时，可见窗口每 30 秒复核一次；隐藏时暂停。
// - 旧后端（接口 404、字段缺失）：标记为不支持，不再请求，缓存退回原 TTL 行为，不报错。
// - 本端写入成功后 invalidate()：先标旧、立即复核；版本前进由复核叫订阅者重读，无法复核时直接叫订阅者重读。
import { parseDataVersion, type DataVersion, type ReadResourceCache, type VersionChange } from './readResourceCache.ts'

export const DATA_VERSION_POLL_MS = 30_000
export const DATA_VERSION_CHECK_DEDUPE_MS = 2_000

export type DataVersionFetchResult = DataVersion | 'unsupported'

export function createDataVersionSync(deps: {
  cache: Pick<ReadResourceCache, 'applyVersion' | 'stopVersionTracking' | 'invalidate' | 'notify' | 'version'>
  // 读不到（网络/5xx）抛错；后端没有这个接口或字段时返回 'unsupported'。
  fetchVersion: () => Promise<DataVersionFetchResult>
  isVisible: () => boolean
  // 登录、非登录页等应用壳条件；不满足时不复核、不轮询。
  isActive?: () => boolean
}) {
  let unsupported = false
  let streamHealthy = false
  let inFlight: Promise<VersionChange | 'failed' | 'skipped'> | null = null
  let rerun = false
  let lastCheckAt = Number.NEGATIVE_INFINITY
  let pollTimer: ReturnType<typeof setInterval> | null = null
  const changeListeners = new Set<(change: VersionChange) => void>()

  function apply(version: DataVersion): VersionChange {
    unsupported = false
    const change = deps.cache.applyVersion(version)
    if (change === 'changed' || change === 'epoch') {
      for (const listener of [...changeListeners]) listener(change)
    }
    return change
  }

  // 推送载荷里的 data_version；缺字段或形状不对直接忽略。
  function accept(raw: unknown) {
    const version = parseDataVersion(raw)
    if (version) apply(version)
  }

  function run(): Promise<VersionChange | 'failed' | 'skipped'> {
    lastCheckAt = Date.now()
    const current = Promise.resolve()
      .then(deps.fetchVersion)
      .then(
        (result) => {
          if (result === 'unsupported') {
            deps.cache.stopVersionTracking()
            unsupported = true
            return 'skipped' as const
          }
          return apply(result)
        },
        () => 'failed' as const,
      )
      .finally(() => {
        if (inFlight !== current) return
        inFlight = null
        if (rerun) {
          rerun = false
          void run()
        }
      })
    inFlight = current
    return current
  }

  // force：写入后立即复核（在途时读完再补一次）；否则短时间内去重。
  function check(options: { force?: boolean } = {}): Promise<VersionChange | 'failed' | 'skipped'> {
    if (unsupported || (deps.isActive && !deps.isActive())) return Promise.resolve('skipped')
    if (inFlight) {
      if (options.force) rerun = true
      return inFlight
    }
    if (!options.force && Date.now() - lastCheckAt < DATA_VERSION_CHECK_DEDUPE_MS) return Promise.resolve('skipped')
    return run()
  }

  async function invalidate(prefix?: string) {
    deps.cache.invalidate(prefix, { notify: false })
    const result = await check({ force: true })
    // 版本前进：applyVersion 已叫订阅者重读；版本没动：这次写入没改业务数据，不必重读。
    // 无法复核（旧后端、读失败、刚拿到第一个版本）时直接叫订阅者重读。
    if (result !== 'changed' && result !== 'epoch' && result !== 'same') deps.cache.notify(prefix)
  }

  function setStreamHealthy(healthy: boolean) {
    streamHealthy = healthy
  }

  function pollTick() {
    if (streamHealthy || unsupported || !deps.isVisible()) return
    void check()
  }

  function start() {
    if (pollTimer === null) pollTimer = setInterval(pollTick, DATA_VERSION_POLL_MS)
  }

  function stop() {
    if (pollTimer !== null) clearInterval(pollTimer)
    pollTimer = null
  }

  function onChange(listener: (change: VersionChange) => void) {
    changeListeners.add(listener)
    return () => { changeListeners.delete(listener) }
  }

  return {
    accept,
    check,
    invalidate,
    setStreamHealthy,
    start,
    stop,
    onChange,
    // 版本在跟踪中（后端支持且已读到）；不支持时页面退回原有的定时刷新。
    isTracking: () => !unsupported && deps.cache.version() !== null,
  }
}

export type DataVersionSync = ReturnType<typeof createDataVersionSync>
