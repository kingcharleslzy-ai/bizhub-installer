<script setup lang="ts">
// 手机“问”：手机端唯一的总管主窗（事项 #97 第 2 步）。和电脑右侧边栏共用一份状态（composables/useSupervisorStore）：
// 同一条服务端对话、同一套思考和查账进度、同一张改账确认卡、同一个“对话 | 在办”。
// 按住说话照旧（11-30 定，12-08 所有者改定“直接秒发”）：底部悬浮按钮，按住屏幕中上实时放大跳字，松开拿到整句立即发出去；
// 识别有误按住时上滑取消；点一下换成打字。按住说话复用 composables/useHoldToTalk 和 MobileHoldToTalk。
// 声明的例外：对话本来就要实时，不走统一读缓存。
import { computed, nextTick, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { ChevronLeft, Keyboard, Mic, ArrowUp, Square } from '@lucide/vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileHoldToTalk from '@/components/mobile/MobileHoldToTalk.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useRouter } from 'vue-router'
import BosMark from '@/components/BosMark.vue'
import SupervisorFeed from '@/components/supervisor/SupervisorFeed.vue'
import SupervisorRuns from '@/components/supervisor/SupervisorRuns.vue'
import SupervisorModelPicker from '@/components/supervisor/SupervisorModelPicker.vue'
import { getSupervisorViews } from '@/api'
import { useSupervisorScroll, useSupervisorStore } from '@/composables/useSupervisorStore'
import { useHoldToTalk } from '@/composables/useHoldToTalk'
import { setPwaUpdateHold } from '@/pwaUpdate'
import { canAccessPath } from '@/stores/auth'

const store = useSupervisorStore()
const { messages, busy, tab, activeRunCount, canAsk, focusSignal } = store
const draft = ref('')
const heard = ref('')
const voiceEnabled = ref(false)
const content = ref<HTMLElement | null>(null)
const confirmingReset = ref(false)
let resetTimer: number | undefined

const router = useRouter()
function back() {
  const previous = window.history.state?.back
  const path = previous && router.resolve(previous).path
  if (path && path.startsWith('/mobile') && path !== '/mobile/ask' && canAccessPath(path)) router.back()
  else void router.replace(canAccessPath('/mobile') ? '/mobile' : '/access-denied')
}

const scrollHost = () => content.value?.closest<HTMLElement>('[data-slot="mobile-shell-scroll"]') || null
const scrollToEnd = useSupervisorScroll(scrollHost)

// 字体和语音按钮可能晚于消息到达。重排前已在底部才跟随，保留上翻时的阅读位置。
watch(content, (page, _, onCleanup) => {
  const host = scrollHost()
  if (!page || !host) return
  let height = page.offsetHeight
  const observer = new ResizeObserver(() => {
    if (height - host.scrollTop - host.clientHeight <= 1) scrollToEnd()
    height = page.offsetHeight
  })
  observer.observe(page)
  onCleanup(() => observer.disconnect())
})

const voice = useHoldToTalk({
  available: () => voiceEnabled.value && canAsk.value && !busy.value,
  context: () => ({ pageTitle: '总管' }),
  onPartial: (text) => { heard.value = text },
  onFinal: (text) => {
    heard.value = ''
    if (text.trim() && !busy.value && canAsk.value) void store.send(text.trim())
  },
})
const voiceReady = computed(() => voiceEnabled.value && canAsk.value)
// 一问没答完、正在录音时，线上换了版本也不重新载入（见 pwaLifecycle 的空闲换新版）。
watch([busy, () => voice.state.value], ([turnBusy, state]) => setPwaUpdateHold('mobile-ask', turnBusy || state !== 'idle'), { immediate: true })
const typing = ref(false)
const input = ref<HTMLTextAreaElement | null>(null)
const notice = ref('')
let noticeTimer: number | undefined
function showNotice(text: string) {
  notice.value = text
  window.clearTimeout(noticeTimer)
  noticeTimer = window.setTimeout(() => { notice.value = '' }, 3000)
}
function onHoldPress() {
  notice.value = ''
  heard.value = ''
  void voice.start()
}
function onHoldCancel(slid: boolean) {
  voice.cancel()
  heard.value = ''
  if (slid) showNotice('已取消，这句没有发送')
}
function toTyping() {
  voice.cancel()
  voice.error.value = ''
  typing.value = true
  void nextTick(() => input.value?.focus())
}

