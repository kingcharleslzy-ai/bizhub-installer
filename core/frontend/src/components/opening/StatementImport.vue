<script setup lang="ts">
import { computed, reactive, ref, shallowRef, watch } from 'vue'
import { useList } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import UiCard from '@/components/ui/UiCard.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { erpnextBoot } from '@/erpnext/session'
import { writeReady } from '@/erpnext/write/gate'
import { hasPermission } from '@/stores/auth'
import { checkReceipt } from '@/api'
import BatchFiles from './BatchFiles.vue'
import { financeWrite, scope, upload, useReview, failure } from './review'

interface Line {
  row: number; date?: string; direction?: 'in' | 'out'; amount?: string; reference?: string; counterparty?: string
  reason?: string; text?: string; description?: string; bank_transaction?: string; preselected?: string; kind?: string
}
const counts = { new: '可导入', already: '跳过', dropped: '剔除', pending: '暂不入账', bad: '坏行', review: '待办' }
const groups = { new: '可导入', already: '已存在或重复，跳过', dropped: '汇总、说明等已剔除', pending: '处理中或状态待核，不入账', bad: '坏行', review: '异常转待办' }
type Statement = Record<keyof typeof groups, Line[]> & { bank_account: string; currency: string }
interface Result { created: string[]; already: unknown[]; conflicts: { reference: string; reason: string }[]; todos: string[] }
const bank = ref('')
const currency = ref('')
const files = ref<File[]>([])
// 办理前直读本人可用的公司账户，具体币种由预览按总账科目复核。
const accounts = useList<{ name: string }>({
  doctype: 'Bank Account', fields: ['name'], orderBy: 'name asc', limit: 100,
  filters: { company: erpnextBoot.value!.default_company!, is_company_account: 1, disabled: 0, account: ['is', 'set'] },
  cacheKey: ['statement-accounts', ...scope()],
})
const selected = computed(() => Boolean(bank.value && /^[A-Z]{3}$/.test(currency.value)))
watch([bank, currency], () => { files.value = [] })
const { preview, result, error, busy, submit } = useReview<Statement, Result>(
  () => [bank.value, currency.value, files.value],
  () => ({ action: 'funds/statement', data: upload(files.value, { bank_account: bank.value, currency: currency.value }) }),
)
const rows = computed(() => {
  const data = preview.value
  return data ? (Object.keys(groups) as (keyof typeof groups)[]).flatMap(key => data[key].map(line => ({ key, line })))
    .sort((a, b) => a.line.row - b.line.row) : []
})
const receipt = reactive({ reference: '', amount: '', direction: 'in' as 'in' | 'out' })
const claim = shallowRef<{ status: string; reason: string; todo?: string }>()
const claimError = ref('')
const checking = ref(false)
watch([bank, currency, receipt], () => { claim.value = undefined; claimError.value = '' }, { deep: true, flush: 'sync' })
async function check(todo = false) {
  if (!selected.value || busy.value || checking.value || !hasPermission('sales.read')) return
  if (todo && (!writeReady.value || !hasPermission('sales.write') || claim.value?.status !== 'amount_mismatch' || claim.value.todo)) return
  checking.value = true
  claimError.value = ''
  try {
    claim.value = (await checkReceipt({ ...receipt, bank_account: bank.value, currency: currency.value }, todo)).data
  } catch (cause) { claim.value = undefined; claimError.value = failure(cause, todo) }
  finally { checking.value = false }
}
</script>

