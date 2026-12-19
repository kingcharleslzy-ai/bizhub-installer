// BizHub Desktop 客户端的系统通知与程序图标数字（只在新版客户端里生效，老客户端和网页什么都不做）。
// 数据沿用值班台工作队列：“要你处理”＝processing_blocked（与“要你处理”标签同一口径），
// 紧急异常＝business_anomaly 里 notification_class 为 urgent_attention 的行（与网页推送同一分类）。
// 弹不弹、弹哪类沿用“通知设置”的开关和类别（pwaNotifications 的客户端模式）。
// 同一件事（正式身份 subject_keys / item_key）只弹一次；窗口在前台并且正停在那件事上时不弹。
// 前台靠应用壳那条推送连接的事项变化事件；窗口在后台时推送连接会断开，改为每分钟补读一次。
import type { Router } from 'vue-router'
import {
  desktopNotificationBridge,
  desktopNotificationPreferences,
  type PwaNotificationTopic,
} from '@bizhub-shared/pwaNotifications'
import { ATTENTION_CHANGED_EVENT, ATTENTION_LIST_CHANGED_EVENT, authScopeKey, getDashboardWorkQueue } from '../api'
import { isAuthenticated } from '../stores/auth'
import { isAttentionStreamHealthy } from './useNavBadges'

const SEEN_STORAGE_PREFIX = 'bizhub.desktop.attention.seen:'
const MAX_SEEN_KEYS = 1000
const MAX_NOTIFICATIONS_PER_READ = 3
const READ_LIMIT = 60
const FIRST_READ_DELAY_MS = 8000
const CHANGE_DEBOUNCE_MS = 1000
const BACKGROUND_POLL_MS = 60000

type QueueItem = {
  item_key?: string
  subject_keys?: string[]
  category?: string
  notification_class?: string
  rule_label_zh?: string
  family_label_zh?: string
}

type Candidate = { item: QueueItem; topic: PwaNotificationTopic }

function identityKeys(item: QueueItem): string[] {
  const keys = Array.isArray(item.subject_keys) ? item.subject_keys.map(String).filter(Boolean) : []
  if (keys.some(key => key.startsWith("erpnext-todo:"))) return keys
  if (item.item_key) keys.push(String(item.item_key))
  return keys
}

// 标题只写一句：哪一类、哪条规则；不带金额和明细。
function notificationTitle(candidate: Candidate) {
  const label = String(candidate.item.rule_label_zh || candidate.item.family_label_zh || '').trim()
  const prefix = candidate.topic === 'urgent_attention' ? '紧急异常' : '要你处理'
  return label ? `${prefix}：${label}` : `${prefix}：有一件新事项`
}

function viewOfCategory(category: string) {
  return category === 'processing_blocked' ? 'todo' : 'attention'
}

export function desktopAttentionRoute(item: QueueItem) {
  return { path: '/messages', query: { view: String(item.category || 'business_anomaly'), item_key: String(item.item_key || '') } }
}

