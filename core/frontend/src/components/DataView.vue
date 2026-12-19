<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { toast } from 'frappe-ui'
import { useRouter } from 'vue-router'
import EvidenceViewer from '@bizhub-shared/components/EvidenceViewer.vue'
import type { BusinessEvidenceItem } from '@bizhub-shared/types/business-detail'
import { managementProtectedMediaLoader } from '../adapters/businessEvidence'
import { privacyLocked } from '../privacyMask'
import { getMailAttachmentUrl, getMessageImageUrl } from '../api'
import { useDatasetColumns } from '../composables/useDatasetColumns'
import {
  applyTableFilters,
  cellValue,
  columnText,
  decodeTableTransform,
  describeTransform,
  dictionaryColumns,
  filterRows,
  isNumericColumn,
  nextSort,
  pageCount,
  pageRows,
  rowsToCsv,
  sortRows,
  type PageSize,
  type PresentColumn,
  type PresentEvidence,
  type PresentMeta,
  type PresentRow,
  type PresentSpec,
  type SortState,
  type TableTransform,
} from '../dataView'
import { COLUMN_DICTIONARY } from '@bizhub-desktop-profile/generated/columnDictionary'
import { formatMinute, snapshotLabel } from '../directorSession'

// Two modes: a director live table (spec + rows + meta from present_view), or
// a page table (datasetId: columns from the column dictionary, cells and row
// actions through slots, the director's ?t= transform applied on top).
const props = withDefaults(defineProps<{
  spec?: PresentSpec
  rows: PresentRow[]
  meta?: PresentMeta
  rowsDropped?: boolean
  // A pinned copy: the footer says "截至 …（钉住快照）" instead of "生成于".
  snapshot?: boolean
  expanded?: boolean
  datasetId?: string
  transform?: unknown
  dense?: boolean
  // 小表格模式：不渲染上方工具条（清除筛选/复制 CSV/筛选关键字/按列筛选）
  // 与表下“筛选后 N / 全部 N 行”；排序和总监筛选（?t=）保持可用。
  compact?: boolean
  // 整张表没有行时的那句话；某一格空着一律显示“—”，不借用这句。
  emptyText?: string
  actionsLabel?: string
  rowKey?: (row: PresentRow, index: number) => string | number
  rowClickable?: (row: PresentRow) => boolean
  // Page tables whose rows open a detail below them (``#row-detail`` slot).
  rowExpanded?: (row: PresentRow) => boolean
  // Extra row classes the page keeps from its hand-written table (e.g. a warning tint).
  rowClass?: (row: PresentRow) => string | Record<string, boolean> | undefined
  // 右边详情正开着的那一行（和 rowKey 同一个值）：淡底色＋左边一道 532 绿细线。
  pageSize?: PageSize
  selectedKey?: string | number | null
  // 固定列宽排版：拆成多段（按月、按组）的表都打开，各段同名列上下对齐；列宽取列定义的 width，没写的平分余下的宽。
  fixedColumns?: boolean
}>(), { rowsDropped: false, snapshot: false, expanded: false, dense: false, compact: false, emptyText: '', actionsLabel: '操作' })

const emit = defineEmits<{ close: []; 'clear-transform': []; 'row-activate': [row: PresentRow] }>()
const slots = defineSlots<Record<string, (props: any) => any>>()
const router = useRouter()

const keyword = ref('')
const columnFilters = ref<Record<string, string>>({})
const sort = ref<SortState>(null)
const showColumnFilters = ref(false)
const enlarged = ref(false)
const evidenceItems = ref<BusinessEvidenceItem[]>([])
const applied = ref<TableTransform | null>(null)
const page = ref(1)
const tableScroll = ref<HTMLElement | null>(null)
function changePage(delta: number) {
  page.value += delta
  const el = tableScroll.value
  if (el) {
    el.scrollTop = 0
    if (props.pageSize) el.scrollIntoView({ block: 'start' })
  }
}

