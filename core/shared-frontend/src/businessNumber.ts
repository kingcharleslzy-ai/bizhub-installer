export type BusinessNumberPrecision = number | null

export type BusinessNumberFormatOptions = {
  /** null keeps every meaningful decimal place while removing trailing zeroes. */
  maxFractionDigits?: BusinessNumberPrecision
  useGrouping?: boolean
  emptyLabel?: string
  objectLabel?: string
}

const DEFAULT_MAX_FRACTION_DIGITS = 2
const STRICT_DECIMAL = /^[+-]?\d[\d,]*(?:\.\d+)?$/
const EMBEDDED_DECIMAL = /(^|[^A-Za-z0-9_.:])(-?\d[\d,]*\.\d+)(?![0-9_.])/g

function groupInteger(value: string): string {
  return value.replace(/\B(?=(\d{3})+(?!\d))/g, ',')
}

function normalizedPrecision(value: BusinessNumberPrecision | undefined): BusinessNumberPrecision {
  if (value === null) return null
  if (!Number.isInteger(value) || Number(value) < 0) return DEFAULT_MAX_FRACTION_DIGITS
  return Number(value)
}

function formatDecimalString(
  rawValue: string,
  maxFractionDigits: BusinessNumberPrecision,
  useGrouping: boolean,
): string | null {
  const normalized = rawValue.trim().replace(/,/g, '')
  const match = /^([+-]?)(\d+)(?:\.(\d+))?$/.exec(normalized)
  if (!match) return null

  const negative = match[1] === '-'
  const integer = (match[2] || '0').replace(/^0+(?=\d)/, '') || '0'
  const fraction = match[3] || ''
  let outputInteger = integer
  let outputFraction = fraction

  if (maxFractionDigits === null) {
    outputFraction = outputFraction.replace(/0+$/, '')
  } else {
    const kept = outputFraction.slice(0, maxFractionDigits).padEnd(maxFractionDigits, '0')
    const shouldRound = Number(outputFraction[maxFractionDigits] || '0') >= 5
    if (shouldRound) {
      const combined = BigInt(`${outputInteger}${kept}` || '0') + 1n
      const padded = combined.toString().padStart(outputInteger.length + maxFractionDigits, '0')
      outputInteger = maxFractionDigits > 0 ? padded.slice(0, -maxFractionDigits) || '0' : padded
      outputFraction = maxFractionDigits > 0 ? padded.slice(-maxFractionDigits) : ''
    } else {
      outputFraction = kept
    }
    outputFraction = outputFraction.replace(/0+$/, '')
  }

  const isZero = /^0+$/.test(outputInteger) && !outputFraction
  // 原文写明的“+”是业务含义（盘点差额 +1 = 多出来），显示时保留；零不带符号。
  const sign = isZero ? '' : negative ? '-' : match[1] === '+' ? '+' : ''
  const displayedInteger = useGrouping ? groupInteger(outputInteger) : outputInteger
  return `${sign}${displayedInteger}${outputFraction ? `.${outputFraction}` : ''}`
}

export function formatBusinessNumber(
  value: unknown,
  options: BusinessNumberFormatOptions = {},
): string {
  const emptyLabel = options.emptyLabel ?? '—'
  if (value === null || value === undefined || value === '') return emptyLabel

  const maxFractionDigits = normalizedPrecision(options.maxFractionDigits)
  const useGrouping = options.useGrouping !== false
  if (typeof value === 'bigint') return useGrouping ? groupInteger(value.toString()) : value.toString()

  if (typeof value === 'number') {
    if (!Number.isFinite(value)) return emptyLabel
    if (maxFractionDigits === null) return value.toLocaleString('zh-CN', { useGrouping, maximumFractionDigits: 20 })
    return value.toLocaleString('zh-CN', { useGrouping, maximumFractionDigits: maxFractionDigits })
  }

  const text = String(value).trim()
  if (!STRICT_DECIMAL.test(text)) return text || emptyLabel
  return formatDecimalString(text, maxFractionDigits, useGrouping) ?? text
}

