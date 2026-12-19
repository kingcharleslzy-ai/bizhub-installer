<script setup lang="ts">
// 录入页顶上的“AI 智能预填”卡（事项 #238）：拖进或粘贴截图、数电票、表格，贴一段文字，按住说话，都交给 useEntryPrefill。
// 卡只管收原件和文字、显示进度；怎么填进单据由页面自己定（只填人没改过的格子）。
// 粘贴：剪贴板里有图片文件才接（当原件并识别）；纯文字粘贴不拦，明细表的 Excel 多行粘贴照旧由表格自己处理。
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { FileText, ImagePlus, Mic, Sparkles, X } from '@lucide/vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiIconButton from '@/components/ui/UiIconButton.vue'
import { PREFILL_ACCEPT } from '@/erpnext/entry'
import type { useEntryPrefill } from '@/composables/useEntryPrefill'

export type EntryPhoto = { blob: Blob; name: string; sent: boolean; url?: string }
export type AiCounts = { green: number; yellow: number; red: number }

const props = defineProps<{
  prefill: ReturnType<typeof useEntryPrefill>
  photos: EntryPhoto[]
  placeholder: string
  /** 原件什么时候挂上（订单“存草稿后”、报销“交报销时”）。 */
  attachWhen: string
  /** AI 刚填过的格子数：绿对上、黄待选、红没对上；全 0 不显示。 */
  counts?: AiCounts
}>()
const text = defineModel<string>('text', { default: '' })
const emit = defineEmits<{ files: [files: File[]]; remove: [index: number]; dismissCounts: [] }>()

const input = ref<HTMLInputElement | null>(null)
const dragging = ref(false)
const canModel = computed(() => props.prefill.canModel.value)
const voiceState = computed(() => props.prefill.voice.state.value)
const showCounts = computed(() => Boolean(props.counts && (props.counts.green + props.counts.yellow + props.counts.red)))
const status = computed(() => props.prefill.heard.value || props.prefill.note.value)

function pick() { input.value?.click() }
function onInput(event: Event) {
  const files = Array.from((event.target as HTMLInputElement).files || [])
  ;(event.target as HTMLInputElement).value = ''
  if (files.length) emit('files', files)
}
let dragDepth = 0
function onDragEnter(event: DragEvent) {
  if (!event.dataTransfer?.types.includes('Files')) return
  dragDepth++
  dragging.value = true
}
function onDragLeave() {
  dragDepth = Math.max(0, dragDepth - 1)
  if (!dragDepth) dragging.value = false
}
function onDrop(event: DragEvent) {
  dragDepth = 0
  dragging.value = false
  const files = Array.from(event.dataTransfer?.files || [])
  if (files.length) emit('files', files)
}
// 整页粘贴截图：只认剪贴板里的图片文件。
function onPaste(event: ClipboardEvent) {
  const files = Array.from(event.clipboardData?.files || []).filter(file => file.type.startsWith('image/'))
  if (!files.length) return
  event.preventDefault()
  emit('files', files.map((file, index) => (file.name && file.name !== 'image.png'
    ? file : new File([file], `截图-${new Date().toTimeString().slice(0, 8).replace(/:/g, '')}-${index + 1}.png`, { type: file.type }))))
}
onMounted(() => window.addEventListener('paste', onPaste))
onBeforeUnmount(() => window.removeEventListener('paste', onPaste))

function holdVoice(event: PointerEvent) {
  if (event.button > 0) return
  ;(event.currentTarget as HTMLElement | null)?.setPointerCapture?.(event.pointerId)
  void props.prefill.voice.start()
}
function send() { void props.prefill.fromText(text.value) }
function onKey(event: KeyboardEvent) {
  if (event.isComposing || event.keyCode === 229) return
  if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) { event.preventDefault(); send() }
}
const isImage = (photo: EntryPhoto) => photo.blob.type.startsWith('image/')
</script>

