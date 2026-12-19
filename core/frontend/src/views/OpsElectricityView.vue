<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import {
  useElectricityMonthDetail,
  useElectricityPage,
  type ElectricityAccount,
  type ElectricityDay,
  type ElectricityDetail,
  type ElectricityMeter,
  type ElectricityMonth,
  type ElectricitySummary,
} from '@/erpnext/electricity'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiTag from '../components/ui/UiTag.vue'
import { type TagMeaning } from '../components/ui/tagMeaning'
import { useListDetail } from '../composables/useListDetail'
import { maskMoneyText } from '@/privacyMask'

// 办公室 · 用电（W54，从运行预警挪来）：两家公司并排看。数据直读 ERPNext 扩展包报表 Office Electricity。
// 三块：余额（一行一家 + 小曲线）、每天用电（一张图）、每月电费（一张表，月度摘要与账单明细合一）。
// 余额 < 0 标红“欠费”，不够 3 天用标黄“余额不足”——只在页面标，不推送。欠费从哪天起、每天扣多少、够用几天、
// 断了几天没拉到、每月合计和比上月多少都是报表算好的，页面只摆。
// 地址参数：?sel=bal:<公司>|month:<YYYY-MM> 右侧详情；?company=<公司> 打开那家的余额详情。
type BalanceState = { kind: 'arrears' | 'low' | 'ok', label: string, meaning: TagMeaning }

const route = useRoute()
const { selectedKey, select, clear: clearSelection } = useListDetail()

// ---------- 读取：报表 Office Electricity 整页（页头、电表、每天用电、每月电费一次给齐） ----------
const page = useElectricityPage()
const detailMonth = computed(() => (selectedKey.value.startsWith('month:') ? selectedKey.value.slice(6) : ''))
const monthDetail = useElectricityMonthDetail(detailMonth)
function loadData() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void page.reload()
    if (detailMonth.value) void monthDetail.reload()
  })
}
onMounted(loadData)
watch(detailMonth, (month) => {
  if (month) void ensureErpnextSession().then((state) => { if (state === 'ready') void monthDetail.reload() })
})

const rows = computed(() => page.data?.result || [])
const summary = computed(() => rows.value.find((row): row is ElectricitySummary => row.row_kind === 'summary') || null)
const loading = computed(() => page.loading && !page.data)
// 公司按户头键排好，两张图、表格列和详情都按这个顺序。
const companies = computed<ElectricityAccount[]>(() => [...(summary.value?.accounts || [])].sort((a, b) => a.key.localeCompare(b.key)))
const companyKeys = computed(() => companies.value.map((company) => company.key))
const meters = computed(() => new Map(rows.value.filter((row): row is ElectricityMeter => row.row_kind === 'meter').map((row) => [row.key, row])))
const dayRows = computed(() => rows.value.filter((row): row is ElectricityDay => row.row_kind === 'day'))
const monthTotals = computed(() => rows.value.filter((row): row is ElectricityMonth => row.row_kind === 'month'))

function num(value: unknown): number | null {
  if (value === null || value === undefined || value === '') return null
  const parsed = Number(value)
  return Number.isFinite(parsed) ? parsed : null
}

// 负数用真正的减号；金额两位小数带千分位，“约”多少的取整到元；隐私态定长 ****。
function yuan(value: unknown, digits = 2) {
  const parsed = num(value)
  if (parsed === null) return '-'
  const text = Math.abs(parsed).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits })
  return maskMoneyText(`${parsed < 0 ? '−' : ''}${text}`)
}

function kwh(value: unknown) {
  const parsed = num(value)
  return parsed === null ? '-' : Math.round(parsed).toLocaleString('zh-CN')
}

function md(date: unknown) {
  const matched = /^\d{4}-(\d{2})-(\d{2})/.exec(String(date ?? ''))
  return matched ? `${Number(matched[1])}/${Number(matched[2])}` : '-'
}

