<script setup lang="ts">
// 电脑端“始终一个窗口”（所有者 12-10 拍板 #1）：右侧常驻、可收起的总管边栏。切页不卸载，对话不断线。
// 左边缘拖宽（340～520，双击回默认），宽度和开合记在本机（store 里管）。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { Mic, PanelRightClose, SendHorizontal, Square } from '@lucide/vue'
import { Tooltip } from 'frappe-ui'
import { VIEW_CATALOG } from '@bizhub-desktop-profile/generated/viewCatalog'
import { getSupervisorViews } from '@/api'
import { useHoldToTalk } from '@/composables/useHoldToTalk'
import { isOnlineTrial } from '@/productSurface'
import { setPwaUpdateHold } from '@/pwaUpdate'
import { authEpoch, getCurrentAccountName } from '@/stores/auth'
import UiButton from '@/components/ui/UiButton.vue'
import UiIconButton from '@/components/ui/UiIconButton.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import SupervisorFeed from './SupervisorFeed.vue'
import SupervisorModelPicker from './SupervisorModelPicker.vue'
import SupervisorRuns from './SupervisorRuns.vue'
import {
  SUPERVISOR_WIDTH_DEFAULT, SUPERVISOR_WIDTH_MAX, SUPERVISOR_WIDTH_MIN, useSupervisorScroll, useSupervisorStore,
} from '@/composables/useSupervisorStore'

const emit = defineEmits<{ (event: 'resizing', value: boolean): void }>()
const store = useSupervisorStore()
const { busy, tab, activeRunCount, chineseReasoning, displayMode, sidebarWidth, focusSignal, canAsk } = store

const draft = ref('')
const tabs = computed(() => [
  { key: 'chat', label: '对话' },
  { key: 'runs', label: '在办', count: activeRunCount.value || null },
])
const input = ref<HTMLTextAreaElement | null>(null)
const body = ref<HTMLElement | null>(null)
const confirmingReset = ref(false)
let resetTimer: number | undefined

function fitInput() {
  const box = input.value
  if (!box) return
  box.style.height = 'auto'
  box.style.height = `${Math.min(box.scrollHeight + 2, 160)}px`
}

async function submit() {
  const text = draft.value.trim()
  if (!text || busy.value) return
  draft.value = ''
  void nextTick(fitInput)
  await store.send(text)
}

function onKeydown(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Enter' && !event.shiftKey) {
    event.preventDefault()
    void submit()
  }
}

// 新会话：点一下变成“确认清空”，4 秒内再点才清，免得手滑。
function askReset() {
  if (!confirmingReset.value) {
    confirmingReset.value = true
    window.clearTimeout(resetTimer)
    resetTimer = window.setTimeout(() => { confirmingReset.value = false }, 4000)
    return
  }
  confirmingReset.value = false
  window.clearTimeout(resetTimer)
  void store.newConversation().catch(() => {})
}

// ---- 左边缘拖宽 ----
function startResize(event: PointerEvent) {
  if (event.button !== 0) return
  event.preventDefault()
  const startX = event.clientX
  const startWidth = sidebarWidth.value
  emit('resizing', true)
  const move = (moveEvent: PointerEvent) => {
    let next = startWidth - (moveEvent.clientX - startX)
    if (Math.abs(next - SUPERVISOR_WIDTH_DEFAULT) <= 10) next = SUPERVISOR_WIDTH_DEFAULT
    store.setSidebarWidth(next, false)
  }
  const stop = () => {
    emit('resizing', false)
    store.setSidebarWidth(sidebarWidth.value)
    window.removeEventListener('pointermove', move)
    window.removeEventListener('pointerup', stop)
    window.removeEventListener('pointercancel', stop)
  }
  window.addEventListener('pointermove', move)
  window.addEventListener('pointerup', stop)
  window.addEventListener('pointercancel', stop)
}

