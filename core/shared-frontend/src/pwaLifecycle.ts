export type PwaUpdatePhase = 'checking' | 'current' | 'preparing' | 'waiting' | 'deferred' | 'activating' | 'failed'

export type PwaUpdateState = {
  phase: PwaUpdatePhase
  message: string
  commit?: string | null
}

export type PwaInstallResult = 'accepted' | 'dismissed' | 'unavailable' | 'installed'

export type PwaLifecycleOptions = {
  baseUrl: string
  appLabel: string
  enableInstallPrompt?: boolean
  pollMs?: number
  silentUpdates?: boolean
  // 离线提示的说法；不给就是“业务数据不可用”。
  offlineText?: string
  // 本页代码是哪个提交构建的（构建时写入）。线上 version.json 换了提交，就知道本页过时了，
  // 不管浏览器有没有装上更新服务（Service Worker）都能在空闲时重新载入。
  buildCommit?: string | null
}

type InstallPromptEvent = Event & {
  prompt: () => Promise<void>
  userChoice: Promise<{ outcome: 'accepted' | 'dismissed' }>
}

type DeferredUpdate = {
  commit: string | null
  until: number
}

const CHECK_UPDATE_EVENT = 'bizhub:pwa-check-update'
const UPDATE_STATE_EVENT = 'bizhub:pwa-update-state'
const INSTALL_RESOLVED_EVENT = 'bizhub:pwa-install-resolved'
const DEFAULT_POLL_MS = 5 * 60_000
const DEFER_MS = 30 * 60_000
// 空闲时换新版（12-09 起）：原来静默更新只在页面转到后台时才切，电视大屏、一直开着的工作台从不转后台，
// 发布后一直跑旧页面（12-09 大屏旧页面把总监卡片回成“不支持”）。现在页面在前台时，
// 没人碰满 IDLE_APPLY_MS、没有正在进行的问答或录音（setPwaUpdateHold），才重新载入。
const IDLE_APPLY_MS = 3 * 60_000
// 开着弹窗、输入框里有焦点时可能填了一半：要没人碰满这么久才算放下了。
const OPEN_DIALOG_IDLE_MS = 30 * 60_000
// 发现过时后先等更新服务装好新版本（整页换缓存）；装不上（浏览器不支持或一直失败）过了这么久就直接重新载入。
const WORKER_GRACE_MS = 10 * 60_000
const IDLE_CHECK_MS = 30_000
const ACTIVITY_EVENTS = ['pointerdown', 'pointermove', 'keydown', 'wheel', 'touchstart'] as const
let sharedInstallPrompt: InstallPromptEvent | null = null
const updateHolds = new Set<string>()
const holdReleaseListeners = new Set<() => void>()

/** 正在进行、不能被重新载入打断的事（一问还没答完、正在录音）：held=true 挂上，false 放下。 */
export function setPwaUpdateHold(key: string, held: boolean) {
  if (held) {
    updateHolds.add(key)
    return
  }
  if (!updateHolds.delete(key) || updateHolds.size > 0) return
  for (const listener of holdReleaseListeners) listener()
}

function normalizedBaseUrl(value: string) {
  const trimmed = String(value || '/').trim() || '/'
  return trimmed.endsWith('/') ? trimmed : `${trimmed}/`
}

function shortCommit(commit: string | null) {
  return commit ? commit.slice(0, 7) : ''
}

function safeBroadcastChannel(name: string) {
  try {
    return 'BroadcastChannel' in window ? new BroadcastChannel(name) : null
  } catch {
    return null
  }
}

export function isPwaStandalone() {
  const navigatorWithStandalone = navigator as Navigator & { standalone?: boolean }
  return window.matchMedia('(display-mode: standalone)').matches || navigatorWithStandalone.standalone === true
}

export async function requestPwaInstall(): Promise<PwaInstallResult> {
  if (isPwaStandalone()) return 'installed'
  const prompt = sharedInstallPrompt
  if (!prompt) return 'unavailable'
  await prompt.prompt()
  const choice = await prompt.userChoice
  sharedInstallPrompt = null
  window.dispatchEvent(new CustomEvent(INSTALL_RESOLVED_EVENT))
  return choice.outcome
}

