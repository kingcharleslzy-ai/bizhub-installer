<script setup lang="ts">
import { ref } from 'vue'
import { fmtAmount, fmtMoney, formatDecimalMoney } from '@/utils/salesDisplay'
import FieldError from '@/components/ui/FieldError.vue'
import { vClamp, type FormGuard } from '@/utils/formGuard'

export interface Candidate {
  key: string
  text: string
  room?: number
  current?: number
}
const props = defineProps<{
  candidates: Candidate[]; roomLabel?: string; targetLabel?: string; view?: 'sales' | 'customer' | 'supplier'
  /** 这笔款一共能分多少（到账金额、所选未分配收付款的余额）；没填就只按每张单的上限截。 */
  budget?: number | null
  guard?: FormGuard
}>()
const amounts = defineModel<Record<string, number | string>>({ required: true })

// 每行最多能填：这张单还能挂的，和这笔款除去别的行后还剩的，取小的。填超了当场改成它，点上限文字一键填满。
function rowMax(row: Candidate) {
  const room = row.room ?? Infinity
  if (props.budget == null || !(props.budget > 0)) return room
  const others = props.candidates.reduce((sum, other) => other.key === row.key ? sum : sum + (Number(amounts.value[other.key]) || 0), 0)
  return Math.max(0, Math.min(room, Math.round((props.budget - others) * 100) / 100))
}
const clamped = ref<{ key: string; value: number } | null>(null)
let clampTimer: ReturnType<typeof setTimeout> | undefined
function clampOf(row: Candidate) {
  const max = rowMax(row)
  return {
    min: 0, max: Number.isFinite(max) ? max : null,
    onClamp: (value: number, bound: 'max' | 'min') => {
      if (bound !== 'max') return
      clamped.value = { key: row.key, value }
      clearTimeout(clampTimer)
      clampTimer = setTimeout(() => { clamped.value = null }, 2000)
    },
  }
}
function fill(row: Candidate) {
  const max = rowMax(row)
  if (Number.isFinite(max)) amounts.value[row.key] = Math.round(max * 100) / 100
}
const fillable = (row: Candidate) => Number.isFinite(rowMax(row)) && rowMax(row) > 0
const bind = (row: Candidate) => props.guard ? props.guard.bind(`alloc:${row.key}`) : {}
</script>

<script lang="ts">
function exceedsRoom(row: Candidate, value: number | string | undefined) {
  return row.room != null && (Number(value) || 0) > row.room + 0.005
}

export function overRoom(candidates: Candidate[], amounts: Record<string, number | string>, roomLabel: string) {
  const row = candidates.find((candidate) => exceedsRoom(candidate, amounts[candidate.key]))
  return row ? `“${row.text}”填了 ${fmtMoney(Number(amounts[row.key]))}，超过${roomLabel} ${fmtMoney(row.room)}。` : ''
}

/** 分配行逐行的错（填超这张单的上限、填负数），键是 alloc:单号，和 AllocationRows 的 guard 对上。 */
export function allocationErrors(candidates: Candidate[], amounts: Record<string, number | string>, roomLabel: string, money = fmtMoney) {
  return Object.fromEntries(candidates.flatMap((row) => {
    const value = Number(amounts[row.key]) || 0
    if (value < 0) return [[`alloc:${row.key}`, '填正数；填 0 或留空就是不挂。']]
    return exceedsRoom(row, amounts[row.key]) ? [[`alloc:${row.key}`, `超过${roomLabel} ${money(row.room)}。`]] : []
  }))
}
</script>

