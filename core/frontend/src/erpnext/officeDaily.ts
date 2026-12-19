// 日报月历直读 ERPNext：扩展包报表 Office Daily Calendar（办公室日报记在原生便笺 Note 上，原图是挂在便笺上的 File）。
// 哪天算收到、哪天算没收到、第一份从哪天起、列哪几个月、每月空几格都在报表里定，页面只摆。
import { type Ref } from 'vue'
import { erpnextBoot } from './session'
import { erpnextFileLoader, useViewSource, type ReportReply } from './documents'

export { erpnextFileLoader }

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

// received 收到；missing 过去没收到；today 今天还没收到；future 以后；before 第一份日报之前（不算没收到）。
export type OfficeDailyState = 'received' | 'missing' | 'today' | 'future' | 'before'

export interface OfficeDailySummary {
  row_kind: 'summary'
  firstDay: string | null
  latestTime: string | null
  states: Record<string, OfficeDailyState>
}

export interface OfficeDailyMonth {
  row_kind: 'month'
  month: string
  n: number
  days: string[]
  count: number
  received: number
  missing: string[]
  blanks: number
}

export interface OfficeDailyFile { name: string; file_name: string; file_url: string; file_size: number }

export interface OfficeDailyNote {
  row_kind: 'note'
  name: string
  bizhub_office_date: string
  bizhub_office_title?: string | null
  bizhub_office_group?: string | null
  bizhub_office_sender?: string | null
  bizhub_office_source_time?: string | null
  bizhub_office_message?: string | null
  files: OfficeDailyFile[]
}

// 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
function useDailyReport<T>(sourceId: string, params: () => Record<string, unknown>, key: string) {
  return useViewSource<ReportReply<T>>('office.daily', sourceId, params, {
    immediate: false,
    cacheKey: [key, company()],
  })
}

/** 一年的日报月历：每天收到没有、列哪几个月（新的在前）、最近一份的时间。 */
export function useOfficeDailyCalendar(year: Ref<number>) {
  return useDailyReport<OfficeDailySummary | OfficeDailyMonth>('calendar', () => ({ year: year.value }), 'desktop-office-daily')
}

/** 某一天的日报：每份的群、发的人、时间和原图文件，按发的先后排。 */
export function useOfficeDailyDay(day: Ref<string>) {
  return useDailyReport<OfficeDailyNote>('day', () => ({ year: Number(day.value.slice(0, 4)), day: day.value }), 'desktop-office-daily-day')
}
