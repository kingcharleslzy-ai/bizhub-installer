<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, reactive, ref, watch, type ComponentPublicInstance } from 'vue'
import { BEIJING_TIME_ZONE } from '@bizhub-shared/snapshotFreshness'
import { PRIVACY_MASK_TEXT } from '@/privacyMask'
import type { BigScreenConfig } from './bigScreenConfig'

export type TouchPrimaryCardMetric = {
  label: string
  value: string
  unit?: string
  // 这个数的一句注明（从哪天起记、哪些不算在里面），数下面一行小字。
  note?: string
}

export type TouchPrimaryCard = {
  key: string
  title: string
  shortTitle: string
  status: string
  statusText: string
  primaryLabel: string
  primaryValue: string
  primaryUnit?: string
  summary: string
  isPrimary: boolean
  metrics: TouchPrimaryCardMetric[]
  alertLabel: string
  // 后端给的结构化小事实（工序台数、规格片数、应收构成），大屏用它画图。
  facts: Record<string, unknown>
  // 隐私遮挡打开时，图上的数字也不显示。
  masked: boolean
  // 点开有逐条可看才能点（所有者 12-09：点开只把同样的数再摆一遍没意义）。
  openable: boolean
}

const props = defineProps<{
  cards: TouchPrimaryCard[]
  // 每栏今天 AI 自动登记 / 人工登记的条数（控制室接口 ai_work.modules）
  aiWork?: Record<string, { ai?: number; manual?: number; unit?: string }>
  // 企业配置：图上的几个词、工序上什么色（通用层不写企业说法）。
  words: BigScreenConfig['words']
  stageTones: BigScreenConfig['stageTones']
}>()

const emit = defineEmits<{
  open: [card: TouchPrimaryCard]
}>()

// 系统“减少动效”跟着系统设置实时变（中途在系统里改也立刻生效），不只在打开时读一次（审计 P2-7）。
const reduceMotionQuery = window.matchMedia('(prefers-reduced-motion: reduce)')
const reduceMotion = ref(reduceMotionQuery.matches)
const onReduceMotion = (event: MediaQueryListEvent) => { reduceMotion.value = event.matches }
reduceMotionQuery.addEventListener('change', onReduceMotion)

// ---------- 大数字滚动：首次从 0 滚到实际值，之后数据变了再从旧值滚到新值 ----------
const shownNumbers = reactive<Record<string, string>>({})
const tickingKeys = reactive<Record<string, boolean>>({})
const rollFrames: Record<string, number> = {}
const tickTimers: Record<string, number> = {}

function parsePlainNumber(text: string): number | null {
  const trimmed = text.trim()
  if (!/^[\d,]+(\.\d+)?$/.test(trimmed)) return null
  const value = Number(trimmed.replace(/,/g, ''))
  return Number.isFinite(value) ? value : null
}

function formatLike(sample: string, value: number) {
  const decimals = (sample.split('.')[1] || '').length
  return value.toLocaleString('en-US', { minimumFractionDigits: decimals, maximumFractionDigits: decimals })
}

function rollTo(key: string, target: string) {
  const to = parsePlainNumber(target)
  const fromText = shownNumbers[key] ?? ''
  const from = parsePlainNumber(fromText) ?? 0
  if (rollFrames[key]) {
    window.cancelAnimationFrame(rollFrames[key])
    delete rollFrames[key]
  }
  // 从遮挡的星号揭开：直接显示末值，不从 0 滚上来（中间数会把遮住的位数漏出来）；重新遮挡本来就是立即换星号。
  const unmasking = Boolean(fromText) && parsePlainNumber(fromText) == null
  if (to == null || reduceMotion.value || unmasking || from === to) {
    shownNumbers[key] = target
    tickingKeys[key] = false
    return
  }
  const start = performance.now()
  const duration = fromText ? 700 : 1100
  tickingKeys[key] = true
  const step = (now: number) => {
    const k = Math.min(1, (now - start) / duration)
    const eased = 1 - Math.pow(1 - k, 3)
    shownNumbers[key] = k < 1 ? formatLike(target, Math.round(from + (to - from) * eased)) : target
    if (k < 1) {
      rollFrames[key] = window.requestAnimationFrame(step)
    } else {
      delete rollFrames[key]
      window.clearTimeout(tickTimers[key])
      tickTimers[key] = window.setTimeout(() => { tickingKeys[key] = false }, 900)
    }
  }
  rollFrames[key] = window.requestAnimationFrame(step)
}

// 中途打开“减少动效”：正在滚的数直接落到末值。
watch(reduceMotion, (reduce) => {
  if (reduce) props.cards.forEach((card) => rollTo(card.key, card.primaryValue))
})

watch(
  () => props.cards.map((card) => [card.key, card.primaryValue] as const),
  (pairs) => pairs.forEach(([key, value]) => rollTo(key, value)),
  { immediate: true },
)

onBeforeUnmount(() => {
  reduceMotionQuery.removeEventListener('change', onReduceMotion)
  vizObserver?.disconnect()
  vizObserver = null
  window.clearInterval(workHoursTimer)
  Object.values(todayTimers).forEach((timer) => window.clearTimeout(timer))
  Object.values(rollFrames).forEach((frame) => window.cancelAnimationFrame(frame))
  Object.values(tickTimers).forEach((timer) => window.clearTimeout(timer))
})

// 底排同一行只要有一栏带注明，四栏都留出这一行，四栏的数照旧横着对齐。
const metricNoteRows = computed(() =>
  [0, 1].map((index) => props.cards.some((card) => Boolean(card.metrics[index]?.note))),
)

function shownNumber(card: TouchPrimaryCard) {
  return shownNumbers[card.key] ?? card.primaryValue
}