function monthLabel(month: string) {
  const matched = /^\d{4}-(\d{2})$/.exec(month)
  return matched ? `${Number(matched[1])} 月` : month
}

function daysBetween(from: string, to: string) {
  return Math.round((Date.parse(`${to}T00:00:00Z`) - Date.parse(`${from}T00:00:00Z`)) / 86400000)
}

function companyName(company: ElectricityAccount | undefined) {
  return String(company?.account_name || company?.key || '-')
}

// 余额走势只画报表给的“最近 30 天”那一段（和每天用电同一段），新的在前。
function recentHistory(meter: ElectricityMeter | undefined) {
  const from = summary.value?.dailyRange?.from || ''
  return (meter?.history || []).filter((point) => !from || point.date >= from)
}

// 欠费 / 余额不足用报表给的判定（近 7 天日均电费，余额不够 3 天用算不足），页面不再自己算。
function balanceState(meter: ElectricityMeter | undefined): BalanceState {
  if (meter?.arrearsSince) return { kind: 'arrears', label: '欠费', meaning: 'notice' }
  if (meter?.low) return { kind: 'low', label: '余额不足', meaning: 'notice' }
  return { kind: 'ok', label: '', meaning: 'info' }
}

const balanceRows = computed(() => companies.value.map((company) => {
  const meter = meters.value.get(company.key)
  return {
    key: company.key,
    name: companyName(company),
    balance: meter?.balance ?? null,
    date: String(meter?.latest || ''),
    perDay: meter?.average ?? null,
    state: balanceState(meter),
    spark: sparkline(recentHistory(meter)),
  }
}))

const banner = computed(() => {
  const due = companies.value.filter((company) => balanceState(meters.value.get(company.key)).kind !== 'ok')
  if (!due.length) return null
  const arrears = due.filter((company) => balanceState(meters.value.get(company.key)).kind === 'arrears')
  const parts: string[] = []
  if (arrears.length) {
    const sinceDates = arrears.map((company) => String(meters.value.get(company.key)?.arrearsSince || ''))
    const sameSince = sinceDates.every((date) => date === sinceDates[0])
    const amounts = arrears.map((company) => `${companyName(company)} ${yuan(meters.value.get(company.key)?.balance)} 元`).join('，')
    if (arrears.length > 1 && sameSince) parts.push(`${arrears.length === companies.value.length ? '两个户头' : `${arrears.length} 个户头`} ${md(sinceDates[0])} 起都欠费：${amounts}`)
    else parts.push(arrears.map((company, index) => `${companyName(company)} ${md(sinceDates[index])} 起欠费 ${yuan(meters.value.get(company.key)?.balance)} 元`).join('，'))
  }
  for (const company of due.filter((item) => balanceState(meters.value.get(item.key)).kind === 'low')) {
    const meter = meters.value.get(company.key)
    const days = meter?.remainingDays ?? null
    parts.push(`${companyName(company)}余额 ${yuan(meter?.balance)} 元，${days !== null ? `只够约 ${days} 天` : '不够 3 天'}用（每天约 ${yuan(meter?.average, 0)} 元）`)
  }
  const lastTopUp = companyKeys.value.map((key) => String(meters.value.get(key)?.topUp?.date || '')).filter(Boolean).sort().pop()
  if (lastTopUp) parts.push(`上次是 ${md(lastTopUp)} 交的`)
  return { meaning: 'notice' as TagMeaning, text: parts.join('；') }
})

