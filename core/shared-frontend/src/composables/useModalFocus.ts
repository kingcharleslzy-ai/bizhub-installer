import { nextTick, onBeforeUnmount, watch, type Ref } from 'vue'

// 模态弹层（详情抽屉 / 右侧详情面板）共用的焦点生命周期：
// - 打开时（含组件一出现就是打开的）把焦点移进弹层；
// - Tab / Shift+Tab 只在弹层里循环，焦点被移到背景时拉回弹层（背景不可聚焦；鼠标本来就被遮罩挡住）；
// - 叠了几层时只有最上面一层响应 Tab 和 Escape；页面上另有没走本生命周期的对话框（role=dialog / aria-modal）
//   开着时，本层完全让出 Tab、Escape 和焦点拉回，由那个对话框自己处理；
// - 关闭或卸载时把焦点还给仍在页面上的触发按钮，按钮已不在时落到页面主区域。
// 不给背景设 inert：页面里有不经 Teleport 的模态框会叠在面板上面，设了它们也会被冻住。

const FOCUSABLE = [
  'a[href]',
  'button:not([disabled])',
  'input:not([disabled]):not([type="hidden"])',
  'select:not([disabled])',
  'textarea:not([disabled])',
  'details > summary',
  'audio[controls]',
  'video[controls]',
  'iframe',
  '[tabindex]:not([tabindex="-1"])',
  '[contenteditable="true"]',
].join(',')

type OpenLayer = { token: object; root: () => HTMLElement | null }
const openStack: OpenLayer[] = []

// 页面上开着、但不归本生命周期管的对话框（叠在面板上的编辑框、结算抽屉等）。
function foreignDialogOpen() {
  const roots = openStack.map((layer) => layer.root()).filter((root): root is HTMLElement => Boolean(root))
  return [...document.querySelectorAll<HTMLElement>('[role="dialog"], [aria-modal="true"]')].some((dialog) =>
    !roots.some((root) => root.contains(dialog) || dialog.contains(root))
    && (typeof dialog.checkVisibility === 'function' ? dialog.checkVisibility() : dialog.getClientRects().length > 0))
}

// 键盘真能到达的元素：看得见，且不在收起的 <details> 里（收起时只有它自己的 summary 可达）。
function reachable(element: HTMLElement) {
  const closed = element.closest('details:not([open])')
  if (closed && !(element.tagName === 'SUMMARY' && element.parentElement === closed)) return false
  if (typeof element.checkVisibility === 'function') return element.checkVisibility({ checkVisibilityCSS: true })
  return element.getClientRects().length > 0
}

function focusTo(element: HTMLElement | null | undefined) {
  if (!element) return false
  element.focus({ preventScroll: true })
  return document.activeElement === element
}

function fallbackFocus() {
  const main = [...document.querySelectorAll<HTMLElement>('main')].find((element) => !element.closest('[role="dialog"]'))
  const target = main || document.body
  if (target !== document.body && !target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1')
  focusTo(target)
}

export function useModalFocus(options: {
  open: () => boolean
  container: Ref<HTMLElement | null>
  initialFocus?: Ref<HTMLElement | null>
  onEscape?: () => void
}) {
  const token = {}
  let active = false
  let trigger: HTMLElement | null = null

  function focusables() {
    const root = options.container.value
    if (!root) return []
    return [...root.querySelectorAll<HTMLElement>(FOCUSABLE)].filter(reachable)
  }

  function isTop() {
    return active && openStack[openStack.length - 1]?.token === token && !foreignDialogOpen()
  }

  function onFocusin(event: FocusEvent) {
    const root = options.container.value
    if (!isTop() || !root || !(event.target instanceof Node) || root.contains(event.target)) return
    if (!focusTo(focusables()[0])) focusTo(root)
  }

  function onKeydown(event: KeyboardEvent) {
    if (!isTop()) return
    if (event.key === 'Escape') {
      options.onEscape?.()
      return
    }
    if (event.key !== 'Tab') return
    const root = options.container.value
    if (!root) return
    const items = focusables()
    const first = items[0]
    const last = items[items.length - 1]
    const current = document.activeElement
    const inside = current instanceof Node && root.contains(current)
    if (!first || !last) {
      event.preventDefault()
      return
    }
    if (event.shiftKey && (!inside || current === first)) {
      event.preventDefault()
      focusTo(last)
    } else if (!event.shiftKey && (!inside || current === last)) {
      event.preventDefault()
      focusTo(first)
    }
  }

  async function activate() {
    if (active) return
    active = true
    openStack.push({ token, root: () => options.container.value })
    const current = document.activeElement
    trigger = current instanceof HTMLElement && current !== document.body ? current : null
    window.addEventListener('keydown', onKeydown)
    document.addEventListener('focusin', onFocusin)
    await nextTick()
    const root = options.container.value
    if (!active || !root) return
    if (!focusTo(options.initialFocus?.value) && !focusTo(focusables()[0])) {
      if (!root.hasAttribute('tabindex')) root.setAttribute('tabindex', '-1')
      focusTo(root)
    }
  }

  function deactivate() {
    if (!active) return
    active = false
    const index = openStack.findIndex((layer) => layer.token === token)
    if (index >= 0) openStack.splice(index, 1)
    window.removeEventListener('keydown', onKeydown)
    document.removeEventListener('focusin', onFocusin)
    const target = trigger
    trigger = null
    // 焦点已经被用户放到别处（不在弹层里、也没丢到 body）时不去抢。
    const root = options.container.value
    const current = document.activeElement
    const focusLost = !current || current === document.body || Boolean(root && root.contains(current))
    if (!focusLost) return
    if (!(target?.isConnected && focusTo(target))) fallbackFocus()
  }

  watch(() => options.open(), (open) => {
    if (open) void activate()
    else deactivate()
  }, { immediate: true })
  onBeforeUnmount(deactivate)
}
