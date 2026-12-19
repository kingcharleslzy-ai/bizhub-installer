<script setup lang="ts">
import { computed, ref } from 'vue'
import { Alert, SettingsBody, SettingsHeader, Switch } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { requestCardAction } from '../../composables/useCardActions'
import { liveRead, setConnectorSwitch, uploadOfficeDropFiles } from '../../api'
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import type { TagMeaning } from '../ui/tagMeaning'
import { actorDisplayName } from '../../utils/businessText'

type ConnectorItem = {
  key: string; label: string; always_on?: boolean; unconfigured?: boolean; enabled: boolean; confirm_reopen?: boolean
  status_zh: string; meaning: TagMeaning; last_success_at?: string | null; last_activity_at?: string | null; last_run_at?: string | null
  note_zh?: string; on_note_zh?: string; off_note_zh?: string
}

const props = defineProps<{ readOnly?: boolean }>()
const statusRead = liveRead('/api/ops/external-sync/status')
const statusRes = useReadResource({ key: () => statusRead.key, fetcher: statusRead.fetcher, readOptions: { versioned: false }, background: true })
const hub = computed(() => statusRes.data.value?.data?.connector_hub ?? null)
const sections = computed(() => (hub.value ? [
  { key: 'inbound', title: '收件与文件插座', items: (hub.value.inbound || []) as ConnectorItem[] },
  { key: 'outbound', title: '通知与主动外发', items: (hub.value.outbound || []) as ConnectorItem[] },
  { key: 'external', title: '外部数据采集', items: (hub.value.external_packs || []) as ConnectorItem[] },
].filter(sec => sec.items.length > 0) : []))
const officeEnabled = computed(() => Boolean(hub.value?.inbound?.find((i: ConnectorItem) => i.key === 'office_folder_sync')?.enabled))

const busyKey = ref('')
const dropping = ref(false)
const dragging = ref(false)
const feedback = ref<{ tone: 'red' | 'green'; text: string } | null>(null)
const fileInput = ref<HTMLInputElement | null>(null)
const folderInput = ref<HTMLInputElement | null>(null)

