<script setup lang="ts">
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { humanRemarks, shortDate } from '@/erpnext/documents'
import { computed, onMounted, ref, watch } from 'vue'
import BusinessImageViewer from '@/components/BusinessImageViewer.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { getMessageImageUrl } from '@/api'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { groupTodos, type useReferenceTodos } from '@/erpnext/attention'

import type { RunCard, StageStep } from '@/erpnext/production'
import type { OriginForecastStatement } from '@/erpnext/numberOrigin'

interface Read<T> {
  data?: T | null
  loading?: boolean
  error?: unknown
  reload: () => unknown
}
interface Tool {
  item: string | null
  item_name: string | null
  group: string | null
  status: string
  status_label: string | null
  weight_g: string | null
  weighed_on: string | null
  placed_on: string | null
}
interface HistoryRow {
  key: string
  current: boolean
  batch?: string | null
  started?: string | null
  finished?: string | null
  inbound_date?: string | null
  days?: number | null
  objectId?: string | null
  canOpen: boolean
  notes: string[]
}

const defaults = {
  object: '对象编号', forecast: '预计完工日', stages: '轮次阶段', sources: '每一步的来源',
  history: '本工位历次记录', historyRead: '历史记录', historyEmpty: '暂无本工位历次记录。',
  current: '本轮次', pages: '轮次翻页', equipment: '在装工装', equipmentGroup: '工装',
  equipmentNote: '最近一次盘点时本工位在装的工装；下次盘点导入后以新记录为准。',
  exceptions: '本轮异常', noExceptions: '无', noStages: '这一轮还没有工序记录。',
  cardRead: '这一轮的记录', todoRead: '这一轮的异常', unregistered: '未登记',
  planColumns: ['阶段', '计划', '实际', '偏差'],
  historyColumns: ['轮次', '开始', '完工 / 入库', '天数', '对象'],
  equipmentColumns: ['工装', '编号', '最近称重', '记录时间', '安装日期'],
}
type Fact = { label: string; value?: string | number | null }
const props = withDefaults(defineProps<{
  open?: boolean
  title: string
  subtitle: string
  stationKey: string
  card: Read<Pick<RunCard, 'system' | 'status' | 'is_current' | 'stages' | 'workstation'>>
  equipment: Read<{ snapshot: string | null; items: Tool[] }>
  todos: ReturnType<typeof useReferenceTodos>
  historyRead?: Read<unknown> | null
  historyRows: HistoryRow[]
  facts: Fact[]
  keyNumbers: Fact[]
  forecast?: OriginForecastStatement
  steps?: StageStep[]
  stageOrder?: string[]
  /** 从预计完工日列表点进来时，把推算依据直接展开在卡里。 */
  expandForecast?: boolean
  labels?: Partial<typeof defaults>
}>(), { open: true })
const emit = defineEmits<{ close: []; 'select-equipment': [selection: { item: string; label: string }] }>()
const labels = computed(() => ({ ...defaults, ...props.labels }))
const data = computed(() => props.card.data)
const runSourceOrigin = useDocumentSourceOrigin(() => data.value
  ? { doc: data.value as unknown as Record<string, unknown>, doctype: 'Production Run' }
  : null)
const showForecast = ref(false)
onMounted(() => {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void props.todos.reload()
  })
})

