// 手机扫码取码（第四期 4.1）：四条路按能用的自动降级，页面只管拿到的文字。
// ① 浏览器自带 BarcodeDetector（较新的安卓，零依赖，一维码二维码都认）；
// ② 摄像头直播流＋jsQR（iOS 和其余安卓；jsqr 1.4.0 与公开仓手机壳同版，只认二维码）；
// ③ 拍照再解码（相机直播流不可用时，如纯血鸿蒙壳没有直播流权限）：页面放一个 <input type="file" capture>，选好图交 decodeImage；
// ④ 扫码枪或手输：页面放一个自动聚焦的输入框，回车提交（扫码枪就是打字加回车）。
import { onBeforeUnmount, ref, shallowRef } from 'vue'
import jsQR from 'jsqr'

type Detector = { detect: (source: CanvasImageSource) => Promise<{ rawValue: string }[]> }
type DetectorClass = { new (options?: { formats?: string[] }): Detector; getSupportedFormats?: () => Promise<string[]> }

const WANTED_FORMATS = ['qr_code', 'code_128', 'code_39', 'ean_13', 'ean_8', 'upc_a', 'upc_e', 'data_matrix', 'itf']

async function nativeDetector(): Promise<Detector | null> {
  const Native = (globalThis as { BarcodeDetector?: DetectorClass }).BarcodeDetector
  if (!Native) return null
  try {
    const supported = (await Native.getSupportedFormats?.()) || []
    const formats = WANTED_FORMATS.filter(format => supported.includes(format))
    return formats.length ? new Native({ formats }) : null
  } catch {
    return null
  }
}

function jsqrFrom(canvas: HTMLCanvasElement, source: CanvasImageSource, width: number, height: number): string {
  const scale = Math.min(1, 1024 / Math.max(width, height))
  canvas.width = Math.max(1, Math.round(width * scale))
  canvas.height = Math.max(1, Math.round(height * scale))
  const context = canvas.getContext('2d', { willReadFrequently: true })
  if (!context) return ''
  context.drawImage(source, 0, 0, canvas.width, canvas.height)
  const image = context.getImageData(0, 0, canvas.width, canvas.height)
  return jsQR(image.data, image.width, image.height, { inversionAttempts: 'attemptBoth' })?.data || ''
}

export type ScanPath = 'native' | 'jsqr' | 'photo' | 'manual'

export function useBarcodeScanner(onCode: (text: string) => void) {
  const video = shallowRef<HTMLVideoElement | null>(null)
  const live = ref(false)
  const path = ref<ScanPath>('manual')
  const problem = ref('')
  let stream: MediaStream | null = null
  let frame = 0
  let busy = false
  const canvas = typeof document !== 'undefined' ? document.createElement('canvas') : null

  function stop() {
    cancelAnimationFrame(frame)
    frame = 0
    stream?.getTracks().forEach(track => track.stop())
    stream = null
    live.value = false
    if (video.value) video.value.srcObject = null
  }

  /** 开摄像头连续认码；开不了就回 false，页面改用拍照（第 3 条路）和手输（第 4 条路）。 */
  async function start(): Promise<boolean> {
    stop()
    problem.value = ''
    if (!navigator.mediaDevices?.getUserMedia || !video.value) {
      path.value = 'photo'
      return false
    }
    try {
      stream = await navigator.mediaDevices.getUserMedia({ video: { facingMode: { ideal: 'environment' } }, audio: false })
    } catch {
      path.value = 'photo'
      problem.value = '摄像头打不开，可以拍照识别或直接输入'
      return false
    }
    const element = video.value
    element.srcObject = stream
    element.setAttribute('playsinline', 'true')
    await element.play().catch(() => undefined)
    const detector = await nativeDetector()
    path.value = detector ? 'native' : 'jsqr'
    live.value = true
    const tick = async () => {
      if (!live.value) return
      if (!busy && element.readyState >= 2 && element.videoWidth) {
        busy = true
        try {
          const text = detector
            ? (await detector.detect(element))[0]?.rawValue || ''
            : canvas ? jsqrFrom(canvas, element, element.videoWidth, element.videoHeight) : ''
          if (text) {
            stop()
            onCode(text)
            return
          }
        } catch { /* 一帧认不出接着认下一帧 */ } finally {
          busy = false
        }
      }
      frame = requestAnimationFrame(() => { void tick() })
    }
    frame = requestAnimationFrame(() => { void tick() })
    return true
  }

  /** 第 3 条路：拍好的照片里认码（先用浏览器自带的，没有再用 jsQR）。 */
  async function decodeImage(file: File) {
    problem.value = ''
    try {
      const bitmap = await createImageBitmap(file)
      const detector = await nativeDetector()
      const text = detector
        ? (await detector.detect(bitmap))[0]?.rawValue || ''
        : canvas ? jsqrFrom(canvas, bitmap, bitmap.width, bitmap.height) : ''
      bitmap.close()
      if (text) onCode(text)
      else problem.value = '照片里没认出码，请靠近一点、对准再拍，或直接输入'
    } catch {
      problem.value = '照片读不了，请重拍或直接输入'
    }
  }

  onBeforeUnmount(stop)
  return { video, live, path, problem, start, stop, decodeImage }
}

/** 企业码（手机壳绑定站点用的签名信封或网址）和业务码分开：企业码不拿去账本里查。 */
export function isEnterpriseCode(text: string) {
  const value = text.trim()
  return value.startsWith('{') || /^https?:\/\//i.test(value)
}
