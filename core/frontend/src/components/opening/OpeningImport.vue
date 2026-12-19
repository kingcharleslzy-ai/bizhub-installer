<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref, watch } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiCard from '@/components/ui/UiCard.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { siteToday, useViewList } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'
import { downloadOpeningTemplateCsv, type OpeningKind } from '@/api'
import BatchFiles from './BatchFiles.vue'
import { upload, useReview } from './review'

// 一页三表（第四期 4.2 a）：同一张卡按表分三份，每份只列自己那几类资料；写入仍走后端原有的官方入口，一个不加。
// ``counted``：视图目录 home.opening 登记的期初单计数来源（总管照同一份取），给这张表报“账上已有几张”。
const props = defineProps<{ title: string; kinds: OpeningKind[]; counted?: { id: string; label: string }[] }>()
const emit = defineEmits<{ submitting: [] }>()
const MASTERS: Partial<Record<OpeningKind, string>> = { customer: '客户', supplier: '供应商', uom: '计量单位', item: '货品', warehouse: '仓库', item_price: '价目' }
const BOOKS: Partial<Record<OpeningKind, string>> = { stock: '期初库存', sales_invoices: '期初应收', purchase_invoices: '期初应付', balance: '余额试算表' }
const pick = (all: Partial<Record<OpeningKind, string>>) =>
  Object.fromEntries(props.kinds.filter(key => key in all).map(key => [key, all[key]])) as Record<string, string>
const masters = pick(MASTERS)
const books = pick(BOOKS)
const counts = (props.counted || []).map(item => ({
  ...item,
  list: useViewList<{ count?: number }>('home.opening', item.id, () => ({}),
    { cacheKey: ['opening-count', erpnextBoot.value?.default_company || '', item.id] }),
}))
const countText = computed(() => counts
  .map(item => (item.list.data ? `${item.label} ${Number(item.list.data[0]?.count || 0)} 张` : ''))
  .filter(Boolean).join(' · '))
const titles: Record<string, string> = {
  customer_name: '客户名称', customer_type: '客户类型', customer_group: '客户组', territory: '区域',
  supplier_name: '供应商名称', supplier_type: '供应商类型', supplier_group: '供应商组', tax_id: '税号', default_currency: '默认币种',
  uom_name: '单位', must_be_whole_number: '必须整数', item_code: '货品编码', item_name: '货品名称', item_group: '货品组',
  stock_uom: '库存单位', is_stock_item: '库存货品', description: '规格', warehouse_name: '仓库名称', warehouse: '仓库',
  parent_warehouse: '上级仓库', warehouse_type: '仓库类型', is_group: '分组', company: '公司', price_list: '价目表',
  price_list_rate: '单价', currency: '币种', uom: '单位', valid_from: '生效日', party: '往来方', invoice_number: '原单号',
  outstanding_amount: '未结金额', posting_date: '入账日', due_date: '到期日', batch_no: '批号', qty: '数量',
  valuation_rate: '成本单价', amount: '金额', account: '科目', debit: '借方', credit: '贷方', expected: '工具已形成余额',
}
interface Line {
  row?: number; values?: Record<string, string>; problems?: string[]; kind?: string; reason?: string
  text?: string; name?: string; document?: string; recorded?: string; recorded_qty?: string; recorded_rate?: string
  [key: string]: unknown
}
interface Plan {
  template_columns?: string[]; ready?: Line[]; already?: Line[]; existing?: (Line | string)[]
  conflicts?: Line[]; dropped: Line[]; errors: Line[]; later_business?: boolean; blockers?: string[]
  status?: string; entry?: Line[]; formed_by_tools?: Line[]; debit_total?: string; credit_total?: string
  temporary_account?: string; temporary_balance?: string; temporary_after?: string; total?: string; ready_total?: string
}
interface Outcome {
  status: string; data_import?: string; rows?: number; created?: string[]; missing?: string[]; note?: string; document?: string
}
const kind = ref<OpeningKind>(props.kinds[0] || 'customer')
const cutoff = ref('')
const files = ref<File[]>([])
const downloadingTemplate = ref(false)
const templateError = ref('')
const dated = computed(() => kind.value in books)
watch(kind, () => { files.value = []; templateError.value = '' })
function reloadCounts() { for (const item of counts) item.list.reload() }