async function send() {
  const text = draft.value.trim()
  if (!text || !canAsk.value || busy.value) return
  draft.value = ''
  await store.send(text)
}

function onEnter(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  event.preventDefault()
  void send()
}

// 新会话：点一下变成“确认清空”，4 秒内再点才清。
function askReset() {
  if (!confirmingReset.value) {
    confirmingReset.value = true
    window.clearTimeout(resetTimer)
    resetTimer = window.setTimeout(() => { confirmingReset.value = false }, 4000)
    return
  }
  confirmingReset.value = false
  window.clearTimeout(resetTimer)
  voice.cancel()
  draft.value = ''
  void store.newConversation().catch(() => {})
}

watch(focusSignal, () => { if (typing.value) void nextTick(() => input.value?.focus()) })

onMounted(async () => {
  window.addEventListener('blur', voice.cancel)
  void store.loadSession()
  scrollToEnd()
  try {
    const payload = await getSupervisorViews()
    voiceEnabled.value = payload?.director_voice_enabled === true
  } catch {
    voiceEnabled.value = false
  }
})
onBeforeUnmount(() => {
  window.removeEventListener('blur', voice.cancel)
  window.clearTimeout(noticeTimer)
  window.clearTimeout(resetTimer)
  voice.cancel()
  setPwaUpdateHold('mobile-ask', false)
})
</script>

<template>
    <div ref="content" class="m-ask" :class="{ 'is-writing': typing || !voiceReady }">
    <MobilePage class="m-ask__page">
      <MobilePageHead title="问" back :runs="activeRunCount" :in-runs="tab === 'runs'" @back="back" @toggle-runs="store.selectTab(tab === 'runs' ? 'chat' : 'runs')" />
      <div class="m-ask__tools">
        <span class="m-ask__brand"><BosMark />总管</span>
        <UiButton variant="link" :disabled="!canAsk || store.unresolved.value" @click="askReset">{{ confirmingReset ? '确认清空' : '新会话' }}</UiButton>
      </div>
      <p v-if="!canAsk" class="m-ask__note">这个账号现在不能问总管。</p>
      <section class="m-ask__feed">
        <SupervisorFeed v-if="tab === 'chat'" />
        <SupervisorRuns v-else />
        <RouterLink v-if="tab === 'chat' && !messages.length && canAccessPath('/mobile/agents')" class="m-ask__agents" to="/mobile/agents">
          <span>智能助手</span>
        </RouterLink>
      </section>
    </MobilePage>
    </div>
    <Teleport defer to="#mobile-composer">
      <div class="m-ask__composer" :class="{ 'is-floating': voiceReady && !typing }">
        <p v-if="voice.error.value" class="m-ask__err">{{ voice.error.value }}</p>
        <p v-else-if="notice" class="m-ask__hold" role="status">{{ notice }}</p>
        <div v-if="voiceReady && !typing" class="m-ask__voice">
          <button type="button" class="m-ask__side m-glass" aria-label="返回" @click="back"><ChevronLeft :size="24" /></button>
          <MobileHoldToTalk :state="voice.state.value" :text="heard" :disabled="busy"
            @press="onHoldPress" @release="voice.stop" @cancel="onHoldCancel" @tap="toTyping" />
          <button v-if="busy" type="button" class="m-ask__side m-glass" aria-label="停下" @click="store.cancel()"><Square :size="18" /></button>
          <button v-else type="button" class="m-ask__side m-glass" aria-label="打字" @click="toTyping"><Keyboard :size="23" /></button>
        </div>
        <div v-else class="m-ask__row">
          <button type="button" class="m-ask__btn" aria-label="返回" @click="back"><ChevronLeft :size="24" /></button>
          <button v-if="voiceReady" type="button" class="m-ask__btn" aria-label="切换语音" @click="typing = false"><Mic :size="22" /></button>
          <textarea ref="input" v-model="draft" class="m-ask__input" rows="1" placeholder="问总管…" aria-label="输入问题"
            :disabled="!canAsk" enterkeyhint="send" @keydown.enter.exact="onEnter"></textarea>
          <!-- 换模型只在打字栏里（12-13 微调）：默认语音态一颗按钮都不加；没有可选单（非老板、管理员）就不画。 -->
          <SupervisorModelPicker v-if="store.modelSwitch.value" variant="mobile" />
          <button v-if="busy" type="button" class="m-ask__btn" aria-label="停下" @click="store.cancel()"><Square :size="18" /></button>
          <button v-else type="button" class="m-ask__btn send" aria-label="发送" :disabled="!canAsk || !draft.trim()" @click="send"><ArrowUp :size="22" /></button>
        </div>
      </div>
    </Teleport>
