<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { sayVatBusinessClassification, useVatDetailClassification, type VatClassifiedRow, type VatLedgerRow } from '@/erpnext/write/nativeDocOps'
import { useRouter } from 'vue-router'
import { openDesktopCrystal } from '@/adapters/businessCardNavigation'
import { computed, ref } from 'vue'
import { useCall, useDoc, useList, usePortalTarget } from 'frappe-ui'
import UiButton from '../components/ui/UiButton.vue'
import UiSourceTag from '../components/ui/UiSourceTag.vue'
import ReadBlock from './ReadBlock.vue'
import { useDocumentSourceOrigin } from './sourceOrigin'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import AmendSalesPriceForm from './write/AmendSalesPriceForm.vue'
import ReceiptForm from './write/ReceiptForm.vue'
import SalesCustomerWrite from '@/components/sales/SalesCustomerWrite.vue'
import { callRows, useSalesBatches, useDocumentsByChild, useDocumentsByName, type SalesDocType, type SalesDocument } from './sales'
import { humanRemarks, sayStatus, useScopedRead } from './documents'
import { batchLabel } from './inventory'
import { vatNumber } from './procurement'
import './sales-ledger.css'
import { formatDecimalMoney as money, fmtNumber, sayUom } from '@/utils/salesDisplay'
import { isWeightUnit, crystalIdOf } from './lineDetails'
import { writeReady } from './write/gate'

const props = defineProps<{ doctype: SalesDocType; name: string; vatSummary?: VatClassifiedRow }>()
const emit = defineEmits<{ saved: []; open: [doctype: SalesDocType, name: string] }>()
const doc = useDoc<SalesDocument>({ doctype: props.doctype, name: props.name })
const sourceOrigin = useDocumentSourceOrigin(() => doc.doc
  ? { doc: doc.doc as unknown as Record<string, unknown>, doctype: props.doctype }
  : null)
const invoice = props.doctype === 'Sales Invoice'
const mobileSale = invoice && usePortalTarget().value === '#mobile-overlay-root'
const amount = (value?: number | null) => value == null || !Number.isFinite(value) ? '待核对' : money(value)
const delivery = props.doctype === 'Delivery Note'
const payment = props.doctype === 'Payment Entry'
const vat = props.doctype === 'VAT Invoice'
const vatDoc = computed(() => vat ? doc.doc as (SalesDocument & Partial<VatLedgerRow>) | null : null)
const vatDetail = vat ? useVatDetailClassification('销项', () => vatDoc.value, () => props.vatSummary) : null
const customer = computed(() => doc.doc?.customer || doc.doc?.party || '')
const write = ref<'receipt' | 'relink' | 'unlink' | 'amend' | 'vat' | 'service'>()
const relatedPayment = ref('')
const unlinkSale = ref('')
const canWrite = computed(() => Boolean(writeReady.value && doc.doc && Number(doc.doc.docstatus) === 1))

const shipments = computed(() => [...new Set((doc.doc?.items || []).flatMap((item) => item.delivery_note ? [item.delivery_note] : []))])
const linked = computed(() => (payment ? doc.doc?.references : vat ? doc.doc?.allocations : [])?.filter((line) => line.reference_doctype === 'Sales Invoice') || [])
const saleNames = computed(() => [...new Set(linked.value.map((line) => line.reference_name))])
const deliveries = useScopedRead(() => shipments.value.join(','), () => shipments.value.length ? useDocumentsByName('Delivery Note', shipments.value) : undefined)
const targets = useScopedRead(() => saleNames.value.join(','), () => saleNames.value.length ? useDocumentsByName('Sales Invoice', saleNames.value) : undefined)
const batchLines = computed(() => {
  const own = doc.doc?.items || []
  const deliveryItems = new Set(own.map((item) => item.dn_detail).filter(Boolean))
  const linkedItems = (deliveries.value?.data || []).flatMap((row) => (row.items || []).filter((item) => deliveryItems.has(item.name)))
  return [...new Map([...own, ...linkedItems].flatMap((item) => item.batch_no ? [[item.batch_no, item] as const] : [])).values()]
})
const batchNames = computed(() => batchLines.value.flatMap((line) => line.batch_no ? [line.batch_no] : []))
const batches = useScopedRead(() => batchNames.value.join(','), () => batchNames.value.length ? useSalesBatches(batchNames.value) : undefined)
const batchLabels = computed(() => new Map(batches.value?.data?.map((batch) => [batch.name, batchLabel(batch)])))
const router = useRouter()
function showBatch(batch: string) {
  const crystal = batchLabels.value.get(batch) || batch
  openDesktopCrystal(router, { cardType: 'crystal', recordRef: crystal, defaultSection: 'sale' }, batch)
}