async function handleDownloadTemplate() {
  if (downloadingTemplate.value) return
  downloadingTemplate.value = true
  templateError.value = ''
  try {
    const response = await downloadOpeningTemplateCsv(kind.value)
    const blob = response.data instanceof Blob
      ? response.data
      : new Blob([String(response.data ?? '')], { type: 'text/csv;charset=utf-8' })
    const url = URL.createObjectURL(blob)
    try {
      const anchor = document.createElement('a')
      anchor.href = url
      anchor.download = `opening-${kind.value}-template.csv`
      anchor.click()
    } finally {
      URL.revokeObjectURL(url)
    }
  } catch {
    templateError.value = '空白表格模板下载失败，请稍后重试。'
  } finally {
    downloadingTemplate.value = false
  }
}
const { preview, result, busy, error, submit } = useReview<Plan, Outcome>(
  () => [kind.value, cutoff.value, files.value],
  () => ({ action: `opening/${kind.value}`, data: upload(files.value, dated.value ? { cutoff: cutoff.value } : {}) }),
)
const ready = computed(() => preview.value?.ready ?? preview.value?.entry ?? [])
const existing = computed(() => preview.value?.already ?? preview.value?.existing ?? [])
const columns = computed(() => preview.value?.template_columns ?? Object.keys(ready.value[0] ?? {}).filter(key => key in titles))
const canSubmit = computed(() => {
  const plan = preview.value
  if (!plan || result.value || !ready.value.length) return false
  // 期初往来已有后续流水时，官方工具仍只补缺号行。已成和冲突都不在 ready 里。
  // 库存整批拦截由服务器拒绝，不能拆单规避。
  if (kind.value === 'stock') return !plan.errors.length && !plan.conflicts?.length
  return kind.value !== 'balance' || plan.status === 'ready'
})
const columnName = (text: string) => text.replace(/\b[a-z_]+\b/g, key => titles[key] || key)
const issues = computed(() => {
  const p = preview.value
  if (!p) return []
  const labels: Record<string, string> = { amount: '已有异额或异户', number_taken: '原号占用', currency: '币种冲突' }
  return [
    ...p.errors.map(line => ({ line, title: line.problems?.includes('缺原单号') ? '缺号' : '坏行', reason: line.problems?.map(columnName).join('、') })),
    ...(p.conflicts || []).map(line => ({ line, title: labels[line.kind || ''] || '已记不符',
      reason: [line.reason, line.recorded && '账上 ' + line.recorded, line.outstanding_amount && '本次 ' + line.outstanding_amount,
        line.recorded_qty && '账上数量 ' + line.recorded_qty + '，单价 ' + line.recorded_rate].filter(Boolean).join(' · ') })),
    ...p.dropped.map(line => ({ line, title: '已剔除', reason: line.text })),
  ]
})
</script>

