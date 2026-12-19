// 按住说话（电脑总监入口和手机“问”页共用一份）：按下开麦、连服务器识别（火山引擎，经 /api/supervisor/voice/asr），
// 说的过程中给出半句，松开送尾音等整句；Esc、取消、切走都不提交。音频只在内存里，交给识别长连接。
// 苹果手机：按下那一刻同步建好声音上下文（voiceCapture 的 gestureAudioContext），所以 start() 必须在按下的处理里直接调。
// 照 AI Trader pushToTalk：按住不到 0.3 秒算太短不送；松开后再录 0.2 秒尾音再收尾，免得吃掉最后一个字。
import { getCurrentInstance, getCurrentScope, onBeforeUnmount, onScopeDispose, ref } from 'vue'
import { resolveApiBase } from '@/api/base'
import {
  VoiceCaptureError,
  gestureAudioContext,
  nativeVoiceBridge,
  onTvShellSpeech,
  releaseVoiceCapture,
  startCapture,
  triggerVoiceHaptic,
  tvShellBridge,
  tvShellRemoteMicReady,
  tvShellRemoteMicStatus,
  type CaptureHandle,
} from '@/voiceCapture'
import {
  CONNECT_TOO_SLOW_MESSAGE,
  MAX_PENDING_AUDIO_BYTES,
  asrWebSocketUrl,
  openAsrSession,
  type AsrContext,
  type AsrSession,
  type AsrSessionOptions,
} from '@/voiceAsr'

export type HoldToTalkState = 'idle' | 'starting' | 'recording' | 'finishing'

export const MIN_HOLD_MS = 300
export const TAIL_MS = 200
// 电视遥控器的声音要经蓝牙、语音桥、小应用（每 0.2 秒一块）才到网页，松手时还有一截在路上：多等一会儿，免得吃掉最后几个字。
export const REMOTE_TAIL_MS = 600
// 首次按住弹出系统麦克风权限框通常耗时数秒，用户点“允许”时手指早已松开；超过此阈值视为刚授完权，回 idle 提示重按，不发空白音频。
export const OPEN_MIC_PERMISSION_PROMPT_MS = 1500
export const PERMISSION_GRANTED_RETRY = '已开启麦克风权限，请重新按住说话'
export const TOO_SHORT = '说话太短，按住说完再松开'

type HoldTurnContext = {
  aborted: boolean
  micReady: boolean
  endRequested: boolean
  pending: ArrayBuffer[]
  pendingBytes: number
  opened: AsrSession | null
}

