<script setup lang="ts">
// 智能助手（大屏形态的一种，所有者 2026-12-06 批）：一栋剖面办公楼，同屋的助手共用房间和像素小人；
// 最后一间是设备间（原“模型库与每日用量”页签）。点房间从右边滑出助手卡，所有者在卡里改主模型、备用模型、思考等级。
// 数据来自后端运行时（不是 ERPNext 单据）。实时例外（取数处注明）：“谁正在干什么”是运行时当下的状态，
// 运行状态没有单据推送。打开房间、在房间内收到待办变化时刷新活动，外围状态白天两分钟、夜间五分钟核对一次，隐藏即停。
// 12-06 所有者定：原“运行预警”两页并进来——微信问答、主动推送和推送记录在总管室，收群消息、后台、外面拉来的数据在设备间；
// 出问题时那间房亮红点、房牌写哪一项出了问题。所有者 12-06：整屏只放这栋楼，不放页头、汇总句、按钮和说明文字。旧地址 /supervisor、/supervisor/wechat 转到这里对应的房间（?sel= 展开那一行）。
import { computed, defineAsyncComponent, inject, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { toast } from 'frappe-ui'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { RefreshCw } from '@lucide/vue'
import UiButton from '../components/ui/UiButton.vue'
import UiIconButton from '../components/ui/UiIconButton.vue'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import AgentOffice, { type OfficeRoom } from '../components/agent-team/AgentOffice.vue'
import AgentCard from '../components/agent-team/AgentCard.vue'
import ModelRoomCard from '../components/agent-team/ModelRoomCard.vue'
import OpsStatusList from '../components/agent-team/OpsStatusList.vue'
import PushRecords from '../components/agent-team/PushRecords.vue'
import TeamBoard from '../components/agent-team/TeamBoard.vue'
import CompanySettingsPanel from '../components/agent-team/CompanySettingsPanel.vue'
import { useOpsBoard, type StatusRow } from '../components/agent-team/opsBoard'
import {
  ATTENTION_LIST_CHANGED_EVENT, getAgentActivity, getAgentProfile, getAgentTeam, probeAgentChannels,
  getDashboardControlRoom, liveResourceKey, salesLedgerReadOptions,
  type AgentActivity, type AgentProfile, type AgentTeamOverview,
} from '../api'
import { getCurrentAccessProfile, hasPermission, requiredPermissionsForPath } from '../stores/auth'
import {
  aiBadgeKey, channelText, roomState, shareRooms,
} from '../components/agent-team/agentTeamDisplay'

const ModuleHistoryView = defineAsyncComponent(() => import('../components/attention/ModuleHistoryList.vue'))

const SUPERVISOR_ID = 'supervisor'
const siteHour = new Intl.DateTimeFormat('en-GB', { timeZone: BEIJING_TIME_ZONE, hour: '2-digit', hourCycle: 'h23' })

const route = useRoute()
const router = useRouter()
const overview = ref<AgentTeamOverview | undefined>(undefined)
const loadError = ref('')
const loading = ref(false)
const probing = ref(false)
const canEdit = computed(() => getCurrentAccessProfile().roles.includes('admin'))

// 选中哪间房写进地址：?agent=<助手> 或 ?agent=models（规则页的“谁在照办”与旧 ?agent=director 跳回来也走这里）。
const openId = computed(() => {
  const agent = String(route.query.agent || '')
  if (agent === 'director') return SUPERVISOR_ID
  if (agent) return agent
  return route.query.tab === 'models' ? 'models' : ''
})

// 运行状态和推送记录（原运行预警）：推送记录只在总管室卡开着时读，报错日志只在设备间卡开着时读。
const board = useOpsBoard({
  pushOn: () => openId.value === SUPERVISOR_ID,
  errorsOn: () => openId.value === 'models',
  pushType: () => String(route.query.type ?? ''),
})
board.selectedKey.value = String(route.query.sel ?? '')
function selectType(key: string) {
  void router.replace({ query: { ...route.query, type: key === 'all' ? undefined : key, sel: undefined } })
}

async function load() {
  loading.value = true
  try {
    overview.value = await getAgentTeam()
    loadError.value = ''
  } catch (error) {
    loadError.value = error instanceof Error ? error.message : '没读到'
  } finally {
    loading.value = false
  }
}

// 谁正在干什么：后端没有这个读口时（旧版本）退回“两分钟内有过调用”的估计，不再去读。
const activity = ref<Record<string, AgentActivity> | null>(null)
let activityMissing = false
let activityLoading = false
async function readActivity() {
  if (activityMissing || activityLoading || document.hidden) return
  activityLoading = true
  try {
    activity.value = (await getAgentActivity()).agents
  } catch (error) {
    if (error instanceof Error && /404|Not Found/i.test(error.message)) activityMissing = true
  } finally {
    activityLoading = false
  }
}

let timer = 0
function refreshOffice() {
  window.clearTimeout(timer)
  if (document.hidden) return
  void readActivity()
  if (!loading.value) void load()
  if (!board.loading.value) void board.loadAll()
  const hour = Number(siteHour.format(new Date()))
  timer = window.setTimeout(refreshOffice, (hour >= 22 || hour < 7 ? 5 : 2) * 60_000)
}
// 右上角的刷新小图标：整屏只放办公楼（#3608、#4249），这里只浮一个小图标、不另起页头；点一下各房间、设备间和简报原地再读一次。
const refreshing = computed(() => loading.value || board.loading.value)
function refreshAll() {
  refreshOffice()
  void controlRoom.refresh()
}
function refreshRoom() {
  if (openId.value && openId.value !== 'models') void readActivity()
}
watch(openId, refreshRoom)
onMounted(() => {
  refreshOffice()
  window.addEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshRoom)
  document.addEventListener('visibilitychange', refreshOffice)
})
onBeforeUnmount(() => {
  window.clearTimeout(timer)
  window.removeEventListener(ATTENTION_LIST_CHANGED_EVENT, refreshRoom)
  document.removeEventListener('visibilitychange', refreshOffice)
})

