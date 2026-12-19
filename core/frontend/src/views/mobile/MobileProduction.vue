<script setup lang="ts">
// 手机“生产”：生产轮次、加工两段（叫法全随企业配置，仅启用单一子模块时自动收起切换条）。
// 数都来自电脑版同一份报表，品类和工序叫法照企业配置，页面不推算。
import { OBJECT_PROFILE_LABELS, PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, ref, ref as vueRef } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobilePager from '@/components/mobile/MobilePager.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import MobileFacts from '@/components/mobile/MobileFacts.vue'
import MobileStats from '@/components/mobile/MobileStats.vue'
import { monthDay, activityDocuments, useMobileReads } from '@/components/mobile/mobileRead'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import {
  growthPageConfig,
  growthSystems,
  isGrowthModuleEnabled,
  isProcessingModuleEnabled,
  liftForecast,
  useGrowthBoard,
  type GrowthBoardRow,
} from '@/erpnext/production'
import StageSequenceInline from '@/components/production/StageSequenceInline.vue'
import { useProcessingMonths } from '@/erpnext/processing'
import { processingPageTerms, processingStages, useProcessingQueue, type ProcessingQueueRow } from '@/erpnext/processingQueue'
import { useDayActivity } from '@/erpnext/companyActivity'
import { tagCategoryOfRef } from '@/components/ui/tagMeaning'

// 两段的动作词和叫法响应式读企业配置，通用默认使用中性生产词。
const growthTerms = computed(() => growthPageConfig())
const terms = computed(() => processingPageTerms())
const canGrowth = computed(() => isGrowthModuleEnabled())
const canProcessing = computed(() => isProcessingModuleEnabled())
const prodTabs = computed(() => [
  ...(canGrowth.value ? [{ key: 'growth', label: growthTerms.value.section }] : []),
  ...(canProcessing.value ? [{ key: 'processing', label: terms.value.section }] : []),
])
const route = useRoute()
const router = useRouter()
const seg = computed(() => {
  if (!canGrowth.value && canProcessing.value) return 'processing'
  if (canGrowth.value && !canProcessing.value) return 'growth'
  return route.query.seg === 'processing' ? 'processing' : 'growth'
})
function choose(key: string) { void router.replace({ query: { ...route.query, seg: key } }) }

const today = computed(() => siteToday())
const yearRef = vueRef(Number(today.value.slice(0, 4)))
const growth = useScopedRead(() => (canGrowth.value ? 'growth' : ''), () => (canGrowth.value ? useGrowthBoard() : null))
const activity = useScopedRead(() => (canGrowth.value ? today.value : ''), () => (canGrowth.value ? useDayActivity(today.value) : null))
const months = useScopedRead(() => (canProcessing.value ? 'months' : ''), () => (canProcessing.value ? useProcessingMonths(yearRef) : null))
const queue = useScopedRead(() => (canProcessing.value ? 'queue' : ''), () => (canProcessing.value ? useProcessingQueue() : null))
const { readAll, readAt, readFailed } = useMobileReads(() => {
  const resources: Record<string, any[]> = {}
  if (canGrowth.value) {
    resources['Production Run|Stock Entry'] = [growth.value]
    resources[activityDocuments] = activity.value?.reads || []
  }
  if (canProcessing.value) {
    resources['Processing Task|Stock Entry|Job Card'] = [months.value, queue.value]
  }
  return resources
})

