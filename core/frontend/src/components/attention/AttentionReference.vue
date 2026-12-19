<script setup lang="ts">
// 待办挂的（或说明里写着的）那张单据：直读 ERPNext 原单，按单据类型显示几栏关键内容（栏位照 erpnext/attention.ts 的 DOCUMENT_FIELDS）。
// “打开原单据”：优先用桌面版能对准这张单的页面，其余在客户端查看原单。
import UiButton from '@/components/ui/UiButton.vue'
import { computed } from 'vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import CrystalProfileLink from '@bizhub-shared/components/CrystalProfileLink.vue'
import { crystalIdOf, type DocLine } from '@/erpnext/lineDetails'
import { DOCUMENT_FIELDS, DOCUMENT_LABELS, isCrystalId, useReferenceDoc } from '@/erpnext/attention'
import { SAYINGS } from '@/erpnext/sayings'
import { activityKind, pinpointPage } from '@/erpnext/companyActivity'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { humanRemarks, shortDate, sayStatus } from '@/erpnext/documents'
import { batchLabel } from '@/erpnext/inventory'

const props = defineProps<{ doctype: string; name: string; compact?: boolean }>()
const BATCH_FIELDS = new Set(['batch', 'batch_no', 'crystal_batch'])
const doc = useReferenceDoc(props.doctype, props.name)
const fields = computed(() => (DOCUMENT_FIELDS[props.doctype] || [])
  // 自带的英文说法（状态、库存凭证类型）说成中文，不露英文。
  .map(([field, label]) => {
    const raw = doc.doc?.[field]
    // 批次栏（链到批次的）只写业务编号，不露迁移时加的内部前缀和尾号。
    if (typeof raw === 'string' && BATCH_FIELDS.has(field)) return { label, value: batchLabel({ name: raw }) }
    return { label, value: typeof raw === 'string' ? sayStatus(raw) : raw }
  })
  .filter((row) => row.value !== null && row.value !== undefined && row.value !== ''))
const label = computed(() => DOCUMENT_LABELS[props.doctype] || props.doctype)
// 销售流水按日期筛选，发货单的原单入口需要直接打开这一张。
const target = computed(() => pinpointPage(props.doctype, props.name, doc.doc || {}))
const compactSummary = computed(() => {
  const row = doc.doc || {}
  const date = String(row.posting_date || row.transaction_date || row.business_date || row.invoice_date || '')
  const action = props.doctype === 'Stock Entry' ? sayStatus(String(row.stock_entry_type || row.purpose || ''))
    : SAYINGS[activityKind(props.doctype, row)].short(row)
  const party = row.customer || row.supplier || row.party || row.workstation
  return [date && shortDate(date), humanRemarks(action) || DOCUMENT_LABELS[props.doctype] || '关联单据', party].filter(Boolean).join(' · ')
})
const crystals = computed(() => {
  const row = doc.doc || {}
  const items = Array.isArray(row.items) ? row.items as DocLine[] : []
  return [...new Set([row.batch, row.crystal_batch, row.batch_no, ...items.map(item => item.batch_no)]
    .map(batch => crystalIdOf(String(batch || ''))).filter(isCrystalId))]
})
</script>

<template>
  <ReadBlock v-if="compact" :reads="doc" label="关联单据">
    <p>{{ compactSummary }}
      <CrystalProfileLink v-for="crystal in crystals" :key="crystal" :crystal-id="crystal" default-step="inbound" />
      · <RouterLink v-if="target" :to="target">看原单</RouterLink><NativeDocEditPanel v-else view :doctype="doctype" :name="name" label="看原单" @saved="doc.reload()" /></p>
  </ReadBlock>
  <section v-else class="attention-reference" :aria-label="label">
    <header class="attention-reference__head">
      <h4>{{ label }}</h4>
      <span class="attention-reference__open">
        <UiButton v-if="target" :to="target">打开原单据</UiButton>
        <NativeDocEditPanel v-else view :doctype="doctype" :name="name" label="打开原单据" @saved="doc.reload()" />
      </span>
    </header>
    <ReadBlock :reads="doc" :label="label">
      <dl v-if="fields.length" class="attention-reference__facts">
        <template v-for="row in fields" :key="row.label">
          <dt>{{ row.label }}</dt>
          <dd>{{ row.value }}</dd>
        </template>
      </dl>
      <p v-else class="attention-reference__empty">这张单据上没有可显示的内容。</p>
    </ReadBlock>
  </section>
</template>

<style scoped>
.attention-reference {
  display: grid;
  gap: var(--ds-space-2);
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
}

.attention-reference__head {
  display: flex;
  flex-wrap: wrap;
  align-items: baseline;
  justify-content: space-between;
  gap: var(--ds-space-2) var(--ds-space-3);
}

.attention-reference h4 {
  margin: 0;
  font-size: var(--ds-fs-body);
  font-weight: var(--ds-weight-medium);
}

.attention-reference__open {
  display: inline-flex;
  flex-wrap: wrap;
  align-items: baseline;
  gap: var(--ds-space-3);
  font-size: var(--ds-fs-caption);
}

.attention-reference__facts {
  display: grid;
  grid-template-columns: 6rem minmax(0, 1fr);
  gap: var(--ds-space-1) var(--ds-space-3);
  margin: 0;
  font-size: var(--ds-fs-body);
}

.attention-reference__facts dt {
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
  padding-top: 1px;
}

.attention-reference__facts dd {
  margin: 0;
  overflow-wrap: anywhere;
  font-variant-numeric: tabular-nums;
}

.attention-reference__empty {
  margin: 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}
</style>