// ---------- 四栏里的图：全部用基本图形画，高度跟图区实际宽高比自适应 ----------
const VIEW_W = 400
const DEFAULT_VIEW_H = 220
const SPEC_DETAIL_TRACK_WIDTH = 104

const vizHeights = reactive<Record<string, number>>({})
const vizStageEls = new Map<string, HTMLElement>()
let vizObserver: ResizeObserver | null = null

function measureVizStage(key: string, width: number, height: number) {
  if (width <= 0 || height <= 0) return
  const nextH = Math.round((height / width) * VIEW_W)
  if (vizHeights[key] !== nextH) vizHeights[key] = nextH
}

function ensureVizObserver() {
  if (vizObserver || typeof ResizeObserver === 'undefined') return vizObserver
  vizObserver = new ResizeObserver((entries) => {
    for (const entry of entries) {
      const target = entry.target as HTMLElement
      const key = target.dataset.vizKey
      if (!key) continue
      measureVizStage(key, entry.contentRect.width, entry.contentRect.height)
    }
  })
  return vizObserver
}

function setVizStageRef(key: string, node: Element | ComponentPublicInstance | null) {
  const previous = vizStageEls.get(key)
  if (previous === node) return
  if (previous) {
    vizObserver?.unobserve(previous)
    vizStageEls.delete(key)
  }
  if (node instanceof HTMLElement) {
    node.dataset.vizKey = key
    vizStageEls.set(key, node)
    ensureVizObserver()?.observe(node)
    measureVizStage(key, node.clientWidth, node.clientHeight)
  }
}

onMounted(() => {
  vizStageEls.forEach((el, key) => measureVizStage(key, el.clientWidth, el.clientHeight))
})

function viewHeightOf(key: string) {
  return vizHeights[key] ?? DEFAULT_VIEW_H
}

function toCount(value: unknown) {
  const number = Number(value)
  return Number.isFinite(number) && number > 0 ? number : 0
}

function formatCount(value: number) {
  return Math.round(value).toLocaleString('en-US')
}

function formatMoney(value: number) {
  if (Math.abs(value) >= 10_000) return `${(value / 10_000).toLocaleString('en-US', { maximumFractionDigits: 1 })}万`
  return formatCount(value)
}

// 工序颜色由企业配置给（工序名里含哪些词用哪种色）；火光色的那几格“呼吸”。
const TONE_VARS: Record<string, string> = { ember: 'var(--tv-ember)', laser: 'var(--tv-laser)', 'laser-dim': 'var(--tv-laser-dim)', 'ink-2': 'var(--tv-ink-2)' }
const stagePatterns = computed(() => props.stageTones.map((rule) => [new RegExp(rule.pattern), TONE_VARS[rule.tone] || 'var(--tv-muted)'] as const))

function stageTone(stage: string) {
  const match = stagePatterns.value.find(([pattern]) => pattern.test(stage))
  return match ? match[1] : 'var(--tv-muted)'
}

type FurnaceGrid = {
  cells: Array<{ x: number; y: number; size: number; tone: string; melt: boolean }>
  legend: Array<{ stage: string; count: number; tone: string }>
  perCell: number
}

function furnaceGrid(card: TouchPrimaryCard, viewH: number): FurnaceGrid | null {
  const raw = card.facts.stage_counts
  if (!raw || typeof raw !== 'object') return null
  const stages = Object.entries(raw as Record<string, unknown>)
    .map(([stage, count]) => ({ stage, count: toCount(count), tone: stageTone(stage) }))
    .filter((item) => item.count > 0)
    .sort((a, b) => b.count - a.count)
  const total = stages.reduce((sum, item) => sum + item.count, 0)
  if (!total) return null
  // 按图区实际宽高比排满中间：高度充足时几百台也能做到一格一台，不再挤在底边 6 行。
  const minPitch = 12.5
  const maxCols = Math.max(8, Math.floor(VIEW_W / minPitch))
  const maxRows = Math.max(5, Math.floor((viewH - 6) / minPitch))
  const maxCells = maxCols * maxRows
  const perCell = Math.max(1, Math.ceil(total / maxCells))
  const cellCount = stages.reduce((sum, item) => sum + Math.max(1, Math.round(item.count / perCell)), 0)
  const aspect = VIEW_W / Math.max(viewH - 6, 60)
  const cols = Math.max(8, Math.min(maxCols, Math.round(Math.sqrt(cellCount * aspect))))
  const rows = Math.max(1, Math.ceil(cellCount / cols))
  const colPitch = VIEW_W / cols
  const rowPitch = Math.min(colPitch * 1.12, (viewH - 6) / rows)
  const size = Math.min(28, Math.min(colPitch, rowPitch) * 0.74)
  const top = Math.max(2, (viewH - rows * rowPitch) / 2)
  const cells: FurnaceGrid['cells'] = []
  let index = 0
  stages.forEach((item) => {
    const countCells = Math.max(1, Math.round(item.count / perCell))
    for (let n = 0; n < countCells; n += 1) {
      cells.push({
        x: (index % cols) * colPitch + (colPitch - size) / 2,
        y: top + Math.floor(index / cols) * rowPitch + (rowPitch - size) / 2,
        size,
        tone: item.tone,
        melt: item.tone === 'var(--tv-ember)',
      })
      index += 1
    }
  })
  return { cells, legend: stages, perCell }
}

type SpecBars = { rows: Array<{ spec: string; quantity: number; width: number; y: number; barH: number }>; total: number }

function specRows(raw: unknown) {
  if (!Array.isArray(raw)) return []
  return raw
    .map((row) => ({ spec: String((row as any)?.spec || ''), quantity: toCount((row as any)?.quantity) }))
    .filter((row) => row.spec && row.quantity > 0)
}

