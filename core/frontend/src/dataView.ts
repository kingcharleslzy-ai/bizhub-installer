// Pure rules for tables (the director's live table and page tables):
// formatting, sort, filter, CSV, the column display dictionary and the
// director's table transform. No totals are ever computed here; the rows are
// the read tool's / page's rows. Only type imports so node --test can load it.
import type { ColumnDictionary, ColumnFieldEntry } from './profileContract'
import { maskPageNumber } from './privacyMask'

export type PresentFormat = 'int' | 'decimal2' | 'percent' | 'date' | 'month' | 'datetime' | 'text'
// aliases: other row keys holding the same field (first non-empty wins); a
// dotted field (``delta.stock_quantity``) also reads a nested row.
export type PresentColumn = {
  field: string
  label: string
  format?: PresentFormat
  align?: 'left' | 'center' | 'right'
  // 列宽（如 '88px'、'12%'）。拆成多段的表（按月、按组）写上列宽，各段同名列上下对齐。
  width?: string
  enum?: Record<string, string>
  aliases?: string[]
}
export type PresentEvidence = { kind: 'wechat_image' | 'mail_attachment' | 'employee_file'; ref: number | string }
// __doc：这一行对应的 ERPNext 单号（meta.doc_type 那类单据），点行打开 ERPNext 自带单据页（#3981）。
export type PresentRow = Record<string, unknown> & { __evidence?: PresentEvidence[]; __doc?: string }
export type PresentSpec = { spec_version: 1; kind: 'table'; title: string; columns: PresentColumn[]; note?: string }
export type CatalogHint = {
  view_id: string
  dataset_id: string
  title?: string
  route: { name: string; params?: Record<string, string>; query?: Record<string, string> }
}
export type PresentMeta = {
  source_tool: string
  source_params_summary?: unknown
  row_count: number
  shown_rows: number
  truncated: boolean
  generated_at: string
  columns_allowed?: string[]
  // The server applied the column dictionary (labels, enums, hidden internal ids).
  dictionary_applied?: boolean
  // The formal page table holding this result, opened with the same columns.
  catalog_hint?: CatalogHint
  // 每行是哪类 ERPNext 单据（行里 __doc 是单号）：点行打开那张单据。
  doc_type?: string
  // 表下“来源”的人话说法（单据类型、报表名或数据标题）；没有就不写来源，不露查账工具名（#3994）。
  source_label?: string
}
// rows_dropped: the browser session could not keep the rows (size limit).
export type PresentedView = { action_id: string; spec: PresentSpec; rows: PresentRow[]; meta: PresentMeta; rows_dropped?: boolean }
export type SortState = { field: string; direction: 'asc' | 'desc' } | null

const NUMERIC_FORMATS = new Set<PresentFormat>(['int', 'decimal2', 'percent'])

function isEmpty(value: unknown) {
  return value === null || value === undefined || value === ''
}

export function cellValue(row: PresentRow, column: Pick<PresentColumn, 'field' | 'aliases'>): unknown {
  for (const key of [column.field, ...(column.aliases || [])]) {
    if (!isEmpty(row[key])) return row[key]
  }
  if (column.field in row || !column.field.includes('.')) return row[column.field]
  let current: unknown = row
  for (const part of column.field.split('.')) {
    if (!current || typeof current !== 'object') return undefined
    current = (current as Record<string, unknown>)[part]
  }
  return current
}

// Up to ``size`` rows spread evenly over the table (not just its head, which
// may be one month's or one kind's rows).
export function sampleRows<T>(rows: readonly T[], size = 50): T[] {
  if (rows.length <= size) return [...rows]
  const step = rows.length / size
  return Array.from({ length: size }, (_, index) => rows[Math.floor(index * step)]!)
}

