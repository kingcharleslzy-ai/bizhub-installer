<script setup lang="ts">
import { computed, reactive } from 'vue'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { rankPurchaseCandidates, sayPurchase, usePurchaseCandidates, type VatInvoiceRow } from '../procurement'
import AllocationRows from './AllocationRows.vue'
import WritePanel from './WritePanel.vue'
import { positiveAllocations, type MoneyAction } from './gate'

const props = defineProps<{ vat: VatInvoiceRow }>()
const emit = defineEmits<{ close: []; saved: [] }>()
// 办事前现场核对：进项票只分到同供应商、同一本账的有效应付单，付清的也可挂。
const invoices = usePurchaseCandidates(() => props.vat.party || '', () => props.vat.company, 'vat')
const current = new Map((props.vat.allocations || []).filter((row) => row.reference_doctype === 'Purchase Invoice')
  .map((row) => [row.reference_name, Math.abs(row.allocated_amount)]))
const amounts = reactive<Record<string, number | string>>(Object.fromEntries(current))
const candidates = computed(() => {
  const byName = new Map((invoices.data || []).map((row) => [row.name, row]))
  return rankPurchaseCandidates([...new Set([...current.keys(), ...byName.keys()])].map((key) => {
    const invoice = byName.get(key)
    return { key, text: invoice ? sayPurchase(invoice) : '原来分到的一张采购应付单', current: current.get(key) }
  }), byName, { amount: props.vat.grand_total, date: props.vat.posting_date })
})
const allocations = computed(() => positiveAllocations(Object.entries(amounts), 'purchase_invoice'))
const total = computed(() => allocations.value.reduce((sum, row) => sum + row.amount, 0))
const problem = computed(() => {
  if (props.vat.invoice_status === '已作废') return '已作废的发票不能重新分配。'
  if (!props.vat.party) return '请先在后台补齐正式供应商。'
  if (Object.values(amounts).some((value) => Number(value) < 0)) return '撤挂请填零或留空。'
  if (!candidates.value.some((row) => Math.abs((Number(amounts[row.key]) || 0) - (row.current || 0)) > 0.004)) return '请填写要改的分配金额。'
  return ''
})
const action = computed<MoneyAction | null>(() => invoices.data && !invoices.error && !problem.value ? {
  method: 'procurement_money.set_vat_allocations', payload: { vat_invoice: props.vat.name, allocations: allocations.value },
} : null)
</script>

<template>
  <WritePanel title="分到采购应付单" :action="action" :problem="problem"
    :summary="action ? `改成分到 ${allocations.length} 张采购应付单，共 ${fmtAmount(total)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <p>价税合计 {{ fmtAmount(vat.grand_total) }} · 未分配 {{ fmtAmount(vat.unallocated_amount) }}</p>
    <ReadBlock v-if="vat.party" :reads="invoices" label="发票可分配的应付单">
      <p v-if="!candidates.length">没有可分配的采购应付单。</p>
      <AllocationRows v-else v-model="amounts" :candidates="candidates" />
    </ReadBlock>
  </WritePanel>
</template>
