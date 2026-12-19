<script setup lang="ts">
// 手机按住说话按钮（所有者 11-30 批：照 AI Trader components/mobile/HoldToTalk.tsx 做，他在 iPhone 上用过）：
// 按住说话、边说边出字、松开发送；按住时手指上滑超过 60px，松开就取消不发；点一下（不到 0.3 秒）换成打字。
// 录音和识别在 composables/useHoldToTalk（和电脑总监入口共用），这里只管手势和提示。
import { ref, watch } from 'vue'
import { usePortalTarget } from 'frappe-ui'
import { Mic } from '@lucide/vue'
import { MIN_HOLD_MS, type HoldToTalkState } from '@/composables/useHoldToTalk'

const portal = usePortalTarget()
const SLIDE_CANCEL_PX = 60

const props = defineProps<{
  state: HoldToTalkState
  disabled?: boolean
  /** 识别中的半句（边说边出）。 */
  text?: string
  /** 抽屉／表单内紧凑横条样式（如待办回复值班台），共用屏幕中偏上大字识别浮层与上滑取消手势。 */
  compact?: boolean
  label?: string
}>()
const emit = defineEmits<{ press: []; release: []; cancel: [slid: boolean]; tap: [] }>()

let startY: number | null = null
let pressedAt: number | null = null
const armed = ref(false)

// 别的原因收尾了（出错、切走）：忘掉这次手势。
watch(() => props.state, (state) => {
  if (state !== 'recording' && state !== 'starting') {
    startY = pressedAt = null
    armed.value = false
  }
})

function begin() {
  pressedAt = Date.now()
  if (!props.disabled) emit('press')
}

function finish(cancel: boolean) {
  const tapped = !cancel && pressedAt !== null && Date.now() - pressedAt < MIN_HOLD_MS
  pressedAt = null
  startY = null
  armed.value = false
  if (tapped) {
    emit('cancel', false)
    emit('tap')
  } else if (cancel) emit('cancel', true)
  else emit('release')
}

function onPointerDown(event: PointerEvent) {
  if (props.disabled || !event.isPrimary || event.button > 0 || pressedAt !== null) return
  event.preventDefault()
  ;(event.currentTarget as HTMLElement | null)?.setPointerCapture?.(event.pointerId)
  startY = event.clientY
  armed.value = false
  begin()
}
function onPointerMove(event: PointerEvent) {
  if (!event.isPrimary) return
  if (startY !== null) armed.value = startY - event.clientY > SLIDE_CANCEL_PX
}
function onPointerUp(event: PointerEvent) {
  if (!event.isPrimary) return
  if (startY !== null) finish(armed.value)
}
function onPointerCancel(event: PointerEvent) {
  if (!event.isPrimary) return
  if (startY !== null) finish(true)
}
function onKey(event: KeyboardEvent, down: boolean) {
  if (event.key !== ' ' && event.key !== 'Enter') return
  event.preventDefault()
  if (down && !event.repeat) begin()
  else if (!down) finish(false)
}

</script>

<template>
  <div class="m-hold" :class="{ 'm-hold--compact': compact }">
    <!-- 识别浮层挂到页面最外层、固定在屏幕中间偏上：按住时大拇指不挡字。 -->
    <Teleport :to="portal || 'body'">
      <div v-if="state !== 'idle'" class="m-hold__live" :class="{ 'is-cancel': armed, 'has-text': Boolean(text) }" role="status" aria-live="polite" :data-state="state">
        <Mic :size="26" aria-hidden="true" />
        <span v-if="text" class="m-hold__text"><span>{{ text }}</span></span>
        <small class="m-hold__hint">{{
          state === 'recording' ? (armed ? '松开手指，取消输入' : (compact ? '正在听… 松开填入，上滑取消' : '正在听… 松开发送，上滑取消'))
          : state === 'starting' ? '正在开麦…' : '识别中…'
        }}</small>
      </div>
    </Teleport>
    <button
      v-if="compact"
      type="button"
      class="m-hold__bar"
      :data-state="armed ? 'armed' : state"
      :aria-label="label || '按住说话，松开填入回复框'"
      :aria-pressed="state === 'recording'"
      :disabled="disabled"
      :aria-disabled="disabled"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerCancel"
      @lostpointercapture="onPointerCancel"
      @keydown="onKey($event, true)"
      @keyup="onKey($event, false)"
      @touchstart.prevent
      @selectstart.prevent
      @contextmenu.prevent
    >
      <Mic class="m-hold__mic" :size="18" aria-hidden="true" />
      <span>{{
        state === 'recording' ? (armed ? '松开取消' : '正在听，松开填入')
        : state === 'starting' ? '正在开麦…'
        : state === 'finishing' ? '识别中…'
        : (label || '按住说话')
      }}</span>
    </button>
    <button
      v-else
      type="button"
      class="m-hold__key m-glass"
      :class="{ 'is-on': state === 'recording', 'is-cancel': armed }"
      aria-label="按住说话，松开发送；点一下打字"
      :aria-pressed="state === 'recording'"
      :disabled="disabled"
      :aria-disabled="disabled"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerCancel"
      @lostpointercapture="onPointerCancel"
      @keydown="onKey($event, true)"
      @keyup="onKey($event, false)"
      @touchstart.prevent
      @selectstart.prevent
      @contextmenu.prevent
    >
      <Mic :size="26" aria-hidden="true" />
      <span>{{ armed ? '松开取消' : state === 'recording' ? '松开发送' : '按住说话' }}</span>
    </button>
  </div>
