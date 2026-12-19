<script setup lang="ts">
// 总管室里的“读单员、值班台各干到哪”：取自运行时心跳和用量账（不是 ERPNext 单据），打开总管室时读一次。
// 读不到写“读不到”、没登记写“未登记”，不写成 0；心跳超过十分钟没更新只标“没更新”，照样露上次时间。
// 暂停/恢复值班走待办统一处理口（先预览后果、本人点确认再执行，服务端重核版本），三方合议 12-12 第 6.3 节。
import { computed, onMounted, ref } from 'vue'
import { toast } from 'frappe-ui'
import { parseServerTime } from '@bizhub-shared/snapshotFreshness'
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import { applyWorkItemAction, getAgentTeamBoard, previewWorkItemAction, type TeamBoard, type TeamJob } from '@/api'

const props = defineProps<{ canEdit: boolean; when: (date: Date | null) => string }>()
const DUTY_CONTROL_KEY = 'control:duty-desk'

const board = ref<TeamBoard | null>(null)
const failed = ref('')
const loading = ref(false)
async function load() {
  loading.value = true
  try {
    board.value = await getAgentTeamBoard()
    failed.value = ''
  } catch (error) {
    failed.value = error instanceof Error ? error.message : '没读到'
  } finally {
    loading.value = false
  }
}
onMounted(load)

const jobs = computed(() => board.value?.jobs || [])
const at = (value: string | null) => props.when(parseServerTime(value))
const count = (value: number | null | undefined) => (value == null ? '读不到' : String(value))
function usageText(job: TeamJob) {
  if (job.usage_today == null) return '读不到'
  return job.limit == null ? `${job.usage_today} 次` : `${job.usage_today} / ${job.limit} 次`
}

// 暂停/恢复：先预览，看清会怎样再确认。
const control = ref<{ action: 'pause_duty' | 'resume_duty'; note: string; preview: { preview_hash: string; changes: Array<{ label: string; before: string; after: string }> } | null } | null>(null)
const busy = ref(false)
function start(action: 'pause_duty' | 'resume_duty') {
  control.value = { action, note: '', preview: null }
}
function errorText(error: any, fallback: string) {
  return error?.response?.data?.detail?.message || error?.response?.data?.detail || error?.message || fallback
}
async function preview() {
  const current = control.value
  if (!current || busy.value) return
  if (current.action === 'pause_duty' && !current.note.trim()) return
  busy.value = true
  try {
    const response = await previewWorkItemAction({ item_key: DUTY_CONTROL_KEY, action_id: current.action, note: current.note.trim() || null })
    current.preview = response.data
  } catch (error) {
    toast.error(errorText(error, '预览没出来，请刷新后再试'))
  } finally {
    busy.value = false
  }
}
async function confirm() {
  const current = control.value
  if (!current?.preview || busy.value) return
  busy.value = true
  try {
    const applied = await applyWorkItemAction({
      item_key: DUTY_CONTROL_KEY, action_id: current.action, note: current.note.trim() || null,
      expected_preview_hash: current.preview.preview_hash,
    })
    if (applied.data?.status !== 'applied') throw new Error('没办成，状态没变')
    toast.success(current.action === 'pause_duty' ? '值班台已暂停领新件' : '值班台已恢复')
    control.value = null
    await load()
  } catch (error) {
    toast.error(errorText(error, '没办成，请刷新后再试'))
    control.value = null
    await load()
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <section v-if="!board?.hidden" class="team-board" aria-label="读单和值班">
    <h3>读单和值班<small v-if="board?.as_of">{{ at(board.as_of) }}</small>
      <UiButton class="team-board__more" variant="link" :disabled="loading" @click="load">刷新</UiButton></h3>
    <p v-if="failed" class="team-board__error" role="alert">没读到：{{ failed }}</p>
    <p v-else-if="!board" class="team-board__muted">正在读取</p>
    <ul v-else class="team-board__rows">
      <li v-for="job in jobs" :key="job.job">
        <div class="team-board__head">
          <strong>{{ job.label }}</strong>
          <UiTag v-if="job.blocked_reason" :meaning="job.blocked_reason === '尚无回报' ? 'info' : 'notice'" quiet>{{ job.blocked_reason }}</UiTag>
          <UiTag v-else-if="job.stale" meaning="notice" quiet>没更新</UiTag>
          <UiTag v-else-if="job.active_item" meaning="plan" quiet>在办</UiTag>
        </div>
        <dl class="team-board__facts">
          <div><dt>上次办成</dt><dd>{{ job.last_success_at ? at(job.last_success_at) : '尚无回报' }}</dd></div>
          <div><dt>{{ job.job === 'reader' ? '待读' : '在办' }}</dt><dd>{{ count(job.open_count) }}</dd></div>
          <div><dt>今天请求</dt><dd>{{ usageText(job) }}</dd></div>
        </dl>
        <p v-if="job.observed_at && job.stale" class="team-board__muted">最后一次回报 {{ at(job.observed_at) }}</p>
        <div v-if="canEdit && job.job === 'duty_desk' && job.control_state" class="team-board__actions">
          <UiButton v-if="job.control_state === 'running'" variant="link" :disabled="busy" @click="start('pause_duty')">暂停领新件</UiButton>
          <UiButton v-else variant="link" :disabled="busy" @click="start('resume_duty')">恢复值班</UiButton>
        </div>
      </li>
    </ul>
    <p v-if="board?.unreadable?.length" class="team-board__muted">读不到：{{ board.unreadable.join('、') }}</p>
    <div v-if="control" class="team-board__confirm" role="group" aria-label="确认">
      <label v-if="control.action === 'pause_duty' && !control.preview">
        <span>暂停原因</span>
        <input v-model="control.note" maxlength="200" />
      </label>
      <ul v-if="control.preview" class="team-board__changes">
        <li v-for="change in control.preview.changes" :key="change.label">{{ change.label }}：{{ change.before }} → <b>{{ change.after }}</b></li>
      </ul>
      <div class="team-board__actions">
        <UiButton v-if="!control.preview" variant="primary" :disabled="busy || (control.action === 'pause_duty' && !control.note.trim())" @click="preview">看看会怎样</UiButton>
        <UiButton v-else variant="primary" :disabled="busy" @click="confirm">{{ busy ? '正在办…' : '确认' }}</UiButton>
        <UiButton variant="link" :disabled="busy" @click="control = null">取消</UiButton>
      </div>
    </div>
  </section>
</template>

<style scoped>
.team-board { display: grid; gap: var(--ds-space-2); min-width: 0; }
.team-board h3 { display: flex; align-items: baseline; gap: var(--ds-space-2); margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.team-board h3 small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.team-board__more { margin-left: auto; font-weight: var(--ds-weight-regular); }
.team-board__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.team-board__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.team-board__rows { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.team-board__rows > li { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); }
.team-board__head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.team-board__head strong { font-weight: var(--ds-weight-medium); }
.team-board__facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--ds-space-2); margin: 0; }
.team-board__facts div { display: grid; gap: 2px; min-width: 0; }
.team-board__facts dt { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.team-board__facts dd { margin: 0; font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.team-board__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.team-board__confirm { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.team-board__confirm label { display: grid; grid-template-columns: 5em minmax(0, 1fr); align-items: center; gap: var(--ds-space-3); }
.team-board__confirm label span { color: var(--ds-secondary); }
.team-board__confirm input { min-height: 34px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
.team-board__changes { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; font-size: var(--ds-fs-caption); color: var(--ds-secondary); }
</style>
