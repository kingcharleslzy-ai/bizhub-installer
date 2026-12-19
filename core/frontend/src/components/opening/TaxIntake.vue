<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { canAccessPath } from '@/stores/auth'
import { parseInvoices, type TaxDirection } from '@/api'
import UiButton from '@/components/ui/UiButton.vue'
import UiCard from '@/components/ui/UiCard.vue'
import UiFilterBar from '@/components/ui/UiFilterBar.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import TaxMatch from './TaxMatch.vue'
import BatchFiles from './BatchFiles.vue'
import { failure, financeWrite, upload, useReview } from './review'

interface Carrier { file_name: string; reason: string; sha256: string }
interface Ticket {
  status: string; reason: string; direction: TaxDirection | ''; vat_invoice?: string; number: string; carriers: Carrier[]
  face: { date: string; seller_name: string; seller_tax_id: string; buyer_name: string; buyer_tax_id: string
    net: string; tax: string; total: string; is_red: boolean; original_number: string }
  allocation?: { reason: string; preselected?: string; candidates: { name: string; posting_date: string; unmatched: string }[] }
}
interface Intake { tickets: Ticket[]; needs_supplement: Carrier[]; duplicate_files: Carrier[] }
const files = ref<File[]>([])
const batch = shallowRef<Intake>()
const direction = ref<TaxDirection>('issued')
const parsing = ref(false)
const problem = ref('')
watch(files, () => { batch.value = undefined; problem.value = '' }, { flush: 'sync' })
const recorded = computed(() => {
  const data = batch.value
  if (!data || data.tickets.length !== 1 || data.needs_supplement.length || data.duplicate_files.length) return
  const ticket = data.tickets[0]
  if (ticket?.status === 'recorded' && ticket.vat_invoice) return ticket
})
const { preview, result, error, busy, submit, reset } = useReview<{ vat_invoice: string; files: string[] }, { attached: string[]; already_attached: string[] }>(
  () => [files.value, recorded.value], () => ({ action: 'einvoice/attach', data: upload(files.value, { vat_invoice: recorded.value!.vat_invoice! }) }),
)
async function parse() {
  if (parsing.value || busy.value || !files.value.length) return
  parsing.value = true
  problem.value = ''
  batch.value = undefined
  reset()
  try {
    const data: Intake = (await parseInvoices(upload(files.value))).data
    batch.value = data
    if (data.tickets[0]?.direction) direction.value = data.tickets[0].direction
    if (recorded.value && financeWrite.value) await submit()
  } catch (cause) { problem.value = failure(cause) }
  finally { parsing.value = false }
}
const sameBatch = computed(() => preview.value && recorded.value && preview.value.vat_invoice === recorded.value.vat_invoice
  && [...preview.value.files].sort().join() === recorded.value.carriers.map(c => c.sha256).sort().join())
</script>

<template>
  <BatchFiles v-model="files" invoices :disabled="busy || parsing" />
  <div class="actions">
    <UiButton :disabled="parsing || busy || !files.length" :variant="!preview && !result ? 'primary' : 'secondary'" @click="parse">
      {{ parsing ? '正在识别…' : batch ? '重新预览' : '解析原件' }}
    </UiButton>
    <span v-if="batch">共 {{ batch.tickets.length }} 张 · 未做官方验真</span>
  </div>
  <p v-if="problem || error" role="alert">{{ problem || error }}</p>
  <template v-if="batch">
    <p v-for="file in batch.needs_supplement" :key="file.file_name" role="alert">{{ file.file_name }} · 需补件或核实 · {{ file.reason }}</p>
    <p v-for="file in batch.duplicate_files" :key="file.file_name">重复原件 · {{ file.file_name }}</p>
    <UiCard v-for="(ticket, index) in batch.tickets" :key="index" :title="ticket.number"
      :subtitle="[ticket.face.date, ticket.direction === 'issued' ? '销项' : ticket.direction === 'received' ? '进项' : '方向待核', ticket.reason].filter(Boolean).join(' · ')">
      <div class="flow">
        <div class="columns">
          <span>销售方 · {{ ticket.face.seller_name }}<small>{{ ticket.face.seller_tax_id }}</small></span>
          <span>购买方 · {{ ticket.face.buyer_name }}<small>{{ ticket.face.buyer_tax_id }}</small></span>
          <strong>价税合计 {{ ticket.face.total }}<small>未税 {{ ticket.face.net }} · 税额 {{ ticket.face.tax }}</small></strong>
        </div>
        <p v-if="ticket.face.is_red">红票对应原票 · {{ ticket.face.original_number || '待补原票号' }}</p>
        <p>{{ ticket.carriers.map(c => c.file_name).join('、') }}</p>
        <NativeDocEditPanel v-if="ticket.vat_invoice" view readonly doctype="VAT Invoice" :name="ticket.vat_invoice" label="看账上税票" />
        <template v-if="ticket.allocation">
          <p>{{ ticket.allocation.reason }}</p>
          <div v-for="row in ticket.allocation.candidates" :key="row.name" class="actions">
            <NativeDocEditPanel view readonly :doctype="ticket.direction === 'issued' ? 'Sales Invoice' : 'Purchase Invoice'"
              :name="row.name" :label="row.posting_date + ' · ' + (row.name === ticket.allocation.preselected ? '预选单据' : '候选单据')" />
            尚未配票 {{ row.unmatched }}
          </div>
        </template>
      </div>
    </UiCard>
    <p v-if="!recorded && batch.tickets.some(t => t.status === 'recorded')">请单独选择同一张已记税票的原件，再预览补挂。</p>
    <p v-if="preview && !sameBatch" role="alert">票据或原件有变化，请重新预览。</p>
    <UiButton v-if="sameBatch && financeWrite && !result" variant="primary" :disabled="busy" @click="submit(true)">
      确认补挂 {{ files.length }} 份原件
    </UiButton>
    <p v-if="result" role="status">已补挂 {{ result.attached.length }} 份 · 已有 {{ result.already_attached.length }} 份</p>
  </template>
  <UiFilterBar label="税票方向">
    <label>核对方向<select v-model="direction" :disabled="parsing || busy"><option value="issued">销项</option><option value="received">进项</option></select></label>
    <template #end>
      <UiButton v-if="direction === 'issued' && canAccessPath('/sales/invoices')" to="/sales/invoices">开出发票与挂接</UiButton>
      <UiButton v-if="direction === 'received' && canAccessPath('/procurement/invoices')" to="/procurement/invoices">取得发票与挂接</UiButton>
    </template>
  </UiFilterBar>
  <TaxMatch :direction="direction" />
</template>
