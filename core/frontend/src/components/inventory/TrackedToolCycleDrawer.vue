<script setup lang="ts">
import { computed } from 'vue'
import BusinessDetailDrawer from '@bizhub-shared/components/BusinessDetailDrawer.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { humanRemarks } from '@/erpnext/documents'

type Workstation = string | number | null | undefined
type Weighing = { date: string; weight_g: string | number | null }

interface ToolCard {
  item_name: string
  weight_g: number | null
  in_stock: boolean
  latest: Weighing | null
  loss_g: number | null
  loss_note: string | null
  location: { workstation?: Workstation; status: string; label: string | null; snapshot: string } | null
  cycles: {
    inbound_date: string
    inbound_g: number | null
    start: string
    outbound_date: string | null
    outbound_g: number | null
    days: number | null
    change_g: number | null
  }[]
  weighings: (Weighing & { remarks: string | null })[]
}

const props = withDefaults(defineProps<{
  read: { data: ToolCard | null; loading?: boolean; error?: unknown; reload?: () => unknown }
  label?: string
  backLabel?: string | null
  categoryTitle?: string
  defaultShortName?: string
  readLabel?: string
  unit?: string
  formatWorkstation?: (workstation: Workstation) => string
  ruleNote: string
}>(), {
  categoryTitle: '周转器具',
  defaultShortName: '器具',
  readLabel: '这件周转器具的记录',
  unit: 'g',
  formatWorkstation: (ws: Workstation) => ws ? `工位 ${ws}` : '闲置',
})
const emit = defineEmits<{ close: []; back: [] }>()

const data = computed(() => props.read.data)

// 克重照来源原值显示（不补尾零、不先四舍五入）；变化带正负号。
const weight = (value: unknown) => (value == null || value === '' ? '—' : `${Number(value)} ${props.unit}`)
const change = (value: number | null) => (value == null ? '—' : `${value > 0 ? '+' : ''}${Number(value.toFixed(6))} ${props.unit}`)

const title = computed(() => `${data.value?.item_name || props.label || props.defaultShortName} · ${props.categoryTitle}`)
const subtitle = computed(() => (data.value?.weight_g != null ? `当前重量 ${weight(data.value.weight_g)}` : '历次同编号入库至出库'))
const status = computed(() => (data.value ? (data.value.in_stock ? '在库' : '不在库') : null))

const keyNumbers = computed(() => {
  const row = data.value
  if (!row?.latest) return []
  return [
    { label: '最近称重', value: weight(row.latest.weight_g) },
    ...(row.loss_g != null ? [{ label: '使用损耗', value: change(row.loss_g) }] : []),
  ]
})

const location = computed(() => {
  const where = data.value?.location
  if (!where) return '未登记'
  const place = props.formatWorkstation(where.workstation)
  const text = where.status === 'current' ? place : `快照记录 ${place}，${where.label}`
  return `${text}（${where.snapshot} 盘点）`
})

const weighingFacts = computed(() => {
  const row = data.value
  if (!row) return []
  return [
    { label: '账上重量', value: weight(row.weight_g) },
    { label: '最近称重', value: row.latest ? `${weight(row.latest.weight_g)}（${row.latest.date}）` : '—' },
    { label: '使用损耗', value: row.loss_g != null ? change(row.loss_g) : row.loss_note ? `—（${row.loss_note}）` : '—' },
    { label: '盘点位置', value: location.value },
    { label: '口径', value: props.ruleNote },
  ]
})
</script>