// 加工：本月切割按规格的横条，最长的一条占满宽度。
function cuttingBars(card: TouchPrimaryCard, viewH: number): SpecBars | null {
  const maxRows = Math.min(5, Math.max(3, Math.floor(viewH / 46)))
  const rows = specRows(card.facts.cutting_specs).slice(0, maxRows)
  if (!rows.length) return null
  const max = Math.max(...rows.map((row) => row.quantity))
  const rowH = Math.min(46, (viewH - 8) / rows.length)
  const barH = Math.max(14, Math.min(22, rowH * 0.5))
  const top = Math.max(2, (viewH - rows.length * rowH) / 2)
  return {
    total: rows.reduce((sum, row) => sum + row.quantity, 0),
    rows: rows.map((row, index) => ({
      ...row,
      width: Math.max(6, (row.quantity / max) * 232),
      y: top + index * rowH,
      barH,
    })),
  }
}

type SpecBreakdownRow = { spec: string; quantity: number; share: number; barWidth: number; y: number; tone: string }
type SpecSegments = {
  segments: Array<{ spec: string; quantity: number; x: number; width: number; tone: string }>
  breakdown: SpecBreakdownRow[]
  headerY: number
  barY: number
  barH: number
  ruleY: number
  total: number
  main: { spec: string; quantity: number; share: number }
}

// 按规格的占比条（facts.slice_specs 一类），一段一种；高度充足时下方展开各段明细填满中部。
function sliceSegments(card: TouchPrimaryCard, viewH: number): SpecSegments | null {
  const rows = specRows(card.facts.slice_specs)
  const total = rows.reduce((sum, row) => sum + row.quantity, 0)
  if (!total) return null
  const main = rows[0]
  if (!main) return null
  const percentOfTotal = (quantity: number) => Number(((quantity / total) * 100).toFixed(1))
  const tones = ['var(--tv-laser)', 'var(--tv-ink-2)', 'var(--tv-muted)', 'var(--tv-rule)']
  const grouped = rows.length > 4
    ? [...rows.slice(0, 3), { spec: '其他规格', quantity: rows.slice(3).reduce((sum, row) => sum + row.quantity, 0) }]
    : rows
  const gap = 3
  const usableW = VIEW_W - gap * Math.max(grouped.length - 1, 0)
  const rawWidths = grouped.map((row) => Math.max(8, (row.quantity / total) * usableW))
  const widthScale = usableW / rawWidths.reduce((sum, width) => sum + width, 0)
  let x = 0
  const segments = grouped.map((row, index) => {
    const width = rawWidths[index]! * widthScale
    const segment = { ...row, x, width, tone: tones[Math.min(index, tones.length - 1)] ?? 'var(--tv-rule)' }
    x += width + gap
    return segment
  })
  // 图区够高（约 120 以上）就在占比条下面列各段明细：条和明细之间留一道空，明细每行至少 26 高，最多 4 行，行距不超过 40。
  const showBreakdown = viewH >= 120
  const roomy = viewH >= 200
  const barH = showBreakdown ? (roomy ? 26 : 22) : 30
  const headerY = showBreakdown ? 22 : Math.max(25, Math.round((viewH - 64) / 2) + 18)
  const barY = headerY + (showBreakdown ? 10 : 12)
  const breakdown: SpecBreakdownRow[] = []
  if (showBreakdown) {
    const listTop = barY + barH + (roomy ? 18 : 12)
    const availH = Math.max(0, viewH - listTop - 4)
    const maxItems = Math.min(segments.length, 4, Math.max(1, Math.floor(availH / 26)))
    const step = Math.min(40, availH / maxItems)
    segments.slice(0, maxItems).forEach((seg, index) => {
      breakdown.push({
        spec: seg.spec,
        quantity: seg.quantity,
        share: percentOfTotal(seg.quantity),
        barWidth: Math.max(5, (seg.quantity / total) * SPEC_DETAIL_TRACK_WIDTH),
        // 文字基线放在这一行的中线下 7（20 号字视觉居中）
        y: listTop + index * step + step / 2 + 7,
        tone: seg.tone,
      })
    })
  }
  return {
    segments,
    breakdown,
    headerY,
    barY,
    barH,
    ruleY: viewH - 1.5,
    total,
    main: { spec: main.spec, quantity: main.quantity, share: percentOfTotal(main.quantity) },
  }
}

type ReceivableSplit = {
  rough: number
  finished: number
  roughWidth: number
  finishedWidth: number
  headerY: number
  barY: number
  barH: number
  ruleY: number
  total: number
}

// 本月应收里两类货各占多少（企业配置给两类的叫法）。
function receivableSplit(card: TouchPrimaryCard, viewH: number): ReceivableSplit | null {
  const raw = card.facts.receivable as Record<string, unknown> | undefined
  if (!raw) return null
  const rough = toCount(raw.rough)
  const finished = toCount(raw.finished)
  const total = rough + finished
  if (!total) return null
  const gap = 3
  const usableW = VIEW_W - gap
  const rRaw = rough > 0 ? Math.max(8, (rough / total) * usableW) : 0
  const fRaw = finished > 0 ? Math.max(8, (finished / total) * usableW) : 0
  const scale = usableW / Math.max(rRaw + fRaw, 1)
  const headerY = Math.max(22, Math.round((viewH - 68) / 2) + 18)
  return {
    rough,
    finished,
    total,
    roughWidth: rRaw * scale,
    finishedWidth: fRaw * scale,
    headerY,
    barY: headerY + 14,
    barH: Math.min(36, Math.max(26, Math.round(viewH * 0.16))),
    ruleY: viewH - 1.5,
  }
}

