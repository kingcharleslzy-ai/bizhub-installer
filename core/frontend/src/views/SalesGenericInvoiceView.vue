<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import DataView from '../components/DataView.vue'
import MonthFoldList from '../components/MonthFoldList.vue'
import UiButton from '../components/ui/UiButton.vue'
import UiDetailPanel from '../components/ui/UiDetailPanel.vue'
import UiFilterBar, { type AppliedFilter } from '@/components/ui/UiFilterBar.vue'
import UiSearchToggle from '@/components/ui/UiSearchToggle.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiStatRow from '../components/ui/UiStatRow.vue'
import UiTabs from '../components/ui/UiTabs.vue'
import UiTag from '../components/ui/UiTag.vue'
import { groupByMonth } from '../composables/useMonthFold'
import type { PresentSpec } from '../dataView'
import ReadBlock from '../erpnext/ReadBlock.vue'
import SalesDocumentDetail from '../erpnext/SalesDocumentDetail.vue'
import VatDocumentForm from '../erpnext/write/VatDocumentForm.vue'
import {
  VAT_MATCH_STATES,
  isVatOpenTodo,
  normalizeVatStateParam,
  useVatLedger,
  type VatClassifiedRow,
} from '../erpnext/write/nativeDocOps'
import { fileHref, ledgerYears, siteToday as today, useDocumentFiles, useEarliestYear, useScopedRead } from '@/erpnext/documents'
import { includesSearch, salesDocLabel, yearRange, type SalesDocType } from '../erpnext/sales'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'
import { erpnextBoot } from '../erpnext/session'
import '../erpnext/sales-ledger.css'

const route = useRoute()
const router = useRouter()
const siteYear = computed(() => Number(today().slice(0, 4)))
// 年份只列有数据的：从最早一张销项发票那年起。
const earliestYear = useEarliestYear('VAT Invoice', 'posting_date', { direction: '销项' })
// 年份只列有数据的（从最早一张销项发票那年起），放筛选行最右（12-09 从页头挪来，原“今年／去年／更早”滑块换成下拉，省出一行的地方）。
const years = computed(() => ledgerYears(siteYear.value, earliestYear.value, year.value))
const year = computed(() => /^\d{4}$/.test(String(route.query.year || '')) ? Number(route.query.year) : siteYear.value)
const vat = useVatLedger('销项', () => year.value)
const files = useScopedRead(() => '', () => useDocumentFiles('VAT Invoice', undefined, 'sales'))
const withOriginal = computed(() => new Set(files.value?.data?.filter(fileHref).flatMap((file) => file.attached_to_name ? [file.attached_to_name] : [])))
const query = ref(String(route.query.q || ''))
watch(() => route.query.q, (value) => { query.value = String(value || '') })

const allRows = computed<VatClassifiedRow[]>(() => vat.value?.rows || [])
const vatReady = computed(() => Boolean(vat.value?.ready))
const activeState = computed(() => normalizeVatStateParam(String(route.query.state || '')))
const activeLabel = computed(() => String(route.query.label || '').trim())
const rowLabelKey = (row: VatClassifiedRow) => String(row.bizhub_business_classification || '').trim() || '未标'
const filterActive = computed(() => Boolean(
  route.query.q || route.query.entity || route.query.tag || activeLabel.value
  || route.query.party || activeState.value || route.query.status || route.query.day,
))

const options = (field: 'payer_entity' | 'invoice_type' | 'invoice_status' | 'party_name') =>
  [...new Set(allRows.value.flatMap((row) => row[field] ? [String(row[field])] : []))].sort((a, b) => a.localeCompare(b, 'zh-CN'))
const businessLabels = computed(() =>
  [...new Map(allRows.value.map((row) => [rowLabelKey(row), row.businessLabel || '未标'])).entries()]
    .sort((a, b) => a[1].localeCompare(b[1], 'zh-CN')))

const stateTabs = computed(() => VAT_MATCH_STATES.map((item) => ({
  key: item.key,
  label: item.label,
  count: vatReady.value
    ? allRows.value.filter((row) => !item.value || row.matchState === item.value).length
    : null,
})))
const openTodoCount = computed(() => allRows.value.filter((row) => isVatOpenTodo(row.matchState)).length)

const rows = computed(() => allRows.value
  .filter((row) => (!route.query.entity || row.payer_entity === route.query.entity)
    && (!route.query.tag || (route.query.tag === 'red' ? Boolean(row.is_return) : row.invoice_type === route.query.tag))
    && (!activeLabel.value || rowLabelKey(row) === activeLabel.value)
    && (!route.query.status || row.invoice_status === route.query.status)
    && (!route.query.party || row.party_name === route.query.party)
    && (!activeState.value || row.matchState === activeState.value)
    && (!route.query.day || row.posting_date === route.query.day)
    && includesSearch([row.invoice_no, row.party_name, row.party_tax_id, row.invoice_type, row.businessLabel,
      ...(row.face_lines || []).map((line) => line.printed_item_name || undefined)], String(route.query.q || '')))
  .map((row) => ({
    ...row,
    match: row.matchLabel,
    business_label: row.businessLabel,
    event: row.is_return ? '红字票' : '开出发票',
  })))