// ---- 语音输入（事项 #229）：复用总监浮层和手机“问”页同一套 useHoldToTalk + /api/supervisor/voice/asr，不另写录音。
// 开关和总监浮层同一个：服务端 /api/supervisor/views 的 director_voice_enabled；不能问总管的账号、在线试用都不出麦克风。
// 电脑上鼠标顺手：点一下开始说、再点一下结束；也可以按住说、松开结束；Esc 取消。识别出的字接在输入框原有文字后面，
// 不自动发送，核对改好再回车。
const route = useRoute()
const voiceEnabled = ref(false)
let voiceCheckedFor: string | null = null
async function refreshVoiceEnabled() {
  const account = getCurrentAccountName()
  if (!canAsk.value || isOnlineTrial()) {
    voiceEnabled.value = false
    voiceCheckedFor = null
    return
  }
  if (voiceCheckedFor === account) return
  voiceCheckedFor = account
  try {
    voiceEnabled.value = (await getSupervisorViews())?.director_voice_enabled === true
  } catch {
    voiceEnabled.value = false
    voiceCheckedFor = null
  }
}
const voiceAvailable = computed(() => voiceEnabled.value && canAsk.value && !isOnlineTrial())
const heard = ref('')
const voice = useHoldToTalk({
  available: () => voiceAvailable.value,
  // 当前页中文标题帮识别认专词（和总监浮层同一口径）。
  context: () => ({ pageTitle: VIEW_CATALOG.find((item) => item.route.name === route.name)?.title || document.title.trim() }),
  onPartial: (text) => { heard.value = text },
  onFinal: (text) => {
    const before = draft.value.trimEnd()
    draft.value = before ? `${before} ${text}` : text
    void nextTick(() => {
      fitInput()
      const box = input.value
      if (!box) return
      box.focus()
      box.setSelectionRange(box.value.length, box.value.length)
    })
  },
  onReset: () => { heard.value = '' },
})
const { state: voiceState, error: voiceError } = voice
const voiceActive = computed(() => voiceState.value === 'starting' || voiceState.value === 'recording')
const voiceLabel = computed(() => (voiceActive.value ? '结束说话' : '说话输入'))
watch(voiceActive, (recording) => setPwaUpdateHold('supervisor-dock-voice', recording), { immediate: true })
// 按下到松开超过这么久算“按住说”，松开就结束；更短算“点一下”，继续听，再点一下才结束。
const HOLD_TO_TALK_MS = 450
let pressedAt = 0
function onMicPointerDown(event: PointerEvent) {
  if (event.button !== 0) return
  event.preventDefault()
  if (voiceState.value === 'idle') {
    pressedAt = Date.now()
    voiceError.value = ''
    void voice.start()
  } else {
    pressedAt = 0
    voice.stop()
  }
}
function onMicPointerUp() {
  if (pressedAt && Date.now() - pressedAt >= HOLD_TO_TALK_MS && voiceState.value !== 'idle') voice.stop()
  pressedAt = 0
}
function onMicKey() {
  if (voiceState.value === 'idle') {
    voiceError.value = ''
    void voice.start()
  } else voice.stop()
}
function onWindowKeydown(event: KeyboardEvent) {
  if (event.key === 'Escape' && voiceState.value !== 'idle') {
    event.preventDefault()
    voice.cancel()
  }
}
watch([() => authEpoch.value, canAsk], () => { void refreshVoiceEnabled() })

const scrollToEnd = useSupervisorScroll(() => body.value)
watch(focusSignal, () => void nextTick(() => input.value?.focus()))

onMounted(() => {
  void refreshVoiceEnabled()
  window.addEventListener('keydown', onWindowKeydown)
  window.addEventListener('blur', voice.cancel)
  void store.loadSession()
  scrollToEnd()
  void nextTick(() => input.value?.focus())
})
onBeforeUnmount(() => {
  window.clearTimeout(resetTimer)
  window.removeEventListener('keydown', onWindowKeydown)
  window.removeEventListener('blur', voice.cancel)
  voice.cancel()
  setPwaUpdateHold('supervisor-dock-voice', false)
})
</script>

