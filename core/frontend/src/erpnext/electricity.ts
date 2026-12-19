// 用电直读 ERPNext：扩展包报表 Office Electricity（扩展包的用电记录 Electricity Record，每天余额和用电、每月汇总和国网账单）。
// 余额取哪个数、欠费从哪天起、每天扣多少、够用几天、余额不足、断了几天没拉到、每月合计和比上月多少都在报表里算，页面只摆。
import { type Ref } from 'vue'
import { erpnextBoot } from './session'
import { useViewSource, type ReportReply } from './documents'

function company(): string {
  return erpnextBoot.value?.default_company || ''
}

export interface ElectricityAccount {
  key: string
  account_name?: string | null
  account_label_masked?: string | null
  user_id_tail?: string | null
}

// 余额一天一个点，新的在前；change 是比前一个点多了还是少了，gap 是离前一个点隔了几天。
export interface ElectricityBalancePoint { name: string; date: string; amount: number | null; change: number | null; gap: number }

export interface ElectricitySummary {
  row_kind: 'summary'
  accounts: ElectricityAccount[]
  latestDay: string | null
  usageLag: number | null
  usageDelayed: boolean
  dailyRange: { from: string; to: string }
  segments: Record<string, number | null>
}

export interface ElectricityMeter extends ElectricityAccount {
  row_kind: 'meter'
  balance: number | null
  latest: string | null
  history: ElectricityBalancePoint[]
  gaps: { from: string; to: string; days: number }[]
  topUp: ElectricityBalancePoint | null
  arrearsSince: string | null
  average: number | null
  remainingDays: number | null
  low: boolean
}

export interface ElectricityDay {
  row_kind: 'day'
  name: string
  company_key: string
  record_date: string
  usage: Record<string, number | null>
  balance: number | null
}

export interface ElectricityMonth {
  row_kind: 'month'
  month: string
  usage: number
  charge: number
  rows: { name: string; company_key: string; usage: number | null; charge: number | null; unitPrice: number | null }[]
  comparison?: { month: string; less: boolean; amount: number }
}

export interface ElectricityDetail {
  row_kind: 'detail'
  name: string
  company_key: string
  record_date: string
  account_label_masked?: string | null
  user_id_tail?: string | null
  sections: Partial<Record<'usage' | 'balance' | 'summary' | 'bill', { stamp?: string | null; values: Record<string, unknown> }>>
  analysis: { efficiency_score: number | null; industry_ranking_percent: number | null; analysis_texts: string[] }
  lineItems: Record<string, unknown>[]
  files: { name: string; file_name: string; file_url: string; file_size: number }[]
}

// 报表名和筛选不写在这里：按视图目录登记的来源读（页面取数合同 #4271），总管照同一份登记取数。
function useElectricityReport<T>(sourceId: string, params: () => Record<string, unknown>, key: string) {
  return useViewSource<ReportReply<T>>('operations.electricity', sourceId, params, {
    immediate: false,
    cacheKey: [key, company()],
  })
}

/** 整页：页头合计、每个电表的余额和走势、最近 30 天每天用电、每月电费。 */
export function useElectricityPage() {
  return useElectricityReport<ElectricitySummary | ElectricityMeter | ElectricityDay | ElectricityMonth>('page', () => ({}), 'desktop-electricity')
}

/** 某个月的国网月汇总和账单明细（力调、变损、能效分、行业排名、抄表时间、户名户号）。 */
export function useElectricityMonthDetail(month: Ref<string>) {
  return useElectricityReport<ElectricityDetail>('month', () => ({ month: month.value }), 'desktop-electricity-month')
}
