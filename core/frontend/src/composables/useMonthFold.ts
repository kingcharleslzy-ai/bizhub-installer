import { computed, ref, watch, type Ref } from 'vue'

// 台账“按月折叠流水”的通用部分（页面形态：台账）：按月分组、月份写法、哪些月展开。
// 谁分组（后端已分好 / 前端按日期分）、每月合计怎么说、月内怎么画、点行去哪，都由页面给。

export const UNDATED_MONTH = '未标日期'

export type MonthGroup<T> = { key: string, rows: T[] }

// “年-月”做键，从新到旧；没写日期的单独一组排最后。
export function monthKeyOf(date: unknown): string {
  const matched = /^(\d{4})-(\d{2})/.exec(String(date || ''))
  return matched ? `${matched[1]}-${matched[2]}` : UNDATED_MONTH
}

export function groupByMonth<T>(rows: readonly T[], dateOf: (row: T) => unknown): MonthGroup<T>[] {
  const groups = new Map<string, T[]>()
  for (const row of rows) {
    const key = monthKeyOf(dateOf(row))
    const list = groups.get(key)
    if (list) list.push(row)
    else groups.set(key, [row])
  }
  return [...groups.entries()]
    .sort(([left], [right]) => (left === UNDATED_MONTH ? 1 : right === UNDATED_MONTH ? -1 : right.localeCompare(left)))
    .map(([key, list]) => ({ key, rows: list }))
}

// “N 月”；不是基准年（页面所选年份，没有年份切换的用今年）时写“YYYY 年 N 月”。
export function monthTitle(key: string, referenceYear: number): string {
  const matched = /^(\d{4})-(\d{2})$/.exec(key)
  if (!matched) return key
  const month = `${Number(matched[2])} 月`
  return Number(matched[1]) === referenceYear ? month : `${matched[1]} 年 ${month}`
}

export type MonthFoldOptions = {
  // 当前月份键（新到旧）。
  keys: Ref<readonly string[]>
  // 数据来源一变（换年份、换类别）就在第一次读完后重置展开；后台换新不重置。
  resetKey: Ref<unknown>
  // 默认展开最近几个有数据的月。
  defaultOpenCount?: number
  // 筛选或搜索时全部展开；lockWhenExpandAll 为真时不能收起。
  expandAll?: Ref<boolean>
  lockWhenExpandAll?: boolean
}

export function useMonthFold(options: MonthFoldOptions) {
  const expanded = ref<Set<string>>(new Set())
  const collapsed = ref<Set<string>>(new Set())
  let pendingReset = true

  function reset() {
    expanded.value = new Set(options.keys.value.slice(0, options.defaultOpenCount ?? 1))
    collapsed.value = new Set()
  }

  // 页面在拿到新来源的数据时换 resetKey：已有月份就当场重置，还没有就等第一批月份到了再重置。
  watch(options.resetKey, () => {
    if (options.keys.value.length) {
      pendingReset = false
      reset()
    } else {
      pendingReset = true
    }
  })
  watch(options.keys, (keys) => {
    if (!pendingReset || !keys.length) return
    pendingReset = false
    reset()
  }, { immediate: true })
  // 筛选开关一变，手动收起的记录作废。
  watch(() => Boolean(options.expandAll?.value), () => { collapsed.value = new Set() })

  const locked = computed(() => Boolean(options.expandAll?.value && options.lockWhenExpandAll))

  function isOpen(key: string) {
    if (options.expandAll?.value) return locked.value || !collapsed.value.has(key)
    return expanded.value.has(key)
  }

  function toggle(key: string) {
    if (locked.value) return
    if (options.expandAll?.value) {
      const next = new Set(collapsed.value)
      if (next.has(key)) next.delete(key)
      else next.add(key)
      collapsed.value = next
      return
    }
    const next = new Set(expanded.value)
    if (next.has(key)) next.delete(key)
    else next.add(key)
    expanded.value = next
  }

  return { isOpen, toggle, locked, reset }
}