const today = computed(() => overview.value?.usage.today || '')
function problemText(rows: StatusRow[]) {
  const bad = rows.filter((row) => row.level === 'bad')
  return bad.length ? `${bad.map((row) => row.name).join('、')}出问题了` : ''
}
const officeRooms = computed(() => shareRooms((overview.value?.agents || []).map((agent) => {
  const wechatDown = agent.agent_id === SUPERVISOR_ID ? problemText(board.directorProblems.value) : ''
  const { state, text } = wechatDown
    ? { state: 'stuck' as const, text: wechatDown }
    : roomState(agent, activity.value ? activity.value[agent.agent_id] || null : undefined, today.value)
  const room = agent.room || agent.name
  return { id: agent.agent_id, room, figure: agent.figure, state, text, label: `${room}，${agent.name}，${text}` }
})))
// 同屋切换只换助手档案和用量，不换房间。
const openRoom = computed(() => officeRooms.value.find((room) => room.members?.includes(openId.value)))
const roomMates = computed(() => {
  const members = openRoom.value?.members || []
  return members.filter((id) => id !== openId.value)
    .map((id) => overview.value?.agents.find((agent) => agent.agent_id === id))
    .filter((agent): agent is NonNullable<typeof agent> => Boolean(agent))
})
// 侧栏角标数的那几件事（应用壳同一份读数）：在设备间门牌上点名、卡片顶上逐件列出。
const badge = inject(aiBadgeKey, null)
const badgeAlerts = computed(() => badge?.value.alerts || [])
const syncPending = computed(() => {
  const sync = badge?.value.sync
  if (!sync) return ''
  if (sync.tone === 'unknown') return '外部来源待办没读到'
  if (sync.partial) return `外部来源至少 ${sync.count} 件待处理`
  return sync.count > 0 ? `外部来源 ${sync.count} 件待处理` : ''
})
const badgeFailed = computed(() => Boolean(badge?.value.failed))
const hasPending = computed(() => badgeAlerts.value.length > 0 || Boolean(syncPending.value) || badgeFailed.value)
function alertTitle(alert: { title?: string; message?: string } | undefined) {
  return board.plain(alert?.title) || board.plain(alert?.message) || '运行告警'
}
const server = computed<{ room: string; text: string; state: OfficeRoom['state'] }>(() => {
  const summary = overview.value?.summary
  if (!summary) return { room: '设备间', text: '正在读…', state: 'idle' }
  const down = summary.channels_total - summary.channels_connected
  const broken = problemText(board.deviceProblems.value)
  if (broken) return { room: '设备间', text: broken, state: 'stuck' }
  const alerts = badgeAlerts.value
  if (alerts.length) {
    const more = alerts.length > 1 ? `等 ${alerts.length} 条` : ''
    return { room: '设备间', text: `${alertTitle(alerts[0])}${more}`, state: alerts.some((item) => item.severity === 'critical') ? 'stuck' : 'watch' }
  }
  if (syncPending.value) return { room: '设备间', text: syncPending.value, state: 'watch' }
  if (badgeFailed.value) return { room: '设备间', text: '告警没读到', state: 'watch' }
  return { room: '设备间', text: channelText(summary), state: down > 0 && summary.channels_connected === 0 ? 'stuck' : 'work' }
})