function timeText(v?: string | null) {
  const d = v ? new Date(v) : null
  return !d || Number.isNaN(d.getTime()) ? '' : d.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
function rowMeta(item: ConnectorItem) {
  const run = item.last_success_at ? `上次成功 ${timeText(item.last_success_at)}`
    : item.last_run_at ? `上次采集 ${timeText(item.last_run_at)}` : ''
  const activity = item.last_activity_at ? `最近活动 ${timeText(item.last_activity_at)}` : ''
  return [item.note_zh, run, activity].filter(Boolean).join(' · ')
}
async function toggle(item: ConnectorItem, enabled: boolean) {
  if (props.readOnly || item.always_on || busyKey.value || item.enabled === enabled) return
  feedback.value = null
  const description = (enabled ? item.on_note_zh : item.off_note_zh)
    || (enabled && item.confirm_reopen ? `重新打开「${item.label}」须经企业所有者本人确认。` : `确认${enabled ? '开启' : '关闭'}「${item.label}」吗？`)
  await requestCardAction({
    title: `${enabled ? '开启' : '关闭'}${item.label}`, description, fields: [], confirmLabel: enabled ? '确认开启' : '确认关闭',
    run: async () => {
      busyKey.value = item.key
      try { await setConnectorSwitch({ key: item.key, enabled }); await statusRes.refresh() }
      catch { feedback.value = { tone: 'red', text: '连接器开关保存失败，请重试' } }
      finally { busyKey.value = '' }
    },
  })
}
function downloadStignore() {
  const text = String(hub.value?.stignore_template || '').trim()
  if (!text) return
  const url = URL.createObjectURL(new Blob([`${text}\n`], { type: 'text/plain;charset=utf-8' }))
  Object.assign(document.createElement('a'), { href: url, download: '.stignore' }).click()
  URL.revokeObjectURL(url)
}
async function sendFiles(list: FileList | File[] | null | undefined) {
  const files = list ? Array.from(list).filter(f => f.size > 0) : []
  if (props.readOnly || dropping.value || !files.length) return
  if (files.length > 32) {
    feedback.value = { tone: 'red', text: `已选 ${files.length} 份，每批最多 32 份。请分批选择，本次未投递。` }
    return
  }
  feedback.value = null; dropping.value = true
  try {
    const res = await uploadOfficeDropFiles(files)
    const text = `已选 ${files.length} 份，收到 ${res.received} 份，已处理 ${res.processed} 份`
    feedback.value = { tone: res.failed || res.received !== files.length ? 'red' : 'green', text: res.failed ? `${text}，失败 ${res.failed} 份` : text }
    await statusRes.refresh()
  } catch (err: any) {
    feedback.value = { tone: 'red', text: String(err?.response?.data?.detail || '文件投递失败，请重试') }
  } finally {
    dropping.value = false
    if (fileInput.value) fileInput.value.value = ''
    if (folderInput.value) folderInput.value.value = ''
  }
}
</script>

<template>
  <SettingsHeader title="连接器中心" class="settings-heading" />
  <SettingsBody class="settings-body">
    <p v-if="statusRes.initialLoading.value && !hub" class="hub-muted" role="status">正在读取连接器状态…</p>
    <div v-else-if="!hub" class="hub-error">
      <Alert title="连接器状态读取失败，请重试" theme="red" role="alert" />
      <UiButton @click="statusRes.refresh">重试</UiButton>
    </div>
    <div v-else class="hub-stack">
      <Alert v-if="feedback" :title="feedback.text" :theme="feedback.tone" role="status" />
      <section v-for="sec in sections" :key="sec.key" class="hub-section">
        <h3 class="hub-section__title">{{ sec.title }}</h3>
        <div v-for="item in sec.items" :key="item.key" class="hub-row">
          <div class="hub-row__main">
            <div class="hub-row__head">
              <span class="hub-row__label">{{ item.label }}</span>
              <UiTag :meaning="item.meaning">{{ item.status_zh }}</UiTag>
            </div>
            <p v-if="rowMeta(item)" class="hub-row__meta">{{ busyKey === item.key ? '保存中…' : rowMeta(item) }}</p>
          </div>
          <span v-if="item.always_on" class="hub-muted hub-badge">常开底座</span>
          <Switch v-else :model-value="item.enabled" :aria-label="item.label" :disabled="readOnly || Boolean(item.unconfigured) || Boolean(busyKey)" @update:model-value="toggle(item, $event)" />
        </div>
        <div v-if="sec.key === 'inbound'" class="hub-drop" :class="{ 'hub-drop--active': dragging }" @dragover.prevent="!readOnly && officeEnabled && (dragging = true)" @dragleave.prevent="dragging = false" @drop.prevent="dragging = false; sendFiles($event.dataTransfer?.files)">
          <UiButton @click="downloadStignore">下载同步忽略清单</UiButton>
          <UiButton :disabled="readOnly || dropping || !officeEnabled" @click="fileInput?.click()">{{ dropping ? '正在投递…' : '选择文件投递' }}</UiButton>
          <UiButton :disabled="readOnly || dropping || !officeEnabled" @click="folderInput?.click()">选择文件夹投递</UiButton>
          <input ref="fileInput" type="file" multiple hidden @change="sendFiles(($event.target as HTMLInputElement).files)" />
          <input ref="folderInput" type="file" webkitdirectory multiple hidden @change="sendFiles(($event.target as HTMLInputElement).files)" />
        </div>
      </section>
      <p v-if="hub.updated_by && hub.updated_at" class="hub-muted">最近由 {{ actorDisplayName(hub.updated_by) }} 于 {{ timeText(hub.updated_at) }} 修改</p>
    </div>
  </SettingsBody>
</template>

<style scoped>
.hub-stack { display: grid; gap: var(--ds-space-4); }
.hub-error { display: grid; justify-items: start; gap: var(--ds-space-2); }
.hub-section { display: grid; }
.hub-section + .hub-section { padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.hub-section__title { margin: 0 0 var(--ds-space-2); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.hub-row { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); padding: var(--ds-space-3) 0; border-bottom: 1px solid var(--ds-line); }
.hub-row:last-child { border-bottom: 0; }
.hub-row__main { min-width: 0; display: grid; gap: var(--ds-space-1); }
.hub-row__head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.hub-row__label { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); color: var(--ds-text); }
.hub-row__meta, .hub-muted { margin: 0; font-size: var(--ds-fs-caption); color: var(--ds-muted); overflow-wrap: anywhere; }
.hub-badge { flex-shrink: 0; white-space: nowrap; }
.hub-drop { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); margin-top: var(--ds-space-3); padding: var(--ds-space-3); border: 1px dashed var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-surface); }
.hub-drop--active { border-color: var(--ds-accent); background: var(--ds-hover); }
</style>
