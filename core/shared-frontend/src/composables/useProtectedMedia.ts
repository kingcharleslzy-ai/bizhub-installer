import { onBeforeUnmount, ref, shallowRef } from 'vue'

export type ProtectedMediaLoadOptions = {
  original: boolean
  signal: AbortSignal
}

export type ProtectedMediaLoadResult = Blob | {
  blob: Blob
  previewResized?: boolean
  originalDownloadOnly?: boolean
}

export type ProtectedMediaLoader = (
  source: string,
  options: ProtectedMediaLoadOptions,
) => Promise<ProtectedMediaLoadResult>

function normalizeResult(result: ProtectedMediaLoadResult) {
  return result instanceof Blob ? { blob: result, previewResized: false } : result
}

export function useProtectedMedia(loader: ProtectedMediaLoader) {
  const blob = shallowRef<Blob | null>(null)
  const objectUrl = ref('')
  const loading = ref(false)
  const error = ref('')
  const previewResized = ref(false)
  const highResolution = ref(false)
  const originalDownloadOnly = ref(false)
  const mimeType = ref('')
  let requestVersion = 0
  let controller: AbortController | null = null

  function revokeObjectUrl() {
    if (objectUrl.value) URL.revokeObjectURL(objectUrl.value)
    objectUrl.value = ''
    blob.value = null
  }

  function cancelPending() {
    requestVersion += 1
    controller?.abort()
    controller = null
    loading.value = false
  }

  function clear() {
    cancelPending()
    revokeObjectUrl()
    error.value = ''
    previewResized.value = false
    highResolution.value = false
    originalDownloadOnly.value = false
    mimeType.value = ''
  }

  async function load(source: string, options?: { original?: boolean; keepCurrent?: boolean }) {
    const normalizedSource = String(source || '').trim()
    cancelPending()
    error.value = ''
    if (!normalizedSource) {
      if (!options?.keepCurrent) revokeObjectUrl()
      return false
    }

    const version = ++requestVersion
    const nextController = new AbortController()
    controller = nextController
    loading.value = true
    if (!options?.keepCurrent) revokeObjectUrl()

    try {
      const result = normalizeResult(await loader(normalizedSource, {
        original: Boolean(options?.original),
        signal: nextController.signal,
      }))
      if (version !== requestVersion || nextController.signal.aborted) return false
      const nextUrl = URL.createObjectURL(result.blob)
      revokeObjectUrl()
      objectUrl.value = nextUrl
      blob.value = result.blob
      mimeType.value = String(result.blob.type || '')
      previewResized.value = Boolean(result.previewResized)
      originalDownloadOnly.value = Boolean(result.originalDownloadOnly)
      highResolution.value = Boolean(options?.original)
      return true
    } catch (reason) {
      if (version !== requestVersion || nextController.signal.aborted) return false
      error.value = reason instanceof Error && reason.message ? reason.message : '资料加载失败，可以重试'
      return false
    } finally {
      if (version === requestVersion) {
        loading.value = false
        controller = null
      }
    }
  }

  onBeforeUnmount(clear)

  return {
    blob,
    objectUrl,
    loading,
    error,
    previewResized,
    highResolution,
    originalDownloadOnly,
    mimeType,
    load,
    clear,
    cancelPending,
  }
}
