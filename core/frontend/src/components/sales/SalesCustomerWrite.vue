<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, onMounted, ref, watch } from 'vue'
import { useCall, useList } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import { fmtMoney, sumAmount } from '@/utils/salesDisplay'
import ReceiptForm from '@/erpnext/write/ReceiptForm.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import { company, useCustomers, type SalesDocument, type SalesItem } from '@/erpnext/sales'
import WritePanel from '@/erpnext/write/WritePanel.vue'
import type { MoneyAction, WriteRequest } from '@/erpnext/write/gate'
import { errorText, readDoc } from '@/erpnext/write/nativeDocOps'
import AdvanceOffsetSwitch from '@/erpnext/write/AdvanceOffsetSwitch.vue'
import { useAdvancePayments } from '@/erpnext/customerDebt'
import FieldError from '@/components/ui/FieldError.vue'
import { useFormGuard, vClamp } from '@/utils/formGuard'

const props = withDefaults(defineProps<{
  request?: WriteRequest; customer?: string; customerName?: string; initialCustomer?: string
}>(), { customer: '', customerName: '' })
const emit = defineEmits<{ saved: [name?: string]; busy: [value: boolean]; close: [] }>()
const events = { close: () => emit('close'), saved: () => emit('saved') }
// 记收款：这家客户账上还有没分配完的收款时，抽屉顶上可以改成“用已有未分配收款抵扣”，选一笔去冲欠款单。
// 办事前现场核对：打开时重读一次真实余额（按付款台账，日记账冲掉的不算）。
const advances = props.request?.kind === 'receipt' ? useAdvancePayments(() => props.customer) : null
onMounted(() => { void advances?.reload() })
const receiptMode = ref<'new' | 'offset'>('new')
const offsetPayment = ref('')
const offsetAdvance = computed(() => receiptMode.value === 'offset'
  ? advances?.data?.find((row) => row.name === offsetPayment.value) : undefined)
const service = props.request?.kind === 'serviceInvoice'
const customerView = service && !!props.customerName
const entity = ref('')
const entities = !service ? null : customerView ? useList<{ payer_entity: string; name?: string }>({
  doctype: 'Sales Invoice', fields: ['payer_entity', { COUNT: 'name', as: 'n' }],
  filters: { company: company(), docstatus: 1, payer_entity: ['is', 'set'] }, groupBy: 'payer_entity', orderBy: 'n desc', limit: 50,
}) : useList<{ name: string; payer_entity?: string }>({ doctype: 'Payer Entity', fields: ['name'], orderBy: 'name asc', limit: 100 })
const party = ref(service ? props.customer : props.initialCustomer || '')
const customers = props.request ? null : useCustomers('fresh')
const showDormant = ref(false)
const parties = computed(() => customers?.records?.filter(row => row.active || showDormant.value || row.customer.name === party.value))
const date = ref(siteToday())
const orderNote = ref('')
const mode = ref<'delivery' | 'service'>(service ? 'service' : 'delivery')
const delivery = ref('')
const cashPayment = ref(false)
const submitted = ref('')
const verifying = ref(false)
const verifyError = ref('')

// 办事前现场核对：读取所选客户是否现结，现结客户默认勾选当单登记现金已收款（可手动取消）。
const selectedCustomer = useScopedRead(() => (!props.request && party.value ? party.value : ''), () =>
  !props.request && party.value ? useList<{ name: string; bizhub_cash_settlement?: number }>({
    doctype: 'Customer', fields: ['name', 'bizhub_cash_settlement'], filters: { name: party.value }, limit: 1,
  }) : undefined)
const isCashCustomer = computed(() => Number(selectedCustomer.value?.data?.[0]?.bizhub_cash_settlement || 0) === 1)
watch([party, isCashCustomer], ([customer, isCash], [prevCustomer]) => {
  if (customer !== prevCustomer) cashPayment.value = isCash
  else if (isCash) cashPayment.value = true
}, { immediate: true })

interface Line {
  key: string; item: string; label: string; batch?: string; unit: string
  available?: number; qty: number | string; rate: number | string
}
const rows = ref<Line[]>([])
watch(party, () => { delivery.value = ''; rows.value = []; orderNote.value = '' })
watch(mode, () => { delivery.value = ''; rows.value = [] })

