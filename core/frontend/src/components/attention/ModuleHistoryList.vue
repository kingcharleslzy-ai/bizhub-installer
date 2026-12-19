<script setup lang="ts">
// 模块历史异常列表（?history=<模块>）：读统一异常清单里已结束的记录，分页看原因与消除依据。
// 各模块页（销售、采购、库存、运行预警……）和大屏共用这一份。
import { computed, ref, watch } from 'vue'
import { RouterLink, useRoute } from 'vue-router'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { cleanRowText } from '@bizhub-shared/presentationText'
import { snapshotDateTime } from '@bizhub-shared/snapshotFreshness'
import { moduleHistoryOf } from './moduleHistory'
import { liveRead } from '../../api'

const route = useRoute()
const historyModule = computed(() => moduleHistoryOf(route.query.history))
type HistoryItem = {
  id: number; title: string; fact_text: string; anomaly_reason: string
  resolution_reason: string; lifecycle_label: string
  first_seen_at: string | null; resolved_at: string | null
  observation_key?: string
  subject_items?: Array<{
    subject_ref?: string; subject_label?: string; original_reason?: string
    reason_source?: string; reason_observed_at?: string; reason_business_date?: string
    lifecycle_status?: string; lifecycle_label?: string; can_restore?: boolean
    latest_formal_progress?: { status?: string; label?: string; observed_at?: string; evidence_refs?: string[] }
  }>
}
type HistorySubjectRow = HistoryItem & { key: string; subject_label: string; reason_label: string; reason_observed_at: string | null; anomaly_reason: string; resolution_reason: string; lifecycle_label: string; resolved_at: string | null }
const offset = ref(0)
const pageSize = 25
// 走统一读缓存：同一模块同一页再进直接显示，业务版本变了后台换新；换模块或翻页换一份资源。
const historyRead = computed(() => (historyModule.value
  ? liveRead('/api/dashboard/retained-anomalies', { module: historyModule.value.module, history: true, offset: offset.value, limit: pageSize + 1 })
  : null))
const history = useReadResource<HistoryItem[]>({
  key: () => historyRead.value?.key ?? null,
  fetcher: async () => {
    const { data } = await historyRead.value!.fetcher()
    if (!Array.isArray(data)) throw new Error('invalid history response')
    return data
  },
})
const rows = computed<HistoryItem[]>(() => (history.data.value || []).slice(0, pageSize))
const hasMore = computed(() => (history.data.value || []).length > pageSize)
const historyLoading = computed(() => history.initialLoading.value)
const historyRows = computed<HistorySubjectRow[]>(() => rows.value.flatMap((item) => {
  const subjects = Array.isArray(item.subject_items) && item.subject_items.length ? item.subject_items : [null]
  return subjects.map((subject, index) => {
    const progress = subject?.latest_formal_progress
    const evidence = Array.isArray(progress?.evidence_refs) && progress?.evidence_refs?.length
      ? ` · 依据 ${progress.evidence_refs.join('、')}`
      : ''
    return {
      ...item,
      key: `${item.observation_key || item.id}:${subject?.subject_ref || index}`,
      subject_label: cleanRowText(subject?.subject_label || item.title),
      reason_label: subject?.reason_source === 'followup_formal_basis' ? '后续正式记录依据' : '原异常原因',
      reason_observed_at: subject?.reason_observed_at || null,
      anomaly_reason: subject?.original_reason || item.anomaly_reason || '原异常原因缺失（旧记录未提供可信原始证据）',
      resolution_reason: progress?.label ? `${progress.label}${evidence}` : item.resolution_reason,
      lifecycle_label: subject?.lifecycle_label || item.lifecycle_label,
      resolved_at: progress?.observed_at || item.resolved_at,
    }
  })
}))

function load(nextOffset: number) {
  if (nextOffset === offset.value) history.refresh()
  else offset.value = nextOffset
}
function time(value: string | null) {
  return snapshotDateTime(value).replace('月', '/').replace('日', '') || '未记录'
}

watch(() => historyModule.value?.module, () => { offset.value = 0 })
</script>

<template>
  <section v-if="historyModule" class="anomaly-history" aria-label="模块历史异常">
    <header class="history-header">
      <div><h1>{{ historyModule.label }}历史异常</h1><p>查看已记录的异常原因与消除依据；被替代、过期和取消关注的记录分别标明。</p></div>
      <RouterLink :to="historyModule.path" class="history-button">返回当前模块</RouterLink>
    </header>
    <div v-if="historyLoading" class="history-state" role="status">正在读取历史异常…</div>
    <template v-else>
      <p v-if="!rows.length" class="history-state">暂无已归档的异常记录。未曾保存的历史异常不会自动补录。</p>
      <article v-for="item in historyRows" :key="item.key" class="history-record">
        <header><h2>{{ item.subject_label }}</h2><span class="history-status">{{ item.lifecycle_label }}</span></header>
        <p class="history-time">首次发现 {{ time(item.first_seen_at) }} · 结束记录 {{ time(item.resolved_at) }}</p>
        <dl>
          <dt>{{ item.reason_label }}</dt><dd>{{ item.anomaly_reason }}<small v-if="item.reason_observed_at">依据记录于 {{ time(item.reason_observed_at) }}</small></dd>
          <dt>消除／归档原因</dt><dd>{{ item.resolution_reason }}</dd>
        </dl>
      </article>
      <nav v-if="rows.length || offset" class="history-pages" aria-label="历史异常分页">
        <button class="history-button" :disabled="offset === 0" @click="load(offset - pageSize)">上一页</button>
        <span>第 {{ Math.floor(offset / pageSize) + 1 }} 页</span>
        <button class="history-button" :disabled="!hasMore" @click="load(offset + pageSize)">下一页</button>
      </nav>
    </template>
  </section>
</template>

<style scoped>
.anomaly-history { padding: 20px; color: var(--ds-text); }
.history-header, .history-record > header, .history-pages { display: flex; align-items: center; justify-content: space-between; gap: 16px; }
.history-header { margin-bottom: 20px; flex-wrap: wrap; }
h1 { font-size: 26px; margin: 0 0 8px; }
h2 { font-size: 16px; margin: 0; }
.history-header p, .history-time, .history-pages { color: var(--ds-muted); font-size: 13px; }
.history-header p { margin: 0; }
.history-button { font: inherit; font-size: 13px; color: inherit; text-decoration: none; background: var(--ds-card); border: 1px solid var(--ds-line-strong); border-radius: 6px; padding: 8px 12px; cursor: pointer; white-space: nowrap; }
.history-button:disabled { opacity: .4; cursor: default; }
.history-record, .history-state { background: var(--ds-card); border: 1px solid var(--ds-line); border-radius: 8px; padding: 18px; margin-bottom: 12px; }
.history-status { background: var(--ds-card-soft); font-size: 12px; padding: 4px 8px; border-radius: 4px; flex-shrink: 0; }
dl { display: grid; grid-template-columns: 110px minmax(0, 1fr); gap: 12px; font-size: 14px; line-height: 1.65; margin-bottom: 0; }
dt { color: var(--ds-muted); }
dd { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.history-pages { justify-content: center; padding: 12px; }
@media (max-width: 600px) { .anomaly-history { padding: 12px; } dl { grid-template-columns: 1fr; gap: 4px; } dd { margin-bottom: 12px; } }
</style>
