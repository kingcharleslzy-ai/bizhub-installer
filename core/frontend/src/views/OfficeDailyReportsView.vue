<script setup lang="ts">
import { MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, onMounted, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import EvidenceViewer from '@bizhub-shared/components/EvidenceViewer.vue'
import type { BusinessEvidenceItem } from '@bizhub-shared/types/business-detail'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { thumbHref, withAttachmentTitles } from '@/erpnext/documents'
import { ensureErpnextSession } from '@/erpnext/session'
import {
  erpnextFileLoader,
  useOfficeDailyCalendar,
  useOfficeDailyDay,
  type OfficeDailyMonth,
  type OfficeDailyNote,
  type OfficeDailyState,
  type OfficeDailySummary,
} from '@/erpnext/officeDaily'
import { ChevronRight } from '@lucide/vue'
import UiButton from '../components/ui/UiButton.vue'
import { privacyLocked } from '@/privacyMask'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import { useListDetail } from '../composables/useListDetail'

// 办公室 · 日报（W54）：当月和上个月两张月历并排（窄屏上下），更早的月份一行一月、点开看月历。
// 数据直读 ERPNext 扩展包报表 Office Daily Calendar：哪天收到、哪天没收到、列哪几个月都由报表定，页面只摆。
// 有日报的日子底下一条绿线；过去的日子没收到标淡黄“没收到”；以后的日子灰掉。
// 点一天右侧直接出原图（便笺上挂的文件），可左右切前后一天。
// 地址参数：?month=YYYY-MM（定年份并展开那个月）；?sel=YYYY-MM-DD 右侧详情。
type DayState = 'has' | 'miss' | 'future' | 'before' | 'today'
type DayRow = { date: string, day: number, weekday: number }
type MonthRow = OfficeDailyMonth & { dayRows: DayRow[] }

const route = useRoute()
const router = useRouter()
const { selectedKey, select, clear: clearSelection } = useListDetail()
const now = new Date()
const todayKey = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`

function monthFromQuery(value: unknown): string {
  const raw = Array.isArray(value) ? value[0] : value
  const text = String(raw || '').trim()
  return /^\d{4}-(0[1-9]|1[0-2])$/.test(text) ? text : ''
}

const queryMonth = monthFromQuery(route.query.month)
const selectedYear = ref(queryMonth ? Number(queryMonth.slice(0, 4)) : now.getFullYear())

// ---------- 读取：报表 Office Daily Calendar（一年的月历；点一天再读那天的日报和原图） ----------
const calendar = useOfficeDailyCalendar(selectedYear)
function loadData() {
  void ensureErpnextSession().then((state) => { if (state === 'ready') void calendar.reload() })
}
onMounted(loadData)
watch(selectedYear, loadData)

const summary = computed(() => (calendar.data?.result || []).find((row): row is OfficeDailySummary => row.row_kind === 'summary') || null)
// 报表已按“有内容的月份”挑好（今年到当前月为止；往年只列有日报的月），新的在前；只认这一年的，换年份时不拿上一年的数顶着。
const months = computed<MonthRow[]>(() => (calendar.data?.result || [])
  .filter((row): row is OfficeDailyMonth => row.row_kind === 'month' && row.month.startsWith(`${selectedYear.value}-`))
  .map((month) => ({ ...month, dayRows: month.days.map(dayRow) })))
const latestReportTime = computed(() => String(summary.value?.latestTime || ''))
const firstReportDate = computed(() => String(summary.value?.firstDay || ''))
const loading = computed(() => calendar.loading && !calendar.data)
const openMonths = ref<Set<string>>(new Set(queryMonth ? [queryMonth] : []))
const previewItems = ref<BusinessEvidenceItem[]>([])
const previewVisible = ref(false)

const WEEK_HEAD = ['一', '二', '三', '四', '五', '六', '日']
const WEEKDAY_NAME = ['', '周一', '周二', '周三', '周四', '周五', '周六', '周日']

function dayRow(date: string): DayRow {
  const [year, month, day] = date.split('-').map(Number)
  const weekday = new Date(year || 1970, (month || 1) - 1, day || 1).getDay()
  return { date, day: day || 0, weekday: weekday === 0 ? 7 : weekday }
}

const STATE_OF: Record<OfficeDailyState, DayState> = { received: 'has', missing: 'miss', today: 'today', future: 'future', before: 'before' }
function dayState(day: DayRow): DayState {
  return STATE_OF[summary.value?.states?.[day.date] || 'before'] || 'before'
}

function md(date: string) {
  const matched = /^\d{4}-(\d{2})-(\d{2})/.exec(date)
  return matched ? `${Number(matched[1])}/${Number(matched[2])}` : date
}

function monthName(month: string) {
  return `${Number(month.slice(5, 7))} 月`
}

function monthSummary(month: MonthRow) {
  const reported = month.received
  const missing = month.missing
  const startsHere = firstReportDate.value.startsWith(month.month) && firstReportDate.value.slice(8) !== '01'
  const parts: string[] = []
  if (!reported) {
    if (missing.length) parts.push(`还没有日报（${md(missing[0]!)}${missing.length > 1 ? `–${md(missing[missing.length - 1]!)}` : ''} 没收到）`)
    else parts.push('还没有日报')
    return parts.join('')
  }
  if (startsHere) parts.push(`${md(firstReportDate.value)} 开始收`)
  parts.push(`${reported} 天有日报`)
  if (missing.length) {
    const shown = missing.slice(0, 7).map((day) => md(day)).join('、')
    parts.push(`缺 ${shown}${missing.length > 7 ? ` 等 ${missing.length} 天` : ''}`)
  }
  return parts.join(' · ').replace('开始收 · ', '开始收，')
}

// 月历第一行空几格：按当地日期算 1 号是星期几（周一在前），和表头“一 二 … 日”对齐；
// 不用 new Date('2026-11-01') 这种写法（会当成世界时，在东八区以外差一天）。
function leadingBlanks(month: MonthRow) {
  const first = month.dayRows[0]
  return first ? first.weekday - 1 : Math.max(0, Number(month.blanks || 0))
}

const visibleMonths = months
const pairMonths = computed(() => visibleMonths.value.slice(0, 2))
const olderMonths = computed(() => visibleMonths.value.slice(2))

// 最近一份日报几点收到的（原来写在页头右边）：写在它所在那个月的月标题后面。
function latestIn(month: { month: string }) {
  const text = latestReportTime.value
  return text && text.slice(0, 7) === month.month.slice(0, 7) ? ` · 最近一份 ${md(text.slice(0, 10))} ${text.slice(11, 16)}` : ''
}

function toggleMonth(month: string) {
  const next = new Set(openMonths.value)
  if (next.has(month)) next.delete(month)
  else next.add(month)
  openMonths.value = next
}

function changeYear(delta: number) {
  selectedYear.value += delta
  const query: Record<string, any> = { ...route.query }
  delete query.month
  delete query.sel
  void router.replace({ query })
}

// ---------- 右侧详情 ----------
const allDays = computed(() => [...months.value]
  .sort((a, b) => a.month.localeCompare(b.month))
  .flatMap((month) => month.dayRows)
  .filter((day) => day.date <= todayKey))

const selectedIndex = computed(() => allDays.value.findIndex((day) => day.date === selectedKey.value))
const selectedDay = computed(() => allDays.value[selectedIndex.value] || null)
const prevDay = computed(() => (selectedIndex.value > 0 ? allDays.value[selectedIndex.value - 1] : null))
const nextDay = computed(() => (selectedIndex.value >= 0 ? allDays.value[selectedIndex.value + 1] || null : null))

// 那天的日报（报表 day）：收到的日子才去读；只认这一天的，切天时不拿上一天的图顶着。
const detailDate = computed(() => (selectedDay.value && dayState(selectedDay.value) === 'has' ? selectedDay.value.date : ''))
const dayRead = useOfficeDailyDay(detailDate)
watch(detailDate, (date) => {
  if (date) void ensureErpnextSession().then((state) => { if (state === 'ready') void dayRead.reload() })
}, { immediate: true })
// 标题行最右的刷新小图标：这一年的日历和右侧打开的那天原地再读一次（不整页重载）。
function refresh() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void calendar.reload()
    if (detailDate.value) void dayRead.reload()
  })
}
const dayReports = computed<OfficeDailyNote[]>(() => (detailDate.value
  ? (dayRead.data?.result || []).filter((note) => note.row_kind === 'note' && String(note.bizhub_office_date) === detailDate.value)
  : []))
const selectedReport = computed(() => dayReports.value[0] || null)
const selectedFile = computed(() => selectedReport.value?.files?.[0] || null)

// 发的人写系统登记名：去掉职务后缀（如“姓名会计”→姓名）；系统自己转发的不写人名。
function senderName(report: OfficeDailyNote) {
  const sender = String(report.bizhub_office_sender || '').trim()
  if (!sender || /agent|charles|系统/i.test(sender)) return ''
  return sender.replace(/(会计|出纳|经理|主管|总监|老师|助理)$/, '')
}

function groupShort(name?: string | null) {
  const text = String(name || '').trim()
  if (!text) return '群里'
  const prefix = MESSAGE_SOURCE_CONFIG.groupPrefixes.find(value => text.startsWith(value))
  return `${text.slice(prefix?.length || 0).replace(/群$/, '')}群`
}

function hmOf(value?: string | null) {
  const text = String(value || '')
  return /\d{2}:\d{2}/.exec(text.slice(11))?.[0] || ''
}

const panelTitle = computed(() => {
  const day = selectedDay.value
  if (!day) return ''
  if (dayState(day) !== 'has') return dayState(day) === 'today' ? '今天的日报还没收到' : '这天没收到日报'
  const report = selectedReport.value
  if (!report) return '正在读这天的日报'
  const name = senderName(report) || '发件人未知'
  return `${name ? `${name} ` : ''}${hmOf(report.bizhub_office_source_time)} 发到${groupShort(report.bizhub_office_group)}`
})

const panelSubtitle = computed(() => {
  const day = selectedDay.value
  if (!day) return ''
  return `${Number(day.date.slice(5, 7))} 月 ${Number(day.date.slice(8, 10))} 日 ${WEEKDAY_NAME[day.weekday] || ''}`
})

function stepLabel(day: DayRow | null | undefined, direction: 'prev' | 'next') {
  if (!day) return ''
  const suffix = dayState(day) === 'has' ? '' : dayState(day) === 'today' ? ' 今天' : ' 没收到'
  return direction === 'prev' ? `‹ ${md(day.date)}${suffix}` : `${md(day.date)}${suffix} ›`
}

function selectDay(day: DayRow) {
  if (dayState(day) === 'future' || dayState(day) === 'before') return
  select(day.date)
}

function openOriginal(report: OfficeDailyNote) {
  previewItems.value = withAttachmentTitles((report.files || []).filter((file) => file.file_url)).map((file) => ({
    key: file.name,
    title: file.title,
    alt: file.title,
    previewSource: thumbHref(file as never) || file.file_url,
    originalSource: file.file_url,
  }))
  previewVisible.value = previewItems.value.length > 0
}

// ?month= 从外面换了（总监链接、前进后退）：跟着换年份并展开那个月。
// 只认本页路由的地址参数：离开本页时按新地址换年份会误读一次。
const viewRouteName = route.name
const viewQuery = shallowRef(route.query)
watch(() => route.query, (query) => {
  if (route.name === viewRouteName) viewQuery.value = query
}, { flush: 'sync' })
watch(() => viewQuery.value.month, (raw) => {
  const month = monthFromQuery(raw)
  if (!month) return
  openMonths.value = new Set([...openMonths.value, month])
  selectedYear.value = Number(month.slice(0, 4))
})
</script>

<template>
  <div class="daily-page">
    <UiPageHeader title="日报" refresh :refreshing="Boolean(calendar.loading)" @refresh="refresh">
      <template #actions>
        <span class="daily-step" role="group" aria-label="年份">
          <UiButton aria-label="上一年" @click="changeYear(-1)">‹</UiButton>
          <span class="daily-step__label">{{ selectedYear }} 年</span>
          <UiButton aria-label="下一年" :disabled="selectedYear >= now.getFullYear()" @click="changeYear(1)">›</UiButton>
        </span>
      </template>
    </UiPageHeader>

    <ReadBlock :reads="calendar" label="日报月历">
    <div v-if="loading" class="daily-empty">正在读取</div>
    <div v-else-if="!visibleMonths.length" class="daily-empty">{{ selectedYear }} 年还没有日报</div>
    <template v-else>
      <div class="daily-pair">
        <section v-for="month in pairMonths" :key="month.month" class="daily-month" :aria-label="`${month.month.slice(0, 4)} 年 ${month.n} 月`">
          <h2 class="daily-month__head">{{ monthName(month.month) }} <span>{{ monthSummary(month) }}{{ latestIn(month) }}</span></h2>
          <div class="daily-cal">
            <div v-for="head in WEEK_HEAD" :key="head" class="daily-cal__wd">{{ head }}</div>
            <div v-for="blank in leadingBlanks(month)" :key="`b${blank}`" class="daily-cal__blank"></div>
            <button
              v-for="day in month.dayRows"
              :key="day.date"
              type="button"
              class="daily-day"
              :class="[`is-${dayState(day)}`, { 'is-selected': selectedKey === day.date }]"
              :disabled="dayState(day) === 'future' || dayState(day) === 'before'"
              @click="selectDay(day)"
            >
              {{ day.day }}
              <small v-if="dayState(day) === 'miss'">没收到</small>
              <small v-else-if="dayState(day) === 'today'">今天</small>
            </button>
          </div>
        </section>
      </div>

      <section v-if="olderMonths.length" class="daily-older" aria-label="更早的月份">
        <h2 class="daily-older__title">更早的月份</h2>
        <div v-for="month in olderMonths" :key="month.month" class="daily-older__item" :class="{ 'is-open': openMonths.has(month.month) }">
          <button type="button" class="daily-older__row" :aria-expanded="openMonths.has(month.month)" @click="toggleMonth(month.month)">
            <ChevronRight class="daily-caret" :size="14" :stroke-width="1.75" aria-hidden="true" />
            <strong>{{ monthName(month.month) }}</strong>
            <span>{{ monthSummary(month) }}</span>
          </button>
          <div v-if="openMonths.has(month.month)" class="daily-cal daily-cal--inline">
            <div v-for="head in WEEK_HEAD" :key="head" class="daily-cal__wd">{{ head }}</div>
            <div v-for="blank in leadingBlanks(month)" :key="`b${blank}`" class="daily-cal__blank"></div>
            <button
              v-for="day in month.dayRows"
              :key="day.date"
              type="button"
              class="daily-day"
              :class="[`is-${dayState(day)}`, { 'is-selected': selectedKey === day.date }]"
              :disabled="dayState(day) === 'future' || dayState(day) === 'before'"
              @click="selectDay(day)"
            >
              {{ day.day }}
              <small v-if="dayState(day) === 'miss'">没收到</small>
            </button>
          </div>
        </div>
      </section>
    </template>
    </ReadBlock>

    <UiDetailPanel :open="Boolean(selectedDay)" :title="panelTitle" :subtitle="panelSubtitle" @close="clearSelection">
      <template v-if="selectedDay">
        <ReadBlock v-if="detailDate" :reads="dayRead" label="这天的日报">
          <button v-if="selectedReport && selectedFile" type="button" class="daily-image" data-sensitive="media" aria-label="放大看日报原图" @click="!privacyLocked && openOriginal(selectedReport)">
            <img :src="thumbHref(selectedFile as never) || selectedFile.file_url" alt="日报原图" loading="lazy" decoding="async" />
          </button>
          <p v-else-if="selectedReport" class="daily-panel-muted">这份日报没有挂原图。</p>
        </ReadBlock>
        <p v-else class="daily-panel-muted">{{ dayState(selectedDay) === 'today' ? '一般下午五点多发。' : '这天群里没有认出日报。' }}</p>
        <div class="daily-panel-steps">
          <UiButton v-if="prevDay" @click="selectDay(prevDay)">{{ stepLabel(prevDay, 'prev') }}</UiButton>
          <span v-else></span>
          <UiButton v-if="nextDay" @click="selectDay(nextDay)">{{ stepLabel(nextDay, 'next') }}</UiButton>
        </div>
        <details v-if="selectedReport" class="daily-more">
          <summary>更多依据</summary>
          <p>来源：{{ selectedReport.bizhub_office_group || '-' }} · {{ senderName(selectedReport) || '发件人未知' }} · {{ String(selectedReport.bizhub_office_source_time || '').replace('T', ' ').slice(0, 16) }}</p>
          <p>怎么认出的：—</p>
          <p v-if="dayReports.length > 1">这天一共 {{ dayReports.length }} 张，这里显示第一张。</p>
        </details>
      </template>
    </UiDetailPanel>

    <EvidenceViewer :items="previewItems" :visible="previewVisible && !privacyLocked" :loader="erpnextFileLoader" title="图片预览" @close="previewVisible = false" />
  </div>
</template>

<style scoped>
/* 按月统计形态：两张月历不套框，靠留白分开；日子只用含义色（收到＝绿，没收到＝要留意，今天＝安排），以后的日子灰掉。 */
.daily-page { display: flex; min-height: 0; flex-direction: column; gap: var(--ds-space-6); }
.daily-step { display: inline-flex; align-items: center; gap: var(--ds-space-1); white-space: nowrap; }
.daily-step__label { min-width: 56px; color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); text-align: center; font-variant-numeric: tabular-nums; }
.daily-empty { padding: var(--ds-space-8) var(--ds-space-4); color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }

.daily-pair { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: var(--ds-space-8); padding-top: var(--ds-space-4); border-top: 1px solid var(--ds-line); }
.daily-month { min-width: 0; }
.daily-month__head { margin: 0 0 var(--ds-space-2); color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.daily-month__head span { margin-left: var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); }

.daily-cal { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 4px; max-width: 460px; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.daily-cal--inline { padding: 0 var(--ds-space-1) var(--ds-space-3) 28px; }
.daily-cal__wd { color: var(--ds-muted); font-size: var(--ds-fs-tag); text-align: center; }
.daily-day {
  display: flex; flex-direction: column; align-items: center; justify-content: center; gap: 1px;
  min-height: 44px; padding: 4px 0; border: 0; border-radius: var(--ds-radius); background: transparent; color: var(--ds-text);
  font: inherit; text-align: center; cursor: pointer; transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.daily-day small { color: var(--ds-warn); font-size: var(--ds-fs-tag); line-height: 1.2; }
.daily-day.is-has { background: var(--ds-success-bg); }
.daily-day.is-miss { background: var(--ds-warn-bg); }
.daily-day.is-today { background: var(--ds-plan-bg); }
.daily-day.is-today small { color: var(--ds-plan); }
.daily-day.is-future, .daily-day.is-before { color: var(--ds-muted); cursor: default; }
.daily-day:not(:disabled):hover { box-shadow: inset 0 0 0 1px var(--ds-line-strong); }
.daily-day.is-selected { box-shadow: inset 0 0 0 1.5px var(--ds-accent); }

.daily-older { min-width: 0; }
.daily-older__title { margin: 0 0 var(--ds-space-1); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.daily-older__item { border-bottom: 1px solid var(--ds-line); }
.daily-older__row {
  display: flex; align-items: center; gap: 10px; width: 100%; min-height: 44px; padding: 0 4px;
  border: 0; background: transparent; color: var(--ds-muted); font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.daily-older__row:hover { background: var(--ds-hover); }
.daily-older__row strong { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.daily-caret { flex: none; color: var(--ds-muted); transition: transform var(--ds-motion-mid) var(--ds-ease-out); }
.daily-older__item.is-open .daily-caret { transform: rotate(90deg); }

.daily-image { display: block; width: 100%; height: 360px; margin: 0 0 var(--ds-space-3); padding: 0; overflow: hidden; border: 0; border-radius: var(--ds-radius); background: var(--ds-card-soft); cursor: zoom-in; }
.daily-image img { display: block; width: 100%; height: 100%; object-fit: contain; }
.daily-panel-muted { margin: 0 0 var(--ds-space-3); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.daily-panel-steps { display: flex; justify-content: space-between; gap: var(--ds-space-2); }
.daily-more { margin-top: var(--ds-space-3); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.daily-more summary { cursor: pointer; }
.daily-more p { margin: var(--ds-space-2) 0 0; }

@media (max-width: 900px) {
  .daily-pair { grid-template-columns: minmax(0, 1fr); gap: var(--ds-space-6); }
}
@media (prefers-reduced-motion: reduce) { .daily-caret, .daily-day { transition: none; } }
</style>
