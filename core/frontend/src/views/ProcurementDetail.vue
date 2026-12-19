<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { sayVatBusinessClassification, useVatDetailClassification, type VatClassifiedRow } from '@/erpnext/write/nativeDocOps'
import { computed, ref } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import ProcurementAllocationsDetail from './ProcurementAllocationsDetail.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { humanRemarks, useDocumentFiles } from '@/erpnext/documents'
import { purchaseAllocationTotal, purchaseGoods, supplierLink, useLedgerDoc, usePurchaseReceipts, usePurchaseRelations, type LedgerDocType, type PurchaseDocType, type PaymentRow, type PurchaseRow, type VatInvoiceRow } from '@/erpnext/procurement'
import { purchaseOrderAmount } from '@/erpnext/sayings'
import { writeReady } from '@/erpnext/write/gate'
import AmendPurchasePriceForm from '@/erpnext/write/AmendPurchasePriceForm.vue'
import PaymentAllocationForm from '@/erpnext/write/PaymentAllocationForm.vue'
import PurchaseLineForm from '@/erpnext/write/PurchaseLineForm.vue'
import PurchaseReceivedForm from '@/erpnext/write/PurchaseReceivedForm.vue'
import { fmtAmount, fmtNumber } from '@/utils/salesDisplay'

const props = defineProps<{ doctype: LedgerDocType; name: string; vatSummary?: VatClassifiedRow }>()
const emit = defineEmits<{ saved: [] }>()
const order = props.doctype === 'Purchase Order'
const purchaseType: PurchaseDocType = order ? 'Purchase Order' : 'Purchase Invoice'
const isPurchase = props.doctype === 'Purchase Invoice'
const pay = props.doctype === 'Payment Entry'
const vat = props.doctype === 'VAT Invoice'
const doc = useLedgerDoc<PurchaseRow | PaymentRow | VatInvoiceRow>(props.doctype, props.name)
const sourceOrigin = useDocumentSourceOrigin(() => doc.doc
  ? { doc: doc.doc as unknown as Record<string, unknown>, doctype: props.doctype }
  : null)
const files = useDocumentFiles(props.doctype, props.name, 'procurement')
const receipts = order || isPurchase ? usePurchaseReceipts(order ? 'purchase_order' : 'purchase_invoice', [props.name]) : null
const relatedVat = isPurchase ? usePurchaseRelations<VatInvoiceRow>('VAT Invoice', props.name) : null
const relatedPayments = isPurchase ? usePurchaseRelations<PaymentRow>('Payment Entry', props.name) : null
const purchase = computed(() => order || isPurchase ? doc.doc as PurchaseRow | null : null)
const payment = computed(() => pay ? doc.doc as PaymentRow | null : null)
const invoice = computed(() => vat ? doc.doc as VatInvoiceRow | null : null)
const vatDetail = vat ? useVatDetailClassification('进项', () => invoice.value, () => props.vatSummary) : null
type Action = 'amend' | 'price' | 'received' | 'payment' | 'putPurchase' | 'vat'
const write = ref<Action | null>(null)
const checking = ref(false)
const supplier = computed(() => purchase.value?.supplier || payment.value?.party || invoice.value?.party || '')
const supplierName = computed(() => purchase.value?.supplier_name || payment.value?.party_name || invoice.value?.party_name || '')
const references = computed(() => (payment.value?.references || invoice.value?.allocations || [])
  .filter((row) => row.reference_doctype === 'Purchase Invoice'))
const previousOrders = computed(() => [...new Set((purchase.value?.items || []).map((item) => item.purchase_order).filter((name): name is string => Boolean(name)))])
async function openForm(action: Action) {
  if (checking.value || !writeReady.value) return
  checking.value = true
  try {
    // 办事前现场核对：重新读取当前挂接行或收货单，读失败时留在详情重试。
    await Promise.all([doc.reload(), ...(action === 'received' && receipts ? [receipts.reload()] : [])])
    if (doc.error || !doc.doc || (action === 'received' && receipts?.error)) return
    write.value = action
  } finally {
    checking.value = false
  }
}
const toVat = computed(() => ({ path: '/procurement/invoices', query: { supplier: supplier.value } }))
const toPayments = computed(() => ({ path: '/procurement', query: { section: 'payments', supplier: supplier.value } }))
const externalReference = computed(() => {
  const reference = payment.value?.reference_no || purchase.value?.bill_no
  return reference && !/^(?:bizhub|bos)[:\-]/i.test(reference) ? reference : ''
})

function receivingLinks() {
  return [...new Set((purchase.value?.items || []).map((item) => item.purchase_receipt).filter(Boolean))]
}
function saved() {
  write.value = null
  emit('saved')
}
</script>