<template>
  <UiCard title="银行、微信与支付宝商户明细">
    <div class="flow">
      <div class="fields">
        <label>资金账户<select v-model="bank" :disabled="busy || checking">
          <option value="">选择公司账户</option>
          <option v-for="row in accounts.data" :key="row.name" :value="row.name">{{ row.name }}</option>
        </select></label>
        <UiButton v-if="accounts.hasNextPage" :disabled="accounts.loading" @click="accounts.next()">更多账户</UiButton>
        <label>币种<input :value="currency" maxlength="3" placeholder="如 CNY" :disabled="busy || checking"
          @input="currency = ($event.target as HTMLInputElement).value.trim().toUpperCase()"></label>
      </div>
      <p v-if="accounts.error" role="alert">资金账户没读到。<UiButton @click="accounts.reload()">重读</UiButton></p>
      <p v-else-if="!accounts.loading && !accounts.data?.length">暂无可用的公司资金账户。</p>
      <template v-if="financeWrite && selected">
        <BatchFiles v-model="files" :disabled="busy || checking" />
        <div class="actions">
          <UiButton :disabled="!files.length || busy || checking" :variant="preview ? 'secondary' : 'primary'" @click="submit()">
            {{ busy ? '正在核对…' : preview ? '重新预览' : '预览流水' }}
          </UiButton>
          <template v-if="preview">
            <span v-for="(label, key) in counts" :key="key">{{ label }} {{ preview[key].length }}</span>
          </template>
        </div>
        <p v-if="error" role="alert">{{ error }}</p>
        <template v-if="preview">
          <div class="sheet">
            <table><thead><tr><th>行</th><th>处理</th><th>日期</th><th>机构流水号</th><th>收支</th><th>对方与摘要</th><th>核对</th></tr></thead>
              <tbody><tr v-for="({ key, line }, i) in rows" :key="i">
                <td>{{ line.row }}</td><td>{{ groups[key] }}</td><td>{{ line.date }}</td><td>{{ line.reference }}</td>
                <td>{{ line.direction === 'in' ? '收入' : line.direction === 'out' ? '支出' : '' }} {{ line.amount }}</td>
                <td>{{ line.counterparty }} {{ line.description || line.text }}</td>
                <td>{{ line.reason }}
                  <NativeDocEditPanel v-if="line.bank_transaction" view readonly doctype="Bank Transaction" :name="line.bank_transaction" label="看已记流水" />
                  <NativeDocEditPanel v-if="line.preselected" view readonly doctype="Payment Entry" :name="line.preselected" label="预选付款单，未核销" />
                </td>
              </tr></tbody>
            </table>
          </div>
          <UiButton v-if="!result && (preview.new.length || preview.review.length)" variant="primary" :disabled="busy || checking"
            @click="claim = undefined; submit(true)">确认导入 {{ preview.new.length }} 笔，留 {{ preview.review.length }} 笔待办</UiButton>
          <p v-else-if="!result" role="status">本次没有需要新增的流水或待办。</p>
          <template v-if="result">
            <p role="status">已新增 {{ result.created.length }} 笔 · 提交时跳过 {{ result.already.length }} 笔 · 待办 {{ result.todos.length }} 笔</p>
            <p v-for="row in result.conflicts" :key="row.reference" role="alert">{{ row.reference }} · {{ row.reason }}</p>
          </template>
        </template>
      </template>
    </div>
  </UiCard>
  <UiCard v-if="selected && hasPermission('sales.read')" title="核对回单" subtitle="只核对，不新增收付款">
    <div class="flow">
      <div class="fields">
        <label>机构流水号<input v-model.trim="receipt.reference" maxlength="140" :disabled="checking || busy"></label>
        <label>方向<select v-model="receipt.direction" :disabled="checking || busy"><option value="in">收入</option><option value="out">支出</option></select></label>
        <label>回单金额<input v-model.trim="receipt.amount" inputmode="decimal" :disabled="checking || busy"></label>
        <UiButton :disabled="checking || busy || !receipt.amount" @click="check()">核对金额</UiButton>
      </div>
      <p v-if="claimError" role="alert">{{ claimError }}</p>
      <div v-if="claim" class="actions">
        <span>{{ claim.reason }}</span>
        <span v-if="claim.todo">已留待办</span>
        <UiButton v-else-if="claim.status === 'amount_mismatch' && writeReady && hasPermission('sales.write')" :disabled="checking || busy" @click="check(true)">确认留差额待办</UiButton>
      </div>
    </div>
  </UiCard>
</template>