// 办事前现场核对：实物从本客户尚未记完销售单的发货行开，剩余可记数量取 ERPNext 原生制单结果。
const deliveries = useScopedRead(() => JSON.stringify([party.value, mode.value]), () =>
  party.value && mode.value === 'delivery' ? useList<SalesDocument>({
    doctype: 'Delivery Note', fields: ['name', 'posting_date', 'po_no', { items: ['name', 'item_name', 'batch_no'] }],
    filters: { company: company(), customer: party.value, docstatus: 1, is_return: 0, status: ['!=', 'Closed'], per_billed: ['<', 100] },
    orderBy: 'posting_date desc, name desc', limit: 50,
  }) : undefined)
const note = computed(() => deliveries.value?.data?.find(doc => doc.name === delivery.value))
const mapped = useScopedRead(() => note.value?.name || '', () => note.value ? useCall<SalesDocument, { source_name: string }>({
  url: '/api/v2/method/erpnext.stock.doctype.delivery_note.delivery_note.make_sales_invoice',
  params: { source_name: note.value.name }, method: 'POST',
}) : undefined)
const services = useScopedRead(() => mode.value, () => mode.value === 'service' ? useList<{name: string; item_name: string; stock_uom: string}>({
  doctype: 'Item', fields: ['name', 'item_name', 'stock_uom'], filters: { disabled: 0, is_stock_item: 0, is_sales_item: 1, ...(service && { is_purchase_item: 0 }) },
  orderBy: 'item_name asc, name asc', limit: 100,
}) : undefined)
function deliveryLabel(doc: SalesDocument) {
  return [doc.posting_date, doc.po_no, doc.items?.[0]?.item_name, doc.items?.length > 1 ? `等 ${doc.items.length} 行` : ''].filter(Boolean).join(' · ')
}
function itemOption(line: SalesItem): Line {
  const source = note.value?.items.find(item => item.name === line.dn_detail)
  return { key: line.dn_detail!, item: line.item_code, label: line.item_name || line.item_code, batch: source?.batch_no || line.batch_no,
    unit: line.uom, available: line.qty, qty: line.qty, rate: line.rate ?? '' }
}
const choices = computed<Line[]>(() => mode.value === 'delivery'
  ? (mapped.value?.data?.items || []).filter(line => line.dn_detail && line.qty > 0).map(itemOption)
  : (services.value?.data || []).map(item => ({ key: item.name, item: item.name, label: item.item_name || item.name, unit: item.stock_uom, qty: 1, rate: '' })))