type DailyBars = {
  bars: Array<{ date: string; quantity: number; x: number; y: number; height: number; today: boolean }>
  gridY: number[]
  today: number
  baseline: number
  barWidth: number
}

// 近 14 天每日产出柱子（与本月同口径），今天那根绿且带数字。
function dailyCuttingBars(card: TouchPrimaryCard, viewH: number): DailyBars | null {
  const raw = card.facts.daily_cutting
  if (!Array.isArray(raw) || raw.length < 2) return null
  const days = raw.map((row) => ({ date: String((row as any)?.date || ''), quantity: toCount((row as any)?.quantity) }))
  const max = Math.max(...days.map((day) => day.quantity))
  if (!max) return null
  const n = days.length
  const barWidth = Math.min(20, Math.max(8, Math.floor((VIEW_W * 0.66) / n)))
  const gap = (VIEW_W - n * barWidth) / Math.max(n - 1, 1)
  const baseline = viewH - 3
  const top = 28
  const plotH = Math.max(36, baseline - top)
  return {
    today: days[n - 1]?.quantity ?? 0,
    baseline,
    barWidth,
    gridY: [0.5, 1].map((f) => baseline - f * plotH),
    bars: days.map((day, index) => {
      const height = day.quantity ? Math.max(5, (day.quantity / max) * plotH) : 3
      return { ...day, x: index * (barWidth + gap), y: baseline - height, height, today: index === n - 1 }
    }),
  }
}

type DailyLine = {
  path: string
  areaPath: string
  gridY: number[]
  baseline: number
  last: { x: number; y: number }
  today: number
  days: number
}

// 销售：近 30 天每日出库单数折线（有效日期与日报同口径），画完后一个光点沿线跑。
function dailyOrdersLine(card: TouchPrimaryCard, viewH: number): DailyLine | null {
  const raw = card.facts.daily_orders
  if (!Array.isArray(raw) || raw.length < 2) return null
  const values = raw.map((row) => toCount((row as any)?.order_count))
  const max = Math.max(...values)
  if (!max) return null
  const n = values.length
  const baseline = viewH - 3
  const top = 16
  const plotH = Math.max(36, baseline - top)
  const points = values.map((value, index) => [index * (VIEW_W / (n - 1)), baseline - (value / max) * plotH] as const)
  const path = points.map((point, index) => `${index ? 'L' : 'M'}${point[0].toFixed(1)} ${point[1].toFixed(1)}`).join(' ')
  const last = points[n - 1]!
  const areaPath = `${path} L${last[0].toFixed(1)} ${baseline.toFixed(1)} L0 ${baseline.toFixed(1)} Z`
  return {
    path,
    areaPath,
    gridY: [0.33, 0.66, 1].map((f) => baseline - f * plotH),
    baseline,
    last: { x: last[0], y: last[1] },
    today: values[n - 1] ?? 0,
    days: n,
  }
}

const visuals = computed(() =>
  props.cards.map((card) => {
    const viewH = viewHeightOf(card.key)
    return {
      key: card.key,
      viewH,
      // 按后端给的数据长什么样挑图（通用层不认栏的名字）：有工序台数画格子、有每日数画柱子……
      furnace: furnaceGrid(card, viewH),
      dailyCutting: dailyCuttingBars(card, viewH),
      cutting: cuttingBars(card, viewH),
      slices: sliceSegments(card, viewH),
      dailyOrders: dailyOrdersLine(card, viewH),
      receivable: receivableSplit(card, viewH),
    }
  }),
)

function visualOf(card: TouchPrimaryCard) {
  return visuals.value.find((item) => item.key === card.key)!
}

function aiLine(card: TouchPrimaryCard) {
  const row = props.aiWork?.[card.key]
  if (!row || row.ai == null) return null
  return { ai: formatCount(row.ai), manual: formatCount(row.manual ?? 0), unit: row.unit || '' }
}

// 大数字旁的“今日 +N”：后端按登记好的口径算好放在 facts.today_delta（值、单位、口径编号），这里只显示。
// 快照刷新后 N 变大就闪一下绿。大数字始终是真数，不做估算跳动。
const todayFlash = reactive<Record<string, boolean>>({})
const todayTimers: Record<string, number> = {}
function todayDelta(card: TouchPrimaryCard): { value: number; unit: string } | null {
  const delta = card.facts.today_delta as { value?: number; unit?: string } | undefined
  return delta?.value != null ? { value: Number(delta.value), unit: delta.unit || '' } : null
}
function todayCount(key: string) {
  const card = props.cards.find((item) => item.key === key)
  return card ? todayDelta(card)?.value ?? null : null
}
watch(
  () => props.cards.map((card) => [card.key, todayCount(card.key)] as const),
  (pairs, previous) => pairs.forEach(([key, value], index) => {
    const before = previous?.[index]?.[1]
    if (value == null || before == null || value <= before) return
    todayFlash[key] = true
    window.clearTimeout(todayTimers[key])
    todayTimers[key] = window.setTimeout(() => { todayFlash[key] = false }, 2400)
  }),
)
// 上班时间（每天 8:00–18:00，统一按北京时间判断工厂是否在上班）+N 前的小点慢慢呼吸，下班后静止。
const workHours = ref(false)
const beijingHourFormatter = new Intl.DateTimeFormat('en-GB', { timeZone: BEIJING_TIME_ZONE, hour: '2-digit', hourCycle: 'h23' })
function updateWorkHours() {
  const hour = Number(beijingHourFormatter.format(new Date()))
  workHours.value = hour >= 8 && hour < 18
}
updateWorkHours()
const workHoursTimer = window.setInterval(updateWorkHours, 60_000)

