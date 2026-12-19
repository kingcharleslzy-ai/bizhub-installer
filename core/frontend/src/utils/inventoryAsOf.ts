// 库存“截至哪天”：地址里只放快捷项代号（?as_of=today/last_month_end/this_month_end），
// 逐批、分规格和按类库存页共用，也支持保存具体日期的书签。
export function localDateText(value = new Date()): string {
  const year = value.getFullYear()
  const month = `${value.getMonth() + 1}`.padStart(2, '0')
  const day = `${value.getDate()}`.padStart(2, '0')
  return `${year}-${month}-${day}`
}

export function monthEndText(value = new Date()): string {
  return localDateText(new Date(value.getFullYear(), value.getMonth() + 1, 0))
}

export function previousMonthEndText(value = new Date()): string {
  return localDateText(new Date(value.getFullYear(), value.getMonth(), 0))
}

export const AS_OF_SHORTCUTS: Array<{ code: string; label: string; date: (today?: Date) => string }> = [
  { code: 'today', label: '今天', date: localDateText },
  { code: 'last_month_end', label: '上月月底', date: previousMonthEndText },
  { code: 'this_month_end', label: '本月月底', date: monthEndText },
]

// 快捷项代号之外，也认旧链接带来的月份（YYYY-MM → 该月月底，本月按今天）和具体日期（#1199）。
export function asOfDate(code: unknown, today = new Date()): string | null {
  const raw = String((Array.isArray(code) ? code[0] : code) ?? '').trim()
  const shortcut = AS_OF_SHORTCUTS.find((item) => item.code === raw)?.date(today)
  if (shortcut) return shortcut
  if (/^\d{4}-\d{2}$/.test(raw)) return monthEndAsOf(raw, today) || null
  const matched = /^(\d{4})-(\d{2})-(\d{2})$/.exec(raw)
  if (!matched) return null
  const parsed = new Date(Number(matched[1]), Number(matched[2]) - 1, Number(matched[3]))
  return localDateText(parsed) === raw ? raw : null
}

// 旧“某月”地址 → 该月月底；本月（或认不出的月份）不带日期，按今天看。
export function monthEndAsOf(month: unknown, today = new Date()): string | undefined {
  const matched = /^(\d{4})-(0[1-9]|1[0-2])$/.exec(String(month ?? '').trim())
  if (!matched) return undefined
  const end = new Date(Number(matched[1]), Number(matched[2]), 0)
  return end < new Date(today.getFullYear(), today.getMonth(), 1) ? localDateText(end) : undefined
}

export function asOfCode(date: string): string | null {
  return AS_OF_SHORTCUTS.find((item) => item.date() === date)?.code || null
}

// “今天” / “9 月 30 日”
export function asOfLabel(date: string, today = new Date()): string {
  if (date === localDateText(today)) return '今天'
  const matched = /^(\d{4})-(\d{2})-(\d{2})$/.exec(date)
  if (!matched) return date
  const sameYear = Number(matched[1]) === today.getFullYear()
  return `${sameYear ? '' : `${matched[1]} 年 `}${Number(matched[2])} 月 ${Number(matched[3])} 日`
}

// 截至日期变了以后地址里的 as_of 该写成什么：返回 null 表示地址不用动。
// 地址里已有的值（快捷项代号、旧链接带来的月份或具体日期）正好表示这一天时原样保留，
// 刷新、转发都还是这一天；否则只写快捷项代号，自选日期和“今天”不进地址（#1199 审查）。
export function asOfQueryUpdate(date: string, currentRaw: unknown): string | undefined | null {
  const raw = String((Array.isArray(currentRaw) ? currentRaw[0] : currentRaw) ?? '').trim()
  if (raw && asOfDate(raw) === date) return null
  const code = asOfCode(date)
  const next = code && code !== 'today' ? code : undefined
  return (next || '') === raw ? null : next
}