</template>

<style scoped>
.m-hold { position: relative; display: flex; flex-direction: column; align-items: center; gap: 6px; }
/* 长按不能选字、弹菜单或滚页面。 */
.m-hold__key {
  display: inline-flex; align-items: center; justify-content: center; gap: 8px;
  width: 100%; min-height: 64px; padding: 8px; --m-face: var(--m-voice-glass);
  font-size: 1.0625rem; font-weight: 600; color: var(--ds-link);
  cursor: pointer; touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none;
}
.m-hold__key svg { color: var(--m-blue); flex: none; }
.m-hold__key.is-on svg { animation: m-hold-mic 1.3s ease-in-out infinite alternate; }
.m-hold__key[aria-disabled="true"] { opacity: .45; }
.m-hold--compact { width: 100%; align-items: stretch; }
/* 紧凑横条：只用线和浅底区分五种状态，不用黑底实心（抽屉底部主按钮才是黑底）。 */
.m-hold__bar {
  display: inline-flex; align-items: center; justify-content: center; gap: var(--ds-space-2);
  box-sizing: border-box; width: 100%; min-height: 44px; padding: 0 14px;
  border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius);
  background: var(--ds-card); color: var(--ds-secondary);
  font: inherit; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium);
  cursor: pointer; touch-action: none; user-select: none; -webkit-user-select: none; -webkit-touch-callout: none; -webkit-tap-highlight-color: transparent;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), background var(--ds-motion-fast) var(--ds-ease-out), color var(--ds-motion-fast) var(--ds-ease-out);
}
.m-hold__bar:active { background: var(--ds-card-soft); }
.m-hold__bar[data-state="starting"] { border-color: var(--ds-line-strong); background: var(--ds-card-soft); color: var(--ds-muted); }
.m-hold__bar[data-state="recording"] { border-color: var(--ds-accent); background: var(--ds-selected); color: var(--ds-text); }
.m-hold__bar[data-state="recording"] .m-hold__mic { animation: m-hold-mic 1s ease-in-out infinite alternate; }
.m-hold__bar[data-state="armed"] { border-color: var(--ds-danger); background: var(--ds-danger-bg); color: var(--ds-danger); }
.m-hold__bar[data-state="finishing"] { border-style: dashed; background: var(--ds-card-soft); color: var(--ds-muted); }
.m-hold__bar[aria-disabled="true"] { opacity: .45; }
@keyframes m-hold-mic { from { opacity: .45; transform: scale(.92); } to { opacity: 1; transform: scale(1.08); } }
.m-hold__live {
  position: fixed; left: 50%; top: 36%; z-index: 2000; transform: translate(-50%, -50%);
  box-sizing: border-box; width: min(calc(100vw - 2 * var(--ds-space-6)), 360px); max-height: 56vh; overflow: hidden;
  display: flex; flex-direction: column; align-items: center; gap: var(--ds-space-3); padding: var(--ds-space-6) var(--ds-space-6) var(--ds-space-4); pointer-events: none;
  border: 1px solid var(--ds-line); border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow-float);
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), background var(--ds-motion-fast) var(--ds-ease-out);
}
.m-hold__live.is-cancel { border-color: var(--ds-danger); background: var(--ds-danger-bg); background: color-mix(in oklch, var(--ds-danger-bg) 94%, var(--ds-card)); }
/* 识别字：大字、短句居中成块、长句按行左对齐折行；超出高度时只留最新的几行（从底部往上长）。 */
.m-hold__text {
  box-sizing: border-box; max-width: 100%; max-height: 38vh; overflow: hidden;
  display: flex; flex-direction: column; align-items: center; justify-content: flex-end;
}
.m-hold__text > span {
  color: var(--ds-text); font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); line-height: 1.45;
  text-align: left; white-space: pre-wrap; overflow-wrap: anywhere; text-wrap: pretty;
}
.m-hold__hint { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-hold__live.is-cancel .m-hold__hint { color: var(--ds-danger); font-weight: var(--ds-weight-medium); }
.m-hold__live.is-cancel .m-hold__text > span { color: var(--ds-danger); }
@media (prefers-reduced-motion: reduce) {
  .m-hold__bar[data-state="recording"] .m-hold__mic { animation: none; }
}
</style>
