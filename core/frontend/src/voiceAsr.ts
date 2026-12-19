// Client for WebSocket /api/supervisor/voice/asr (push-to-talk). A page signed in to
// ERPNext offers its ERPNext CSRF token as a subprotocol (the browser sends the ERPNext
// cookie; the server lets ERPNext check the token); nothing goes in the URL;
// see docs/current-contracts/supervisor-notifications.md.

export const ASR_PATH = '/api/supervisor/voice/asr'
export const FINAL_TIMEOUT_MS = 6000
// 握手未就绪期间暂存上限：5 秒 16kHz 16-bit 单声道 PCM（160,000 字节）；超出即报错中止，绝不静默丢掉开头的字。
export const MAX_PENDING_AUDIO_BYTES = 5 * 16000 * 2
export const CONNECT_TOO_SLOW_MESSAGE = '语音连接太慢，请重试'

export type AsrError = { code: string; message: string }
export type AsrFinal = { text: string; duration_ms?: number; asr_ms?: number }
export type AsrContext = { pageTitle?: string }

const MAX_CONTEXT_PAGE_TITLE_CHARS = 40

export type AsrSession = {
  /** Notify the backend that microphone permission succeeded and audio is live so it can connect upstream immediately. */
  notifyMicReady: () => void
  sendChunk: (pcm16: ArrayBuffer) => void
  /** Release: ask for the final transcript (fails with final_timeout after 6s). */
  end: () => void
  /** Cancel without a result; no callback fires afterwards. */
  abort: () => void
}

type SocketLike = {
  readyState: number
  onopen: ((event: unknown) => void) | null
  onmessage: ((event: { data: unknown }) => void) | null
  onclose: ((event: { code: number }) => void) | null
  onerror: ((event: unknown) => void) | null
  send: (data: string | ArrayBuffer) => void
  close: (code?: number) => void
}

export type AsrSessionOptions = {
  url: string
  csrfToken: string | null
  context?: AsrContext
  onPartial: (text: string) => void
  onFinal: (result: AsrFinal) => void
  onError: (error: AsrError) => void
  finalTimeoutMs?: number
  WebSocketImpl?: new (url: string, protocols: string[]) => SocketLike
}

const OPEN = 1

/** http→ws, https→wss; an empty or relative apiBase means the page origin. */
export function asrWebSocketUrl(apiBase: string, origin: string): string {
  const base = (/^https?:\/\//i.test(apiBase) ? apiBase : `${origin}${apiBase}`).replace(/\/+$/, '')
  return `${base}${ASR_PATH}`.replace(/^http(s?):\/\//i, (_match, secure: string) => (secure ? 'wss://' : 'ws://'))
}

export function asrCloseError(code: number): AsrError {
  if (code === 4401) return { code: 'unauthorized', message: '登录已失效，请重新登录后再说' }
  if (code === 4403) return { code: 'forbidden', message: '当前账号没有使用语音的权限' }
  if (code === 4404) return { code: 'disabled', message: '语音功能未开启' }
  return { code: 'connection_closed', message: '语音连接中断，请重试' }
}

function buildContextFrame(context?: AsrContext): string | null {
  if (!context) return null
  const pageTitle = String(context.pageTitle || '').replace(/\s+/g, ' ').trim().slice(0, MAX_CONTEXT_PAGE_TITLE_CHARS).trim()
  if (!pageTitle) return null
  return JSON.stringify({
    type: 'context',
    page_title: pageTitle,
  })
}

export function openAsrSession(options: AsrSessionOptions): AsrSession {
  const Impl = options.WebSocketImpl ?? (WebSocket as unknown as NonNullable<AsrSessionOptions['WebSocketImpl']>)
  const credential = `bizhub-csrf.${options.csrfToken || ''}`
  const socket = new Impl(options.url, ['bizhub-asr', credential])
  const pending: Array<string | ArrayBuffer> = []
  let pendingAudioBytes = 0
  let micReadySent = false
  let settled = false
  let timer: ReturnType<typeof setTimeout> | null = null

  const finish = () => {
    settled = true
    if (timer !== null) clearTimeout(timer)
    timer = null
    pending.length = 0
    pendingAudioBytes = 0
  }
  const fail = (error: AsrError) => {
    if (settled) return
    finish()
    try { socket.close(1000) } catch { /* already closing */ }
    options.onError(error)
  }
  const send = (data: string | ArrayBuffer) => {
    if (settled) return
    if (socket.readyState === OPEN) {
      socket.send(data)
      return
    }
    if (typeof data !== 'string') {
      if (pendingAudioBytes + data.byteLength > MAX_PENDING_AUDIO_BYTES) {
        fail({ code: 'connect_timeout', message: CONNECT_TOO_SLOW_MESSAGE })
        return
      }
      pendingAudioBytes += data.byteLength
    }
    pending.push(data)
  }

  // Send optional dynamic context first so the backend merges it into dialog_ctx before dialing upstream.
  const contextFrame = buildContextFrame(options.context)
  if (contextFrame) send(contextFrame)

  socket.onopen = () => {
    pendingAudioBytes = 0
    for (const data of pending.splice(0)) socket.send(data)
  }
  socket.onmessage = (event) => {
    if (settled || typeof event.data !== 'string') return
    let message: any
    try {
      message = JSON.parse(event.data)
    } catch {
      return
    }
    if (message?.type === 'partial') {
      options.onPartial(String(message.text || ''))
    } else if (message?.type === 'final') {
      finish()
      options.onFinal({ text: String(message.text || ''), duration_ms: message.duration_ms, asr_ms: message.asr_ms })
    } else if (message?.type === 'error') {
      fail({ code: String(message.code || 'error'), message: String(message.message || '语音识别失败') })
    }
  }
  socket.onclose = (event) => fail(asrCloseError(event.code))
  socket.onerror = () => { /* the close event that follows carries the reason */ }

  return {
    notifyMicReady() {
      if (settled || micReadySent) return
      micReadySent = true
      send(JSON.stringify({ type: 'mic_ready' }))
    },
    sendChunk: (pcm16) => send(pcm16),
    end() {
      if (settled || timer !== null) return
      send(JSON.stringify({ type: 'end' }))
      timer = setTimeout(() => fail({ code: 'final_timeout', message: '识别超时，请重说一次' }), options.finalTimeoutMs ?? FINAL_TIMEOUT_MS)
    },
    abort() {
      if (settled) return
      finish()
      try { socket.close(1000) } catch { /* already closing */ }
    },
  }
}