const openAgent = computed(() => overview.value?.agents.find((agent) => agent.agent_id === openId.value) || null)
// 仅在有控制室且有权看的企业打开简报助手时，复用大屏的同一份快照，不另查日志或触发生成。
const showBrief = computed(() => openAgent.value?.kind === 'brief'
  && requiredPermissionsForPath('/dashboard').includes('dashboard.read') && hasPermission('dashboard.read'))
const controlRoom = useReadResource<{ director_summary?: { text: string; generated_at?: string; stale?: boolean } }>({
  enabled: showBrief,
  key: () => liveResourceKey('dashboard-control-room'),
  readOptions: salesLedgerReadOptions,
  fetcher: async () => (await getDashboardControlRoom({ timeout: 30_000 })).data,
  background: true,
})
const brief = computed(() => controlRoom.data.value?.director_summary)

function select(id: string) {
  if (id !== openId.value) board.selectedKey.value = ''
  void router.replace({ query: { ...route.query, tab: undefined, sel: undefined, type: undefined, agent: id } })
}
function close() {
  board.selectedKey.value = ''
  void router.replace({ query: { ...route.query, tab: undefined, sel: undefined, type: undefined, agent: undefined } })
}


const profile = ref<AgentProfile | null>(null)
const profileError = ref('')
async function readProfile(agentId: string) {
  profile.value = null
  profileError.value = ''
  try {
    const loaded = await getAgentProfile(agentId)
    if (openId.value === agentId) profile.value = loaded
  } catch (error) {
    profileError.value = error instanceof Error ? error.message : '没读到'
  }
}
watch(openId, (id) => { if (id && id !== 'models') void readProfile(id) }, { immediate: true })

async function afterSave() {
  await load()
  if (openId.value && openId.value !== 'models') {
    const loaded = await getAgentProfile(openId.value).catch(() => null)
    if (loaded) profile.value = loaded
  }
}
async function probe() {
  probing.value = true
  try {
    await probeAgentChannels()
    await load()
    toast.success('各模型通道已重新测速')
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '测速没做成，请重试')
  } finally {
    probing.value = false
  }
}

const usageRows = computed(() => (overview.value?.usage.rows || []).filter((row) => (
  openId.value === SUPERVISOR_ID ? (row.agent_id === SUPERVISOR_ID || row.agent_id === 'director') : row.agent_id === openId.value
)))
const panelTitle = computed(() => (openId.value === 'models' ? '设备间' : openAgent.value?.name || '智能助手'))
</script>