const dataset = useDatasetColumns(() => props.datasetId)
const pageMode = computed(() => Boolean(props.datasetId))
const title = computed(() => props.spec?.title || dataset.value?.title || '')
const columns = computed<PresentColumn[]>(() => {
  if (dataset.value) {
    const fields = applied.value?.columns || dataset.value.visible
    return fields.map((field) => dataset.value!.columns.find((column) => column.field === field)!).filter(Boolean)
  }
  const specColumns = props.spec?.columns || []
  // 页面自己写的表（没有 meta）栏目就是页面点名要的，一栏不藏，只补说法和格式；总监对话里服务器没过字典的表才藏内部编号。
  if (props.meta?.dictionary_applied) return specColumns
  return dictionaryColumns(COLUMN_DICTIONARY, specColumns, Boolean(props.meta))
})
const numeric = computed(() => Object.fromEntries(columns.value.map((column) => [column.field, isNumericColumn(props.rows, column)])))
// Each step is its own cached computed: a sort click does not refilter, a
// page change only slices. Everything works on all rows; only rendering pages.
const filteredRows = computed(() => filterRows(
  applyTableFilters(props.rows, dataset.value?.columns || columns.value, applied.value?.filter || []),
  columns.value, keyword.value, columnFilters.value,
))
const visibleRows = computed(() => sortRows(filteredRows.value, dataset.value?.columns || columns.value, sort.value))
const pages = computed(() => pageCount(visibleRows.value.length, props.pageSize))
const renderedRows = computed(() => pageRows(visibleRows.value, page.value, props.pageSize))
const hasEvidence = computed(() => props.rows.some((row) => evidenceItemsFor(rowEvidence(row)).length > 0))
const fixedLayout = computed(() => props.fixedColumns || columns.value.some((column) => column.width))
const columnSpan = computed(() => columns.value.length + (hasEvidence.value ? 1 : 0) + (slots.actions ? 1 : 0))
const filtering = computed(() => Boolean(keyword.value.trim()
  || Object.values(columnFilters.value).some((value) => value.trim())
  || sort.value
  || applied.value))
const transformText = computed(() => (applied.value ? describeTransform(applied.value, dataset.value?.columns || []) : ''))
// compact 小表格没有表下脚注内容时连空 footer 也不渲染。
const hasFootnote = computed(() => Boolean(props.meta?.truncated
  || props.meta
  || (!props.rowsDropped && !props.compact)
  || snapshotText.value
  || generatedAt.value))
const snapshotText = computed(() => (props.snapshot ? snapshotLabel(props.meta?.generated_at || '') : ''))
const generatedAt = computed(() => formatMinute(props.meta?.generated_at || ''))

function align(column: PresentColumn) {
  return column.align || (numeric.value[column.field] ? 'right' : 'left')
}

function ariaSort(column: PresentColumn) {
  if (sort.value?.field !== column.field) return 'none'
  return sort.value.direction === 'asc' ? 'ascending' : 'descending'
}

function sortBy(column: PresentColumn) {
  sort.value = nextSort(sort.value, column.field)
}

function cellSlot(column: PresentColumn) {
  const name = `cell-${column.field}`
  return slots[name] ? name : 'cell'
}

// 只有真有长文字的靠左栏（这一页里有格子超过 24 个字）才在格子里折行，日期、短字一律一行。
const wrapColumns = computed(() => new Set(columns.value
  .filter((column) => align(column) === 'left' && renderedRows.value.some((row) => String(columnText(row, column) || '').length > 24))
  .map((column) => column.field)))
function display(row: PresentRow, column: PresentColumn) {
  const text = columnText(row, column)
  return text || '—'
}

function keyOf(row: PresentRow, index: number) {
  return props.rowKey ? props.rowKey(row, index) : index
}

function selected(row: PresentRow, index: number) {
  return props.selectedKey !== undefined && props.selectedKey !== null && keyOf(row, index) === props.selectedKey
}

function clickable(row: PresentRow) {
  return Boolean(props.rowClickable?.(row))
}

function activate(row: PresentRow) {
  if (clickable(row)) emit('row-activate', row)
}

function applyTransform() {
  applied.value = dataset.value
    ? decodeTableTransform(props.transform, props.datasetId!, dataset.value.columns.map((column) => column.field))
    : null
  sort.value = applied.value?.sort ? { field: applied.value.sort.field, direction: applied.value.sort.dir } : null
}

function clearTransform() {
  applied.value = null
  sort.value = null
  emit('clear-transform')
}

function clearFilters() {
  keyword.value = ''
  columnFilters.value = {}
  if (applied.value) clearTransform()
  sort.value = null
}

function flash(message: string, failed = false) {
  if (failed) toast.error(message)
  else toast.success(message)
}

// The visible (filtered + sorted) rows, raw values.
async function copyCsv() {
  const csv = rowsToCsv(columns.value, visibleRows.value)
  try {
    await navigator.clipboard.writeText(csv)
    flash(`已复制 ${visibleRows.value.length} 行`)
  } catch {
    flash('复制失败，请检查浏览器剪贴板权限', true)
  }
}

