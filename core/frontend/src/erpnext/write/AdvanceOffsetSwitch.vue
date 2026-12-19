<script setup lang="ts">
// 记收款 / 记付款抽屉顶上的二选一：新到（新付）一笔款，或用这家往来方账上已有、还没分配完的收付款去冲欠款单。
// 候选只认 useAdvancePayments 按付款台账算出的真实余额（日记账冲掉的不算），选中后下面的表单就走原来的“改挂”办理，
// 底层仍是 sales_money / procurement_money 的 set_payment_allocations，不另开接口（所有者 12-14 拍板）。
import { computed, watch } from 'vue'
import type { AdvancePayment } from '../customerDebt'
import { fmtMoney, sumAmount } from '@/utils/salesDisplay'

const props = defineProps<{ advances: AdvancePayment[]; side: 'customer' | 'supplier' }>()
const mode = defineModel<'new' | 'offset'>('mode', { required: true })
const payment = defineModel<string>('payment', { required: true })
const total = computed(() => sumAmount(props.advances.map((row) => row.unallocated_amount)))
const words = computed(() => props.side === 'customer'
  ? { fresh: '新到一笔款', offset: '用已有未分配收款抵扣', target: '欠款单' }
  : { fresh: '新付一笔款', offset: '用已有未分配付款抵扣', target: '应付单' })
// 只有一笔就直接选上；选中的那笔不在候选里了（刚被用完）就清掉。
watch(() => props.advances, (rows) => {
  if (payment.value && rows.some((row) => row.name === payment.value)) return
  payment.value = rows.length === 1 ? rows[0]!.name : ''
}, { immediate: true })
function reference(row: AdvancePayment) {
  const text = row.reference_no && !/^(?:bizhub|bos):/i.test(row.reference_no) ? row.reference_no : ''
  return [row.mode_of_payment, text ? `流水 ${text}` : ''].filter(Boolean).join(' · ')
}
</script>

<template>
  <div class="advance-offset">
    <div class="advance-offset__modes" role="radiogroup" :aria-label="side === 'customer' ? '这笔收款从哪来' : '这笔付款从哪来'">
      <label :class="{ 'is-on': mode === 'new' }"><input v-model="mode" type="radio" value="new" /> {{ words.fresh }}</label>
      <label :class="{ 'is-on': mode === 'offset' }"><input v-model="mode" type="radio" value="offset" />
        {{ words.offset }}（{{ advances.length }} 笔 · {{ fmtMoney(total) }}）</label>
    </div>
    <fieldset v-if="mode === 'offset'" class="advance-offset__list">
      <legend>选一笔去冲下面的{{ words.target }}</legend>
      <label v-for="row in advances" :key="row.name" :class="{ 'is-on': payment === row.name }">
        <input v-model="payment" type="radio" :value="row.name" />
        <span>{{ row.posting_date }}<small v-if="reference(row)">{{ reference(row) }}</small></span>
        <strong>可抵 {{ fmtMoney(row.unallocated_amount) }}</strong>
      </label>
      <p v-if="!payment" class="advance-offset__hint">选中一笔后，下面列出能冲的{{ words.target }}。</p>
    </fieldset>
  </div>
</template>

<style scoped>
.advance-offset { display: grid; gap: var(--ds-space-3); min-width: 0; font-size: var(--ds-fs-caption); }
.advance-offset__modes { display: grid; grid-template-columns: repeat(auto-fit, minmax(10rem, 1fr)); gap: 0; padding: 2px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); }
.advance-offset__modes label { position: relative; display: flex; align-items: center; justify-content: center; gap: var(--ds-space-1); min-height: 32px; padding: 4px 8px; border-radius: calc(var(--ds-radius) - 2px); color: var(--ds-muted); text-align: center; cursor: pointer; }
.advance-offset__modes label.is-on { background: var(--ds-selected); color: var(--ds-text); font-weight: var(--ds-weight-medium); }
.advance-offset__modes input { position: absolute; opacity: 0; pointer-events: none; }
.advance-offset__modes label:has(input:focus-visible) { outline: 2px solid var(--ds-focus, var(--ds-accent)); outline-offset: 1px; }
.advance-offset__list { display: grid; gap: 0; min-width: 0; margin: 0; padding: 0; border: 0; }
.advance-offset__list legend { margin-bottom: var(--ds-space-1); padding: 0; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.advance-offset__list label { display: grid; grid-template-columns: auto minmax(0, 1fr) auto; align-items: center; gap: var(--ds-space-2); padding: var(--ds-space-2) 0; border-bottom: 1px solid var(--ds-line); cursor: pointer; }
.advance-offset__list span { display: grid; min-width: 0; font-variant-numeric: tabular-nums; }
.advance-offset__list small { color: var(--ds-muted); overflow-wrap: anywhere; }
.advance-offset__list strong { font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; white-space: nowrap; }
.advance-offset__hint { margin: var(--ds-space-1) 0 0; color: var(--ds-muted); }
</style>