// ---------- 小曲线：余额一路往下扣，交钱后跳回去 ----------
const SPARK_W = 240
const SPARK_H = 40
function sparkline(history: { date: string, amount: number | null }[]) {
  const points = [...history].reverse()
    .map((row) => ({ date: String(row.date || ''), value: num(row.amount) }))
    .filter((point): point is { date: string, value: number } => Boolean(point.date) && point.value !== null)
  if (points.length < 2) return null
  const first = points[0]!.date
  const span = Math.max(1, daysBetween(first, points[points.length - 1]!.date))
  const values = points.map((point) => point.value)
  const min = Math.min(0, ...values)
  const max = Math.max(0, ...values)
  const range = max - min || 1
  const y = (value: number) => +(2 + (SPARK_H - 4) * (1 - (value - min) / range)).toFixed(1)
  const xy = points.map((point) => ({ x: +((daysBetween(first, point.date) / span) * SPARK_W).toFixed(1), y: y(point.value) }))
  const last = xy[xy.length - 1]!
  return {
    points: xy.map((point) => `${point.x},${point.y}`).join(' '),
    zero: y(0),
    end: last,
    negative: (points[points.length - 1]?.value ?? 0) < 0,
    from: md(first),
    to: md(points[points.length - 1]!.date),
  }
}

// ---------- 每天用电 ----------
// 图按卡片实际宽度画（字不随缩放变大变小）：左边留 48 给刻度，右边留 120 给末端标签。
const chartBox = ref<HTMLElement | null>(null)
const chartWidth = ref(840)
const CHART_W = computed(() => Math.max(240, chartWidth.value - 48 - 120))
const CHART_H = 130
let chartObserver: ResizeObserver | null = null
const LINE_COLORS = ['var(--ds-chart-2)', 'var(--ds-chart-1)', 'var(--ds-chart-3)']
const dailyChart = computed(() => {
  const lines = companies.value.map((company, index) => ({
    key: company.key,
    name: companyName(company),
    color: LINE_COLORS[index % LINE_COLORS.length] || 'var(--ds-chart-2)',
    rows: dayRows.value
      .filter((row) => row.company_key === company.key)
      .map((row) => ({ date: String(row.record_date), value: num(row.usage?.total_usage_kwh) }))
      .filter((row): row is { date: string, value: number } => row.value !== null)
      .sort((a, b) => a.date.localeCompare(b.date)),
  })).filter((line) => line.rows.length)
  const dates = [...new Set(lines.flatMap((line) => line.rows.map((row) => row.date)))].sort()
  if (!dates.length) return null
  const values = lines.flatMap((line) => line.rows.map((row) => row.value))
  const step = 1000
  const low = Math.floor(Math.min(...values) / step) * step
  const high = Math.max(low + step, Math.ceil(Math.max(...values) / step) * step)
  const x = (date: string) => +((dates.length > 1 ? dates.indexOf(date) / (dates.length - 1) : 0) * CHART_W.value).toFixed(1)
  const y = (value: number) => +(CHART_H * (1 - (value - low) / (high - low))).toFixed(1)
  const ticks: number[] = []
  for (let value = low; value <= high; value += step) ticks.push(value)
  const labelEvery = Math.max(1, Math.round(dates.length / (CHART_W.value > 500 ? 5 : 3)))
  return {
    lines: lines.map((line) => {
      const last = line.rows[line.rows.length - 1]!
      return { ...line, points: line.rows.map((row) => `${x(row.date)},${y(row.value)}`).join(' '), end: { x: x(last.date), y: y(last.value), value: last.value } }
    }),
    ticks: ticks.map((value) => ({ value, y: y(value) })),
    labels: dates.filter((_, index) => index % labelEvery === 0).map((date) => ({ x: x(date), text: md(date) })),
    latest: dates[dates.length - 1] || '',
  }
})

// 两条线的末端标签太近时错开一点，不重叠。
const endLabels = computed(() => {
  const chart = dailyChart.value
  if (!chart) return []
  const labels = chart.lines.map((line) => ({ key: line.key, color: line.color, y: line.end.y + 4, text: `${line.name} ${kwh(line.end.value)}` }))
  labels.sort((a, b) => a.y - b.y)
  for (let index = 1; index < labels.length; index += 1) {
    const prev = labels[index - 1]!
    if (labels[index]!.y - prev.y < 14) labels[index]!.y = prev.y + 14
  }
  return labels
})

