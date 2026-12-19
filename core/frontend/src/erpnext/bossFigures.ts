// 老板首屏严格五个数（第 2 批，方案 6.4）：账上资金、客户还欠、还欠供方、库存占款、本月净销售。
// 读通用档案后端 figures（各格各有状态，按本人权限当场算）。电脑首屏和手机“今天”共用这一份读法和说法：
// 有数、确实为零、未开账、无权查看、排队或没读到分开写，绝不把后四种写成 0；缺工资折旧等费用时不说“净利”。
// 缓存按站点、本人、权限、公司、月份隔离（liveResourceKey 自带账号与权限范围），换账号、换权限、换公司不串旧数。
import * as profilePage from '@bizhub-desktop-profile/pageConfig'
import { computed, ref, toValue, type MaybeRefOrGetter } from 'vue'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { formatDecimalMoney } from '@bizhub-shared/presentationText'
import { getBossFigures, liveResourceKey } from '@/api'
import { hasPermission } from '@/stores/auth'
import { privacyLocked, setOwnerMasking } from '@/privacyMask'
import { erpnextBoot, onErpnextSessionReset } from './session'
import { originWarehouseLabel, type BossFigureKey, type BossFigureTarget } from './numberOrigin'

// 五数口子只在通用档案的后端开着（走微信群和邮件收件的企业档案回“未启用”）：页面配置写了才出，免得给一块必错的首屏。
const declared = Reflect.get(profilePage, 'BOSS_FIGURES_CONFIG') as { enabled?: boolean } | undefined
export const BOSS_FIGURES_DECLARED = declared?.enabled === true
export const canSeeBossFigures = computed(() => BOSS_FIGURES_DECLARED && hasPermission('dashboard.read'))

onErpnextSessionReset(() => setOwnerMasking(false))

export const BOSS_FIGURE_ORDER: readonly BossFigureKey[] = ['funds', 'receivable', 'payable', 'stock', 'net_sales']
export const BOSS_FIGURE_LABELS: Record<BossFigureKey, string> = {
  funds: '账上资金', receivable: '客户还欠', payable: '还欠供方', stock: '库存占款', net_sales: '本月净销售',
}

type CellStatus = 'ok' | 'uninitialized' | 'forbidden' | 'queued' | 'error'
interface OptionalReport { status: CellStatus; report?: string; reason?: string; [key: string]: unknown }
export interface BossFigureCell {
  status: CellStatus
  value?: string | null
  reason?: string
  currency?: string
  report?: string
  note?: string
  basis?: string
  check?: { source: string; total_count: number; lines_total: string; matches: boolean }
  accounts?: { bank_account: string; account: string; bank: string; balance: string; unreconciled?: { currency: string; count: number; amount: string }[] }[]
  unreconciled_status?: CellStatus
  unreconciled_as_of?: string
  vouchers?: number
  parties?: number
  rows?: number
  invoices?: number
  movement?: OptionalReport
  gross_profit?: OptionalReport
}
export interface BossFiguresPayload {
  company: string
  currency?: string
  month: string
  from_date: string
  as_of: string
  figures: Record<BossFigureKey, BossFigureCell>
}

export type BossFigureState = 'loading' | 'value' | 'zero' | 'uninitialized' | 'forbidden' | 'queued' | 'error'
export interface BossFigureView {
  key: BossFigureKey
  label: string
  state: BossFigureState
  /** 有数、为零时是金额文字（已过遮挡阀门）；其余状态是那一态的短话。 */
  text: string
  /** 数下面那个短补充数（几个账户、几家、几张），不写口径。 */
  sub: string
  /** 汇总与来源流水同条件合计对不上：照实标出，不改任一边。 */
  mismatch: boolean
  value: number | null
  cell?: BossFigureCell
}

const STATE_TEXT: Record<Exclude<BossFigureState, 'value' | 'zero'>, string> = {
  loading: '读取中',
  uninitialized: '未开账',
  forbidden: '无权查看',
  queued: '排队中',
  error: '没读到',
}

export function bossMonth(today: string) {
  return today.slice(0, 7)
}

function subText(key: BossFigureKey, cell: BossFigureCell) {
  if (key === 'funds') {
    const pending = (cell.accounts || []).reduce((sum, row) => sum + (row.unreconciled || []).reduce((n, item) => n + item.count, 0), 0)
    return `${cell.accounts?.length || 0} 个账户${pending ? ` · ${pending} 笔未核` : ''}`
  }
  if (key === 'receivable' || key === 'payable') return `${cell.parties || 0} 家 · ${cell.vouchers || 0} 张`
  if (key === 'stock') return `${cell.rows || 0} 行`
  return `${cell.invoices || 0} 张发票`
}

function view(key: BossFigureKey, cell: BossFigureCell | undefined, failed: boolean): BossFigureView {
  const label = BOSS_FIGURE_LABELS[key]
  if (failed) return { key, label, state: 'error', text: STATE_TEXT.error, sub: '', mismatch: false, value: null, cell }
  if (!cell) return { key, label, state: 'loading', text: STATE_TEXT.loading, sub: '', mismatch: false, value: null }
  if (cell.status !== 'ok') {
    const state = cell.status === 'uninitialized' || cell.status === 'forbidden' || cell.status === 'queued' ? cell.status : 'error'
    return { key, label, state, text: STATE_TEXT[state], sub: '', mismatch: false, value: null, cell }
  }
  const value = Number(cell.value)
  if (!Number.isFinite(value)) return { key, label, state: 'error', text: STATE_TEXT.error, sub: '', mismatch: false, value: null, cell }
  return { key, label, state: value === 0 ? 'zero' : 'value', text: formatDecimalMoney(value),
    // 遮住金额时零和非零长得一样（不写“确实为零”），免得从说明反推出余额。
    sub: value === 0 && !privacyLocked.value ? '确实为零' : subText(key, cell), mismatch: cell.check ? !cell.check.matches : false, value, cell }
}

