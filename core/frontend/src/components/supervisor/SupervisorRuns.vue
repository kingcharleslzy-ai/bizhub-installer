<script setup lang="ts">
// 唯一总管窗口的“在办”：本人交给总管团队在后台办的事（进行中、已完成），点“对话”回到对话流。
import UiTag from '@/components/ui/UiTag.vue'
import type { TagMeaning } from '@/components/ui/tagMeaning'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import { useSupervisorStore } from '@/composables/useSupervisorStore'

const store = useSupervisorStore()
const { runs, runsState } = store

const STATUS: Record<string, { text: string; meaning: TagMeaning }> = {
  PENDING: { text: '排队中', meaning: 'info' },
  RUNNING: { text: '进行中', meaning: 'plan' },
  COMPLETED: { text: '已完成', meaning: 'done' },
  ERROR: { text: '没办成', meaning: 'error' },
  CANCELLED: { text: '已取消', meaning: 'info' },
  PAUSED: { text: '已暂停', meaning: 'notice' },
}
const statusOf = (raw: string) => STATUS[String(raw || '').toUpperCase()] || { text: '已记录', meaning: 'info' as TagMeaning }

const MINUTE = new Intl.DateTimeFormat('zh-CN', {
  timeZone: BEIJING_TIME_ZONE, year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23',
})
// 北京时间“月-日 时:分”，不是今年的带年份（全站日期口径）。
function when(value: unknown) {
  if (value === null || value === undefined || value === '') return ''
  const numeric = Number(value)
  const date = Number.isFinite(numeric) ? new Date(numeric < 1e12 ? numeric * 1000 : numeric) : new Date(String(value))
  if (Number.isNaN(date.getTime())) return ''
  const part = Object.fromEntries(MINUTE.formatToParts(date).map((item) => [item.type, item.value]))
  const thisYear = Object.fromEntries(MINUTE.formatToParts(new Date()).map((item) => [item.type, item.value])).year
  return `${part.year === thisYear ? '' : `${part.year}-`}${part.month}-${part.day} ${part.hour}:${part.minute}`
}
// 结果正文只取前面一段纯文字，全文在对话里。
const plain = (text: string) => text.replace(/[#*_`>|]/g, '').replace(/\s+/g, ' ').trim()
</script>

<template>
  <div class="sv-runs">
    <p v-if="runsState === 'loading' && !runs.length" class="sv-runs__muted">正在读取…</p>
    <p v-else-if="runsState === 'error'" class="sv-runs__muted">
      在办的事暂时没读到。<button type="button" class="sv-runs__link" @click="store.loadRuns()">再读一次</button>
    </p>
    <p v-else-if="!runs.length" class="sv-runs__muted">现在没有在办的事。</p>
    <ul v-if="runs.length" class="sv-runs__list">
      <li v-for="run in runs" :key="run.run_id" class="sv-runs__item">
        <div class="sv-runs__head">
          <UiTag :meaning="statusOf(run.status).meaning">{{ statusOf(run.status).text }}</UiTag>
          <time class="sv-runs__time">{{ when(run.created_at) }}</time>
        </div>
        <strong class="sv-runs__title">{{ run.input || '交给总管的事' }}</strong>
        <p v-if="run.content" class="sv-runs__text">{{ plain(run.content) }}</p>
      </li>
    </ul>
  </div>
</template>

<style scoped>
.sv-runs { display: grid; gap: var(--ds-space-2); min-width: 0; }
.sv-runs__muted { margin: 0; padding: var(--ds-space-4) 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }
.sv-runs__link { margin-left: 4px; padding: 0; border: 0; background: none; color: var(--ds-link); font: inherit; text-decoration: underline; cursor: pointer; }
.sv-runs__list { display: grid; gap: 0; margin: 0; padding: 0; list-style: none; }
.sv-runs__item { display: grid; gap: 4px; min-width: 0; padding: var(--ds-space-3) 0; border-bottom: 1px solid var(--ds-line); }
.sv-runs__item:last-child { border-bottom: 0; }
.sv-runs__head { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-2); }
.sv-runs__time { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-variant-numeric: tabular-nums; }
.sv-runs__title { font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); overflow-wrap: anywhere; }
.sv-runs__text {
  display: -webkit-box; margin: 0; overflow: hidden; -webkit-box-orient: vertical; -webkit-line-clamp: 2;
  color: var(--ds-secondary); font-size: var(--ds-fs-caption); overflow-wrap: anywhere;
}
</style>