// ---- 生长 ----
const rows = computed<GrowthBoardRow[]>(() => growth.value?.data?.result || [])
const stations = computed(() => rows.value.filter((row) => row.row_kind === 'station'))
const kinds = computed(() => growthSystems().map((system) => {
  const mine = stations.value.filter((row) => row.system === system)
  const grow = mine.filter((row) => row.state === 'growing')
  const hand = mine.filter((row) => row.state === 'turnover').length
  const risk = mine.filter((row) => row.state === 'anomaly').length
  const idle = mine.length - grow.length - hand - risk
  const stages = new Map<string, number>()
  for (const row of grow) { const stage = row.stage || row.label || '暂无观测'; stages.set(stage, (stages.get(stage) || 0) + 1) }
  const order = grow.find((row) => row.stage_order?.length)?.stage_order || []
  const stageRows = [...stages].sort((a, b) => (order.indexOf(a[0]) + 1 || 99) - (order.indexOf(b[0]) + 1 || 99))
  return { system, all: mine.length, grow: grow.length, hand, risk, idle, stageRows }
}))
const kindNote = (kind: (typeof kinds.value)[number]) => [`共 ${kind.all} 台`, kind.hand ? `交接 ${kind.hand}` : '', kind.risk ? `异常 ${kind.risk}` : '', kind.idle ? `待开 ${kind.idle}` : ''].filter(Boolean).join('　')
const kindOpen = ref('')
const openKind = computed(() => kinds.value.find((kind) => kind.system === kindOpen.value) || null)
const kindSheet = computed({ get: () => Boolean(openKind.value), set: (value) => { if (!value) kindOpen.value = '' } })

const todayRuns = computed(() => (activity.value?.events.value || []).filter((event) => event.doctype === 'Production Run'))

// 接下来七天每天预计完工几台（报表给的预计完工行，只算尚未完工的轮次）。
const nextDays = computed(() => {
  const [y, m, d] = today.value.split('-').map(Number)
  return Array.from({ length: 7 }, (_, index) => {
    const date = new Date(Date.UTC(y!, m! - 1, d! + index))
    const key = date.toISOString().slice(0, 10)
    const count = rows.value.filter((row) => row.row_kind === 'lift' && !row.actual && row.event_date === key).length
    return { key, label: `${key.slice(8)} 周${'日一二三四五六'[date.getUTCDay()]}`, count }
  })
})
// 点“预计完工”：这七天里的每一台，按报表的品类字段分列台数，逐台点开看工作站卡（同一层切换）。
const upcoming = computed(() => {
  const last = nextDays.value[nextDays.value.length - 1]!.key
  return rows.value.filter((row) => row.row_kind === 'lift' && !row.actual && row.event_date && row.event_date >= today.value && row.event_date <= last)
    .sort((a, b) => String(a.event_date).localeCompare(String(b.event_date)) || a.workstation.localeCompare(b.workstation, 'zh-CN', { numeric: true }))
})
const upcomingBySystem = computed(() => {
  const counts = new Map<string, number>()
  for (const row of upcoming.value) counts.set(row.system, (counts.get(row.system) || 0) + 1)
  return [...counts]
})
const stationName = (workstation: string) => `${workstation} ${PRODUCTION_PAGE_CONFIG.numberedStation}`
const liftOpen = ref(false)
const liftStation = ref<GrowthBoardRow | null>(null)
const liftSheet = computed({ get: () => liftOpen.value, set: (value) => { liftOpen.value = value; if (!value) liftStation.value = null } })
const stationRow = computed(() => stations.value.find((row) => row.workstation === liftStation.value?.workstation) || null)
const stationForecast = computed(() => {
  const lift = liftStation.value
  return lift?.run && lift.event_date ? liftForecast(lift.run, lift.workstation, lift.event_date, lift.description) : null
})
const stationFacts = computed<[string, string][]>(() => {
  const lift = liftStation.value
  const station = stationRow.value
  if (!lift) return []
  const batchRef = lift.batch || station?.crystal
  return [
    ['品类', lift.system],
    ...(station?.stage ? [['现在', `${station.stage}${station.stage_date ? ` ${monthDay(station.stage_date)}` : ''}`] as [string, string]] : []),
    ...(station?.growth_days != null ? [[growthTerms.value.elapsedDaysLabel, `${station.growth_days} 天`] as [string, string]] : []),
    ...(batchRef ? [[OBJECT_PROFILE_LABELS.id, String(batchRef)] as [string, string]] : []),
    [`预计${growthTerms.value.liftStage}`, monthDay(lift.event_date)],
    ...(stationForecast.value ? [['怎么推的', stationForecast.value.formula] as [string, string]] : []),
  ]
})
const thisMonth = computed(() => today.value.slice(0, 7))
const lifted = computed(() => rows.value.filter((row) => row.row_kind === 'lift' && row.actual && row.display_month === thisMonth.value))
const liftedWaiting = computed(() => lifted.value.filter((row) => !row.received).length)

