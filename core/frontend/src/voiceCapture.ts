import Recorder from "recorder-core"
import "recorder-core/src/engine/pcm"
import type { BizHubNativeBridge, BizHubNativeVoiceBridge } from "@/erpnext/session"

export type { BizHubNativeBridge, BizHubNativeVoiceBridge }

/*! recorder-core
MIT License

Copyright (c) 2019 xiangyuecn

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
*/
Recorder.TrafficImgUrl = ""

export const TARGET_SAMPLE_RATE = 16000
export const CHUNK_MS = 100
// 首按开麦后仅保留 15 秒连说短热窗口（服务于上滑取消立即重说与连续追问，避免二次冷开麦吞首字及 NotReadableError）；
// 满 15 秒未再按、关闭抽屉/组件卸载、切页或退后台立即彻底关闭硬件麦克风并切回只放会话。
export const WARM_HOLD_MS = 15_000

export type VoiceCaptureErrorCode =
  | 'permission_denied'
  | 'no_device'
  | 'insecure_context'
  | 'unsupported'
  | 'capture_failed'

const CAPTURE_MESSAGES: Record<VoiceCaptureErrorCode, string> = {
  permission_denied: '浏览器未授权麦克风',
  no_device: '没有找到可用的麦克风',
  insecure_context: '当前页面不是安全连接，浏览器不允许使用麦克风',
  unsupported: '当前浏览器不支持录音',
  capture_failed: '麦克风启动失败',
}

export class VoiceCaptureError extends Error {
  readonly code: VoiceCaptureErrorCode

  constructor(code: VoiceCaptureErrorCode, message = CAPTURE_MESSAGES[code]) {
    super(message)
    this.name = 'VoiceCaptureError'
    this.code = code
  }
}

export type CaptureHandle = {
  /** Power level of the latest capture callback, 0-1. */
  readonly level: number
  /** Sends the buffered tail, then stops the tracks and closes the context. */
  stop: () => void
  /** 电视遥控器收音：到目前为止有没有收到过声音（没收到就别送去识别，空声音会被识别成热词）。 */
  readonly heardAudio?: boolean
}

// 浏览器原始错误名留在括号里，方便排查（照 AI Trader microphoneError）。
export function captureErrorFrom(error: unknown): VoiceCaptureError {
  if (error instanceof VoiceCaptureError) return error
  const name = (error as { name?: string } | null)?.name || ''
  const tagged = (code: VoiceCaptureErrorCode) => new VoiceCaptureError(code, name ? `${CAPTURE_MESSAGES[code]}（${name}）` : CAPTURE_MESSAGES[code])
  if (name === 'NotAllowedError' || name === 'SecurityError' || name === 'PermissionDeniedError') {
    return tagged('permission_denied')
  }
  if (name === 'NotFoundError' || name === 'OverconstrainedError' || name === 'DevicesNotFoundError') {
    return tagged('no_device')
  }
  if (name === 'NotReadableError') return new VoiceCaptureError('capture_failed', `麦克风被其他程序占用（${name}）`)
  return tagged('capture_failed')
}

// 苹果手机（照 AI Trader micCapture 踩过的坑，所有者 11-30 批）：
// ① 声音上下文必须在按下那一刻同步建好、唤醒（任何 await 之前），否则第二次按住起就收不到声音；
// ② 锁屏、切走 App 之后旧的上下文会静默失效，下一次按下要重建；
// ③ 录音时把页面的声音会话切成“边录边放”，松开切回“只放”，否则之后的声音从听筒小声出来（Safari 16.4+，别处无此接口）。
let sharedContext: AudioContext | undefined
let pageWasHidden = false
// 热窗口内每按一次都会新建一个录音实例并 open() 复用同一条麦克风流。recorder-core 用同步锁记“最后一次 open 的实例”：
// 只有它的 close() 会真正停掉麦克风轨道，旧实例的 close() 只清自己的缓冲（库里打“close被忽略”）。
// 所以每个 open 过的实例都登记在这里，新实例开好后立刻关掉旧的，到点/关抽屉/退后台时全部关掉清空，
// 连说几句都不会留下没关的实例，麦克风轨道一定停下。
type WarmRecorder = { close: () => void; _stop?: () => void }
const warmRecorders = new Set<WarmRecorder>()
let warmHoldTimer: number | null = null
let activeCaptures = 0

