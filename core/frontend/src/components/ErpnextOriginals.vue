<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { call } from 'frappe-ui'
import { ATTACHMENT_TAG_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import EvidenceViewer from '@bizhub-shared/components/EvidenceViewer.vue'
import type { BusinessEvidenceItem } from '@bizhub-shared/types/business-detail'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { writeReady } from '../erpnext/write/gate'
import UiButton from './ui/UiButton.vue'
import { privacyLocked } from '@/privacyMask'
import { erpnextFileLoader, fileHref, fileTags, thumbHref, useOriginalEvidence, withAttachmentTitles, type useDocumentFiles, type DocumentFileView, type OriginalDocument } from '../erpnext/documents'

const props = withDefaults(defineProps<{
  doctype: string; name: string; view?: DocumentFileView; label?: string; showEmpty?: boolean; sourcePrefix?: string
  source?: OriginalDocument['source']; related?: OriginalDocument[]
  files?: ReturnType<typeof useDocumentFiles>
  onlyTags?: readonly string[]; imagesOnly?: boolean; emptyText?: string
  /** 按标签筛完一张都没有时，改看这几张单据（含其来源消息）上的图片，并在上方写明 fallbackNote。 */
  fallback?: OriginalDocument[]; fallbackNote?: string; note?: string
  /** 强制只读（如总管对话气泡原地看原图，隐藏分类标签下拉写口）。 */
  readonly?: boolean
}>(), { view: 'photos' })
const originals = useOriginalEvidence(props, () => props.related ?? [], props)
const ready = computed(() => originals.reads.value.every((read) => !read.error && !read.loading))
const label = computed(() => props.label ?? (props.view === 'photos' ? '原图和原件' : '原件'))
const links = computed(() => originals.files.value.flatMap((file) => {
  const href = fileHref(file) || (/^\/[^/\\]|^https?:\/\//i.test(file.file_url) ? file.file_url : '')
  return href ? [{ ...file, href }] : []
}))
const evidence = computed<(BusinessEvidenceItem & { tag?: string })[]>(() =>
  withAttachmentTitles(links.value).map((file) => ({
    key: file.name, title: file.title, alt: file.title, previewSource: thumbHref(file), originalSource: file.href,
    tag: fileTags(file).find(tag => props.onlyTags?.includes(tag)) ?? fileTags(file)[0],
  })),
)
const fallbackDocs = computed(() => (ready.value && !evidence.value.length ? props.fallback ?? [] : []))
const index = ref<number | null>(null)
const saving = ref('')
const saveError = ref('')
function openOriginal(i: number) {
  if (privacyLocked.value) return
  index.value = i
}
watch(privacyLocked, (locked) => {
  if (locked) index.value = null
})
async function changeTag(file: (typeof evidence.value)[number], event: Event) {
  const select = event.target as HTMLSelectElement
  const newTag = select.value
  if (!newTag || newTag === file.tag) return
  saving.value = file.key
  saveError.value = ''
  try {
    await call('bizhub_erp.files.set_attachment_classification', { file: file.key, tags: [newTag] })
    await Promise.all(originals.fileReads.value.filter(read => read.data?.some(row => row.name === file.key))
      .map(read => read.reload()))
  } catch {
    select.value = file.tag || ''
    saveError.value = '附件标签没保存，请重试。'
  } finally {
    saving.value = ''
  }
}
</script>

<template>
  <ReadBlock :reads="originals.reads.value" :label="label" />
    <section v-if="view !== 'inventory' || evidence.length || showEmpty"
      :class="{ 'inventory-detail-section': view === 'inventory', 'purchase-detail-section': view === 'procurement' }">
      <h3 v-if="view !== 'photos' && view !== 'customer'">{{ view === 'inventory' ? '原图和原件' : label }}</h3>
      <p v-if="note && evidence.length" class="originals-note">{{ note }}</p>
      <p v-if="privacyLocked && evidence.length" class="originals-privacy-note">隐私模式已隐藏原件图片</p>
      <ul v-if="evidence.length" class="originals">
        <li v-for="(file, i) in evidence" :key="file.key">
          <button v-if="file.previewSource" type="button" class="original-photo" data-sensitive="media"
            :title="privacyLocked ? '隐私模式已隐藏原件图片' : file.title" :aria-label="privacyLocked ? '隐私模式已隐藏原件图片' : file.title" @click="openOriginal(i)">
            <img :src="file.previewSource" :alt="file.title" loading="lazy" decoding="async" />
          </button>
          <button v-else type="button" class="original-doc" data-sensitive="media" :title="privacyLocked ? '隐私模式已隐藏原件' : file.title" @click="openOriginal(i)">{{ file.title }}</button>
          <select v-if="writeReady && !props.readonly" class="original-tag" aria-label="附件分类标签" :value="file.tag || ''"
            :disabled="Boolean(saving)" @change="changeTag(file, $event)">
            <option v-if="!file.tag" value="" disabled>分类</option>
            <option v-else-if="!ATTACHMENT_TAG_CONFIG.options.includes(file.tag)" :value="file.tag">{{ file.tag }}</option>
            <option v-for="tag in ATTACHMENT_TAG_CONFIG.options" :key="tag" :value="tag">{{ tag }}</option>
          </select>
          <span v-else-if="file.tag" class="original-tag">{{ file.tag }}</span>
        </li>
      </ul>
      <ErpnextOriginals v-else-if="fallbackDocs.length" :key="fallbackDocs.map((doc) => `${doc.doctype}:${doc.name}`).join('|')"
        :doctype="fallbackDocs[0]!.doctype" :name="fallbackDocs[0]!.name" :related="fallbackDocs.slice(1)" :label="label"
        :note="fallbackNote" :empty-text="emptyText" :show-empty="showEmpty" :images-only="imagesOnly" :readonly="props.readonly" />
      <p v-else-if="ready && (showEmpty || view === 'sales' || view === 'procurement')">{{ emptyText || '没有挂接原图或原件。' }}</p>
      <p v-if="saveError" role="alert">{{ saveError }}</p>
      <UiButton v-for="read in originals.fileReads.value.filter((read) => Boolean(read.data?.length) && !read.error && read.hasNextPage)"
        :key="originals.fileReads.value.indexOf(read)" :disabled="read.loading" @click="read.next()">加载更多原件</UiButton>
    </section>
  <EvidenceViewer v-if="index !== null && !privacyLocked" :visible="true" :items="evidence" :loader="erpnextFileLoader" :start-index="index"
    :title="evidence[index]?.previewSource ? '原图' : '原件'" @close="index = null" />
</template>

<style scoped>
.originals { display: flex; gap: var(--ds-space-2); flex-wrap: wrap; margin: 0; padding: 0; list-style: none; overflow-wrap: anywhere; }
.original-photo {
  display: block;
  width: 72px;
  height: 72px;
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card-soft);
  cursor: zoom-in;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out);
}
.original-photo:hover, .original-photo:focus-visible { border-color: var(--ds-line-strong); }
.original-photo img { display: block; width: 100%; height: 100%; object-fit: cover; }
.original-doc { display: inline-flex; align-items: center; max-width: 100%; min-height: 32px; padding: 4px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card-soft); color: var(--ds-link); font: inherit; font-size: var(--ds-fs-caption); text-align: left; overflow-wrap: anywhere; cursor: pointer; }
.original-doc:hover, .original-doc:focus-visible { border-color: var(--ds-link); }
.originals-note { margin: 0 0 var(--ds-space-2); color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
.originals-privacy-note { margin: 0 0 var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.original-tag { display: block; max-width: 100%; margin-top: var(--ds-space-1); font: inherit; font-size: 0.75rem; }
select.original-tag { border: 1px solid var(--ds-line); border-radius: var(--ds-radius); color: inherit; background: var(--ds-card-soft); }
</style>
