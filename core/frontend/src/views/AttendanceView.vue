<script setup lang="ts">
import { computed, onMounted, shallowRef, watch } from 'vue'
import { RouterLink, useRoute, useRouter } from 'vue-router'
import { snapshotDateTime } from '@bizhub-shared/snapshotFreshness'
import { ensureErpnextSession } from '../erpnext/session'
import { useAttendance, useAttendancePerson, type AttendancePerson, type AttendanceSummary } from '../erpnext/office'
import UiButton from '../components/ui/UiButton.vue'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiStatRow from '../components/ui/UiStatRow.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import { useListDetail } from '../composables/useListDetail'

// 办公室 · 考勤（W54，原考勤汇总与考勤记录合成一页）。数据直读 ERPNext 扩展包报表 Office Attendance，每格怎么判在报表里。
// 默认一周：每人一行、周一到周日 7 个大格写上下班时间；迟到、只打一次卡浅黄，没打卡浅灰，生长车间夜班浅蓝
// （前一天只打上班卡、第二天只打下班卡，算一次夜班，不算少打卡）。今天还没下班不标黄。不认放假日（用户拍板），照旧标。
// 整月：每人一行四个数（上班天数 / 迟到 / 只打一次卡 / 没打卡），点人右侧看这个人这个月的大格月历。
// 地址参数：?view=month；?week=YYYY-MM-DD（那周周一）；?month=YYYY-MM；?department=；?sel=员工；
// 旧链接的 ?date_from= / ?date_to= 照样认：7 天以内看那一周，更长看 date_from 那个月。
type CellKind = 'normal' | 'late' | 'single' | 'none' | 'night' | 'nightAfter' | 'nightCont' | 'today' | 'future' | 'nodata'
type Cell = { date: string, kind: CellKind, inTime: string, outTime: string, label: string }
type Person = { key: string, name: string, department: string }
type Counts = { work: number, nights: number, late: number, single: number, none: number }

const route = useRoute()
const router = useRouter()
const { selectedKey, select, clear: clearSelection } = useListDetail()

