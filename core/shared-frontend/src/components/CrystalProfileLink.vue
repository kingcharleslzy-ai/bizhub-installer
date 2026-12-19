<script setup lang="ts">
import ObjectLink from './ObjectLink.vue'
import type { CrystalProfileAnchorType, CrystalProfileStepKey } from '../types/crystal-profile'

// 晶体编号入口：通用 ObjectLink 的晶体写法，保留原有调用参数。
withDefaults(defineProps<{
  crystalId: string
  defaultStep: CrystalProfileStepKey
  anchorType?: CrystalProfileAnchorType
  anchorId?: number | null
  compact?: boolean
}>(), { anchorType: 'crystal', anchorId: null, compact: false })
</script>

<template>
  <ObjectLink
    class="crystal-profile-link"
    card-type="crystal"
    :record-ref="crystalId"
    :default-section="defaultStep"
    :label="crystalId"
    type-label="晶体档案"
    :anchor-type="anchorType"
    :anchor-id="anchorId"
    :compact="compact"
  ><slot>{{ crystalId }}</slot></ObjectLink>
</template>