</template>

<style scoped>
/* 外层用 clip，不创建会截断 sticky 的新滚动容器。纵向滚动仍由手机外壳处理。 */
.m-ask { display: flex; flex-direction: column; min-height: 100%; max-width: 100%; overflow-x: clip; touch-action: pan-y; }
.m-ask__page, .m-ask__feed { min-width: 0; max-width: 100%; overflow-x: hidden; touch-action: pan-y; }
.m-ask > .m-ask__page { flex: 1 0 auto; min-height: 0; }
.m-ask__tools { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); min-width: 0; }
.m-ask.is-writing { --m-tail: 8px; }
.m-ask__brand { display: flex; align-items: center; gap: 7px; font-weight: 600; }
.m-ask__brand :deep(svg) { width: 23px; height: 25px; }
.m-ask__note { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-ask__agents { display: grid; gap: 2px; min-height: 56px; align-content: center; padding: 0 var(--ds-space-4); border: 1px solid var(--ds-line); border-radius: var(--ds-radius-card); background: var(--ds-card); color: var(--ds-text); text-decoration: none; -webkit-tap-highlight-color: transparent; }
.m-ask__agents:active { background: var(--ds-selected); }
.m-ask__agents span { font-weight: var(--ds-weight-medium); }
.m-ask__agents small { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-ask__feed { display: flex; flex-direction: column; gap: var(--ds-space-3); padding-bottom: var(--ds-space-4); }
.m-ask__feed :deep(.sv-md pre), .m-ask__feed :deep(.sv-md table) { min-width: 0; max-width: 100%; overflow-x: auto; overscroll-behavior-x: contain; touch-action: pan-x pan-y pinch-zoom; }
.m-ask__feed :deep(.sv-msg--user) { max-width: 78%; padding: 12px 16px; background: var(--m-bubble); color: white; border-radius: 20px 20px 6px 20px; }
.m-ask__feed :deep(.sv-msg--assistant) { align-self: flex-start; max-width: 100%; padding: 14px 16px; border-radius: var(--ds-radius-card); background: var(--ds-card); box-shadow: var(--m-card-shadow); }
.m-ask__composer { display: grid; gap: 6px; min-width: 0; padding: 8px max(16px,env(safe-area-inset-right)) var(--m-clear) max(16px,env(safe-area-inset-left)); }
.m-ask__composer.is-floating { position: absolute; inset: auto 0 0; z-index: 30; pointer-events: none; }
.m-ask__voice { display: grid; grid-template-columns: 50px minmax(0,1fr) 50px; align-items: center; gap: 12px; }
.m-ask__voice > * { pointer-events: auto; }
.m-ask__row { display: flex; align-items: center; padding: 6px; border-radius: 28px; background: var(--ds-card); }
.m-ask__row:focus-within { box-shadow: 0 0 0 1px var(--m-blue); }
.m-ask__input { flex: 1; field-sizing: content; min-width: 0; min-height: 44px; max-height: 120px; padding: 10px 4px; border: 0; background: none; color: var(--ds-text); font: inherit; font-size: max(16px,1rem); resize: none; outline: none; }
.m-ask__btn,.m-ask__side { display: grid; flex: none; place-items: center; width: 44px; height: 44px; border-radius: 50%; color: var(--ds-text); }
.m-ask__btn.send { color: var(--ds-accent-contrast); background: var(--ds-accent); }
.m-ask__btn:disabled { opacity: .4; }
.m-ask__side { width: 50px; height: 50px; }
.m-ask__hold, .m-ask__err { justify-self: center; margin: 0; padding: 4px 12px; border-radius: var(--ds-radius-card); background: var(--ds-card); text-align: center; font-size: var(--ds-fs-caption); color: var(--ds-muted); }
.m-ask__err { color: var(--ds-danger); }
</style>
