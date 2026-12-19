<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, reactive } from 'vue'
import { useList } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import UiCard from '@/components/ui/UiCard.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { siteToday } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'
import { useReview, scope } from './review'

const stages = { submitted: '申请待批', approved: '已批准 · 员工垫款记往来', paid: '有付款凭据 · 清偿往来' }
const form = reactive({
  stage: 'approved' as keyof typeof stages, claim_ref: '', employee: '', posting_date: siteToday(), amount: '',
  approver: '', expense_account: '', payable_account: '', paid_from: '', payment_reference: '', cost_center: '',
})
const company = erpnextBoot.value!.default_company!
// 只列当前公司有效资料，不从登录名推定职工，不替本人猜科目。
const staff = useList<{ name: string; employee_name: string }>({
  doctype: 'Employee', fields: ['name', 'employee_name'], filters: { company, status: 'Active' },
  orderBy: 'employee_name asc', limit: 100, cacheKey: ['expense-employees', ...scope()],
})
const accounts = useList<{ name: string; root_type: string; account_type: string }>({
  doctype: 'Account', fields: ['name', 'root_type', 'account_type'], filters: { company, is_group: 0, disabled: 0 },
  orderBy: 'name asc', limit: 300, cacheKey: ['expense-accounts', ...scope()],
})
const choices = computed(() => {
  const rows = accounts.data || []
  return [
    { key: 'expense_account', label: '费用科目', rows: rows.filter(r => r.root_type === 'Expense') },
    { key: 'payable_account', label: '员工往来', rows: rows.filter(r => r.account_type === 'Payable' && r.root_type === 'Liability') },
    { key: 'paid_from', label: '付款科目', rows: rows.filter(r => ['Bank', 'Cash'].includes(r.account_type)) },
  ] as const
})
interface Expense {
  status: string; reason?: string; amount: string; employee: string; posting_date: string; accrual?: string
  entries: { kind: 'accrual' | 'payment'; cheque_no?: string; lines: { account: string; debit: string; credit: string; cost_center?: string }[] }[]
}
const { preview, result, error, busy, submit } = useReview<Expense, { status: string; documents: string[]; todo?: string }>(
  () => form, () => ({ action: 'expense', data: {
    claim_ref: form.claim_ref, employee: form.employee, posting_date: form.posting_date, amount: form.amount, stage: form.stage,
    ...(form.stage === 'submitted' ? { approver: form.approver }
      : { expense_account: form.expense_account, payable_account: form.payable_account, cost_center: form.cost_center }),
    ...(form.stage === 'paid' ? { paid_from: form.paid_from, payment_reference: form.payment_reference } : {}),
  } }),
)
const ready = computed(() => form.claim_ref.length >= 6 && form.employee && form.posting_date && form.amount
  && (form.stage === 'submitted' ? form.approver : form.payable_account && (form.stage === 'paid'
    ? form.paid_from && form.payment_reference : form.expense_account)))
const paying = computed(() => preview.value?.entries.some(entry => entry.kind === 'payment'))
</script>

<template>
  <UiCard title="员工报销">
    <div class="flow">
      <fieldset class="fields" :disabled="busy">
        <label>办理阶段<select v-model="form.stage"><option v-for="(label, key) in stages" :key="key" :value="key">{{ label }}</option></select></label>
        <label>同一报销来源号<input v-model.trim="form.claim_ref" minlength="6" maxlength="140" placeholder="至少 6 位"></label>
        <label>垫款职工<select v-model="form.employee"><option value="">选择职工</option>
          <option v-for="row in staff.data" :key="row.name" :value="row.name">{{ row.employee_name }} · {{ row.name }}</option>
        </select></label>
        <UiButton v-if="staff.hasNextPage" @click="staff.next()">更多职工</UiButton>
        <label>报销金额<input v-model.trim="form.amount" inputmode="decimal"></label>
        <label>入账日期<UiDateField v-model="form.posting_date" /></label>
        <label v-if="form.stage === 'submitted'">审批人账号<input v-model.trim="form.approver" maxlength="140"></label>
        <template v-else>
          <label v-for="choice in choices.slice(0, form.stage === 'paid' ? 3 : 2)" :key="choice.key">{{ choice.label }}
            <select v-model="form[choice.key]"><option value="">选择科目</option>
              <option v-for="row in choice.rows" :key="row.name">{{ row.name }}</option>
            </select>
          </label>
          <UiButton v-if="accounts.hasNextPage" @click="accounts.next()">更多科目</UiButton>
          <label>成本中心<input v-model.trim="form.cost_center" placeholder="选填" maxlength="140"></label>
          <label v-if="form.stage === 'paid'">银行流水或回单号<input v-model.trim="form.payment_reference" maxlength="140"></label>
        </template>
      </fieldset>
      <p v-if="staff.error || accounts.error" role="alert">职工或科目没读全，请核对访问权限。</p>
      <UiButton :disabled="busy || !ready" :variant="preview ? 'secondary' : 'primary'" @click="submit()">预览报销</UiButton>
      <p v-if="error" role="alert">{{ error }}</p>
    </div>
  </UiCard>
  <UiCard v-if="preview" :title="preview.employee + ' · ' + preview.amount" :subtitle="preview.posting_date">
    <div class="flow">
      <p v-if="preview.reason">{{ preview.reason }}</p>
      <NativeDocEditPanel v-if="preview.accrual" view readonly doctype="Journal Entry" :name="preview.accrual" label="看已记往来" />
      <div v-for="entry in preview.entries" :key="entry.kind">
        <strong>{{ entry.kind === 'accrual' ? '员工垫款记往来' : '付款清偿往来' }} {{ entry.cheque_no }}</strong>
        <div class="sheet"><table><thead><tr><th>科目</th><th>借方</th><th>贷方</th><th>成本中心</th></tr></thead>
          <tbody><tr v-for="line in entry.lines" :key="line.account"><td>{{ line.account }}</td><td>{{ line.debit }}</td><td>{{ line.credit }}</td><td>{{ line.cost_center }}</td></tr></tbody>
        </table></div>
      </div>
      <UiButton v-if="!result && (preview.status === 'pending_approval' || preview.status === 'ready')" variant="primary"
        :disabled="busy" @click="submit(true)">{{ preview.status === 'pending_approval' ? '确认提交审批' : paying ? '确认按付款凭据记账' : '确认记员工往来，未付款' }}</UiButton>
      <div v-if="result" role="status">
        <span v-if="result.status === 'pending_approval'">待审批，未记账。</span>
        <span v-else-if="result.status === 'recorded' && result.documents?.length">{{ paying ? '已记付款清偿往来' : '已记员工往来，尚未付款' }}</span>
        <NativeDocEditPanel v-for="name in result.documents" :key="name" view readonly doctype="Journal Entry" :name="name" label="看分录" />
      </div>
    </div>
  </UiCard>
</template>

<style scoped>
fieldset { margin:0; padding:0; min-width:0; border:none; }
</style>
