// 只读资源缓存的本机留存（浏览器自带 IndexedDB）：关掉再打开时先显示上次内容，再向服务器换新。
// - 本机这份只读、不是正本；只存读到的结果，按 key（含登录身份与权限范围）存。
// - 换了前端版本（buildId 变）整库清空，避免旧形状的数据进新页面；超过保留期或超量的启动时删掉。
// - 存不进去（结构不能克隆、空间不足、浏览器不支持）一律静默跳过，页面照常联网读取。
import type { ReadCacheStore, StoredRead } from './readResourceCache'

const DB_NAME = 'bizhub-read-cache'
const ENTRIES = 'entries'
const META = 'meta'
export const READ_CACHE_DISK_MAX_AGE_MS = 7 * 24 * 60 * 60 * 1000
const READ_CACHE_DISK_MAX_ENTRIES = 300

type DiskRow = { key: string; fetchedAt: number; version: StoredRead['version']; kind: 'response' | 'raw'; body: unknown }

function done<T>(request: IDBRequest<T>): Promise<T> {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error)
  })
}

function openDb(): Promise<IDBDatabase> {
  const request = indexedDB.open(DB_NAME, 1)
  request.onupgradeneeded = () => {
    request.result.createObjectStore(ENTRIES, { keyPath: 'key' })
    request.result.createObjectStore(META)
  }
  return done(request)
}

// 接口响应（axios）带着请求配置和函数，不能原样存：只留数据、状态和响应头。
function toRow(record: StoredRead): DiskRow {
  const value = record.value as Record<string, unknown> | null
  const isResponse = Boolean(value && typeof value === 'object' && 'data' in value && 'status' in value && 'config' in value)
  return {
    key: record.key,
    fetchedAt: record.fetchedAt,
    version: record.version,
    kind: isResponse ? 'response' : 'raw',
    body: isResponse
      ? { data: value!.data, status: value!.status, statusText: value!.statusText, headers: { ...(value!.headers as object) } }
      : record.value,
  }
}

function fromRow(row: DiskRow): StoredRead {
  return {
    key: row.key,
    fetchedAt: row.fetchedAt,
    version: row.version,
    value: row.kind === 'response' ? { ...(row.body as object), config: {} } : row.body,
  }
}

// 打开本机留存：返回读回的旧值和写入口；浏览器不支持或打不开时返回 null。
export async function openReadCacheDiskStore(options: { buildId: string; maxAgeMs?: number }): Promise<{
  records: StoredRead[]
  store: ReadCacheStore
} | null> {
  if (typeof indexedDB === 'undefined') return null
  let db: IDBDatabase
  try {
    db = await openDb()
  } catch {
    return null
  }
  const write = (action: (entries: IDBObjectStore) => void) => {
    try {
      action(db.transaction(ENTRIES, 'readwrite').objectStore(ENTRIES))
    } catch {
      // 存不进去不影响页面。
    }
  }
  const store: ReadCacheStore = {
    put: (record) => write((entries) => { entries.put(toRow(record)) }),
    remove: (key) => write((entries) => { entries.delete(key) }),
    clear: (prefix) => write((entries) => {
      if (prefix) entries.delete(IDBKeyRange.bound(prefix, `${prefix}￿`))
      else entries.clear()
    }),
  }
  try {
    const transaction = db.transaction([ENTRIES, META], 'readwrite')
    const meta = transaction.objectStore(META)
    const entries = transaction.objectStore(ENTRIES)
    if ((await done(meta.get('build'))) !== options.buildId) {
      entries.clear()
      meta.put(options.buildId, 'build')
      return { records: [], store }
    }
    const rows = ((await done(entries.getAll())) as DiskRow[]).sort((left, right) => right.fetchedAt - left.fetchedAt)
    const oldest = Date.now() - (options.maxAgeMs ?? READ_CACHE_DISK_MAX_AGE_MS)
    const keep = rows.filter((row, index) => index < READ_CACHE_DISK_MAX_ENTRIES && row.fetchedAt >= oldest)
    for (const row of rows.slice(keep.length)) entries.delete(row.key)
    return { records: keep.map(fromRow), store }
  } catch {
    return { records: [], store }
  }
}