// 国网每天用电晚两天出数是常态；报表判定没跟上（超过两天或日期缺失）时，图上方标出来，不能看着像正常。
const usageStale = computed(() => {
  const current = summary.value
  if (!current || !current.usageDelayed) return ''
  return `每天用电没跟上：${current.usageLag === null ? '日期缺失' : `晚了 ${current.usageLag} 天`}`
})

// ---------- 每月电费 ----------
type MonthCell = { name: string, usage: number | null, charge: number | null, unitPrice: number | null }
const monthRows = computed(() => monthTotals.value.map((month) => {
  const cells: Record<string, MonthCell | undefined> = {}
  for (const key of companyKeys.value) cells[key] = month.rows.find((row) => row.company_key === key)
  return { month: month.month, cells, total: month.charge, usageTotal: month.usage, comparison: month.comparison }
}))


// ---------- 右侧详情 ----------
const selectedBalance = computed(() => {
  const key = selectedKey.value.startsWith('bal:') ? selectedKey.value.slice(4) : ''
  const company = companies.value.find((item) => item.key === key)
  if (!company) return null
  const meter = meters.value.get(key)
  const series = recentHistory(meter)
  const rows = series.slice(0, 14).map((point) => {
    const change = point.change
    let note = ''
    if (change !== null && change > 0) note = '交了钱'
    else if (change !== null && change < 0) note = `${point.gap > 1 ? `${point.gap} 天` : ''}扣 ${yuan(-change)}`
    return { key: point.name, date: point.date, value: point.amount, note, topUp: change !== null && change > 0 }
  })
  const topUp = meter?.topUp
  if (!rows.some((row) => row.topUp) && topUp) {
    rows.push({ key: topUp.name, date: topUp.date, value: topUp.amount, note: '交了钱', topUp: true })
  }
  const from = summary.value?.dailyRange?.from || ''
  const gaps = (meter?.gaps || [])
    .filter((gap) => !from || gap.to >= from)
    .map((gap) => `${md(gap.from)}–${md(gap.to)} 余额断了 ${gap.days} 天没拉到`)
  const state = balanceState(meter)
  const since = meter?.arrearsSince || ''
  return {
    company,
    name: companyName(company),
    title: `${companyName(company)}余额 ${yuan(meter?.balance)} 元${since ? `，${md(since)} 起欠费` : state.kind === 'low' ? '，不够 3 天用' : ''}`,
    rows,
    gaps,
    state,
  }
})

const selectedMonth = computed(() => {
  const row = monthRows.value.find((item) => item.month === detailMonth.value)
  if (!row) return null
  const diffText = row.comparison ? `，比 ${monthLabel(row.comparison.month)}${row.comparison.less ? '少' : '多'} ${yuan(row.comparison.amount)} 元` : ''
  return {
    row,
    title: `${monthLabel(row.month)}两家用电 ${kwh(row.usageTotal)} 度，电费 ${yuan(row.total)} 元${diffText}`,
    companies: companies.value.map((company) => {
      const cell = row.cells[company.key]
      return { key: company.key, name: companyName(company), company, cell, perKwh: cell?.unitPrice ?? null }
    }),
  }
})

// 那个月的国网账单明细（报表 month_detail）：只认这个月、这家的记录，换月时不拿上一个月的数顶着。
function monthRecord(entry: { company: ElectricityAccount, cell: MonthCell | undefined }): ElectricityDetail | null {
  const list = (monthDetail.data?.result || []).filter((row) => row.company_key === entry.company.key && String(row.record_date).startsWith(detailMonth.value))
  return list.find((row) => row.name === entry.cell?.name) || list[0] || null
}