export function formatBusinessTextNumbers(
  value: unknown,
  options: BusinessNumberFormatOptions = {},
): string {
  const emptyLabel = options.emptyLabel ?? '—'
  if (value === null || value === undefined || value === '') return emptyLabel
  if (typeof value === 'number' || typeof value === 'bigint') return formatBusinessNumber(value, options)

  const text = String(value).trim()
  if (!text) return emptyLabel
  if (STRICT_DECIMAL.test(text)) return formatBusinessNumber(text, options)

  const maxFractionDigits = normalizedPrecision(options.maxFractionDigits)
  const useGrouping = options.useGrouping !== false
  return text.replace(EMBEDDED_DECIMAL, (match, prefix: string, token: string) => {
    const fractionLength = token.replace(/,/g, '').split('.')[1]?.length || 0
    if (maxFractionDigits !== null && fractionLength <= maxFractionDigits) return match
    const formatted = formatDecimalString(token, maxFractionDigits, useGrouping)
    return formatted === null ? match : `${prefix}${formatted}`
  })
}

export function formatBusinessValue(
  value: unknown,
  options: BusinessNumberFormatOptions = {},
): string {
  const emptyLabel = options.emptyLabel ?? '—'
  if (value === null || value === undefined || value === '') return emptyLabel
  if (typeof value === 'boolean') return value ? '是' : '否'
  if (Array.isArray(value)) {
    const readable = value.filter((item) => ['string', 'number', 'bigint', 'boolean'].includes(typeof item))
    return readable.length === value.length
      ? readable.map((item) => formatBusinessValue(item, options)).join('、')
      : options.objectLabel ?? '查看业务明细'
  }
  if (typeof value === 'object') return options.objectLabel ?? '查看业务明细'
  return formatBusinessTextNumbers(value, options)
}

// 号码类字段（发票号码、运单号、税号……）是标识，不是数量：原样显示，不加千分位、不按数字截位。
// 20 位发票号码超出 JS 安全整数范围，按数字处理还可能改动末位（#1197/#1203）。
const IDENTIFIER_LABEL = /(号码|编号|单号|发票号|税号|账号|卡号|代码|识别号)$|^id$/i
const LONG_DIGIT_IDENTIFIER = /^\d{16,}$/

// 采购单号 PO（如“客户 PO”“PO”列）同样是号码。
const PO_LABEL = /(?:^|\s)PO$/

export function isIdentifierLabel(label: unknown): boolean {
  const text = String(label ?? '').trim()
  return IDENTIFIER_LABEL.test(text) || PO_LABEL.test(text)
}

export function formatBusinessField(
  label: unknown,
  value: unknown,
  options: BusinessNumberFormatOptions = {},
): string {
  if ((typeof value === 'string' || typeof value === 'number' || typeof value === 'bigint') && String(value).trim()) {
    const text = String(value).trim()
    if (isIdentifierLabel(label) || LONG_DIGIT_IDENTIFIER.test(text)) return text
  }
  return formatBusinessValue(value, options)
}

// 接口里的 ISO 时间（2026-10-16T13:28:24、2026-09-02T08:32:40Z）只在显示时改成
// “2026-10-16 13:28”；带时区的按北京时间换算，零点无时区的只显示日期。原值不变。
const ISO_TIMESTAMP = /^(\d{4}-\d{2}-\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?(Z|[+-]\d{2}:?\d{2})?$/

export function formatBusinessTimestamp(value: unknown): string | null {
  if (typeof value !== 'string') return null
  const match = ISO_TIMESTAMP.exec(value.trim())
  if (!match) return null
  const [, day, hour, minute, second, zone] = match
  if (!zone) return hour === '00' && minute === '00' && (!second || second === '00') ? day! : `${day} ${hour}:${minute}`
  const instant = new Date(value.trim())
  if (Number.isNaN(instant.getTime())) return null
  const parts = Object.fromEntries(new Intl.DateTimeFormat('zh-CN', { timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hourCycle: 'h23' }).formatToParts(instant).map((part) => [part.type, part.value]))
  return `${parts.year}-${parts.month}-${parts.day} ${parts.hour}:${parts.minute}`
}