<template>
  <aside class="sv-dock" aria-label="总管">
    <div
      class="sv-dock__resizer"
      role="separator"
      aria-orientation="vertical"
      aria-label="拖动改总管宽度，双击恢复默认"
      :aria-valuenow="sidebarWidth"
      :aria-valuemin="SUPERVISOR_WIDTH_MIN"
      :aria-valuemax="SUPERVISOR_WIDTH_MAX"
      tabindex="0"
      @pointerdown="startResize"
      @dblclick="store.setSidebarWidth(SUPERVISOR_WIDTH_DEFAULT)"
      @keydown.left.prevent="store.setSidebarWidth(sidebarWidth + 8)"
      @keydown.right.prevent="store.setSidebarWidth(sidebarWidth - 8)"
    ></div>
    <header class="sv-dock__head">
      <strong class="sv-dock__title">总管</strong>
      <UiTabs class="sv-dock__tabs" :tabs="tabs" :model-value="tab" aria-label="对话或在办" @update:model-value="store.selectTab($event === 'runs' ? 'runs' : 'chat')" />
      <UiButton class="sv-dock__reset" variant="link" :disabled="!canAsk" @click="askReset">
        {{ confirmingReset ? '确认清空' : '新会话' }}
      </UiButton>
      <UiIconButton class="sv-dock__close" label="收起（⌘J）" side="bottom" @click="store.setSidebarOpen(false)">
        <PanelRightClose :size="16" :stroke-width="1.8" aria-hidden="true" />
      </UiIconButton>
    </header>
    <div ref="body" class="sv-dock__body" data-scroll-owner="supervisor">
      <SupervisorFeed v-if="tab === 'chat'" />
      <SupervisorRuns v-else />
    </div>
    <footer class="sv-dock__compose">
      <p v-if="!canAsk" class="sv-dock__note">当前账号不能问总管。</p>
      <div v-if="tab === 'chat' && chineseReasoning" class="sv-display">
        思考
        <UiTabs :tabs="store.displayOptions" :model-value="displayMode" aria-label="思考显示" @update:model-value="store.setDisplayMode" />
      </div>
      <div class="sv-dock__field">
        <textarea
          ref="input"
          v-model="draft"
          class="sv-dock__input"
          rows="1"
          placeholder="问总管…"
          aria-label="问总管"
          :disabled="!canAsk"
          @input="fitInput"
          @keydown="onKeydown"
        ></textarea>
        <!-- 输入框里右边一排：麦克风、换模型、发送，同一行同高（做法 A，不另占一行）。 -->
        <span class="sv-dock__actions">
          <Tooltip v-if="voiceAvailable" :text="voiceActive ? '再点一下结束，Esc 取消' : '点一下开始说，再点一下结束；也可按住说'" side="top" :hover-delay="300">
            <button type="button" class="sv-dock__tool" :class="{ 'is-recording': voiceActive }" :aria-label="voiceLabel" :aria-pressed="voiceActive"
              :disabled="voiceState === 'finishing'"
              @pointerdown="onMicPointerDown" @pointerup="onMicPointerUp" @pointercancel="onMicPointerUp"
              @keydown.enter.prevent="onMicKey" @keydown.space.prevent="onMicKey" @contextmenu.prevent>
              <Mic :size="16" aria-hidden="true" />
            </button>
          </Tooltip>
          <SupervisorModelPicker v-if="tab === 'chat'" variant="desktop" />
          <button v-if="busy" type="button" class="sv-dock__send" aria-label="停下" @click="store.cancel()">
            <Square :size="14" aria-hidden="true" />
          </button>
          <button v-else type="button" class="sv-dock__send" aria-label="发送" :disabled="!draft.trim() || !canAsk" @click="submit">
            <SendHorizontal :size="15" aria-hidden="true" />
          </button>
        </span>
      </div>
      <p v-if="voiceState === 'recording' || voiceState === 'starting'" class="sv-dock__voice" aria-live="polite">
        <i class="sv-dock__voice-dot" aria-hidden="true"></i>{{ heard || (voiceState === 'starting' ? '正在开麦…' : '正在听…') }}
      </p>
      <p v-else-if="voiceState === 'finishing'" class="sv-dock__voice" aria-live="polite">识别中…</p>
      <p v-else-if="voiceError" class="sv-dock__voice is-error" role="alert">{{ voiceError }}</p>
    </footer>
  </aside>
</template>

