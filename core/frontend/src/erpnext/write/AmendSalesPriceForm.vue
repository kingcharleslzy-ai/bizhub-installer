<script setup lang="ts">
import { computed, reactive, ref, watch } from 'vue'
import { useDoc } from 'frappe-ui'
import ReadBlock from '../ReadBlock.vue'
import { type SalesDocument } from '../sales'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'

const props = defineProps<{ invoice: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
// 办事前现场核对：按销售单当前明细和估价标记填表。
const invoice = useDoc<SalesDocument>({ doctype: 'Sales Invoice', name: props.invoice })
const rows = reactive<Record<string, { qty: number | string; rate: number | string }>>({})
const estimated = ref(false)
watch(() => invoice.doc, (doc) => {
  if (!doc) return
  estimated.value = Boolean(doc.bizhub_estimated)
  for (const item of doc.items || []) rows[item.name] = { qty: item.qty, rate: item.rate ?? 0 }
}, { immediate: true })
const method = 'sales_money.amend_sales_invoice'
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => Object.fromEntries((invoice.doc?.items || []).flatMap((item) => {
  const row = rows[item.name]
  if (!row) return []
  return [[`qty:${item.name}`, Number(row.qty) <= 0 || row.qty === '' ? '合格数量要大于 0。' : ''],
    [`rate:${item.name}`, row.rate === '' || Number(row.rate) < 0 ? '请填写单价。' : '']]
})))
const ready = computed(() => Boolean(invoice.isFinished && !invoice.error && invoice.doc))
const action = computed<MoneyAction | null>(() => {
  if (!invoice.isFinished || invoice.error || !invoice.doc) return null
  const lines = invoice.doc.items || []
  if (guard.invalid || lines.some((item) => !rows[item.name])) return null
  const items = lines.flatMap((item) => {
    const row = rows[item.name]
    if (!row) return []
    const qty = Number(row.qty)
    const rate = Number(row.rate)
    const qtyChanged = Math.abs(qty - Number(item.qty)) > 0.0005
    const rateChanged = Math.abs(rate - Number(item.rate)) > 0.005
    return qtyChanged || rateChanged ? [{
      sales_invoice_item: item.name, ...(qtyChanged ? { qty } : {}), ...(rateChanged ? { rate } : {}),
    }] : []
  })
  const estimateChanged = estimated.value !== Boolean(invoice.doc.bizhub_estimated)
  return items.length || estimateChanged ? { method, payload: {
    sales_invoice: props.invoice, items, ...(estimateChanged ? { estimated: estimated.value } : {}),
  } } : null
})
</script>

<template>
  <WritePanel view="sales" :action="action" summary="改价会修订销售单。已挂的收款和发票随新单回挂。" :guard="guard" :ready="ready"
    @close="emit('close')" @saved="emit('saved')">
    <ReadBlock :reads="invoice" label="改价前的销售单">
      <section v-for="item in invoice.doc?.items" :key="item.name">
        <strong>{{ item.item_name }}</strong>
        <template v-if="rows[item.name]">
          <label>合格数量（{{ item.uom }}）<input v-model="rows[item.name]!.qty" v-clamp="{ min: 0 }" type="number" min="0" step="any" v-bind="guard.bind(`qty:${item.name}`)" />
            <FieldError :guard="guard" :name="`qty:${item.name}`" /></label>
          <label>单价<input v-model="rows[item.name]!.rate" v-clamp="{ min: 0 }" type="number" min="0" step="any" v-bind="guard.bind(`rate:${item.name}`)" />
            <FieldError :guard="guard" :name="`rate:${item.name}`" /></label>
        </template>
      </section>
      <label><span><input v-model="estimated" type="checkbox" /> 估价</span></label>
    </ReadBlock>
  </WritePanel>
</template>
