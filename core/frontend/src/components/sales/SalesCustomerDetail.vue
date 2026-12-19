<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { computed, onMounted, ref, watch } from 'vue'
import { useList } from 'frappe-ui'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import { labels, type RecordLink } from '@/erpnext/customerSales'
import { humanRemarks, sayStatus, useDocument, useDocumentFiles } from '@/erpnext/documents'
import { batchLabel } from '@/erpnext/inventory'
import { allocationFields, vatNumber } from '@/erpnext/procurement'
import { callRows, company, invoiceLabel, isPendingOrderLine, itemLabel, orderLineTag, salesOrderLines, useDocumentsByChild, type SalesDocument, type SalesOrder } from '@/erpnext/sales'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { fmtMoney, fmtNumber } from '@/utils/salesDisplay'
import { writeReady, type WriteRequest } from '@/erpnext/write/gate'
import './customerHome.css'

const props = defineProps<{ record: RecordLink; customer: string; returned?: boolean }>()
const emit = defineEmits<{ close: []; saved: []; open: [record: RecordLink]; write: [request: WriteRequest] }>()
const { doctype, name } = props.record
const record = useDocument<SalesDocument>(doctype, name)
const files = useDocumentFiles(doctype, name, 'customer')
const doc = computed(() => {
  const row = record.doc
  if (!row || (props.customer && ((row.customer && row.customer !== props.customer) || (row.party && row.party !== props.customer)))) return null
  return row
})
const sourceOrigin = useDocumentSourceOrigin(() => doc.value
  ? { doc: doc.value as unknown as Record<string, unknown>, doctype }
  : null)
const payment = doctype === 'Payment Entry'
const vat = doctype === 'VAT Invoice'
const sale = doctype === 'Sales Invoice'
const delivery = doctype === 'Delivery Note'
const order = doctype === 'Sales Order'
const links = computed(() => ((payment ? doc.value?.references : doc.value?.allocations) || [])
  .filter((line) => line.reference_doctype === 'Sales Invoice'))
const deliveryNames = computed(() => [...new Set((doc.value?.items || []).flatMap((line) => line.delivery_note ? [line.delivery_note] : []))])
const fromDeliveries = useList<SalesDocument>({
  doctype: 'Delivery Note',
  fields: ['name', { items: ['name', 'batch_no', 'qty', 'uom', 'bizhub_customer_shipment_no'] }] as never,
  filters: () => ({ name: ['in', deliveryNames.value], customer: props.customer, company: company() }) as never,
  immediate: false, refetch: false, limit: 200,
  cacheKey: ['desktop-customer-detail-from-deliveries', name],
})
const batchLines = computed(() => {
  const lines = doc.value?.items || []
  const linkedItems = new Set(lines.map((item) => item.dn_detail).filter(Boolean))
  const linked = (fromDeliveries.data || []).flatMap((delivery) => (delivery.items || []).filter((item) => linkedItems.has(item.name)))
  return [...lines, ...linked].filter((item) => item.batch_no || item.bizhub_customer_shipment_no)
})
const batches = useList<{ name: string; description?: string }>({
  doctype: 'Batch',
  fields: ['name', 'description'],
  filters: () => ({ name: ['in', [...new Set(batchLines.value.flatMap((item) => item.batch_no ? [item.batch_no] : []))]] }) as never,
  immediate: false, refetch: false, limit: 500,
  cacheKey: ['desktop-customer-detail-batches', doctype, name],
})
watch(() => [...new Set(batchLines.value.map((item) => item.batch_no).filter(Boolean))].join(), (keys) => {
  if (keys) void batches.reload()
}, { immediate: true })
const batchNames = computed(() => new Map((batches.data || []).map((batch) => [batch.name, batchLabel(batch)])))
const related = useList<SalesDocument>({
  doctype: 'Sales Invoice',
  fields: ['name', 'posting_date', 'grand_total', { items: ['item_name'] }] as never,
  filters: () => ({ name: ['in', links.value.map((row) => row.reference_name)], customer: props.customer, company: company() }) as never,
  immediate: false,
  refetch: false,
  limit: 500,
  cacheKey: ['desktop-customer-detail-sales', doctype, name],
})
const relatedByName = computed(() => new Map((related.data || []).map((row) => [row.name, row])))
const billedIn = useDocumentsByChild('Sales Invoice', 'Sales Invoice Item', 'delivery_note', name, {
  fields: ['name', 'posting_date', 'grand_total', { items: ['item_name'] }], filters: [['customer', '=', props.customer]],
})
const receipts = useDocumentsByChild('Payment Entry', 'Payment Entry Reference', 'reference_name', name, {
  fields: ['name', 'posting_date', 'paid_amount', 'mode_of_payment', { references: allocationFields }],
  filters: [['party', '=', props.customer], ['party_type', '=', 'Customer'], ['payment_type', '=', 'Receive']],
})
const vatLinks = useDocumentsByChild('VAT Invoice', 'VAT Invoice Allocation', 'reference_name', name, {
  fields: ['name', 'posting_date', 'grand_total'], filters: [['direction', '=', '销项'], ['party', '=', props.customer]],
})
// 办事前现场核对：从这张税票出发时，让人选择此刻有效的本客户销售单。
onMounted(() => {
  void record.reload()
  if (delivery) void billedIn.reload()
  if (sale) {
    void receipts.reload()
    void vatLinks.reload()
  }
})
record.onSuccess(() => {
  if (!doc.value) return
  void files.reload()
  if (links.value.length) void related.reload()
  if (deliveryNames.value.length) void fromDeliveries.reload()
})