function dateKey(date: Date) {
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`
}
function parseDate(text: string) {
  const [year, month, day] = text.split('-').map(Number)
  return new Date(year || 1970, (month || 1) - 1, day || 1)
}
function addDays(text: string, days: number) {
  const date = parseDate(text)
  date.setDate(date.getDate() + days)
  return dateKey(date)
}
function mondayOf(text: string) {
  const date = parseDate(text)
  const offset = (date.getDay() + 6) % 7
  date.setDate(date.getDate() - offset)
  return dateKey(date)
}
function monthDays(month: string) {
  const [year, number] = month.split('-').map(Number)
  const count = new Date(year || 1970, number || 1, 0).getDate()
  return Array.from({ length: count }, (_, index) => `${month}-${String(index + 1).padStart(2, '0')}`)
}
function md(text: string) {
  return `${Number(text.slice(5, 7))}/${Number(text.slice(8, 10))}`
}
function monthName(month: string) {
  return `${Number(month.slice(5, 7))} 月`
}
function firstQuery(value: unknown) {
  return String(Array.isArray(value) ? value[0] : value ?? '').trim()
}
function validDate(value: unknown) {
  const text = firstQuery(value)
  return /^\d{4}-\d{2}-\d{2}$/.test(text) ? text : ''
}
function validMonth(value: unknown) {
  const text = firstQuery(value)
  return /^\d{4}-(0[1-9]|1[0-2])$/.test(text) ? text : ''
}

const todayKey = dateKey(new Date())
const thisWeek = mondayOf(todayKey)
const thisMonth = todayKey.slice(0, 7)
const WEEK_NAMES = ['周一', '周二', '周三', '周四', '周五', '周六', '周日']

// 地址 → 看哪一周 / 哪个月。只认本页路由的地址参数：离开本页时不按新地址误读一次。
const viewRouteName = route.name
const viewQuery = shallowRef(route.query)
watch(() => route.query, (query) => {
  if (route.name === viewRouteName) viewQuery.value = query
}, { flush: 'sync' })
const viewMode = computed<'week' | 'month'>(() => {
  if (firstQuery(viewQuery.value.view) === 'month') return 'month'
  if (firstQuery(viewQuery.value.view) === 'week' || validDate(viewQuery.value.week)) return 'week'
  if (validMonth(viewQuery.value.month)) return 'month'
  const from = validDate(viewQuery.value.date_from)
  const to = validDate(viewQuery.value.date_to)
  if (from && to && (parseDate(to).getTime() - parseDate(from).getTime()) / 86400000 > 6) return 'month'
  return 'week'
})
const weekStart = computed(() => {
  const week = validDate(viewQuery.value.week)
  if (week) return mondayOf(week)
  const from = validDate(viewQuery.value.date_from)
  return from ? mondayOf(from) : thisWeek
})
const monthKey = computed(() => validMonth(viewQuery.value.month) || validDate(viewQuery.value.date_from).slice(0, 7) || thisMonth)
const department = computed(() => firstQuery(route.query.department))

function writeQuery(patch: Record<string, string | undefined>) {
  const query: Record<string, any> = { ...route.query }
  delete query.date_from
  delete query.date_to
  for (const [key, value] of Object.entries(patch)) {
    if (value) query[key] = value
    else delete query[key]
  }
  void router.replace({ query })
}

// 一周属于哪个月（#1204）：本周按今天所在的月；其它周按周四所在的月（常见周历规则）。
// 月初本周的周一还在上个月，原来用周一的月份，切整月 / 点人员日历会跳到上个月。
function monthOfWeek(start: string) {
  return start === thisWeek ? thisMonth : addDays(start, 3).slice(0, 7)
}

function setView(mode: string) {
  if (mode === 'month') {
    const month = monthOfWeek(weekStart.value)
    writeQuery({ view: 'month', week: undefined, month: month === thisMonth ? undefined : month })
    return
  }
  writeQuery({ view: undefined, month: undefined, week: monthKey.value === thisMonth ? undefined : mondayOf(`${monthKey.value}-01`) })
}
function shiftWeek(delta: number) {
  const next = delta === 0 ? thisWeek : addDays(weekStart.value, delta * 7)
  writeQuery({ week: next === thisWeek ? undefined : next })
}
function shiftMonth(delta: number) {
  const [year, month] = monthKey.value.split('-').map(Number)
  const date = new Date(year || 1970, (month || 1) - 1 + delta, 1)
  const next = `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}`
  writeQuery({ view: 'month', month: next === thisMonth ? undefined : next })
}
function clearDepartment() {
  writeQuery({ department: undefined })
}

// ---------- 读取：扩展包报表 Office Attendance（每人每格怎么判、部门和顺序、导入情况都在报表里） ----------
const range = computed(() => (viewMode.value === 'week'
  ? { start: weekStart.value, end: addDays(weekStart.value, 6) }
  : { start: `${monthKey.value}-01`, end: addDays(`${monthKey.value}-01`, monthDays(monthKey.value).length - 1) }))
const attendance = useAttendance(range)
function loadData() {
  void ensureErpnextSession().then((state) => { if (state === 'ready') void attendance.reload() })
}
onMounted(loadData)
watch(range, loadData)
const summary = computed(() => (attendance.data?.result || []).find((row): row is AttendanceSummary => row.row_kind === 'summary') || null)
const personRows = computed(() => (attendance.data?.result || []).filter((row): row is AttendancePerson => row.row_kind === 'person'))
const loading = computed(() => attendance.loading)
const overview = summary
const error = computed(() => (attendance.error ? '考勤没读到' : ''))

const people = computed<Person[]>(() => personRows.value.map((row) => ({ key: row.person.key, name: row.person.name, department: row.person.department })))
const cellsByPerson = computed(() => new Map(personRows.value.map((row) => [row.person.key, row])))

function sortPeople(list: Person[]) {
  return [...list].sort((a, b) => (a.name < b.name ? -1 : a.name > b.name ? 1 : 0))
}

const groups = computed(() => {
  const order = summary.value?.departmentOrder || []
  const list = department.value ? people.value.filter((person) => person.department === department.value) : people.value
  const names = [...new Set(list.map((person) => person.department))]
    .sort((a, b) => {
      const left = order.indexOf(a)
      const right = order.indexOf(b)
      return (left < 0 ? 99 : left) - (right < 0 ? 99 : right) || a.localeCompare(b, 'zh-CN')
    })
  return names.map((name) => ({ name: name || '未分部门', people: sortPeople(list.filter((person) => person.department === name)) }))
})

const weekDates = computed(() => Array.from({ length: 7 }, (_, index) => addDays(weekStart.value, index)))
const weekRows = computed(() => groups.value.map((group) => ({
  ...group,
  rows: group.people.map((person) => ({ person, cells: (cellsByPerson.value.get(person.key)?.cells || []) as Cell[] })),
})))

const monthDates = computed(() => monthDays(monthKey.value))
const monthRows = computed(() => groups.value.map((group) => ({
  ...group,
  rows: group.people.map((person) => ({ person, counts: cellsByPerson.value.get(person.key)?.count || { work: 0, nights: 0, late: 0, single: 0, none: 0 } })),
})))

// 顶上那排数（原来写在页头右边的一句）：这段时间多少人、迟到、只打一次卡、没打卡。
const headerSummary = computed(() => {
  if (loading.value && !summary.value) return null
  const listed = new Set(groups.value.flatMap((group) => group.people.map((person) => person.key)))
  const total = personRows.value.filter((row) => listed.has(row.person.key))
    .reduce((sum, row) => ({ late: sum.late + row.count.late, single: sum.single + row.count.single, none: sum.none + row.count.none }), { late: 0, single: 0, none: 0 })
  const scope = viewMode.value === 'week'
    ? (weekStart.value === thisWeek ? '本周' : `${md(weekStart.value)}–${md(addDays(weekStart.value, 6))}`)
    : monthName(monthKey.value)
  return { scope, people: listed.size, ...total }
})

const syncLine = computed(() => {
  const sync = summary.value?.sync
  if (!sync) return ''
  const parts: string[] = []
  if (sync.lag > 0) parts.push(`得力考勤落后 ${sync.lag} 天`)
  if (sync.missing.length) parts.push(`${sync.missing.slice(0, 4).map((date) => md(date)).join('、')}${sync.missing.length > 4 ? ` 等 ${sync.missing.length} 天` : ''}没导入`)
  if (sync.incomplete.length) parts.push(`${sync.incomplete.length} 天人数对不上`)
  return parts.join('；')
})

const WEEK_TABS = [{ key: 'week', label: '一周' }, { key: 'month', label: '整月' }]

// ---------- 右侧：这个人这个月 ----------
const drawerMonth = computed(() => (viewMode.value === 'month' ? monthKey.value : monthOfWeek(weekStart.value)))
const selectedPerson = computed(() => people.value.find((person) => person.key === selectedKey.value) || null)
const drawerKey = computed(() => selectedPerson.value?.key || '')
const drawerRange = computed(() => ({ start: `${drawerMonth.value}-01`, end: addDays(`${drawerMonth.value}-01`, monthDays(drawerMonth.value).length - 1) }))
const drawerRead = useAttendancePerson(drawerKey, drawerRange)
watch([drawerKey, drawerRange], ([key]) => {
  if (key) void ensureErpnextSession().then((state) => { if (state === 'ready') void drawerRead.reload() })
}, { immediate: true })

// 标题行最右的刷新小图标：这一段考勤和右侧打开的这个人原地再读一次（不整页重载）。
function refresh() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    void attendance.reload()
    if (drawerKey.value) void drawerRead.reload()
  })
}

const drawer = computed(() => {
  const person = selectedPerson.value
  if (!person) return null
  const month = drawerMonth.value
  const row = (drawerRead.data?.result || []).find((item): item is AttendancePerson => item.row_kind === 'person' && item.person.key === person.key) || null
  const ready = Boolean(row)
  const cells = (row?.cells || monthDays(month).map((date) => ({ date, kind: 'nodata', label: '', inTime: '', outTime: '' }))) as Cell[]
  const counts = row?.count || { work: 0, nights: 0, late: 0, single: 0, none: 0 }
  const blanks = row?.blanks ?? (parseDate(`${month}-01`).getDay() + 6) % 7
  const grace = row?.lateGraceMinutes ?? summary.value?.lateGraceMinutes
  return {
    person,
    ready,
    cells,
    blanks,
    title: `${person.name} ${monthName(month)}上班 ${counts.work} 天${counts.nights ? `（夜班 ${counts.nights}）` : ''}，迟到 ${counts.late} 次，只打一次卡 ${counts.single} 次，没打卡 ${counts.none} 天`,
    subtitle: `${person.department || '未分部门'} · ${monthName(month)}`,
    evidence: [
      row?.shift ? `班次 ${row.shift.replace(/^[^/]*\/\s*/, '')}` : '',
      `迟到 ${grace ?? 10} 分钟内不算；只打一次卡那天得力不算工时`,
      row?.results?.length ? `得力原始结果：${row.results.map(([name, count]) => `${name} ${count} 天`).join('、')}` : '',
      row?.latestImport ? `最近一次导入 ${snapshotDateTime(row.latestImport)}` : '',
    ].filter(Boolean),
  }
})

function cellClass(cell: Cell) {
  return `is-${cell.kind}`
}
</script>

<template>
  <div class="att-page">
    <UiPageHeader title="考勤" refresh :refreshing="Boolean(attendance.loading)" @refresh="refresh">
      <template #actions>
        <UiTabs :tabs="WEEK_TABS" :model-value="viewMode" aria-label="一周或整月" @update:model-value="setView" />
        <span v-if="viewMode === 'week'" class="att-step" role="group" aria-label="切换周">
          <UiButton @click="shiftWeek(-1)">‹ 上一周</UiButton>
          <UiButton :disabled="weekStart === thisWeek" @click="shiftWeek(0)">本周</UiButton>
          <UiButton :disabled="weekStart >= thisWeek" @click="shiftWeek(1)">下一周 ›</UiButton>
        </span>
        <span v-else class="att-step" role="group" aria-label="切换月份">
          <UiButton aria-label="上个月" @click="shiftMonth(-1)">‹</UiButton>
          <span class="att-step__label">{{ monthName(monthKey) }}</span>
          <UiButton aria-label="下个月" :disabled="monthKey >= thisMonth" @click="shiftMonth(1)">›</UiButton>
        </span>
        <UiButton variant="secondary" :to="{ path: '/agents', query: { agent: 'models', sel: 'src:deli_attendance' } }">看得力考勤</UiButton>
      </template>
    </UiPageHeader>

    <UiStatRow v-if="headerSummary" label="考勤汇总">
      <div class="ui-stat"><span>{{ headerSummary.scope }}</span><b>{{ headerSummary.people }}<small>人</small></b></div>
      <div class="ui-stat" :class="{ 'is-notice': headerSummary.late > 0 }"><span>迟到</span><b>{{ headerSummary.late }}<small>次</small></b></div>
      <div class="ui-stat" :class="{ 'is-notice': headerSummary.single > 0 }"><span>只打一次卡</span><b>{{ headerSummary.single }}<small>次</small></b></div>
      <div class="ui-stat" :class="{ 'is-notice': headerSummary.none > 0 }"><span>没打卡</span><b>{{ headerSummary.none }}<small>人次</small></b></div>
    </UiStatRow>
    <p v-if="error" class="att-alert">{{ error }} <button type="button" class="att-text-button" @click="loadData">再试一次</button></p>
    <p v-if="syncLine" class="att-sync">{{ syncLine }}</p>
    <p v-if="department" class="att-filter">只看{{ department }} <button type="button" class="att-text-button" @click="clearDepartment">看全部</button></p>

    <section class="att-card" :class="{ 'is-loading': loading }" aria-label="考勤">
      <div v-if="loading && !overview" class="att-empty">正在读取</div>
      <div v-else-if="!groups.length" class="att-empty">这段时间没有考勤</div>

      <table v-else-if="viewMode === 'week'" class="att-week">
        <thead>
          <tr>
            <th class="att-who"></th>
            <th v-for="(date, index) in weekDates" :key="date">{{ WEEK_NAMES[index] }} {{ md(date) }}<template v-if="date === todayKey"> · 今天</template></th>
          </tr>
        </thead>
        <tbody v-for="group in weekRows" :key="group.name">
          <tr class="att-group"><td colspan="8">{{ group.name }} · {{ group.people.length }} 人</td></tr>
          <tr v-for="row in group.rows" :key="row.person.key">
            <td class="att-who">
              <button type="button" class="att-name" :class="{ 'is-selected': selectedKey === row.person.key }" @click="select(row.person.key)">{{ row.person.name }}</button>
            </td>
            <td v-for="cell in row.cells" :key="cell.date" class="att-cell" :class="cellClass(cell)">
              <span v-if="cell.inTime && cell.outTime" class="att-tm"><span>{{ cell.inTime }}</span><span class="att-dash">–</span><span>{{ cell.outTime }}</span></span>
              <span v-else-if="cell.inTime || cell.outTime" class="att-tm">{{ cell.inTime || cell.outTime }}</span>
              <span v-if="cell.label" class="att-lb">{{ cell.label }}</span>
            </td>
          </tr>
        </tbody>
      </table>

      <table v-else class="att-month">
        <thead>
          <tr>
            <th>{{ monthName(monthKey) }}</th>
            <th class="is-num">上班</th>
            <th class="is-num">迟到</th>
            <th class="is-num">只打一次卡</th>
            <th class="is-num">没打卡</th>
            <th class="att-caret-col"></th>
          </tr>
        </thead>
        <tbody v-for="group in monthRows" :key="group.name">
          <tr class="att-group"><td colspan="6">{{ group.name }} · {{ group.people.length }} 人</td></tr>
          <tr
            v-for="row in group.rows"
            :key="row.person.key"
            class="att-month__row"
            :class="{ 'is-selected': selectedKey === row.person.key }"
            tabindex="0"
            @click="select(row.person.key)"
            @keydown.enter="select(row.person.key)"
          >
            <td>{{ row.person.name }}</td>
            <td class="is-num">{{ row.counts.work }} 天<span v-if="row.counts.nights" class="att-muted"> · 夜班 {{ row.counts.nights }}</span></td>
            <td class="is-num" :class="row.counts.late ? 'is-warn' : 'att-muted'">{{ row.counts.late }}</td>
            <td class="is-num" :class="row.counts.single ? 'is-warn' : 'att-muted'">{{ row.counts.single }}</td>
            <td class="is-num">{{ row.counts.none }}</td>
            <td class="att-caret-col att-muted">›</td>
          </tr>
        </tbody>
      </table>
    </section>

    <UiDetailPanel :open="Boolean(drawer)" :title="drawer?.title || ''" :subtitle="drawer?.subtitle" @close="clearSelection">
      <template v-if="drawer">
        <div v-if="!drawer.ready" class="att-empty">正在读取</div>
        <div v-else class="att-cal">
          <div v-for="name in ['一', '二', '三', '四', '五', '六', '日']" :key="name" class="att-cal__wd">{{ name }}</div>
          <div v-for="blank in drawer.blanks" :key="`b${blank}`"></div>
          <div v-for="cell in drawer.cells" :key="cell.date" class="att-day" :class="cellClass(cell)">
            <span class="att-day__n">{{ Number(cell.date.slice(8)) }}</span>
            <span v-if="cell.inTime" class="att-day__t">{{ cell.inTime }}</span>
            <span v-if="cell.outTime" class="att-day__t">{{ cell.outTime }}</span>
            <span v-if="cell.label && cell.kind !== 'nodata'" class="att-lb">{{ cell.label }}</span>
          </div>
        </div>
        <p v-if="drawer.ready" class="att-legend">
          <span><i class="is-normal"></i>正常</span><span><i class="is-late"></i>迟到、只打一次卡</span>
          <span><i class="is-night"></i>夜班</span><span><i class="is-none"></i>没打卡</span>
        </p>
        <details class="att-more">
          <summary>更多依据</summary>
          <p v-for="line in drawer.evidence" :key="line">{{ line }}</p>
        </details>
      </template>
    </UiDetailPanel>
  </div>
</template>

<style scoped>
/* 按月统计形态：不套框，内容之间靠留白和细线；格子颜色只用含义色（迟到、只打一次卡＝要留意，夜班＝安排，没打卡＝凹下去的灰）。 */
.att-page { display: flex; min-height: 0; flex-direction: column; gap: var(--ds-space-4); }
.att-muted { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.att-step { display: inline-flex; align-items: center; gap: var(--ds-space-1); white-space: nowrap; }
.att-step__label { min-width: 48px; color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); text-align: center; }
.att-text-button { border: 0; background: transparent; color: var(--ds-link); font: inherit; font-size: var(--ds-fs-caption); text-decoration: none; white-space: nowrap; cursor: pointer; }
.att-alert, .att-sync, .att-filter { margin: 0; font-size: var(--ds-fs-caption); }
.att-alert { color: var(--ds-danger); }
.att-sync { align-self: flex-start; padding: 7px 12px; border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font-weight: var(--ds-weight-medium); }
.att-filter { color: var(--ds-secondary); }
.att-card { min-width: 0; border-top: 1px solid var(--ds-line); transition: opacity var(--ds-motion-fast) var(--ds-ease-out); }
.att-card.is-loading { opacity: 0.6; }
.att-empty { padding: var(--ds-space-8) var(--ds-space-4); color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }

/* 全站 table 默认样式（表头底色、隔行底色、行线）在这两张表上不要。 */
.att-week thead, .att-month thead { background: transparent; }
.att-week th, .att-week .att-who, .att-week .att-group td, .att-month tbody td { background: transparent; }
.att-week th, .att-week td { border-bottom: 0; }

/* 一周大格：正常的格子不铺底，只留一根细线；要留意的、夜班、没打卡才上颜色。 */
.att-week { width: 100%; border-collapse: separate; border-spacing: 4px; table-layout: fixed; font-variant-numeric: tabular-nums; }
.att-week th { padding: 8px 8px 4px; color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); text-align: left; white-space: nowrap; }
.att-who { width: 72px; }
.att-group td { padding: var(--ds-space-3) 4px 0; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.att-name { padding: 0 4px; border: 0; background: transparent; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); white-space: nowrap; cursor: pointer; }
.att-name:hover, .att-name.is-selected { color: var(--ds-link); }
.att-cell { height: 48px; padding: 6px 8px; border-radius: var(--ds-radius-tag); background: transparent; vertical-align: middle; box-shadow: inset 0 -1px 0 var(--ds-line); }
.att-tm { display: block; font-size: var(--ds-fs-caption); white-space: nowrap; }
.att-lb { display: block; color: var(--ds-warn); font-size: var(--ds-fs-tag); white-space: nowrap; }

/* 整月 */
.att-month { width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.att-month th, .att-month td { height: 44px; padding: 0 var(--ds-space-2); border-bottom: 1px solid var(--ds-line); text-align: left; white-space: nowrap; }
.att-month th { height: 32px; color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.att-month .att-group td { height: auto; padding-top: var(--ds-space-3); padding-bottom: var(--ds-space-1); font-size: var(--ds-fs-tag); }
.att-month .is-num { text-align: right; }
.att-month .is-warn { color: var(--ds-warn); font-weight: var(--ds-weight-medium); }
.att-month__row { cursor: pointer; transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.att-month__row:hover { background: var(--ds-hover); }
.att-month__row.is-selected { background: var(--ds-selected); }
.att-caret-col { width: 18px; text-align: right; }

/* 右侧月历：正常的日子淡绿，图例跟在下面 */
.att-cal { display: grid; grid-template-columns: repeat(7, minmax(0, 1fr)); gap: 4px; font-variant-numeric: tabular-nums; }
.att-cal__wd { color: var(--ds-muted); font-size: var(--ds-fs-tag); text-align: center; }
.att-day { min-height: 62px; padding: 4px 6px; border-radius: var(--ds-radius-tag); background: var(--ds-success-bg); }
.att-day.is-future, .att-day.is-nodata, .att-day.is-today { background: transparent; }
.att-day__n { display: block; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.att-day .att-lb { white-space: normal; line-height: 1.3; }
.att-day__t { display: block; font-size: var(--ds-fs-tag); white-space: nowrap; }
.att-legend { display: flex; flex-wrap: wrap; gap: 4px var(--ds-space-4); margin: var(--ds-space-3) 0 0; color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
.att-legend i { display: inline-block; width: 8px; height: 8px; margin-right: 5px; border-radius: 2px; }
.att-legend .is-normal { background: var(--ds-success-bg); }

.att-cell.is-late, .att-cell.is-single, .att-day.is-late, .att-day.is-single, .att-legend .is-late { background: var(--ds-warn-bg); box-shadow: none; }
.att-cell.is-none, .att-day.is-none, .att-legend .is-none { background: var(--ds-card-soft); box-shadow: none; }
.is-none .att-lb, .is-today .att-lb, .is-nodata .att-lb { color: var(--ds-muted); }
.att-cell.is-night, .att-cell.is-nightAfter, .att-cell.is-nightCont,
.att-day.is-night, .att-day.is-nightAfter, .att-day.is-nightCont, .att-legend .is-night { background: var(--ds-plan-bg); box-shadow: none; }
.is-night .att-lb, .is-nightAfter .att-lb, .is-nightCont .att-lb { color: var(--ds-plan); }
.att-cell.is-future, .att-cell.is-nodata { box-shadow: none; }

.att-more { margin-top: var(--ds-space-3); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.att-more summary { cursor: pointer; }
.att-more p { margin: var(--ds-space-2) 0 0; }

@media (max-width: 1024px) {
  .att-week th { padding: 4px 6px; line-height: 1.3; white-space: normal; }
  .att-cell { padding: 6px; }
}

/* 格子窄到放不下“07:41–17:30”一行时，上下班分两行。 */
@media (max-width: 1180px) {
  .att-cell .att-tm span { display: block; }
  .att-cell .att-dash { display: none !important; }
}

@media (max-width: 768px) {
  .att-week { border-spacing: 3px; }
  .att-who { width: 56px; }
  .att-name { padding: 0 2px; }
  .att-cell { padding: 5px; }
}
</style>
