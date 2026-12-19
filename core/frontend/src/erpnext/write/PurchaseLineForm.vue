<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref, useId } from 'vue'
import { useList } from 'frappe-ui'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { useSuppliers, type PaymentRow } from '../procurement'
import { siteToday } from '@/erpnext/documents'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'

const props = defineProps<{ supplier?: string; payment?: PaymentRow }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const supplier = ref(props.payment?.party || props.supplier || '')
const suppliers = props.payment ? null : useSuppliers('fresh', () => supplier.value)
interface Item { name: string; item_name: string; stock_uom: string }
const selected = ref<Item>()
const search = ref('')
const qty = ref<number | string>(1)
const unit = ref('')
const unitListId = useId()
const units = computed(() => new Set([selected.value?.stock_uom, '片', '块', '克', '条', '件', '支', '套', '千克', '项'].filter(Boolean)))
const amount = ref<number | string>('')
const unpriced = ref(false)
const date = ref(siteToday())
const billDate = ref('')
const receivedDate = ref('')
const allocated = ref<number | string>('')

// 办事前现场核对：货品名单与默认单位取 ERPNext 当前值。
const items = useList<Item>({
  doctype: 'Item',
  fields: ['name', 'item_name', 'stock_uom'],
  filters: () => ({ disabled: 0, is_purchase_item: 1, name: ['not like', 'BH-N-%'], item_name: ['like', search.value.trim()] }),
  orderBy: 'item_name asc',
  limit: 50,
})
const itemOptions = computed(() => {
  const rows = items.data || []
  return selected.value && !rows.some((row) => row.name === selected.value?.name) ? [selected.value, ...rows] : rows
})
function choose(name: string) {
  selected.value = itemOptions.value.find((item) => item.name === name)
  unit.value = selected.value?.stock_uom || ''
}
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => ({
  supplier: !supplier.value ? '请选择供应商。' : '',
  item: !selected.value ? '请选择货品。' : '',
  qty: !(Number(qty.value) > 0) ? '数量要大于零。' : '',
  unit: !unit.value.trim() ? '请填写单位。' : '',
  amount: !unpriced.value && (amount.value === '' || !Number.isFinite(Number(amount.value)) || Number(amount.value) < 0) ? '请填金额，或勾选金额未定。' : '',
  date: !date.value ? '请填写采购日期。' : '',
  allocated: props.payment && !(Number(allocated.value) > 0) ? '请填写这笔付款要挂上的金额。' : '',
}))
const action = computed<MoneyAction | null>(() => selected.value && !guard.invalid ? {
  method: 'procurement_money.put_purchase_lines',
  payload: { lines: [{
    supplier: supplier.value, item_code: selected.value.name, item_name: selected.value.item_name,
    qty: Number(qty.value), uom: unit.value.trim(), amount: unpriced.value ? null : Number(amount.value),
    posting_date: date.value,
    ...(billDate.value ? { bill_date: billDate.value } : {}),
    ...(receivedDate.value ? { received: { date: receivedDate.value } } : {}),
    ...(props.payment ? { pay_from: [{ payment_entry: props.payment.name, amount: Number(allocated.value) }] } : {}),
  }] },
} : null)
</script>

<template>
  <WritePanel :title="payment ? '补采购并挂付款' : '补记采购行'" :action="action" :guard="guard"
    :summary="action ? `${date} · ${selected?.item_name} × ${qty} ${unit} · ${unpriced ? '金额未定' : fmtAmount(amount)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <strong v-if="payment">{{ payment.party_name }}</strong>
    <ReadBlock v-else-if="suppliers" :reads="suppliers" label="供应商">
      <label>供应商 <select v-model="supplier" v-bind="guard.bind('supplier')"><option value="">请选择</option>
        <option v-for="row in suppliers.data" :key="row.name" :value="row.name">{{ row.supplier_name }}</option>
      </select><FieldError :guard="guard" name="supplier" /></label>
      <label v-if="suppliers.hasDormant" class="purchase-check"><input v-model="suppliers.showDormant" type="checkbox"> 包含近两年无交易的供应商</label>
    </ReadBlock>
    <label>搜索货品 <input v-model="search" type="search"></label>
    <ReadBlock :reads="items" label="采购货品">
      <label>货品 <select :value="selected?.name || ''" v-bind="guard.bind('item')" @change="choose(($event.target as HTMLSelectElement).value)">
        <option value="">请选择</option>
        <option v-for="row in itemOptions" :key="row.name" :value="row.name">{{ row.item_name }}</option>
      </select><FieldError :guard="guard" name="item" /></label>
    </ReadBlock>
    <div class="purchase-fields">
      <label>数量 <input v-model.number="qty" v-clamp="{ min: 0 }" type="number" min="0" step="any" v-bind="guard.bind('qty')"><FieldError :guard="guard" name="qty" /></label>
      <label>单位 <input v-model="unit" :list="unitListId" v-bind="guard.bind('unit')"><FieldError :guard="guard" name="unit" /></label>
      <datalist :id="unitListId"><option v-for="u in units" :key="u" :value="u" /></datalist>
      <label>金额 <input v-model.number="amount" v-clamp="{ min: 0 }" type="number" min="0" step="0.01" :disabled="unpriced" v-bind="guard.bind('amount')"><FieldError :guard="guard" name="amount" /></label>
      <label v-if="!payment" class="purchase-check"><input v-model="unpriced" type="checkbox"> 金额未定</label>
      <label>采购日期 <UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
      <label>开票日 <UiDateField v-model="billDate" /></label>
      <label>到货日 <UiDateField v-model="receivedDate" /></label>
      <label v-if="payment">挂上金额（未分配 {{ fmtAmount(payment.unallocated_amount) }}）
        <input v-model.number="allocated" v-clamp="{ min: 0, max: payment.unallocated_amount }" type="number" min="0" step="0.01" :max="payment.unallocated_amount" v-bind="guard.bind('allocated')">
        <FieldError :guard="guard" name="allocated" />
      </label>
    </div>
  </WritePanel>
</template>