const paid = invoice ? useDocumentsByChild('Payment Entry', 'Payment Entry Reference', 'reference_name', props.name) : null
const taxes = invoice ? useDocumentsByChild('VAT Invoice', 'VAT Invoice Allocation', 'reference_name', props.name) : null
const billed = delivery ? useDocumentsByChild('Sales Invoice', 'Sales Invoice Item', 'delivery_note', props.name) : null
const returned = invoice || delivery || vat ? useList<SalesDocument>({
  doctype: props.doctype, fields: ['name', 'posting_date', 'grand_total'], filters: { docstatus: 1, return_against: props.name },
  limit: 100, cacheKey: ['desktop-sales-returned', props.doctype, props.name],
}) : null
const original = useScopedRead(() => doc.doc?.return_against || '', () => doc.doc?.return_against ? useDocumentsByName(props.doctype, [doc.doc.return_against]) : undefined)
const paidRows = computed(() => unique(callRows(paid?.data)))
const taxRows = computed(() => unique(callRows(taxes?.data)))
function unique(rows: SalesDocument[]) {
  return [...new Map(rows.map((row) => [row.name, row])).values()]
}
// 关联入口只列实发数量，逐行规格仍在原单。计重且有逐件编号时沿用台账的件数口径。
function shipmentCount(items: SalesDocument['items'] = []) {
  const totals = new Map<string, number>()
  for (const item of items) {
    const unit = sayUom(item.uom)
    const piece = isWeightUnit(unit) && crystalIdOf(item.batch_no)
    const key = piece ? '块' : unit
    totals.set(key, (totals.get(key) ?? 0) + (piece ? 1 : Number(item.qty)))
  }
  return [...totals].map(([unit, qty]) => `${fmtNumber(qty, 3, 'NaN')} ${unit}`.trim()).join('、')
}
function relatedAmount(lines: SalesDocument['references']) {
  return (lines || []).filter((line) => line.reference_name === props.name).reduce((amount, line) => amount + Number(line.allocated_amount), 0)
}
function openUnlink(pay: string, sale: string) {
  relatedPayment.value = pay
  unlinkSale.value = sale
  write.value = 'unlink'
}
function saved() {
  void doc.reload()
  void paid?.reload()
  void taxes?.reload()
  emit('saved')
}
// 办事前现场核对：改价会修订单据，直接看账号能不能作废这张单。
const mayAmend = invoice ? useCall<{ has_permission: boolean }, { doctype: string; docname: string; perm_type: string }>({
  url: '/api/v2/method/frappe.client.has_permission', method: 'GET',
  params: { doctype: props.doctype, docname: props.name, perm_type: 'cancel' },
  immediate: writeReady.value,
}) : null
const show = (value?: string) => value ? vatNumber(value) : value
</script>