function billFacts(entry: { company: ElectricityAccount, cell: MonthCell | undefined }) {
  const record = monthRecord(entry)
  const bill = record?.sections.bill?.values || {}
  const monthly = record?.sections.summary?.values || {}
  const analysis = record?.analysis
  const facts: string[] = []
  if (num(bill.power_factor_adjustment_yuan) !== null) facts.push(`力调 ${yuan(bill.power_factor_adjustment_yuan, 2)} 元`)
  facts.push(num(analysis?.efficiency_score) !== null ? `能效分 ${analysis?.efficiency_score}` : '能效分还没出')
  facts.push(num(analysis?.industry_ranking_percent) !== null ? `行业排名前 ${analysis?.industry_ranking_percent}%` : '行业排名还没出')
  if (num(bill.transformer_loss_charge_yuan) !== null) facts.push(`变损费 ${yuan(bill.transformer_loss_charge_yuan, 2)} 元`)
  if (monthly.meter_read_time) facts.push(`抄表 ${md(monthly.meter_read_time)} ${String(monthly.meter_read_time).slice(11, 16)}`)
  const masked = record?.account_label_masked || entry.company.account_label_masked
  const tail = record?.user_id_tail || entry.company.user_id_tail
  if (masked) facts.push(`户名 ${masked}`)
  if (tail) facts.push(`户号尾号 ${tail}`)
  return facts
}

// ?company=<公司>：总监直接点名一家时，打开这家的余额详情。
watch([() => route.query.company, companies], ([raw]) => {
  const key = String(Array.isArray(raw) ? raw[0] : raw || '').trim()
  if (!key || selectedKey.value || !companies.value.some((company) => company.key === key)) return
  select(`bal:${key}`)
}, { immediate: true })

onMounted(() => {
  if (typeof ResizeObserver === 'undefined') return
  chartObserver = new ResizeObserver((entries) => {
    const width = entries[0]?.contentRect.width
    if (width) chartWidth.value = Math.round(width)
  })
  if (chartBox.value) chartObserver.observe(chartBox.value)
})

watch(chartBox, (element) => {
  chartObserver?.disconnect()
  if (element) chartObserver?.observe(element)
})

onBeforeUnmount(() => chartObserver?.disconnect())
</script>