<template>
  <div class="allocation-rows" :data-field="guard ? 'allocations' : undefined">
  <ul v-if="view === 'customer'" class="sales-allocation-rows">
    <li v-for="row in candidates" :key="row.key">
      <div>
        <p>{{ row.text }}</p>
        <p><button v-if="fillable(row)" type="button" class="allocation-fill" :title="`填满 ${fmtMoney(rowMax(row))}`" @click="fill(row)">{{ roomLabel }} {{ fmtMoney(row.room) }}</button>
          <template v-else>{{ roomLabel }} {{ fmtMoney(row.room) }}</template><span v-if="row.current"> · 现在挂着 {{ fmtMoney(row.current) }}</span></p>
        <p v-if="clamped?.key === row.key" class="allocation-clamped" role="status">已按上限 {{ fmtMoney(clamped.value) }} 填入</p>
        <FieldError v-if="guard" :guard="guard" :name="`alloc:${row.key}`" />
      </div>
      <input v-model="amounts[row.key]" v-clamp="clampOf(row)" v-bind="bind(row)" type="number" min="0" step="0.01" placeholder="0" :aria-label="`分配金额：${row.text}`" />
    </li>
  </ul>
  <template v-else-if="view === 'sales'">
    <table v-if="candidates.length">
      <thead><tr><th>{{ targetLabel || '销售单' }}</th><th v-if="roomLabel">{{ roomLabel }}</th><th>挂接金额</th></tr></thead>
      <tbody>
        <tr v-for="row in candidates" :key="row.key">
          <td>{{ row.text }}</td>
          <td v-if="roomLabel"><button v-if="row.room != null && fillable(row)" type="button" class="allocation-fill" :title="`填满 ${formatDecimalMoney(rowMax(row))}`" @click="fill(row)">{{ formatDecimalMoney(row.room) }}</button>
            <template v-else>{{ row.room == null ? '—' : formatDecimalMoney(row.room) }}</template></td>
          <td><input v-model="amounts[row.key]" v-clamp="clampOf(row)" v-bind="bind(row)" type="number" min="0" step="0.01" :aria-label="'挂接金额 ' + row.text" />
            <small v-if="clamped?.key === row.key" class="allocation-clamped" role="status">已按上限填入</small>
            <FieldError v-if="guard" :guard="guard" :name="`alloc:${row.key}`" /></td>
        </tr>
      </tbody>
    </table>
  </template>
  <template v-else-if="view === 'supplier'">
    <div v-for="row in candidates" :key="row.key" class="allocation">
      <span>{{ row.text }}<small><button v-if="fillable(row)" type="button" class="allocation-fill" :title="`填满 ${formatDecimalMoney(rowMax(row))} 元`" @click="fill(row)">最多可挂 {{ formatDecimalMoney(row.room) }} 元</button>
        <template v-else>最多可挂 {{ formatDecimalMoney(row.room) }} 元</template><span v-if="row.current"> · 已挂 {{ formatDecimalMoney(row.current) }} 元</span></small>
        <small v-if="clamped?.key === row.key" class="allocation-clamped" role="status">已按上限 {{ formatDecimalMoney(clamped.value) }} 元填入</small>
        <FieldError v-if="guard" :guard="guard" :name="`alloc:${row.key}`" /></span>
      <input v-model="amounts[row.key]" v-clamp="clampOf(row)" v-bind="bind(row)" type="number" min="0" step="0.01" placeholder="0" :aria-label="`挂接金额：${row.text}`" />
    </div>
  </template>
  <ul v-else class="purchase-allocations">
    <li v-for="row in candidates" :key="row.key">
      <div class="purchase-allocations__row">
        <span>{{ row.text }}</span>
        <small><button v-if="row.room != null && fillable(row)" type="button" class="allocation-fill" :title="`填满 ${fmtAmount(rowMax(row))}`" @click="fill(row)">{{ roomLabel }} {{ fmtAmount(row.room) }}</button>
          <span v-else-if="row.room != null">{{ roomLabel }} {{ fmtAmount(row.room) }}</span>
          <span v-if="row.current"> · 已挂 {{ fmtAmount(row.current) }}</span>
          <span v-if="clamped?.key === row.key" class="allocation-clamped" role="status"> · 已按上限填入</span></small>
        <input v-model.number="amounts[row.key]" v-clamp="clampOf(row)" v-bind="bind(row)" type="number" step="0.01" min="0" placeholder="0" :aria-label="`挂接金额：${row.text}`">
        <FieldError v-if="guard" :guard="guard" :name="`alloc:${row.key}`" />
      </div>
    </li>
  </ul>
  </div>
</template>

<style scoped>
.allocation-rows { min-width: 0; }
.purchase-allocations { margin: 0; padding: 0; list-style: none; }
.purchase-allocations li { padding: var(--ds-space-2) 0; border-bottom: 1px solid var(--ds-line); }
.purchase-allocations__row { display: grid; gap: var(--ds-space-1); grid-template-columns: minmax(0, 1fr) minmax(60px, 95px); align-items: start; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.purchase-allocations small { grid-column: 1; color: var(--ds-secondary); }
.purchase-allocations input { grid-area: 1 / 2 / 3 / 3; }
.purchase-allocations .field-error { grid-column: 1 / -1; }
.allocation { display: grid; gap: 4px; grid-template-columns: 1fr 8rem; align-items: center; padding-block: var(--ds-space-2); border-bottom: 1px solid var(--ds-line); }
.allocation small { display: block; color: var(--ds-muted); }
/* 上限文字可点：点一下把这一行填满。样子仍是那行灰字，只加虚线下划线提示能点。 */
.allocation-fill { padding: 0; border: 0; background: none; color: inherit; font: inherit; text-decoration: underline dotted; text-underline-offset: 3px; cursor: pointer; }
.allocation-fill:hover { color: var(--ds-link); }
.allocation-fill:focus-visible { outline: 2px solid var(--ds-focus, var(--ds-accent)); outline-offset: 1px; }
.allocation-clamped { color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
</style>