<template>
  <div class="desktop-sales-detail sales-document">
    <ReceiptForm v-if="write === 'receipt' || write === 'relink' || write === 'unlink'" :key="write"
      :party="customer" :payment="write === 'receipt' ? undefined : relatedPayment" :unlink="write === 'unlink' ? unlinkSale : undefined"
      @close="write = undefined" @saved="saved" />
    <AmendSalesPriceForm v-else-if="write === 'amend'" :invoice="name" @close="write = undefined" @saved="saved" />
    <SalesCustomerWrite v-else-if="write === 'service'" :request="{ kind: 'serviceInvoice' }" :customer="customer" @close="write = undefined" @saved="saved" />
    <template v-else>
      <ReadBlock :reads="doc" label="单据详情">
        <template v-if="doc.doc">
          <p v-if="sourceOrigin" class="sales-source-tags"><UiSourceTag :origin="sourceOrigin" /></p>
          <dl>
            <dt>日期</dt><dd>{{ doc.doc.posting_date }}</dd>
            <dt>客户</dt><dd>{{ doc.doc.customer_name || doc.doc.party_name || '—' }}</dd>
            <template v-if="doc.doc.payer_entity"><dt>我方主体</dt><dd>{{ doc.doc.payer_entity }}</dd></template>
            <template v-if="!mobileSale">
              <dt>{{ payment ? '收款金额' : '价税合计' }}</dt><dd>{{ money(Number(payment ? doc.doc.paid_amount || 0 : doc.doc.grand_total)) }}</dd>
              <template v-if="invoice"><dt>未收金额</dt><dd>{{ money(Number(doc.doc.outstanding_amount || 0)) }}</dd></template>
            </template>
            <template v-if="payment">
              <dt>未挂金额</dt><dd>{{ money(Number(doc.doc.unallocated_amount || 0)) }}</dd>
              <template v-if="doc.doc.mode_of_payment"><dt>付款方式</dt><dd>{{ doc.doc.mode_of_payment }}</dd></template>
              <template v-if="doc.doc.reference_no"><dt>对方单号</dt><dd>{{ doc.doc.reference_no }}</dd></template>
            </template>
            <template v-if="vat">
              <dt>税票号</dt><dd>{{ show(doc.doc.invoice_no) || '无号票' }}</dd>
              <dt>税号</dt><dd>{{ doc.doc.party_tax_id || '—' }}</dd>
              <dt>票种及状态</dt><dd>{{ [doc.doc.invoice_type, doc.doc.invoice_status, doc.doc.is_return ? '红字票' : ''].filter(Boolean).join(' · ') || '—' }}</dd>
              <dt>挂接状态</dt><dd>{{ vatDetail?.classified.value?.matchLabel || '未挂接' }}</dd>
              <dt>业务标签</dt><dd>{{ sayVatBusinessClassification(vatDoc?.bizhub_business_classification) || '未标' }}</dd>
              <dt>不含税金额 / 税额</dt><dd>{{ money(Number(doc.doc.net_total || 0)) }} / {{ money(Number(doc.doc.tax_amount || 0)) }}</dd>
              <dt>已挂 / 未挂</dt><dd>{{ money(Number(doc.doc.allocated_total || 0)) }} / {{ money(Number(doc.doc.unallocated_amount || 0)) }}</dd>
              <template v-if="doc.doc.allocated_before_cutover"><dt>起算日前已分</dt><dd>{{ money(Number(doc.doc.allocated_before_cutover)) }}</dd></template>
            </template>
            <template v-if="doc.doc.po_no"><dt>客户订单号</dt><dd>{{ doc.doc.po_no }}</dd></template>
            <template v-if="doc.doc.lr_no"><dt>运单号</dt><dd>{{ doc.doc.lr_no }}</dd></template>
            <template v-if="doc.doc.lr_date"><dt>寄件日</dt><dd>{{ doc.doc.lr_date }}</dd></template>
            <template v-if="doc.doc.transporter_name"><dt>承运方</dt><dd>{{ doc.doc.transporter_name }}</dd></template>
            <template v-if="doc.doc.due_date"><dt>到期日</dt><dd>{{ doc.doc.due_date }}</dd></template>
            <template v-if="doc.doc.status"><dt>单据状态</dt><dd>{{ sayStatus(doc.doc.status) }}</dd></template>
            <template v-if="humanRemarks(doc.doc.remarks)"><dt>备注</dt><dd>{{ humanRemarks(doc.doc.remarks) }}</dd></template>
          </dl>
          <section v-if="doc.doc.items?.length">
            <h3>货品明细</h3>
            <table class="sales-lines">
              <thead><tr><th>货品及规格</th><th>数量</th><th>单价</th><th>金额</th></tr></thead>
              <tbody>
                <tr v-for="item in doc.doc.items" :key="item.name">
                  <td>{{ item.item_name }}<small v-if="humanRemarks(item.description) && humanRemarks(item.description) !== item.item_name">{{ humanRemarks(item.description) }}</small></td>
                  <td><span class="line-label">数量 </span>{{ fmtNumber(Number(item.qty), 3, 'NaN') }} {{ item.uom }}</td>
                  <td><span class="line-label">单价 </span>{{ item.rate == null ? '—' : money(Number(item.rate)) }}</td>
                  <td>{{ item.amount == null ? '—' : money(Number(item.amount)) }}</td>
                </tr>
              </tbody>
            </table>
          </section>
          <section v-if="mobileSale" class="m-sale">
            <dl>
              <dt>不含税金额</dt><dd>{{ amount(doc.doc.net_total) }}</dd>
              <dt>税额</dt><dd>{{ amount(doc.doc.total_taxes_and_charges) }}</dd>
              <dt>含税合计</dt><dd><strong>{{ amount(doc.doc.grand_total) }}</strong> {{ doc.doc.currency }}</dd>
              <template v-if="doc.doc.conversion_rate && doc.doc.conversion_rate !== 1">
                <dt>本位币税额</dt><dd>{{ amount(doc.doc.base_total_taxes_and_charges) }}</dd>
                <dt>本位币合计</dt><dd>{{ amount(doc.doc.base_grand_total) }}</dd>
              </template>
            </dl>
            <h3>收款与冲减</h3>
            <dl><dt>未收金额</dt><dd><strong>{{ amount(doc.doc.outstanding_amount) }}</strong> {{ doc.doc.currency }}</dd></dl>
          </section>
          <ReadBlock v-if="batches" :reads="batches" :label="'逐块' + OBJECT_PROFILE_LABELS.object">
            <section>
              <h3>逐块{{ OBJECT_PROFILE_LABELS.object }}</h3>
              <ul><li v-for="item in batchLines" :key="item.batch_no">
                <UiButton v-if="item.batch_no" @click="showBatch(item.batch_no)">{{ batchLabels.get(item.batch_no) || '查看批次' }}</UiButton>
                · {{ fmtNumber(Number(item.qty), 3, 'NaN') }} {{ item.uom }}
                <template v-if="item.bizhub_customer_shipment_no"> · 客户出货号 {{ item.bizhub_customer_shipment_no }}</template>
              </li></ul>
            </section>
          </ReadBlock>
          <div v-if="canWrite" class="desktop-sales-actions">
            <UiButton v-if="invoice && !doc.doc.is_return" :disabled="mayAmend?.data?.has_permission !== true" @click="write = 'amend'">改价</UiButton>
            <ReadBlock v-if="invoice && mayAmend && !doc.doc.is_return" :reads="mayAmend" label="改价权限">
              <span v-if="mayAmend.data && !mayAmend.data.has_permission" class="desktop-sales-note">当前账号没有作废和修订这张销售单的权限。</span>
            </ReadBlock>
            <UiButton v-if="invoice && customer && !doc.doc.is_return" @click="write = 'receipt'">补收款</UiButton>
            <UiButton v-if="invoice && customer && !doc.doc.is_return" @click="write = 'service'">补销售单（不出货）</UiButton>
            <span v-if="vat && !customer && vatDetail?.classified.value?.matchState !== 'exempt' && vatDetail?.classified.value?.matchState !== 'offset'" class="desktop-sales-note">这张票未关联正式客户，请核对开票资料。</span>
            <UiButton v-if="payment" @click="relatedPayment = name; write = 'relink'">换挂收款</UiButton>
            <NativeDocEditPanel :doctype="doctype" :name="name" @saved="updated => { vatDetail?.reloadAux(); saved(); if (updated !== name) emit('open', doctype, updated) }" />
          </div>
        </template>
      </ReadBlock>
      <ReadBlock v-if="deliveries" :reads="deliveries" label="发货">
        <section>
          <h3>发货</h3>
          <ul><li v-for="row in deliveries.data" :key="row.name"><UiButton class="shipment-link" variant="link" @click="emit('open', 'Delivery Note', row.name)">{{ row.posting_date }} · {{ shipmentCount(row.items) }}</UiButton></li></ul>
        </section>
      </ReadBlock>
      <ReadBlock v-if="billed" :reads="billed" label="相关销售单">
        <section v-if="callRows(billed.data).length">
          <h3>相关销售单</h3>
          <ul><li v-for="row in unique(callRows(billed.data))" :key="row.name"><UiButton class="shipment-link" variant="link" @click="emit('open', 'Sales Invoice', row.name)">{{ row.posting_date }} · {{ shipmentCount(row.items) }}</UiButton></li></ul>
        </section>
      </ReadBlock>
      <ReadBlock v-if="taxes" :reads="taxes" label="开票">
        <section>
          <h3>开票</h3>
          <ul v-if="taxRows.length"><li v-for="row in taxRows" :key="row.name"><UiButton variant="link" @click="emit('open', 'VAT Invoice', row.name)">{{ row.posting_date }} · {{ money(relatedAmount(row.allocations)) }}</UiButton></li></ul>
          <p v-else class="desktop-sales-note">暂无挂接发票</p>
        </section>
      </ReadBlock>
      <ReadBlock v-if="paid" :reads="paid" label="收款">
        <section>
          <h3>收款</h3>
          <ul v-if="paidRows.length">
            <li v-for="row in paidRows" :key="row.name">
              <UiButton variant="link" @click="emit('open', 'Payment Entry', row.name)">{{ row.posting_date }} · {{ money(relatedAmount(row.references)) }}</UiButton>
              <UiButton v-if="canWrite" @click="openUnlink(row.name, name)">撤挂</UiButton>
            </li>
          </ul>
          <p v-else class="desktop-sales-note">暂无挂接收款</p>
        </section>
      </ReadBlock>
      <ReadBlock v-if="targets" :reads="targets" label="已挂销售单">
        <section>
          <h3>已挂销售单</h3>
          <ul><li v-for="line in linked" :key="line.reference_name + ':' + line.allocated_amount">
            <UiButton variant="link" @click="emit('open', 'Sales Invoice', line.reference_name)">
              {{ targets.data?.find(row => row.name === line.reference_name)?.posting_date || '销售单' }} · {{ money(Number(line.allocated_amount)) }}
            </UiButton>
            <UiButton v-if="payment && canWrite" @click="openUnlink(name, line.reference_name)">撤挂</UiButton>
          </li></ul>
        </section>
      </ReadBlock>
      <ReadBlock v-if="original" :reads="original" label="退货原单">
        <section v-if="original.data?.length">
          <h3>{{ vat ? '原票' : '退货原单' }}</h3>
          <UiButton v-for="row in original.data" :key="row.name" variant="link" @click="emit('open', doctype, row.name)">{{ row.posting_date }} · {{ money(Number(row.grand_total)) }}</UiButton>
        </section>
      </ReadBlock>
      <ReadBlock v-if="returned" :reads="returned" :label="vat ? '关联红字票' : '退货'">
        <section v-if="returned.data?.length">
          <h3>{{ vat ? '关联红字票' : '退货' }}</h3>
          <UiButton v-for="row in returned.data" :key="row.name" variant="link" @click="emit('open', doctype, row.name)">{{ row.posting_date }} · {{ money(Number(row.grand_total)) }}</UiButton>
        </section>
      </ReadBlock>
      <ErpnextOriginals view="sales" :doctype="doctype" :name="name" />
    </template>
  </div>
