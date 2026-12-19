<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref } from 'vue'
import DataView from '@/components/DataView.vue'
import MonthFoldList from '@/components/MonthFoldList.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import UiFilterBar, { type AppliedFilter } from '@/components/ui/UiFilterBar.vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { groupByMonth } from '@/composables/useMonthFold'
import { useTableTransformFilter } from '@/composables/useDatasetColumns'
import type { PresentSpec } from '@/dataView'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { supplierLink, useProcurementTotals } from '@/erpnext/procurement'
import { useDocumentFiles } from '@/erpnext/documents'
import { useProcurementRoute } from '@/erpnext/procurementRoute'
import { writeReady } from '@/erpnext/write/gate'
import {
  VAT_MATCH_STATES,
  isVatOpenTodo,
  normalizeVatStateParam,
  useVatLedger,
  type VatClassifiedRow,
} from '@/erpnext/write/nativeDocOps'
import VatDocumentForm from '@/erpnext/write/VatDocumentForm.vue'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'
import ProcurementDetail from './ProcurementDetail.vue'

const props = defineProps<{ year: number; years: number[]; supplier: string }>()
const emit = defineEmits<{ refresh: [saved?: boolean] }>()
const { value, set, draft, search, applySearch } = useProcurementRoute()
const invoices = useVatLedger('进项', () => props.year)
// 页头年度收票总张数与价税合计在 ERPNext 服务端求和，保持与税局总额对齐。
const [yearTotals] = useProcurementTotals(props.year, '', 'vat')
const files = useDocumentFiles('VAT Invoice', undefined, 'procurement')
const tableTransform = useTableTransformFilter(['procurement.invoices.tax_ledger'], { sort: true })
const adding = ref(false)
const rows = computed<VatClassifiedRow[]>(() => invoices.value?.rows || [])
const vatReady = computed(() => Boolean(invoices.value?.ready))
const companies = computed(() => [...new Set(rows.value.map((row) => row.payer_entity).filter((item): item is string => Boolean(item)))].sort((a, b) => a.localeCompare(b, 'zh-CN')))
const tags = computed(() => [...new Set(rows.value.map((row) => row.invoice_type).filter((item): item is string => Boolean(item)))].sort((a, b) => a.localeCompare(b, 'zh-CN')))
const rowLabelKey = (row: VatClassifiedRow) => String(row.bizhub_business_classification || '').trim() || '未标'
const labels = computed(() =>
  [...new Map(rows.value.map((row) => [rowLabelKey(row), row.businessLabel || '未标'])).entries()]
    .sort((a, b) => a[1].localeCompare(b[1], 'zh-CN')))
const statuses = computed(() => [...new Set(rows.value.map((row) => row.invoice_status || '未标'))].sort((a, b) => a.localeCompare(b, 'zh-CN')))
const supplierKey = (row: VatClassifiedRow) => row.party || (row.party_name ? `票面:${row.party_name}` : '')
const suppliers = computed(() => [...new Map(rows.value.filter((row) => supplierKey(row))
  .map((row) => [supplierKey(row), row.party_name || row.party || ''])).entries()].sort((a, b) => a[1].localeCompare(b[1], 'zh-CN')))
const originals = computed(() => new Set((files.data || []).map((row) => row.attached_to_name)))
const filesComplete = computed(() => Boolean(files.data && !files.hasNextPage && !files.error))
const entity = computed(() => value('entity'))
const tag = computed(() => value('classification'))
const activeLabel = computed(() => value('label').trim())
const status = computed(() => value('status'))
const rawState = computed(() => value('state'))
const activeState = computed(() => normalizeVatStateParam(rawState.value))
const day = computed(() => value('day'))
const selected = computed(() => rows.value.find((row) => row.name === value('sel')))
const filterActive = computed(() => Boolean(entity.value || tag.value || activeLabel.value || status.value || activeState.value || rawState.value === 'red' || props.supplier || day.value || search.value))
const stateTabs = computed(() => VAT_MATCH_STATES.map((item) => ({
  key: item.key,
  label: item.label,
  count: vatReady.value
    ? rows.value.filter((row) => !item.value || row.matchState === item.value).length
    : null,
})))
const openTodoCount = computed(() => rows.value.filter((row) => isVatOpenTodo(row.matchState)).length)

