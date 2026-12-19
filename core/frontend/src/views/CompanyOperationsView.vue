<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
// 公司动态（/messages）：工作台形态，左边列表、右边详情，全部直读 ERPNext，只读。
// - 今天：某一天各业务单据办了什么事（说法照 erpnext/sayings.ts），含这一天作废的、更正出的新版本，末尾“补记”一组是
//   这一天补录、业务日期在前的单；点开看单据要点、这一版是登记／更正／作废、谁改的、为什么改、原件，并能打开这张单；
// - 记录：值班台交过的结果，按时间往前翻。
// “要你处理的”、异常、关注在工作台（/messages/attention）；群消息和邮件原文在消息页（/messages/inbox）。
// 老链接 ?view=todo / attention 这类转到工作台，不在这页再读一份。
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { getSupervisorTodayBrief, type SupervisorTodayBrief } from '@/api'
import UiButton from '@/components/ui/UiButton.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiSplit from '@/components/ui/UiSplit.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import ActivityDetail from '@/components/company-activity/ActivityDetail.vue'
import { sayDay, siteToday, useScopedRead } from '@/erpnext/documents'
import { SAYINGS, TALLIES, money, type Saying } from '@/erpnext/sayings'
import { eventPlainText, useDayActivity, useDutyRecords, useRecordTodo, type ActivityEvent, type DutyRecord } from '@/erpnext/companyActivity'
import { businessIconFor } from '@bizhub-shared/businessIcons'

const route = useRoute()
const router = useRouter()
const todayBrief = ref<SupervisorTodayBrief | null>(null)
const activeBrief = computed(() => (todayBrief.value && todayBrief.value.kind !== 'none' && todayBrief.value.title ? todayBrief.value : null))
const tabs = [{ key: 'activity', label: '今天' }, { key: 'records', label: '记录' }]
// 老链接的 view 转到工作台对应的标签（要你处理的、异常、关注），处理进展转到本页“记录”。
const LEGACY_WORKBENCH_TABS: Record<string, string> = {
  todo: 'todo', processing_blocked: 'todo', attention: 'anomaly', business_anomaly: 'anomaly', retained_attention: 'watch',
}
watch(() => route.query.view, (view) => {
  const tab = LEGACY_WORKBENCH_TABS[String(view || '')]
  if (view === 'progress') void router.replace({ path: '/messages', query: { view: 'records' } })
  else if (tab) void router.replace({ path: '/messages/attention', query: { tab } })
}, { immediate: true })
const view = computed(() => (route.query.view === 'records' ? 'records' : 'activity'))
const day = computed(() => (/^\d{4}-\d{2}-\d{2}$/.test(String(route.query.business_date || '')) ? String(route.query.business_date) : siteToday()))
const isToday = computed(() => day.value === siteToday())
let briefRequest = 0
async function refreshBrief() {
  const request = ++briefRequest
  if (view.value !== 'activity' || day.value !== siteToday()) { todayBrief.value = null; return }
  const data = await getSupervisorTodayBrief(day.value).catch(() => null)
  if (request === briefRequest) todayBrief.value = data
}
watch([view, day], refreshBrief, { immediate: true })

function setQuery(patch: Record<string, string | undefined>) {
  void router.replace({ query: { ...route.query, ...patch } })
}
const chooseView = (key: string) => setQuery({ view: key === 'activity' ? undefined : key })
const chooseDay = (value: string) => setQuery({ business_date: value && value !== siteToday() ? value : undefined })

// ---- 今天 ----
const activity = useScopedRead(() => (view.value === 'activity' ? day.value : ''), () => (view.value === 'activity' ? useDayActivity(day.value) : null))
const events = computed(() => activity.value?.events.value || [])
const lateEvents = computed(() => activity.value?.lateEvents.value || [])
const activityReads = computed(() => activity.value?.reads || [])
const selectedKey = ref('')
watch(day, () => { selectedKey.value = '' })
const selectedEvent = computed<ActivityEvent | null>(() => [...events.value, ...lateEvents.value].find((event) => event.key === selectedKey.value)
  || events.value[0] || lateEvents.value[0] || null)
const time = (at: string) => at.slice(11, 16)
const icon = (event: ActivityEvent) => businessIconFor((SAYINGS[event.kind] as Saying).icon) || undefined
const showEventNote = (event: ActivityEvent) => event.version !== '作废' && Boolean(event.note) && event.note !== event.text
const totals = computed(() => {
  const sums = new Map<string, number>()
  for (const event of events.value.flatMap((event) => [event, ...(event.related || [])])) {
    const tally = (SAYINGS[event.kind] as Saying).tally
    // 库存单、生长、加工这类不算钱，不进合计；作废的不算。
    if (event.amount === null || !tally || event.version === '作废') continue
    sums.set(tally, (sums.get(tally) || 0) + event.amount)
  }
  return TALLIES.filter((tally) => sums.get(tally)).map((tally) => `${tally} ${money(sums.get(tally)!)}`).join(' · ')
})

