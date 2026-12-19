<script setup lang="ts">
// 销售异常（W70）：读全公司唯一异常清单的销售模块视图，页面结构与其他模块异常页共用。
// ?crystal_id= 预填搜索；?anomaly_type= 只看这一类异常（可去掉）。
import { computed } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import AttentionWorkbench from '../components/attention/AttentionWorkbench.vue'
import { formatInventoryAnomalyType } from '../utils/businessText'

const route = useRoute()
const router = useRouter()
const crystalId = computed(() => String(route.query.crystal_id || '').trim())
const anomalyType = computed(() => String(route.query.anomaly_type || '').trim())

function clearAnomalyType() {
  const query = { ...route.query }
  delete query.anomaly_type
  void router.replace({ query })
}
</script>

<template>
  <AttentionWorkbench module="sales" :initial-search="crystalId" :rule-code="anomalyType">
    <template #notice>
      <p v-if="anomalyType" class="sales-anomaly-type">
        <span>只看 {{ formatInventoryAnomalyType(anomalyType) }}</span>
        <button type="button" @click="clearAnomalyType">去掉</button>
      </p>
    </template>
  </AttentionWorkbench>
</template>

<style scoped>
.sales-anomaly-type { display: flex; gap: var(--ds-space-3); margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.sales-anomaly-type button { padding: 0; border: 0; background: transparent; color: var(--ds-link); font: inherit; cursor: pointer; }
</style>
