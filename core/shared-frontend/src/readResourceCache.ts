// 只读资源的唯一前端缓存（纯模块，不依赖 Vue / axios，便于单测；页面资源 useReadResource 共用）。
//
// - 同一 key（认证范围 + 资源 + 查询参数）共用一份数据和一次在途请求。
// - 新鲜度：后端提供业务版本（GET /api/data-versions、attention 推送里的 data_version）后按版本判断，
//   版本不变就一直复用、不发业务 GET；没有版本（旧后端、版本还没读到）时按 TTL，与原行为一致。
// - 版本变化 / 本端写入：只“标旧”，旧数据留给页面先显示，订阅者后台换新；
//   标旧之前发出的请求不再合并；后发先至时，先发的旧请求读回也不覆盖新结果。
// - epoch 变化（数据库被替换/恢复）：全部数据作废，订阅者重读。
// - 退出登录、401/403：按认证范围整段清除（purge），不再显示，也不自动重读。
// - 读取失败默认保留旧值；资源可声明哪些失败说明旧数据已不可信（如受控 404）及失败时旧值最多保留多久。
// - 本机留存（可选，useStore）：读到的新值同时交给本机存储；启动时 restore() 读回的旧值只用来先显示，
//   一律算旧、必定向服务器换新一次；清除、作废、撤值时本机那份同步删掉。
export type DataVersion = { epoch: string; version: number }

export type ReadOptions = {
  // 没有业务版本时的有效期；不跟版本走的读取（versioned=false）只认它。
  ttlMs?: number
  // 跳过新鲜度判断，立即向服务器读（不合并进已有的在途请求）。
  force?: boolean
  // 跟业务版本走：版本已知且未变时不受 TTL 限制。
  versioned?: boolean
  // 读取失败时旧值的去留（只作用于本 key）：dropOnError 命中（服务端明确不存在/不可见）立即撤下；
  // 否则旧值读回已超过 keepLastGoodMs 也撤下，不再当作“上次结果”显示。
  dropOnError?: (error: unknown) => boolean
  keepLastGoodMs?: number
}

export type StoredRead = { key: string; value: unknown; fetchedAt: number; version: DataVersion | null }

// 本机存储的最小接口（实现见 readCacheDiskStore.ts）；写入失败由实现自行吞掉，不影响读取。
export type ReadCacheStore = {
  put(record: StoredRead): void
  remove(key: string): void
  clear(prefix?: string): void
}

export type CacheEntrySnapshot<T = unknown> = {
  hasValue: boolean
  value: T | undefined
  fetchedAt: number
  generation: number
  fetching: boolean
}

export type VersionChange = 'initial' | 'same' | 'changed' | 'epoch'

type InFlight = {
  promise: Promise<unknown>
  seq: number
  generation: number
  version: DataVersion | null
}

type Entry = {
  hasValue: boolean
  value: unknown
  fetchedAt: number
  // 数据对应的版本（请求发出时已知的版本）；null = 发出时还不知道版本，只能按 TTL。
  version: DataVersion | null
  // 每次标旧 +1；请求记下发出时的值，读回时不一致就是旧数据。
  generation: number
  valueGeneration: number
  appliedSeq: number
  inFlight: InFlight | null
  // 值来自本机留存、还没向服务器换新过。
  restored: boolean
}

export const READ_CACHE_DEFAULT_TTL_MS = 30_000
const READ_CACHE_MAX_ENTRIES = 300

function sameVersion(left: DataVersion | null, right: DataVersion | null) {
  return Boolean(left && right && left.epoch === right.epoch && left.version === right.version)
}

function sameLocalDay(left: number, right: number) {
  return new Date(left).toDateString() === new Date(right).toDateString()
}

// 后端缺字段或形状不对（旧后端）一律当作“没有版本”，不报错。
export function parseDataVersion(raw: unknown): DataVersion | null {
  if (!raw || typeof raw !== 'object') return null
  const source = raw as Record<string, unknown>
  const epoch = typeof source.epoch === 'string' ? source.epoch.trim() : ''
  if (!epoch || typeof source.version !== 'number' || !Number.isFinite(source.version)) return null
  return { epoch, version: source.version }
}