const visible = computed(() => tableTransform.apply(rows.value.filter((row) => {
  if (entity.value && entity.value !== row.payer_entity) return false
  if (tag.value && (tag.value === 'red' ? !row.is_return : tag.value !== row.invoice_type)) return false
  if (activeLabel.value && activeLabel.value !== rowLabelKey(row)) return false
  if (status.value && status.value !== (row.invoice_status || '未标')) return false
  if (rawState.value === 'red' && !row.is_return) return false
  if (activeState.value && activeState.value !== row.matchState) return false
  if (props.supplier && props.supplier !== supplierKey(row)) return false
  if (day.value && day.value !== row.posting_date) return false
  const q = search.value.toLowerCase()
  return !q || [row.invoice_no, row.party_name, row.party_tax_id, row.businessLabel, ...(row.face_lines || []).map((line) => line.printed_item_name)]
    .some((part) => part?.toLowerCase().includes(q))
}).map((row) => ({
  ...row,
  invoice_date: row.posting_date,
  counterparty_legal_name: row.party_name,
  own_company_label: row.payer_entity,
  business_tag_label: row.invoice_type,
  business_label: row.businessLabel,
  total_amount: row.grand_total,
  match_label: row.matchLabel,
  original_label: originals.value.has(row.name) ? '有原件' : filesComplete.value ? '无原件' : '',
}))))
const months = computed(() => groupByMonth(visible.value, (row) => row.posting_date))
const sum = (entries: { grand_total: number }[]) => entries.reduce((total, row) => total + Number(row.grand_total), 0)
const table: PresentSpec = {
  spec_version: 1, kind: 'table', title: '',
  columns: [
    { field: 'invoice_date', label: '开票日期', format: 'date', width: '84px' },
    { field: 'counterparty_legal_name', label: '供应商' },
    { field: 'own_company_label', label: '我方主体' },
    { field: 'business_tag_label', label: '票种', width: '120px' },
    { field: 'business_label', label: '业务标签', width: '88px' },
    { field: 'invoice_status', label: '票的状态', width: '72px' },
    { field: 'total_amount', label: '价税合计', format: 'decimal2', align: 'right', width: '112px' },
    { field: 'match_label', label: '挂接状态', width: '84px' },
    { field: 'original_label', label: '原件', width: '80px' },
  ],
}
function change(key: string, event: Event) {
  set({ [key]: (event.target as HTMLInputElement).value || undefined, sel: undefined })
}
function open(name: unknown) {
  if (typeof name !== 'string') return
  adding.value = false
  set({ sel: name })
}
function close() {
  adding.value = false
  set({ sel: undefined })
}
// 收进“筛选 (N)”的几项，选了就在筛选栏下面列成可删小标签。
const appliedFilters = computed<AppliedFilter[]>(() => [
  ...(entity.value ? [{ key: 'entity', label: `公司：${entity.value}` }] : []),
  ...(tag.value ? [{ key: 'classification', label: `票种：${tag.value === 'red' ? '红字票' : tag.value}` }] : []),
  ...(activeLabel.value ? [{ key: 'label', label: `业务标签：${labels.value.find(([code]) => code === activeLabel.value)?.[1] || activeLabel.value}` }] : []),
  ...(status.value ? [{ key: 'status', label: `票面状态：${status.value}` }] : []),
])
// 年份只列有数据的，放筛选行最右（12-09 从页头挪来）。
function selectYear(key: string) {
  if (/^\d{4}$/.test(key)) set({ year: key, day: undefined, sel: undefined })
}
function clear() {
  set({ q: undefined, entity: undefined, classification: undefined, label: undefined, status: undefined, state: undefined, supplier: undefined, day: undefined, t: undefined })
}
function reloadAll() {
  void invoices.value?.reload()
  void files.reload()
  emit('refresh')
}
function saved() {
  close()
  void invoices.value?.reload()
  void files.reload()
  emit('refresh', true)
}
</script>

