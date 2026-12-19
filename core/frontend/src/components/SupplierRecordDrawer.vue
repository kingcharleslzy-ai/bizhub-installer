<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import AdvanceOffsetSwitch from '@/erpnext/write/AdvanceOffsetSwitch.vue'
import { useAdvancePayments } from '@/erpnext/customerDebt'
import { computed, onMounted, ref } from 'vue'
import { useDoc } from 'frappe-ui'
import UiButton from './ui/UiButton.vue'
import UiDetailPanel from './ui/UiDetailPanel.vue'
import UiSourceTag from './ui/UiSourceTag.vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { useDocumentSourceOrigin } from '../erpnext/sourceOrigin'
import { erpnextBoot } from '../erpnext/session'
import SupplierAllocationForm from '../erpnext/write/SupplierAllocationForm.vue'
import { useLinkedDocuments, humanRemarks } from '../erpnext/documents'
import { purchaseAllocationTotal, purchaseGoods, vatNumber, usePurchaseRelations, type LedgerDocType, type PurchaseRow, type VatInvoiceRow, type PaymentRow } from '../erpnext/procurement'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'

type RecordType = LedgerDocType
const props = defineProps<{ supplier: string; supplierName: string; record: { doctype: RecordType; name: string } | null }>()
const emit = defineEmits<{ close: []; saved: []; open: [doctype: RecordType, name: string] }>()
const record = props.record
const payment = record?.doctype === 'Payment Entry' ? useDoc<PaymentRow>(record) : null
const vat = record?.doctype === 'VAT Invoice' ? useDoc<VatInvoiceRow>(record) : null
const invoice = record?.doctype === 'Purchase Invoice'
const purchase = record && (invoice || record.doctype === 'Purchase Order') ? useDoc<PurchaseRow>(record) : null
const resource = payment || vat || purchase
const sourceOrigin = useDocumentSourceOrigin(() => record && resource?.doc
  ? { doc: resource.doc as unknown as Record<string, unknown>, doctype: record.doctype }
  : null)
const state = computed(() => ({ loading: resource?.loading, data: resource?.doc, error: resource?.error, reload: resource?.reload }))
const title = payment ? '付款详情' : vat ? '进项发票' : invoice ? '采购应付单' : purchase ? '采购订单' : '补付款'
const editing = ref(!record)
const busy = ref(false)
// 补付款：这家供应商账上还有没分配完的付款（预付）时，顶上可以改成“用已有未分配付款抵扣”，选一笔去冲应付单。
// 办事前现场核对：打开时按付款台账重读真实余额（日记账冲掉的不算）。
const advances = record ? null : useAdvancePayments(() => props.supplier, 'Supplier')
onMounted(() => { void advances?.reload() })
const payMode = ref<'new' | 'offset'>('new')
const offsetPayment = ref('')
const offsetAdvance = computed(() => payMode.value === 'offset' ? advances?.data?.find((row) => row.name === offsetPayment.value) : undefined)
const references = computed(() => (payment?.doc?.references || vat?.doc?.allocations || [])
  .filter((row) => row.reference_doctype === 'Purchase Invoice'))
const targets = useLinkedDocuments<{ name: string; posting_date: string }>('Purchase Invoice', ['posting_date'],
  () => [...new Set(references.value.map((row) => row.reference_name))], record?.name || '')
const related = invoice && record ? {
  payments: usePurchaseRelations<PaymentRow>('Payment Entry', record.name, 'supplier'),
  vats: usePurchaseRelations<VatInvoiceRow>('VAT Invoice', record.name, 'supplier'),
} : null
const externalReference = computed(() => {
  const value = payment?.doc?.reference_no || purchase?.doc?.bill_no || ''
  return /^(?:bizhub|bos):/i.test(value) ? '' : value
})
</script>

