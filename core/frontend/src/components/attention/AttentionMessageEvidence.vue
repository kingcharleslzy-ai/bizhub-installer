<script setup lang="ts">
// 详情里的“原消息”证据卡：这件事是哪条群消息、邮件变成的，就把那条消息原样摆出来——谁发的、什么时候、正文、
// 消息里附的图（点开看大图，方便对单据上的数）。右上角“去消息页看上下文”到消息页点名那一条（?msg=）。
// 进来的可能只是群消息号、邮件号、群待审号（erpnext/attention.ts 的 messageSourceOf），先换算成往来记录再读（换算照消息页 useLinkedMessage）。
// 消息正文不在本机留存，读法照 erpnext/messages.ts：每次现读。
import { computed, ref, watch } from 'vue'
import EvidenceViewer from '@bizhub-shared/components/EvidenceViewer.vue'
import type { BusinessEvidenceItem } from '@bizhub-shared/types/business-detail'
import UiButton from '@/components/ui/UiButton.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import type { MessageSource } from '@/erpnext/attention'
import { erpnextFileLoader, fileHref, thumbHref, useDocumentFiles, withAttachmentTitles } from '@/erpnext/documents'
import { isMail, linkedDocuments, textLines, useLinkedMessage, useMessageDoc } from '@/erpnext/messages'
import { privacyLocked } from '@/privacyMask'

const props = defineProps<{ source: MessageSource }>()
const emit = defineEmits<{ documents: [docs: ReturnType<typeof linkedDocuments>] }>()
const name = 'name' in props.source ? props.source.name : ''

// 只有号的：先换算成往来记录名，换到了再用名字重新摆这张卡（下面的自引用）。
const linked = name ? null : useLinkedMessage({
  messageId: 'messageId' in props.source ? props.source.messageId : undefined,
  mailId: 'mailId' in props.source ? props.source.mailId : undefined,
  reviewId: 'reviewId' in props.source ? props.source.reviewId : undefined,
})
const resolved = computed(() => {
  const row = linked?.data?.[0] as { name: string; reference_name?: string | null } | undefined
  if (!row) return ''
  return 'reviewId' in props.source ? String(row.reference_name || '') : row.name
})

const doc = name ? useMessageDoc(name) : null
const files = name ? useDocumentFiles('Communication', name, 'photos') : null

const message = computed(() => doc?.doc || null)
if (doc) watch(message, (value) => emit('documents', linkedDocuments(value)), { immediate: true })
const sender = computed(() => String(message.value?.sender_full_name || message.value?.sender || '').replace(/\s*<[^>]*>\s*$/, '').trim())
const channel = computed(() => {
  if (!message.value) return ''
  if (isMail(message.value)) return '邮件'
  const subject = String(message.value.subject || '')
  return /@chatroom$/i.test(subject) ? '群消息' : subject || '群消息'
})
const when = computed(() => String(message.value?.communication_date || '').replace('T', ' ').slice(0, 16))
const lines = computed(() => textLines(message.value?.content))
// 正文长的先收着，点“展开全文”再看全部。
const LINE_LIMIT = 8
const expanded = ref(false)
const shownLines = computed(() => (expanded.value ? lines.value : lines.value.slice(0, LINE_LIMIT)))

const attachments = computed(() => withAttachmentTitles((files?.data || []).flatMap((file) => {
  const href = fileHref(file)
  return href ? [{ ...file, href, preview: thumbHref(file) }] : []
})))
const images = computed(() => attachments.value.filter((file) => file.preview))
const others = computed(() => attachments.value.filter((file) => !file.preview))
// 图在前、其它原件在后，都在页内弹窗里看：私有附件要带当前登录态读，甩给外部浏览器会被拦。
const evidence = computed<BusinessEvidenceItem[]>(() => [...images.value, ...others.value].map((file) => ({
  key: file.name, title: file.title, alt: file.title, previewSource: file.preview, originalSource: file.href,
})))
const viewing = ref<number | null>(null)
function openEvidence(i: number) {
  if (privacyLocked.value) return
  viewing.value = i
}
watch(privacyLocked, (locked) => {
  if (locked) viewing.value = null
})
const contextLink = computed(() => (name ? { path: '/messages/inbox', query: { msg: name } } : null))
</script>