<template>
  <ModuleHistoryView v-if="route.query.history === 'system'" />
  <div v-else class="agent-team">
    <p v-if="loadError && !overview" class="agent-team__error" role="alert">
      智能助手没读到：{{ loadError }}
      <UiButton variant="link" @click="load">重试</UiButton>
    </p>
    <p v-if="board.error.value" class="agent-team__error" role="alert">{{ board.error.value }} <UiButton variant="link" @click="board.loadAll">再试一次</UiButton></p>

    <UiIconButton v-if="overview" class="agent-team__refresh" label="再读一次" side="left" :disabled="refreshing" @click="refreshAll">
      <RefreshCw :size="15" aria-hidden="true" />
    </UiIconButton>
    <AgentOffice v-if="overview" :rooms="officeRooms" :server="server" :selected-id="openRoom?.id || openId" fill @select="select" />

    <UiDetailPanel :open="Boolean(openId) && Boolean(overview) && (openId === 'models' || Boolean(openAgent))"
      :title="panelTitle" :subtitle="openRoom?.room" @close="close">
      <ModelRoomCard v-if="openId === 'models' && overview" :overview="overview" :can-edit="canEdit" :probing="probing" @probe="probe">
        <section v-if="hasPending" class="agent-team__ops" aria-label="要处理">
          <h3>要处理<UiButton v-if="badgeAlerts.length" class="agent-team__more" variant="link" to="/messages/attention?m=system">去处理</UiButton></h3>
          <ul class="agent-team__pending">
            <li v-for="(alert, index) in badgeAlerts" :key="`${alert.title}-${index}`" :class="{ 'is-danger': alert.severity === 'critical' }">
              <strong>{{ alertTitle(alert) }}</strong>
              <small v-if="alert.detected_at">{{ board.when(board.serverTime(alert.detected_at)) }}</small>
              <p v-if="alert.message && board.plain(alert.message) !== alertTitle(alert)">{{ board.plain(alert.message) }}</p>
            </li>
            <li v-if="syncPending">
              <strong>{{ syncPending }}</strong>
              <UiButton variant="link" to="/messages/attention?m=external_sync">去处理</UiButton>
            </li>
            <li v-if="badgeFailed"><strong>告警没读到</strong></li>
          </ul>
        </section>
        <section class="agent-team__ops" aria-label="运行状态">
          <h3>运行状态<small v-if="board.checkedAt.value">{{ board.when(board.checkedAt.value) }}</small>
            <UiButton class="agent-team__more" variant="link" :to="{ query: { history: 'system' } }">以前的告警</UiButton></h3>
          <p v-if="board.loading.value && !board.loaded.value" class="agent-team__muted">正在读取</p>
          <OpsStatusList v-else :board="board" :groups="board.deviceGroups.value" show-errors />
          <p v-if="board.syncError.value" class="agent-team__muted">{{ board.syncError.value }}，只列了运行检查里的几项。</p>
        </section>
      </ModelRoomCard>
      <template v-else-if="openAgent">
      <p v-if="roomMates.length" class="agent-team__mates">同屋：
        <UiButton v-for="mate in roomMates" :key="mate.agent_id" variant="link" @click="select(mate.agent_id)">{{ mate.name }}</UiButton>
      </p>
      <AgentCard :key="openAgent.agent_id" :agent="openAgent" :profile="profile" :profile-error="profileError"
        :activity="activity ? activity[openAgent.agent_id] || null : undefined" :today="today" :usage-rows="usageRows"
        :can-edit="canEdit" @saved="afterSave">
        <section v-if="showBrief" class="agent-team__ops" aria-label="最近简报">
          <h3>最近简报<small v-if="brief?.generated_at">{{ board.when(board.serverTime(brief.generated_at)) }}</small>
            <small v-if="brief?.stale || controlRoom.stale.value">待更新</small></h3>
          <p v-if="controlRoom.failed.value" class="agent-team__error">简报没读到<UiButton variant="link" @click="controlRoom.refresh()">重试</UiButton></p>
          <p v-else-if="brief?.text" class="agent-team__brief">{{ brief.text }}</p>
          <p v-else class="agent-team__muted">{{ controlRoom.initialLoading.value ? '正在读取' : '暂无简报' }}</p>
        </section>
        <template v-if="openAgent.agent_id === SUPERVISOR_ID">
          <TeamBoard :can-edit="canEdit" :when="board.when" />
          <CompanySettingsPanel v-if="canEdit" />
          <section class="agent-team__ops" aria-label="微信">
            <h3>微信</h3>
            <p v-if="board.loading.value && !board.loaded.value" class="agent-team__muted">正在读取</p>
            <OpsStatusList v-else :board="board" :groups="[{ group: '问答和主动发', rows: board.directorRows.value }]" />
            <p class="agent-team__alert" :class="{ 'is-danger': board.alertCard.value.tone === 'danger' }">
              告警：{{ board.alertCard.value.text }}
              <UiButton v-if="board.typeFilter.value !== 'alert'" variant="link" @click="selectType('alert')">只看告警</UiButton>
            </p>
          </section>
          <section class="agent-team__ops" aria-label="发出去的微信">
            <h3>发出去的微信</h3>
            <PushRecords :board="board" @type="selectType" />
          </section>
        </template>
      </AgentCard>
      </template>
    </UiDetailPanel>
  </div>
</template>

<style scoped>
.agent-team { position: relative; display: grid; gap: var(--ds-space-3); min-width: 0; }
.agent-team__refresh { position: absolute; top: 0; right: 0; z-index: 1; background: color-mix(in oklch, var(--ds-card) 84%, transparent); }
.agent-team__error { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; color: var(--ds-danger); }
.agent-team__ops { display: grid; gap: var(--ds-space-2); min-width: 0; }
.agent-team__brief { margin: 0; white-space: pre-wrap; font-size: var(--ds-fs-caption); }
.agent-team__ops h3 { display: flex; align-items: baseline; gap: var(--ds-space-2); margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.agent-team__ops h3 small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.agent-team__mates { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); margin: 0 0 var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-team__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-team__more { margin-left: auto; font-weight: var(--ds-weight-regular); }
.agent-team__alert { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.agent-team__alert.is-danger { color: var(--ds-danger); }
.agent-team__pending { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-team__pending li { display: flex; flex-wrap: wrap; align-items: baseline; gap: var(--ds-space-2); padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius-tag); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.agent-team__pending li.is-danger { background: var(--ds-danger-bg); color: var(--ds-danger); }
.agent-team__pending strong { font-weight: var(--ds-weight-medium); }
.agent-team__pending small { color: var(--ds-muted); }
.agent-team__pending p { flex-basis: 100%; margin: 0; color: var(--ds-secondary); }
</style>