const isCurrent = computed(() => data.value?.is_current !== false)
watch(() => [data.value?.workstation, isCurrent.value] as const, ([workstation, current]) => {
  if (workstation && current) void props.equipment.reload()
}, { immediate: true })
const grams = (value: unknown) => (value == null || value === '' ? '—' : `${Number(value)} 克`)
const equipmentRows = computed(() => {
  const snapshot = props.equipment.data?.snapshot || null
  const items = props.equipment.data?.items || []
  if (!items.length) return [{ key: 'none', group: labels.value.equipmentGroup, code: labels.value.unregistered, weight: '—', weighedNote: '', recorded: snapshot || '—', placed: '—', item: null as string | null, label: '' }]
  return items.map((row, index) => {
    const stale = row.status === 'left' || row.status === 'returned'
    return {
      key: `${row.item || row.status}:${index}`,
      group: row.group || labels.value.equipmentGroup,
      code: row.item_name ? (stale ? `快照记录 ${row.item_name}，${row.status_label}` : row.item_name) : row.status_label || '—',
      weight: grams(row.weight_g),
      weighedNote: row.weighed_on && row.weighed_on !== snapshot ? row.weighed_on + ' 称' : '',
      recorded: snapshot || '—',
      placed: row.placed_on || '—',
      item: row.item && !stale ? row.item : null,
      label: row.item_name || '',
    }
  })
})
const plan = computed(() => (isCurrent.value ? props.steps || [] : []).map((step) => ({
  stage: step.stage,
  status: step.status,
  planned: shortDate(step.planned_start_date),
  actual: step.observed_date ? shortDate(step.observed_date) : step.status === 'current' ? '进行中' : step.status === 'overdue' ? '过了计划' : '—',
  deviation: step.deviation_days == null ? '' : step.deviation_days === 0 ? '准点' : step.deviation_days > 0 ? `晚 ${step.deviation_days} 天` : `早 ${-step.deviation_days} 天`,
  late: Number(step.deviation_days) > 0,
})))

const stages = computed(() => {
  const order = new Map((props.stageOrder || []).map((name, index) => [name, index]))
  return [...(data.value?.stages || [])]
    .map((row, index) => ({ ...row, index }))
    .sort((a, b) => a.date.localeCompare(b.date) || (order.get(a.name) ?? a.index) - (order.get(b.name) ?? b.index))
    .reverse()
})

const viewerImages = ref<string[]>([])
const viewerOpen = ref(false)
function messageId(value: string | null) {
  const id = Number(value)
  return Number.isInteger(id) && id > 0 ? id : null
}
function openSource(value: string | null) {
  const id = messageId(value)
  if (!id) return
  viewerImages.value = [getMessageImageUrl(id, undefined, { original: true })]
  viewerOpen.value = true
}

const page = ref(1)
const pageSize = 5
const pageCount = computed(() => Math.max(1, Math.ceil(props.historyRows.length / pageSize)))
const visibleRows = computed(() => props.historyRows.slice((page.value - 1) * pageSize, page.value * pageSize))
watch(() => props.stationKey, () => { page.value = 1 })
watch(pageCount, count => { page.value = Math.min(page.value, count) })

const runTodos = computed(() => groupTodos(props.todos.data || []))
</script>