export function isNumericColumn(rows: readonly PresentRow[], column: PresentColumn) {
  if (column.format && NUMERIC_FORMATS.has(column.format)) return true
  if (column.format || column.enum) return false
  const values = sampleRows(rows).map((row) => cellValue(row, column)).filter((value) => !isEmpty(value))
  return values.length > 0 && values.every((value) => typeof value === 'number' && Number.isFinite(value))
}

// Large-table guard: up to the threshold every row is rendered; above it the
// (filtered + sorted) rows are shown one page at a time. Sort, filters, the
// director transform and CSV always work on all rows.
export const DATAVIEW_PAGE_THRESHOLD = 300
export const DATAVIEW_PAGE_SIZE = 100

// 重队列可直接指定每页行数。其他表保留原来的大表门槛。
export type PageSize = 50 | 100
export function pageCount(total: number, pageSize?: PageSize) {
  return total > (pageSize ?? DATAVIEW_PAGE_THRESHOLD) ? Math.ceil(total / (pageSize ?? DATAVIEW_PAGE_SIZE)) : 1
}

export function pageRows<T>(rows: readonly T[], page: number, pageSize?: PageSize): readonly T[] {
  const pages = pageCount(rows.length, pageSize)
  if (pages === 1) return rows
  const current = Math.min(Math.max(1, Math.trunc(page) || 1), pages)
  const size = pageSize ?? DATAVIEW_PAGE_SIZE
  return rows.slice((current - 1) * size, current * size)
}

export function formatCell(value: unknown, format?: PresentFormat, enumLabels?: Record<string, string>): string {
  if (isEmpty(value)) return ''
  if (enumLabels && Object.prototype.hasOwnProperty.call(enumLabels, String(value))) return enumLabels[String(value)]!
  if (typeof value === 'boolean') return value ? '是' : '否'
  const number = typeof value === 'number' ? value : Number(value)
  const numeric = typeof value === 'number' || (typeof value === 'string' && value.trim() !== '' && Number.isFinite(number))
  if (format === 'int' && numeric) {
    return number.toLocaleString('zh-CN', { maximumFractionDigits: Number.isInteger(number) ? 0 : 2 })
  }
  // 两位小数的是金额：隐私模式下统一输出定长 ****（见 privacyMask）。
  if (format === 'decimal2' && numeric) {
    return maskPageNumber(number.toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 }).replace('-', '−'))
  }
  // percent: the value is a ratio (0.25 → 25%).
  if (format === 'percent' && numeric) return `${(number * 100).toLocaleString('zh-CN', { maximumFractionDigits: 1 })}%`
  // 日期：今年的写“月-日”，不是今年的带年份（设计规矩“字体和字号”）。
  if (format === 'date') {
    const day = String(value).slice(0, 10)
    return day.startsWith(`${new Date().getFullYear()}-`) ? day.slice(5) : day
  }
  if (format === 'month') return String(value).slice(0, 7)
  if (format === 'datetime') return String(value).replace('T', ' ').slice(0, 16)
  if (!format && typeof value === 'number') return value.toLocaleString('zh-CN', { maximumFractionDigits: 3 })
  return String(value)
}

export function columnText(row: PresentRow, column: PresentColumn): string {
  return formatCell(cellValue(row, column), column.format, column.enum)
}

// Header click cycles ascending → descending → unsorted.
export function nextSort(state: SortState, field: string): SortState {
  if (!state || state.field !== field) return { field, direction: 'asc' }
  return state.direction === 'asc' ? { field, direction: 'desc' } : null
}

const ZH_COLLATOR = new Intl.Collator('zh')