export function createReadResourceCache(options: { defaultTtlMs?: number; maxEntries?: number } = {}) {
  const defaultTtlMs = options.defaultTtlMs ?? READ_CACHE_DEFAULT_TTL_MS
  const maxEntries = options.maxEntries ?? READ_CACHE_MAX_ENTRIES
  const entries = new Map<string, Entry>()
  const listeners = new Map<string, Set<() => void>>()
  const anyListeners = new Set<() => void>()
  let currentVersion: DataVersion | null = null
  let trackingVersion = false
  let seq = 0
  let store: ReadCacheStore | null = null

  function notify(key: string) {
    for (const listener of [...(listeners.get(key) || [])]) listener()
    for (const listener of [...anyListeners]) listener()
  }

  function notifyMatching(prefix?: string) {
    for (const key of [...listeners.keys()]) {
      if (!prefix || key.startsWith(prefix)) notify(key)
    }
  }

  function entryFresh(entry: Entry, readOptions: ReadOptions) {
    if (!entry.hasValue || entry.valueGeneration !== entry.generation) return false
    if (readOptions.versioned && trackingVersion && currentVersion && entry.version) {
      // 跨过本地零点也算旧：逾期天数、本年/本月统计等按日期算的内容不会因版本不变而停在昨天。
      return sameVersion(entry.version, currentVersion) && sameLocalDay(entry.fetchedAt, Date.now())
    }
    return Date.now() - entry.fetchedAt < (readOptions.ttlMs ?? defaultTtlMs)
  }

  // 只驻留内存、限量；有订阅者或在途的条目不淘汰。
  function trim() {
    if (entries.size <= maxEntries) return
    for (const [key, entry] of entries) {
      if (entries.size <= maxEntries) break
      if (listeners.get(key)?.size || entry.inFlight) continue
      entries.delete(key)
    }
  }

  function read<T>(key: string, fetcher: () => Promise<T>, readOptions: ReadOptions = {}): Promise<T> {
    let entry = entries.get(key)
    if (entry && !readOptions.force) {
      if (entryFresh(entry, readOptions)) return Promise.resolve(entry.value as T)
      const pending = entry.inFlight
      if (pending && pending.generation === entry.generation) return pending.promise as Promise<T>
    }
    if (!entry) {
      entry = {
        hasValue: false,
        value: undefined,
        fetchedAt: 0,
        version: null,
        generation: 0,
        valueGeneration: 0,
        appliedSeq: 0,
        inFlight: null,
        restored: false,
      }
      entries.set(key, entry)
    }
    const owner = entry
    const flight: InFlight = { promise: Promise.resolve(), seq: ++seq, generation: owner.generation, version: currentVersion }
    let request: Promise<T>
    try {
      request = Promise.resolve(fetcher())
    } catch (error) {
      request = Promise.reject(error)
    }
    flight.promise = request
      .then(
        (value) => {
          if (owner.inFlight === flight) owner.inFlight = null
          // 被清除后读回的结果不回填；更晚发出的请求已经落地时也不回填。
          if (entries.get(key) === owner && flight.seq > owner.appliedSeq) {
            owner.hasValue = true
            owner.value = value
            owner.fetchedAt = Date.now()
            owner.version = flight.version
            owner.valueGeneration = flight.generation
            owner.appliedSeq = flight.seq
            owner.restored = false
            entries.delete(key)
            entries.set(key, owner)
            trim()
            store?.put({ key, value, fetchedAt: owner.fetchedAt, version: owner.version })
          }
          notify(key)
          return value
        },
        (error) => {
          if (owner.inFlight === flight) owner.inFlight = null
          const expired = readOptions.keepLastGoodMs !== undefined && Date.now() - owner.fetchedAt > readOptions.keepLastGoodMs
          // 更晚发出的请求已经落地时不动它的结果。
          if (owner.hasValue && entries.get(key) === owner && flight.seq > owner.appliedSeq
            && (expired || readOptions.dropOnError?.(error))) {
            owner.hasValue = false
            owner.value = undefined
            owner.version = null
            owner.appliedSeq = flight.seq
            owner.restored = false
            store?.remove(key)
          }
          notify(key)
          throw error
        },
      )
    owner.inFlight = flight
    return flight.promise as Promise<T>
  }

  function peek<T = unknown>(key: string): CacheEntrySnapshot<T> | undefined {
    const entry = entries.get(key)
    if (!entry) return undefined
    return {
      hasValue: entry.hasValue,
      value: entry.value as T | undefined,
      fetchedAt: entry.fetchedAt,
      generation: entry.generation,
      fetching: Boolean(entry.inFlight),
    }
  }

  function isFresh(key: string, readOptions: ReadOptions = {}) {
    const entry = entries.get(key)
    return Boolean(entry && entryFresh(entry, readOptions))
  }

  function subscribe(key: string, listener: () => void) {
    let set = listeners.get(key)
    if (!set) {
      set = new Set()
      listeners.set(key, set)
    }
    set.add(listener)
    return () => {
      const current = listeners.get(key)
      if (!current) return
      current.delete(listener)
      if (!current.size) listeners.delete(key)
    }
  }

  // 标旧（数据保留给页面先显示）。notify=false：先不叫订阅者重读，由调用方复核版本后再 notify。
  function invalidate(prefix?: string, invalidateOptions: { notify?: boolean } = {}) {
    for (const [key, entry] of entries) {
      if (!prefix || key.startsWith(prefix)) entry.generation += 1
    }
    if (invalidateOptions.notify !== false) notifyMatching(prefix)
  }

  // 整段清除：数据不再显示，在途请求读回也不回填；订阅者只清空、不自动重读。
  function purge(prefix?: string) {
    for (const key of [...entries.keys()]) {
      if (!prefix || key.startsWith(prefix)) entries.delete(key)
    }
    store?.clear(prefix)
    notifyMatching(prefix)
  }

  // epoch 变化：全部数据作废（含在途请求），订阅者重读。
  function discardAll() {
    for (const entry of entries.values()) {
      entry.hasValue = false
      entry.value = undefined
      entry.version = null
      entry.generation += 1
      entry.appliedSeq = seq
      entry.restored = false
    }
    store?.clear()
    notifyMatching()
  }

  function applyVersion(next: DataVersion): VersionChange {
    trackingVersion = true
    const previous = currentVersion
    if (!previous) {
      currentVersion = next
      for (const [key, entry] of entries) {
        if (entry.restored && entry.version && entry.version.epoch !== next.epoch) {
          entry.hasValue = false
          entry.value = undefined
          entry.restored = false
          entry.generation += 1
          store?.remove(key)
          notify(key)
        }
      }
      return 'initial'
    }
    if (previous.epoch !== next.epoch) {
      currentVersion = next
      discardAll()
      return 'epoch'
    }
    // 同一数据库的版本只增不减；迟到的旧版本（推送与复核交错）忽略。
    if (next.version <= previous.version) return 'same'
    currentVersion = next
    invalidate()
    return 'changed'
  }

  // 启动时把本机留存的旧值放回来：只填还没有值、也没读回过的 key；一律算旧（必定换新一次）。
  function restore(records: StoredRead[]) {
    for (const record of records) {
      if (currentVersion && record.version && currentVersion.epoch !== record.version.epoch) {
        store?.remove(record.key)
        continue
      }
      const existing = entries.get(record.key)
      if (existing && (existing.hasValue || existing.appliedSeq > 0)) continue
      const entry: Entry = existing || {
        hasValue: false,
        value: undefined,
        fetchedAt: 0,
        version: null,
        generation: 0,
        valueGeneration: 0,
        appliedSeq: 0,
        inFlight: null,
        restored: false,
      }
      entry.hasValue = true
      entry.value = record.value
      entry.fetchedAt = record.fetchedAt
      entry.version = record.version
      entry.valueGeneration = entry.generation - 1
      entry.restored = true
      if (!existing) entries.set(record.key, entry)
      notify(record.key)
    }
    trim()
  }

  // 页面正在显示、但还是本机旧值的条目里最早的读回时间；没有则 null（给“显示的是几点的内容”用）。
  function oldestRestoredInUse(): number | null {
    let oldest: number | null = null
    for (const key of listeners.keys()) {
      const entry = entries.get(key)
      if (entry?.restored && entry.hasValue && (oldest === null || entry.fetchedAt < oldest)) oldest = entry.fetchedAt
    }
    return oldest
  }

  function subscribeAny(listener: () => void) {
    anyListeners.add(listener)
    return () => { anyListeners.delete(listener) }
  }

  return {
    read,
    peek,
    isFresh,
    subscribe,
    invalidate,
    purge,
    notify: notifyMatching,
    applyVersion,
    stopVersionTracking: () => { trackingVersion = false },
    version: () => currentVersion,
    useStore: (next: ReadCacheStore | null) => { store = next },
    restore,
    oldestRestoredInUse,
    subscribeAny,
  }
}