export function useHoldToTalk(options: {
  /** 现在能不能说话（开关、权限）；不能时 start() 什么也不做。 */
  available: () => boolean
  /** 说的过程中的半句。 */
  onPartial?: (text: string) => void
  /** 松开后的整句（已去掉首尾空白，非空）。 */
  onFinal: (text: string) => void
  /** 每次收尾（成功、取消、出错）都调，宿主用它清自己的按住标记。 */
  onReset?: () => void
  /** 可选动态语音上下文（当前页中文标题），用于提升同音专词识别。 */
  context?: () => AsrContext | undefined
  maxMs?: number
  minHoldMs?: number
  tailMs?: number
  openMic?: (
    onChunk: (pcm16: ArrayBuffer) => void,
    gestureContext?: AudioContext,
    onLevel?: (level: number) => void,
  ) => Promise<CaptureHandle>
  openSession?: (sessionOptions: AsrSessionOptions) => AsrSession | Promise<AsrSession>
}) {
  const state = ref<HoldToTalkState>('idle')
  const level = ref(0)
  const error = ref('')
  let session: AsrSession | null = null
  let activeTurn: HoldTurnContext | null = null
  let capture: CaptureHandle | null = null
  let timers: number[] = []
  let recordingSince = 0
  let seq = 0
  let shellSpeaking = false

  function clearTimers() {
    // setTimeout and setInterval share one id pool.
    timers.forEach((timer) => window.clearTimeout(timer))
    timers = []
  }

  function stopCapture() {
    clearTimers()
    capture?.stop()
    capture = null
    level.value = 0
  }

  function reset(abort: boolean) {
    seq += 1
    if (activeTurn) {
      if (abort) activeTurn.aborted = true
      activeTurn.pending.length = 0
      activeTurn.pendingBytes = 0
      activeTurn = null
    }
    options.onReset?.()
    if (shellSpeaking) {
      shellSpeaking = false
      onTvShellSpeech(undefined)
      if (abort) tvShellBridge()?.cancelSpeech()
    }
    if (abort) session?.abort()
    session = null
    stopCapture()
    state.value = 'idle'
  }

  function cancel() {
    if (state.value !== 'idle') {
      triggerVoiceHaptic('warning')
      reset(true)
    }
  }

  function cancelWhenHidden() {
    if (document.hidden) cancel()
  }

  if (getCurrentInstance()) {
    onBeforeUnmount(() => {
      cancel()
      void releaseVoiceCapture()
    })
  }
  if (typeof document !== 'undefined') document.addEventListener("visibilitychange", cancelWhenHidden)
  if (typeof window !== 'undefined') window.addEventListener("pagehide", cancel)
  if (getCurrentScope()) {
    onScopeDispose(() => {
      document.removeEventListener("visibilitychange", cancelWhenHidden)
      window.removeEventListener("pagehide", cancel)
      cancel()
      void releaseVoiceCapture()
    })
  }

  // 电视小应用：交给电视系统语音识别听，直接拿文字（不走网页录音和服务器识别）。
  function startShellSpeech(bridge: NonNullable<ReturnType<typeof tvShellBridge>>) {
    seq += 1
    const mine = seq
    error.value = ''
    shellSpeaking = true
    onTvShellSpeech((event) => {
      if (mine !== seq) return
      if (event.type === 'level') level.value = Number(event.text) || 0
      else if (event.type === 'partial') options.onPartial?.(event.text)
      else if (event.type === 'final') {
        reset(false)
        const spoken = event.text.trim()
        if (spoken) options.onFinal(spoken)
        else error.value = '没有听清，请再说一次'
      } else {
        reset(false)
        error.value = event.text
      }
    })
    const answer = bridge.startSpeech()
    if (answer !== 'ok') {
      reset(false)
      error.value = `电视语音识别用不了：${answer}`
      return
    }
    recordingSince = Date.now()
    state.value = 'recording'
    timers.push(window.setTimeout(stop, options.maxMs ?? 30_000))
  }

  async function start() {
    if (state.value !== 'idle' || !options.available()) return
    // 电视小应用里：遥控器语音桥就绪就照常录（声音来自桥）；桥在跑但遥控器正掉线重连时如实提示，
    // 不退到系统识别（装了桥的电视多半没有可用的系统识别，退过去只会报“用不了”，看着像桥坏了）；
    // 根本没连上桥才交给电视系统语音识别。
    const shell = tvShellBridge()
    if (shell && !tvShellRemoteMicReady()) {
      const bridgeStatus = tvShellRemoteMicStatus()
      if (bridgeStatus) {
        error.value = `遥控器语音还没好，过几秒再按（${bridgeStatus}）`
        return
      }
      startShellSpeech(shell)
      return
    }
    // 同源携带 ERPNext sid Cookie，并把防伪令牌经子协议交给语音长连接校验。
    const csrfToken = (typeof window !== 'undefined' ? window.csrf_token : undefined) || null
    if (!csrfToken) {
      error.value = '登录已失效，请重新登录'
      return
    }
    triggerVoiceHaptic('light')
    // 苹果手机网页录音只认按下这一刻建的声音上下文：在任何 await 之前同步建好（原生语音桥不走网页 AudioContext）。
    const context = options.openMic || nativeVoiceBridge() ? undefined : gestureAudioContext()
    seq += 1
    const mine = seq
    const turn: HoldTurnContext = {
      aborted: false,
      micReady: false,
      endRequested: false,
      pending: [],
      pendingBytes: 0,
      opened: null,
    }
    activeTurn = turn
    error.value = ''
    recordingSince = Date.now()
    state.value = 'starting'

    const pushOrSend = (chunk: ArrayBuffer) => {
      if (mine !== seq || turn.aborted) return
      if (turn.opened && turn.micReady) {
        turn.opened.sendChunk(chunk)
        return
      }
      if (turn.pendingBytes + chunk.byteLength > MAX_PENDING_AUDIO_BYTES) {
        turn.aborted = true
        reset(true)
        error.value = CONNECT_TOO_SLOW_MESSAGE
        return
      }
      turn.pending.push(chunk)
      turn.pendingBytes += chunk.byteLength
    }

    const flushPendingToSession = (opened: AsrSession) => {
      opened.notifyMicReady()
      turn.pendingBytes = 0
      for (const chunk of turn.pending.splice(0)) {
        opened.sendChunk(chunk)
        if (turn.aborted || mine !== seq) return
      }
    }

    const connectSession = async () => {
      let opened: AsrSession
      try {
        const openSessionFn = options.openSession ?? openAsrSession
        const pageOrigin = typeof window !== 'undefined' ? window.location.origin : 'https://localhost'
        const provided = options.context?.()
        const fallbackTitle = typeof document !== 'undefined' ? document.title.trim() : ''
        const pageTitle = provided?.pageTitle?.trim() || fallbackTitle
        const asrContext: AsrContext | undefined = pageTitle ? { pageTitle } : undefined
        opened = await openSessionFn({
          url: asrWebSocketUrl(resolveApiBase(), pageOrigin),
          csrfToken,
          ...(asrContext ? { context: asrContext } : {}),
          onPartial: (text) => {
            if (mine === seq && !turn.aborted && text) options.onPartial?.(text)
          },
          onFinal: ({ text }) => {
            if (mine !== seq || turn.aborted) return
            reset(false)
            const spoken = text.trim()
            if (spoken) options.onFinal(spoken)
            else error.value = '没有听清，请再说一次'
          },
          onError: (failure) => {
            if (mine !== seq || turn.aborted) return
            reset(false)
            error.value = failure.message
          },
        })
      } catch {
        if (mine !== seq || turn.aborted) return
        turn.aborted = true
        reset(true)
        error.value = "语音连接失败，请重试"
        return
      }
      if (turn.aborted || mine !== seq) {
        opened.abort()
        return
      }
      turn.opened = opened
      session = opened
      if (turn.micReady) {
        flushPendingToSession(opened)
        if (turn.aborted || mine !== seq) return
      }
      if (turn.endRequested) {
        opened.end()
      }
    }

    const openMic = async () => {
      const openMicStartedAt = Date.now()
      let handle: CaptureHandle
      try {
        const openMicFn = options.openMic ?? startCapture
        handle = await openMicFn(
          pushOrSend,
          context,
          (nextLevel) => { if (mine === seq && !turn.aborted) level.value = nextLevel },
        )
      } catch (failure) {
        if (mine !== seq || turn.aborted) return
        turn.aborted = true
        reset(true)
        error.value = failure instanceof VoiceCaptureError ? failure.message : '麦克风启动失败'
        return
      }
      if (mine !== seq || turn.aborted) {
        handle.stop()
        return
      }
      if (Date.now() - openMicStartedAt > OPEN_MIC_PERMISSION_PROMPT_MS && !(tvShellBridge() && tvShellRemoteMicReady())) {
        // 首次弹系统麦克风权限框时 iOS WKWebView 可能不派发 pointercancel；拿到权限后干净收尾回 idle，避免误发空白音频。
        handle.stop()
        turn.aborted = true
        reset(true)
        error.value = PERMISSION_GRANTED_RETRY
        return
      }
      turn.micReady = true
      if (turn.opened) {
        flushPendingToSession(turn.opened)
        if (turn.aborted || mine !== seq) return
      }
      capture = handle
      recordingSince = Date.now()
      state.value = 'recording'
      timers.push(window.setTimeout(stop, options.maxMs ?? 30_000))
    }

    // 开麦与 WebSocket 建连同时并发启动：开麦成功即刻发送 mic_ready 触发后端连接火山（防首次弹权限框期间火山空等断线）；
    // 握手期音频进 5 秒有界内存队列（超限明确报错绝不吞首字），若快速松手时连接尚未返回则记下 endRequested，连上刷完缓冲立即补发 end()。
    await Promise.all([connectSession(), openMic()])
  }

  // 松开：太短就提示不送；否则再录一小段尾音，送完结束、等整句。还在开麦时松开算取消。
  function stop() {
    if (state.value === 'starting') {
      cancel()
      return
    }
    if (state.value !== 'recording') return
    const minHold = options.minHoldMs ?? MIN_HOLD_MS
    if (Date.now() - recordingSince < minHold) {
      triggerVoiceHaptic('warning')
      reset(true)
      error.value = TOO_SHORT
      return
    }
    triggerVoiceHaptic('medium')
    const mine = seq
    const turn = activeTurn
    state.value = 'finishing'
    clearTimers()
    if (shellSpeaking) {
      // 系统识别收尾给整句，经 __bizhubSpeech 回来；太久没回就算没听清。
      tvShellBridge()?.stopSpeech()
      timers.push(window.setTimeout(() => {
        if (mine !== seq) return
        reset(true)
        error.value = '没有听清，请再说一次'
      }, 8000))
      return
    }
    const tailDelay = options.tailMs ?? (tvShellBridge() && tvShellRemoteMicReady() ? REMOTE_TAIL_MS : TAIL_MS)
    timers.push(window.setTimeout(() => {
      if (mine !== seq || turn?.aborted) return
      if (capture?.heardAudio === false) {
        // 遥控器一点声音都没送来（多半是电视待机后语音桥还没重连上）：空声音送去识别会被猜成热词，直接提示。
        reset(true)
        error.value = '没收到遥控器的声音，请稍等几秒再按住说'
        return
      }
      stopCapture()
      if (turn?.opened) {
        turn.opened.end()
      } else if (turn) {
        turn.endRequested = true
      } else {
        session?.end()
      }
    }, tailDelay))
  }

  return { state, level, error, start, stop, cancel }
}
