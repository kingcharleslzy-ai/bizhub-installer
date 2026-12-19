<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { FileViewer, type FileViewerOptions } from '@file-viewer/vue3'
import { pdfRenderer } from '@file-viewer/renderer-pdf'
import { wordRenderer } from '@file-viewer/renderer-word'
import { spreadsheetRenderer } from '@file-viewer/renderer-spreadsheet'
import { previewFilename, titleExtension } from '../documentFile'

const props = defineProps<{ blob: Blob; title?: string; mimeType: string }>()
const filename = computed(() => previewFilename(props.title || '原始资料', props.mimeType))
const extension = computed(() => titleExtension(filename.value))
// 装上的渲染器（PDF、Word、表格）加内置图片能认的格式；其它交给纯文本或“保存原件”。
const RENDERED = new Set(['pdf', 'doc', 'docx', 'dot', 'odt', 'xls', 'xlsx', 'xlsm', 'xlsb', 'csv', 'tsv', 'ods',
  'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp', 'svg', 'tif', 'tiff'])
const TEXT = new Set(['txt', 'md', 'log'])
const kind = computed(() => {
  const type = props.mimeType.split(';')[0]?.trim().toLowerCase() || ''
  if (RENDERED.has(extension.value) || type.startsWith('image/')) return 'viewer'
  if (TEXT.has(extension.value) || type === 'text/plain' || type === 'text/markdown') return 'text'
  return 'unsupported'
})
const file = computed(() => new File([props.blob], filename.value, { type: props.mimeType }))
const text = ref('')
watch(() => [props.blob, kind.value] as const, async ([blob, current]) => {
  text.value = ''
  if (current !== 'text') return
  const bytes = await blob.arrayBuffer()
  // 先按 UTF-8 严格解，坏字节就按 GB18030 解，老记事本存的中文不乱码。
  try {
    text.value = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    text.value = new TextDecoder('gb18030').decode(bytes)
  }
}, { immediate: true })
const options: FileViewerOptions = {
  theme: 'light',
  locale: 'zh-CN',
  builtinRenderers: 'lite',
  rendererMode: 'extend',
  autoRenderers: false,
  // The packaged renderers narrow the host to the DIV created by FileViewer.
  renderers: [pdfRenderer, wordRenderer, spreadsheetRenderer] as unknown as FileViewerOptions['renderers'],
  pdf: { assetBaseUrl: import.meta.env.BASE_URL },
  spreadsheet: { workerUrl: `${import.meta.env.BASE_URL}vendor/xlsx/sheet.worker.js` },
  ai: false,
}
</script>

<template>
  <FileViewer v-if="kind === 'viewer'" class="document-preview" :file="file" :options="options" />
  <pre v-else-if="kind === 'text'" class="document-preview document-preview--text">{{ text }}</pre>
  <div v-else class="document-preview document-preview--unsupported">
    <strong>{{ filename }}</strong>
    <span>这种格式不能直接预览，点下方“保存原件”存到本机后打开。</span>
  </div>
</template>

<style scoped>
.document-preview { width: 100%; height: 100%; min-height: 0; background: #fff; }
.document-preview--text { box-sizing: border-box; margin: 0; padding: 16px 20px; overflow: auto; color: #23352c;
  font: 13px/1.6 ui-monospace, SFMono-Regular, Menlo, 'PingFang SC', monospace; white-space: pre-wrap; overflow-wrap: anywhere; }
.document-preview--unsupported { display: grid; place-content: center; gap: 8px; padding: 24px; color: #4b5a52;
  font-size: 13px; text-align: center; overflow-wrap: anywhere; }
</style>
