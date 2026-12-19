<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive, ref, watch } from 'vue'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { sayPurchase, useLedgerDoc, type PurchaseDocType, type PurchaseRow } from '../procurement'
import { siteToday } from '@/erpnext/documents'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'

const props = defineProps<{ name: string; doctype: PurchaseDocType; pricing?: boolean }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const order = props.doctype === 'Purchase Order'
// 办事前现场核对：按原单当前的行名、数量和单价填表。
const doc = useLedgerDoc<PurchaseRow>(props.doctype, props.name)
const rows = reactive<Record<string, { qty: number | string; rate: number | string }>>({})
const date = ref('')
const billDate = ref('')
const originalDate = computed(() => order ? doc.doc?.transaction_date : doc.doc?.posting_date)
watch(() => doc.doc, (loaded) => {
  if (!loaded || doc.error) return
  date.value = props.pricing ? siteToday() : originalDate.value || ''
  billDate.value = props.pricing ? '' : loaded.bill_date || ''
  for (const item of loaded.items) rows[item.name] = { qty: item.qty, rate: props.pricing ? '' : item.rate }
}, { immediate: true })

// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => !doc.doc ? {} : ({
  date: !date.value ? '请填写日期。' : '',
  billDate: !order && doc.doc.bill_date && !billDate.value ? '请填写改后的开票日。' : '',
  ...Object.fromEntries(Object.entries(rows).flatMap(([name, row]) => [
    [`qty:${name}`, !props.pricing && !(Number(row.qty) > 0) ? '数量要大于零。' : ''],
    [`rate:${name}`, row.rate === '' || !Number.isFinite(Number(row.rate)) || Number(row.rate) < 0 ? '请填写有效单价。' : ''],
  ])),
}))
const problem = computed(() => guard.invalid ? '' : action.value || !doc.doc ? '' : '没有改动：改单价、数量或日期后再预览。')
const items = computed(() => (doc.doc?.items || []).flatMap((item) => {
  const row = rows[item.name]
  if (!row) return []
  const qty = Number(row.qty)
  const rate = Number(row.rate)
  const changes = { ...(!props.pricing && qty !== Number(item.qty) ? { qty } : {}),
    ...(props.pricing || rate !== Number(item.rate) ? { rate } : {}) }
  return Object.keys(changes).length ? [{ row: item.name, ...changes }] : []
}))
const action = computed<MoneyAction | null>(() => {
  if (!doc.doc || !doc.isFinished || doc.error || guard.invalid) return null
  const posting = date.value !== originalDate.value || props.pricing
  const bill = Boolean(billDate.value) && (billDate.value !== doc.doc.bill_date || props.pricing)
  if (!items.value.length && !posting && !bill) return null
  return {
    method: props.pricing ? 'procurement_money.price_order' : 'procurement_money.amend_purchase',
    payload: {
      [order ? 'purchase_order' : 'purchase_invoice']: props.name,
      items: items.value,
      ...(posting ? { posting_date: date.value } : {}),
      ...(bill ? { bill_date: billDate.value } : {}),
    },
  }
})
</script>

<template>
  <WritePanel :title="pricing ? '订单定价' : '改单价、数量或日期'" :action="action" :problem="problem" :guard="guard" :ready="Boolean(doc.doc && doc.isFinished && !doc.error)"
    :summary="doc.doc ? sayPurchase(doc.doc) : ''" @close="emit('close')" @saved="emit('saved')">
    <ReadBlock :reads="{ ...doc, data: doc.doc }" label="采购单">
      <div class="purchase-fields">
        <label>{{ order && !pricing ? '采购日期' : '记账日期' }} <UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
        <label v-if="!order || pricing">开票日 <UiDateField v-model="billDate" v-bind="guard.bind('billDate')" /><FieldError :guard="guard" name="billDate" /></label>
      </div>
      <template v-for="item in doc.doc?.items || []" :key="item.name">
        <div v-if="rows[item.name]" class="purchase-fields">
          <strong>{{ item.item_name }}</strong><span>原单价 {{ fmtAmount(item.rate) }}</span>
          <label v-if="!pricing">数量（{{ item.uom }}） <input v-model.number="rows[item.name]!.qty" v-clamp="{ min: 0 }" type="number" min="0" step="any" v-bind="guard.bind(`qty:${item.name}`)">
            <FieldError :guard="guard" :name="`qty:${item.name}`" /></label>
          <label>单价 <input v-model.number="rows[item.name]!.rate" v-clamp="{ min: 0 }" type="number" min="0" step="any" v-bind="guard.bind(`rate:${item.name}`)">
            <FieldError :guard="guard" :name="`rate:${item.name}`" /></label>
        </div>
      </template>
    </ReadBlock>
  </WritePanel>
</template>
