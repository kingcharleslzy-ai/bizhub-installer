// 考勤直读 ERPNext：扩展包报表 Office Attendance（Frappe HR 的出勤 Attendance、导入批次便笺 Note）。
// 哪天算上班、迟到、只打一次卡、夜班（前一天只打上班、第二天只打下班），部门、排除名单、迟到宽限都照企业的考勤规则在报表里算，页面只摆。
import { type Ref } from 'vue'
import { useList } from 'frappe-ui'
import { erpnextBoot } from './session'
import { useViewSource } from './documents'

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

export type AttendanceCellKind = 'normal' | 'late' | 'single' | 'none' | 'night' | 'nightAfter' | 'nightCont' | 'today' | 'future' | 'nodata'
export interface AttendanceCell { date: string; kind: AttendanceCellKind; label: string; inTime: string; outTime: string }
export interface AttendanceCounts { work: number; nights: number; late: number; single: number; none: number }
export interface AttendancePerson {
  row_kind: 'person'
  person: { key: string; name: string; department: string; employee: string }
  cells: AttendanceCell[]
  count: AttendanceCounts
  results?: [string, number][]
  blanks?: number
  shift?: string
  latestImport?: string
  lateGraceMinutes?: number | null
}
export interface AttendanceSummary {
  row_kind: 'summary'
  personCount: number
  policyLoaded: boolean
  lateGraceMinutes: number | null
  departments: string[]
  departmentOrder: string[]
  counts: AttendanceCounts
  sync: { missing: string[]; incomplete: string[]; lag: number; latest: Record<string, unknown> | null }
}

type Result = { result?: (AttendanceSummary | AttendancePerson)[]; message?: string | null }
// 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
function useAttendanceReport(sourceId: string, params: () => Record<string, unknown>, key: string) {
  return useViewSource<Result>('office.attendance', sourceId, params, {
    immediate: false,
    cacheKey: [key, company()],
  })
}

/** 一段日期（一周或一个月）每人每天一格，加页头合计和导入情况。 */
export function useAttendance(range: Ref<{ start: string; end: string }>) {
  return useAttendanceReport('grid', () => ({ from_date: range.value.start, to_date: range.value.end }), 'desktop-attendance')
}

/** 一个人一个月的大格月历，加得力原始结果、班次、最近一次导入。 */
export function useAttendancePerson(person: Ref<string>, month: Ref<{ start: string; end: string }>) {
  return useAttendanceReport('person', () => ({ person: person.value, from_date: month.value.start, to_date: month.value.end }), 'desktop-attendance-person')
}

export interface AttendanceImportBatchRow {
  name: string
  creation: string
  bizhub_attendance_date: string | null
  bizhub_attendance_row_count: number | null
  bizhub_attendance_source_time?: string | null
}

/** 最近几份考勤导入批次（直读 ERPNext 便笺 Note，按导出与建单时刻从新到旧）。 */
export function useAttendanceImportBatches(limit = 8) {
  return useList<AttendanceImportBatchRow>({
    doctype: 'Note',
    fields: ['name', 'creation', 'bizhub_attendance_date', 'bizhub_attendance_row_count', 'bizhub_attendance_source_time'],
    filters: { bizhub_attendance_date: ['is', 'set'] } as never,
    orderBy: 'bizhub_attendance_source_time desc, creation desc',
    limit,
    cacheKey: ['desktop-attendance-import-batches', company(), limit],
  })
}
