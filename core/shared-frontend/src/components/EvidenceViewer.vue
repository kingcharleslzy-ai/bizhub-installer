<script lang="ts">
import { computed, defineAsyncComponent, inject, nextTick, onBeforeUnmount, onMounted, ref, watch, type InjectionKey, type Ref } from 'vue'

// 手机外壳提供统一浮层，单据与原图注册到同一个焦点栈。电脑和大屏仍用原查看器。
type RegisterLayer = (open: () => boolean, close: () => void, locked?: () => boolean) => {
  target: Ref<HTMLElement | undefined>; visible: Ref<boolean>
}
export const mobileLayerKey: InjectionKey<RegisterLayer> = Symbol('mobile-layer')

const openEvidenceViewers: Array<() => void> = []

/** 关闭最顶层全屏原件查看器（供电视遥控器三级返回栈优先关闭）。 */
export function closeTopEvidenceViewer(): boolean {
  const close = openEvidenceViewers[openEvidenceViewers.length - 1]
  if (!close) return false
  close()
  return true
}
</script>

<script setup lang="ts">
import { useProtectedMedia, type ProtectedMediaLoader } from '../composables/useProtectedMedia'
import { formatBusinessTextNumbers } from '../businessNumber'
import { saveFilename } from '../documentFile'
import type { BusinessEvidenceItem } from '../types/business-detail'

const props = withDefaults(defineProps<{
  visible: boolean
  items: BusinessEvidenceItem[]
  loader: ProtectedMediaLoader
  startIndex?: number
  title?: string
  closeLabel?: string
}>(), {
  startIndex: 0,
  title: '原始证据',
  closeLabel: '关闭',
})

const emit = defineEmits<{ close: [] }>()
const DocumentPreview = defineAsyncComponent(() => import('./DocumentPreview.vue'))
const currentIndex = ref(0)
const closeButton = ref<HTMLButtonElement | null>(null)
const media = useProtectedMedia(props.loader)
let previouslyFocused: HTMLElement | null = null
let previousBodyOverflow: string | null = null
let lastLoadKey = ''
// 当前弹窗里那份字节来自哪个地址：是原件地址才直接存，缩略图或转换预览就另取原件。
let loadedSource = ''

const currentItem = computed(() => props.items[currentIndex.value] || null)
const mimeType = computed(() => media.mimeType.value.toLowerCase())
const isImage = computed(() => mimeType.value.startsWith('image/'))
const isHtml = computed(() => mimeType.value.startsWith('text/html'))
const canLoadOriginal = computed(() => Boolean(
  isImage.value
  && !media.originalDownloadOnly.value
  && currentItem.value?.previewSource
  && currentItem.value.originalSource
  && currentItem.value.previewSource !== currentItem.value.originalSource
  && !media.highResolution.value,
))

