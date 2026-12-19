<script setup lang="ts">
// 人事（第四期 4.2 c，业务块 hr）：只列官方人事应用（hrms）自带的请假、排班、报销单，点开看原单；
// 新建、审批在官方人事页面办（员工手机走官方自助页 /hrms）。取数按视图目录 office.hr 的登记读，总管照同一份取数。
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { deskSiteUrl, useViewList } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'

type Tab = 'leave' | 'shift' | 'expense'
interface HrRow {
  name: string; employee_name?: string; docstatus?: number; status?: string; approval_status?: string
  leave_type?: string; from_date?: string; to_date?: string; total_leave_days?: number
  shift_type?: string; start_date?: string; end_date?: string
  posting_date?: string; total_claimed_amount?: number; currency?: string
}

const route = useRoute()
const router = useRouter()
const TABS: { key: Tab; label: string }[] = [
  { key: 'leave', label: '请假' }, { key: 'shift', label: '排班' }, { key: 'expense', label: '报销' },
]
const tab = computed<Tab>(() => (TABS.some(item => item.key === route.query.tab) ? route.query.tab as Tab : 'leave'))
function selectTab(key: string) { void router.replace({ query: { ...route.query, tab: key === 'leave' ? undefined : key } }) }

const company = computed(() => erpnextBoot.value?.default_company || '')
const list = (sourceId: string) => useViewList<HrRow>('office.hr', sourceId, () => ({}),
  { cacheKey: ['hr', company.value, sourceId] })
const lists = { leave: list('leave'), shift_assignment: list('shift_assignment'), shift_request: list('shift_request'), expense: list('expense') }

const DOCTYPES = { leave: 'Leave Application', shift_assignment: 'Shift Assignment', shift_request: 'Shift Request', expense: 'Expense Claim' } as const
const DESK = { leave: '/desk/leave-application', shift: '/desk/shift-assignment', expense: '/desk/expense-claim' } as const
const STATUS: Record<string, string> = {
  Open: '待审批', Approved: '已批准', Rejected: '已驳回', Cancelled: '已作废', Active: '在用', Inactive: '停用',
  Draft: '草稿', Paid: '已付', 'Partially Paid': '部分已付', Unpaid: '未付', Submitted: '已提交',
}
const sections = computed(() => (tab.value === 'shift'
  ? [{ key: 'shift_assignment', title: '班次分配' }, { key: 'shift_request', title: '换班申请' }]
  : [{ key: tab.value, title: '' }]) as { key: keyof typeof lists; title: string }[])

function titleOf(key: keyof typeof lists, row: HrRow) {
  const who = row.employee_name || '员工'
  if (key === 'leave') return `${who} · ${row.leave_type || '请假'} ${row.total_leave_days ?? ''} 天`
  if (key === 'expense') return `${who} · 报销 ${row.total_claimed_amount ?? 0} ${row.currency || ''}`.trim()
  return `${who} · ${row.shift_type || '班次'}`
}
function dayOf(key: keyof typeof lists, row: HrRow) {
  if (key === 'expense') return row.posting_date || ''
  const from = row.from_date || row.start_date || ''
  const to = row.to_date || row.end_date || ''
  return to && to !== from ? `${from} 至 ${to}` : from
}
</script>

<template>
  <div class="hr-page">
    <UiPageHeader title="人事">
      <template #summary>{{ company }}</template>
      <template #actions>
        <UiButton variant="secondary" :href="deskSiteUrl(DESK[tab])" target="_blank" rel="noopener noreferrer">到人事页面办理</UiButton>
      </template>
    </UiPageHeader>
    <UiFilterBar label="人事单据">
      <template #lead><UiTabs :model-value="tab" :tabs="TABS" @update:model-value="selectTab" /></template>
    </UiFilterBar>
    <section v-for="section in sections" :key="section.key" class="hr-section">
      <h2 v-if="section.title">{{ section.title }}</h2>
      <ReadBlock :reads="lists[section.key]" :label="section.title || TABS.find(item => item.key === tab)?.label || '人事'">
        <UiEmpty v-if="!(lists[section.key].data || []).length" text="还没有单据" />
        <ul v-else class="hr-rows">
          <li v-for="row in lists[section.key].data || []" :key="row.name">
            <div class="hr-row">
              <span class="hr-row__day">{{ dayOf(section.key, row) }}</span>
              <span class="hr-row__title">{{ titleOf(section.key, row) }}</span>
              <UiTag v-if="row.docstatus === 0 && !row.status" meaning="plan">草稿</UiTag>
              <UiTag v-else meaning="info">{{ STATUS[row.approval_status || row.status || ''] || row.approval_status || row.status || (row.docstatus === 1 ? '已提交' : '草稿') }}</UiTag>
              <NativeDocEditPanel view readonly :doctype="DOCTYPES[section.key]" :name="row.name" label="看原单" />
            </div>
          </li>
        </ul>
      </ReadBlock>
    </section>
  </div>
</template>

<style scoped>
.hr-page { display:grid; gap:var(--ds-space-4); min-width:0; align-content:start; }
.hr-section { display:grid; gap:var(--ds-space-2); }
.hr-section h2 { margin:0; font-size:var(--ds-fs-body); font-weight:var(--ds-weight-medium); color:var(--ds-secondary); }
.hr-rows { list-style:none; margin:0; padding:0; }
.hr-row { display:flex; flex-wrap:wrap; align-items:center; gap:var(--ds-space-3); padding:10px 0; border-bottom:1px solid var(--ds-line); }
.hr-row__day { min-width:12em; color:var(--ds-muted); font-size:var(--ds-fs-caption); font-variant-numeric:tabular-nums; }
.hr-row__title { flex:1 1 14em; min-width:0; color:var(--ds-text); font-size:var(--ds-fs-body); }
</style>
