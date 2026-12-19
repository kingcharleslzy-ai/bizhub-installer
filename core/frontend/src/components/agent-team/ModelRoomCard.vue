<script setup lang="ts">
// 设备间卡：原来“模型库与每日用量”页签的全部内容，加上原“运行预警 · 运行状态”里不归总监的几项（页面经插槽塞进来）——各模型渠道通不通、几毫秒，按天、助手、模型的真实调用明细。
import { computed, ref } from 'vue'
import DataView from '../DataView.vue'
import UiButton from '../ui/UiButton.vue'
import UiTabs from '../ui/UiTabs.vue'
import UiTag from '../ui/UiTag.vue'
import type { AgentTeamOverview } from '@/api'
import type { PresentRow, PresentSpec } from '../../dataView'
import { channelTone, countText, msText, tokenText } from './agentTeamDisplay'

const props = defineProps<{ overview: AgentTeamOverview; canEdit: boolean; probing: boolean }>()
const emit = defineEmits<{ (event: 'probe'): void }>()

const channels = computed(() => props.overview.channels.channels)
const checkedTime = computed(() => (props.overview.channels.checked_at || '').slice(11, 16))
const usesByChannel = computed(() => {
  const counts = new Map<string, number>()
  for (const agent of props.overview.agents) {
    const channel = agent.route.primary?.channel_id
    if (channel) counts.set(channel, (counts.get(channel) || 0) + 1)
  }
  return counts
})

const range = ref('today')
const agentFilter = ref('')
const rangeTabs = [{ key: 'today', label: '今天' }, { key: 'week', label: '近 7 天' }]
const agentOptions = computed(() => [{ key: '', label: '全部助手' },
  ...props.overview.agents.map((agent) => ({ key: agent.agent_id, label: agent.name }))])
const rows = computed<PresentRow[]>(() => props.overview.usage.rows
  .filter((row) => range.value === 'week' || row.day === props.overview.usage.today)
  .filter((row) => !agentFilter.value || row.agent_id === agentFilter.value)
  .map((row) => ({ ...row, key: `${row.day}|${row.agent_id}|${row.model_id}` })))
const spec: PresentSpec = {
  spec_version: 1, kind: 'table', title: '',
  columns: [
    { field: 'day', label: '日期' },
    { field: 'agent_name', label: '助手' },
    { field: 'model_label', label: '模型' },
    { field: 'runs', label: '调用次数', align: 'right' },
    { field: 'requests', label: '模型请求', align: 'right' },
    { field: 'input_tokens', label: '输入字数', align: 'right' },
    { field: 'output_tokens', label: '输出字数', align: 'right' },
    { field: 'fallback', label: '备用切换', align: 'right' },
    { field: 'failed', label: '失败请求', align: 'right' },
    { field: 'avg_ms', label: '平均耗时', align: 'right' },
  ],
}
</script>

<template>
  <div class="model-room">
    <!-- 设备间另放的（收群消息、后台、外面拉来的数据），由页面塞进来。 -->
    <slot />

    <section class="model-room__section" aria-label="模型通道">
      <h3>模型通道</h3>
      <ul class="model-room__channels">
        <li v-for="channel in channels" :key="channel.channel_id">
          <UiTag :meaning="channelTone(channel.status)" quiet>{{ channel.status_zh }}</UiTag>
          <div>
            <strong>{{ channel.label }}</strong>
            <small>{{ channel.region }}{{ usesByChannel.get(channel.channel_id) ? ` · ${usesByChannel.get(channel.channel_id)} 位助手主用` : '' }}</small>
            <small v-if="channel.detail_zh">{{ channel.detail_zh }}</small>
            <small v-if="channel.models.length">{{ channel.models.map((model) => model.label).join('、') }}</small>
          </div>
          <span class="model-room__num">{{ channel.latency_ms != null ? `${channel.latency_ms} 毫秒` : '—' }}</span>
        </li>
      </ul>
      <div class="model-room__actions">
        <UiButton v-if="canEdit" :disabled="probing" @click="emit('probe')">{{ probing ? '正在测速…' : '重新测速' }}</UiButton>
        <span class="model-room__hint">{{ checkedTime ? `${checkedTime} 测过` : '还没测过' }}</span>
      </div>
    </section>

    <section class="model-room__section" aria-label="用量">
      <div class="model-room__head">
        <h3>用量</h3>
        <UiTabs v-model="range" :tabs="rangeTabs" aria-label="用量期间" />
        <select v-model="agentFilter" aria-label="按助手看">
          <option v-for="item in agentOptions" :key="item.key" :value="item.key">{{ item.label }}</option>
        </select>
      </div>
      <DataView :spec="spec" :rows="rows" compact :row-key="(row) => String(row.key)"
        :empty-text="range === 'today' ? '今天还没有模型调用' : '近 7 天还没有模型调用'">
        <template #cell-day="{ row }"><span class="model-room__num">{{ String(row.day).slice(5) }}</span></template>
        <template #cell-model_label="{ row }">{{ row.model_label }}<small class="model-room__hint"> · {{ row.channel_label }}</small></template>
        <template #cell-runs="{ row }"><span class="model-room__num">{{ countText(row.runs as number) }}</span></template>
        <template #cell-requests="{ row }"><span class="model-room__num">{{ countText(row.requests as number) }}</span></template>
        <template #cell-input_tokens="{ row }"><span class="model-room__num">{{ tokenText(row.input_tokens as number) }}</span></template>
        <template #cell-output_tokens="{ row }"><span class="model-room__num">{{ tokenText(row.output_tokens as number) }}</span></template>
        <template #cell-fallback="{ row }"><span class="model-room__num" :class="{ 'is-notice': (row.fallback as number) > 0 }">{{ countText(row.fallback as number) }}</span></template>
        <template #cell-failed="{ row }"><span class="model-room__num" :class="{ 'is-error': (row.failed as number) > 0 }">{{ countText(row.failed as number) }}</span></template>
        <template #cell-avg_ms="{ row }"><span class="model-room__num">{{ msText(row.avg_ms as number | null) }}</span></template>
      </DataView>
    </section>
  </div>
</template>

<style scoped>
.model-room { display: grid; gap: var(--ds-space-6); min-width: 0; }
.model-room__section { display: grid; gap: var(--ds-space-2); min-width: 0; }
.model-room__section h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.model-room__channels { display: grid; gap: 6px; margin: 0; padding: 0; list-style: none; }
.model-room__channels li { display: flex; align-items: flex-start; gap: var(--ds-space-2); padding: 8px 10px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.model-room__channels li > div { display: grid; gap: 2px; min-width: 0; }
.model-room__channels strong { font-weight: var(--ds-weight-medium); }
.model-room__channels small { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.model-room__channels li > .model-room__num { margin-left: auto; color: var(--ds-secondary); }
.model-room__num { font-variant-numeric: tabular-nums; white-space: nowrap; }
.model-room__num.is-notice { color: var(--ds-warn); }
.model-room__num.is-error { color: var(--ds-danger); }
.model-room__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.model-room__hint { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); line-height: 1.6; }
.model-room__head { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.model-room__head h3 { margin-right: auto; }
.model-room__head select { min-height: 32px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
</style>