function countText(card: TouchPrimaryCard, value: number, unit: string) {
  return card.masked ? `${PRIVACY_MASK_TEXT}${unit}` : `${formatCount(value)}${unit}`
}

function moneyText(card: TouchPrimaryCard, value: number) {
  return card.masked ? `${PRIVACY_MASK_TEXT}元` : `${formatMoney(value)}元`
}
</script>

<template>
  <section class="touch-primary" aria-label="生产主四模块">
    <component
      :is="card.openable ? 'button' : 'div'"
      v-for="(card, index) in cards"
      :key="card.key"
      :type="card.openable ? 'button' : undefined"
      class="touch-module"
      :class="[`status-${card.status}`, `tone-${card.key}`, { 'is-openable': card.openable }]"
      @click="card.openable && emit('open', card)"
    >
      <span class="touch-module__idx">
        <b>{{ String(index + 1).padStart(2, '0') }}</b>{{ card.shortTitle }}
        <em class="touch-module__status" :class="[`status-${card.status}`, { 'is-alert': Boolean(card.alertLabel) }]">{{ card.alertLabel || card.statusText }}</em>
      </span>
      <span class="touch-module__title">{{ card.title }}</span>
      <span class="touch-module__label">
        {{ card.primaryLabel }}
        <span v-if="todayCount(card.key) != null" class="touch-module__today" :class="{ 'is-flash': todayFlash[card.key], 'is-live': workHours && !reduceMotion }">
          <i aria-hidden="true"></i>今日 <b>+{{ formatCount(todayDelta(card)?.value ?? 0) }}</b>{{ todayDelta(card)?.unit }}
        </span>
      </span>
      <span class="touch-module__number">
        <strong :class="{ 'is-ticking': tickingKeys[card.key] }">{{ shownNumber(card) }}</strong>
        <small v-if="card.primaryUnit">{{ card.primaryUnit }}</small>
      </span>
      <span class="touch-module__summary">{{ card.summary || '\u00a0' }}</span>

      <span class="touch-module__viz" aria-hidden="true">
        <!-- 有工序台数：一格一台，按工序上色（企业配置），火光色那几格呼吸 -->
        <template v-if="visualOf(card).furnace">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`">
              <g
                v-for="(cell, cellIndex) in visualOf(card).furnace!.cells"
                :key="cellIndex"
                class="touch-furnace"
                :class="{ 'is-melt': cell.melt }"
                :style="cell.melt ? `animation-delay:${((cellIndex * 37) % 24) / 10}s` : undefined"
              >
                <rect v-if="cell.melt" :x="cell.x - 2" :y="cell.y - 2" :width="cell.size + 4" :height="cell.size + 4" rx="3" :fill="cell.tone" opacity="0.2" />
                <rect :x="cell.x" :y="cell.y" :width="cell.size" :height="cell.size" rx="2" :fill="cell.tone" :opacity="cell.tone === 'var(--tv-laser-dim)' ? 0.85 : 1" />
              </g>
            </svg>
          </span>
          <span class="touch-module__legend touch-module__legend--furnace">
            <span v-for="item in visualOf(card).furnace!.legend" :key="item.stage"><i :style="`background:${item.tone}`"></i>{{ item.stage }} {{ card.masked ? PRIVACY_MASK_TEXT : item.count }}{{ card.primaryUnit || '' }}</span>
            <span v-if="visualOf(card).furnace!.perCell > 1">一格 ≈ {{ visualOf(card).furnace!.perCell }}{{ card.primaryUnit || '' }}</span>
          </span>
        </template>

        <!-- 有每日产出：近 14 天每日柱子，今天那根绿且带数字 -->
        <template v-else-if="visualOf(card).dailyCutting">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`">
              <line v-for="gy in visualOf(card).dailyCutting!.gridY" :key="gy" x1="0" :y1="gy" :x2="VIEW_W" :y2="gy" stroke="var(--tv-rule-2)" stroke-width="1" stroke-dasharray="3 4" />
              <line x1="0" :y1="visualOf(card).dailyCutting!.baseline + 0.5" :x2="VIEW_W" :y2="visualOf(card).dailyCutting!.baseline + 0.5" stroke="var(--tv-rule)" stroke-width="1" />
              <g v-for="(bar, barIndex) in visualOf(card).dailyCutting!.bars" :key="bar.date">
                <rect class="touch-bar touch-bar--daily" :x="bar.x" :y="bar.y" :width="visualOf(card).dailyCutting!.barWidth" :height="bar.height" rx="2" :fill="bar.today ? 'var(--tv-laser)' : (bar.quantity ? 'var(--tv-ink-2)' : 'var(--tv-rule)')" :opacity="bar.today ? 1 : 0.62" :style="`animation-delay:${barIndex * 50}ms`" />
                <text v-if="bar.today && bar.quantity" :x="VIEW_W" :y="bar.y - 6" text-anchor="end" class="touch-viz-text touch-viz-text--num" fill="var(--tv-laser)">{{ formatCount(bar.quantity) }}</text>
              </g>
            </svg>
          </span>
          <span class="touch-module__legend"><span>近 {{ visualOf(card).dailyCutting!.bars.length }} 天{{ words.dailyBars }}</span><span>今日 {{ formatCount(visualOf(card).dailyCutting!.today) }}{{ words.specUnit.trim() }}</span></span>
        </template>

        <!-- 加工（没有每日序列时）：本月切割按规格的横条 -->
        <template v-else-if="visualOf(card).cutting">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`">
              <g v-for="(row, rowIndex) in visualOf(card).cutting!.rows" :key="row.spec">
                <text :x="0" :y="row.y + row.barH * 0.85 + 4" class="touch-viz-text">{{ row.spec }}</text>
                <rect class="touch-bar" :x="118" :y="row.y" :width="row.width" :height="row.barH" rx="2" :fill="rowIndex === 0 ? 'var(--tv-laser)' : 'var(--tv-ink-2)'" :opacity="rowIndex === 0 ? 1 : 0.6" :style="`animation-delay:${rowIndex * 90}ms`" />
                <text :x="118 + row.width + 10" :y="row.y + row.barH * 0.85 + 4" class="touch-viz-text touch-viz-text--num" :fill="rowIndex === 0 ? 'var(--tv-laser)' : 'var(--tv-ink-2)'">{{ countText(card, row.quantity, words.specUnit.trim()) }}</text>
              </g>
            </svg>
          </span>
          <span class="touch-module__legend"><span>本月切割 · 按规格</span><span>{{ visualOf(card).cutting!.rows.length }} 种规格</span></span>
        </template>

        <!-- 有按规格的库存：占比条＋主要规格分布 -->
        <template v-else-if="visualOf(card).slices">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`">
              <text x="0" :y="visualOf(card).slices!.headerY" class="touch-viz-text touch-viz-text--ink">{{ visualOf(card).slices!.main.spec }} 主规格</text>
              <text :x="VIEW_W" :y="visualOf(card).slices!.headerY" text-anchor="end" class="touch-viz-text">其余 {{ countText(card, visualOf(card).slices!.total - visualOf(card).slices!.main.quantity, words.specUnit) }}</text>
              <rect
                v-for="(segment, segmentIndex) in visualOf(card).slices!.segments"
                :key="segment.spec"
                class="touch-seg"
                :x="segment.x"
                :y="visualOf(card).slices!.barY"
                :width="segment.width"
                :height="visualOf(card).slices!.barH"
                rx="2"
                :fill="segment.tone"
                :opacity="segmentIndex === 0 ? 0.86 : 1"
                :style="`animation-delay:${segmentIndex * 140}ms`"
              />
              <g v-for="(item, itemIndex) in visualOf(card).slices!.breakdown" :key="`bd-${item.spec}`">
                <rect x="0" :y="item.y - 11" width="9" height="9" rx="2" :fill="item.tone" />
                <text x="16" :y="item.y" class="touch-viz-text" :fill="itemIndex === 0 ? 'var(--tv-ink)' : 'var(--tv-ink-2)'">{{ item.spec }}</text>
                <rect x="132" :y="item.y - 9" :width="SPEC_DETAIL_TRACK_WIDTH" height="6" rx="2" fill="var(--tv-rule-2)" />
                <rect class="touch-bar" x="132" :y="item.y - 9" :width="item.barWidth" height="6" rx="2" :fill="item.tone" :style="`animation-delay:${itemIndex * 90 + 160}ms`" />
                <text :x="VIEW_W" :y="item.y" text-anchor="end" class="touch-viz-text touch-viz-text--num" :fill="itemIndex === 0 ? 'var(--tv-laser)' : 'var(--tv-ink-2)'">{{ countText(card, item.quantity, words.specUnit) }} · {{ item.share }}%</text>
              </g>
              <line x1="0" :y1="visualOf(card).slices!.ruleY" :x2="VIEW_W" :y2="visualOf(card).slices!.ruleY" stroke="var(--tv-rule)" stroke-width="1" />
            </svg>
          </span>
          <span class="touch-module__legend"><span>{{ words.specShare }} {{ countText(card, visualOf(card).slices!.total, words.specUnit) }}</span><span>{{ visualOf(card).slices!.main.spec }} 占 {{ visualOf(card).slices!.main.share }}%</span></span>
        </template>

        <!-- 销售：近 30 天每日出库单数折线，画完后一个光点沿线跑 -->
        <template v-else-if="visualOf(card).dailyOrders">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`" class="touch-spark">
              <defs>
                <linearGradient :id="`touch-spark-grad-${card.key}`" x1="0" y1="0" x2="0" y2="1">
                  <stop offset="0%" stop-color="var(--tv-laser)" stop-opacity="0.22" />
                  <stop offset="100%" stop-color="var(--tv-laser)" stop-opacity="0" />
                </linearGradient>
              </defs>
              <line v-for="gy in visualOf(card).dailyOrders!.gridY" :key="gy" x1="0" :y1="gy" :x2="VIEW_W" :y2="gy" stroke="var(--tv-rule-2)" stroke-width="1" stroke-dasharray="3 4" />
              <line x1="0" :y1="visualOf(card).dailyOrders!.baseline + 0.5" :x2="VIEW_W" :y2="visualOf(card).dailyOrders!.baseline + 0.5" stroke="var(--tv-rule)" stroke-width="1" />
              <path :d="visualOf(card).dailyOrders!.areaPath" :fill="`url(#touch-spark-grad-${card.key})`" />
              <path :id="`touch-spark-${card.key}`" class="touch-spark__line" pathLength="1" :d="visualOf(card).dailyOrders!.path" fill="none" stroke="var(--tv-laser)" stroke-width="2.5" stroke-linejoin="round" stroke-linecap="round" />
              <g class="touch-spark__runner">
                <circle r="10" fill="var(--tv-laser)" opacity="0.2" />
                <circle r="4.5" fill="#d8f3e2" />
                <animateMotion dur="7s" repeatCount="indefinite" begin="1.8s"><mpath :href="`#touch-spark-${card.key}`" /></animateMotion>
              </g>
            </svg>
          </span>
          <span class="touch-module__legend"><span>近 {{ visualOf(card).dailyOrders!.days }} 天每日出库</span><span>今日 {{ visualOf(card).dailyOrders!.today }} 单</span></span>
        </template>

        <!-- 没有每日序列时：本月应收里两类货各占多少 -->
        <template v-else-if="visualOf(card).receivable">
          <span :ref="(el) => setVizStageRef(card.key, el)" class="touch-module__viz-stage">
            <svg :viewBox="`0 0 ${VIEW_W} ${visualOf(card).viewH}`">
              <text x="0" :y="visualOf(card).receivable!.headerY" class="touch-viz-text touch-viz-text--ink">{{ words.receivableA }} {{ moneyText(card, visualOf(card).receivable!.rough) }}</text>
              <text :x="VIEW_W" :y="visualOf(card).receivable!.headerY" text-anchor="end" class="touch-viz-text">{{ words.receivableB }} {{ moneyText(card, visualOf(card).receivable!.finished) }}</text>
              <rect class="touch-seg" x="0" :y="visualOf(card).receivable!.barY" :width="visualOf(card).receivable!.roughWidth" :height="visualOf(card).receivable!.barH" rx="2" fill="var(--tv-laser)" opacity="0.86" />
              <rect class="touch-seg" :x="visualOf(card).receivable!.roughWidth + 3" :y="visualOf(card).receivable!.barY" :width="visualOf(card).receivable!.finishedWidth" :height="visualOf(card).receivable!.barH" rx="2" fill="var(--tv-ink-2)" style="animation-delay:140ms" />
              <line x1="0" :y1="visualOf(card).receivable!.ruleY" :x2="VIEW_W" :y2="visualOf(card).receivable!.ruleY" stroke="var(--tv-rule)" stroke-width="1" />
            </svg>
          </span>
          <span class="touch-module__legend"><span>本月应收 · {{ words.receivableA }}与{{ words.receivableB }}</span><span>{{ words.receivableA }}占 {{ Math.round((visualOf(card).receivable!.rough / visualOf(card).receivable!.total) * 100) }}%</span></span>
        </template>

        <span v-else class="touch-module__legend"><span>暂无可画的分布数据</span></span>
      </span>

      <span class="touch-module__metrics">
        <span v-for="(metric, metricIndex) in card.metrics.slice(0, 2)" :key="metric.label" class="touch-module__metric" :class="{ 'is-noted': metricNoteRows[metricIndex] }">
          <small>{{ metric.label }}</small>
          <strong>{{ metric.value }}<em v-if="metric.unit">{{ metric.unit }}</em></strong>
          <span v-if="metricNoteRows[metricIndex]" class="touch-module__metric-note">{{ metric.note || '\u00a0' }}</span>
        </span>
      </span>
      <span v-if="aiLine(card)" class="touch-module__ai">其中 AI 登记<b>{{ aiLine(card)!.ai }}</b>{{ aiLine(card)!.unit }}<small>人工 <b>{{ aiLine(card)!.manual }}</b></small></span>
    </component>
  </section>
</template>

<style scoped>
.touch-primary {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  min-height: 0;
}

.touch-module {
  position: relative;
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  padding: 24px 36px 18px 0;
  border: 0;
  background: none;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: default;
  transition: none;
}

.touch-module.is-openable {
  cursor: pointer;
}

.touch-module + .touch-module {
  padding-left: 36px;
  border-left: 1px solid var(--tv-rule);
}

.touch-module__idx {
  display: flex;
  align-items: baseline;
  gap: 14px;
  font-size: 22px;
  color: var(--tv-muted);
  letter-spacing: 0.14em;
}

.touch-module__idx b {
  font: 600 22px/1 var(--tv-font-num);
  color: var(--tv-laser);
  letter-spacing: 0.08em;
}

.touch-module__status {
  margin-left: auto;
  padding: 6px 10px;
  border: 1px solid var(--tv-rule);
  color: var(--tv-ink-2);
  font-size: 20px;
  font-style: normal;
  letter-spacing: 0.04em;
  white-space: nowrap;
}

.touch-module__status.status-watch {
  color: var(--tv-watch);
}

.touch-module__status.status-warning,
.touch-module__status.status-info {
  color: var(--tv-amber);
  border-color: rgba(232, 176, 75, 0.45);
}

.touch-module__status.status-critical,
.touch-module__status.is-alert {
  color: var(--tv-danger);
  border-color: rgba(255, 92, 79, 0.55);
  animation: touch-breathe 2s ease-in-out infinite;
}

.touch-module__title {
  margin-top: 14px;
  font-size: 32px;
  font-weight: 500;
  letter-spacing: 0.06em;
  line-height: 1;
}

.touch-module__label {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  gap: 12px;
  margin-top: 10px;
  font-size: 20px;
  color: var(--tv-muted);
  letter-spacing: 0.1em;
}

/* 今日 +N：跟着真实登记走，新登记进来闪一下绿；上班时间小点呼吸 */
.touch-module__today {
  display: inline-flex;
  align-items: baseline;
  gap: 6px;
  white-space: nowrap;
  letter-spacing: 0.06em;
}

.touch-module__today i {
  align-self: center;
  width: 7px;
  height: 7px;
  border-radius: 50%;
  background: var(--tv-laser-dim);
}

.touch-module__today.is-live i {
  animation: touch-today-breathe 3.2s ease-in-out infinite;
}

.touch-module__today b {
  font: 600 26px/1 var(--tv-font-num);
  color: var(--tv-ink-2);
  letter-spacing: 0.02em;
  transition: color 0.4s;
}

.touch-module__today.is-flash b {
  color: var(--tv-laser);
}

@keyframes touch-today-breathe {
  0%, 100% { opacity: 0.35; background: var(--tv-laser-dim); }
  50% { opacity: 1; background: var(--tv-laser); }
}

@media (prefers-reduced-motion: reduce) {
  .touch-module__today i { animation: none !important; }
}

.touch-module__number {
  display: flex;
  align-items: baseline;
  gap: 14px;
  margin-top: 6px;
  min-width: 0;
}

.touch-module__number strong {
  font: 600 128px/0.86 var(--tv-font-num);
  letter-spacing: -0.01em;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  transition: color 0.5s;
}

.touch-module__number strong.is-ticking {
  color: var(--tv-laser);
}

.touch-module__number small {
  font-size: 30px;
  color: var(--tv-ink-2);
}

.touch-module__summary {
  min-height: 1.3em;
  margin-top: 10px;
  font-size: 22px;
  color: var(--tv-muted);
  letter-spacing: 0.02em;
  line-height: 1.3;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.touch-module__viz {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
  margin: 14px 0 8px;
}

/* 图区占满卡片中间剩余高度，ResizeObserver 量实际宽高算 viewH，字和圆都不拉伸变形 */
.touch-module__viz-stage {
  position: relative;
  flex: 1;
  min-height: 88px;
  width: 100%;
}

.touch-module__viz-stage svg {
  position: absolute;
  inset: 0;
  display: block;
  width: 100%;
  height: 100%;
  overflow: visible;
}

.touch-viz-text {
  font-family: var(--tv-font-cn);
  font-size: 20px;
  fill: var(--tv-muted);
}

.touch-viz-text--ink {
  font-size: 22px;
  fill: var(--tv-ink);
}

.touch-viz-text--num {
  font-family: var(--tv-font-num);
  font-size: 22px;
  font-weight: 600;
}

.touch-module__legend {
  display: flex;
  flex: none;
  justify-content: space-between;
  gap: 18px;
  margin-top: 10px;
  font-size: 19px;
  color: var(--tv-muted);
  letter-spacing: 0.04em;
  white-space: nowrap;
  overflow: hidden;
}

.touch-module__legend i {
  display: inline-block;
  width: 10px;
  height: 10px;
  margin-right: 6px;
  border-radius: 50%;
}

.touch-module__legend--furnace {
  flex-wrap: wrap;
  justify-content: flex-start;
  gap: 2px 16px;
}

.touch-module__metrics {
  border-top: 1px solid var(--tv-rule);
}

/* 每栏最后一行：这栏今天有多少是 AI 自己登记的 */
.touch-module__ai {
  display: flex;
  align-items: baseline;
  justify-content: space-between;
  padding-top: 8px;
  font-size: 19px;
  color: var(--tv-muted);
  letter-spacing: 0.06em;
  white-space: nowrap;
}

.touch-module__ai b {
  margin: 0 4px;
  font: 600 24px/1 var(--tv-font-num);
  color: var(--tv-laser);
  letter-spacing: 0.02em;
}

.touch-module__ai small {
  font-size: 19px;
  color: var(--tv-muted);
}

.touch-module__ai small b {
  color: var(--tv-ink-2);
}

.touch-module__metric {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: baseline;
  gap: 0 12px;
  padding: 7px 0;
  border-bottom: 1px solid var(--tv-rule-2);
  font-size: 22px;
  color: var(--tv-ink-2);
}

.touch-module__metric-note {
  grid-column: 1 / -1;
  margin: 2px 0 -3px;
  line-height: 1.1;
  font-size: 19px;
  color: var(--tv-muted);
  letter-spacing: 0.04em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.touch-module__metric.is-noted {
  padding: 5px 0;
}

.touch-module__metric small {
  font-size: 22px;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.touch-module__metric strong {
  font: 600 32px/1 var(--tv-font-num);
  color: var(--tv-ink);
  letter-spacing: 0.02em;
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}

.touch-module__metric strong em {
  margin-left: 6px;
  font: 400 20px var(--tv-font-cn);
  color: var(--tv-muted);
  font-style: normal;
}

.touch-furnace.is-melt {
  animation: touch-ember 2.4s ease-in-out infinite;
}

.touch-bar {
  transform-origin: left;
  transform-box: fill-box;
  animation: touch-grow-x 0.9s var(--tv-ease) both;
}

.touch-bar--daily {
  transform-origin: bottom;
  animation: touch-grow-y 0.9s var(--tv-ease) both;
}

.touch-spark__line {
  stroke-dasharray: 1;
  stroke-dashoffset: 1;
  animation: touch-draw 1.6s var(--tv-ease) 0.2s forwards;
}

.touch-spark__runner {
  opacity: 0;
  animation: touch-fade-in 0.3s 1.8s forwards;
}

.touch-seg {
  transform-origin: left;
  transform-box: fill-box;
  animation: touch-grow-x 1s var(--tv-ease) both;
}

@keyframes touch-ember {
  0%, 100% { opacity: 0.45; }
  50% { opacity: 1; }
}

@keyframes touch-grow-x {
  from { transform: scaleX(0); }
  to { transform: scaleX(1); }
}

@keyframes touch-grow-y {
  from { transform: scaleY(0); }
  to { transform: scaleY(1); }
}

@keyframes touch-draw {
  to { stroke-dashoffset: 0; }
}

@keyframes touch-fade-in {
  to { opacity: 1; }
}

@keyframes touch-breathe {
  0%, 100% { opacity: 0.55; }
  50% { opacity: 1; }
}

@media (prefers-reduced-motion: reduce) {
  .touch-furnace.is-melt,
  .touch-bar,
  .touch-seg,
  .touch-spark__runner,
  .touch-module__status { animation: none !important; opacity: 1; }
  .touch-spark__line { animation: none !important; stroke-dashoffset: 0; }
  .touch-module__number strong { transition: none; }
}
</style>