// ---- 记录 ----
const RECORD_PAGE = 60
const recordLimit = ref(RECORD_PAGE)
const records = useScopedRead(() => (view.value === 'records' ? String(recordLimit.value) : ''), () => (view.value === 'records' ? useDutyRecords(recordLimit.value) : null))
const recordRows = computed(() => records.value?.records.value || [])
const recordFull = computed(() => recordRows.value.length >= recordLimit.value)
const selectedRecordName = ref('')
const selectedRecord = computed<DutyRecord | null>(() => recordRows.value.find((row) => row.name === selectedRecordName.value) || recordRows.value[0] || null)
const recordTodo = useScopedRead(() => selectedRecord.value?.todo || '', () => (selectedRecord.value?.todo ? useRecordTodo(selectedRecord.value.todo) : null))
const recordEvent = computed(() => {
  const description = recordTodo.value?.data?.[0]?.description
  return description ? eventPlainText(description).split('\n')[0] || '' : ''
})
const stamp = (at: string) => at.slice(5, 16).replace('T', ' ')
// 标题只取第一句，整段在下面“值班台写的”里。
const headline = (text: string) => (text.split(/(?<=。)/)[0] || text).trim()

const detailOpen = ref(false)
function refresh() {
  void refreshBrief()
  for (const read of activityReads.value) void read.reload()
  void records.value?.read.reload()
}
</script>

