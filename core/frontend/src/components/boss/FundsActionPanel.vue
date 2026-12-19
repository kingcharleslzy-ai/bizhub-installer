<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
// 资金两件事（只在电脑端、本人有收付款写权时出）：
// 1. 记一笔手续费：从一条已导入、未核的资金支出流水，按官方对账工具建凭证并核上；金额、币种取流水原值。
// 2. 核内部划转：一张已提交的内部划转付款单，对上两侧银行流水。
// 一律先预览（后端当场重读科目、流水和原单给出将要办的事和指纹），本人看过再确认；确认时带回指纹，
// 中间有变化后端回 409，这里重新预览请本人再核一遍，绝不跳过预览直接写。手机上没有这个入口（写账门禁 writeReady）。
import { computed, ref, watch } from 'vue'
import { useList } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import { applyFunds, previewFunds, type FundsAction } from '@/api'
import { writeReady } from '@/erpnext/write/gate'
import { erpnextBoot } from '@/erpnext/session'
import { authEpoch, hasPermission } from '@/stores/auth'
import { originWarehouseLabel } from '@/erpnext/numberOrigin'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'
import { maskMoneyText } from '@/privacyMask'

const emit = defineEmits<{ done: [] }>()
// 预览里的金额照后端十进制原值写全（超过两位小数不四舍五入），本人确认的就是要写进账的那个数。
function exact(value: unknown) {
  const text = String(value ?? '0')
  const digits = (text.split('.')[1] || '').replace(/0+$/, '').length
  if (digits <= 2) return money(Number(text))
  return maskMoneyText(Number(text).toLocaleString('zh-CN', { minimumFractionDigits: digits, maximumFractionDigits: digits }))
}
const canWrite = computed(() => writeReady.value && hasPermission('sales.write') && hasPermission('procurement.write')
  && Boolean(erpnextBoot.value?.default_company))

const action = ref<FundsAction | ''>('')
const company = computed(() => erpnextBoot.value?.default_company || '')
const scope = () => [location.host, erpnextBoot.value?.user, authEpoch.value, company.value]

// 候选从本人账本直读（只列能办的：未核的支出流水、费用明细科目、未清算的内部划转单），点开对应办理才读。
const transactions = useList<{ name: string; date: string; bank_account: string; withdrawal: number; deposit: number; unallocated_amount: number; currency: string; description?: string; reference_number?: string }>({
  doctype: 'Bank Transaction',
  fields: ['name', 'date', 'bank_account', 'withdrawal', 'deposit', 'unallocated_amount', 'currency', 'description', 'reference_number'],
  filters: () => ({ company: company.value, docstatus: 1, status: ['in', ['Pending', 'Unreconciled']] }),
  orderBy: 'date desc, name desc', limit: 100, immediate: false,
  cacheKey: ['funds-transactions', ...scope()],
})
const feeAccounts = useList<{ name: string; account_name: string }>({
  doctype: 'Account', fields: ['name', 'account_name'],
  filters: () => ({ company: company.value, root_type: 'Expense', is_group: 0, disabled: 0 }),
  orderBy: 'account_name asc', limit: 300, immediate: false,
  cacheKey: ['funds-fee-accounts', ...scope()],
})
const transfers = useList<{ name: string; posting_date: string; paid_from: string; paid_to: string; paid_amount: number; paid_from_account_currency: string }>({
  doctype: 'Payment Entry', fields: ['name', 'posting_date', 'paid_from', 'paid_to', 'paid_amount', 'paid_from_account_currency'],
  filters: () => ({ company: company.value, docstatus: 1, payment_type: 'Internal Transfer', clearance_date: ['is', 'not set'] }),
  orderBy: 'posting_date desc, name desc', limit: 100, immediate: false,
  cacheKey: ['funds-transfers', ...scope()],
})

const bankTransaction = ref('')
const feeAccount = ref('')
const postingDate = ref('')
const paymentEntry = ref('')
const sideTransactions = ref<string[]>(['', ''])
const preview = ref<Record<string, any> | null>(null)
const result = ref<Record<string, any> | null>(null)
const busy = ref(false)
const error = ref('')
const changed = ref('')

const withdrawals = computed(() => (transactions.data || []).filter((row) => Number(row.withdrawal) > 0 && !Number(row.deposit)))
const txLabel = (row: { date: string; bank_account: string; withdrawal: number; deposit: number; currency: string; description?: string }) =>
  [row.date, row.bank_account, `${Number(row.withdrawal) ? '支出' : '收入'} ${money(Number(row.withdrawal) || Number(row.deposit))} ${row.currency || ''}`.trim(), row.description]
    .filter(Boolean).join(' · ')

