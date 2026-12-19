// 手机页读数：和电脑版同一批 ERPNext 读法（erpnext/ 下各文件），只是登上 ERPNext 以后再统一读一遍。
// 读法本身不在这里写：这里只管“什么时候读”和“读完的数怎么写给人看”。
import { computed, inject, onMounted, onBeforeUnmount, provide, ref, watch, type InjectionKey, type Ref } from 'vue'
import { activeReadbacks } from '@/directorSession'
import { useAttentionBoard } from '@/erpnext/attention'
import { useDocumentUpdates } from '@/erpnext/realtime'
import { useList } from 'frappe-ui'
import { useScopedRead } from '@/erpnext/documents'
import { canAccessPath } from '@/stores/auth'
import { ensureErpnextSession, erpnextBoot } from '@/erpnext/session'
import { PRIVACY_MASK_TEXT, privacyLocked } from '@/privacyMask'
import { snapshotClock } from '@bizhub-shared/snapshotFreshness'

interface Reloadable { reload?: () => unknown; loading?: boolean; error?: unknown }
type Resources = Record<string, (Reloadable | null | undefined)[]>
const notified = new WeakMap<object, ReadonlySet<string>>()
const lastRead = new WeakMap<object, number>()

function deniedRead(error: unknown) {
  const e = error as { type?: string; exc_type?: string; status?: number; response?: { status?: number } } | null
  return e?.type === 'PermissionError' || e?.exc_type === 'PermissionError' || e?.status === 403 || e?.response?.status === 403
}

export function useMobileReads(resources: () => Resources, allowed = () => true) {
  const enabled = ref(false)
  // 绿点旁只写上次读成功的时刻；这次没读到另记 readFailed，旁边说“没读到、点了再读”，不把发起时刻当新鲜度（审计 P2-4）。
  const readAt = ref('')
  const readFailed = ref(false)
  let active = true
  let timer: ReturnType<typeof setInterval>
  const types = [...new Set(Object.keys(resources()).flatMap(group => group.split('|')).filter(Boolean))]
  async function refresh(changes?: ReadonlySet<string>, initial = false, force = false) {
    if (!allowed()) return
    if (await ensureErpnextSession() !== 'ready' || !active || !allowed() || (!force && document.hidden)) return
    enabled.value = true
    const now = Date.now()
    const jobs: unknown[] = []
    for (const [group, rows] of Object.entries(resources())) {
      if (changes && !group.split('|').some(type => changes.has(type))) continue
      for (const row of rows) {
        if (!row || (initial && row.loading)) continue
        if (!force && (changes ? notified.get(row) === changes : now - (lastRead.get(row) || 0) < 2000)) continue
        if (changes) notified.set(row, changes)
        lastRead.set(row, now)
        jobs.push(row.reload?.())
      }
    }
    const settled = await Promise.allSettled(jobs)
    if (!active || !allowed()) return
    // 账本读口失败时多半不抛错、只把 error 记在资源上：两样都算没读到。
    // 本账号无权的那几块（403 / PermissionError）是权限不全、不是这次没读到，不算进去，免得权限不全的账号一直显示“没读到”。
    const rows = Object.values(resources()).flat()
    if (settled.some(job => job.status === 'rejected' && !deniedRead(job.reason)) || rows.some(row => row && row.error && !deniedRead(row.error))) {
      readFailed.value = true
      return
    }
    readFailed.value = false
    readAt.value = snapshotClock(new Date())  // 北京时间，不随手机时区走（全站口径，所有者 12-08）
  }
  const online = useDocumentUpdates(types, enabled, changes => { void refresh(changes) })
  const readAll = () => refresh(undefined, false, true)
  watch(allowed, ok => {
    if (ok) void refresh(undefined, true)
    else { enabled.value = false; readAt.value = ''; readFailed.value = false }
  })
  let lastFullRead = 0
  const wake = () => {
    if (!document.hidden) { lastFullRead = Date.now(); void refresh() }
  }
  onMounted(() => {
    activeReadbacks.add(readAll)
    lastFullRead = Date.now()
    void refresh(undefined, true)
    document.addEventListener('visibilitychange', wake)
    timer = setInterval(() => {
      if (Date.now() - lastFullRead >= (online.value ? 5 : 2) * 60000) wake()
    }, 60000)
  })
  onBeforeUnmount(() => { active = false; activeReadbacks.delete(readAll); clearInterval(timer); document.removeEventListener('visibilitychange', wake) })
  return { readAll, readAt, readFailed }
}
const boardKey: InjectionKey<ReturnType<typeof provideMobileBoard>> = Symbol('mobile-board')
export const useMobileBoard = () => inject(boardKey)!

export function provideMobileBoard(scope: Ref<string>) {
  const permission = computed(() => canAccessPath('/mobile/todo') && Boolean(erpnextBoot.value?.default_company))
  // ToDo 没有公司字段。只给获准且公司唯一的会话创建资源和订阅。
  const companies = useScopedRead(() => permission.value ? scope.value : '', () => permission.value
    ? useList<{ name: string }>({ doctype: 'Company', fields: ['name'], limit: 2, cacheKey: ['mobile-companies', scope.value] }) : null)
  const allowed = computed(() => permission.value && !companies.value?.error && companies.value?.data?.length === 1
    && companies.value.data[0]?.name === erpnextBoot.value?.default_company)
  const resource = useScopedRead(() => allowed.value ? scope.value : '', () => allowed.value ? useAttentionBoard() : null)
  const board = computed(() => allowed.value ? resource.value : null)
  const { readAt, readAll, readFailed } = useMobileReads(() => ({ 'ToDo|Comment': [board.value] }), () => Boolean(board.value))
  const ready = computed(() => Boolean(board.value?.complete.value && board.value.pending.value.length === board.value.askings.value.size))
  const asks = computed(() => ready.value ? board.value!.pending.value : [])
  const replies = ref(new Map<string, { todo: string; text: string; before: Set<string>; actor: string }>())
  watch(board, () => replies.value.clear(), { flush: 'sync' })
  const mobile = { replies, board, readAt, readFailed, readAll, ready, asks, companies }
  provide(boardKey, mobile)
  return mobile
}

export const activityDocuments = 'Sales Invoice|Delivery Note|VAT Invoice|Payment Entry|Purchase Invoice|Purchase Receipt|Purchase Order|Stock Reconciliation|Stock Entry|Subcontracting Order|Subcontracting Receipt|Processing Task|Production Run'

/** 金额写成“191.9 万”（一万以上）或“3,250 元”；单位单独给，页面放小字。 */
export function wan(value: unknown): { value: string; unit: string } {
  // 手机金额只走这一处：遮住金额时正文和读屏都只给星号；不满 1 元的非零小额保留到分，不取整成假 0。
  if (privacyLocked.value) return { value: PRIVACY_MASK_TEXT, unit: '' }
  const amount = Number(value || 0)
  if (amount && Math.abs(amount) < 1) return { value: amount.toLocaleString('zh-CN', { maximumFractionDigits: 2 }), unit: '元' }
  if (Math.abs(amount) >= 10000) return { value: (amount / 10000).toLocaleString('zh-CN', { minimumFractionDigits: 1, maximumFractionDigits: 1 }), unit: '万' }
  return { value: Math.round(amount).toLocaleString('zh-CN'), unit: '元' }
}
export const wanText = (value: unknown) => { const { value: text, unit } = wan(value); return unit ? `${text} ${unit}` : text }

/** 日期写“月-日”。 */
export const monthDay = (value?: string | null) => (value ? value.slice(5, 10) : '')