function clearWarmHoldTimer() {
  if (warmHoldTimer !== null && typeof window !== 'undefined') {
    window.clearTimeout(warmHoldTimer)
    warmHoldTimer = null
  }
}

function closeRecorders(recorders: Iterable<WarmRecorder>) {
  for (const rec of recorders) {
    try { rec.close() } catch { /* ignore */ }
  }
}

function closeWarmWebRecorder() {
  clearWarmHoldTimer()
  const recorders = [...warmRecorders]
  warmRecorders.clear()
  closeRecorders(recorders)
  setAudioSession('playback')
}

async function releaseWarmHardware(): Promise<void> {
  closeWarmWebRecorder()
  const voice = nativeVoiceBridge()
  if (!voice?.release) return
  try { await voice.release() } catch { /* ignore release failure */ }
}

function scheduleWarmHoldRelease() {
  clearWarmHoldTimer()
  if (typeof window === 'undefined' || activeCaptures > 0) return
  if (warmRecorders.size === 0 && !nativeVoiceBridge()?.release) return
  warmHoldTimer = window.setTimeout(() => {
    warmHoldTimer = null
    if (activeCaptures === 0) void releaseWarmHardware()
  }, WARM_HOLD_MS)
}

if (typeof window !== "undefined") {
  window.addEventListener("pagehide", () => {
    pageWasHidden = true
    void releaseWarmHardware()
  })
}
if (typeof document !== 'undefined') {
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      pageWasHidden = true
      void releaseWarmHardware()
    }
  })
}

export function nativeVoiceBridge(): BizHubNativeVoiceBridge | undefined {
  if (typeof window === 'undefined') return undefined
  const voice = window.BizHubNativeBridge?.voice
  return voice && typeof voice.start === 'function' ? voice : undefined
}

export function triggerVoiceHaptic(style: 'light' | 'medium' | 'warning') {
  if (typeof window === 'undefined') return
  try { window.BizHubNativeBridge?.haptic?.(style) } catch { /* ignore */ }
}

export async function releaseVoiceCapture(): Promise<void> {
  if (activeCaptures === 0) await releaseWarmHardware()
}

export function computePcm16RmsLevel(pcm16: ArrayBuffer): number {
  const sampleCount = pcm16.byteLength >> 1
  if (sampleCount <= 0) return 0
  const samples = new Int16Array(pcm16, 0, sampleCount)
  let sum = 0
  for (let i = 0; i < sampleCount; i += 1) {
    const value = samples[i]!
    sum += value * value
  }
  return Math.min(1, Math.sqrt(sum / sampleCount) / 8000)
}

/** 在按下（点、按住、按空格）的处理里同步调用，再去 await 别的；没有网页声音时返回 undefined，录音时自己建并照常报错。
 *  建上下文之前先把声音会话切成“边录边放”（照 AI Trader：上下文建好之后再切，苹果会把它打断）。 */
export function gestureAudioContext(): AudioContext | undefined {
  setAudioSession('play-and-record')
  try {
    if (typeof AudioContext === 'undefined') return undefined
    if (pageWasHidden && sharedContext && sharedContext.state !== 'closed') void sharedContext.close().catch(() => undefined)
    if (pageWasHidden) sharedContext = undefined
    pageWasHidden = false
    if (!sharedContext || sharedContext.state === 'closed') sharedContext = new AudioContext()
    if (sharedContext.state !== 'running') void sharedContext.resume().catch(() => undefined)
  } catch {
    sharedContext = undefined
  }
  return sharedContext
}

export function setAudioSession(type: 'playback' | 'play-and-record') {
  const session = (navigator as Navigator & { audioSession?: { type: string } }).audioSession
  if (!session) return
  try { session.type = type } catch { /* 这里切不了 */ }
}

