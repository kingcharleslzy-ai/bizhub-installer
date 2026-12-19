<script setup lang="ts">
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiNumberOrigin from '@/components/ui/UiNumberOrigin.vue'
import { useFinancialNumberOrigin } from '@/erpnext/numberOrigin'

// 客户总欠款构成：三项——发票欠款、已发货没开票（估）、合计；下面明细：
// 未回款按开单年份展开，另列仍勾着估价的销售单、预收和未开票估算。
// 数都由读口给（customerDebt.ts），这里只排版。
import { computed } from 'vue'
import { outstandingByYear, type AdvancePayment, type CustomerDebt, type OutstandingInvoice, type useEstimatedInvoices } from '@/erpnext/customerDebt'
import { thisYear } from '@/erpnext/documents'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { fmtMoney, fmtNumber, fmtYuan, sumAmount } from '@/utils/salesDisplay'

const props = defineProps<{
  customer: string
  customerName: string
  debt: CustomerDebt
  invoices: OutstandingInvoice[]
  estimatedInvoices: ReturnType<typeof useEstimatedInvoices>
  advances: AdvancePayment[]
  salesDocuments?: boolean
}>()
const emit = defineEmits<{ openInvoice: [name: string]; openPayment: [name: string] }>()
const origin = useFinancialNumberOrigin()
const debtLabel = computed(() => '客户欠款（已扣预收）')
const documentLabel = computed(() => '销售单')
const invoiceYears = computed(() => outstandingByYear(props.invoices, thisYear()))
const estimatedAmount = computed(() => sumAmount((props.estimatedInvoices.data || []).map((row) => row.grand_total)))

const advanceTotal = computed(() => props.advances.reduce((sum, row) => sum + Number(row.unallocated_amount || 0), 0))

const cards = computed(() => [
  {
    label: debtLabel.value,
    value: fmtMoney(props.debt.invoiceDebt),
    // 数字下面只放数（所有者 12-09）：已扣的预收在下面“预收”一节逐笔列，这里不再写。
    meta: `${fmtNumber(props.invoices.length, 0)} 张${documentLabel.value}待回款`,
  },
  {
    label: '未开税票',
    value: fmtYuan(props.debt.unbilledEstimate),
    meta: '',
  },
])

const unit = (uom: string | null | undefined) => (uom === '克' || uom === 'g' ? 'g' : uom || '')
const weight = (row: { remaining_qty?: number | null; stock_uom?: string | null }) =>
  `${fmtNumber(row.remaining_qty, 3)} ${unit(row.stock_uom)}`.trim()
</script>