<template>
  <main class="company-page">
    <UiPageHeader title="公司动态" />
    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边今天/记录；最右日期和刷新小图标。 -->
    <UiFilterBar label="公司动态筛选" refresh @refresh="refresh">
      <template #lead>
        <UiTabs :tabs="tabs" :model-value="view" aria-label="公司动态" @update:model-value="chooseView" />
        <span v-if="view === 'activity' && totals" class="company-totals" :title="totals">{{ totals }}</span>
      </template>
      <template v-if="view === 'activity'" #end>
        <UiDateField :model-value="day" aria-label="日期" :max="siteToday()" @change="chooseDay(($event.target as HTMLInputElement).value)" compact />
      </template>
    </UiFilterBar>

    <div v-if="view === 'activity' && isToday && activeBrief" class="company-brief">
      <UiTag meaning="info" quiet>{{ activeBrief.label || '今日早报' }}</UiTag>
      <span class="company-brief__title" :title="activeBrief.summary || activeBrief.title">{{ activeBrief.title }}</span>
      <span v-if="activeBrief.sub" class="company-brief__sub">{{ activeBrief.sub }}</span>
    </div>

    <UiSplit fill toggle :detail-open="detailOpen" list-class="company-list" :list-label="view === 'activity' ? '这一天的动态' : '处理记录'">
      <template #list>
        <template v-if="view === 'activity'">
          <ReadBlock :reads="activityReads" label="这一天的动态">
            <p v-if="!events.length && !lateEvents.length" class="company-mute">{{ isToday ? '今天还没有办事' : '这一天没有办事' }}</p>
          </ReadBlock>
          <div
            v-for="event in events"
            :key="event.key"
            class="company-row"
            :class="{ 'is-selected': event.key === selectedEvent?.key }"
            role="button"
            tabindex="0"
            :aria-current="event.key === selectedEvent?.key || undefined"
            @click="selectedKey = event.key; detailOpen = true"
            @keydown.enter.prevent="selectedKey = event.key; detailOpen = true"
            @keydown.space.prevent="selectedKey = event.key; detailOpen = true"
          >
            <span class="company-row__top">
              <span class="company-row__head">
                <span v-if="icon(event)" class="company-row__icon">
                  <component :is="icon(event)" :size="15" aria-hidden="true" />
                </span>
                <span class="company-row__title">{{ event.text }}</span>
              </span>
              <span
                v-if="event.amount !== null"
                class="company-row__amount"
                :class="{ 'is-cancelled': event.version === '作废' }"
              >{{ money(event.amount) }}</span>
              <UiTag
                v-else-if="event.version !== '登记'"
                class="company-row__end-tag"
                :meaning="event.version === '作废' ? 'error' : 'notice'"
              >{{ event.version }}</UiTag>
            </span>
            <span class="company-row__meta">
              <time class="company-row__time">{{ time(event.at) }}</time>
              <span v-if="event.customerName" class="company-row__party">{{ event.customerName }}</span>
              <UiTag
                v-if="event.amount !== null && event.version !== '登记'"
                class="company-row__badge"
                :meaning="event.version === '作废' ? 'error' : 'notice'"
              >{{ event.version }}</UiTag>
              <UiTag v-if="showEventNote(event)" class="company-row__note" :meaning="event.tone" quiet>{{ event.note }}</UiTag>
            </span>
          </div>
          <template v-if="lateEvents.length">
            <div class="company-group">补记 · {{ isToday ? '今天' : '这一天' }}补录、业务日期不在这一天的 {{ lateEvents.length }} 件</div>
            <div
              v-for="event in lateEvents"
              :key="event.key"
              class="company-row"
              :class="{ 'is-selected': event.key === selectedEvent?.key }"
              role="button"
              tabindex="0"
              :aria-current="event.key === selectedEvent?.key || undefined"
              @click="selectedKey = event.key; detailOpen = true"
              @keydown.enter.prevent="selectedKey = event.key; detailOpen = true"
              @keydown.space.prevent="selectedKey = event.key; detailOpen = true"
            >
              <span class="company-row__top">
                <span class="company-row__head">
                  <span v-if="icon(event)" class="company-row__icon">
                    <component :is="icon(event)" :size="15" aria-hidden="true" />
                  </span>
                  <span class="company-row__title">{{ event.text }}</span>
                </span>
                <span
                  v-if="event.amount !== null"
                  class="company-row__amount"
                  :class="{ 'is-cancelled': event.version === '作废' }"
                >{{ money(event.amount) }}</span>
                <UiTag
                  v-else-if="event.version !== '登记'"
                  class="company-row__end-tag"
                  :meaning="event.version === '作废' ? 'error' : 'notice'"
                >{{ event.version }}</UiTag>
              </span>
              <span class="company-row__meta">
                <time class="company-row__time">{{ sayDay(event.date) }}</time>
                <span v-if="event.customerName" class="company-row__party">{{ event.customerName }}</span>
                <UiTag class="company-row__badge" meaning="info" quiet>补记</UiTag>
                <UiTag
                  v-if="event.amount !== null && event.version !== '登记'"
                  class="company-row__badge"
                  :meaning="event.version === '作废' ? 'error' : 'notice'"
                >{{ event.version }}</UiTag>
                <UiTag v-if="showEventNote(event)" class="company-row__note" :meaning="event.tone" quiet>{{ event.note }}</UiTag>
              </span>
            </div>
          </template>
        </template>
        <template v-else>
          <ReadBlock :reads="records?.read || []" label="处理记录">
            <p v-if="!recordRows.length" class="company-mute">还没有处理记录</p>
          </ReadBlock>
          <div
            v-for="row in recordRows"
            :key="row.name"
            class="company-row"
            :class="{ 'is-selected': row.name === selectedRecord?.name }"
            role="button"
            tabindex="0"
            :aria-current="row.name === selectedRecord?.name || undefined"
            @click="selectedRecordName = row.name; detailOpen = true"
            @keydown.enter.prevent="selectedRecordName = row.name; detailOpen = true"
            @keydown.space.prevent="selectedRecordName = row.name; detailOpen = true"
          >
            <span class="company-row__top">
              <span class="company-row__head">
                <span class="company-row__title">{{ headline(row.summary) || '值班台交了结果' }}</span>
              </span>
              <UiTag class="company-row__end-tag" :meaning="row.outcome.tone">{{ row.outcome.label }}</UiTag>
            </span>
            <span class="company-row__meta">
              <time class="company-row__time">{{ stamp(row.at) }}</time>
            </span>
          </div>
          <UiButton v-if="recordFull" variant="link" class="company-more" @click="recordLimit += RECORD_PAGE">再看更早的</UiButton>
        </template>
      </template>

      <button v-if="detailOpen" type="button" class="detail-back" @click="detailOpen = false">返回列表</button>
      <template v-if="view === 'activity'">
        <ActivityDetail v-if="selectedEvent" :key="selectedEvent.key" :event="selectedEvent" />
        <p v-else class="company-placeholder">选一件事，在这里看单据要点、谁改的、原件</p>
      </template>
      <template v-else>
        <article v-if="selectedRecord" :key="selectedRecord.name" class="company-record">
          <header>
            <p class="company-record__kicker">{{ stamp(selectedRecord.at) }}</p>
            <h2>{{ headline(selectedRecord.summary) || '值班台交了结果' }}</h2>
            <p><UiTag :meaning="selectedRecord.outcome.tone">{{ selectedRecord.outcome.label }}</UiTag></p>
          </header>
          <dl>
            <template v-if="recordEvent"><dt>是哪件事</dt><dd>{{ recordEvent }}</dd></template>
            <dt>值班台写的</dt><dd class="company-record__text">{{ selectedRecord.text }}</dd>
          </dl>
        </article>
        <p v-else class="company-placeholder">选一条，在这里看值班台怎么办的</p>
      </template>
    </UiSplit>
  </main>