// 电视小应用（tv-shell）里：遥控器的语音通道安卓只给系统程序用，网页和小应用都录不到。
// 两条路：① 设备管理平台以系统身份跑着遥控器语音桥时，小应用把遥控器声音按 16k 单声道 16 位、200 毫秒一块（base64）
// 调 window.__bizhubRemoteMic 交过来，照常走服务器识别（startCapture 自动走它）；
// ② 没有桥就请电视自带的系统语音识别来听，文字经 window.__bizhubSpeech 交回（useHoldToTalk 接）。
export type TvShellSpeechEvent = { type: 'partial' | 'final' | 'error' | 'level'; text: string }
type TvShellBridge = {
  speechStatus: () => string; startSpeech: () => string; stopSpeech: () => void; cancelSpeech: () => void
  remoteMicStatus?: () => string; startRemoteMic?: () => string; stopRemoteMic?: () => void
}
type TvShellWindow = Window & {
  BizHubTvShell?: TvShellBridge
  __bizhubSpeech?: (event: TvShellSpeechEvent) => void
  __bizhubRemoteMic?: (base64: string) => void
}

// 小应用 BridgeLink 在没连上语音桥时固定回这句（tv-shell/app/.../BridgeLink.java）。
const NO_BRIDGE_STATUS = '没连上遥控器语音桥'

/** 小应用连着语音桥时桥报的状态（如“遥控器断开了，重连中…”）；没连上桥或不在小应用里为空。 */
export function tvShellRemoteMicStatus(): string {
  const status = tvShellBridge()?.remoteMicStatus?.() ?? ''
  return status === NO_BRIDGE_STATUS ? '' : status
}
/** 遥控器语音桥就绪（小应用连上桥、桥连上遥控器）。 */
export function tvShellRemoteMicReady(): boolean {
  const status = tvShellBridge()?.remoteMicStatus?.() ?? ''
  return status.startsWith('就绪')
}

function startRemoteCapture(
  bridge: TvShellBridge,
  onChunk: (pcm16: ArrayBuffer) => void,
  onLevel?: (level: number) => void,
): CaptureHandle {
  const host = window as TvShellWindow
  let level = 0
  let stopped = false
  let heard = false
  host.__bizhubRemoteMic = (base64: string) => {
    if (stopped) return
    heard = true
    const raw = atob(base64)
    const bytes = new Uint8Array(raw.length)
    for (let i = 0; i < raw.length; i += 1) bytes[i] = raw.charCodeAt(i)
    level = computePcm16RmsLevel(bytes.buffer)
    onLevel?.(level)
    onChunk(bytes.buffer)
  }
  const answer = bridge.startRemoteMic?.() ?? '小应用版本太旧'
  if (answer !== 'ok') {
    host.__bizhubRemoteMic = undefined
    throw new VoiceCaptureError('no_device', `遥控器语音没接上：${answer}`)
  }
  return {
    get level() { return level },
    get heardAudio() { return heard },
    stop() {
      if (stopped) return
      // 遥控器松手时小应用已把最后一小块交过来（在按住说话的 0.2 秒尾音之内）。
      stopped = true
      host.__bizhubRemoteMic = undefined
      bridge.stopRemoteMic?.()
    },
  }
}

export function tvShellBridge(): TvShellBridge | undefined {
  if (typeof window === 'undefined') return undefined
  const bridge = (window as TvShellWindow).BizHubTvShell
  return bridge && typeof bridge.startSpeech === 'function' ? bridge : undefined
}

/** 收小应用交回的识别结果；传 undefined 停收。 */
export function onTvShellSpeech(handler: ((event: TvShellSpeechEvent) => void) | undefined) {
  if (typeof window !== 'undefined') (window as TvShellWindow).__bizhubSpeech = handler
}

async function startNativeBridgeCapture(
  voice: BizHubNativeVoiceBridge,
  onChunk: (pcm16: ArrayBuffer) => void,
  onLevel?: (level: number) => void,
): Promise<CaptureHandle> {
  clearWarmHoldTimer()
  activeCaptures += 1
  let level = 0
  let stopped = false
  let nativePushedLevel = false
  try {
    await voice.start(
      (chunk: ArrayBuffer) => {
        if (stopped || !chunk?.byteLength) return
        if (!nativePushedLevel) {
          level = computePcm16RmsLevel(chunk)
          onLevel?.(level)
        }
        onChunk(chunk)
      },
      (rms0to100: number) => {
        if (stopped) return
        nativePushedLevel = true
        level = Math.max(0, Math.min(1, Number(rms0to100 || 0) / 100))
        onLevel?.(level)
      },
    )
  } catch (error) {
    activeCaptures = Math.max(0, activeCaptures - 1)
    throw captureErrorFrom(error)
  }
  return {
    get level() { return level },
    stop() {
      if (stopped) return
      stopped = true
      activeCaptures = Math.max(0, activeCaptures - 1)
      void voice.stop().catch(() => undefined)
      if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
        void releaseWarmHardware()
      } else {
        scheduleWarmHoldRelease()
      }
    },
  }
}