<template>
  <div class="debt">
    <div class="debt__cards">
      <span v-for="card in cards" :key="card.label">
        {{ card.label }} <b><UiNumberOrigin v-if="card.label === debtLabel" :value="card.value" :label="debtLabel"
          @open="origin.open({ kind: 'balance', label: customerName + ' · 应收余额', partyType: 'Customer', party: customer, partyName: customerName, expected: debt.invoiceDebt })" />
          <template v-else>{{ card.value }}</template></b> <small v-if="card.meta">{{ card.meta }}</small>
      </span>
    </div>
    <div class="debt__details">
      <section :aria-label="`未回款${documentLabel}明细`">
        <h3>未回款{{ documentLabel }}（按年份）</h3>
        <details v-for="group in invoiceYears" :key="group.label" class="debt__fold">
          <summary>{{ group.label }} · {{ fmtNumber(group.rows.length, 0) }} 张 · <strong>{{ fmtMoney(group.amount) }}</strong></summary>
          <table v-if="group.rows.length" class="debt__table">
            <thead><tr><th>{{ salesDocuments ? '开单日期' : '开票日期' }}</th><th>{{ salesDocuments ? '详情' : '发票号码' }}</th><th class="num">未回款</th></tr></thead>
            <tbody>
              <tr v-for="row in group.rows" :key="row.name">
                <td class="num">{{ row.posting_date }}</td>
                <td>
                  <button v-if="salesDocuments" type="button" @click="emit('openInvoice', row.name)">查看结算</button>
                  <template v-else>{{ row.bizhub_tax_invoice_no || '—' }}</template>
                </td>
                <td class="num"><strong>{{ fmtMoney(row.outstanding_amount) }}</strong></td>
              </tr>
            </tbody>
          </table>
          <p v-else>这段没有未回款{{ documentLabel }}。</p>
        </details>
        <ReadBlock :reads="estimatedInvoices" label="旧金额待定">
          <details v-if="estimatedInvoices.data" class="debt__fold">
            <summary>旧金额待定 · {{ fmtNumber(estimatedInvoices.data.length, 0) }} 张 · 估价合计 <strong>{{ fmtMoney(estimatedAmount) }}</strong></summary>
            <table v-if="estimatedInvoices.data.length" class="debt__table">
              <thead><tr><th>开单日期</th><th>详情</th><th class="num">估价金额</th></tr></thead>
              <tbody>
                <tr v-for="row in estimatedInvoices.data" :key="row.name">
                  <td class="num">{{ row.posting_date }}</td>
                  <td><button type="button" @click="emit('openInvoice', row.name)">查看结算</button></td>
                  <td class="num"><strong>{{ fmtMoney(row.grand_total) }}</strong></td>
                </tr>
              </tbody>
            </table>
            <p v-else>当前没有仍标记为估价的销售单。</p>
          </details>
        </ReadBlock>
      </section>
      <section v-if="advances.length" aria-label="预收明细">
        <h3>{{ salesDocuments ? '预收（已到账、还没分配）' : '预收（先付款、还没挂到发票）' }}</h3>
        <table class="debt__table">
          <thead><tr><th>到账日期</th><th>{{ salesDocuments ? "详情" : "流水号" }}</th><th class="num">还没挂的</th></tr></thead>
          <tbody>
            <tr v-for="row in advances" :key="row.name">
              <td class="num">{{ row.posting_date }}</td>
              <td>
                <button v-if="salesDocuments" type="button" @click="emit('openPayment', row.name)">查看收款</button>
                <template v-else>{{ row.reference_no || '—' }}</template>
              </td>
              <td class="num">
                <strong>{{ fmtMoney(row.unallocated_amount) }}</strong>
                <small v-if="Math.abs(row.unallocated_amount - row.paid_amount) > 0.005"><br>原到账 {{ fmtMoney(row.paid_amount) }}</small>
              </td>
            </tr>
          </tbody>
        </table>
      </section>
      <section aria-label="未开税票明细">
        <h3>未开税票</h3>
        <table v-if="debt.unbilledRows.length" class="debt__table">
          <thead><tr><th>货品</th><th class="num">剩余未开票</th><th class="num">未开票金额</th></tr></thead>
          <tbody>
            <tr v-for="row in debt.unbilledRows" :key="row.item_code || row.item_name || ''">
              <td><strong>{{ row.item_name || row.item_code }}</strong></td>
              <td class="num"><strong>{{ weight(row) }}</strong></td>
              <td class="num"><strong>{{ row.remaining_amount == null ? '待定' : fmtMoney(row.remaining_amount) }}</strong></td>
            </tr>
          </tbody>
        </table>
        <p v-else>{{ debt.detailNote || "当前没有剩余未开票明细。" }}</p>
      </section>
    </div>
  </div>
  <NumberOriginDrawer :origin="origin" @close="origin.close()" />
</template>

<style scoped>
.debt {
  display: grid;
  gap: var(--ds-space-3);
}

.debt__cards {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(12rem, 1fr));
  gap: var(--ds-space-2);
}

.debt__cards span {
  display: grid;
  gap: 2px;
  padding: var(--ds-space-2) var(--ds-space-3);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.debt__cards b {
  color: var(--ds-text);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
  font-variant-numeric: tabular-nums;
}

.debt__details {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(20rem, 1fr));
  gap: var(--ds-space-4);
}

.debt__details h3 {
  margin: 0 0 var(--ds-space-2);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}

.debt__details p {
  margin: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.debt__fold {
  margin-top: var(--ds-space-2);
}

.debt__fold summary {
  padding: var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line);
  cursor: pointer;
}

.debt__table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--ds-fs-caption);
}

.debt__table th {
  padding: 6px var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line-strong);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-regular);
  text-align: left;
}

.debt__table td {
  padding: 6px var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line);
  vertical-align: top;
}

.debt__table .num {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  text-align: right;
}

.debt__table td small {
  color: var(--ds-muted);
}
</style>