<template>
  <UiDetailPanel :open="open" :title="showForecast ? '数字来源' : title" :subtitle="showForecast ? title : subtitle" @close="showForecast ? showForecast = false : emit('close')">
    <NumberOriginStatement v-if="showForecast && forecast" :statement="forecast" />
    <ReadBlock v-else :reads="card" :label="labels.cardRead">
      <div v-if="data" class="workstation-run">
        <div class="workstation-run__tags">
          <UiTag v-if="data.system" :category="data.system">{{ data.system }}</UiTag>
          <UiTag meaning="plan">{{ data.status }}</UiTag>
          <UiTag v-if="runTodos.some((item) => item.kind === '关注')" meaning="watch">关注</UiTag>
          <UiTag v-if="runTodos.some((item) => item.kind !== '关注')" meaning="notice">有异常</UiTag>
          <UiSourceTag v-if="runSourceOrigin" :origin="runSourceOrigin" />
        </div>

        <dl class="workstation-run__facts">
          <dt>{{ labels.object }}</dt>
          <dd><slot name="object" /></dd>
          <template v-for="fact in facts" :key="fact.label">
            <dt>{{ fact.label }}</dt>
            <dd>{{ fact.value }}</dd>
          </template>
          <template v-if="data.is_current && forecast">
            <dt>{{ labels.forecast }}</dt><dd><UiNumberOrigin :value="forecast.result" :label="labels.forecast" @open="showForecast = true" /></dd>
          </template>
          <template v-for="item in keyNumbers" :key="item.label">
            <dt>{{ item.label }}</dt>
            <dd>{{ item.value }}</dd>
          </template>
        </dl>

        <section v-if="expandForecast && data.is_current && forecast">
          <h3 class="workstation-run__h">{{ labels.forecast }}怎么推的</h3>
          <NumberOriginStatement :statement="forecast" inline />
        </section>

        <section v-if="plan.length">
          <h3 class="workstation-run__h">{{ labels.stages }}</h3>
          <div class="workstation-run__plan">
            <div class="workstation-run__plan-head"><span v-for="heading in labels.planColumns" :key="heading">{{ heading }}</span></div>
            <div v-for="step in plan" :key="step.stage">
              <span><i :class="`is-${step.status}`" aria-hidden="true"></i>{{ step.stage }}</span>
              <span>{{ step.planned }}</span>
              <span>{{ step.actual }}</span>
              <span :class="{ 'is-late': step.late }">{{ step.deviation }}</span>
            </div>
          </div>
        </section>

        <section>
          <h3 class="workstation-run__h">{{ labels.sources }}</h3>
          <p v-if="!stages.length" class="workstation-run__empty">{{ labels.noStages }}</p>
          <div v-else class="workstation-run__lines">
            <div v-for="row in stages" :key="row.name" class="workstation-run__line workstation-run__line--source">
              <span>{{ row.stage }}<small v-if="humanRemarks(row.remarks)">{{ humanRemarks(row.remarks) }}</small></span>
              <span class="num">{{ shortDate(row.date) }}</span>
              <span>
                <button v-if="messageId(row.source_message)" type="button" class="workstation-run__link" @click="openSource(row.source_message)">{{ [humanRemarks(row.source_label), '看原图'].filter(Boolean).join(' · ') }}</button>
                <template v-else>{{ humanRemarks(row.source_label) }}</template>
              </span>
            </div>
          </div>
        </section>

        <section>
          <h3 class="workstation-run__h">{{ labels.history }}</h3>
          <ReadBlock v-if="historyRead && (!historyRows.length || historyRead.error)" :reads="historyRead" :label="labels.historyRead" />
          <p v-if="!historyRows.length && historyRead?.data" class="workstation-run__empty">{{ labels.historyEmpty }}</p>
          <div v-if="historyRows.length" class="workstation-run__lines">
            <div class="workstation-run__line workstation-run__line--runs workstation-run__line--head"><span v-for="heading in labels.historyColumns" :key="heading">{{ heading }}</span></div>
            <div v-for="row in visibleRows" :key="row.key" class="workstation-run__line workstation-run__line--runs" :class="{ 'is-this': row.current }">
              <span>{{ row.batch || '—' }}<small v-if="row.current">{{ labels.current }}</small></span>
              <span class="num">{{ shortDate(row.started) }}</span>
              <span class="num">{{ shortDate(row.finished) }}<small v-if="row.inbound_date">{{ shortDate(row.inbound_date) }} 入库</small></span>
              <span>{{ row.days != null ? row.days + ' 天' : '—' }}</span>
              <span><slot name="history-object" :row="row">{{ row.objectId || '—' }}</slot><small v-for="(note, index) in row.notes" :key="index">{{ note }}</small></span>
            </div>
          </div>
          <p v-if="historyRows.length && historyRead?.loading && !historyRead.data && !historyRead.error" class="workstation-run__note" role="status">正在加载更早历史批次…</p>
          <nav v-if="pageCount > 1" class="workstation-run__pages" :aria-label="labels.pages">
            <UiButton :disabled="page === 1" @click="page--">上一页</UiButton>
            <span aria-live="polite">第 {{ page }} / {{ pageCount }} 页（共 {{ historyRows.length }} 批）</span>
            <UiButton :disabled="page === pageCount" @click="page++">下一页</UiButton>
          </nav>
        </section>

        <section v-if="isCurrent">
          <h3 class="workstation-run__h">{{ labels.equipment }}</h3>
          <p class="workstation-run__note">{{ labels.equipmentNote }}</p>
          <ReadBlock :reads="equipment" :label="labels.equipment">
            <div class="workstation-run__lines">
              <div class="workstation-run__line workstation-run__line--equip workstation-run__line--head"><span v-for="heading in labels.equipmentColumns" :key="heading">{{ heading }}</span></div>
              <div v-for="row in equipmentRows" :key="row.key" class="workstation-run__line workstation-run__line--equip">
                <span>{{ row.group }}</span>
                <span>
                  <button v-if="row.item" type="button" class="workstation-run__link" @click="emit('select-equipment', { item: row.item, label: row.label })">{{ row.code }}</button>
                  <template v-else>{{ row.code }}</template>
                </span>
                <span><span class="num">{{ row.weight }}</span><small v-if="row.weighedNote">{{ row.weighedNote }}</small></span>
                <span class="num">{{ row.recorded }}</span>
                <span class="num">{{ row.placed }}</span>
              </div>
            </div>
          </ReadBlock>
        </section>

        <section>
          <h3 class="workstation-run__h">{{ labels.exceptions }}</h3>
          <ReadBlock :reads="todos" :label="labels.todoRead">
            <p v-if="!runTodos.length" class="workstation-run__empty">{{ labels.noExceptions }}</p>
            <ul v-else class="workstation-run__todos">
              <li v-for="item in runTodos" :key="item.key">
                <UiTag :meaning="item.kind === '关注' ? 'watch' : 'notice'">{{ item.kind || '异常' }}</UiTag>
                <span>{{ item.label }}</span>
                <small>{{ humanRemarks(item.reason) }}</small>
              </li>
            </ul>
          </ReadBlock>
        </section>
      </div>
    </ReadBlock>
    <BusinessImageViewer :images="viewerImages" :visible="viewerOpen" @close="viewerOpen = false" />
  </UiDetailPanel>