<template>
  <BusinessDetailDrawer :visible="true" :title="title" :subtitle="subtitle" :status-label="status"
    :back-label="backLabel" @back="emit('back')" @close="emit('close')">
    <ReadBlock :reads="read" :label="readLabel">
      <div v-if="data" class="tool-cycle">
        <dl v-if="keyNumbers.length" class="tool-cycle__numbers">
          <div v-for="number in keyNumbers" :key="number.label">
            <dt>{{ number.label }}</dt>
            <dd>{{ number.value }}</dd>
          </div>
        </dl>
        <p class="tool-cycle__muted">盘点所在：{{ location }}</p>

        <h3 class="tool-cycle__title">入库至出库记录</h3>
        <p class="tool-cycle__muted">同编号入库至随后出库的在库/使用天数；盘点不另起一轮。</p>
        <p v-if="!data.cycles.length" class="tool-cycle__muted">暂无同编号入库或出库记录。</p>
        <table v-else class="tool-cycle__table">
          <thead><tr><th>入库日期</th><th>入库重量</th><th>出库日期</th><th>出库重量</th><th>在库/使用</th><th>重量变化</th></tr></thead>
          <tbody>
            <tr v-for="row in data.cycles" :key="row.inbound_date">
              <td class="num">{{ row.inbound_date }}<small v-if="row.start !== '入库'">{{ row.start }}</small></td>
              <td class="num">{{ weight(row.inbound_g) }}</td>
              <td class="num">{{ row.outbound_date || '在库' }}</td>
              <td class="num">{{ weight(row.outbound_g) }}</td>
              <td class="num">{{ row.days != null ? `${row.days} 天` : '—' }}</td>
              <td class="num">{{ change(row.change_g) }}</td>
            </tr>
          </tbody>
        </table>

        <h3 class="tool-cycle__title">称重记录</h3>
        <dl class="tool-cycle__facts">
          <template v-for="fact in weighingFacts" :key="fact.label">
            <dt>{{ fact.label }}</dt>
            <dd>{{ fact.value }}</dd>
          </template>
        </dl>
        <p v-if="!data.weighings.length" class="tool-cycle__muted">暂无盘点称重记录。</p>
        <table v-else class="tool-cycle__table">
          <thead><tr><th>称重日期</th><th>称重</th><th>备注</th></tr></thead>
          <tbody>
            <tr v-for="(row, index) in data.weighings" :key="`${row.date}:${index}`">
              <td class="num">{{ row.date }}</td>
              <td class="num">{{ weight(row.weight_g) }}</td>
              <td>{{ humanRemarks(row.remarks) || '—' }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </ReadBlock>
  </BusinessDetailDrawer>
</template>

<style scoped>
.tool-cycle {
  display: grid;
  gap: var(--ds-space-3);
}

.tool-cycle__numbers {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(7.5rem, 1fr));
  gap: var(--ds-space-2);
  margin: 0;
}

.tool-cycle__numbers div {
  padding: var(--ds-space-2) var(--ds-space-3);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
}

.tool-cycle__numbers dt {
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.tool-cycle__numbers dd {
  margin: 2px 0 0;
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
  font-variant-numeric: tabular-nums;
}

.tool-cycle__title {
  margin: var(--ds-space-2) 0 0;
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}

.tool-cycle__muted {
  margin: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}

.tool-cycle__facts {
  display: grid;
  grid-template-columns: 5.5rem minmax(0, 1fr);
  gap: var(--ds-space-2) var(--ds-space-3);
  margin: 0;
  font-size: var(--ds-fs-body);
}

.tool-cycle__facts dt {
  color: var(--ds-muted);
}

.tool-cycle__facts dd {
  margin: 0;
}

.tool-cycle__table {
  width: 100%;
  border-collapse: collapse;
  font-size: var(--ds-fs-body);
}

.tool-cycle__table th {
  padding: 6px var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line-strong);
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-regular);
  text-align: left;
}

.tool-cycle__table td {
  padding: 6px var(--ds-space-2);
  border-bottom: 1px solid var(--ds-line);
  vertical-align: top;
}

.tool-cycle__table td small {
  display: block;
  color: var(--ds-secondary);
  font-size: var(--ds-fs-caption);
}

.tool-cycle__table .num {
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
}
</style>