// Server-normalized evidence refs, or the page dataset's declared evidence field.
function rowEvidence(row: PresentRow): PresentEvidence[] | undefined {
  const declared = dataset.value?.evidence
  if (row.__evidence || !declared) return row.__evidence
  const ref = cellValue(row, { field: declared.field })
  return ref === null || ref === undefined || ref === '' ? undefined : [{ kind: declared.kind, ref: ref as number | string }]
}

// Evidence refs → the existing protected media endpoints. Kinds without a
// management endpoint (employee_file) are skipped.
function evidenceItemsFor(evidence: readonly PresentEvidence[] | undefined): BusinessEvidenceItem[] {
  return (evidence || []).flatMap((item, index): BusinessEvidenceItem[] => {
    const id = Number(item?.ref)
    if (!Number.isInteger(id) || id <= 0) return []
    if (item.kind === 'wechat_image') {
      return [{
        key: `wechat-${id}`,
        title: `微信原图（消息 ${id}）`,
        alt: '微信群原图',
        previewSource: getMessageImageUrl(id),
        originalSource: getMessageImageUrl(id, undefined, { original: true }),
      }]
    }
    if (item.kind === 'mail_attachment') {
      const source = getMailAttachmentUrl(id)
      return [{ key: `mail-${id}-${index}`, title: `邮件附件 ${id}`, alt: '邮件附件', previewSource: `${source}${source.includes('?') ? '&' : '?'}preview=true`, originalSource: source }]
    }
    return []
  })
}

function openEvidence(row: PresentRow) {
  evidenceItems.value = evidenceItemsFor(rowEvidence(row))
}

function openCatalogHint() {
  const hint = props.meta?.catalog_hint
  if (hint) void router.push({ name: hint.route.name, params: hint.route.params || {}, query: hint.route.query || {} })
}

// New rows, filters, sort or transform start again at the first page.
watch([() => props.rows, () => props.pageSize, keyword, sort, applied], () => { page.value = 1 })
watch(columnFilters, () => { page.value = 1 }, { deep: true })
watch(() => props.spec, () => {
  if (!pageMode.value) clearFilters()
})
watch(() => [props.datasetId, props.transform], applyTransform, { immediate: true })
</script>

