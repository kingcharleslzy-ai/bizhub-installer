<script setup lang="ts">
import UiButton from '@/components/ui/UiButton.vue'
import { computed, reactive, watch } from 'vue'
import { useDoc, useList } from 'frappe-ui'
import ReadBlock from '../ReadBlock.vue'
import { company, goods, invoiceLabel, useSalesInvoiceCandidates, type SalesDocument } from '../sales'
import { fmtMoney, formatDecimalMoney as money, sumAmount } from '@/utils/salesDisplay'
import AllocationRows, { overRoom } from './AllocationRows.vue'
import WritePanel from './WritePanel.vue'
import { allocationFields, vatNumber } from '../procurement'
import { positiveAllocations, salesInvoiceAmounts, type MoneyAction } from './gate'

const props = defineProps<{ name: string; customer: string; fromSale?: boolean; view?: 'customer'; vat?: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const customerView = props.view === 'customer'
// 办事前现场核对：读完整分配和客户现在的单据。每次只交一张票的整份分配。
const doc = customerView ? null : useDoc<SalesDocument>({ doctype: props.fromSale ? 'Sales Invoice' : 'VAT Invoice', name: props.name })
const invoiceList = customerView ? useList<SalesDocument>({
  doctype: 'Sales Invoice',
  fields: ['name', 'posting_date', 'grand_total', 'is_return', { items: ['item_name'] }],
  filters: { name: props.name, customer: props.customer, company: company(), docstatus: 1 },
  limit: 1,
}) : null
const invoice = computed(() => invoiceList?.data?.[0])
const sales = customerView || props.fromSale ? null : useSalesInvoiceCandidates(props.customer)
const vats = customerView || props.fromSale ? useList<SalesDocument>({
  doctype: 'VAT Invoice',
  fields: ['name', 'invoice_no', 'posting_date', 'grand_total', ...(customerView ? ['allocated_total'] : []), 'unallocated_amount',
    ...(customerView ? ['is_return', 'invoice_status'] : []), { allocations: allocationFields }],
  filters: customerView
    ? { direction: '销项', party: props.customer, company: company(), docstatus: 1,
      invoice_status: ['not in', ['已作废', '已红冲-全额']] }
    : { docstatus: 1, direction: '销项', company: company(), party: props.customer },
  orderBy: 'posting_date desc', limit: customerView ? 2000 : 500,
}) : null

const allocations = (vat: SalesDocument) => salesInvoiceAmounts(vat.allocations, customerView ? Number : (amount) => Math.abs(Number(amount)))
const onThis = (vat: SalesDocument) => allocations(vat).get(props.name) || 0
const current = computed(() => {
  if (vats) return new Map((vats.data || []).map((vat) => [vat.name, Math.abs(onThis(vat))]))
  return doc?.doc ? allocations(doc.doc) : new Map<string, number>()
})
const amounts = reactive<Record<string, number | string>>({})
watch(current, (rows) => {
  for (const [name, amount] of rows) if (!customerView || amount) amounts[name] = amount
}, { immediate: true })

const candidates = computed(() => vats
  ? (vats.data || []).filter((vat) => (!customerView || !props.vat || vat.name === props.vat)
    && (Math.abs(Number(vat.unallocated_amount || 0)) > 0 || Boolean(current.value.get(vat.name))))
    .map((vat) => ({
      key: vat.name,
      text: customerView
        ? `${vat.posting_date} · ${vat.invoice_no ? vatNumber(vat.invoice_no) : '增值税发票'} · 价税合计 ${fmtMoney(vat.grand_total)} · 已分配 ${fmtMoney(vat.allocated_total)}`
        : `${vat.posting_date} · ${vatNumber(vat.invoice_no)}`,
      room: customerView ? Math.abs(Number(vat.unallocated_amount || 0) + onThis(vat))
        : Math.abs(Number(vat.unallocated_amount)) + (current.value.get(vat.name) || 0),
      current: current.value.get(vat.name),
    }))
  : (sales?.data || []).filter((sale) => Boolean(sale.is_return) === Boolean(doc?.doc?.is_return) || current.value.has(sale.name))
    .map((sale) => ({ key: sale.name, text: `${sale.posting_date} · ${goods(sale.items)}` })))
const changes = computed(() => Object.entries(amounts)
  .map(([key, amount]) => [key, customerView ? Number(amount) || 0 : Number(amount || 0)] as const)
  .filter(([key, amount]) => (!customerView || candidates.value.some((candidate) => candidate.key === key))
    && Math.abs(amount - (current.value.get(key) || 0)) > 0.004))
const problem = computed(() => {
  if (!customerView) return props.fromSale && changes.value.length > 1 ? '一次只改一张增值税发票。' : ''
  if (!invoice.value || !vats?.data) return ''
  if (candidates.value.some((candidate) => Number(amounts[candidate.key]) < 0)) return '分配金额请填正数，撤挂填 0。'
  // 按分求和并配合 0.004 分位容差比较，避免浮点 0.1 + 0.2 > 0.3 误拦（#4132，同 SupplierAllocationForm.vue）。
  const total = sumAmount(vats.data.map((vat) => Math.sign(Number(vat.grand_total)) * (Number(amounts[vat.name]) || 0)))
  if (Math.abs(total) > Math.abs(Number(invoice.value.grand_total)) + 0.004) return '挂接金额超过这张销售单的金额。'
  return overRoom(candidates.value, amounts, '最多能分')
    || (changes.value.length > 1 ? '一次只改一张增值税发票。' : changes.value.length ? '' : '没有改动。')
})
const action = computed<MoneyAction | null>(() => {
  if (customerView) {
    if (!invoice.value || invoiceList?.error || vats?.error || changes.value.length !== 1 || vats?.hasNextPage) return null
  } else if (problem.value || !changes.value.length || !doc?.isFinished || doc.error || !doc.doc) return null
  const vat = vats ? vats.data?.find((row) => row.name === changes.value[0]?.[0]) : doc?.doc
  if (!vat || (sales && (!sales.data || sales.error)) || vats?.error) return null
  const rows = allocations(vat)
  for (const [key, amount] of changes.value) rows.set(vats ? props.name : key, amount)
  if (customerView && !rows.get(props.name)) rows.delete(props.name)
  return { method: 'sales_money.set_vat_allocations', payload: {
    vat_invoice: vat.name,
    allocations: customerView
      ? [...rows].map(([sales_invoice, amount]) => ({ sales_invoice, amount: Math.abs(amount) }))
      : positiveAllocations(rows, 'sales_invoice'),
  } }
})
</script>

<template>
  <WritePanel :view="customerView ? 'customer' : 'sales'" title="挂接或撤挂增值税发票" :action="action"
    :summary="customerView ? (invoice && invoiceLabel(invoice)) : '填入要挂接的金额。把已有挂接改成 0 可撤下那一笔。'"
    :problem="problem" @close="emit('close')" @saved="emit('saved')">
    <ReadBlock v-if="customerView" :reads="[invoiceList!, vats!]" label="销售单和可挂接的发票">
      <p v-if="!invoice">找不到这张已提交的销售单。</p>
      <UiButton v-else-if="vats?.hasNextPage" :disabled="vats.loading" @click="vats.next()">加载更多发票</UiButton>
      <AllocationRows v-else-if="candidates.length" view="customer" v-model="amounts" :candidates="candidates" room-label="最多能分" />
      <p v-else>没有可分配给这张销售单的发票。</p>
    </ReadBlock>
    <ReadBlock v-else :reads="[doc!, (vats || sales)!]" :label="fromSale ? '发票候选' : '销售单候选'">
      <p v-if="!fromSale && doc?.doc">价税合计 {{ money(doc.doc.grand_total) }} · 未挂接 {{ money(Number(doc.doc.unallocated_amount || 0)) }}</p>
      <AllocationRows view="sales" v-model="amounts" :candidates="candidates" :room-label="fromSale ? '最多能分' : undefined" :target-label="fromSale ? '销项发票' : '销售单'" />
      <p v-if="!candidates.length">没有可选单据。</p>
    </ReadBlock>
  </WritePanel>
</template>