export type ReadResourceCache = ReturnType<typeof createReadResourceCache>

// 每个前端应用一份：页面资源 useReadResource 与 api/index.ts 的版本复核、退出清除共用它。
export const sharedReadCache = createReadResourceCache()

export type ResourceState<T> = {
  data: T | undefined
  initialLoading: boolean
  refreshing: boolean
  stale: boolean
  error: unknown
  updatedAt: number | null
}

// 一个页面资源的读取控制（useReadResource 的纯逻辑部分）：
// - 有缓存同步显示，无缓存才 initialLoading；被标旧保留旧数据、后台换新（refreshing）。
// - 换 key 不显示上一 key 的数据，上一 key 的在途结果也不影响新 key 的状态。
// - 读取中又被标旧或手动刷新：读完后只补一次，不叠加并发请求。
// - 后台读取失败保留旧值并置 error/stale，不自动重试；等下次标旧、换 key 或手动刷新（重读开始时撤下失败提示）。
// - 声明了 keepLastGoodMs 的资源：读取失败或复核未完成时，超过保留期的旧值不显示；静置失败到点也撤下。
export function createResourceObserver<T>(
  cache: ReadResourceCache,
  onChange: (state: ResourceState<T>) => void,
  readOptions: Omit<ReadOptions, 'force'> = { versioned: true },
) {
  let key: string | null = null
  let fetcher: (() => Promise<T>) | null = null
  let unsubscribe = () => {}
  let inFlight: Promise<void> | null = null
  let rerun = false
  let rerunForce = false
  let seenGeneration = -1
  let error: unknown = null
  let disposed = false
  let expiryTimer: ReturnType<typeof setTimeout> | null = null
  let state: ResourceState<T> = emptyState()

  function emptyState(): ResourceState<T> {
    return { data: undefined, initialLoading: false, refreshing: false, stale: false, error: null, updatedAt: null }
  }

  function clearExpiryTimer() {
    if (expiryTimer) clearTimeout(expiryTimer)
    expiryTimer = null
  }

  function publish() {
    if (disposed) return
    clearExpiryTimer()
    const entry = key ? cache.peek<T>(key) : undefined
    const fetching = Boolean(inFlight)
    let hasValue = Boolean(entry?.hasValue)
    const keep = readOptions.keepLastGoodMs
    if (hasValue && keep !== undefined && (error || fetching)) {
      const remaining = entry!.fetchedAt + keep - Date.now()
      // 与缓存失败撤值同一界限（超过 keep 才算过期）；到点重新发布，读回成功会换掉计时。
      if (remaining < 0) hasValue = false
      else expiryTimer = setTimeout(publish, remaining + 1)
    }
    state = {
      data: hasValue ? entry!.value : undefined,
      initialLoading: Boolean(key) && !hasValue && fetching,
      refreshing: hasValue && fetching,
      stale: hasValue && (Boolean(error) || !cache.isFresh(key!, readOptions)),
      error,
      updatedAt: hasValue ? entry!.fetchedAt : null,
    }
    onChange(state)
  }

  function start(force: boolean) {
    if (!key || !fetcher || disposed) return
    if (inFlight) {
      rerun = true
      rerunForce ||= force
      return
    }
    // 新一次读取开始时撤下上次的失败提示；失败会在读完后重新标出。
    error = null
    const current: Promise<void> = cache.read<T>(key, fetcher, { ...readOptions, force })
      .then(
        () => { if (inFlight === current) error = null },
        (reason) => { if (inFlight === current) error = reason },
      )
      .finally(() => {
        if (inFlight !== current) return
        inFlight = null
        const again = rerun
        const againForce = rerunForce
        rerun = false
        rerunForce = false
        if (again) start(againForce)
        else publish()
      })
    inFlight = current
    // 这次读取已覆盖当前代次（首次读取时条目刚建好）：读完的通知不再当作“被标旧”重读，失败也不自动重试。
    seenGeneration = cache.peek(key)?.generation ?? seenGeneration
    publish()
  }

  function onCacheChange(subscribedKey: string) {
    if (key !== subscribedKey || disposed) return
    const entry = cache.peek(subscribedKey)
    if (!entry) {
      // 认证范围被清除：不再显示，也不自动重读。
      inFlight = null
      rerun = false
      seenGeneration = -1
      publish()
      return
    }
    if (entry.generation !== seenGeneration) {
      seenGeneration = entry.generation
      if (!cache.isFresh(subscribedKey, readOptions)) start(false)
    }
    publish()
  }

  function setSource(nextKey: string | null, nextFetcher: () => Promise<T>) {
    fetcher = nextFetcher
    if (nextKey === key) return
    clearExpiryTimer()
    unsubscribe()
    unsubscribe = () => {}
    key = nextKey
    inFlight = null
    rerun = false
    rerunForce = false
    error = null
    if (!nextKey) {
      state = emptyState()
      onChange(state)
      return
    }
    unsubscribe = cache.subscribe(nextKey, () => onCacheChange(nextKey))
    seenGeneration = cache.peek(nextKey)?.generation ?? -1
    if (cache.isFresh(nextKey, readOptions)) publish()
    else start(false)
  }

  function refresh() {
    start(true)
  }

  function dispose() {
    clearExpiryTimer()
    unsubscribe()
    disposed = true
    inFlight = null
  }

  return { setSource, refresh, dispose, state: () => state }
}
