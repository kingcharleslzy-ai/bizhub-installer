<script setup lang="ts">
import { ChevronDown, ClipboardCheck } from '@lucide/vue'
import type { OfficeReferences } from '../types/business-card'
import { parseServerTime, snapshotDateTime } from '../snapshotFreshness'
defineProps<{ value?: OfficeReferences }>()
const fieldNames: Record<string, string> = {
  weight_kg: '重量(kg)', freight_fee: '运费', weight_g: '重量(g)', sold_weight_g: '销售重量(g)', original_weight_g: '原重(g)',
  growth_end_date: '提炉日期', slice_good: '合格片数', slice_defective: '次品片数',
  coated_quantity: '镀膜成品片数', uncoated_quantity: '未镀膜片数',
  count: '件数', sent_quantity: '送出数量', received_quantity: '实收数量', special_6631_quantity: '663.1数量', invoice_date: '开票日期', purchase_date: '订购日期', goods_received_date: '收货日期', reference_no: '回单/流水号', invoice_number: '发票号码', total_amount: '总金额', quantity: '数量', amount: '金额', closing_qty: '结存', opening_qty: '期初',
  purchase_qty: '购入', usage_qty: '用量', event_date: '日期',
}
const reasonLabels: Record<string, string> = {
  missing_formal_record: '正式记录尚未登记', ambiguous_target: '存在多个正式候选，身份尚未明确',
  invoice_number_missing_in_monthly_summary: '月度开票汇总未提供票号，无法定位正式发票',
  payment_identity_incomplete: '付款主体或完整日期缺失', own_company_not_recorded: '正式收款未登记本方公司，无法核对分公司账单',
  invoice_party_conflict: '发票主体与正式票据不一致', missing_formal_receipt: '尚无明确确认的正式收货分配',
  ambiguous_receipt: '多个收货实例尚未唯一定位', procurement_identity_incomplete: '订购身份信息不完整',
  procurement_plan_not_recorded: '尚无对应的正式采购计划对象', invoice_identity_incomplete: '票号或发票主体信息不完整',
}
function referenceValue(row: Record<string, unknown>): unknown {
  for (const key of ['workbook_value', 'reference_value', 'amount', 'total_amount', 'invoice_number', 'date', 'period_month']) {
    if (Object.prototype.hasOwnProperty.call(row, key)) return row[key]
  }
  return undefined
}
function explanation(row: Record<string, unknown>): string {
  const reason = String(row.reason || '')
  const base = String(row.detail || reasonLabels[reason] || (({date_mismatch: '员工资料日期与正式记录相差超过三天', value_mismatch: '员工资料与正式记录的数值不一致', amount_mismatch: '员工资料金额与正式记录不一致', weight_mismatch: '员工资料重量与正式记录不一致', quantity_mismatch: '员工资料数量与正式记录不一致', formal_invoice_inactive: '正式发票当前状态不可用于结算'} as Record<string, string>)[String(row.type)] || '该行缺少同阶段可比较的正式事实'))
  const context = [row.own_company, row.party, row.date || row.period_month].filter(Boolean).join(' · ')
  return context ? `${base}；${context}` : base
}
function display(value: unknown): string {
  if (value === null || value === undefined || value === '') return '未填写'
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}
function statusLabel(status: string) {
  return status === 'matched_existing' ? '已核对' : status === 'conflict' ? '有差异，待核实' : '尚有未核对项'
}
function statusTone(status: string) {
  return status === 'matched_existing' ? 'success' : status === 'conflict' ? 'warn' : 'neutral'
}
function stale(timestamp?: string | null) {
  const at = parseServerTime(timestamp)
  return !at || Date.now() - at.getTime() > 24 * 60 * 60 * 1000
}
</script>
<template>
  <aside v-if="value" class="office-reference" aria-label="员工资料核对">
    <p class="office-reference__title"><ClipboardCheck :size="14" aria-hidden="true" />员工资料核对</p>
    <p v-if="value.status === 'unavailable'" class="office-reference__note">资料服务暂不可用，正式记录仍正常显示。</p>
    <p v-else-if="!value.items.length" class="office-reference__note">尚无可明确关联的核对结果。</p>
    <details v-for="item in value.items" :key="`${item.group_id}:${item.stage}:${item.rows[0]?.row}`" class="office-reference__item">
      <summary><span class="office-reference__name">{{ item.title }}</span><em :class="`office-tag office-tag--${statusTone(item.status)}`">{{ statusLabel(item.status) }}</em><em v-if="stale(item.checked_at || item.snapshot_generated_at)" class="office-tag office-tag--warn">结果待刷新</em><ChevronDown class="office-reference__chevron" :size="16" aria-hidden="true" /></summary>
      <div class="office-reference__body">
        <p class="reference-source">{{ item.employee_name || '员工资料' }} · 核对快照 {{ snapshotDateTime(item.snapshot_generated_at) || '未记录' }}</p>
        <p v-if="item.checked_at">最近成功核对 {{ snapshotDateTime(item.checked_at) }}</p>
        <p v-if="item.scope === 'party_coverage'">供应方资料覆盖 · {{ item.observation_count }} 组日期/金额等观察 · {{ item.row_count }} 处原表定位（含重复月度快照）。这些资料尚未形成明确关联的正式记录。</p>
        <p>相关位置：{{ item.rows.map(row => `${row.sheet} 第 ${row.row} 行`).join('；') }}</p>
        <template v-for="section in [
          { key: 'difference', label: '核对差异', rows: item.differences.filter(d => d.type !== 'not_comparable') },
          { key: 'missing', label: '尚未明确核对的证据行', rows: item.differences.filter(d => d.type === 'not_comparable') },
        ]" :key="section.key">
        <details v-if="section.rows.length" :open="section.key === 'difference'" class="office-reference__group">
        <summary>{{ section.label }}（{{ section.rows.length }} 项）</summary>
        <div class="reference-table"><table>
          <thead><tr><th>工作表 / 行</th><th>核对项</th><th>员工资料</th><th>正式记录</th><th>说明</th></tr></thead>
          <tbody><tr v-for="(difference, index) in section.rows" :key="index">
            <td>{{ difference.sheet }} / {{ difference.row }}</td><td>{{ fieldNames[String(difference.field)] || '待核实项' }}</td>
            <td>{{ display(referenceValue(difference)) }}</td><td>{{ display(difference.formal_value) }}</td><td>{{ explanation(difference) }}</td>
          </tr></tbody>
        </table></div>
        </details>
        </template>
        <p v-if="!item.differences.length">本次已支持的核对项一致，日期允许相差三天。</p>
        <p v-if="item.truncated">结果较多，此处仅展示部分；完整内容请查看下方原件。</p>
      </div>
    </details>
  </aside>
