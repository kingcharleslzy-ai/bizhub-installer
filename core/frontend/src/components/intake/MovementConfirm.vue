<script setup lang="ts">
// 读单给的一份收发退建议：逐行改本次数量，先预演看原单已收和剩余，再带预演指纹确认（#4279 的正式口）。
// 超过剩余的数量当场拦住、说清剩多少；改了数量必须重新预演，不静默跳过预演。
import { computed, reactive } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import type { FulfillmentMovement } from '@/api'
import { MOVEMENT_LABELS, useMovementConfirm } from '@/erpnext/directIntake'
import { writeReady } from '@/erpnext/write/gate'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'

const props = defineProps<{ receipt: number; movement: FulfillmentMovement; suggestion: Record<string, any> }>()
const emit = defineEmits<{ recorded: [] }>()

const kind = computed(() => MOVEMENT_LABELS[props.movement.record_type] || '收发货')
const remainLabel = computed(() => props.movement.record_type === 'purchase_receipt' ? '剩余可收'
  : props.movement.record_type === 'sales_return' ? '剩余可退' : '剩余可发')
const DOCTYPE_LABELS: Record<string, string> = { 'Purchase Receipt': '采购收货单', 'Delivery Note': '发货单', 'Sales Invoice': '销售单' }

// 读单建议里每行的原单余量（只读岗核过）；本人可改本次数量。
const suggested = computed(() => new Map(((props.suggestion?.lines || []) as Record<string, string>[]).map((row) => [row.line, row])))
const qty = reactive<Record<string, string>>(Object.fromEntries(props.movement.lines.map((line) => [line.line, String(line.qty)])))
const confirm = useMovementConfirm()

// 拒收数量（读单建议原样带过来，本人不在这里改）和本次数量一起占原单余量，和后端同一口径。
const rejected = (line: FulfillmentMovement['lines'][number]) => Number(line.rejected_qty || 0)
const overLines = computed(() => props.movement.lines.filter((line) => {
  const available = suggested.value.get(line.line)?.available
  return available != null && Number(qty[line.line]) + rejected(line) > Number(available)
}))
const invalid = computed(() => props.movement.lines.some((line) => !/^\d+(\.\d{1,6})?$/.test(String(qty[line.line]).trim()))
  || props.movement.lines.every((line) => !Number(qty[line.line]) && !rejected(line)))
const edited = computed<FulfillmentMovement>(() => ({
  ...props.movement,
  lines: props.movement.lines.map((line) => ({ ...line, qty: String(qty[line.line]).trim() })),
}))
const hasRejected = computed(() => (confirm.preview.value?.lines || []).some((row) => Number(row.rejected_qty || 0)))
function changed() { confirm.clear() }
const num = (value?: string | null) => value == null || value === '' ? '—' : fmtNumber(Number(value), 6)
async function apply() {
  await confirm.apply(props.receipt, edited.value)
  if (confirm.result.value) emit('recorded')
}
</script>