</template>

<style scoped>
.workstation-run { display: grid; gap: 18px; }
.workstation-run section { display: grid; gap: 6px; min-width: 0; }
.workstation-run__tags { display: flex; flex-wrap: wrap; gap: 6px; }
.workstation-run__facts { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 9px 20px; margin: 0; font-size: var(--ds-fs-caption); }
.workstation-run__facts dt { color: var(--ds-muted); }
.workstation-run__facts dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.workstation-run__h { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.workstation-run__note, .workstation-run__empty { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }

.workstation-run__plan { display: grid; font-size: var(--ds-fs-caption); }
.workstation-run__plan > div { display: grid; grid-template-columns: minmax(0, 1fr) 84px 84px 70px; gap: 10px; align-items: center; padding: 7px 0; border-bottom: 1px solid var(--ds-line); }
.workstation-run__plan > div > span:not(:first-child) { text-align: right; font-variant-numeric: tabular-nums; }
.workstation-run__plan-head { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.workstation-run__plan i { display: inline-block; width: 8px; height: 8px; margin-right: 8px; border-radius: 2px; background: var(--ds-card-soft); }
.workstation-run__plan i.is-observed { background: var(--ds-chart-1); }
.workstation-run__plan i.is-current { background: var(--ds-plan); }
.workstation-run__plan i.is-overdue { background: var(--ds-chart-3); }
.workstation-run__plan .is-late { color: var(--ds-warn); }

.workstation-run__lines { display: grid; font-size: var(--ds-fs-caption); }
.workstation-run__line { display: grid; gap: 10px; align-items: baseline; padding: 7px 0; border-bottom: 1px solid var(--ds-line); }
.workstation-run__line > span { min-width: 0; overflow-wrap: anywhere; }
.workstation-run__line small { display: block; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.workstation-run__line--head { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.workstation-run__line--source { grid-template-columns: minmax(0, 1fr) 48px minmax(0, 1.1fr); }
.workstation-run__line--runs { grid-template-columns: minmax(0, .8fr) minmax(0, .9fr) minmax(0, 1fr) minmax(0, .75fr) minmax(0, 1.4fr); }
.workstation-run__line--equip { grid-template-columns: minmax(0, .6fr) minmax(0, 1fr) repeat(3, minmax(0, 1.05fr)); }
.workstation-run__pages { display: flex; flex-wrap: wrap; align-items: center; justify-content: center; gap: 8px; font-size: var(--ds-fs-caption); }
.workstation-run__line.is-this { background: var(--ds-selected); }
.workstation-run .num { font-variant-numeric: tabular-nums; }

.workstation-run__link { padding: 0; border: 0; background: none; color: var(--ds-link); font: inherit; text-align: left; text-decoration: underline; text-decoration-color: var(--ds-line-strong); text-underline-offset: 3px; cursor: pointer; }
.workstation-run__link:hover { color: var(--ds-text); }

.workstation-run__todos { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; font-size: var(--ds-fs-caption); }
.workstation-run__todos li { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px var(--ds-space-2); }
.workstation-run__todos small { flex-basis: 100%; color: var(--ds-secondary); }
</style>
