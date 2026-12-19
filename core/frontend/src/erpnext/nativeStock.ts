// 通用库存（没有企业库存页的商贸站）：读 ERPNext 自带库存余额 / 库存流水，经 #4279 的正式口按本人权限读。
// 桌面库存页和手机“经营 → 库存”共用这一份读法和状态说法：后端分清“未开账、没权限、没读到、真有账”，
// 页面照这四态摆，未开账、没权限、读失败一律不显示成 0（审计 P1-9；页面取数合同见视图目录 inventory.stock）。
import { computed, toValue, type MaybeRefOrGetter } from 'vue'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { getNativeStock, liveResourceKey, type NativeStockReport } from '@/api'
import { erpnextBoot } from './session'

export interface NativeStockFilters { from: string; to: string; warehouse?: string; item?: string }
export type NativeStockState = 'loading' | 'ok' | 'zero' | 'unopened' | 'unset' | 'forbidden' | 'failed'

export interface NativeBalanceRow {
  item_code: string
  item_name?: string
  warehouse: string
  stock_uom?: string
  bal_qty: number
  bal_val: number
}
export interface NativeLedgerRow {
  date?: string
  posting_date?: string
  item_code?: string
  item_name?: string
  warehouse?: string
  stock_uom?: string
  in_qty?: number
  out_qty?: number
  actual_qty?: number
  qty_after_transaction?: number
  voucher_type?: string
  voucher_no?: string
}
interface NativeStockPayload {
  status: 'ok' | 'unopened' | 'forbidden' | 'failed'
  report: string
  rows: Record<string, unknown>[] | null
  quantity?: number | string | null
  value?: number | string | null
}

// 四态的话：出了什么事、可以怎么办（设计规矩“写字”）。
export const NATIVE_STOCK_TEXT: Record<Exclude<NativeStockState, 'loading' | 'ok'>, string> = {
  unopened: '还没开账：先补期初，或投一张送货单',
  unset: '尚未设置公司',
  forbidden: '当前账号没有库存查看权限',
  failed: '库存这次没读到',
  zero: '所选范围库存为零',
}
export const NATIVE_LEDGER_ZERO = '这段时间没有进出'

export function useNativeStock(
  report: MaybeRefOrGetter<NativeStockReport>,
  filters: MaybeRefOrGetter<NativeStockFilters>,
  enabled: MaybeRefOrGetter<boolean> = true,
) {
  const params = computed(() => {
    const value = toValue(filters)
    return {
      from_date: value.from, to_date: value.to,
      ...(value.warehouse ? { warehouse: value.warehouse } : {}),
      ...(value.item ? { item_code: value.item } : {}),
    }
  })
  const read = useReadResource<NativeStockPayload>({
    // 缓存按站点、本人、权限、公司、报表和筛选隔离（liveResourceKey 自带账号与权限范围）。
    key: () => toValue(enabled) && erpnextBoot.value?.default_company
      ? liveResourceKey(`native-stock/${toValue(report)}`, { host: location.host, company: erpnextBoot.value.default_company, ...params.value })
      : null,
    // 登录层回 403（不是账本权限）时共用拦截器会清掉本账号的缓存读数，错误跟着丢、页面会停在“正在读”：
    // 这里直接收成“没权限”这一态，和后端按本人权限回的 forbidden 同一个说法。
    fetcher: async () => {
      try {
        return (await getNativeStock(toValue(report), params.value)).data as NativeStockPayload
      } catch (failure: any) {
        if (failure?.response?.status === 403) return { status: 'forbidden', report: '', rows: null }
        throw failure
      }
    },
    background: true,
  })
  const httpStatus = computed(() => Number((read.error.value as any)?.response?.status || 0))
  const state = computed<NativeStockState>(() => {
    if (toValue(enabled) && !erpnextBoot.value?.default_company && erpnextBoot.value) return 'unset'
    const payload = read.data.value
    // 这次没读到就说没读到：共用缓存会留着上次的数（比如上次读到零），库存这里不拿旧数顶替（P1-9）。
    if (read.error.value) return httpStatus.value === 403 ? 'forbidden' : 'failed'
    if (!payload) return 'loading'
    if (payload.status !== 'ok') return payload.status
    const rows = payload.rows || []
    if (!rows.length) return 'zero'
    if (toValue(report) === 'balance' && Number(payload.quantity) === 0 && Number(payload.value) === 0
      && rows.every((row) => Number(row.bal_qty) === 0)) return 'zero'
    return 'ok'
  })
  const balanceRows = computed(() => (read.data.value?.status === 'ok' && toValue(report) === 'balance'
    ? (read.data.value.rows || []) as unknown as NativeBalanceRow[] : []))
  const ledgerRows = computed(() => (read.data.value?.status === 'ok' && toValue(report) === 'ledger'
    ? (read.data.value.rows || []) as unknown as NativeLedgerRow[] : []))
  const totals = computed(() => {
    const payload = read.data.value
    if (payload?.status !== 'ok' || toValue(report) !== 'balance') return null
    return { quantity: Number(payload.quantity), value: Number(payload.value) }
  })
  // 读法和 ReadBlock 一样的形状，失败时只在这一块给“再读一次”。
  const readState = computed(() => ({
    loading: state.value === 'loading',
    error: undefined,
    data: read.data.value,
    reload: () => read.refresh(),
  }))
  // 给手机整页刷新用的固定把手（按对象认同一份读数）。
  const handle = { reload: () => read.refresh() }
  return { state, balanceRows, ledgerRows, totals, refresh: () => read.refresh(), refreshing: read.refreshing, readState, handle }
}

export function nativeStockStateText(state: NativeStockState, report: NativeStockReport): string {
  if (state === 'loading' || state === 'ok') return ''
  return state === 'zero' && report === 'ledger' ? NATIVE_LEDGER_ZERO : NATIVE_STOCK_TEXT[state]
}