</template>

<style scoped>
.sales-document { container: sales-document / inline-size; min-width: 0; grid-template-columns: minmax(0, 1fr); overflow-wrap: anywhere; }
.sales-source-tags { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-1); margin: 0 0 var(--ds-space-2); }
.sales-document .shipment-link { max-width: 100%; white-space: normal; text-align: start; }
.sales-lines :is(th, td):not(:first-child) { text-align: right; }
.line-label { display: none; }
@container sales-document (max-width: 500px) {
  .sales-lines, .sales-lines tbody { display: block; min-width: 0; }
  .sales-lines thead { position: absolute; width: 1px; height: 1px; clip-path: inset(50%); overflow: hidden; }
  .sales-lines tr {
    display: grid;
    grid-template-columns: minmax(0, 1fr) fit-content(55%);
    gap: var(--ds-space-1) var(--ds-space-2);
    padding: var(--ds-space-3) 0;
    border-bottom: 1px solid var(--ds-line);
  }
  .sales-lines tr td { min-width: 0; padding: 0; border: 0; }
  .sales-lines td:last-child { grid-area: 1 / 2; font-weight: var(--ds-weight-medium); }
  .sales-lines td:nth-child(2), .sales-lines td:nth-child(3) { color: var(--ds-secondary); }
  .sales-lines tr td:nth-child(2) { text-align: left; }
  .line-label { display: inline; }
  .sales-document .shipment-link { min-height: 44px; }
}
.sales-document .m-sale dl { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 12px; align-items: baseline; }
.sales-document .m-sale dd { text-align: right; font-variant-numeric: tabular-nums; }
.m-sale strong { font-size: var(--ds-fs-title); color: var(--m-title); }
.sales-document .m-sale h3 { margin: 18px 0 10px; }
@container sales-document (max-width: 17rem) {
  .sales-document .m-sale dl { grid-template-columns: 1fr; gap: 4px; }
  .sales-document .m-sale dd { text-align: left; }
}
</style>