<template>
  <section class="purchase-ledger">
    <Teleport defer to="#procurement-actions">
      <UiButton v-if="writeReady" variant="primary" @click="adding = true">登记进项发票</UiButton>
    </Teleport>
    <UiStatRow label="进项发票汇总" class="purchase-strip">
      <div class="ui-stat"><span>{{ year }} 年收票</span>
        <ReadBlock :reads="[yearTotals!]" label="年度进项发票合计"><template v-if="yearTotals?.data"><b>{{ money(yearTotals.data[0]?.total) }}</b><small>{{ yearTotals.data[0]?.n || 0 }} 张</small></template></ReadBlock></div>
      <div class="ui-stat" :class="{ 'is-notice': vatReady && openTodoCount > 0 }"><span>没挂完</span>
        <ReadBlock :reads="invoices || {}" label="没挂完的进项发票"><b v-if="vatReady">{{ openTodoCount }}<small>张</small></b></ReadBlock></div>
    </UiStatRow>
    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边挂接状态和搜索；中间供应商；主体、票种、业务标签、票面状态
         收进“筛选 (N)”并在下面列成可删小标签；最右年份、某天和刷新小图标。 -->
    <UiFilterBar label="进项发票筛选" :applied="appliedFilters" :more-count="appliedFilters.length"
      :clearable="Boolean(filterActive || tableTransform.active.value)" refresh @remove="set({ [$event]: undefined, sel: undefined })" @clear="clear" @refresh="reloadAll">
      <template #lead>
        <UiTabs :tabs="stateTabs" :model-value="activeState || 'all'" aria-label="挂接状态"
          @update:model-value="set({ state: $event === 'all' ? undefined : $event, sel: undefined })" />
        <UiSearchToggle v-model="draft" label="搜索发票" placeholder="搜索票号、供应商、税号或票面商品" :applied="search"
          @submit="applySearch" @clear="draft = ''; set({ q: undefined, sel: undefined })" />
      </template>
      <select :value="supplier" aria-label="供应商" @change="change('supplier', $event)">
        <option value="">全部供应商</option>
        <option v-if="supplier && !suppliers.some(([id]) => id === supplier)" :value="supplier">当前供应商</option>
        <option v-for="[id, itemLabel] in suppliers" :key="id" :value="id">{{ itemLabel }}</option>
      </select>
      <template #more>
        <label>公司
          <select :value="entity" @change="change('entity', $event)">
            <option value="">全部主体</option>
            <option v-for="item in companies" :key="item">{{ item }}</option>
          </select>
        </label>
        <label>票种
          <select :value="tag" @change="change('classification', $event)">
            <option value="">全部票种</option>
            <option value="red">红字票</option>
            <option v-for="item in tags" :key="item" :value="item">{{ item }}</option>
          </select>
        </label>
        <label>业务标签
          <select :value="activeLabel" @change="change('label', $event)">
            <option value="">全部业务标签</option>
            <option v-for="[code, text] in labels" :key="code" :value="code">{{ text }}</option>
          </select>
        </label>
        <label>票面状态
          <select :value="status" @change="change('status', $event)">
            <option value="">全部票面状态</option>
            <option v-for="item in statuses" :key="item">{{ item }}</option>
          </select>
        </label>
      </template>
      <template #end>
        <select :value="year" aria-label="年份" @change="selectYear(($event.target as HTMLSelectElement).value)">
          <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
        </select>
        <UiDateField :model-value="day" aria-label="查看某天" :min="`${year}-01-01`" :max="`${year}-12-31`" @change="change('day', $event)" compact />
      </template>
    </UiFilterBar>
    <p v-if="tableTransform.active.value" class="purchase-meta">{{ tableTransform.description.value }}</p>
    <ReadBlock :reads="files" label="发票原件">
      <div v-if="files.data && files.hasNextPage" class="purchase-filters">
        <span class="purchase-meta">原件标记只涵盖已读文件。</span>
        <UiButton :disabled="files.loading" @click="files.next()">继续读原件</UiButton>
      </div>
    </ReadBlock>
    <section class="purchase-card" aria-label="进项发票按月">
      <ReadBlock :reads="invoices || {}" label="正式进项发票">
        <template v-if="vatReady">
          <p class="purchase-meta">{{ filterActive ? '当前筛选 ' : '' }}{{ visible.length }} 张 · 价税合计 {{ money(sum(visible)) }}
            · 没挂完 {{ visible.filter((row) => isVatOpenTodo(row.matchState)).length }} 张
            · 有原件 {{ visible.filter((row) => originals.has(row.name)).length }} 张
            <template v-if="invoices?.hasNextPage"> · 只读了一部分</template>
          </p>
          <MonthFoldList :groups="months" :reference-year="year" :expand-all="filterActive || Boolean(tableTransform.active.value)" aria-label="进项发票按月"
            empty-text="当前筛选没有进项发票">
            <template #summary="{ group }">· {{ group.rows.length }} 张 · {{ money(sum(group.rows)) }}</template>
            <template #month="{ group }">
              <DataView :spec="table" :rows="group.rows" :row-key="(row) => String(row.name)" :row-clickable="() => true"
                :selected-key="value('sel') || null" compact @row-activate="open($event.name)">
                <template #cell-invoice_date="{ row }"><time :datetime="row.invoice_date">{{ String(row.invoice_date).slice(5) }}</time></template>
                <template #cell-counterparty_legal_name="{ row }">
                  <RouterLink v-if="row.party" :to="supplierLink(String(row.party))" @click.stop @keydown.stop>{{ row.party_name || row.party }}</RouterLink>
                  <span v-else>{{ row.party_name || '未填' }}</span>
                </template>
                <template #cell-business_tag_label="{ row }"><span class="purchase-muted">{{ row.business_tag_label || '—' }}</span></template>
                <template #cell-business_label="{ row }"><span class="purchase-muted">{{ row.business_label || '—' }}</span></template>
                <template #cell-invoice_status="{ row }"><UiTag :meaning="row.invoice_status === '已作废' || (row.is_return && row.matchState !== 'offset' && row.matchState !== 'matched') ? 'error' : 'info'" quiet>
                  {{ row.invoice_status || '未标' }}{{ row.is_return ? ' · 红字票' : '' }}</UiTag></template>
                <template #cell-total_amount="{ row }"><span :class="{ 'purchase-error': Number(row.total_amount) < 0 && row.matchState !== 'offset' }">{{ money(Number(row.total_amount)) }}</span></template>
                <template #cell-match_label="{ row }"><UiTag :meaning="row.matchMeaning" quiet>{{ row.match_label }}</UiTag></template>
                <template #cell-original_label="{ row }">
                  <UiButton variant="link" @click.stop="open(row.name)" @keydown.stop>{{ row.original_label || '查原件' }}</UiButton>
                </template>
              </DataView>
            </template>
          </MonthFoldList>
          <UiButton v-if="invoices?.hasNextPage" :disabled="invoices.loading" @click="invoices.next()">读取更多</UiButton>
          <p v-if="value('sel') && !selected" class="purchase-meta" role="status">在已读取的发票中没有找到这张。</p>
        </template>
      </ReadBlock>
    </section>
    <UiDetailPanel :open="adding || Boolean(selected)" :title="adding ? '登记进项发票' : selected?.party_name || '进项发票详情'"
      :subtitle="adding ? undefined : selected?.posting_date" @close="close">
      <VatDocumentForm direction="进项" v-if="adding" :supplier="supplier.startsWith('票面:') ? undefined : supplier" @close="close" @saved="saved" />
      <ProcurementDetail v-else-if="selected" :key="selected.name" doctype="VAT Invoice" :name="selected.name" :vat-summary="selected" @saved="saved" />
    </UiDetailPanel>
  </section>
</template>

<style src="./procurementLedger.css"></style>
<style scoped>
.purchase-filters select,
.purchase-filters input {
  max-width: 100%;
}
</style>