<template>
  <div class="elec-page">
    <UiPageHeader title="用电" refresh :refreshing="Boolean(page.loading)" @refresh="loadData" />

    <ReadBlock :reads="page" label="用电">
    <div class="elec-body">
    <div v-if="banner" class="elec-banner">
      <UiTag :meaning="banner.meaning">该交电费了</UiTag>
      <span>{{ banner.text }}</span>
    </div>

    <section class="elec-card" aria-label="余额">
      <h2 class="elec-card__title">余额</h2>
      <div v-if="loading" class="elec-empty">正在读取</div>
      <div v-else-if="!balanceRows.length" class="elec-empty">还没有用电数据</div>
      <button
        v-for="row in balanceRows"
        :key="row.key"
        type="button"
        class="elec-balance"
        :class="{ 'is-selected': selectedKey === `bal:${row.key}` }"
        @click="select(`bal:${row.key}`)"
      >
        <strong class="elec-balance__name">{{ row.name }}</strong>
        <span class="elec-balance__spark">
          <svg v-if="row.spark" :viewBox="`0 -2 ${SPARK_W} ${SPARK_H + 4}`" preserveAspectRatio="none" aria-hidden="true">
            <line x1="0" :x2="SPARK_W" :y1="row.spark.zero" :y2="row.spark.zero" class="elec-zero" />
            <polyline :points="row.spark.points" class="elec-spark-line" />
            <circle :cx="row.spark.end.x" :cy="row.spark.end.y" r="3" :class="row.spark.negative ? 'elec-dot-bad' : 'elec-dot'" />
          </svg>
        </span>
        <span class="elec-balance__value">
          余额 <b :class="{ 'is-negative': (row.balance ?? 0) < 0 }">{{ yuan(row.balance) }} 元</b>
          <span class="elec-muted"> · {{ md(row.date) }}</span>
          <UiTag v-if="row.state.label" :meaning="row.state.meaning" class="elec-balance__tag">{{ row.state.label }}</UiTag>
          <small v-if="row.perDay" class="elec-balance__sub">每天扣约 {{ yuan(row.perDay ? Math.round(row.perDay / 100) * 100 : null, 0) }} 元</small>
        </span>
        <span class="elec-balance__per elec-muted">{{ row.perDay ? `每天扣约 ${yuan(Math.round(row.perDay / 100) * 100, 0)} 元` : '' }}</span>
        <span class="elec-caret" aria-hidden="true">›</span>
      </button>
      <p v-if="balanceRows[0]?.spark" class="elec-note">小曲线是 {{ balanceRows[0].spark.from }} 到 {{ balanceRows[0].spark.to }} 的余额，虚线是 0；交钱后会跳回去。</p>
    </section>

    <section ref="chartBox" class="elec-card" aria-label="每天用电">
      <div class="elec-card__head">
        <h2 class="elec-card__title">每天用电 <small>度<template v-if="dailyChart"> · 最近 30 天，国网晚两天出数，最新到 {{ md(dailyChart.latest) }}</template></small></h2>
        <UiTag v-if="usageStale" meaning="notice">{{ usageStale }}</UiTag>
        <span v-if="dailyChart" class="elec-legend">
          <span v-for="line in dailyChart.lines" :key="line.key"><i :style="{ background: line.color }"></i>{{ line.name }}</span>
        </span>
      </div>
      <div v-if="!dailyChart" class="elec-empty">{{ loading ? '正在读取' : '还没有每天用电数据' }}</div>
      <svg v-else class="elec-chart" :viewBox="`-48 -10 ${CHART_W + 168} ${CHART_H + 30}`" role="img" aria-label="每天用电曲线">
        <g v-for="tick in dailyChart.ticks" :key="tick.value">
          <line x1="0" :x2="CHART_W" :y1="tick.y" :y2="tick.y" class="elec-grid" />
          <text x="-8" :y="tick.y + 4" text-anchor="end" class="elec-axis">{{ kwh(tick.value) }}</text>
        </g>
        <g v-for="line in dailyChart.lines" :key="line.key">
          <polyline :points="line.points" fill="none" :stroke="line.color" stroke-width="1.8" />
          <circle :cx="line.end.x" :cy="line.end.y" r="3" :fill="line.color" />
        </g>
        <text v-for="label in endLabels" :key="label.key" :x="CHART_W + 8" :y="label.y" class="elec-end" :fill="label.color">{{ label.text }}</text>
        <text v-for="label in dailyChart.labels" :key="label.text" :x="label.x" :y="CHART_H + 18" text-anchor="middle" class="elec-axis">{{ label.text }}</text>
      </svg>
    </section>

    <section class="elec-card" aria-label="每月电费">
      <h2 class="elec-card__title">每月电费</h2>
      <table v-if="monthRows.length" class="elec-table">
        <thead>
          <tr>
            <th>月份</th>
            <template v-for="(company, index) in companies" :key="companyKeys[index]">
              <th class="is-num elec-col-use">{{ companyName(company) }} 用电</th>
              <th class="is-num">{{ companyName(company) }} 电费</th>
            </template>
            <th class="is-num">两家电费</th>
            <th class="elec-col-caret"></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="row in monthRows"
            :key="row.month"
            :class="{ 'is-selected': selectedKey === `month:${row.month}` }"
            tabindex="0"
            @click="select(`month:${row.month}`)"
            @keydown.enter="select(`month:${row.month}`)"
          >
            <td>{{ monthLabel(row.month) }}</td>
            <template v-for="key in companyKeys" :key="key">
              <td class="is-num elec-col-use">{{ kwh(row.cells[key]?.usage) }} 度</td>
              <td class="is-num">{{ yuan(row.cells[key]?.charge) }} 元<small class="elec-cell-sub">{{ kwh(row.cells[key]?.usage) }} 度</small></td>
            </template>
            <td class="is-num"><b>{{ yuan(row.total) }} 元</b></td>
            <td class="elec-col-caret elec-caret">›</td>
          </tr>
        </tbody>
      </table>
      <div v-else-if="!loading" class="elec-empty">还没有每月电费</div>
    </section>
    </div>
    </ReadBlock>

    <UiDetailPanel :open="Boolean(selectedBalance)" :title="selectedBalance?.title || ''" :subtitle="selectedBalance ? `${selectedBalance.name} · 余额` : ''" @close="clearSelection">
      <template v-if="selectedBalance">
        <table class="elec-table elec-table--panel">
          <tbody>
            <tr v-for="row in selectedBalance.rows" :key="row.key">
              <td class="elec-muted">{{ md(row.date) }}</td>
              <td class="is-num" :class="{ 'is-negative': (row.value ?? 0) < 0 }">{{ yuan(row.value) }} 元</td>
              <td class="is-num" :class="row.topUp ? 'is-positive' : 'elec-muted'">{{ row.note }}</td>
            </tr>
          </tbody>
        </table>
        <p v-for="gap in selectedBalance.gaps" :key="gap" class="elec-panel-note">{{ gap }}（用电量没断）。</p>
        <details class="elec-more">
          <summary>更多依据</summary>
          <p>户名 {{ selectedBalance.company.account_label_masked || '-' }} · 户号尾号 {{ selectedBalance.company.user_id_tail || '-' }}</p>
          <p>余额是国网页面上的账户余额，每天早上拉一次；每天扣多少是最近 7 天的平均电费（国网没给日电费时按上个月单价折算）。</p>
        </details>
      </template>
    </UiDetailPanel>

    <UiDetailPanel :open="Boolean(selectedMonth)" :title="selectedMonth?.title || ''" :subtitle="selectedMonth ? `${monthLabel(selectedMonth.row.month)} · 国网账单` : ''" @close="clearSelection">
      <template v-if="selectedMonth">
        <table class="elec-table elec-table--panel">
          <tbody>
            <tr v-for="entry in selectedMonth.companies" :key="entry.key">
              <td>{{ entry.name }}</td>
              <td class="is-num">{{ kwh(entry.cell?.usage) }} 度</td>
              <td class="is-num">{{ yuan(entry.cell?.charge, 2) }} 元</td>
              <td class="is-num elec-muted">{{ entry.perKwh ? `每度 ${yuan(entry.perKwh, 2)}` : '' }}</td>
            </tr>
          </tbody>
        </table>
        <details class="elec-more">
          <summary>更多依据</summary>
          <ReadBlock :reads="monthDetail" label="国网账单明细">
            <p v-for="entry in selectedMonth.companies" :key="entry.key">{{ entry.name }}：{{ billFacts(entry).join(' · ') }}</p>
          </ReadBlock>
        </details>
      </template>
    </UiDetailPanel>
  </div>
