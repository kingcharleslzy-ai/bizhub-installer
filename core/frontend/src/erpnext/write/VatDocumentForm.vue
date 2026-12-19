<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive, ref } from 'vue'
import { useList } from 'frappe-ui'
import { useCustomers } from '../sales'
import { fmtAmount } from '@/utils/salesDisplay'
import ReadBlock from '../ReadBlock.vue'
import { useDesktopList, siteToday, useOriginalFileInput } from '@/erpnext/documents'
import { useSuppliers } from '../procurement'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'
import FieldError from '@/components/ui/FieldError.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useFormGuard } from '@/utils/formGuard'

const props = defineProps<{ direction: '进项' | '销项'; supplier?: string }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const buying = props.direction === '进项'
const partyLabel = buying ? '供应商' : '客户'
// 办事前现场核对：主体从 ERPNext 当前有效的台账主数据选。
const entities = buying ? useDesktopList<{ name: string; entity_name: string }>({
  doctype: 'Payer Entity', fields: ['name', 'entity_name'], filters: { disabled: 0 }, orderBy: 'entity_name asc', limit: 100,
}) : useList<{ name: string; entity_name?: string }>({ doctype: 'Payer Entity', fields: ['name'], orderBy: 'name asc', limit: 100 })
const form = reactive({
  party: props.supplier || '', payer_entity: '', party_name: '', party_tax_id: '', invoice_no: '', posting_date: siteToday(),
  grand_total: '' as number | string, net_total: '' as number | string, tax_amount: '' as number | string, return_against: '',
})
const { reading, fileError, readFile, attachments } = useOriginalFileInput(buying ? '原件是空文件。' : '原件没读到，请重新选择。')
// 上传框不用浏览器自带的样子（英文系统下写着“Choose File”，12-14 实拍）：藏起来，按钮点开选文件，旁边写文件名。
const filePicker = ref<HTMLInputElement | null>(null)
const fileName = ref('')
function chooseFile(event: Event) {
  fileName.value = (event.target as HTMLInputElement).files?.[0]?.name || ''
  readFile(event)
}
const suppliers = buying ? useSuppliers('fresh', () => form.party) : null
const customers = buying ? null : useCustomers('fresh')
// 逐栏的错：点“预览”后在出错的栏旁标红写原因（原来的几条防错照旧）。
const guard = useFormGuard(() => ({
  invoice_no: !form.invoice_no.trim() ? '请填票号。' : '',
  posting_date: !form.posting_date ? '请填开票日期。' : '',
  payer_entity: !form.payer_entity ? '请选我方主体。' : '',
  party_name: !form.party && !form.party_name.trim() ? `请选${partyLabel}或填写票面名称。` : '',
  net_total: !buying && form.net_total === '' ? '请填不含税金额。' : '',
  tax_amount: !buying && form.tax_amount === '' ? '请填税额。' : '',
  grand_total: !Number(form.grand_total) ? '请填价税合计。' : '',
  file: fileError.value || '',
}))
const problem = computed(() => reading.value ? '正在读取原件，读完再点。' : '')
const action = computed<MoneyAction | null>(() => !problem.value && !guard.invalid ? {
  method: buying ? 'procurement_money.put_vat_invoice' : 'sales_money.put_vat_invoice',
  payload: { ...form, invoice_no: form.invoice_no.trim(),
    ...(!buying && { return_against: Number(form.grand_total) < 0 ? form.return_against : '',
      net_total: Number(form.net_total), tax_amount: Number(form.tax_amount), grand_total: Number(form.grand_total) }),
    ...attachments.value },
} : null)
</script>

<template>
  <WritePanel :view="buying ? 'procurement' : 'sales'" :title="'登记' + direction + '发票'" :action="action" :problem="problem" :guard="guard"
    :summary="!buying ? (reading ? '正在读取原件…' : '按票面登记，预览后再执行。') : action ? `${form.posting_date} · 票号 ${form.invoice_no} · ${fmtAmount(form.grand_total)}` : ''"
    @close="emit('close')" @saved="emit('saved')">
    <div class="purchase-fields">
      <label>票号 <input v-model="form.invoice_no" v-bind="guard.bind('invoice_no')"><FieldError :guard="guard" name="invoice_no" /></label>
      <label>开票日期 <UiDateField v-model="form.posting_date" v-bind="guard.bind('posting_date')" /><FieldError :guard="guard" name="posting_date" /></label>
      <ReadBlock :reads="entities" label="我方主体">
        <label>我方主体 <select v-model="form.payer_entity" v-bind="guard.bind('payer_entity')"><option value="">请选择</option>
          <option v-for="row in entities.data" :key="row.name" :value="row.name">{{ row.entity_name || row.name }}</option>
        </select><FieldError :guard="guard" name="payer_entity" /></label>
      </ReadBlock>
      <ReadBlock v-if="suppliers" :reads="suppliers" label="供应商">
        <label>供应商 <select v-model="form.party"><option value="">未挂供应商</option>
          <option v-for="row in suppliers.data" :key="row.name" :value="row.name">{{ row.supplier_name }}</option>
        </select></label>
        <label v-if="suppliers.hasDormant" class="purchase-check"><input v-model="suppliers.showDormant" type="checkbox"> 包含近两年无交易的供应商</label>
      </ReadBlock>
      <ReadBlock v-else-if="customers" :reads="customers" label="客户">
        <label>客户<select v-model="form.party"><option value="">未选</option><option v-for="row in customers.data" :key="row.name" :value="row.name">{{ row.customer_name }}</option></select></label>
      </ReadBlock>
      <label>{{ partyLabel }}票面名称 <input v-model="form.party_name" v-bind="guard.bind('party_name')"><FieldError :guard="guard" name="party_name" /></label>
      <label>{{ partyLabel }}税号 <input v-model="form.party_tax_id"></label>
      <label>价税合计 <input v-model.number="form.grand_total" type="number" step="0.01" v-bind="guard.bind('grand_total')"><FieldError :guard="guard" name="grand_total" /></label>
      <label>不含税金额 <input v-model.number="form.net_total" type="number" step="0.01" v-bind="guard.bind('net_total')"><FieldError :guard="guard" name="net_total" /></label>
      <label>税额 <input v-model.number="form.tax_amount" type="number" step="0.01" v-bind="guard.bind('tax_amount')"><FieldError :guard="guard" name="tax_amount" /></label>
      <label v-if="Number(form.grand_total) < 0">原票票号 <input v-model="form.return_against"></label>
    </div>
    <label>发票原件
      <span class="vat-file"><UiButton v-bind="guard.bind('file')" @click="filePicker?.click()">{{ fileName ? '换一个文件' : '选择文件' }}</UiButton>{{ fileName || '未选文件' }}</span>
      <input ref="filePicker" type="file" hidden :accept="buying ? 'application/pdf,image/*,.ofd,.xml' : undefined" @change="chooseFile"><FieldError :guard="guard" name="file" /></label>
  </WritePanel>
</template>

<style scoped>
.vat-file { display: inline-flex; align-items: center; gap: var(--ds-space-2); color: var(--ds-secondary); overflow-wrap: anywhere; }
</style>
