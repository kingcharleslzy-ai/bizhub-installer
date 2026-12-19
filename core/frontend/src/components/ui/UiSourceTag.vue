<script setup lang="ts">
import { RouterLink } from 'vue-router'
import UiTag from './UiTag.vue'
import type { SourceOrigin } from '@/erpnext/sourceOrigin'

withDefaults(defineProps<{
  origin: SourceOrigin | null | undefined
  /** 当前卡下方已有原消息证据卡跳转时可设为 false，避免同卡紧邻出现两处跳转。 */
  linkable?: boolean
}>(), { linkable: true })
</script>

<template>
  <RouterLink
    v-if="origin && linkable && origin.to"
    :to="origin.to"
    class="ui-source-tag ui-source-tag--link"
    :data-source-origin="origin.kind"
    :aria-label="`数据来源：${origin.label}，查看原消息`"
  >
    <UiTag :meaning="origin.meaning">来源 · {{ origin.label }}</UiTag>
  </RouterLink>
  <UiTag
    v-else-if="origin"
    class="ui-source-tag"
    :meaning="origin.meaning"
    :data-source-origin="origin.kind"
    :aria-label="`数据来源：${origin.label}`"
  >
    来源 · {{ origin.label }}
  </UiTag>
</template>

<style scoped>
.ui-source-tag {
  max-width: 100%;
}

.ui-source-tag--link {
  display: inline-flex;
  text-decoration: none;
  border-radius: var(--ds-radius-tag);
}

.ui-source-tag--link :deep(.ui-tag) {
  text-decoration: underline;
  text-decoration-color: var(--ds-line-strong);
  text-underline-offset: 2px;
}

.ui-source-tag--link:hover :deep(.ui-tag),
.ui-source-tag--link:focus-visible :deep(.ui-tag) {
  color: var(--ds-text);
  text-decoration-color: var(--ds-muted);
}
</style>
