// 后台快照（管理端总览 / 员工首页）的新鲜度：接口照常 200 返回旧快照时，数字保留，
// 只在快照已过时时给一行小字“数据生成于 HH:MM，已过时”。

export const BEIJING_TIME_ZONE = 'Asia/Shanghai'
const clockFormatter = new Intl.DateTimeFormat('zh-CN', { timeZone: BEIJING_TIME_ZONE, hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })

// 全站时间口径是北京时间（所有者 12-08：“客户端页面、后端的时间都要按照 UTC+8 这个时区来设置”）。
// 页面读任何时刻（后端接口给的、ERPNext 直读的）只经这一个函数：带时区的照用；不带时区的当北京时间
// （ERPNext 站点时刻本就是北京时间，后端接口交出的一律带 +08:00）；只有日期的当北京时间当天零点。
// 为什么：原来这里把不带时区的当世界时、运行状态页另有一套、别处 new Date 按浏览器时区，同一个时刻
// 三处三种读法，12-08 大屏把 14:59 显示成 22:59（#3880）。后端口径写在 backend/kernel/runtime/business_year.py。
export function parseServerTime(value: unknown): Date | null {
  if (value instanceof Date) return Number.isNaN(value.getTime()) ? null : value
  const raw = String(value || '').trim()
  if (!raw) return null
  const normalized = raw.replace(' ', 'T').replace(/(\.\d{3})\d+/, '$1')
  const zoned = /(?:[zZ]|[+-]\d{2}:?\d{2})$/.test(normalized)
    ? normalized
    : /^\d{4}-\d{2}-\d{2}$/.test(normalized) ? `${normalized}T00:00:00+08:00` : `${normalized}+08:00`
  const parsed = new Date(zoned)
  return Number.isNaN(parsed.getTime()) ? null : parsed
}

export function snapshotClock(generatedAt: unknown): string {
  const parsed = parseServerTime(generatedAt)
  if (!parsed) return ''
  return clockFormatter.format(parsed)
}

// 给人看的“几月几日 时:分”（北京时间）；只有日期时只写日期，认不出的写空串，不露原始字符串。
export function snapshotDateTime(value: unknown): string {
  const raw = String(value || '').trim()
  const dateOnly = raw.match(/^(\d{4})-(\d{2})-(\d{2})$/)
  if (dateOnly) return `${Number(dateOnly[2])}月${Number(dateOnly[3])}日`
  const parsed = parseServerTime(raw)
  if (!parsed) return ''
  const parts = Object.fromEntries(new Intl.DateTimeFormat('zh-CN', {
    timeZone: BEIJING_TIME_ZONE,
    month: 'numeric',
    day: 'numeric',
    hour: '2-digit',
    minute: '2-digit',
    hourCycle: 'h23',
  }).formatToParts(parsed).map((part) => [part.type, part.value]))
  return `${Number(parts.month)}月${Number(parts.day)}日 ${parts.hour}:${parts.minute}`
}

export function staleSnapshotText(generatedAt: unknown, stale: unknown): string {
  if (stale !== true) return ''
  const clock = snapshotClock(generatedAt)
  return clock ? `数据生成于 ${clock}，已过时` : '数据已过时'
}

// 统一口径的“算于几点几分”：后端把这次用到的算出结果里最早那份的计算时刻放在响应头 X-Bizhub-Computed-At。
// 传进页面主要读数的响应（可多个），取最早那份；没有这个头（每次现算的）就不显示。
export function computedAtText(responses: unknown[]): string {
  let oldest: Date | null = null
  for (const response of responses) {
    const headers = (response as { headers?: Record<string, unknown> } | null | undefined)?.headers
    const parsed = parseServerTime(headers?.['x-bizhub-computed-at'])
    if (parsed && (!oldest || parsed < oldest)) oldest = parsed
  }
  if (!oldest) return ''
  return `算于 ${clockFormatter.format(oldest)}`
}