function add(event: Event) {
  const select = event.target as HTMLSelectElement
  const line = choices.value.find(choice => choice.key === select.value)
  if (service && line) rows.value = [{ ...line }]
  else if (line && !rows.value.some(row => row.key === line.key)) rows.value.push({ ...line })
  select.value = ''
}
function amount(row: Line) { return Math.round(Number(row.qty) * Number(row.rate) * 100) / 100 }
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
function qtyError(row: Line) {
  const qty = Number(row.qty)
  if (row.qty === '' || !Number.isFinite(qty) || qty <= 0) return '数量要大于 0。'
  if (service && !Number.isInteger(qty)) return '数量写整数，一般记 1。'
  if (row.available !== undefined && qty > row.available) return `这张发货单剩余只能记 ${row.available} ${row.unit}。`
  return ''
}
function rateError(row: Line) {
  if (row.rate === '' || !Number.isFinite(Number(row.rate)) || Number(row.rate) < 0) return '请填写单价。'
  return mode.value === 'service' && Number(row.rate) === 0 ? '收费项的单价要大于零。' : ''
}
const guard = useFormGuard(() => ({
  party: !party.value || (!service && !parties.value?.some(row => row.customer.name === party.value)) ? '请选择客户。' : '',
  date: !date.value ? '请填写过账日期。' : '',
  delivery: party.value && !rows.value.length && mode.value === 'delivery' && !delivery.value ? '请先选发货单。' : '',
  lines: !rows.value.length && (mode.value === 'service' || delivery.value) ? '请添加货品。' : '',
  ...Object.fromEntries(rows.value.flatMap(row => [[`qty:${row.key}`, qtyError(row)], [`rate:${row.key}`, rateError(row)]])),
}))
const totalAmount = computed(() => sumAmount(rows.value.map(amount)))
const ready = computed(() => !service || Boolean(services.value?.data && !services.value.error && (!customerView || (entities?.data && !entities.error))))
const action = computed<MoneyAction | null>(() => guard.invalid || !ready.value ? null : ({
  method: 'sales_money.create_sales_invoice',
  payload: { customer: party.value, posting_date: date.value,
    ...(entity.value && { entity: entity.value }),
    ...(orderNote.value.trim() && { basis: '客户单号 ' + orderNote.value.trim() }),
    ...(cashPayment.value && totalAmount.value > 0 && { cash_payment: { mode_of_payment: '现金', amount: totalAmount.value } }),
    [mode.value === 'delivery' ? 'lines' : 'items']: rows.value.map(row => ({
      ...(mode.value === 'delivery' ? { dn_detail: row.key } : { item_code: row.item }), qty: Number(row.qty), rate: Number(row.rate),
    })) },
}))
async function verify(name?: string) {
  if (verifying.value) return
  submitted.value = name || submitted.value
  verifying.value = true
  verifyError.value = ''
  emit('busy', true)
  try {
    if (!submitted.value) throw Error('尚未收到单据编号，请回销售流水核对。')
    const doc = await readDoc('Sales Invoice', submitted.value)
    if (doc.docstatus !== 1 || doc.customer !== party.value || doc.posting_date !== date.value) throw Error('单据状态、客户或过账日期与这次提交不符，请核对。')
    emit('saved', doc.name)
  } catch (error) {
    verifyError.value = errorText(error)
  } finally {
    verifying.value = false
    emit('busy', false)
  }
}
</script>