<template>
  <UiDetailPanel :open="true" :title="title" :subtitle="supplierName" @close="busy || emit('close')">
    <div class="supplier-record">
    <template v-if="editing">
      <UiButton v-if="record" variant="link" :disabled="busy" @click="editing = false">返回详情</UiButton>
      <AdvanceOffsetSwitch v-if="advances?.data?.length" v-model:mode="payMode" v-model:payment="offsetPayment" :advances="advances.data" side="supplier" />
      <SupplierAllocationForm v-if="offsetAdvance" :key="offsetAdvance.name" :supplier="supplier" :supplier-name="supplierName"
        :payment="offsetAdvance.name" :advance-room="offsetAdvance.unallocated_amount" @busy="busy = $event" @saved="emit('saved')" />
      <SupplierAllocationForm v-else-if="payMode === 'new' || record" :supplier="supplier" :supplier-name="supplierName"
        :payment="payment ? record?.name : undefined"
        @busy="busy = $event" @saved="emit('saved')" />
    </template>
    <template v-else-if="record">
      <ReadBlock :reads="state" :label="title">
        <p v-if="sourceOrigin" class="supplier-record__tags"><UiSourceTag :origin="sourceOrigin" /></p>
        <dl v-if="payment?.doc" class="bc-fields">
          <dt>付款日期</dt><dd>{{ payment.doc.posting_date }}</dd>
          <dt>付款方式</dt><dd>{{ payment.doc.mode_of_payment || '—' }}</dd>
          <dt>付款金额</dt><dd>{{ money(payment.doc.paid_amount) }} 元</dd>
          <dt>预付（未分配）</dt><dd>{{ money(payment.doc.unallocated_amount) }} 元</dd>
          <template v-if="externalReference"><dt>回单号</dt><dd>{{ externalReference }}</dd></template>
        </dl>
        <dl v-if="vat?.doc" class="bc-fields">
          <dt>开票日期</dt><dd>{{ vat.doc.posting_date }}</dd>
          <dt>税票号</dt><dd>{{ vatNumber(vat.doc.invoice_no) }}</dd>
          <dt>价税合计</dt><dd>{{ money(vat.doc.grand_total) }} 元</dd>
          <dt>已挂接</dt><dd>{{ money(vat.doc.allocated_total) }} 元</dd>
          <dt>未分配</dt><dd>{{ money(vat.doc.unallocated_amount) }} 元</dd>
        </dl>
        <template v-if="purchase?.doc">
          <dl class="bc-fields">
            <dt>日期</dt><dd>{{ purchase.doc.posting_date || purchase.doc.transaction_date }}</dd>
            <template v-if="invoice">
              <dt>应付金额</dt><dd>{{ money(purchase.doc.grand_total) }} 元</dd>
              <dt>未付金额</dt><dd>{{ money(purchase.doc.outstanding_amount) }} 元</dd>
            </template>
            <dt>到货进度</dt><dd>{{ purchase.doc.per_received || 0 }}%</dd>
            <template v-if="purchase.doc.payer_entity"><dt>付款主体</dt><dd>{{ purchase.doc.payer_entity }}</dd></template>
            <template v-if="externalReference"><dt>供应商单号</dt><dd>{{ externalReference }}</dd></template>
            <template v-if="humanRemarks(purchase.doc.remarks)"><dt>备注</dt><dd>{{ humanRemarks(purchase.doc.remarks) }}</dd></template>
          </dl>
          <div v-if="purchaseGoods(purchase.doc).length" class="bc-table-scroll">
          <table>
            <thead><tr><th scope="col">货品</th><th scope="col">数量</th><th scope="col">单价</th><th scope="col">金额</th></tr></thead>
            <tbody>
              <tr v-for="(line, index) in purchaseGoods(purchase.doc)" :key="index">
                <td>{{ line.item_name }}</td><td>{{ line.qty }} {{ line.uom }}</td><td>{{ line.rate == null ? '—' : money(line.rate) }}</td>
                <td>{{ line.amount == null ? '—' : money(line.amount) }}</td>
              </tr>
            </tbody>
          </table>
          </div>
        </template>
        <template v-if="payment?.doc || vat?.doc">
          <h3>已挂接的采购应付单</h3>
          <p v-if="!references.length">尚未挂接。</p>
          <ReadBlock v-else :reads="targets" label="挂接明细">
            <ul class="detail-links">
              <li v-for="(row, index) in references" :key="index">
                <UiButton type="button" @click="emit('open', 'Purchase Invoice', row.reference_name)">
                  {{ targets.data?.find((item) => item.name === row.reference_name)?.posting_date }} 采购应付单 · {{ money(row.allocated_amount) }} 元
                </UiButton>
              </li>
            </ul>
          </ReadBlock>
          <div class="supplier-record__actions">
            <UiButton v-if="payment && erpnextBoot?.bizhub_page_write" variant="primary" @click="editing = true">付款改挂或撤挂</UiButton>
          </div>
        </template>
      </ReadBlock>
      <template v-if="related">
        <h3>已挂接付款</h3>
        <ReadBlock :reads="related.payments" label="已挂接付款">
          <p v-if="!related.payments.data?.length">尚未挂接。</p>
          <ul class="detail-links">
            <li v-for="row in related.payments.data" :key="row.name">
              <UiButton type="button" @click="emit('open', 'Payment Entry', row.name)">{{ row.posting_date }} 付款 {{ row.mode_of_payment }} · 挂接 {{ money(purchaseAllocationTotal(row.references, record.name)) }} 元</UiButton>
            </li>
          </ul>
        </ReadBlock>
        <h3>已挂接进项发票</h3>
        <ReadBlock :reads="related.vats" label="已挂接进项发票">
          <p v-if="!related.vats.data?.length">尚未挂接。</p>
          <ul class="detail-links">
            <li v-for="row in related.vats.data" :key="row.name">
              <UiButton type="button" @click="emit('open', 'VAT Invoice', row.name)">{{ row.posting_date }} 增值税发票 {{ vatNumber(row.invoice_no) }} · 挂接 {{ money(purchaseAllocationTotal(row.allocations, record.name)) }} 元</UiButton>
            </li>
          </ul>
        </ReadBlock>
      </template>
      <ErpnextOriginals :doctype="record.doctype" :name="record.name" />
      <p><NativeDocEditPanel :doctype="record.doctype" :name="record.name" @saved="resource?.reload(); emit('saved')" /></p>
    </template>
    </div>
  </UiDetailPanel>