const monthly = computed(() => groupByMonth(rows.value, (row) => row.posting_date))
const total = (group: { grand_total: number }[]) => group.reduce((sum, row) => sum + Number(row.grand_total), 0)
const spec: PresentSpec = { spec_version: 1, kind: 'table', title: '', columns: [
  { field: 'posting_date', label: '开票日期', format: 'date', width: '92px' },
  { field: 'event', label: '发票', width: '76px' },
  { field: 'payer_entity', label: '我方主体' },
  { field: 'party_name', label: '客户' },
  { field: 'invoice_type', label: '票种', width: '128px' },
  { field: 'business_label', label: '业务标签' },
  { field: 'grand_total', label: '价税合计', format: 'decimal2', width: '112px' },
  { field: 'match', label: '挂接状态', width: '84px' },
  { field: 'original', label: '原件', width: '80px' },
] }
const active = ref<{ doctype: SalesDocType; name: string }>()
const trail = ref<{ doctype: SalesDocType; name: string }[]>([])
const registering = ref(false)
function open(doctype: SalesDocType, name: string) {
  if (active.value) trail.value.push(active.value)
  active.value = { doctype, name }
}
function close() { active.value = undefined; trail.value = []; registering.value = false }
watch(() => route.query, close)
// 收进“筛选 (N)”的几项，选了就在筛选栏下面列成可删小标签。
const appliedFilters = computed<AppliedFilter[]>(() => [
  ...(route.query.status ? [{ key: 'status', label: `票状态：${String(route.query.status)}` }] : []),
  ...(route.query.entity ? [{ key: 'entity', label: `公司：${String(route.query.entity)}` }] : []),
  ...(route.query.tag ? [{ key: 'tag', label: `发票标签：${route.query.tag === 'red' ? '红字票' : String(route.query.tag)}` }] : []),
  ...(activeLabel.value ? [{ key: 'label', label: `业务标签：${businessLabels.value.find(([code]) => code === activeLabel.value)?.[1] || activeLabel.value}` }] : []),
])
function refresh() {
  void vat.value?.reload()
  void files.value?.reload()
}
function filter(key: string, value: string) {
  void router.replace({ query: { ...route.query, ...(key === 'year' ? { day: undefined } : {}), [key]: value || undefined } })
}
function clearFilters() {
  query.value = ''
  void router.replace({
    query: {
      ...route.query,
      q: undefined,
      entity: undefined,
      tag: undefined,
      label: undefined,
      party: undefined,
      state: undefined,
      status: undefined,
      day: undefined,
    },
  })
}
</script>