<template>
  <template v-if="request && request.kind !== 'serviceInvoice'">
      <AdvanceOffsetSwitch v-if="advances?.data?.length" v-model:mode="receiptMode" v-model:payment="offsetPayment" :advances="advances.data" side="customer" />
      <ReceiptForm v-if="offsetAdvance" :key="offsetAdvance.name" :party="customer" :customer-name="customerName" :payment="offsetAdvance.name"
        :advance-room="offsetAdvance.unallocated_amount" v-on="events" />
      <ReceiptForm v-else-if="receiptMode === 'new' || request.kind !== 'receipt'" :party="customer" :customer-name="customerName"
        :payment="request.kind === 'receipt' ? undefined : request.payment" :unlink="request.kind === 'unlink' ? request.invoice : undefined" v-on="events" />
  </template>
  <section v-else-if="submitted || verifyError" class="write-panel" aria-live="polite">
    <p>{{ verifying ? '正在回读销售单…' : verifyError }}</p>
    <UiButton v-if="submitted && !verifying" @click="verify()">重新回读</UiButton>
  </section>
  <WritePanel v-else :view="customerView ? 'customer' : 'sales'" :title="service ? '补销售单（不出货）' : '记销售单'"
    :basis-label="service ? undefined : '备注（可不填）'" :confirm-label="service ? undefined : '保存并提交'"
    :action="action" :guard="guard" :ready="ready" :closable="service"
    :summary="service ? (customerName ? '给' + customerName + '开单，' : '') + '只记应收，不动库存。合计 ' + fmtMoney(totalAmount)
      : rows.length ? '合计 ' + fmtMoney(totalAmount) + (cashPayment && totalAmount > 0 ? ' · 当单登记现金已收款' : '') : ''"
    @busy="value => emit('busy', value || verifying)" @close="emit('close')" @saved="verify">
    <ReadBlock v-if="entities" :reads="entities" label="我方主体">
      <label>我方主体<select v-model="entity"><option value="">未选</option>
        <option v-for="row in entities.data" :key="row.payer_entity || row.name">{{ row.payer_entity || row.name }}</option>
      </select></label>
    </ReadBlock>
    <ReadBlock v-if="customers" :reads="customers" label="客户">
      <label>客户<select v-model="party" v-bind="guard.bind('party')"><option value="">选择客户</option>
        <option v-for="row in parties" :key="row.customer.name" :value="row.customer.name">{{ row.customer_name || row.customer.name }}</option>
      </select><FieldError :guard="guard" name="party" /></label>
      <label v-if="customers?.records?.some(row => !row.active)" class="purchase-check">
        <input v-model="showDormant" type="checkbox" /> 包含近两年无交易的客户
      </label>
    </ReadBlock>
    <div class="purchase-fields">
      <label>过账日期<UiDateField v-model="date" v-bind="guard.bind('date')" /><FieldError :guard="guard" name="date" /></label>
      <label v-if="!service">单据来源<select v-model="mode" :disabled="rows.length > 0">
        <option value="delivery">已发货货品</option><option value="service">不出货收费项</option>
      </select></label>
    </div>
    <ReadBlock v-if="deliveries" :reads="deliveries" label="待记销售的发货单">
      <label>发货单<select v-model="delivery" v-bind="guard.bind('delivery')"><option value="">选择发货单</option>
        <option v-for="doc in deliveries.data" :key="doc.name" :value="doc.name">{{ deliveryLabel(doc) }}</option>
      </select><FieldError :guard="guard" name="delivery" /></label>
      <span v-if="deliveries.data && !deliveries.data.length">这家客户暂无待记销售的发货单。</span>
      <UiButton v-if="deliveries.hasNextPage && deliveries.data" variant="link" :disabled="deliveries.loading" @click="deliveries.next()">更多发货单</UiButton>
    </ReadBlock>
    <ReadBlock v-if="(mapped || services) && (!service || !rows.length)" :reads="(mapped || services)!" label="货品">
      <label>{{ service ? '收费项' : '添加货品' }}<select v-bind="guard.bind('lines')" @change="add"><option value="">{{ service ? '请选择' : '选择货品及批号' }}</option>
        <option v-for="option in choices" :key="option.key" :value="option.key" :disabled="rows.some(row => row.key === option.key)">
          {{ [option.label, option.batch, option.available !== undefined ? option.available + ' ' + option.unit : ''].filter(Boolean).join(' · ') }}
        </option>
      </select><FieldError :guard="guard" name="lines" /></label>
      <UiButton v-if="services?.hasNextPage && services.data" variant="link" :disabled="services.loading" @click="services.next()">更多收费项</UiButton>
    </ReadBlock>
    <div v-for="(row, index) in rows" :key="row.key" class="invoice-line">
      <div class="invoice-line__head"><strong>{{ [row.label, row.batch].filter(Boolean).join(' · ') }}</strong>
        <UiButton variant="link" :aria-label="'移除' + row.label" @click="rows.splice(index, 1)">移除</UiButton></div>
      <div class="purchase-fields">
        <label>数量（{{ row.unit }}）<input v-model.number="row.qty" v-clamp="{ min: 0, max: row.available, decimals: 6 }" type="number" step="any" min="0" :max="row.available"
          v-bind="guard.bind(`qty:${row.key}`)" /><FieldError :guard="guard" :name="`qty:${row.key}`" /></label>
        <label>单价<input v-model.number="row.rate" v-clamp="{ min: 0 }" type="number" step="any" min="0" v-bind="guard.bind(`rate:${row.key}`)" />
          <FieldError :guard="guard" :name="`rate:${row.key}`" /></label>
      </div>
      <span>金额 {{ fmtMoney(amount(row)) }}</span>
    </div>
    <label v-if="party && !service" class="purchase-check">
      <input v-model="cashPayment" type="checkbox" /> 当单登记现金已收款{{ isCashCustomer ? '（现结客户默认勾选）' : '' }}
    </label>
    <label v-if="!service">客户单号（可补记到备注）<input v-model="orderNote" /></label>
  </WritePanel>
</template>

<style scoped>
.invoice-line { display: grid; gap: var(--ds-space-2); padding-block: var(--ds-space-2); border-top: 1px solid var(--ds-line); }
.invoice-line__head { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-2); }
</style>