</template>

<style scoped>
/* 抽屉里的详情照销售详情：栏位表、小节标题、明细表，全部用 tokens.css 的变量 */
.supplier-record { display: grid; gap: var(--ds-space-4); min-width: 0; font-size: var(--ds-fs-caption); overflow-wrap: anywhere; }
.supplier-record h3, .supplier-record h4, .supplier-record p { margin: 0; }
.supplier-record h3 { color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.bc-fields { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: var(--ds-space-2) var(--ds-space-4); margin: 0; }
.bc-fields dt { color: var(--ds-muted); }
.bc-fields dd { margin: 0; font-variant-numeric: tabular-nums; }
.bc-table-scroll { overflow-x: auto; }
.bc-table-scroll table { width: 100%; border-collapse: collapse; text-align: left; }
.bc-table-scroll th { height: 28px; padding: 0 var(--ds-space-2) 0 0; border-bottom: 1px solid var(--ds-line); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); }
.bc-table-scroll td { padding: 7px var(--ds-space-2) 7px 0; border-bottom: 1px solid var(--ds-line); font-variant-numeric: tabular-nums; vertical-align: top; }
.detail-links { display: grid; gap: var(--ds-space-1); margin: 0; padding: 0; list-style: none; }
.detail-links li { padding: var(--ds-space-1) 0; border-bottom: 1px solid var(--ds-line); }
.detail-links button { padding: 0; border: 0; background: transparent; color: var(--ds-link); font: inherit; text-align: left; cursor: pointer; }
.supplier-record a { color: var(--ds-link); }
.supplier-record__actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
.supplier-record__tags { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-1); }
</style>