function open(next: FundsAction) {
  action.value = next
  reset()
  void transactions.reload()
  if (next === 'fee') void feeAccounts.reload()
  else void transfers.reload()
}
function reset() {
  preview.value = null
  result.value = null
  error.value = ''
  changed.value = ''
}
watch([bankTransaction, feeAccount, postingDate, paymentEntry, sideTransactions], reset, { deep: true })

function body(hash?: string) {
  const extra = hash ? { expected_preview_hash: hash } : {}
  return action.value === 'fee'
    ? { bank_transaction: bankTransaction.value, fee_account: feeAccount.value, ...(postingDate.value ? { posting_date: postingDate.value } : {}), ...extra }
    : { payment_entry: paymentEntry.value, bank_transactions: sideTransactions.value.filter(Boolean), ...extra }
}
const ready = computed(() => action.value === 'fee' ? Boolean(bankTransaction.value && feeAccount.value)
  : Boolean(paymentEntry.value && sideTransactions.value.filter(Boolean).length))
const failure = (cause: any) => {
  const detail = cause?.response?.data?.detail
  return String((typeof detail === 'string' ? detail : detail?.message) || cause?.message || '没办成，请再试一次')
}

async function runPreview() {
  if (!action.value || !ready.value || busy.value) return
  busy.value = true
  error.value = ''
  result.value = null
  try {
    preview.value = (await previewFunds(action.value, body())).data
  } catch (cause) {
    preview.value = null
    error.value = failure(cause)
  } finally { busy.value = false }
}

const confirmable = computed(() => Boolean(preview.value?.preview_hash)
  && (action.value === 'fee' || (preview.value?.ready?.length && !preview.value?.blocked?.length)))

async function confirm() {
  if (!action.value || !confirmable.value || busy.value) return
  busy.value = true
  error.value = ''
  try {
    result.value = (await applyFunds(action.value, body(preview.value!.preview_hash))).data
    preview.value = null
    changed.value = ''
    emit('done')
  } catch (cause: any) {
    if (cause?.response?.status === 409) {
      // 科目、流水或原单在预览之后有变化：丢掉旧指纹，当场重新预览，请本人看过新的再确认。
      changed.value = failure(cause)
      busy.value = false
      const note = changed.value
      await runPreview()
      changed.value = note
      return
    }
    error.value = failure(cause)
  } finally { busy.value = false }
}

const sideWords: Record<string, string> = { from: '付出方', to: '收到方' }
const titles: Record<FundsAction, string> = { fee: '记一笔手续费', transfer: '核内部划转' }
</script>

