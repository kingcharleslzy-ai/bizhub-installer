// 导航角标读取的排程（纯模块，不依赖 Vue / 接口，便于单测）。
// - 同一时间只有一个待执行计时器、一次读取在途。
// - 普通读取（路由切换）之间按最后一次重新计时，让页面主数据先读完。
// - 强制读取（事项变化、回到窗口、首屏）一旦排上，后来的普通读取不得推迟或把它降级为普通读取；
//   读取在途时到达的强制读取，在这次读完后立即再读一次。
// - 回到窗口（可见 / 重新聚焦）立即读、不等浏览器空闲，两个事件挨着到达只读一次。
export type NavBadgeLoadRequest = {
  delayMs: number
  force?: boolean
  // 计时到点后直接读，不再等浏览器空闲。
  skipIdle?: boolean
}

type PendingLoad = {
  timer: ReturnType<typeof setTimeout>
  dueAt: number
  force: boolean
  skipIdle: boolean
}

export const NAV_BADGE_RETURN_DEDUPE_MS = 2000

export function createNavBadgeLoadScheduler(deps: {
  load: (force: boolean) => Promise<unknown> | unknown
  runWhenIdle: (callback: () => void) => void
}) {
  let pending: PendingLoad | null = null
  let running = false
  let rerunForced = false
  let lastReturnAt = Number.NEGATIVE_INFINITY

  function run(force: boolean) {
    if (running) {
      rerunForced ||= force
      return
    }
    running = true
    void Promise.resolve()
      .then(() => deps.load(force))
      .catch(() => {})
      .finally(() => {
        running = false
        if (rerunForced) {
          rerunForced = false
          schedule({ delayMs: 0, force: true, skipIdle: true })
        }
      })
  }

  function fire() {
    const current = pending
    pending = null
    if (!current) return
    if (current.skipIdle) run(current.force)
    else deps.runWhenIdle(() => run(current.force))
  }

  function schedule(request: NavBadgeLoadRequest) {
    const force = request.force === true
    if (running) {
      rerunForced ||= force
      return
    }
    const now = Date.now()
    let dueAt = now + Math.max(0, request.delayMs)
    let skipIdle = request.skipIdle === true
    if (pending) {
      if (pending.force && !force) return
      if (force) {
        dueAt = Math.min(dueAt, pending.dueAt)
        skipIdle ||= pending.skipIdle
      }
      clearTimeout(pending.timer)
    }
    pending = { timer: setTimeout(fire, Math.max(0, dueAt - now)), dueAt, force, skipIdle }
  }

  function refreshOnReturn() {
    const now = Date.now()
    if (now - lastReturnAt < NAV_BADGE_RETURN_DEDUPE_MS) return
    lastReturnAt = now
    schedule({ delayMs: 0, force: true, skipIdle: true })
  }

  function cancel() {
    if (pending) clearTimeout(pending.timer)
    pending = null
    rerunForced = false
  }

  return { schedule, refreshOnReturn, cancel }
}