<template>
  <section
    class="data-view"
    :class="{ 'data-view--expanded': expanded, 'data-view--live': Boolean(meta), 'data-view--page': pageMode, 'data-view--dense': dense, 'data-view--compact': compact, 'data-view--fixed': fixedLayout }"
    :aria-label="title"
  >
    <header v-if="title || !compact" class="data-view__header">
      <strong v-if="!pageMode" class="data-view__title">{{ title }}</strong>
      <div v-if="!rowsDropped && !compact" class="data-view__tools">
        <slot name="tools" />
        <button v-if="meta?.catalog_hint" type="button" @click="openCatalogHint">在正式页打开</button>
        <button type="button" :disabled="!filtering" @click="clearFilters">清除筛选</button>
        <button type="button" @click="copyCsv">复制 CSV</button>
        <template v-if="!pageMode">
          <button v-if="!expanded" type="button" @click="enlarged = true">放大</button>
          <button v-else type="button" @click="emit('close')">关闭</button>
        </template>
      </div>
    </header>
    <p v-if="rowsDropped" class="data-view__state">数据已过期，请重新提问。</p>
    <template v-else>
      <p v-if="applied" class="data-view__director" role="status">
        <span>总监筛选：{{ transformText || '指定列' }}</span>
        <button type="button" @click="clearTransform">清除总监筛选</button>
      </p>
      <div v-if="!compact" class="data-view__filters">
        <input v-model="keyword" type="search" placeholder="筛选关键字" aria-label="筛选表格" />
        <button type="button" :aria-pressed="showColumnFilters" @click="showColumnFilters = !showColumnFilters">按列筛选</button>
      </div>
      <div ref="tableScroll" class="data-view__scroll">
        <table>
          <colgroup v-if="fixedLayout">
            <col v-for="column in columns" :key="column.field" :style="column.width ? { width: column.width } : undefined" />
            <col v-if="hasEvidence" style="width: 64px" />
            <col v-if="slots.actions" />
          </colgroup>
          <thead>
            <tr>
              <th
                v-for="column in columns"
                :key="column.field"
                scope="col"
                :aria-sort="ariaSort(column)"
                :class="`is-${align(column)}`"
              >
                <button type="button" class="data-view__sort" @click="sortBy(column)">
                  {{ column.label ?? column.field }}
                  <span aria-hidden="true">{{ sort?.field === column.field ? (sort.direction === 'asc' ? '↑' : '↓') : '' }}</span>
                </button>
              </th>
              <th v-if="hasEvidence" scope="col" class="is-center">原图</th>
              <th v-if="slots.actions" scope="col">{{ actionsLabel }}</th>
            </tr>
            <tr v-if="showColumnFilters" class="data-view__column-filters">
              <th v-for="column in columns" :key="`filter-${column.field}`">
                <input
                  v-model="columnFilters[column.field]"
                  type="text"
                  :placeholder="numeric[column.field] ? '>=100' : '包含'"
                  :aria-label="`筛选列 ${column.label || column.field}`"
                />
              </th>
              <th v-if="hasEvidence" />
              <th v-if="slots.actions" />
            </tr>
          </thead>
          <tbody>
            <template v-for="(row, index) in renderedRows" :key="keyOf(row, index)">
            <tr
              :class="[{ 'is-clickable': clickable(row), 'is-selected': selected(row, index) }, rowClass?.(row)]"
              :aria-current="selected(row, index) || undefined"
              :tabindex="clickable(row) ? 0 : undefined"
              :aria-expanded="rowExpanded ? rowExpanded(row) : undefined"
              @click="activate(row)"
              @keydown.enter="activate(row)"
            >
              <td v-for="column in columns" :key="column.field" :class="`is-${align(column)}`">
                <div v-if="wrapColumns.has(column.field)" class="data-view__text">
                  <slot :name="cellSlot(column)" :row="row" :value="cellValue(row, column)" :column="column">{{ display(row, column) }}</slot>
                </div>
                <slot v-else :name="cellSlot(column)" :row="row" :value="cellValue(row, column)" :column="column">{{ display(row, column) }}</slot>
              </td>
              <td v-if="hasEvidence" class="is-center">
                <button v-if="evidenceItemsFor(rowEvidence(row)).length" type="button" class="data-view__evidence" @click.stop="openEvidence(row)">原图</button>
              </td>
              <td v-if="slots.actions" @click.stop @keydown.stop><slot name="actions" :row="row" /></td>
            </tr>
            <tr v-if="slots['row-detail'] && rowExpanded?.(row)" class="data-view__detail-row">
              <td :colspan="columnSpan"><slot name="row-detail" :row="row" /></td>
            </tr>
            </template>
          </tbody>
        </table>
        <p v-if="!visibleRows.length" class="data-view__state">{{ rows.length ? '没有符合筛选的行' : emptyText || '没有数据' }}</p>
      </div>
      <nav v-if="pages > 1" class="data-view__pager" aria-label="表格分页">
        <button type="button" :disabled="page <= 1" @click="changePage(-1)">上一页</button>
        <span>第 {{ page }} / {{ pages }} 页</span>
        <button type="button" :disabled="page >= pages" @click="changePage(1)">下一页</button>
        <span>共 {{ visibleRows.length }} 行</span>
      </nav>
      <p v-if="spec?.note" class="data-view__note">{{ spec.note }}</p>
    </template>
    <footer v-if="hasFootnote" class="data-view__footnote">
      <span v-if="meta?.source_label">来源 {{ meta.source_label }}</span>
      <span v-if="!rowsDropped && !compact">筛选后 {{ visibleRows.length }} / 全部 {{ rows.length }} 行</span>
      <span v-if="meta?.truncated" class="data-view__truncated">已截断：只显示前 {{ meta.shown_rows }} 行</span>
      <span v-if="snapshotText" class="data-view__snapshot">{{ snapshotText }}</span>
      <span v-else-if="generatedAt">生成于 {{ generatedAt }}</span>
    </footer>
    <Teleport v-if="enlarged && spec && meta" to="body">
      <div class="data-view-overlay" @mousedown.self="enlarged = false">
        <div class="data-view-overlay__panel" role="dialog" aria-modal="true" :aria-label="`${title}（放大）`">
          <DataView :spec="spec" :rows="rows" :meta="meta" :snapshot="snapshot" expanded @close="enlarged = false" />
        </div>
      </div>
    </Teleport>
    <EvidenceViewer
      :visible="evidenceItems.length > 0 && !privacyLocked"
      :items="evidenceItems"
      :loader="managementProtectedMediaLoader"
      title="原图"
      @close="evidenceItems = []"
    />
  </section>
</template>

<style scoped>
/* 数据表：不套框，一行一件事，行间一根细线；表头 12 号灰字，数字靠右等宽；悬停浅灰、点行可开详情。 */
.data-view {
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
  font-size: var(--ds-fs-caption);
}