const money = (value: unknown) => formatDecimalMoney(Number(value ?? 0))

/** 只有读到了数（含确实为零）的格子能点开来源；无权、未开账、排队、没读到都不去取明细，免得绕过汇总那格的权限。 */
export const bossFigureOpenable = (item: BossFigureView) => item.state === 'value' || item.state === 'zero'

/** 点开一个数时卡上列的构成和提醒（来源卡的 breakdown / note）。 */
export function bossFigureTarget(item: BossFigureView, month: string, currency?: string): BossFigureTarget {
  const cell = item.cell
  const breakdown: NonNullable<BossFigureTarget['breakdown']> = []
  const notes: string[] = []
  if (cell?.status === 'ok') {
    if (item.key === 'funds') {
      for (const row of cell.accounts || []) {
        breakdown.push({ key: row.bank_account, label: row.bank || originWarehouseLabel(row.account), text: money(row.balance), money: true })
        for (const pending of row.unreconciled || []) {
          if (pending.count) breakdown.push({ key: `${row.bank_account}:${pending.currency}`, label: `其中未核流水（${pending.currency}）`,
            text: `${pending.count} 笔 · ${money(pending.amount)}`, money: true })
        }
      }
      notes.push('按总账余额，不是银行实时余额。')
      if (cell.unreconciled_status && cell.unreconciled_status !== 'ok') notes.push('未核流水这次没读到。')
    }
    if (item.key === 'payable' && cell.movement) {
      if (cell.movement.status === 'ok') {
        const words: [string, string][] = [['opening_balance', '期初'], ['invoiced_amount', '本期应付'], ['paid_amount', '本期付款'],
          ['return_amount', '本期退货'], ['closing_balance', '期末']]
        for (const [field, label] of words) breakdown.push({ key: field, label, text: money(cell.movement[field]), money: true })
      } else notes.push(cell.movement.status === 'forbidden' ? '期初与增减：当前账号无权查看。' : '期初与增减这次没读到。')
    }
    if (item.key === 'stock') notes.push('按成本计，不按售价估。')
    if (item.key === 'net_sales') {
      const profit = cell.gross_profit
      if (profit?.status === 'ok') {
        const selling = Number(profit.selling_amount || 0), gross = Number(profit.gross_profit || 0)
        breakdown.push({ key: 'buying', label: '销售成本', text: money(profit.buying_amount), money: true })
        breakdown.push({ key: 'gross', label: '毛利', text: money(gross), money: true })
        if (selling) breakdown.push({ key: 'margin', label: '毛利率', text: `${((gross / selling) * 100).toFixed(1)}%`, money: true })
      } else if (profit) notes.push(profit.status === 'forbidden' ? '毛利：当前账号无权查看。' : '毛利这次没读到。')
      notes.push('不含工资、折旧等费用，不是净利。')
    }
    if (cell.check && !cell.check.matches) notes.push(`和逐笔流水合计 ${money(cell.check.lines_total)} 对不上，请核对。`)
  }
  return { label: `${month} · ${item.label}`, figure: item.key, month, expected: item.value, breakdown, note: notes.join(' '), currency }
}

export function useBossFigures(month: MaybeRefOrGetter<string>, enabled: MaybeRefOrGetter<boolean> = true) {
  // 登录层回 403 时共用拦截器会整段清掉本账号缓存，在途结果也不回填：“无权查看”不能靠缓存里的值，单独记在这里。
  const denied = ref(false)
  const read = useReadResource<BossFiguresPayload>({
    key: () => toValue(enabled) && canSeeBossFigures.value && erpnextBoot.value?.default_company
      ? liveResourceKey('boss-figures', { host: location.host, company: erpnextBoot.value.default_company, month: toValue(month) })
      : null,
    fetcher: async () => {
      try {
        const data = (await getBossFigures(toValue(month))).data as BossFiguresPayload
        denied.value = false
        return data
      } catch (failure: any) {
        if (failure?.response?.status === 403) denied.value = true
        throw failure
      }
    },
    background: true,
  })
  const forbidden = computed(() => denied.value)
  const payload = computed(() => forbidden.value ? undefined : read.data.value)
  // 这次没读到：不拿上次的数顶替（五个数是经营判断依据），只留上次成功的时刻，旁边给“再读一次”。
  const failed = computed(() => !forbidden.value && Boolean(read.error.value))
  const items = computed<BossFigureView[]>(() => BOSS_FIGURE_ORDER.map((key) => forbidden.value
    ? { key, label: BOSS_FIGURE_LABELS[key], state: 'forbidden', text: STATE_TEXT.forbidden, sub: '', mismatch: false, value: null }
    : view(key, payload.value?.figures?.[key], failed.value)))
  return {
    items,
    payload,
    failed,
    forbidden,
    loading: computed(() => read.initialLoading.value || read.refreshing.value),
    /** 上次读成功的时刻（毫秒）：读失败时照旧显示它，不把发起时刻当数据新鲜度（审计 P2-4）。 */
    readAt: read.updatedAt,
    refresh: read.refresh,
  }
}
