<script setup lang="ts">
import { reactive } from 'vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import type { BatchMove } from '../erpnext/inventory'
import type { CrystalSale } from '../erpnext/crystalProfile'

defineEmits<{ saved: [] }>()
defineProps<{ editLabel?: string; readonly?: boolean; rows: { where: string; transfer: boolean; move: BatchMove; what: string; qty: string; remarks?: string; sale?: CrystalSale }[] }>()
const opened = reactive(new Set<string>())
</script>

<template>
  <p v-if="!rows.length">暂无记录。</p>
  <details v-for="{ move, what, qty, remarks, sale, where, transfer } in rows" :key="move.name" class="movement"
    @toggle="($event.target as HTMLDetailsElement).open && opened.add(move.name)">
    <summary>
      <time>{{ move.posting_datetime.slice(0, 10) }}</time>
      <span>{{ what }}</span>
      <strong>{{ qty }}</strong>
      <NativeDocEditPanel v-if="editLabel && !readonly" :doctype="move.voucher_type" :name="move.voucher_no" :label="editLabel" @saved="$emit('saved')" />
    </summary>
    <p v-if="!transfer">{{ move.type_of_transaction === 'Inward' ? '入库' : '出库' }} · {{ where }}</p>
    <p v-if="remarks">{{ remarks }}</p>
    <p v-if="sale?.po_no">客户订单号 {{ sale.po_no }}</p>
    <p v-for="number in [...new Set(sale?.items?.filter((item) => item.serial_and_batch_bundle === move.name
      || (!item.serial_and_batch_bundle && !!item.batch_no && move.entries?.some((row) => row.batch_no === item.batch_no)))
      .map((item) => item.bizhub_customer_shipment_no).filter(Boolean))]" :key="number">
      客户发货编号 {{ number }}
    </p>
    <div class="movement-links">
      <RouterLink v-if="sale?.customer" :to="{ path: '/sales/customer', query: { customer: sale.customer } }">客户主页</RouterLink>
      <RouterLink v-if="sale?.lr_no" :to="{ path: '/logistics', query: { q: sale.lr_no } }">{{ sale.transporter_name || '运单' }} {{ sale.lr_no }}</RouterLink>
      <NativeDocEditPanel view :readonly="readonly" :doctype="move.voucher_type" :name="move.voucher_no" label="查看原单" @saved="$emit('saved')" />
    </div>
    <ErpnextOriginals v-if="opened.has(move.name)" :doctype="move.voucher_type" :name="move.voucher_no" />
  </details>
</template>

<style scoped>
.movement { padding-block: var(--ds-space-2); border-bottom: 1px solid var(--ds-line); }
summary { cursor: pointer; }
summary time { color: var(--ds-secondary); margin-inline: var(--ds-space-2); }
summary strong { float: right; }
.movement-links { display: flex; flex-wrap: wrap; gap: var(--ds-space-3); }
</style>