</template>

<style scoped>
.elec-page {
  display: flex;
  min-height: 0;
  flex-direction: column;
  gap: var(--ds-space-6);
}

.elec-muted {
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

/* 按月统计形态：三段（余额、每天用电、每月电费）不套框，靠留白和细线分开。 */
.elec-body {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-6);
}

.elec-banner {
  display: flex;
  align-items: center;
  align-self: flex-start;
  gap: var(--ds-space-2);
  padding: 7px 12px;
  border-radius: var(--ds-radius);
  background: var(--ds-warn-bg);
  color: var(--ds-warn);
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-medium);
}

.elec-card {
  min-width: 0;
}

.elec-card__title {
  display: flex;
  align-items: baseline;
  gap: var(--ds-space-2);
  margin: 0 0 var(--ds-space-1);
  color: var(--ds-text);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}

.elec-card__title small {
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-regular);
}

.elec-card__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--ds-space-3);
  margin-bottom: var(--ds-space-2);
}

.elec-card__head .elec-card__title {
  margin: 0;
}

.elec-legend {
  display: flex;
  gap: var(--ds-space-4);
  margin-left: auto;
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

.elec-legend i {
  display: inline-block;
  width: 8px;
  height: 8px;
  margin-right: 5px;
  border-radius: 2px;
}

.elec-empty {
  padding: var(--ds-space-6) var(--ds-space-4);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  text-align: center;
}

.elec-balance {
  display: grid;
  grid-template-columns: 56px 240px minmax(0, 1fr) auto 14px;
  align-items: center;
  gap: var(--ds-space-4);
  width: 100%;
  padding: 8px var(--ds-space-2);
  border: 0;
  background: transparent;
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  text-align: left;
  cursor: pointer;
}

.elec-balance {
  border-top: 1px solid var(--ds-line);
}

.elec-balance:hover,
.elec-balance.is-selected,
.elec-table tbody tr:hover,
.elec-table tbody tr.is-selected {
  background: var(--ds-hover);
}

.elec-balance__name {
  font-weight: var(--ds-weight-medium);
}

.elec-balance__spark svg {
  display: block;
  width: 240px;
  height: 40px;
  overflow: visible;
}

.elec-balance__value b {
  font-weight: var(--ds-weight-medium);
}

.elec-balance__tag {
  margin-left: var(--ds-space-2);
}

.elec-balance__sub {
  display: none;
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

.is-negative {
  color: var(--ds-danger);
}

.is-positive {
  color: var(--ds-success);
}

.elec-zero {
  stroke: var(--ds-line-strong);
  stroke-dasharray: 3 3;
  stroke-width: 0.8;
}

.elec-spark-line {
  fill: none;
  stroke: var(--ds-muted);
  stroke-width: 1.4;
}

.elec-dot {
  fill: var(--ds-muted);
}

.elec-dot-bad {
  fill: var(--ds-bar-risk);
}

.elec-caret {
  color: var(--ds-muted);
  text-align: right;
}

.elec-note {
  margin: 0;
  padding: 4px var(--ds-space-2) var(--ds-space-2);
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

.elec-chart {
  display: block;
  width: 100%;
  height: auto;
}

.elec-grid {
  stroke: var(--ds-line);
  stroke-width: 0.8;
}

.elec-axis {
  fill: var(--ds-muted);
  font-size: 11px;
}

.elec-end {
  font-size: var(--ds-fs-tag);
}

.elec-table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--ds-fs-caption);
  font-variant-numeric: tabular-nums;
}

.elec-table th,
.elec-table td {
  padding: 8px var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line);
  text-align: left;
  white-space: nowrap;
}