<template>
  <div class="desktop-sales-page">
    <UiPageHeader title="销项发票">
      <template #actions>
        <UiButton v-if="erpnextBoot?.bizhub_page_write" variant="primary" @click="registering = true">登记发票</UiButton>
      </template>
    </UiPageHeader>
    <UiStatRow v-if="vatReady" label="发票汇总" class="desktop-sales-strip">
      <div class="ui-stat"><span>{{ year }} 年开票</span><b>{{ money(total(allRows)) }}</b><small>{{ allRows.length }} 张</small></div>
      <div class="ui-stat" :class="{ 'is-notice': openTodoCount > 0 }"><span>没挂完</span><b>{{ openTodoCount }}<small>张</small></b></div>
      <div v-if="files?.data && !files.hasNextPage" class="ui-stat"><span>缺原件</span><b>{{ allRows.filter(row => !withOriginal.has(row.name)).length }}<small>张</small></b><small>有原件 {{ allRows.filter(row => withOriginal.has(row.name)).length }} 张</small></div>
    </UiStatRow>
    <!-- 筛选栏只占一行（所有者 12-09 批，共用 UiFilterBar）：左边挂接状态和搜索；中间客户；票状态、公司、发票标签、业务标签
         收进“筛选 (N)”并在下面列成可删小标签；最右年份、某天和刷新小图标。 -->
    <UiFilterBar label="发票筛选" :applied="appliedFilters" :more-count="appliedFilters.length" :clearable="filterActive" refresh
      :refreshing="Boolean(vat?.loading)" @remove="filter($event, '')" @clear="clearFilters" @refresh="refresh">
      <template #lead>
        <UiTabs :tabs="stateTabs" :model-value="activeState || 'all'" aria-label="挂接状态"
          @update:model-value="filter('state', $event === 'all' ? '' : $event)" />
        <UiSearchToggle v-model="query" label="搜索发票" placeholder="搜索税票号、客户、税号或票面商品" :applied="String(route.query.q || '')"
          @submit="filter('q', query.trim())" @clear="query = ''; filter('q', '')" />
      </template>
      <select :value="String(route.query.party || '')" aria-label="客户" @change="filter('party', ($event.target as HTMLSelectElement).value)">
        <option value="">全部客户</option><option v-for="item in options('party_name')" :key="item">{{ item }}</option>
      </select>
      <template #more>
        <label>票的状态
          <select :value="String(route.query.status || '')" @change="filter('status', ($event.target as HTMLSelectElement).value)">
            <option value="">全部票状态</option><option v-for="item in options('invoice_status')" :key="item">{{ item }}</option>
          </select>
        </label>
        <label>公司
          <select :value="String(route.query.entity || '')" @change="filter('entity', ($event.target as HTMLSelectElement).value)">
            <option value="">全部公司</option><option v-for="item in options('payer_entity')" :key="item">{{ item }}</option>
          </select>
        </label>
        <label>发票标签
          <select :value="String(route.query.tag || '')" @change="filter('tag', ($event.target as HTMLSelectElement).value)">
            <option value="">全部标签</option><option value="red">红字票</option><option v-for="item in options('invoice_type')" :key="item">{{ item }}</option>
          </select>
        </label>
        <label>业务标签
          <select :value="activeLabel" @change="filter('label', ($event.target as HTMLSelectElement).value)">
            <option value="">全部业务标签</option><option v-for="[code, text] in businessLabels" :key="code" :value="code">{{ text }}</option>
          </select>
        </label>
      </template>
      <template #end>
        <select :value="year" aria-label="年份" @change="filter('year', ($event.target as HTMLSelectElement).value)">
          <option v-for="item in years" :key="item" :value="item">{{ item }} 年</option>
        </select>
        <UiDateField :model-value="String(route.query.day || '')" :min="yearRange(year)[0]" :max="yearRange(year)[1]" aria-label="查看某天"
          @change="filter('day', ($event.target as HTMLInputElement).value)" compact />
      </template>
    </UiFilterBar>
    <ReadBlock :reads="files || {}" label="发票原件状态">
      <UiButton v-if="files?.hasNextPage" variant="link" :disabled="files.loading" @click="files.next()">读取更多原件状态</UiButton>
    </ReadBlock>
    <ReadBlock :reads="vat || {}" label="销项发票">
      <section v-if="vatReady" class="desktop-sales-card">
        <MonthFoldList :groups="monthly" :reference-year="year" :reset-key="String(year)" :expand-all="filterActive" empty-text="当前筛选没有发票">
          <template #summary="{ group }">· {{ group.rows.length }} 张 · {{ money(total(group.rows)) }}</template>
          <template #month="{ group }">
            <DataView :spec="spec" :rows="group.rows" :row-key="row => String(row.name)" :row-clickable="() => true" compact @row-activate="open('VAT Invoice', String($event.name))">
              <template #cell-invoice_type="{ row }"><UiTag v-if="row.invoice_type || row.invoice_status" meaning="info">{{ [row.invoice_type, row.invoice_status].filter(Boolean).join(' · ') }}</UiTag></template>
              <template #cell-business_label="{ row }"><span class="desktop-sales-note">{{ row.business_label || '—' }}</span></template>
              <template #cell-match="{ row }"><UiTag :meaning="row.matchMeaning" quiet>{{ row.match }}</UiTag></template>
              <template #cell-grand_total="{ row }"><span :class="{ 'desktop-sales-error': row.is_return && row.matchState !== 'offset' }">{{ money(Number(row.grand_total)) }}</span></template>
              <template #cell-original="{ row }"><UiButton variant="link" @click.stop="open('VAT Invoice', row.name)" @keydown.stop>{{ withOriginal.has(row.name) ? '看原件' : files?.data && !files.hasNextPage ? '暂无原件' : '查原件' }}</UiButton></template>
            </DataView>
          </template>
        </MonthFoldList>
        <UiButton v-if="vat?.hasNextPage" :disabled="vat.loading" @click="vat.next()">读取更多发票</UiButton>
      </section>
    </ReadBlock>
    <UiDetailPanel :open="Boolean(active || registering)" :title="registering ? '登记销项发票' : active ? salesDocLabel[active.doctype] : '发票详情'" @close="close">
      <div v-if="registering" class="desktop-sales-detail"><VatDocumentForm direction="销项" @close="close" @saved="refresh" /></div>
      <template v-else-if="active">
        <UiButton v-if="trail.length" variant="link" @click="active = trail.pop()">返回上一张</UiButton>
        <SalesDocumentDetail :key="active.doctype + ':' + active.name" :doctype="active.doctype" :name="active.name"
          :vat-summary="active.doctype === 'VAT Invoice' ? vat?.byName.get(active.name) : undefined"
          @open="open" @saved="refresh" />
      </template>
    </UiDetailPanel>
  </div>
</template>