export function sortRows(rows: readonly PresentRow[], columns: readonly PresentColumn[], sort: SortState): PresentRow[] {
  const copy = [...rows]
  if (!sort) return copy
  const column = columns.find((item) => item.field === sort.field)
  if (!column) return copy
  const numeric = isNumericColumn(rows, column)
  const sign = sort.direction === 'asc' ? 1 : -1
  // One sort key per row (not per comparison); enum columns sort by the label
  // the user sees.
  const keys = new Map<PresentRow, number | string | null>(copy.map((row) => {
    const value = cellValue(row, column)
    if (isEmpty(value)) return [row, null]
    if (numeric) return [row, Number(value)]
    return [row, column.enum ? formatCell(value, column.format, column.enum) : String(value)]
  }))
  return copy.sort((left, right) => {
    const a = keys.get(left) ?? null
    const b = keys.get(right) ?? null
    // Empty cells stay last in both directions.
    if (a === null || b === null) return Number(a === null) - Number(b === null)
    if (numeric) return (Number(a) - Number(b)) * sign
    return ZH_COLLATOR.compare(String(a), String(b)) * sign
  })
}

export function parseNumericFilter(text: string): { op: '>=' | '<=' | '>' | '<' | '='; value: number } | null {
  const match = /^\s*(>=|<=|>|<|=)?\s*(-?\d+(?:\.\d+)?)\s*$/.exec(text)
  if (!match) return null
  return { op: (match[1] || '=') as '>=' | '<=' | '>' | '<' | '=', value: Number(match[2]) }
}

function matchesNumber(value: unknown, filter: NonNullable<ReturnType<typeof parseNumericFilter>>) {
  if (isEmpty(value)) return false
  const number = Number(value)
  if (!Number.isFinite(number)) return false
  if (filter.op === '>=') return number >= filter.value
  if (filter.op === '<=') return number <= filter.value
  if (filter.op === '>') return number > filter.value
  if (filter.op === '<') return number < filter.value
  return number === filter.value
}

function includesText(row: PresentRow, column: PresentColumn, needle: string) {
  const value = cellValue(row, column)
  return !isEmpty(value) && (String(value).toLowerCase().includes(needle)
    || columnText(row, column).toLowerCase().includes(needle))
}

// Keyword: case-insensitive substring over every column. Column filters: a
// numeric column takes ">=100" style comparisons, anything else a substring.
export function filterRows(
  rows: readonly PresentRow[],
  columns: readonly PresentColumn[],
  keyword: string,
  columnFilters: Readonly<Record<string, string>>,
): PresentRow[] {
  const needle = keyword.trim().toLowerCase()
  const active = columns
    .map((column) => ({ column, text: String(columnFilters[column.field] || '').trim() }))
    .filter((item) => item.text)
    .map((item) => ({
      ...item,
      numeric: isNumericColumn(rows, item.column) ? parseNumericFilter(item.text) : null,
    }))
  return rows.filter((row) => {
    if (needle && !columns.some((column) => includesText(row, column, needle))) return false
    return active.every(({ column, text, numeric }) => {
      if (numeric) return matchesNumber(cellValue(row, column), numeric)
      return includesText(row, column, text.toLowerCase())
    })
  })
}