</template>
<style scoped>
.office-reference{display:grid;gap:4px;min-width:0;color:var(--card-text,#1f1b15);font-size:var(--card-fs-caption,13px)}
.office-reference__title{display:flex;align-items:center;gap:6px;margin:0 0 2px;color:var(--card-muted,#8a8476)}
.office-reference__note{margin:0;color:var(--card-muted,#8a8476)}
.office-reference__item{border-top:1px solid var(--card-line,#ece6d9)}.office-reference__item:last-of-type{border-bottom:1px solid var(--card-line,#ece6d9)}
.office-reference__item>summary{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;min-height:44px;padding:8px 0;list-style:none;cursor:pointer}
.office-reference__item>summary::-webkit-details-marker{display:none}
.office-reference__name{min-width:0;color:var(--card-text,#1f1b15);font-size:var(--card-fs-body,15px);overflow-wrap:anywhere}
.office-reference__chevron{margin-left:auto;color:var(--card-muted,#8a8476);transition:transform var(--card-motion-fast,150ms) var(--card-ease,ease)}
.office-reference__item[open]>summary .office-reference__chevron{transform:rotate(180deg)}
.office-tag{display:inline-flex;padding:1px 8px;border-radius:999px;background:var(--card-neutral-bg,#efebe2);color:var(--card-neutral,#5d574b);font-size:var(--card-fs-tag,12px);font-style:normal;line-height:1.6;white-space:nowrap}
.office-tag--success{background:var(--card-success-bg,#e4efe6);color:var(--card-success,#2f6a46)}.office-tag--warn{background:var(--card-warn-bg,#f6ead0);color:var(--card-warn,#7a5410)}
.office-reference__body{display:grid;gap:4px;padding:0 0 12px}
.office-reference__body p{margin:0;color:var(--card-muted,#8a8476);line-height:1.6;overflow-wrap:anywhere}
.office-reference__group{margin-top:6px}.office-reference__group>summary{color:var(--card-secondary,#5d574b);cursor:pointer;line-height:1.8}
.reference-table{overflow:auto}.reference-table thead,.reference-table tbody tr:nth-child(n) td{background:transparent}.reference-table table{border-collapse:collapse;min-width:480px;width:100%}
.reference-table th{padding:6px 10px 6px 0;background:transparent;border-bottom:1px solid var(--card-line-strong,#e2dccf);color:var(--card-muted,#8a8476);font-weight:400;text-align:left;white-space:nowrap}
.reference-table td{padding:8px 10px 8px 0;border-bottom:1px solid var(--card-line,#ece6d9);color:var(--card-text,#1f1b15);text-align:left;vertical-align:top}
</style>