<template>
  <section class="movement" :aria-label="`${kind}建议`">
    <header class="movement__head">
      <UiTag meaning="notice">{{ kind }}</UiTag>
      <strong>原单 {{ movement.original }}</strong>
      <span>凭证 {{ movement.voucher }}</span>
    </header>

    <div class="movement__lines">
      <label v-for="line in movement.lines" :key="line.line" class="movement__line">
        <span class="movement__item">{{ suggested.get(line.line)?.item_code || line.line }}</span>
        <span class="movement__left">{{ remainLabel }} {{ num(suggested.get(line.line)?.available) }} {{ sayUom(suggested.get(line.line)?.uom) }}<template v-if="rejected(line)"> · 拒收 {{ num(line.rejected_qty) }}</template></span>
        <span class="movement__qty">本次
          <input v-model="qty[line.line]" inputmode="decimal" :readonly="!writeReady" :aria-label="`${suggested.get(line.line)?.item_code || line.line} 本次数量`"
            :aria-invalid="overLines.includes(line)" @input="changed" />
        </span>
      </label>
    </div>
    <p v-for="line in overLines" :key="line.line" class="movement__error" role="alert">
      {{ suggested.get(line.line)?.item_code || line.line }} {{ rejected(line) ? '本次加拒收' : '' }}超过{{ remainLabel }} {{ num(suggested.get(line.line)?.available) }}，不能超量办理
    </p>

    <template v-if="confirm.preview.value">
      <p v-if="confirm.preview.value.status === 'recorded'" class="movement__done">
        这张凭证已记在{{ DOCTYPE_LABELS[confirm.preview.value.doctype || ''] || '' }} {{ confirm.preview.value.document }}，不会再记一次
      </p>
      <table v-else class="movement__table" aria-label="预演结果">
        <thead><tr><th>货品</th><th>原单</th><th>{{ remainLabel }}</th><th>本次</th><th v-if="hasRejected">拒收</th><th>办完还剩</th></tr></thead>
        <tbody>
          <tr v-for="row in confirm.preview.value.lines || []" :key="row.line">
            <td>{{ row.item_code }}</td><td>{{ num(row.ordered) }}</td><td>{{ num(row.available) }}</td>
            <td>{{ num(row.qty) }} {{ sayUom(row.uom) }}</td><td v-if="hasRejected">{{ num(row.rejected_qty) }}</td><td>{{ num(row.remaining) }}</td>
          </tr>
        </tbody>
      </table>
      <p v-if="confirm.preview.value.status === 'preview' && confirm.preview.value.total" class="movement__total">
        合计 {{ num(confirm.preview.value.total) }} {{ confirm.preview.value.currency }}<template v-if="Number(confirm.preview.value.taxes)">（含税费 {{ num(confirm.preview.value.taxes) }}）</template>
      </p>
    </template>
    <p v-if="confirm.error.value" class="movement__error" role="alert">{{ confirm.error.value }}</p>
    <p v-if="confirm.result.value" class="movement__done" role="status">
      已记成{{ DOCTYPE_LABELS[confirm.result.value.doctype] || '' }} {{ confirm.result.value.document }}<template v-if="confirm.result.value.evidence !== 'attached'">，原件待补挂</template>
    </p>

    <!-- 记账走页面写账唯一门禁：手机页和没有写账资格的账号只看建议，不出预演和确认。 -->
    <div v-if="writeReady && !confirm.result.value" class="movement__actions">
      <UiButton :disabled="Boolean(confirm.busy.value) || invalid || overLines.length > 0" @click="confirm.runPreview(receipt, edited)">
        {{ confirm.busy.value === 'preview' ? '正在预演…' : confirm.preview.value ? '重新预演' : '先预演' }}
      </UiButton>
      <UiButton v-if="confirm.preview.value?.status === 'preview'" variant="primary"
        :disabled="Boolean(confirm.busy.value) || !confirm.preview.value.preview_hash || overLines.length > 0" @click="apply">
        {{ confirm.busy.value === 'apply' ? '正在确认…' : `确认${kind}` }}
      </UiButton>
    </div>
  </section>
</template>

<style scoped>
.movement { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3) var(--ds-space-4); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); }
.movement__head { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 10px; font-size: var(--ds-fs-caption); color: var(--ds-secondary); }
.movement__head strong { color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.movement__lines { display: grid; gap: 6px; }
.movement__line { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 2px 10px; align-items: center; min-height: 44px; }
.movement__item { overflow-wrap: anywhere; font-size: var(--ds-fs-body); }
.movement__left { grid-column: 1; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.movement__qty { grid-column: 2; grid-row: 1 / span 2; display: inline-flex; align-items: center; gap: 6px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.movement__qty input { width: 88px; min-height: 40px; padding: 0 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px; text-align: right; }
.movement__qty input[aria-invalid='true'] { border-color: var(--ds-danger); }
.movement__table { width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.movement__table th, .movement__table td { padding: 6px 4px; border-bottom: 1px solid var(--ds-line); text-align: right; }
.movement__table th:first-child, .movement__table td:first-child { text-align: left; overflow-wrap: anywhere; }
.movement__table th { color: var(--ds-muted); font-weight: var(--ds-weight-regular); }
.movement__total { margin: 0; font-size: var(--ds-fs-caption); color: var(--ds-secondary); text-align: right; }
.movement__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.movement__done { margin: 0; color: var(--ds-success); font-size: var(--ds-fs-caption); }
.movement__actions { display: flex; flex-wrap: wrap; gap: 10px; }
</style>