function csvCell(value: unknown) {
  const text = isEmpty(value) ? '' : String(value)
  return /[",\n\r]/.test(text) ? `"${text.replace(/"/g, '""')}"` : text
}

// Raw values (no thousands separators) so a paste into a sheet stays numeric;
// enum codes are written as their labels.
export function rowsToCsv(columns: readonly PresentColumn[], rows: readonly PresentRow[]) {
  return [
    columns.map((column) => csvCell(column.label || column.field)).join(','),
    ...rows.map((row) => columns.map((column) => {
      const value = cellValue(row, column)
      return csvCell(column.enum ? formatCell(value, column.format, column.enum) : value)
    }).join(',')),
  ].join('\n')
}

// ---------------------------------------------------------------------------
// Column display dictionary (generated from the Profile; see columnDictionary.ts)
// ---------------------------------------------------------------------------

function globMatches(pattern: string, name: string) {
  const source = pattern.split('*').map((part) => part.replace(/[.+?^${}()|[\]\\]/g, '\\$&')).join('.*')
  return new RegExp(`^${source}$`).test(name)
}

// A row key → its dictionary entry (directly or through an alias).
export function fieldEntry(dictionary: ColumnDictionary, name: string): { field: string; entry: ColumnFieldEntry } | null {
  if (dictionary.fields[name]) return { field: name, entry: dictionary.fields[name]! }
  for (const [field, entry] of Object.entries(dictionary.fields)) {
    if (entry.aliases?.includes(name)) return { field, entry }
  }
  return null
}

// Internal numbers (ids, message ids, refs, hashes) are hidden unless the
// entry explicitly says otherwise.
export function isHiddenField(dictionary: ColumnDictionary, name: string, hidden?: boolean) {
  if (hidden !== undefined) return hidden
  return dictionary.internal_id_patterns.some((pattern) => globMatches(pattern, name))
}

export type DatasetColumns = {
  title: string
  columns: PresentColumn[]
  visible: string[]
  evidence: { field: string; kind: 'wechat_image' | 'mail_attachment' } | null
}

export function datasetColumns(dictionary: ColumnDictionary, datasetId: string): DatasetColumns | null {
  const dataset = dictionary.datasets[datasetId]
  if (!dataset) return null
  const columns: PresentColumn[] = []
  const visible: string[] = []
  for (const field of dataset.fields) {
    const entry = { ...dictionary.fields[field]!, ...(dataset.overrides?.[field] || {}) }
    columns.push({
      field,
      label: entry.label,
      ...(entry.format ? { format: entry.format } : {}),
      ...(entry.enum ? { enum: entry.enum } : {}),
      ...(entry.aliases?.length ? { aliases: entry.aliases } : {}),
    })
    if (!isHiddenField(dictionary, field, entry.hidden_by_default)) visible.push(field)
  }
  return { title: dataset.title, columns, visible, evidence: dataset.evidence || null }
}

// A live table the server did not pass through the dictionary (a mock, or a
// history snapshot from before it existed): translate labels and enums and
// drop internal id columns here. Keeps the spec's columns when all would go.
// hide：只给总监对话里服务器没过字典的表藏内部编号；页面自己点名的栏目一栏不藏，只补说法和格式。
export function dictionaryColumns(dictionary: ColumnDictionary, columns: readonly PresentColumn[], hide = true): PresentColumn[] {
  const mapped = columns.flatMap((column): PresentColumn[] => {
    const found = fieldEntry(dictionary, column.field)
    if (hide && isHiddenField(dictionary, column.field, found?.entry.hidden_by_default)) return []
    if (!found) return [column]
    const { entry } = found
    return [{
      ...column,
      label: column.label && column.label !== column.field ? column.label : entry.label,
      ...(column.format || !entry.format ? {} : { format: entry.format }),
      ...(column.enum || !entry.enum ? {} : { enum: entry.enum }),
    }]
  })
  return mapped.length ? mapped : [...columns]
}

// ---------------------------------------------------------------------------
// Director table transform: ?t=<base64url(JSON)> on a page with dataset tables
// ---------------------------------------------------------------------------

export type TableFilterOp = 'eq' | 'contains' | 'gte' | 'lte'
export type TableFilter = { field: string; op: TableFilterOp; value: string | number }
export type TableTransform = {
  dataset_id: string
  filter?: TableFilter[]
  sort?: { field: string; dir: 'asc' | 'desc' }
  columns?: string[]
}

const FILTER_OPS: readonly TableFilterOp[] = ['eq', 'contains', 'gte', 'lte']

export function encodeTableTransform(transform: TableTransform): string {
  let binary = ''
  for (const byte of new TextEncoder().encode(JSON.stringify(transform))) binary += String.fromCharCode(byte)
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

// The transform for one page table, or null when absent, malformed, for
// another table or naming fields outside the dataset (a hand-edited URL).
export function decodeTableTransform(raw: unknown, datasetId: string, fields: readonly string[]): TableTransform | null {
  if (typeof raw !== 'string' || !raw || raw.length > 4000) return null
  let parsed: any
  try {
    const base64 = raw.replace(/-/g, '+').replace(/_/g, '/')
    const binary = atob(base64 + '='.repeat((4 - (base64.length % 4)) % 4))
    parsed = JSON.parse(new TextDecoder().decode(Uint8Array.from(binary, (char) => char.charCodeAt(0))))
  } catch {
    return null
  }
  if (!parsed || typeof parsed !== 'object' || parsed.dataset_id !== datasetId) return null
  const known = new Set(fields)
  const transform: TableTransform = { dataset_id: datasetId }
  if (parsed.filter !== undefined) {
    if (!Array.isArray(parsed.filter) || parsed.filter.some((item: any) => !item || !known.has(item.field)
      || !FILTER_OPS.includes(item.op) || !['string', 'number'].includes(typeof item.value))) return null
    transform.filter = parsed.filter.map((item: any) => ({ field: item.field, op: item.op, value: item.value }))
  }
  if (parsed.sort !== undefined) {
    if (!parsed.sort || !known.has(parsed.sort.field) || !['asc', 'desc'].includes(parsed.sort.dir)) return null
    transform.sort = { field: parsed.sort.field, dir: parsed.sort.dir }
  }
  if (parsed.columns !== undefined) {
    if (!Array.isArray(parsed.columns) || !parsed.columns.length || parsed.columns.some((field: unknown) => !known.has(field as string))) return null
    transform.columns = [...parsed.columns]
  }
  return transform
}

function compareValues(value: unknown, target: string | number) {
  const left = Number(value)
  const right = Number(target)
  if (typeof value !== 'boolean' && Number.isFinite(left) && Number.isFinite(right) && String(value).trim() !== '') return left - right
  return String(value).localeCompare(String(target))
}

// eq / contains match the raw code or the label the user sees.
export function applyTableFilters(rows: readonly PresentRow[], columns: readonly PresentColumn[], filters: readonly TableFilter[]): PresentRow[] {
  return rows.filter((row) => filters.every((item) => {
    const column = columns.find((candidate) => candidate.field === item.field)
    if (!column) return false
    const value = cellValue(row, column)
    if (isEmpty(value)) return false
    const target = String(item.value)
    if (item.op === 'eq') return String(value) === target || columnText(row, column) === target || compareValues(value, item.value) === 0
    if (item.op === 'contains') return includesText(row, column, target.toLowerCase())
    const order = compareValues(value, item.value)
    return item.op === 'gte' ? order >= 0 : order <= 0
  }))
}

const OP_TEXT: Record<TableFilterOp, string> = { eq: '=', contains: '包含', gte: '≥', lte: '≤' }

export function describeTransform(transform: TableTransform, columns: readonly PresentColumn[]): string {
  const label = (field: string) => columns.find((column) => column.field === field)?.label || field
  const parts = (transform.filter || []).map((item) => {
    const column = columns.find((candidate) => candidate.field === item.field)
    const value = column?.enum?.[String(item.value)] ?? String(item.value)
    return `${label(item.field)} ${OP_TEXT[item.op]} ${value}`
  })
  if (transform.sort) parts.push(`按${label(transform.sort.field)}${transform.sort.dir === 'asc' ? '升序' : '降序'}`)
  if (transform.columns) parts.push(`只看 ${transform.columns.map(label).join('、')}`)
  return parts.join('；')
}

/** 表里这一行是哪张 ERPNext 单据（点开在单据卡里看，#4009）；不是单据行就是 null。 */
export function rowDocument(meta: PresentMeta | undefined, row: PresentRow): { doctype: string; name: string } | null {
  const doctype = typeof meta?.doc_type === 'string' ? meta.doc_type.trim() : ''
  const name = typeof row.__doc === 'string' ? row.__doc.trim() : ''
  return doctype && name ? { doctype, name } : null
}