<template>
  <ReadBlock :reads="{ ...doc, data: doc.doc }" label="单据详情">
    <template v-if="doc.doc">
      <AmendPurchasePriceForm v-if="write === 'amend' || write === 'price'" :key="write" :name="name" :doctype="purchaseType"
        :pricing="write === 'price'" @close="write = null" @saved="saved" />
      <PurchaseReceivedForm v-else-if="write === 'received'" :name="name" :doctype="purchaseType"
        :date="receipts?.data?.length === 1 ? receipts.data[0]?.posting_date : undefined"
        :has-receipt="Boolean(receipts?.data?.length)" @close="write = null" @saved="saved" />
      <PaymentAllocationForm v-else-if="write === 'payment' && payment" :payment="payment" @close="write = null" @saved="saved" />
      <PurchaseLineForm v-else-if="write === 'putPurchase' && payment" :payment="payment" @close="write = null" @saved="saved" />
      <div v-else class="purchase-detail">
        <p v-if="sourceOrigin" class="purchase-detail__tags"><UiSourceTag :origin="sourceOrigin" /></p>
        <dl>
          <dt>供应商</dt><dd><RouterLink v-if="supplier" :to="supplierLink(supplier)">{{ supplierName || supplier }}</RouterLink>
            <span v-else>{{ supplierName || '未填' }}</span></dd>
          <dt>{{ order ? '采购日期' : vat ? '开票日期' : '记账日期' }}</dt><dd>{{ purchase?.transaction_date || doc.doc.posting_date }}</dd>
          <template v-if="doc.doc.payer_entity"><dt>我方主体</dt><dd>{{ doc.doc.payer_entity }}</dd></template>
          <template v-if="purchase">
            <dt>合计</dt><dd>{{ order && purchaseOrderAmount(purchase) === null ? '金额未定' : fmtAmount(purchase.grand_total) }}</dd>
            <template v-if="!order"><dt>未付</dt><dd>{{ fmtAmount(purchase.outstanding_amount) }}</dd></template>
            <dt>收货进度</dt><dd>{{ fmtNumber(purchase.per_received, 2) }}%</dd>
            <template v-if="purchase.schedule_date"><dt>预计到货</dt><dd>{{ purchase.schedule_date }}</dd></template>
            <template v-if="purchase.bill_date"><dt>开票日</dt><dd>{{ purchase.bill_date }}</dd></template>
          </template>
          <template v-if="payment">
            <dt>付款金额</dt><dd>{{ fmtAmount(payment.paid_amount) }}</dd>
            <dt>未分配</dt><dd>{{ fmtAmount(payment.unallocated_amount) }}</dd>
            <dt>付款方式</dt><dd>{{ payment.mode_of_payment || '未填' }}</dd>
          </template>
          <template v-if="invoice">
            <dt>票号</dt><dd>{{ invoice.invoice_no }}</dd>
            <dt>票种</dt><dd>{{ invoice.invoice_type || '未填' }}</dd>
            <dt>票的状态</dt><dd>{{ invoice.invoice_status || '未标' }}{{ invoice.is_return ? ' · 红字票' : '' }}</dd>
            <dt>挂接状态</dt><dd>{{ vatDetail?.classified.value?.matchLabel || '未挂接' }}</dd>
            <dt>业务标签</dt><dd>{{ sayVatBusinessClassification(invoice.bizhub_business_classification) || '未标' }}</dd>
            <template v-if="invoice.party_tax_id"><dt>供应商税号</dt><dd>{{ invoice.party_tax_id }}</dd></template>
            <dt>不含税金额</dt><dd>{{ fmtAmount(invoice.net_total) }}</dd>
            <dt>税额</dt><dd>{{ fmtAmount(invoice.tax_amount) }}</dd>
            <dt>价税合计</dt><dd>{{ fmtAmount(invoice.grand_total) }}</dd>
            <dt>已分配</dt><dd>{{ fmtAmount(invoice.allocated_total) }}</dd>
            <template v-if="invoice.allocated_before_cutover"><dt>起算日前已分</dt><dd>{{ fmtAmount(invoice.allocated_before_cutover) }}</dd></template>
            <dt>未分配</dt><dd>{{ fmtAmount(invoice.unallocated_amount) }}</dd>
          </template>
          <template v-if="externalReference"><dt>{{ payment ? '对方流水号' : '供应商单号' }}</dt><dd>{{ externalReference }}</dd></template>
          <template v-if="humanRemarks(doc.doc.remarks)"><dt>备注</dt><dd>{{ humanRemarks(doc.doc.remarks) }}</dd></template>
        </dl>

        <section v-if="purchase" class="purchase-detail-section">
          <h3>货品明细</h3>
          <ul>
            <li v-for="item in purchaseGoods(purchase)" :key="item.name">
              {{ item.item_name }} · {{ fmtNumber(item.qty, 3) }} {{ item.uom }}
              <template v-if="!order"> · 单价 {{ fmtAmount(item.rate) }}
                · 小计 {{ fmtAmount(item.amount) }}</template>
            </li>
          </ul>
        </section>
        <ReadBlock v-if="receipts" :reads="receipts" label="收货单">
          <section class="purchase-detail-section">
            <h3>收货单</h3>
            <ul v-if="receipts.data?.length || receivingLinks().length || previousOrders.length">
              <li v-for="receipt in receipts.data" :key="receipt.name">
                <NativeDocEditPanel view doctype="Purchase Receipt" :name="receipt.name" :label="receipt.posting_date + ' 收货'" @saved="receipts?.reload(); saved()" />
                <span v-if="humanRemarks(receipt.remarks)"> · {{ humanRemarks(receipt.remarks) }}</span>
              </li>
              <li v-for="reference in receivingLinks().filter((name) => !receipts?.data?.some((row) => row.name === name))" :key="reference">
                <NativeDocEditPanel v-if="reference" view doctype="Purchase Receipt" :name="reference" label="查看关联收货单" @saved="saved" />
              </li>
              <li v-for="reference in previousOrders" :key="reference">
                <NativeDocEditPanel view doctype="Purchase Order" :name="reference" label="查看关联采购订单" @saved="saved" />
              </li>
            </ul>
            <p v-else>暂无收货单。</p>
          </section>
        </ReadBlock>
        <ReadBlock v-if="relatedVat" :reads="relatedVat" label="采购已挂发票">
          <section class="purchase-detail-section">
            <h3>当前进项发票</h3>
            <ul v-if="relatedVat.data?.length">
              <li v-for="row in relatedVat.data" :key="row.name">
                <RouterLink :to="{ path: '/procurement/invoices', query: { year: row.posting_date.slice(0, 4), sel: row.name } }">
                  {{ row.posting_date }} · {{ row.invoice_no }}
                </RouterLink>
                · 分到本单 {{ fmtAmount(purchaseAllocationTotal(row.allocations, name)) }}
              </li>
            </ul>
            <p v-else>暂无发票挂接。</p>
          </section>
        </ReadBlock>
        <ReadBlock v-if="relatedPayments" :reads="relatedPayments" label="采购已挂付款">
          <section class="purchase-detail-section">
            <h3>当前付款</h3>
            <ul v-if="relatedPayments.data?.length">
              <li v-for="row in relatedPayments.data" :key="row.name">
                <RouterLink :to="{ path: '/procurement', query: { section: 'payments', year: row.posting_date.slice(0, 4), sel: `Payment Entry:${row.name}` } }">
                  {{ row.posting_date }} · 付款 {{ fmtAmount(row.paid_amount) }}
                </RouterLink>
                · 分到本单 {{ fmtAmount(purchaseAllocationTotal(row.references, name)) }}
              </li>
            </ul>
            <p v-else>暂无付款挂接。</p>
          </section>
        </ReadBlock>
        <section v-if="pay || vat" class="purchase-detail-section">
          <h3>挂到的采购应付单</h3>
          <ProcurementAllocationsDetail v-if="references.length" :allocations="references" />
          <p v-else>还没挂到采购应付单。</p>
        </section>
        <ErpnextOriginals :doctype="doctype" :name="name" view="procurement" :files="files" />
        <p v-if="checking" role="status">正在核对单据…</p>
        <div v-if="writeReady" class="purchase-actions">
          <template v-if="purchase && !purchase.is_return">
            <UiButton :disabled="checking" @click="openForm('amend')">改单价、数量或日期</UiButton>
            <UiButton v-if="order" :disabled="checking" @click="openForm('price')">订单定价</UiButton>
            <UiButton :disabled="checking || !receipts?.data || !!receipts.error" @click="openForm('received')">
              {{ receipts?.data?.length ? '改到货日' : '登记收货' }}
            </UiButton>
            <RouterLink v-if="isPurchase" :to="toPayments">去付款挂接</RouterLink>
            <RouterLink v-if="isPurchase" :to="toVat">查看进项税票</RouterLink>
          </template>
          <template v-if="payment">
            <UiButton :disabled="checking" @click="openForm('payment')">改挂或撤挂</UiButton>
            <UiButton v-if="payment.unallocated_amount > 0" :disabled="checking" @click="openForm('putPurchase')">补采购并挂上</UiButton>
          </template>
          <NativeDocEditPanel :doctype="doctype" :name="name" @saved="doc.reload(); vatDetail?.reloadAux(); saved()" />
        </div>
      </div>
    </template>
  </ReadBlock>
</template>