export function setupPwaLifecycle(options: PwaLifecycleOptions) {
  const baseUrl = normalizedBaseUrl(options.baseUrl)
  const pollMs = options.pollMs || DEFAULT_POLL_MS
  const silentUpdates = options.silentUpdates !== false
  const storageNamespace = baseUrl.replace(/[^a-z0-9]+/gi, '-') || 'root'
  const deferredStorageKey = `bizhub.pwa.update.deferred.${storageNamespace}`
  const activationStorageKey = `bizhub.pwa.update.activate.${storageNamespace}`
  const installDismissedStorageKey = `bizhub.pwa.install.dismissed.${storageNamespace}`
  const channelName = `bizhub-pwa-update-${storageNamespace}`
  const idleReloadStorageKey = `bizhub.pwa.update.idle-reload.${storageNamespace}`

  let updateNotice: HTMLDivElement | null = null
  let connectivityNotice: HTMLDivElement | null = null
  let updateDialog: HTMLDivElement | null = null
  let statusTimer: number | null = null
  let activationTimer: number | null = null
  let versionTimer: number | null = null
  let waitingWorker: ServiceWorker | null = null
  let silentUpdatePending = false
  let reloadForUpdate = false
  let controllerChangedForUpdate = false
  let latestVersionCommit: string | null = null
  let previousFocus: HTMLElement | null = null
  let lastAutomaticCheckAt = 0
  const buildCommit = String(options.buildCommit || '').trim() || null
  let lastActivityAt = Date.now()
  let staleSince: number | null = null
  let reloadWhenControlled = false
  let idleReloadPending = false
  let activateWithoutReload = false
  let idleTimer: number | null = null
  const broadcast = safeBroadcastChannel(channelName)

  function writeLocalState(key: string, value: string) {
    try {
      window.localStorage.setItem(key, value)
    } catch {
      // Storage can be disabled; the current window and BroadcastChannel still update safely.
    }
  }

  function removeLocalState(key: string) {
    try {
      window.localStorage.removeItem(key)
    } catch {
      // Storage is an optional cross-window fallback, never the update owner.
    }
  }

  function emitState(phase: PwaUpdatePhase, message: string) {
    const detail: PwaUpdateState = { phase, message, commit: latestVersionCommit }
    window.dispatchEvent(new CustomEvent<PwaUpdateState>(UPDATE_STATE_EVENT, { detail }))
  }

  function installLifecycleStyles() {
    if (document.getElementById('bizhub-pwa-lifecycle-style')) return
    const style = document.createElement('style')
    style.id = 'bizhub-pwa-lifecycle-style'
    style.textContent = `
      .bizhub-pwa-notice {
        position: fixed;
        right: 18px;
        bottom: 18px;
        z-index: 10020;
        display: inline-flex;
        align-items: center;
        gap: 10px;
        max-width: min(380px, calc(100vw - 32px));
        padding: 9px 10px 9px 12px;
        border: 1px solid #334155;
        border-radius: 8px;
        background: #111827;
        color: #fff;
        box-shadow: 0 12px 30px rgba(15, 23, 42, .2);
        font-size: 13px;
        font-weight: 700;
        line-height: 1.35;
      }
      .bizhub-pwa-notice button.bizhub-pwa-notice__close {
        min-width: 28px;
        padding: 0 6px;
        background: transparent;
        color: inherit;
      }
      /* 安装提示在窄屏放到顶部安全区下方：不压底部导航，也不压侧栏左下角的退出账号。 */
      @media (max-width: 768px) {
        .bizhub-pwa-notice--install {
          top: calc(12px + env(safe-area-inset-top));
          right: 16px;
          bottom: auto;
          left: 16px;
          max-width: none;
        }
      }
      .bizhub-pwa-notice--offline {
        right: 50%;
        bottom: 14px;
        transform: translateX(50%);
        border-color: #b45309;
        background: #78350f;
      }
      .bizhub-pwa-notice span { min-width: 0; overflow-wrap: anywhere; }
      .bizhub-pwa-notice button {
        flex: 0 0 auto;
        min-height: 28px;
        padding: 0 10px;
        border: 0;
        border-radius: 6px;
        background: #fff;
        color: #111827;
        font: inherit;
        cursor: pointer;
      }
      .bizhub-pwa-update-backdrop {
        position: fixed;
        inset: 0;
        z-index: 10030;
        display: grid;
        place-items: center;
        padding: 20px;
        background: rgba(15, 23, 42, .42);
      }
      .bizhub-pwa-update-dialog {
        width: min(430px, 100%);
        max-height: calc(100vh - 40px);
        overflow: auto;
        border: 1px solid rgba(148, 163, 184, .42);
        border-radius: 12px;
        background: #fff;
        color: #17202b;
        box-shadow: 0 24px 70px rgba(15, 23, 42, .26);
      }
      .bizhub-pwa-update-head {
        display: flex;
        align-items: center;
        justify-content: space-between;
        gap: 12px;
        padding: 15px 18px 12px;
        border-bottom: 1px solid #e5e7eb;
      }
      .bizhub-pwa-update-head span {
        color: #64748b;
        font-size: 12px;
        font-weight: 700;
      }
      .bizhub-pwa-update-head strong {
        color: #0f513f;
        font-size: 12px;
        font-variant-numeric: tabular-nums;
      }
      .bizhub-pwa-update-body { padding: 18px; }
      .bizhub-pwa-update-body h2 {
        margin: 0;
        color: #17202b;
        font-size: 20px;
        line-height: 1.3;
      }
      .bizhub-pwa-update-body p {
        margin: 9px 0 0;
        color: #52606d;
        font-size: 13px;
        line-height: 1.7;
      }
      .bizhub-pwa-update-actions {
        display: flex;
        justify-content: flex-end;
        gap: 9px;
        padding: 0 18px 18px;
      }
      .bizhub-pwa-update-actions button {
        min-height: 38px;
        padding: 0 16px;
        border-radius: 8px;
        border: 1px solid #cbd5e1;
        background: #fff;
        color: #334155;
        font-size: 13px;
        font-weight: 750;
        cursor: pointer;
      }
      .bizhub-pwa-update-actions button[data-primary='true'] {
        border-color: #176a51;
        background: #176a51;
        color: #fff;
      }
      .bizhub-pwa-update-actions button:disabled { cursor: wait; opacity: .62; }
      .bizhub-pwa-update-actions button:focus-visible {
        outline: 3px solid rgba(23, 106, 81, .22);
        outline-offset: 2px;
      }
      @media (max-width: 480px) {
        .bizhub-pwa-update-backdrop { align-items: end; padding: 10px; }
        .bizhub-pwa-update-dialog { max-height: calc(100vh - 20px); border-radius: 12px; }
        .bizhub-pwa-update-actions { display: grid; grid-template-columns: 1fr 1fr; }
        .bizhub-pwa-update-actions button { width: 100%; }
      }
      @media (prefers-reduced-motion: reduce) {
        .bizhub-pwa-update-backdrop, .bizhub-pwa-update-dialog { scroll-behavior: auto; }
      }
    `
    document.head.appendChild(style)
  }

  function removeStatusNotice() {
    if (statusTimer !== null) window.clearTimeout(statusTimer)
    statusTimer = null
    updateNotice?.remove()
    updateNotice = null
  }

  function showStatusNotice(
    message: string,
    actionLabel?: string,
    action?: () => void,
    autoCloseMs = 2400,
    dismiss?: { label: string; onDismiss: () => void; className?: string },
  ) {
    installLifecycleStyles()
    removeStatusNotice()
    const notice = document.createElement('div')
    notice.className = ['bizhub-pwa-notice', dismiss?.className].filter(Boolean).join(' ')
    notice.setAttribute('role', 'status')
    const label = document.createElement('span')
    label.textContent = message
    notice.appendChild(label)
    if (actionLabel && action) {
      const button = document.createElement('button')
      button.type = 'button'
      button.textContent = actionLabel
      button.addEventListener('click', action)
      notice.appendChild(button)
    }
    if (dismiss) {
      const close = document.createElement('button')
      close.type = 'button'
      close.className = 'bizhub-pwa-notice__close'
      close.textContent = '×'
      close.setAttribute('aria-label', dismiss.label)
      close.title = dismiss.label
      close.addEventListener('click', () => {
        dismiss.onDismiss()
        removeStatusNotice()
      })
      notice.appendChild(close)
    }
    document.body.appendChild(notice)
    updateNotice = notice
    if (!actionLabel && autoCloseMs > 0) statusTimer = window.setTimeout(removeStatusNotice, autoCloseMs)
  }

  function syncConnectivityNotice() {
    installLifecycleStyles()
    if (navigator.onLine) {
      connectivityNotice?.remove()
      connectivityNotice = null
      return
    }
    if (connectivityNotice) return
    const notice = document.createElement('div')
    notice.className = 'bizhub-pwa-notice bizhub-pwa-notice--offline'
    notice.setAttribute('role', 'alert')
    notice.textContent = options.offlineText || '当前离线，业务数据不可用'
    document.body.appendChild(notice)
    connectivityNotice = notice
  }

  function readDeferredUpdate(): DeferredUpdate | null {
    try {
      const parsed = JSON.parse(window.localStorage.getItem(deferredStorageKey) || 'null')
      if (!parsed || !Number.isFinite(Number(parsed.until))) return null
      return { commit: String(parsed.commit || '').trim() || null, until: Number(parsed.until) }
    } catch {
      return null
    }
  }

  function activationRequestedRecently() {
    try {
      const payload = JSON.parse(window.localStorage.getItem(activationStorageKey) || 'null')
      return Boolean(payload && Number.isFinite(Number(payload.at)) && Date.now() - Number(payload.at) < 30_000)
    } catch {
      return false
    }
  }

  function deferCurrentUpdate() {
    const deferred: DeferredUpdate = { commit: latestVersionCommit, until: Date.now() + DEFER_MS }
    writeLocalState(deferredStorageKey, JSON.stringify(deferred))
    closeUpdateDialog()
    const message = '已稍后更新；当前操作不会被打断'
    emitState('deferred', message)
    showStatusNotice(message)
  }

  function closeUpdateDialog() {
    updateDialog?.remove()
    updateDialog = null
    previousFocus?.focus({ preventScroll: true })
    previousFocus = null
  }

  function broadcastActivation() {
    const payload = { type: 'activate', at: Date.now() }
    try {
      broadcast?.postMessage(payload)
    } catch {
      // A page being discarded can close the channel; storage remains the fallback.
    }
    writeLocalState(activationStorageKey, JSON.stringify(payload))
  }

  function showActivatingState() {
    reloadForUpdate = true
    emitState('activating', '正在更新，客户端将自动刷新')
    if (!updateDialog) return
    const heading = updateDialog.querySelector('h2')
    const copy = updateDialog.querySelector('p')
    if (heading) heading.textContent = '正在更新'
    if (copy) copy.textContent = '新版本正在切换，客户端会自动刷新，请稍候。'
    updateDialog.querySelectorAll('button').forEach((button) => {
      const actionButton = button as HTMLButtonElement
      actionButton.disabled = true
    })
  }

  function activateWaitingWorker() {
    if (!waitingWorker) return
    if (updateHolds.size) {
      silentUpdatePending = true
      if (!document.hidden) showStatusNotice('请先处理当前确认或录音，再更新')
      return
    }
    silentUpdatePending = false
    staleSince = null
    removeLocalState(deferredStorageKey)
    showActivatingState()
    broadcastActivation()
    waitingWorker.postMessage({ type: 'SKIP_WAITING' })
    if (activationTimer !== null) window.clearTimeout(activationTimer)
    activationTimer = window.setTimeout(() => {
      activationTimer = null
      // 空闲换新版时更新服务切换卡住：真正刷新前再次检查空闲与 hold，避免等待期间开始录音或输入被强刷打断（#3985）。
      if (reloadWhenControlled) {
        if (document.visibilityState === 'hidden' || idleEnoughToReload()) {
          reloadIdleOnce()
        } else {
          reloadWhenControlled = false
          idleReloadPending = true
          emitState('waiting', '新版本将在空闲或进入后台后刷新')
        }
        return
      }
      if (activateWithoutReload) {
        // 本页已是新版、只是换缓存：没换成下回再说，不打扰。
        activateWithoutReload = false
        reloadForUpdate = false
        return
      }
      emitState('failed', '更新切换超时，请稍后重试')
      closeUpdateDialog()
      showStatusNotice('更新切换超时，请稍后重试')
    }, 12_000)
  }

  function reloadCurrentPageForUpdate() {
    if (updateHolds.size) { controllerChangedForUpdate = true; return }
    reloadForUpdate = false
    controllerChangedForUpdate = false
    reloadWhenControlled = false
    idleReloadPending = false
    window.location.reload()
  }

  function readSessionState(key: string) {
    try {
      return window.sessionStorage.getItem(key)
    } catch {
      return null
    }
  }

  function writeSessionState(key: string, value: string) {
    try {
      window.sessionStorage.setItem(key, value)
    } catch {
      // 存不了就少一道防反复刷的保险；version.json 和构建号本来同出一次构建。
    }
  }

  function markActivity() {
    lastActivityAt = Date.now()
  }

  function editingField() {
    const active = document.activeElement
    if (!(active instanceof HTMLElement)) return false
    return active.isContentEditable || ['INPUT', 'TEXTAREA', 'SELECT'].includes(active.tagName)
  }

  function idleEnoughToReload() {
    const idleFor = Date.now() - lastActivityAt
    if (idleFor < IDLE_APPLY_MS || updateHolds.size > 0) return false
    if (idleFor < OPEN_DIALOG_IDLE_MS && (document.querySelector('[aria-modal="true"]') || editingField())) return false
    return true
  }

  function buildIsCurrent() {
    return Boolean(buildCommit && latestVersionCommit && buildCommit === latestVersionCommit)
  }

  // 页面在前台、有新版本等着、又空闲：换上新版本。转到后台的那条路（visibilitychange）照旧。
  function applyUpdateWhenIdle() {
    if (updateHolds.size) return
    if (document.hidden) {
      if (controllerChangedForUpdate) reloadCurrentPageForUpdate()
      else if (idleReloadPending) reloadIdleOnce()
      else if (silentUpdates && silentUpdatePending) activateWaitingWorker()
      return
    }
    if (!silentUpdates) return
    const stale = staleSince !== null
    if (!stale && !silentUpdatePending && !controllerChangedForUpdate && !idleReloadPending) return
    if (!idleEnoughToReload()) return
    if (controllerChangedForUpdate) {
      reloadCurrentPageForUpdate()
    } else if (idleReloadPending) {
      reloadIdleOnce()
    } else if (silentUpdatePending && waitingWorker) {
      // 本页已是新版（上次没等更新服务就直接载入了），只换缓存不用再载入一次。
      if (buildIsCurrent()) activateWithoutReload = true
      else reloadWhenControlled = true
      activateWaitingWorker()
    } else if (stale && Date.now() - (staleSince ?? 0) >= WORKER_GRACE_MS) {
      // 更新服务没装上新版本：页面导航本来就先走网络，直接重新载入就拿到新页面。
      reloadIdleOnce()
    }
  }

  // 同一个线上版本只这样直接载入一次：载入后还对不上（构建号和 version.json 不一致）就不再反复刷。
  function reloadIdleOnce() {
    if (updateHolds.size) { idleReloadPending = true; return }
    staleSince = null
    reloadWhenControlled = false
    idleReloadPending = false
    const target = latestVersionCommit || ''
    if (readSessionState(idleReloadStorageKey) === target) return
    writeSessionState(idleReloadStorageKey, target)
    window.location.reload()
  }

  function showUpdateDialog() {
    installLifecycleStyles()
    if (updateDialog) return
    previousFocus = document.activeElement instanceof HTMLElement ? document.activeElement : null
    const backdrop = document.createElement('div')
    backdrop.className = 'bizhub-pwa-update-backdrop'
    const dialog = document.createElement('section')
    dialog.className = 'bizhub-pwa-update-dialog'
    dialog.setAttribute('role', 'dialog')
    dialog.setAttribute('aria-modal', 'true')
    dialog.setAttribute('aria-labelledby', 'bizhub-pwa-update-title')

    const head = document.createElement('div')
    head.className = 'bizhub-pwa-update-head'
    const label = document.createElement('span')
    label.textContent = options.appLabel
    const version = document.createElement('strong')
    version.textContent = shortCommit(latestVersionCommit) ? `版本 ${shortCommit(latestVersionCommit)}` : '版本更新'
    head.append(label, version)

    const body = document.createElement('div')
    body.className = 'bizhub-pwa-update-body'
    const title = document.createElement('h2')
    title.id = 'bizhub-pwa-update-title'
    title.textContent = '新版本已准备好'
    const copy = document.createElement('p')
    copy.textContent = '点击“立即更新”后客户端会自动刷新，无需关闭或重新启动。选择“稍后”不会打断当前操作。'
    body.append(title, copy)

    const actions = document.createElement('div')
    actions.className = 'bizhub-pwa-update-actions'
    const laterButton = document.createElement('button')
    laterButton.type = 'button'
    laterButton.textContent = '稍后'
    laterButton.addEventListener('click', deferCurrentUpdate)
    const updateButton = document.createElement('button')
    updateButton.type = 'button'
    updateButton.dataset.primary = 'true'
    updateButton.textContent = '立即更新'
    updateButton.addEventListener('click', activateWaitingWorker)
    actions.append(laterButton, updateButton)
    dialog.append(head, body, actions)
    backdrop.appendChild(dialog)
    document.body.appendChild(backdrop)
    updateDialog = backdrop
    window.setTimeout(() => updateButton.focus({ preventScroll: true }), 0)
  }

  function deferredForCurrentVersion() {
    const deferred = readDeferredUpdate()
    if (!deferred || deferred.until <= Date.now()) return false
    if (deferred.commit && latestVersionCommit && deferred.commit !== latestVersionCommit) return false
    return true
  }

  function showWaitingUpdate(registration: ServiceWorkerRegistration | null, options: { force?: boolean } = {}) {
    if (!registration?.waiting) return false
    waitingWorker = registration.waiting
    const message = '新版本已准备好'
    emitState('waiting', message)
    if (silentUpdates) {
      removeStatusNotice()
      removeLocalState(deferredStorageKey)
      silentUpdatePending = true
      if (document.visibilityState === 'hidden') activateWaitingWorker()
    } else if (options.force || !deferredForCurrentVersion()) {
      showUpdateDialog()
    }
    return true
  }

  async function serviceWorkerRegistration() {
    if (!('serviceWorker' in navigator)) return null
    const existing = await navigator.serviceWorker.getRegistration(baseUrl)
    if (existing) return existing
    try {
      return await Promise.race<ServiceWorkerRegistration | null>([
        navigator.serviceWorker.ready,
        new Promise((resolve) => window.setTimeout(() => resolve(null), 1500)),
      ])
    } catch {
      return null
    }
  }

  async function readVersionCommit() {
    try {
      const response = await fetch(`${baseUrl}version.json?ts=${Date.now()}`, {
        cache: 'no-store',
        credentials: 'same-origin',
        headers: { 'Cache-Control': 'no-cache' },
      })
      if (!response.ok) return null
      const payload = await response.json()
      return String(payload?.git?.commit || '').trim() || null
    } catch {
      return null
    }
  }

  async function checkVersionAndWorker(checkOptions: { manual?: boolean } = {}) {
    const manual = Boolean(checkOptions.manual)
    emitState('checking', '正在检查更新')
    if (manual && updateHolds.size) {
      showStatusNotice('请先处理当前确认或录音，再更新')
      return
    }
    if (manual) showStatusNotice('正在检查更新', undefined, undefined, 0)
    latestVersionCommit = await readVersionCommit()
    if (buildCommit && latestVersionCommit && latestVersionCommit !== buildCommit) staleSince ??= Date.now()
    else if (buildIsCurrent()) staleSince = null
    const registration = await serviceWorkerRegistration()
    if (!registration) {
      const message = '当前页面还没有安装更新服务'
      emitState('failed', message)
      if (manual) showStatusNotice(message)
      return
    }
    try {
      await registration.update()
      if (showWaitingUpdate(registration, { force: manual })) {
        removeStatusNotice()
        return
      }
      if (registration.installing) {
        const message = '新版本正在准备'
        emitState('preparing', message)
        if (manual) showStatusNotice(message)
        return
      }
      const version = shortCommit(latestVersionCommit)
      const message = version ? `当前已是最新版本 ${version}` : '当前已是最新版本'
      emitState('current', message)
      if (manual) showStatusNotice(message)
    } catch {
      const message = '检查更新失败，请稍后再试'
      emitState('failed', message)
      if (manual) showStatusNotice(message)
    }
  }

  function automaticCheck() {
    if (!navigator.onLine) return
    const now = Date.now()
    if (now - lastAutomaticCheckAt < 10_000) return
    lastAutomaticCheckAt = now
    void checkVersionAndWorker()
  }

  function handleInstallPrompt(event: Event) {
    if (!options.enableInstallPrompt) return
    event.preventDefault()
    sharedInstallPrompt = event as InstallPromptEvent
    // 关掉过就不再浮出提示；安装入口仍在手机工作台顶栏“安装”按钮里（读同一个安装事件）。
    if (installPromptDismissed()) return
    showStatusNotice(`可安装${options.appLabel}`, '安装', () => {
      void requestPwaInstall()
    }, 0, {
      label: '关闭安装提示，不再显示',
      className: 'bizhub-pwa-notice--install',
      onDismiss: () => writeLocalState(installDismissedStorageKey, String(Date.now())),
    })
  }

  function installPromptDismissed() {
    try {
      return Boolean(window.localStorage.getItem(installDismissedStorageKey))
    } catch {
      return false
    }
  }

  function handleActivationSignal() {
    if (updateHolds.size) { reloadForUpdate = true; return }
    showActivatingState()
  }

  installLifecycleStyles()
  window.addEventListener('online', syncConnectivityNotice)
  window.addEventListener('online', automaticCheck)
  window.addEventListener('offline', syncConnectivityNotice)
  window.addEventListener('focus', automaticCheck)
  window.addEventListener('beforeinstallprompt', handleInstallPrompt)
  window.addEventListener(INSTALL_RESOLVED_EVENT, removeStatusNotice)
  window.addEventListener(CHECK_UPDATE_EVENT, () => void checkVersionAndWorker({ manual: true }))
  window.addEventListener('storage', (event) => {
    if (event.key === activationStorageKey && event.newValue) handleActivationSignal()
  })
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { applyUpdateWhenIdle(); return }
    automaticCheck()
  })
  broadcast?.addEventListener('message', (event) => {
    if (event.data?.type === 'activate') handleActivationSignal()
  })
  window.addEventListener('appinstalled', () => {
    sharedInstallPrompt = null
    showStatusNotice(`${options.appLabel}已安装`)
  })
  syncConnectivityNotice()
  for (const name of ACTIVITY_EVENTS) window.addEventListener(name, markActivity, { passive: true, capture: true })
  holdReleaseListeners.add(applyUpdateWhenIdle)
  idleTimer = window.setInterval(applyUpdateWhenIdle, IDLE_CHECK_MS)

  if (!('serviceWorker' in navigator)) {
    emitState('failed', '当前浏览器不支持应用更新服务')
    // 没有更新服务也照样每隔一会儿看线上版本，过时了就在空闲时重新载入。
    automaticCheck()
    versionTimer = window.setInterval(automaticCheck, pollMs)
    return
  }

  navigator.serviceWorker.addEventListener('controllerchange', () => {
    if (!reloadForUpdate && !activationRequestedRecently()) return
    if (activationTimer !== null) window.clearTimeout(activationTimer)
    activationTimer = null
    if (activateWithoutReload) {
      activateWithoutReload = false
      reloadForUpdate = false
      emitState('current', '当前已是最新版本')
      return
    }
    controllerChangedForUpdate = true
    if (reloadWhenControlled) {
      reloadWhenControlled = false
      // 切换等待期间用户可能已开始录音、提问或输入：真正刷新前再次检查空闲与 hold（#3985）。
      if (document.visibilityState === 'hidden' || idleEnoughToReload()) {
        reloadCurrentPageForUpdate()
        return
      }
    }
    if (silentUpdates && document.visibilityState !== 'hidden') {
      emitState('waiting', '新版本将在应用进入后台后刷新')
      return
    }
    reloadCurrentPageForUpdate()
  })

  void navigator.serviceWorker.register(`${baseUrl}sw.js`, {
    scope: baseUrl,
    updateViaCache: 'none',
  }).then((registration) => {
    const watchInstallingWorker = () => {
      const worker = registration.installing
      if (!worker) return
      worker.addEventListener('statechange', () => {
        if (worker.state === 'installed' && navigator.serviceWorker.controller) {
          showWaitingUpdate(registration)
        } else if (worker.state === 'installed' && navigator.onLine) {
          showStatusNotice('离线壳已准备好')
        }
      })
    }
    registration.addEventListener('updatefound', watchInstallingWorker)
    watchInstallingWorker()
    showWaitingUpdate(registration)
  }).catch(() => {
    const message = '应用更新服务启动失败'
    emitState('failed', message)
    showStatusNotice(message)
  })

  automaticCheck()
  versionTimer = window.setInterval(automaticCheck, pollMs)
  window.addEventListener('pagehide', (event) => {
    if (event.persisted) return
    if (versionTimer !== null) window.clearInterval(versionTimer)
    if (activationTimer !== null) window.clearTimeout(activationTimer)
    if (idleTimer !== null) window.clearInterval(idleTimer)
    holdReleaseListeners.delete(applyUpdateWhenIdle)
    idleTimer = null
    versionTimer = null
    activationTimer = null
    broadcast?.close()
  })
}