const title = computed(() => props.returned ? (sale ? '红字退货单' : delivery ? '退回入库' : labels[doctype]) : labels[doctype])
const showFullOrder = ref(false)
watch(() => [props.record.name, props.record.itemName, props.record.itemIndex], () => {
  showFullOrder.value = false
})
const orderLines = computed(() => (order && doc.value ? salesOrderLines([doc.value as unknown as SalesOrder], undefined, undefined, { includeNonPlan: true }) : []))
const focusedOrderLine = computed(() => {
  if (!orderLines.value.length) return null
  if (props.record.itemName) return orderLines.value.find((line) => line.item.name === props.record.itemName) || null
  if (props.record.itemIndex != null) return orderLines.value.find((line) => line.index === props.record.itemIndex) || null
  return null
})
const focusingBatch = computed(() => Boolean(focusedOrderLine.value && !showFullOrder.value))
const focusedPending = computed(() => Boolean(focusingBatch.value && focusedOrderLine.value && isPendingOrderLine(focusedOrderLine.value)))
const visibleOrderLines = computed(() => (focusingBatch.value && focusedOrderLine.value ? [focusedOrderLine.value] : orderLines.value))
const hasOrderRate = computed(() => visibleOrderLines.value.some((line) => line.item.rate != null))
const hasOrderAmount = computed(() => visibleOrderLines.value.some((line) => line.item.amount != null))
const facts = computed(() => {
  const row = doc.value
  if (!row) return []
  const date = row.posting_date || row.transaction_date
  const common = [['日期', date], ['状态', sayStatus(row.invoice_status || row.status)]]
  if (vat) return [...common, ['税票号', row.invoice_no && vatNumber(row.invoice_no)], ['开票主体', row.payer_entity],
    ['票种', row.invoice_type], ['未税金额', fmtMoney(row.net_total)], ['税额', fmtMoney(row.tax_amount)],
    ['价税合计', fmtMoney(row.grand_total)]]
  if (doctype === 'ToDo') return [['状态', sayStatus(row.status)], ['说明', humanRemarks(row.description)]]
  if (payment) return [...common, ['到账金额', fmtMoney(row.paid_amount)], ['未分配', fmtMoney(row.unallocated_amount)],
    ['付款方式', row.mode_of_payment], ['对方流水号', row.reference_no]]
  if (order) {
    if (focusingBatch.value && focusedOrderLine.value) {
      const line = focusedOrderLine.value
      const batchNo = [
        line.item.bizhub_customer_order_line ? `第 ${line.item.bizhub_customer_order_line} 行` : '',
        line.item.bizhub_customer_delivery_batch ? `批次 ${line.item.bizhub_customer_delivery_batch}` : '',
      ].filter(Boolean).join(' · ')
      return [
        ['下单日', date],
        ['本批交期', line.due || '未定'],
        ['本批状态', orderLineTag(line).label],
        ['待发剩余', isPendingOrderLine(line) ? `${fmtNumber(line.remaining, 3)} ${line.item.uom || ''}`.trim() : ''],
        ['批次行号', batchNo],
        ['客户订单号', row.po_no],
      ]
    }
    return [...common, ['交期', row.delivery_date], ['客户订单号', row.po_no]]
  }
  return [...common, ['客户订单号', row.po_no], ['运单号', row.lr_no], ['发运日期', row.lr_date], ['承运方', row.transporter_name],
    ['合计', fmtMoney(row.grand_total)], ...(sale ? [['未收', fmtMoney(row.outstanding_amount)], ['账期到', row.due_date],
      ['税票号', row.bizhub_tax_invoice_no], ['开单主体', row.payer_entity]] : [])]
})
const rowAmount = (line: { allocated_amount: number }) => fmtMoney(line.allocated_amount)
</script>