.data-view--expanded { height: 100%; }

.data-view__header,
.data-view__filters,
.data-view__footnote {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px 12px;
}

.data-view__title { flex: 1; min-width: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.data-view__tools { display: flex; gap: 6px; }

.data-view button {
  height: 26px;
  padding: 0 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius-tag);
  background: var(--ds-card);
  color: var(--ds-secondary);
  font: inherit;
  font-size: var(--ds-fs-tag);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}

.data-view button:hover:not(:disabled) { background: var(--ds-card-soft); color: var(--ds-text); }
.data-view button:disabled { opacity: 0.45; cursor: default; }
.data-view button[aria-pressed='true'] { border-color: transparent; background: var(--ds-accent); color: var(--ds-accent-contrast); }

.data-view input {
  min-width: 0;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
}

.data-view input:focus { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
.data-view__filters input { flex: 1; max-width: 240px; }

/* 只有总监对话里的表限高框内滚动；页面里的表（含按月折叠里的）随内容撑开。 */
.data-view__scroll { overflow-x: auto; }
.data-view--live .data-view__scroll { max-height: 360px; overflow: auto; }
.data-view--live.data-view--expanded .data-view__scroll { flex: 1; max-height: none; }

.data-view table { width: 100%; border-collapse: collapse; }
/* 固定列宽：长文字在格子里折行，数字栏不折；标签也跟着折，不被格子切掉。 */
.data-view--fixed table { table-layout: fixed; }
.data-view--fixed td:not(.is-right) { white-space: normal; overflow-wrap: anywhere; }
.data-view--fixed td :deep(.ui-tag) { height: auto; min-height: 22px; padding-block: 3px; line-height: 1.3; white-space: normal; }

.data-view th,
.data-view td {
  height: 44px;
  padding: 0 10px;
  border-bottom: 1px solid var(--ds-line);
  text-align: left;
  white-space: nowrap;
}

/* 靠左的文字栏（货品清单、备注这类）最宽 36 字，超过就在格子里换行，不把整张表撑宽。 */
.data-view__text { max-width: 36em; white-space: normal; word-break: keep-all; overflow-wrap: break-word; }

.data-view thead th {
  position: sticky;
  top: 0;
  z-index: 1;
  height: 32px;
  background: var(--ds-card);
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
  font-weight: var(--ds-weight-regular);
}

.data-view__column-filters th { top: 32px; padding: 4px; }
.data-view__column-filters input { width: 100%; min-width: 56px; height: 26px; }

.data-view .data-view__sort { height: auto; padding: 0; border: 0; background: none; color: inherit; font-size: inherit; }
.data-view .data-view__sort:hover { background: none; color: var(--ds-text); }
.data-view .is-right { text-align: right; font-variant-numeric: tabular-nums; }
.data-view .is-center { text-align: center; }
.data-view .data-view__evidence { height: 22px; }

.data-view__state,
.data-view__note { margin: 0; padding: 12px 4px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }

.data-view__pager { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.data-view__footnote { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.data-view__truncated,
.data-view__snapshot { color: var(--ds-warn); }

.data-view__director {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px 10px;
  margin: 0;
  padding: 7px 12px;
  border-radius: var(--ds-radius);
  background: var(--ds-warn-bg);
  color: var(--ds-warn);
  font-weight: var(--ds-weight-medium);
}

.data-view tbody tr { transition: background var(--ds-motion-fast) var(--ds-ease-out); }
.data-view tbody tr.is-clickable { cursor: pointer; }
.data-view tbody tr.is-clickable:hover,
.data-view tbody tr.is-clickable:focus-visible { background: var(--ds-hover); outline: none; }

/* 选中的那一行：极浅灰底，左边一道 532 绿细线（页面给 selected-key） */
.data-view tbody tr.is-selected { background: var(--ds-selected); box-shadow: inset 2px 0 0 var(--ds-beam); }

.data-view__detail-row > td { padding: 10px 14px 14px; background: var(--ds-card-soft); white-space: normal; }

.data-view--dense th,
.data-view--dense td { height: 36px; padding: 0 8px; }

.data-view-overlay {
  position: fixed;
  inset: 0;
  z-index: 1300;
  display: grid;
  place-items: center;
  padding: 24px;
  background: oklch(0.2 0.01 255 / 0.28);
}

.data-view-overlay__panel {
  width: min(1200px, 100%);
  height: min(86vh, 100%);
  padding: 16px;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow-float);
}
</style>