</template>

<style scoped>
.company-page { display: flex; flex-direction: column; gap: var(--ds-space-3); min-height: 0; height: 100%; }
.company-brief { display: flex; align-items: center; gap: 10px; padding: 8px 12px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); font-size: var(--ds-fs-caption); min-width: 0; }
.company-brief__title { flex: 1 1 auto; min-width: 0; color: var(--ds-text); font-weight: var(--ds-weight-medium); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.company-brief__sub { color: var(--ds-muted); white-space: nowrap; flex-shrink: 0; }
.company-totals { flex: 0 1 auto; min-width: 0; overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; text-overflow: ellipsis; white-space: nowrap; }
.company-mute { margin: 0; padding: var(--ds-space-4) var(--ds-space-2); color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.company-more { display: block; margin: var(--ds-space-3) auto; }
.company-group { padding: var(--ds-space-3) var(--ds-space-2) var(--ds-space-1); color: var(--ds-muted); font-size: var(--ds-fs-tag); line-height: 1.4; border-top: 1px solid var(--ds-line); }
.company-row {
  position: relative;
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: var(--ds-space-1);
  min-width: 0;
  padding: var(--ds-space-3) var(--ds-space-3) var(--ds-space-3) var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line);
  color: var(--ds-text);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.company-row:hover { background: var(--ds-hover); }
.company-row.is-selected { background: var(--ds-selected); }
.company-row.is-selected::before {
  content: '';
  position: absolute;
  top: 0;
  bottom: 0;
  left: 0;
  width: 2px;
  border-radius: 1px;
  background: var(--ds-beam);
}
.company-row:focus-visible { outline: 2px solid var(--ds-accent); outline-offset: -2px; }
.company-row__top {
  display: flex;
  align-items: flex-start;
  justify-content: space-between;
  gap: var(--ds-space-2);
  min-width: 0;
}
.company-row__head {
  display: flex;
  align-items: flex-start;
  gap: 6px;
  flex: 1 1 auto;
  min-width: 0;
}
.company-row__icon {
  display: inline-flex;
  flex: 0 0 auto;
  margin-top: 3px;
  color: var(--ds-muted);
}
.company-row__title {
  display: -webkit-box;
  min-width: 0;
  overflow: hidden;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 2;
  font-size: var(--ds-fs-body);
  font-weight: var(--ds-weight-medium);
  line-height: 1.4;
  overflow-wrap: anywhere;
}
.company-row__amount {
  flex: 0 0 auto;
  padding-top: 2px;
  color: var(--ds-text);
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-medium);
  font-variant-numeric: tabular-nums;
  line-height: 1.4;
  white-space: nowrap;
}
.company-row__amount.is-cancelled { color: var(--ds-muted); text-decoration: line-through; }
.company-row__end-tag { flex: 0 0 auto; }
.company-row__meta {
  display: flex;
  align-items: center;
  gap: var(--ds-space-2);
  min-width: 0;
  overflow: hidden;
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
  line-height: 1.35;
}
.company-row__time {
  flex: 0 0 auto;
  color: var(--ds-muted);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
.company-row__party {
  flex: 0 1 auto;
  min-width: 0;
  max-width: 9.5em;
  overflow: hidden;
  color: var(--ds-secondary);
  text-overflow: ellipsis;
  white-space: nowrap;
}
.company-row__badge { flex: 0 0 auto; }
.company-row__meta .company-row__note {
  display: block;
  flex: 0 1 auto;
  min-width: 0;
  overflow: hidden;
  line-height: 1.35;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.company-placeholder { margin: var(--ds-space-6) auto; color: var(--ds-muted); font-size: var(--ds-fs-body); }
.detail-back { display: none; justify-self: start; height: 32px; padding: 0 14px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); cursor: pointer; }
.company-record { display: grid; gap: var(--ds-space-4); width: 100%; max-width: 880px; font-size: var(--ds-fs-caption); }
.company-record header { display: grid; gap: 2px; }
.company-record header p { margin: 0; }
.company-record__kicker { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.company-record h2 { margin: 0; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); overflow-wrap: anywhere; }
.company-record dl { display: grid; grid-template-columns: 6rem minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-3); margin: 0; }
.company-record dt { color: var(--ds-muted); }
.company-record dd { margin: 0; overflow-wrap: anywhere; }
.company-record__text { white-space: pre-wrap; }
@media (max-width: 820px) { .detail-back { display: block; } }
</style>