<template>
  <section class="sales-customer-detail" :aria-label="title">
    <ReadBlock :reads="record" :label="title">
      <template v-if="doc">
        <p v-if="sourceOrigin" class="sales-customer-tags"><UiSourceTag :origin="sourceOrigin" /></p>
        <dl class="sales-customer-facts">
          <template v-for="[label, value] in facts" :key="label">
            <template v-if="value"><dt>{{ label }}</dt><dd>{{ value }}</dd></template>
          </template>
        </dl>
        <div v-if="order ? visibleOrderLines.length : doc.items?.length" class="sales-customer-scroll">
          <table v-if="order" class="sales-customer-table">
            <thead>
              <tr>
                <th>货品</th>
                <th>已发／订货</th>
                <th v-if="focusedPending">待发剩余</th>
                <th>交期</th>
                <th>客户订单行／交货批号</th>
                <th v-if="!focusingBatch">状态</th>
                <th v-if="hasOrderRate">单价</th>
                <th v-if="hasOrderAmount">金额</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="line in visibleOrderLines" :key="line.key" :class="{ 'is-selected': !focusingBatch && focusedOrderLine?.key === line.key }">
                <td>{{ itemLabel(line.item) || line.item.item_name || '—' }}</td>
                <td>{{ fmtNumber(line.shipped, 3) }} / {{ fmtNumber(line.planned, 3) }} {{ line.item.uom }}</td>
                <td v-if="focusedPending">{{ fmtNumber(line.remaining, 3) }} {{ line.item.uom }}</td>
                <td>{{ line.due || '未定' }}</td>
                <td>{{ [line.item.bizhub_customer_order_line, line.item.bizhub_customer_delivery_batch].filter(Boolean).join(' / ') || '—' }}</td>
                <td v-if="!focusingBatch"><UiTag :meaning="orderLineTag(line).meaning" quiet>{{ orderLineTag(line).label }}</UiTag></td>
                <td v-if="hasOrderRate">{{ fmtMoney(line.item.rate) }}</td>
                <td v-if="hasOrderAmount">{{ fmtMoney(line.item.amount) }}</td>
              </tr>
            </tbody>
          </table>
          <table v-else class="sales-customer-table">
            <thead><tr><th>货品</th><th>数量</th><th>单价</th><th>金额</th></tr></thead>
            <tbody>
              <tr v-for="item in doc.items" :key="item.name">
                <td>{{ item.item_name }}</td><td>{{ fmtNumber(item.qty, 3) }} {{ item.uom }}</td>
                <td>{{ fmtMoney(item.rate) }}</td><td>{{ fmtMoney(item.amount) }}</td>
              </tr>
            </tbody>
          </table>
        </div>
        <div v-if="order && focusedOrderLine && (doc.items?.length || 0) > 1" class="sales-customer-toolbar">
          <UiButton type="button" @click="showFullOrder = !showFullOrder">
            {{ showFullOrder ? '返回当前交货批次' : `查看整张原合同（共 ${doc.items.length} 批）` }}
          </UiButton>
        </div>
        <ReadBlock v-if="deliveryNames.length" :reads="fromDeliveries" label="发货明细" />
        <ReadBlock v-if="batchLines.length" :reads="batches" label="逐块明细">
          <h4>逐块明细</h4>
          <table class="sales-customer-table">
            <thead><tr><th>{{ OBJECT_PROFILE_LABELS.object }}</th><th>客户逐块发货编号</th><th>数量</th></tr></thead>
            <tbody>
              <tr v-for="(item, index) in batchLines" :key="index">
                <td>{{ item.batch_no ? batchNames.get(item.batch_no) || '—' : '—' }}</td><td>{{ item.bizhub_customer_shipment_no || '—' }}</td>
                <td>{{ fmtNumber(item.qty, 3) }} {{ item.uom }}</td>
              </tr>
            </tbody>
          </table>
        </ReadBlock>
        <div class="sales-customer-toolbar">
          <UiButton v-if="doc.return_against" type="button" @click="emit('open', { doctype, name: doc.return_against })">查看原单</UiButton>
          <UiButton v-for="(deliveryName, index) in deliveryNames" :key="deliveryName" type="button"
            @click="emit('open', { doctype: 'Delivery Note', name: deliveryName })">查看关联发货{{ deliveryNames.length > 1 ? ` ${index + 1}` : '' }}</UiButton>
          <UiButton v-if="writeReady && payment" type="button" @click="emit('write', { kind: 'relink', payment: name })">改挂收款</UiButton>
        </div>
        <ReadBlock v-if="links.length" :reads="related" label="关联销售单">
          <h4>已分配到销售单</h4>
          <ul>
            <li v-for="line in links" :key="line.reference_name">
              <UiButton type="button" @click="emit('open', { doctype: 'Sales Invoice', name: line.reference_name })">
                {{ relatedByName.get(line.reference_name) ? invoiceLabel(relatedByName.get(line.reference_name)!) : '查看关联销售单' }}
              </UiButton>
              {{ rowAmount(line) }}
              <UiButton v-if="writeReady && payment" type="button" @click="emit('write', { kind: 'unlink', payment: name, invoice: line.reference_name })">撤挂收款</UiButton>
            </li>
          </ul>
        </ReadBlock>
        <ReadBlock v-if="delivery" :reads="billedIn" label="关联销售单">
          <div v-if="callRows(billedIn.data).length" class="sales-customer-toolbar">
            <UiButton v-for="row in callRows(billedIn.data)" :key="row.name" type="button" @click="emit('open', { doctype: 'Sales Invoice', name: row.name })">{{ invoiceLabel(row) }}</UiButton>
          </div>
        </ReadBlock>
        <template v-if="sale">
          <ReadBlock :reads="receipts" label="关联收款">
            <ul v-if="callRows(receipts.data).length">
              <li v-for="row in callRows(receipts.data)" :key="row.name">
                <UiButton type="button" @click="emit('open', { doctype: 'Payment Entry', name: row.name })">{{ row.posting_date }} · 收款 {{ fmtMoney(row.paid_amount) }}</UiButton>
                <span v-for="line in row.references?.filter((item) => item.reference_name === name)" :key="line.reference_name"> 冲 {{ rowAmount(line) }}</span>
                <UiButton v-if="writeReady" type="button" @click="emit('write', { kind: 'unlink', payment: row.name, invoice: name })">撤挂收款</UiButton>
              </li>
            </ul>
          </ReadBlock>
          <ReadBlock :reads="vatLinks" label="关联增值税发票">
            <ul v-if="callRows(vatLinks.data).length">
              <li v-for="row in callRows(vatLinks.data)" :key="row.name">
                <UiButton type="button" @click="emit('open', { doctype: 'VAT Invoice', name: row.name })">{{ row.posting_date }} · 开票 {{ fmtMoney(row.grand_total) }}</UiButton>
              </li>
            </ul>
          </ReadBlock>
        </template>
        <p v-if="humanRemarks(doc.remarks)" class="sales-customer-note">{{ humanRemarks(doc.remarks) }}</p>
      </template>
      <p v-else-if="record.isFinished">这张单据不在当前客户名下。</p>
    </ReadBlock>
    <ErpnextOriginals v-if="doc" view="customer" :doctype="doctype" :name="name" :files="files" />
    <UiButton v-if="doc && (returned || doctype === 'ToDo')" to="/messages/attention?q=退货">退货审核</UiButton>
    <NativeDocEditPanel v-if="doc && doctype !== 'ToDo'" :doctype="doctype" :name="name" @saved="emit('saved')" />
  </section>
</template>
