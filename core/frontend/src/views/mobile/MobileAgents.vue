<script setup lang="ts">
// 手机上的智能助手（只读）：在岗助手各用哪个主模型、备用模型，今天调用多少；点一位从底下看详情。
// 手机端不改模型。页头只按权限标一个只读状态，不写去电脑操作的教程（审计 P2-8）。上面是和电脑端同一栋办公楼（两间一排），点房间看这位助手。
import { computed, onMounted, ref } from 'vue'
import { snapshotClock } from '@bizhub-shared/snapshotFreshness'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import MobileStats, { type MobileStat } from '@/components/mobile/MobileStats.vue'
import MobileFacts from '@/components/mobile/MobileFacts.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiButton from '@/components/ui/UiButton.vue'
import AgentOffice, { type OfficeRoom } from '@/components/agent-team/AgentOffice.vue'
import { getAgentTeam, type AgentTeamOverview } from '@/api'
import { getCurrentAccessProfile } from '@/stores/auth'
import {
  agentState, channelText, channelTone, countText, effortName, modelName, msText, roomOf, roomState, shareRooms, tierLabel, tierOf, tokenText, totalTokens, whenText,
} from '@/components/agent-team/agentTeamDisplay'

const overview = ref<AgentTeamOverview | null>(null)
const error = ref('')
const readAt = ref('')
// 和电脑助手页同一个判断：管理员在电脑上能换主备模型，手机上一律只看。
const stateTag = computed(() => getCurrentAccessProfile().roles.includes('admin') ? '手机只看' : '只读')
const selected = ref<string | null>(null)

async function load() {
  try {
    overview.value = await getAgentTeam()
    error.value = ''
    readAt.value = snapshotClock(new Date())
  } catch (failure) {
    error.value = failure instanceof Error ? failure.message : '没读到'
  }
}
onMounted(load)

const today = computed(() => overview.value?.usage.today || '')
const stats = computed<MobileStat[]>(() => {
  const summary = overview.value?.summary
  if (!summary) return []
  return [
    { label: '在岗助手', value: String(summary.agent_count), unit: '位' },
    { label: '今日调用', value: countText(summary.today_runs), unit: '次', note: `消耗 ${tokenText(summary.today_tokens)} 字` },
    { label: '配了备用', value: String(summary.fallback_ready), unit: `/ ${summary.agent_count}`, note: `今天切换 ${summary.today_fallback} 次` },
    { label: '模型渠道', value: String(summary.channels_connected), unit: `/ ${summary.channels_total}`, note: '已接通' },
  ]
})
const foregroundAgents = computed(() => (overview.value?.agents || []).filter((item) => tierOf(item) === 'foreground_team'))
const backgroundAgents = computed(() => (overview.value?.agents || []).filter((item) => tierOf(item) !== 'foreground_team'))
const orderedAgents = computed(() => [...foregroundAgents.value, ...backgroundAgents.value])
const rooms = computed<OfficeRoom[]>(() => shareRooms(orderedAgents.value.map((item) => {
  const state = roomState(item, item.activity, today.value)
  const room = item.room || item.name
  const tier = tierOf(item)
  return {
    id: item.agent_id,
    room,
    figure: item.figure,
    tier,
    state: state.state,
    text: state.text,
    label: `${room}，${item.name}，${state.text}`,
  }
})))
const server = computed(() => {
  const summary = overview.value?.summary
  return { room: '设备间', text: summary ? channelText(summary) : '', state: 'work' as const }
})
function selectRoom(id: string) {
  selected.value = id === 'models' ? null : id
  if (id === 'models') document.getElementById('m-agents-channels')?.scrollIntoView({ behavior: 'smooth' })
}
const agent = computed(() => overview.value?.agents.find((item) => item.agent_id === selected.value) || null)
const agentFacts = computed<[string, string][]>(() => {
  const item = agent.value
  if (!item) return []
  return [
    ['分组', tierLabel(tierOf(item))],
    ['职责', item.duty],
    ['什么时候干活', item.trigger],
    ['主模型', item.route.primary ? `${item.route.primary.label} · ${item.route.primary.channel_label}` : '—'],
    ['备用模型', item.route.fallback ? `${item.route.fallback.label} · ${item.route.fallback.channel_label}` : '不设备用'],
    ['思考等级', effortName(item.route.reasoning_effort || item.route.default_reasoning_effort)],
    ['现在', roomState(item, item.activity, today.value).text],
    ['工具', `${countText(item.tool_count)} 件`],
    ['纠错经验', `${countText(item.memory_count)} 条`],
    ['今日调用', `${countText(item.usage.today.runs)} 次 · ${tokenText(totalTokens(item.usage.today))} 字`],
    ['近 7 天', `${countText(item.usage.week.runs)} 次 · 平均 ${msText(item.usage.week.avg_ms)}`],
    ['最近活跃', whenText(item.usage.week.last_at, today.value)],
  ]
})
</script>

<template>
    <MobilePage>
      <MobilePageHead title="智能助手" :read-at="readAt" :read-failed="Boolean(error && overview)" @refresh="load">
        <UiTag meaning="info" quiet class="m-agents__state">{{ stateTag }}</UiTag>
      </MobilePageHead>
      <p v-if="error && !overview" class="m-agents__error">智能助手没读到：{{ error }} <UiButton variant="link" @click="load">重试</UiButton></p>
      <template v-if="overview">
        <MobileStats :stats="stats" />
        <AgentOffice :rooms="rooms" :server="server" :selected-id="roomOf(rooms, selected)" @select="selectRoom" />

        <MobileSection label="前台问答">
          <MobileRow v-for="item in foregroundAgents" :key="item.agent_id" :title="item.name"
            :sub="`主 ${item.route.primary?.label || '—'} · 备 ${modelName(item.route.fallback)} · 思考 ${effortName(item.route.reasoning_effort || item.route.default_reasoning_effort)}`"
            :right="`${countText(item.usage.today.runs)} 次`" right-sub="今日" clickable @select="selected = item.agent_id">
            <template #tag><UiTag :meaning="agentState(item).tone" quiet>{{ agentState(item).label }}</UiTag></template>
          </MobileRow>
        </MobileSection>

        <MobileSection label="后台流水线岗位">
          <MobileRow v-for="item in backgroundAgents" :key="item.agent_id" :title="item.name"
            :sub="`主 ${item.route.primary?.label || '—'} · 备 ${modelName(item.route.fallback)}`"
            :right="`${countText(item.usage.today.runs)} 次`" right-sub="今日" clickable @select="selected = item.agent_id">
            <template #tag><UiTag :meaning="agentState(item).tone" quiet>{{ agentState(item).label }}</UiTag></template>
          </MobileRow>
        </MobileSection>

        <MobileSection id="m-agents-channels" label="模型渠道">
          <MobileRow v-for="channel in overview.channels.channels" :key="channel.channel_id" :title="channel.label"
            :sub="channel.detail_zh || channel.route_zh" wrap
            :right="channel.latency_ms != null ? `${channel.latency_ms} 毫秒` : ''" :right-sub="channel.region">
            <template #tag><UiTag :meaning="channelTone(channel.status)" quiet>{{ channel.status_zh }}</UiTag></template>
          </MobileRow>
        </MobileSection>
      </template>
    </MobilePage>
    <MobileSheet :open="Boolean(agent)" :title="agent?.name" subtitle="智能助手" @update:open="(open) => { if (!open) selected = null }">
      <MobileFacts :facts="agentFacts" />
    </MobileSheet>
</template>

<style scoped>
.m-agents__error { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; color: var(--ds-danger); }
.m-agents__state { justify-self: start; }
</style>