<template>
  <UiCard :title="title">
    <div class="flow">
      <small v-if="countText">账上已有：{{ countText }}</small>
      <div class="fields">
        <label v-if="kinds.length > 1">导入资料<select v-model="kind" :disabled="busy">
          <optgroup v-if="Object.keys(masters).length" label="基础档案"><option v-for="(label, key) in masters" :key="key" :value="key">{{ label }}</option></optgroup>
          <optgroup v-if="Object.keys(books).length" label="期初单据"><option v-for="(label, key) in books" :key="key" :value="key">{{ label }}</option></optgroup>
        </select></label>
        <label v-if="dated">期初截止日<UiDateField v-model="cutoff" :max="siteToday()" :disabled="busy" /></label>
        <UiButton variant="secondary" :disabled="busy || downloadingTemplate" @click="handleDownloadTemplate">
          {{ downloadingTemplate ? '正在生成模板…' : '下载空白表格模板' }}
        </UiButton>
      </div>
      <p v-if="templateError" role="alert">{{ templateError }}</p>
      <BatchFiles :key="kind" v-model="files" :disabled="busy" />
      <div class="actions">
        <UiButton variant="secondary" :disabled="busy || !files.length || (dated && (!cutoff || cutoff > siteToday()))"
          @click="submit()">{{ busy ? '正在核对…' : preview ? '重新预览' : '预览映射' }}</UiButton>
        <strong v-if="preview && !preview.entry">通过 {{ ready.length }} 行 · 已存在 {{ existing.length }} 行 · 坏行 {{ preview.errors.length }} 行 · 冲突 {{ preview.conflicts?.length || 0 }} 行</strong>
      </div>
      <p v-if="error" role="alert">{{ error }}<template v-if="error.endsWith('请转会计复核')">，禁止清零重入。</template></p>
      <template v-if="preview">
        <p v-if="preview.later_business" role="alert">截止日之后已有业务流水，只补未记原单。冲突请转会计复核，禁止清零重入。</p>
        <p v-if="preview.entry">试算借方 {{ preview.debit_total }} · 贷方 {{ preview.credit_total }} ·
          暂记余额 {{ preview.temporary_balance }} · 补记后 {{ preview.temporary_after ?? '未平' }} ·
          {{ preview.status === 'already_recorded' ? '已记，不重入' : preview.status === 'ready' ? '已核平' : '未通过' }}</p>
        <p v-for="text in preview.blockers" :key="text" role="alert">{{ text }}</p>
        <div v-if="issues.length" class="sheet">
          <table><thead><tr><th>来源行</th><th>问题</th><th>原因</th></tr></thead>
            <tbody><tr v-for="({ line, title, reason }, index) in issues" :key="index">
              <td>{{ line.row }}</td><td>{{ title }}</td><td>{{ reason }}</td>
            </tr></tbody>
          </table>
        </div>
        <details v-if="existing.length"><summary>已存在，跳过 {{ existing.length }} 笔</summary>
          <p v-for="(row, index) in existing" :key="index">{{ typeof row === 'string' ? row : '第 ' + row.row + ' 行 · ' + (row.name || row.document) }}</p>
        </details>
        <details v-if="preview.formed_by_tools?.length"><summary>期初工具已形成的余额</summary>
          <p v-for="row in preview.formed_by_tools" :key="row.row">第 {{ row.row }} 行 · {{ row.account }} · 试算 {{ row.expected }} · 账上 {{ row.ledger }} · {{ row.ok ? '一致' : '不符' }}</p>
        </details>
        <div v-if="columns.length" class="sheet">
          <table><caption>{{ preview.entry ? '待补记分录' : '导入列映射' }}</caption>
            <thead><tr><th v-if="!preview.entry">来源行</th><th v-for="key in columns" :key="key">{{ titles[key] || key }}</th></tr></thead>
            <tbody><tr v-for="(row, index) in ready" :key="index">
              <td v-if="!preview.entry">{{ row.row }}</td>
              <td v-for="key in columns" :key="key">{{ (row.values || row)[key] ?? '—' }}</td>
            </tr></tbody>
          </table>
        </div>
        <p v-if="preview.total || preview.ready_total"> {{ preview.total ? '含已记库存 ' + preview.total : '本次未结 ' + preview.ready_total }}</p>
        <p v-if="issues.length || result?.missing?.length">修正后重新选表预览，已成行自动跳过，只续办未成行。</p>
        <UiButton v-if="canSubmit" variant="secondary" :disabled="busy" @click="emit('submitting'); submit(true).then(reloadCounts)">
          {{ preview.entry ? '确认补记分录' : '确认提交通过的 ' + ready.length + ' 行' }}
        </UiButton>
        <div v-if="result" role="status">
          <template v-if="result.status === 'import_started'">已交官方工具 {{ result.rows }} 行，等待导入结果。
            <NativeDocEditPanel view readonly doctype="Data Import" :name="result.data_import" label="查看导入单" />
          </template>
          <template v-else-if="result.created">已成功 {{ result.created.length }} 笔。
            <span v-if="result.missing?.length">未成 {{ result.missing.length }} 笔 · {{ result.missing.join('、') }}。{{ result.note }}</span>
          </template>
          <template v-else-if="result.status === 'recorded'">已记 {{ result.rows || 1 }} 笔。
            <NativeDocEditPanel view readonly :doctype="kind === 'stock' ? 'Stock Reconciliation' : 'Journal Entry'" :name="result.document" label="看原单" />
          </template>
          <template v-else>本次未新增，请重新预览核对。</template>
        </div>
      </template>
    </div>
  </UiCard>
</template>