<template>
  <section class="entry-ai-card" :class="{ 'entry-ai-card--drag': dragging }" aria-label="AI 智能预填"
    @dragenter.prevent="onDragEnter" @dragover.prevent @dragleave="onDragLeave" @drop.prevent="onDrop">
    <header class="entry-ai-card__head">
      <span class="entry-ai-card__title"><Sparkles :size="16" aria-hidden="true" />{{ canModel ? 'AI 智能预填' : '票据、表格预填' }}</span>
      <span v-if="status" class="entry-ai-card__status" :data-busy="prefill.busy.value || voiceState !== 'idle' || undefined" role="status">{{ status }}</span>
    </header>

    <textarea v-if="canModel" v-model="text" class="entry-ai-card__text" rows="2" :placeholder="placeholder" aria-label="贴一段文字"
      @keydown="onKey" />

    <div class="entry-ai-card__bar">
      <UiButton :disabled="prefill.busy.value" @click="pick">
        <ImagePlus :size="15" aria-hidden="true" />{{ canModel ? '上传图片或票据' : '传票据或表格' }}
      </UiButton>
      <button v-if="prefill.canVoice.value" type="button" class="entry-ai-card__hold" :data-state="voiceState"
        @pointerdown.prevent="holdVoice" @pointerup="prefill.voice.stop()" @pointercancel="prefill.voice.cancel()">
        <Mic :size="15" aria-hidden="true" />{{ voiceState === 'idle' ? '按住说话' : voiceState === 'recording' ? '松开识别' : '识别中…' }}
      </button>
      <div v-if="photos.length" class="entry-ai-card__files" role="list" aria-label="原件">
        <span v-for="(photo, index) in photos" :key="`${photo.name}-${index}`" class="entry-ai-card__file" role="listitem"
          :title="photo.sent ? `${photo.name}（已挂上）` : `${photo.name}（${attachWhen}挂上）`">
          <img v-if="isImage(photo) && photo.url" :src="photo.url" alt="" />
          <FileText v-else :size="16" aria-hidden="true" />
          <span class="entry-ai-card__file-name">{{ photo.name }}</span>
          <UiIconButton v-if="!photo.sent" class="entry-ai-card__file-x" label="去掉这张原件" @click="emit('remove', index)"><X :size="12" /></UiIconButton>
        </span>
        <span class="entry-ai-card__file-note">{{ photos.every(item => item.sent) ? '已挂上' : `${attachWhen}挂上` }}</span>
      </div>
      <span class="entry-ai-card__spacer" />
      <UiButton v-if="canModel" :disabled="prefill.busy.value || !text.trim()" class="entry-ai-card__go" @click="send">
        <Sparkles :size="15" aria-hidden="true" />{{ prefill.busy.value ? '正在预填…' : 'AI 预填' }}
      </UiButton>
    </div>

    <footer v-if="showCounts && counts" class="entry-ai-card__counts">
      <span v-if="counts.green"><i class="entry-dot entry-dot--green" />{{ counts.green }} 处已对上</span>
      <span v-if="counts.yellow"><i class="entry-dot entry-dot--yellow" />{{ counts.yellow }} 处待选</span>
      <span v-if="counts.red"><i class="entry-dot entry-dot--red" />{{ counts.red }} 处没对上</span>
      <UiIconButton class="entry-ai-card__counts-x" label="收起" @click="emit('dismissCounts')"><X :size="13" /></UiIconButton>
    </footer>

    <div v-if="dragging" class="entry-ai-card__drop" aria-hidden="true"><ImagePlus :size="22" />松开开始识别</div>
    <input ref="input" type="file" :accept="PREFILL_ACCEPT" multiple hidden @change="onInput" />
  </section>
</template>

<style scoped>
.entry-ai-card {
  position: relative;
  display: grid;
  gap: var(--ds-space-3);
  padding: var(--ds-space-4);
  border: 1px dashed var(--ds-line-strong);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card-soft);
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), background var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-ai-card--drag { border-color: var(--ds-accent); background: var(--ds-selected); }
.entry-ai-card__head { display: flex; align-items: center; gap: var(--ds-space-3); min-width: 0; }
.entry-ai-card__title { display: inline-flex; flex: none; align-items: center; gap: 6px; color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.entry-ai-card__status { min-width: 0; overflow: hidden; color: var(--ds-secondary); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.entry-ai-card__status[data-busy] { animation: entry-breathe 1.6s ease-in-out infinite; }
@keyframes entry-breathe { 50% { opacity: .55; } }
@media (prefers-reduced-motion: reduce) { .entry-ai-card__status[data-busy] { animation: none; } }
.entry-ai-card__text {
  box-sizing: border-box;
  width: 100%;
  min-height: 60px;
  padding: 10px 12px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  line-height: 1.55;
  resize: vertical;
  field-sizing: content;
  max-height: 180px;
}
.entry-ai-card__text::placeholder { color: var(--ds-muted); }
.entry-ai-card__text:focus-visible { outline: none; border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.entry-ai-card__bar { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); min-width: 0; }
.entry-ai-card__spacer { flex: 1 1 auto; }
.entry-ai-card__hold {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  min-height: 32px;
  padding: 0 14px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-medium);
  cursor: pointer;
  user-select: none;
  touch-action: none;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-ai-card__hold:hover { background: var(--ds-hover); }
.entry-ai-card__hold[data-state='recording'] { border-color: var(--ds-danger); background: var(--ds-danger-bg); color: var(--ds-danger); }
.entry-ai-card__go :deep(svg), .entry-ai-card__bar :deep(.ui-button svg) { flex: none; }
.entry-ai-card__files { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; min-width: 0; }
.entry-ai-card__file {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 200px;
  height: 32px;
  padding: 0 4px 0 3px;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-secondary);
  font-size: var(--ds-fs-tag);
}
.entry-ai-card__file img { width: 26px; height: 26px; border-radius: 5px; object-fit: cover; }
.entry-ai-card__file > svg { margin-left: 4px; }
.entry-ai-card__file-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.entry-ai-card__file :deep(.ui-icon-button) { width: 22px; height: 22px; min-width: 22px; }
.entry-ai-card__file-note { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.entry-ai-card__counts { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-4); padding-top: var(--ds-space-2); border-top: 1px solid var(--ds-line); color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
.entry-ai-card__counts span { display: inline-flex; align-items: center; gap: 6px; }
.entry-ai-card__counts :deep(.ui-icon-button) { margin-left: auto; width: 24px; height: 24px; min-width: 24px; }
.entry-dot { display: inline-block; width: 8px; height: 8px; border-radius: 50%; }
.entry-dot--green { background: var(--ds-success); }
.entry-dot--yellow { background: var(--ds-warn); }
.entry-dot--red { background: var(--ds-danger); }
.entry-ai-card__drop {
  position: absolute;
  inset: 0;
  display: flex;
  align-items: center;
  justify-content: center;
  gap: 8px;
  border-radius: var(--ds-radius-card);
  background: color-mix(in oklch, var(--ds-card) 86%, transparent);
  color: var(--ds-text);
  font-size: var(--ds-fs-body);
  font-weight: var(--ds-weight-medium);
  pointer-events: none;
}
</style>