<template>
  <AttentionMessageEvidence v-if="!name && resolved" :source="{ name: resolved }" @documents="emit('documents', $event)" />
  <ReadBlock v-else-if="!name && linked" :reads="linked" label="原消息">
    <p v-if="linked.data && !resolved" class="message-evidence__mute">原来那条消息没找到。</p>
  </ReadBlock>

  <section v-else-if="doc" class="message-evidence" aria-label="原消息">
    <header class="message-evidence__head">
      <p class="message-evidence__meta">
        <strong v-if="sender">{{ sender }}</strong>
        <span v-if="channel">{{ channel }}</span>
        <time v-if="when">{{ when }}</time>
      </p>
      <UiButton v-if="contextLink" :to="contextLink" class="message-evidence__context">去消息页看上下文</UiButton>
    </header>

    <ReadBlock :reads="doc" label="原消息">
      <div v-if="lines.length" class="message-evidence__body">
        <p v-for="(line, index) in shownLines" :key="index">{{ line }}</p>
        <UiButton v-if="lines.length > LINE_LIMIT" variant="link" @click="expanded = !expanded">
          {{ expanded ? '收起' : `展开全文（共 ${lines.length} 行）` }}
        </UiButton>
      </div>
      <p v-else-if="message" class="message-evidence__mute">这条消息没有文字。</p>
    </ReadBlock>

    <ReadBlock v-if="files" :reads="files" label="消息里的图">
      <ul v-if="images.length" class="message-evidence__photos" aria-label="消息里的图">
        <li v-for="(file, index) in images" :key="file.name">
          <button type="button" class="message-evidence__photo" data-sensitive="media" :title="privacyLocked ? '隐私模式已隐藏原件图片' : file.title" @click="openEvidence(index)">
            <img :src="file.preview" :alt="file.title" loading="lazy" decoding="async" />
          </button>
        </li>
      </ul>
      <ul v-if="others.length" class="message-evidence__files">
        <li v-for="(file, index) in others" :key="file.name">
          <button type="button" class="message-evidence__file" data-sensitive="media" :title="privacyLocked ? '隐私模式已隐藏原件' : file.title" @click="openEvidence(images.length + index)">{{ file.title }}</button>
        </li>
      </ul>
      <UiButton v-if="files.hasNextPage" variant="link" :disabled="files.loading" @click="files.next()">再看更多附件</UiButton>
    </ReadBlock>
  </section>

  <EvidenceViewer
    v-if="viewing !== null && !privacyLocked"
    :visible="true"
    :items="evidence"
    :loader="erpnextFileLoader"
    :start-index="viewing"
    :title="viewing < images.length ? '消息原图' : '消息原件'"
    @close="viewing = null"
  />
</template>

<style scoped>
.message-evidence {
  display: grid;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  min-width: 0;
}

.message-evidence__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ds-space-1) var(--ds-space-3);
}

.message-evidence__meta {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--ds-space-1) var(--ds-space-2);
  margin: 0;
  min-width: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.message-evidence__meta strong {
  color: var(--ds-text);
  font-size: var(--ds-fs-body);
  font-weight: var(--ds-weight-medium);
}

.message-evidence__meta time {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.message-evidence__context {
  font-size: var(--ds-fs-caption);
}

/* 正文照原样分行，左边一道浅线表示“这是原话”。 */
.message-evidence__body {
  display: grid;
  gap: 2px;
  padding-left: var(--ds-space-3);
  border-left: 2px solid var(--ds-line-strong);
  font-size: var(--ds-fs-body);
}

.message-evidence__body p {
  margin: 0;
  white-space: pre-wrap;
  overflow-wrap: anywhere;
}

.message-evidence__body :deep(.ui-button) {
  justify-self: start;
  margin-top: var(--ds-space-1);
}

.message-evidence__photos {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(min(100%, 112px), 1fr));
  gap: var(--ds-space-2);
  margin: 0;
  padding: 0;
  list-style: none;
}

.message-evidence__photo {
  display: block;
  width: 100%;
  aspect-ratio: 1;
  padding: 0;
  overflow: hidden;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card-soft);
  cursor: zoom-in;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out);
}

.message-evidence__photo:hover,
.message-evidence__photo:focus-visible {
  border-color: var(--ds-line-strong);
}

.message-evidence__photo img {
  display: block;
  width: 100%;
  height: 100%;
  object-fit: contain;
}

.message-evidence__files {
  display: grid;
  gap: 2px;
  margin: 0;
  padding: 0;
  list-style: none;
  font-size: var(--ds-fs-caption);
  overflow-wrap: anywhere;
}

.message-evidence__file {
  min-height: 32px;
  padding: 4px 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card-soft);
  color: var(--ds-link);
  font: inherit;
  text-align: left;
  overflow-wrap: anywhere;
  cursor: pointer;
}

.message-evidence__file:hover,
.message-evidence__file:focus-visible {
  border-color: var(--ds-link);
}

.message-evidence__mute {
  margin: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}
</style>
