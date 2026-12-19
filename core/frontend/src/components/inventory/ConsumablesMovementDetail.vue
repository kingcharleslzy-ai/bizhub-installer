<script setup lang="ts">
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { computed } from 'vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import { useDoc } from 'frappe-ui'
import { humanRemarks, sayDay } from '@/erpnext/documents'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import type { Movement } from '@/erpnext/consumables'

interface EntryLine {
  name: string
  item_code: string
  item_name: string
  s_warehouse?: string
  t_warehouse?: string
}
interface Entry {
  name: string
  stock_entry_type?: string
  remarks?: string
  items: EntryLine[]
}
const props = defineProps<{
  movement: Movement
  itemName: string
  warehouseNames: Record<string, string>
}>()

const doc = useDoc<Entry>({ doctype: props.movement.voucher_type, name: props.movement.voucher_no })
const sourceOrigin = useDocumentSourceOrigin(() => doc.doc
  ? { doc: doc.doc as unknown as Record<string, unknown>, doctype: props.movement.voucher_type }
  : null)
const detail = computed(() => doc.doc?.items?.find((item) => item.item_code === props.movement.item_code))
const remarks = computed(() => humanRemarks(doc.doc?.remarks))
</script>


<template>
  <ReadBlock :reads="{ data: doc.doc, error: doc.error, loading: doc.loading, reload: doc.reload }" label="流水原单">
    <section v-if="doc.doc" class="inventory-detail-section">
      <p class="consumables-detail-tags">
        <UiTag :meaning="movement.actual_qty > 0 ? 'done' : 'plan'">{{ doc.doc.stock_entry_type || '盘点' }}</UiTag>
        <UiSourceTag :origin="sourceOrigin" />
      </p>
      <dl class="inv-detail-grid">
        <dt>物料</dt><dd>{{ detail?.item_name || itemName }}</dd>
        <dt>过账日期</dt><dd>{{ sayDay(movement.posting_date) }} {{ movement.posting_time }}</dd>
        <dt>变动数量</dt><dd>{{ fmtNumber(movement.actual_qty, 3) }} {{ sayUom(movement.stock_uom) }}</dd>
        <dt>变动后结存</dt><dd>{{ fmtNumber(movement.qty_after_transaction, 3) }} {{ sayUom(movement.stock_uom) }}</dd>
        <template v-if="detail?.s_warehouse"><dt>来源车间</dt><dd>{{ warehouseNames[detail.s_warehouse] || detail.s_warehouse }}</dd></template>
        <template v-if="detail?.t_warehouse"><dt>调入车间</dt><dd>{{ warehouseNames[detail.t_warehouse] || detail.t_warehouse }}</dd></template>
        <template v-if="remarks"><dt>备注</dt><dd>{{ remarks }}</dd></template>
      </dl>
      <NativeDocEditPanel view :doctype="movement.voucher_type" :name="movement.voucher_no" @saved="doc.reload()" />
    </section>
  </ReadBlock>
  <ErpnextOriginals view="inventory" :doctype="movement.voucher_type" :name="movement.voucher_no" />
</template>