// ---- 加工 ----
const month = computed(() => (months.value?.data?.result || []).find((row) => row.month === thisMonth.value))
const stages = computed(() => processingStages())
const cutting = computed(() => (queue.value?.data?.result || []).filter((row) => !row.completed))
const byOperation = computed(() => {
  const counts = new Map<string, number>()
  for (const row of cutting.value) counts.set(row.operation || '没报工序', (counts.get(row.operation || '没报工序') || 0) + 1)
  return [...counts].sort((a, b) => b[1] - a[1])
})
const recent = computed(() => [...cutting.value].sort((a, b) => String(b.operation_date || b.pickup_date).localeCompare(String(a.operation_date || a.pickup_date))))
const batchKey = ref('')
const activeBatch = computed<ProcessingQueueRow | null>(() => cutting.value.find((row) => row.batch === batchKey.value) || null)
const batchSheet = computed({ get: () => Boolean(activeBatch.value), set: (value) => { if (!value) batchKey.value = '' } })
</script>

<template>
  <MobilePage>
    <MobilePageHead title="生产" :read-at="readAt" :read-failed="readFailed" @refresh="readAll" />
    <UiTabs v-if="prodTabs.length > 1" class="m-segs" :tabs="prodTabs" :model-value="seg" @update:model-value="choose" />

    <template v-if="seg === 'growth' && canGrowth">
      <ReadBlock :reads="growth || {}" :label="PRODUCTION_PAGE_CONFIG.station">
        <button v-for="kind in kinds" :key="kind.system" type="button" class="m-kind" @click="kindOpen = kind.system">
          <span class="m-kind__top"><UiTag :category="kind.system">{{ kind.system }}</UiTag><b>{{ kind.grow }}<small>{{ growthTerms.activeStationSuffix }}</small></b></span>
          <span class="m-kind__bar" aria-hidden="true">
            <i class="m-kind__grow" :style="{ width: `${kind.all ? (kind.grow / kind.all) * 100 : 0}%` }"></i>
            <i class="m-kind__hand" :style="{ width: `${kind.all ? (kind.hand / kind.all) * 100 : 0}%` }"></i>
            <i class="m-kind__risk" :style="{ width: `${kind.all ? (kind.risk / kind.all) * 100 : 0}%` }"></i>
          </span>
          <em>{{ kindNote(kind) }}</em>
        </button>
      </ReadBlock>

      <MobileSection :label="`今天${growthTerms.startStage}、${growthTerms.stopStage}、${growthTerms.liftStage}`">
        <ReadBlock :reads="activity?.reads || {}" :label="'今天的' + PRODUCTION_PAGE_CONFIG.run">
          <p v-if="!todayRuns.length" class="m-mute">今天还没有记{{ growthTerms.startStage }}、{{ growthTerms.stopStage }}、{{ growthTerms.liftStage }}</p>
          <MobileRow v-for="event in todayRuns" :key="event.key" :title="event.text" :sub="event.detail">
            <template #tag><UiTag :meaning="event.tone">{{ event.note }}</UiTag></template>
          </MobileRow>
        </ReadBlock>
      </MobileSection>

      <MobileSection :label="`接下来七天预计${growthTerms.liftStage}`">
        <MobileRow :title="`预计${growthTerms.liftStage}`" :sub="upcomingBySystem.map(([system, count]) => `${system} ${count} 台`).join(' · ')"
          :right="`${upcoming.length} 台`" clickable @select="liftOpen = true" />
        <button type="button" class="m-week" :aria-label="`看接下来七天预计${growthTerms.liftStage}的明细`" @click="liftOpen = true">
          <span v-for="day in nextDays" :key="day.key"><b :class="{ 'm-week__zero': !day.count }">{{ day.count || '—' }}</b><span>{{ day.label }}</span></span>
        </button>
      </MobileSection>

      <MobileSection :label="`这个月已${growthTerms.liftStage}`">
        <MobileRow :title="`已${growthTerms.liftStage}`" :right="`${lifted.length} 台`" :sub="liftedWaiting ? `其中 ${liftedWaiting} 台还没入库` : '都已入库'" />
      </MobileSection>
    </template>

    <template v-else-if="canProcessing">
      <ReadBlock :reads="months || {}" :label="`这个月的${terms.section}`">
        <MobileStats :stats="[{ label: terms.monthlyPickupLabel, value: String(month?.pickup_count || 0), unit: terms.pieceUnit }, { label: terms.monthlyOutputLabel, value: Number(month?.cut_quantity || 0).toLocaleString('zh-CN'), unit: terms.outputUnit }]" />
      </ReadBlock>
      <MobileSection :title="`${terms.inProcessWord} ${cutting.length} ${terms.pieceUnit}`">
        <ReadBlock :reads="queue || {}" :label="`${terms.inProcessWord}的${terms.batchLabel}`">
          <div v-if="byOperation.length" class="m-chips"><UiTag v-for="[operation, count] in byOperation" :key="operation">{{ operation }} {{ count }}</UiTag></div>
          <MobilePager :items="recent" v-slot="{ rows }">
            <MobileRow v-for="row in rows" :key="row.batch" :title="row.crystal" :sub="[row.spec, row.weight_g ? `${row.weight_g} 克` : ''].filter(Boolean).join(' · ')"
              :right="row.operation || '没报工序'" :right-sub="monthDay(row.operation_date)" clickable @select="batchKey = row.batch">
              <template #tag><UiTag v-if="tagCategoryOfRef(row.crystal)" :category="tagCategoryOfRef(row.crystal)">{{ tagCategoryOfRef(row.crystal) }}</UiTag></template>
              <template #below>
                <span v-if="stages.length" class="m-steps" aria-hidden="true">
                  <i v-for="(stage, index) in stages" :key="stage" :class="{ 'm-steps__done': index < row.stage_index, 'm-steps__now': index === row.stage_index }"></i>
                </span>
              </template>
            </MobileRow>
          </MobilePager>
        </ReadBlock>
      </MobileSection>
    </template>

    <MobileSheet v-model:open="kindSheet" :title="openKind ? `${openKind.system} ${openKind.grow} ${growthTerms.activeStationSuffix}` : ''" :subtitle="openKind ? kindNote(openKind) : ''">
      <MobileFacts v-if="openKind" :facts="openKind.stageRows.map(([stage, count]) => [`到了${stage}`, `${count} 台`] as [string, string])" />
    </MobileSheet>
    <MobileSheet v-model:open="liftSheet" :title="liftStation ? stationName(liftStation.workstation) : `接下来七天预计${growthTerms.liftStage} ${upcoming.length} 台`"
      :subtitle="liftStation ? '' : `${nextDays[0]?.label} 到 ${nextDays[nextDays.length - 1]?.label}`">
      <template v-if="liftStation">
        <UiButton variant="link" @click="liftStation = null">返回预计{{ growthTerms.liftStage }}</UiButton>
        <StageSequenceInline v-if="stationRow?.stage_steps?.length" :steps="stationRow.stage_steps" :label="stationRow.stage || ''" />
        <MobileFacts :facts="stationFacts" />
        <p v-if="stationForecast?.note" class="m-mute">{{ stationForecast.note }}</p>
      </template>
      <template v-else>
        <div v-if="upcomingBySystem.length" class="m-chips"><UiTag v-for="[system, count] in upcomingBySystem" :key="system" :category="system">{{ system }} {{ count }} 台</UiTag></div>
        <p v-if="!upcoming.length" class="m-mute">这七天没有预计{{ growthTerms.liftStage }}的</p>
        <MobilePager :items="upcoming" :page-size="8" v-slot="{ rows: page }">
          <MobileRow v-for="row in page" :key="`${row.workstation}:${row.run}`" :title="stationName(row.workstation)" :sub="[row.batch, row.run_size].filter(Boolean).join(' · ')"
            :right="monthDay(row.event_date)" :right-sub="`预计${growthTerms.liftStage}`" clickable @select="liftStation = row">
            <template #tag><UiTag :category="row.system">{{ row.system }}</UiTag></template>
          </MobileRow>
        </MobilePager>
      </template>
    </MobileSheet>
    <MobileSheet v-model:open="batchSheet" :title="activeBatch?.crystal" :subtitle="activeBatch ? `正在${activeBatch.operation || '等工序'}` : ''">
      <MobileFacts v-if="activeBatch" :facts="[[terms.targetSpecLabel, activeBatch.spec || '—'], [terms.inputWeightLabel, activeBatch.weight_g ? `${activeBatch.weight_g} 克` : '—'], [terms.pickupLabel, monthDay(activeBatch.pickup_date)], ['最近一步', `${activeBatch.operation || '—'} ${monthDay(activeBatch.operation_date)}`], ...(activeBatch.predicted_quantity ? [[terms.predictedOutputLabel, `${activeBatch.predicted_quantity} ${terms.outputUnit}（估）`] as [string, string]] : [])]" />
    </MobileSheet>
  </MobilePage>