.elec-table thead,
.elec-table tbody td {
  background: transparent;
}

.elec-table th {
  color: var(--ds-muted);
  font-weight: var(--ds-weight-regular);
}

.elec-table tbody tr {
  cursor: pointer;
}

.elec-table tbody tr:last-child td {
  border-bottom: 0;
}

.elec-table b {
  font-weight: var(--ds-weight-medium);
}

.elec-table .is-num {
  text-align: right;
}

.elec-col-caret {
  width: 14px;
}

.elec-cell-sub {
  display: none;
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
}

.elec-table--panel tbody tr {
  cursor: default;
}

.elec-panel-note {
  margin: var(--ds-space-3) 0 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.elec-more {
  margin-top: var(--ds-space-3);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.elec-more summary {
  cursor: pointer;
}

.elec-more p {
  margin: var(--ds-space-2) 0 0;
  overflow-wrap: anywhere;
}

@media (max-width: 1024px) {
  .elec-balance {
    grid-template-columns: 48px 160px minmax(0, 1fr) 14px;
  }

  .elec-balance__spark svg {
    width: 160px;
  }

  .elec-balance__per {
    display: none;
  }

  .elec-balance__sub {
    display: block;
  }
}

@media (max-width: 768px) {
  .elec-balance {
    grid-template-columns: 40px 110px minmax(0, 1fr) 12px;
    gap: var(--ds-space-2);
  }

  .elec-balance__spark svg {
    width: 110px;
  }

  .elec-col-use {
    display: none;
  }

  .elec-cell-sub {
    display: block;
  }

  .elec-table th,
  .elec-table td {
    padding: 8px 4px;
  }
}
</style>
