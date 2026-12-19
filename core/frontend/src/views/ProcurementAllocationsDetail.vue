<script setup lang="ts">
import { computed } from 'vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { sayPurchase, usePurchaseTargets, type Allocation } from '@/erpnext/procurement'
import { fmtAmount } from '@/utils/salesDisplay'

const props = defineProps<{ allocations: Allocation[] }>()
const targets = usePurchaseTargets([...new Set(props.allocations.map((row) => row.reference_name))])
const byName = computed(() => new Map((targets.data || []).map((row) => [row.name, row])))
</script>

<template>
  <ReadBlock :reads="targets" label="分配到的采购应付单">
    <ul>
      <li v-for="(row, index) in allocations" :key="index">
        <RouterLink v-if="byName.get(row.reference_name)" :to="{ path: '/procurement', query: {
          year: byName.get(row.reference_name)?.posting_date.slice(0, 4), sel: `Purchase Invoice:${row.reference_name}`,
        } }">{{ sayPurchase(byName.get(row.reference_name)!) }}</RouterLink>
        <span v-else>关联的采购应付单</span>
        · 分配 {{ fmtAmount(row.allocated_amount) }}
      </li>
    </ul>
  </ReadBlock>
</template>
