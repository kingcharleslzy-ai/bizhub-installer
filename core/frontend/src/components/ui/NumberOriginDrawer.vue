<script setup lang="ts">
// 数字来源侧边卡：页面上点一个数，从右边滑出这个数是怎么来的（三段式）。外壳就是全站那一种右侧抽屉，不叠第二层；
// 已经在抽屉里的数（盘点记录详情、按类库存详情）不另开一层，用 NumberOriginStatement 在原抽屉里换内容。
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import type { NumberOriginView } from '@/erpnext/numberOrigin'

defineProps<{ origin: NumberOriginView }>()
const emit = defineEmits<{ (event: 'close'): void }>()
</script>

<template>
  <UiDetailPanel :open="origin.isOpen" title="数字来源" :subtitle="origin.target?.label" @close="emit('close')">
    <NumberOriginStatement :statement="origin.statement" :loading="origin.loading" :error="origin.error" :reload="origin.reload"
      :more="origin.more" :more-loading="origin.moreLoading" :more-error="origin.moreError" />
    <slot />
  </UiDetailPanel>
</template>