</template>

<style scoped>
.m-segs.m-segs { display: flex; align-self: stretch; }
.m-segs :deep(.ui-tabs__tab) { flex: 1 1 0; justify-content: center; }
.m-kind { display: flex; flex-direction: column; gap: 8px; width: 100%; padding: 18px; border: 0; border-radius: var(--ds-radius-card); background: var(--ds-card); box-shadow: var(--m-card-shadow); color: var(--ds-text); font: inherit; text-align: left; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-kind:active { background: var(--ds-selected); }
.m-kind__top { display: flex; align-items: center; gap: 10px; }
.m-kind__top b { font-size: var(--ds-fs-stat); font-weight: var(--ds-weight-strong); line-height: 1.15; letter-spacing: -0.02em; }
.m-kind__top small { margin-left: 3px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); letter-spacing: 0; }
.m-kind__bar { display: flex; height: 6px; overflow: hidden; border-radius: 3px; background: var(--ds-line); }
.m-kind__bar i { height: 100%; transform-origin: 0 50%; animation: m-grow var(--ds-motion-count) var(--ds-ease-out) both; }
.m-kind__grow { background: var(--m-blue); }
.m-kind__hand { background: var(--m-secondary); }
.m-kind__risk { background: var(--ds-text); }
.m-kind em { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-style: normal; }
@keyframes m-grow { from { transform: scaleX(0); } }
.m-week { display: grid; grid-template-columns: repeat(7, 1fr); width: 100%; padding: 0; border: 0; border-bottom: 1px solid var(--ds-line); background: none; color: var(--ds-text); font: inherit; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-week:active { background: var(--ds-selected); }
.m-week > span { display: flex; flex-direction: column; align-items: center; gap: 2px; padding: 10px 0; }
.m-week b { font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.m-week__zero { color: var(--ds-muted); font-weight: var(--ds-weight-regular) !important; }
.m-week > span > span { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.m-chips { display: flex; flex-wrap: wrap; gap: 6px; padding: 4px 0 10px; }
.m-steps { display: flex; gap: 2px; margin-top: 6px; }
.m-steps i { flex: 1; height: 3px; border-radius: 2px; background: var(--ds-line); }
.m-steps .m-steps__done { background: var(--m-blue); }
.m-steps .m-steps__now { background: var(--ds-accent); animation: m-pulse 1.6s ease-in-out infinite; }
@keyframes m-pulse { 50% { opacity: 0.45; } }
.m-mute { margin: 0; padding: var(--ds-space-3) 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
@media (prefers-reduced-motion: reduce) { .m-kind__bar i, .m-steps .m-steps__now { animation: none; } }
</style>