export function useDesktopAttention(router: Router) {
  const bridge = desktopNotificationBridge()
  if (!bridge) return { start() {}, stop() {}, reset() {} }

  let seenScope = ''
  let seen: Map<string, true> | null = null
  let firstRead = false
  let running = false
  let rerun = false
  let lastBadge = -1
  let changeTimer: number | null = null
  let firstTimer: number | null = null
  let pollTimer: number | null = null

  function setBadge(count: number) {
    if (count === lastBadge) return
    lastBadge = count
    void bridge!.setBadgeCount(count).catch(() => { lastBadge = -1 })
  }

  function loadSeen() {
    const scope = authScopeKey()
    if (seen && seenScope === scope) return
    seenScope = scope
    seen = new Map()
    firstRead = true
    try {
      const stored = JSON.parse(localStorage.getItem(SEEN_STORAGE_PREFIX + scope) || 'null')
      if (Array.isArray(stored)) {
        for (const key of stored) seen.set(String(key), true)
        firstRead = false
      }
    } catch { /* 读不到就当第一次：只记下现有的，不弹。 */ }
  }

  function saveSeen() {
    if (!seen) return
    const keys = [...seen.keys()].slice(-MAX_SEEN_KEYS)
    try { localStorage.setItem(SEEN_STORAGE_PREFIX + seenScope, JSON.stringify(keys)) } catch { /* 存不下只影响重启后去重。 */ }
  }

  function remember(keys: string[]) {
    for (const key of keys) {
      seen!.delete(key)
      seen!.set(key, true)
    }
  }

  // 窗口在前台、并且正停在这件事（或它所在的那张清单）上：用户已经看着了，不弹。
  function userIsLookingAt(item: QueueItem) {
    if (document.visibilityState !== 'visible' || !document.hasFocus()) return false
    const current = router.currentRoute.value
    if (current.path !== '/messages') return false
    const openItem = String(current.query.item_key || '')
    if (openItem) return openItem === String(item.item_key || '')
    const view = String(current.query.view || '')
    return view === viewOfCategory(String(item.category || '')) || view === String(item.category || '')
  }

  async function read() {
    if (!isAuthenticated()) {
      setBadge(0)
      return
    }
    const [todo, anomalies] = await Promise.allSettled([
      getDashboardWorkQueue({ params: { category: 'processing_blocked', offset: 0, limit: READ_LIMIT } }),
      getDashboardWorkQueue({ params: { category: 'business_anomaly', offset: 0, limit: READ_LIMIT } }),
    ])
    if (!isAuthenticated()) return
    const candidates: Candidate[] = []
    if (todo.status === 'fulfilled') {
      const data: any = todo.value.data || {}
      for (const item of data.items || []) candidates.push({ item, topic: 'review_required' })
    }
    if (anomalies.status === 'fulfilled') {
      const data: any = anomalies.value.data || {}
      if (typeof data.counts?.urgent_anomaly === 'number') setBadge(data.counts.urgent_anomaly)
      for (const item of data.items || []) {
        if (item?.notification_class === 'urgent_attention') candidates.push({ item, topic: 'urgent_attention' })
      }
    }
    if (!candidates.length) return
    loadSeen()
    const preferences = desktopNotificationPreferences()
    let shown = 0
    for (const candidate of candidates) {
      const keys = identityKeys(candidate.item)
      if (!keys.length || keys.some((key) => seen!.has(key))) {
        remember(keys)
        continue
      }
      remember(keys)
      if (firstRead || !preferences.enabled || !preferences.topics.includes(candidate.topic)) continue
      if (shown >= MAX_NOTIFICATIONS_PER_READ || userIsLookingAt(candidate.item)) continue
      shown += 1
      const path = router.resolve(desktopAttentionRoute(candidate.item)).href
      void bridge!.showNotification({ title: notificationTitle(candidate), path }).catch(() => {})
    }
    firstRead = false
    saveSeen()
  }

  async function check() {
    if (running) {
      rerun = true
      return
    }
    running = true
    try {
      await read()
    } catch {
      // 读失败时角标保持上次的数，下一次变化或补读再来。
    } finally {
      running = false
      if (rerun) {
        rerun = false
        void check()
      }
    }
  }

  function scheduleCheck() {
    if (changeTimer !== null) window.clearTimeout(changeTimer)
    changeTimer = window.setTimeout(() => {
      changeTimer = null
      void check()
    }, CHANGE_DEBOUNCE_MS)
  }

  function pollInBackground() {
    if (document.hidden || !isAttentionStreamHealthy()) void check()
  }

  function start() {
    window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, scheduleCheck)
    window.addEventListener(ATTENTION_CHANGED_EVENT, scheduleCheck)
    firstTimer = window.setTimeout(() => {
      firstTimer = null
      void check()
    }, FIRST_READ_DELAY_MS)
    pollTimer = window.setInterval(pollInBackground, BACKGROUND_POLL_MS)
  }

  function stop() {
    window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, scheduleCheck)
    window.removeEventListener(ATTENTION_CHANGED_EVENT, scheduleCheck)
    if (changeTimer !== null) window.clearTimeout(changeTimer)
    if (firstTimer !== null) window.clearTimeout(firstTimer)
    if (pollTimer !== null) window.clearInterval(pollTimer)
    changeTimer = firstTimer = pollTimer = null
  }

  // 退出账号：图标数字清零，下一个账号重新读自己的。
  function reset() {
    seen = null
    seenScope = ''
    lastBadge = -1
    setBadge(0)
  }

  return { start, stop, reset }
}