<template>
  <div v-if="canWrite" class="funds-actions">
    <UiButton @click="open('fee')">记一笔手续费</UiButton>
    <UiButton @click="open('transfer')">核内部划转</UiButton>
  </div>
  <UiDetailPanel v-if="action" open :title="titles[action]" @close="!busy && (action = '')">
    <section class="funds-form">
      <template v-if="action === 'fee'">
        <label>资金支出流水
          <select v-model="bankTransaction" :disabled="busy">
            <option value="">{{ transactions.loading ? '正在读…' : withdrawals.length ? '选一条' : '没有未核的支出流水' }}</option>
            <option v-for="row in withdrawals" :key="row.name" :value="row.name">{{ txLabel(row) }}</option>
          </select>
        </label>
        <label>手续费科目
          <select v-model="feeAccount" :disabled="busy">
            <option value="">{{ feeAccounts.loading ? '正在读…' : '选一个' }}</option>
            <option v-for="row in feeAccounts.data || []" :key="row.name" :value="row.name">{{ row.account_name || originWarehouseLabel(row.name) }}</option>
          </select>
        </label>
        <label>过账日期（不填按扣款日）<UiDateField v-model="postingDate" :disabled="busy" /></label>
      </template>
      <template v-else>
        <label>内部划转付款单
          <select v-model="paymentEntry" :disabled="busy">
            <option value="">{{ transfers.loading ? '正在读…' : (transfers.data || []).length ? '选一张' : '没有待核的内部划转' }}</option>
            <option v-for="row in transfers.data || []" :key="row.name" :value="row.name">
              {{ [row.posting_date, `${originWarehouseLabel(row.paid_from)} → ${originWarehouseLabel(row.paid_to)}`, money(Number(row.paid_amount)) + ' ' + (row.paid_from_account_currency || '')].join(' · ') }}
            </option>
          </select>
        </label>
        <label v-for="(side, index) in ['付出方流水', '收到方流水']" :key="side">{{ side }}
          <select v-model="sideTransactions[index]" :disabled="busy">
            <option value="">不选（这侧已核或还没到）</option>
            <option v-for="row in transactions.data || []" :key="row.name" :value="row.name">{{ txLabel(row) }}</option>
          </select>
        </label>
      </template>
      <p v-if="transactions.error || feeAccounts.error || transfers.error" class="funds-error" role="alert">候选没读到，请关掉再打开。</p>
    </section>

    <p v-if="changed" class="funds-warn" role="status">{{ changed }}。下面是重新核过的内容，请再看一遍。</p>
    <section v-if="preview" class="funds-preview" aria-label="将要办的事">
      <template v-if="action === 'fee'">
        <dl>
          <dt>金额</dt><dd>{{ exact(preview.amount) }} {{ preview.currency }}</dd>
          <dt>资金账户</dt><dd>{{ preview.bank_account }}</dd>
          <dt>记到</dt><dd>{{ originWarehouseLabel(preview.fee_account) }}</dd>
          <dt>过账日期</dt><dd>{{ preview.posting_date }}</dd>
          <dt>参考号</dt><dd>{{ preview.reference }}</dd>
        </dl>
        <p class="funds-muted">确认后建一张记账凭证（借手续费、贷资金账户）并核上这条流水。</p>
      </template>
      <template v-else>
        <ul class="funds-sides">
          <li v-for="side in preview.sides" :key="side.side">
            <b>{{ sideWords[side.side] || side.side }} · {{ originWarehouseLabel(side.account) }}</b>
            <span>应核 {{ exact(side.amount) }}，已核 {{ exact(side.allocated) }}，还剩 {{ exact(side.remaining) }}</span>
            <span v-if="side.done">这侧已核平</span>
            <span v-else-if="preview.ready.includes(side.side)">本次核 {{ side.bank_transaction }}（{{ side.transaction_date }}）</span>
            <span v-for="problem in side.problems" :key="problem" class="funds-warn-text">{{ problem }}</span>
          </li>
        </ul>
        <p v-for="item in preview.blocked" :key="item" class="funds-warn-text">{{ item }}</p>
        <p v-if="preview.invalid_transactions?.length" class="funds-warn-text">这些流水未提交或无权查看：{{ preview.invalid_transactions.join('、') }}</p>
        <p v-if="!preview.ready.length" class="funds-muted">没有能核的一侧，请换流水或到对账工具里核。</p>
      </template>
    </section>

    <section v-if="result" class="funds-result" role="status">
      <template v-if="action === 'fee'">
        <p>{{ result.status === 'recorded' ? `已记上：${(result.documents || []).join('、')}` : '没记成，请到对账工具里看这条流水。' }}</p>
      </template>
      <template v-else>
        <p>{{ result.status === 'reconciled' ? '两侧都已核平。' : '还没核平，已留一条待办给经办人。' }}</p>
        <p v-for="item in result.failures || []" :key="item" class="funds-warn-text">{{ item }}</p>
      </template>
    </section>
    <p v-if="error" class="funds-error" role="alert">{{ error }}</p>

    <div class="funds-buttons">
      <UiButton v-if="!preview" variant="primary" :disabled="busy || !ready" @click="runPreview">{{ busy ? '正在核…' : '预览' }}</UiButton>
      <template v-else>
        <UiButton variant="primary" :disabled="busy || !confirmable" @click="confirm">{{ busy ? '正在办…' : '确认办理' }}</UiButton>
        <UiButton :disabled="busy" @click="reset">返回修改</UiButton>
      </template>
    </div>
  </UiDetailPanel>
</template>

<style scoped>
.funds-actions { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
.funds-form { display: grid; gap: var(--ds-space-3); }
.funds-form label { display: grid; gap: var(--ds-space-1); color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.funds-form select, .funds-form input { box-sizing: border-box; width: 100%; min-width: 0; min-height: 34px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.funds-preview { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); }
.funds-preview dl { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: var(--ds-space-1) var(--ds-space-3); margin: 0; font-size: var(--ds-fs-caption); }
.funds-preview dt { color: var(--ds-muted); }
.funds-preview dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.funds-sides { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; font-size: var(--ds-fs-caption); }
.funds-sides li { display: grid; gap: 2px; }
.funds-muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.funds-warn, .funds-error { margin: 0; padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.funds-error { color: var(--ds-danger); }
.funds-warn-text { color: var(--ds-warn); }
.funds-result p { margin: 0; font-size: var(--ds-fs-caption); }
.funds-buttons { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); }
</style>