<style scoped>
.sv-display { display: flex; align-items: center; gap: var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-dock {
  position: relative; display: grid; grid-template-rows: var(--shell-topbar-h, 44px) minmax(0, 1fr) auto;
  min-width: 0; height: 100dvh; overflow: hidden; border-left: 1px solid var(--ds-line); background: var(--ds-card);
}
.sv-dock__resizer { position: absolute; top: 0; bottom: 0; left: -3px; z-index: 3; width: 6px; cursor: col-resize; touch-action: none; }
.sv-dock__resizer::after {
  position: absolute; top: 0; bottom: 0; left: 2px; width: 2px; background: transparent;
  transition: background var(--ds-motion-fast) var(--ds-ease-out); content: '';
}
.sv-dock__resizer:hover::after, .sv-dock__resizer:focus-visible::after { background: var(--ds-line-strong); }
.sv-dock__resizer:focus-visible { outline: none; }
/* 总管展开时它贴着窗口右边：右边给 Windows 融合顶栏的“- □ ×”让位（--shell-chrome-right 由 App.vue 写，其余情况 0；
   整栏宽度同时多出这一截，见 App.vue 的 --supervisor-dock-width），收起按钮离系统按钮留 12 像素。 */
.sv-dock__head {
  display: flex; align-items: center; gap: var(--ds-space-2); min-width: 0;
  padding: 0 calc(var(--ds-space-3) + var(--shell-chrome-right, 0px)) 0 var(--ds-space-4);
  border-bottom: 1px solid var(--ds-line); -webkit-app-region: drag;
}
/* 总管顶栏同主顶栏：空白处和标题都能拖窗口，只有页签、按钮这些能点的不拖。 */
.sv-dock__head :deep(:is(a, button, input, select, textarea, [role='button'], [role='tab'], [tabindex]:not([tabindex='-1']))) { -webkit-app-region: no-drag; }
.sv-dock__title { flex: none; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.sv-dock__tabs { flex: none; align-self: center; margin-left: var(--ds-space-2); }
.sv-dock__reset { flex: none; margin-left: auto; font-size: var(--ds-fs-caption); }
.sv-dock__close { flex: none; }
.sv-dock__body { min-width: 0; min-height: 0; padding: var(--ds-space-4); overflow-x: hidden; overflow-y: auto; overscroll-behavior-y: contain; }
.sv-dock__compose { position: relative; display: grid; gap: var(--ds-space-2); padding: var(--ds-space-2) var(--ds-space-3) var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.sv-dock__note { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-dock__field {
  display: grid; grid-template-columns: minmax(0, 1fr) auto; align-items: end; gap: var(--ds-space-2); padding: 6px 6px 6px 12px;
  border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card);
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out);
}
.sv-dock__field:focus-within { border-color: var(--ds-accent); }
.sv-dock__input {
  min-height: 24px; max-height: 160px; padding: 2px 0; border: 0; outline: none; background: none; color: var(--ds-text);
  font: inherit; font-size: var(--ds-fs-body); line-height: 1.5; resize: none;
}
.sv-dock__input::placeholder { color: var(--ds-muted); }
.sv-dock__send {
  display: grid; place-items: center; width: 30px; height: 30px; border: 0; border-radius: var(--ds-radius-tag);
  background: var(--ds-accent); color: var(--ds-accent-contrast); cursor: pointer;
}
.sv-dock__send:disabled { opacity: .35; cursor: default; }
.sv-dock__actions { display: flex; flex: none; align-items: center; gap: 2px; }
.sv-dock__tool {
  display: grid; place-items: center; width: 30px; height: 30px; padding: 0; border: 0; border-radius: var(--ds-radius-tag);
  background: transparent; color: var(--ds-muted); cursor: pointer; touch-action: none;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), color var(--ds-motion-fast) var(--ds-ease-out);
}
.sv-dock__tool:hover { background: var(--ds-hover); color: var(--ds-text); }
.sv-dock__tool:focus-visible { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
.sv-dock__tool:disabled { opacity: .5; cursor: default; }
/* 录音中：红底白麦克风（正在收声，和总监浮层同一个样子）。 */
.sv-dock__tool.is-recording, .sv-dock__tool.is-recording:hover { background: var(--ds-danger); color: var(--ds-card); }
.sv-dock__voice { display: flex; align-items: center; gap: 6px; min-width: 0; margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
.sv-dock__voice.is-error { color: var(--ds-danger); }
.sv-dock__voice-dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--ds-danger); animation: sv-voice-pulse 1.2s var(--ds-ease-out) infinite; }
@keyframes sv-voice-pulse { 50% { opacity: .3; } }
@media (prefers-reduced-motion: reduce) { .sv-dock__voice-dot { animation: none; } }
</style>