async function loadCurrent(original = false, keepCurrent = false) {
  const item = currentItem.value
  if (!item) {
    lastLoadKey = ''
    media.clear()
    return
  }
  const source = original ? item.originalSource : item.previewSource || item.originalSource
  const loadKey = `${String(source || '')}\u0000${original ? 'original' : 'preview'}`
  if (!keepCurrent && loadKey === lastLoadKey && (media.loading.value || media.objectUrl.value)) return
  lastLoadKey = loadKey
  const loaded = await media.load(source, { original, keepCurrent })
  if (lastLoadKey !== loadKey || currentItem.value !== item) return
  if (loaded) loadedSource = String(source || '')
  // Preserve the existing interactive Office renderer after discovering the
  // preview's actual type. A misnamed raster stays on its signature preview.
  const officeDocument = /\.(?:docx?|xlsx?|xlsm|csv|odt|ods)(?:$|[?#])/i.test(item.title || item.originalSource)
  const rendererUnavailable = !loaded && /(?:status code |失败: ?|\b)415\b/.test(media.error.value)
  if (!original && officeDocument && ((loaded && isHtml.value) || rendererUnavailable)) {
    if (await media.load(item.originalSource, { original: false, keepCurrent }) && currentItem.value === item) loadedSource = item.originalSource
  }
}

const saving = ref(false)
const saveError = ref('')
// 用已带登录态取回的字节存到本机，不把私有地址交给外部浏览器（那边没登录会被拦）。
async function saveOriginal() {
  const item = currentItem.value
  if (!item || saving.value) return
  saving.value = true
  saveError.value = ''
  try {
    let blob = media.blob.value
    if (!blob || media.previewResized.value || loadedSource !== item.originalSource) {
      const result = await props.loader(item.originalSource, { original: true, signal: new AbortController().signal })
      blob = result instanceof Blob ? result : result.blob
    }
    const objectUrl = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = saveFilename(item.title || '原件', blob.type, item.originalSource)
    document.body.appendChild(link)
    link.click()
    link.remove()
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 60_000)
  } catch {
    saveError.value = '原件没存下来，请重试'
  } finally {
    saving.value = false
  }
}

function move(offset: number) {
  const nextIndex = currentIndex.value + offset
  if (nextIndex < 0 || nextIndex >= props.items.length) return
  currentIndex.value = nextIndex
  void loadCurrent(false)
}

async function close() {
  emit('close')
  await nextTick()
  previouslyFocused?.focus()
}
const closeSelf = () => { void close() }
const layer = inject(mobileLayerKey, null)?.(() => props.visible && !isPrivacyMasked(), closeSelf)
function syncViewerStack(active: boolean) {
  const index = openEvidenceViewers.indexOf(closeSelf)
  if (active) {
    if (index >= 0) openEvidenceViewers.splice(index, 1)
    openEvidenceViewers.push(closeSelf)
  } else if (index >= 0) {
    openEvidenceViewers.splice(index, 1)
  }
}

// 外层页面锁了双指放大（viewport 带 user-scalable=no）；看原图时临时放开，关掉再锁回，好放大看清单据小字。
let lockedViewport: string | null = null
function allowPinchZoom(allow: boolean) {
  const meta = document.querySelector<HTMLMetaElement>('meta[name="viewport"]')
  if (!meta) return
  if (allow && lockedViewport === null && /user-scalable\s*=\s*no/i.test(meta.content)) {
    lockedViewport = meta.content
    meta.content = `${meta.content.replace(/,\s*(maximum-scale|user-scalable)\s*=\s*[^,]*/gi, '')}, maximum-scale=5`
  } else if (!allow && lockedViewport !== null) {
    meta.content = lockedViewport
    lockedViewport = null
  }
}

// 查看器是最上面一层：按 Escape 只关它，不让底下的手机底部卡、详情抽屉跟着关（在窗口捕获阶段先接住）。
function onKeydown(event: KeyboardEvent) {
  if (!props.visible || (layer && !layer.visible.value)) return
  if (event.key === 'Escape') {
    event.stopPropagation()
    event.preventDefault()
    void close()
  }
  if (event.key === 'ArrowLeft') move(-1)
  if (event.key === 'ArrowRight') move(1)
}

function isPrivacyMasked() { return typeof document !== 'undefined' && document.documentElement.dataset.privacy === 'masked' }

watch(() => props.visible, async (visible) => {
  if (visible && isPrivacyMasked()) {
    syncViewerStack(false)
    emit('close')
    return
  }
  syncViewerStack(Boolean(visible))
  if (visible) {
    previouslyFocused = document.activeElement instanceof HTMLElement ? document.activeElement : null
    currentIndex.value = Math.min(Math.max(props.startIndex, 0), Math.max(props.items.length - 1, 0))
    if (!layer) {
      previousBodyOverflow = document.body.style.overflow
      document.body.style.overflow = 'hidden'
    }
    allowPinchZoom(true)
    await loadCurrent(false)
    await nextTick()
    closeButton.value?.focus()
  } else {
    lastLoadKey = ''
    media.clear()
    if (previousBodyOverflow !== null) document.body.style.overflow = previousBodyOverflow
    previousBodyOverflow = null
    allowPinchZoom(false)
  }
}, { immediate: true })

watch(() => props.startIndex, (index) => {
  if (!props.visible) return
  currentIndex.value = Math.min(Math.max(index, 0), Math.max(props.items.length - 1, 0))
  void loadCurrent(false)
})

watch(
  () => props.items.map((item) => `${item.key}\u0000${item.previewSource || ''}\u0000${item.originalSource}`).join('\u0001'),
  () => {
    if (!props.visible) return
    currentIndex.value = Math.min(currentIndex.value, Math.max(props.items.length - 1, 0))
    void loadCurrent(false)
  },
)

onMounted(() => window.addEventListener('keydown', onKeydown, true))
onBeforeUnmount(() => {
  syncViewerStack(false)
  window.removeEventListener('keydown', onKeydown, true)
  if (previousBodyOverflow !== null) document.body.style.overflow = previousBodyOverflow
  allowPinchZoom(false)
})
</script>

<template>
  <Teleport v-if="!layer || layer.target.value" :to="layer?.target.value || 'body'">
    <!-- 挂在页面最外层，不在打开它的弹层里：聚焦不往外传，免得底下弹层把焦点抢回去。 -->
    <div v-if="visible && !isPrivacyMasked()" v-show="!layer || layer.visible.value" class="biz-evidence" role="presentation" @click.self="close" @focusin.stop>
      <section class="biz-evidence__panel" :role="layer ? 'group' : 'dialog'" :aria-modal="layer ? undefined : true" :aria-label="title">
        <header class="biz-evidence__header">
          <div>
            <strong>{{ currentItem?.title || title }}</strong>
            <small v-if="currentItem?.meta">{{ formatBusinessTextNumbers(currentItem.meta, { maxFractionDigits: 2 }) }}</small>
          </div>
          <button ref="closeButton" type="button" :aria-label="closeLabel" @click="close">关闭</button>
        </header>

        <div class="biz-evidence__body" data-allow-pinch-zoom>
          <div v-if="media.loading.value && !media.objectUrl.value" class="biz-evidence__state">正在读取资料…</div>
          <div v-else-if="media.error.value && !media.objectUrl.value" class="biz-evidence__state biz-evidence__state--error">
            <span>{{ media.error.value }}</span>
            <button type="button" @click="loadCurrent(media.highResolution.value)">重新加载</button>
          </div>
          <iframe
            v-if="media.objectUrl.value && isHtml"
            :src="media.objectUrl.value"
            :title="currentItem?.title || title"
            sandbox="allow-scripts"
            referrerpolicy="no-referrer"
          />
          <DocumentPreview
            v-else-if="media.blob.value"
            :key="media.objectUrl.value"
            :blob="media.blob.value"
            :title="currentItem?.title || title"
            :mime-type="mimeType"
          />
          <span v-if="media.loading.value && media.objectUrl.value" class="biz-evidence__loading">高清原图加载中…</span>
        </div>

        <button v-if="items.length > 1 && currentIndex > 0" type="button" class="biz-evidence__arrow biz-evidence__arrow--left" aria-label="上一张" @click="move(-1)">‹</button>
        <button v-if="items.length > 1 && currentIndex < items.length - 1" type="button" class="biz-evidence__arrow biz-evidence__arrow--right" aria-label="下一张" @click="move(1)">›</button>

        <footer class="biz-evidence__footer">
          <span v-if="items.length > 1">{{ currentIndex + 1 }} / {{ items.length }}</span>
          <span v-else>{{ media.highResolution.value ? '高清原图' : media.previewResized.value ? '快速预览' : isImage ? '原图' : '原件' }}</span>
          <span v-if="media.error.value && media.objectUrl.value" class="biz-evidence__inline-error">{{ media.error.value }}</span>
          <span v-if="saveError" class="biz-evidence__inline-error">{{ saveError }}</span>
          <slot name="actions" :item="currentItem" />
          <button v-if="canLoadOriginal" type="button" :disabled="media.loading.value" @click="loadCurrent(true, true)">
            {{ media.loading.value ? '加载中…' : '加载高清原图' }}
          </button>
          <button v-if="media.blob.value && currentItem?.originalSource" type="button" :disabled="saving" @click="saveOriginal">
            {{ saving ? '保存中…' : '保存原件' }}
          </button>
        </footer>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
/* 手机底部卡开着时整页设成不接触控，查看器挂在页面最外层会跟着点不动，这里自己接回触控。 */
.biz-evidence{position:fixed;inset:0;z-index:9999;pointer-events:auto;display:grid;place-items:center;padding:20px;background:rgba(16,25,21,.72);backdrop-filter:blur(3px)}
.biz-evidence__panel{position:relative;display:grid;grid-template-rows:auto minmax(0,1fr) auto;width:min(1180px,96vw);height:min(94vh,980px);overflow:hidden;border:1px solid var(--evidence-line,#c8d1cc);border-radius:8px;background:var(--evidence-panel,#fffefa);box-shadow:0 24px 70px rgba(13,25,19,.34)}
.biz-evidence__header,.biz-evidence__footer{display:flex;align-items:center;gap:10px;padding:12px 14px;background:var(--evidence-panel,#fffefa)}.biz-evidence__header{justify-content:space-between;border-bottom:1px solid var(--evidence-line,#dce2de)}.biz-evidence__header strong,.biz-evidence__header small{display:block}.biz-evidence__header strong{color:var(--evidence-text,#23352c);font-size:14px}.biz-evidence__header small{margin-top:3px;color:var(--evidence-muted,#69766f);font-size:11px}
.biz-evidence__body{position:relative;z-index:0;display:flex;align-items:center;justify-content:center;min-height:0;overflow:auto;background:#1f2622;touch-action:pan-x pan-y pinch-zoom}.biz-evidence__body iframe{display:block;width:100%;height:100%;border:0;background:#fff}
.biz-evidence__state{display:grid;place-items:center;align-content:center;gap:12px;color:#e4e9e6;font-size:13px}.biz-evidence__state--error,.biz-evidence__inline-error{color:#bd6b4d}.biz-evidence__loading{position:absolute;right:12px;bottom:12px;padding:6px 9px;border-radius:4px;background:rgba(20,34,27,.85);color:#fff;font-size:11px}
.biz-evidence button,.biz-evidence__footer :deep(a){min-height:32px;padding:0 11px;border:1px solid var(--evidence-line-strong,#b9c6be);border-radius:4px;background:var(--evidence-panel,#fffefa);color:var(--evidence-accent,#285542);font:inherit;font-size:12px;text-decoration:none;cursor:pointer}.biz-evidence button:hover,.biz-evidence__footer :deep(a:hover){border-color:var(--evidence-accent,#68877a)}.biz-evidence button:disabled{opacity:.58;cursor:wait}
.biz-evidence__footer{justify-content:flex-end;min-height:55px;border-top:1px solid var(--evidence-line,#dce2de)}.biz-evidence__footer>span:first-child{margin-right:auto;color:var(--evidence-muted,#6b7871);font-size:11px}
.biz-evidence__arrow{position:absolute;top:50%;z-index:1;width:42px;height:64px;padding:0!important;border-color:rgba(255,255,255,.22)!important;background:rgba(15,25,20,.55)!important;color:#fff!important;font-size:34px!important}.biz-evidence__arrow--left{left:12px}.biz-evidence__arrow--right{right:12px}
@media(max-width:760px){.biz-evidence{align-items:end;padding:0}.biz-evidence__panel{width:100%;height:92dvh;border-radius:10px 10px 0 0}.biz-evidence__footer{flex-wrap:wrap}.biz-evidence__arrow{width:34px;height:54px}.biz-evidence__arrow--left{left:6px}.biz-evidence__arrow--right{right:6px}}
</style>

<style>
:root[data-theme='dark'] .biz-evidence__panel{--evidence-panel:#211f1b;--evidence-line:#3d3930;--evidence-line-strong:#5b5548;--evidence-text:#f1eee6;--evidence-muted:#b8af9f;--evidence-accent:#e0c368}
.mobile-surface .biz-evidence { position: relative; inset: auto; padding: 0; background: none; backdrop-filter: none; }
.mobile-surface .biz-evidence__panel { width: 100%; height: calc(88dvh - 32px); border: 0; border-radius: 0; --evidence-panel: var(--ds-card); --evidence-text: var(--ds-text); --evidence-muted: var(--ds-muted); --evidence-accent: var(--ds-link); }
.mobile-surface .biz-evidence button { min-height: 44px; }
</style>