export async function startCapture(
  onChunk: (pcm16: ArrayBuffer) => void,
  gestureContext?: AudioContext,
  onLevel?: (level: number) => void,
): Promise<CaptureHandle> {
  const nativeVoice = nativeVoiceBridge()
  if (nativeVoice) return startNativeBridgeCapture(nativeVoice, onChunk, onLevel)
  const shell = tvShellBridge()
  if (shell && tvShellRemoteMicReady()) return startRemoteCapture(shell, onChunk, onLevel)
  const fail = (error: unknown) => {
    if (activeCaptures === 0) closeWarmWebRecorder()
    return captureErrorFrom(error)
  }
  if (typeof window === 'undefined' || !window.isSecureContext) throw fail(new VoiceCaptureError('insecure_context'))
  if (!navigator.mediaDevices?.getUserMedia) throw fail(new VoiceCaptureError('insecure_context'))
  if (typeof AudioContext === 'undefined') throw fail(new VoiceCaptureError('unsupported'))

  clearWarmHoldTimer()
  const frameSize = TARGET_SAMPLE_RATE * CHUNK_MS / 1000
  let level = 0
  let stopped = false
  let sampled: { data: Int16Array; frameNext: Int16Array | null } | undefined
  const rec = Recorder({
    type: "pcm", bitRate: 16, sampleRate: TARGET_SAMPLE_RATE,
    runningContext: gestureContext,
    audioTrackSet: { channelCount: 1, echoCancellation: true, noiseSuppression: true },
    onProcess(buffers: Int16Array[], power: number, _duration: number, rate: number) {
      if (stopped) return
      level = power / 100
      onLevel?.(level)
      const result = Recorder.SampleData(buffers, rate, TARGET_SAMPLE_RATE, sampled, { frameSize })
      sampled = result
      for (let offset = 0; offset < result.data.length; offset += frameSize) {
        onChunk(result.data.slice(offset, offset + frameSize).buffer)
      }
    },
  })
  const warm = rec as unknown as WarmRecorder
  activeCaptures += 1
  try {
    await new Promise<void>((resolve, reject) => rec.open(resolve, (message: string, denied: boolean) => {
      reject(denied ? new VoiceCaptureError("permission_denied") : new VoiceCaptureError("capture_failed", message))
    }))
    // 新实例已接管麦克风流，这时关掉热窗口里上一次（及更早）的实例，不会断流。
    const previous = [...warmRecorders]
    warmRecorders.clear()
    warmRecorders.add(warm)
    closeRecorders(previous)
    rec.start()
  } catch (error) {
    activeCaptures = Math.max(0, activeCaptures - 1)
    warmRecorders.delete(warm)
    try { rec.close() } catch { /* ignore */ }
    throw fail(error)
  }
  return {
    get level() { return level },
    stop() {
      if (stopped) return
      stopped = true
      activeCaptures = Math.max(0, activeCaptures - 1)
      try {
        if (sampled?.frameNext?.length) onChunk(sampled.frameNext.slice().buffer)
      } finally {
        // 首按后保留 15 秒连说短热待命（供上滑取消立即重说与连续追问 <20ms 瞬开）；
        // 满 15 秒未再按、关闭抽屉/组件卸载、切页或退后台立即 close() 彻底释放硬件并切回只放会话。
        ;(rec as unknown as { _stop?: () => void })._stop?.()
        if (typeof document !== 'undefined' && document.visibilityState === 'hidden') {
          closeWarmWebRecorder()
        } else {
          setAudioSession("playback")
          scheduleWarmHoldRelease()
        }
      }
    },
  }
}
