<script setup lang="ts">
import { onMounted } from 'vue'
import InventoryLedgerFrame from '@/components/InventoryLedgerFrame.vue'
import ConsumablesInventoryLedger from '@/components/inventory/ConsumablesInventoryLedger.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { consumablesConfig } from '@/erpnext/inventoryProfile'
import { ensureErpnextSession } from '@/erpnext/session'

onMounted(() => { void ensureErpnextSession() })
</script>

<template>
  <ConsumablesInventoryLedger v-if="consumablesConfig" :config="consumablesConfig" />
  <InventoryLedgerFrame v-else title="耗材" meta-text="" card-label="耗材台账">
    <ReadBlock :reads="[]" label="耗材配置"><p class="inv-empty">本站还没配置耗材仓库。</p></ReadBlock>
  </InventoryLedgerFrame>
</template>
