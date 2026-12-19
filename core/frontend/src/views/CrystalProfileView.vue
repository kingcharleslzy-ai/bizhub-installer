<script setup lang="ts">
import { OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import CrystalProfileLookup from '../components/CrystalProfileLookup.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { erpnextBoot } from '../erpnext/session'

const router = useRouter()
const route = useRoute()
const crystal = computed(() => String(route.params.crystal || '').trim())
const step = computed(() => String(route.query.step || ''))
const batch = computed(() => typeof route.query.batch === 'string' ? route.query.batch : '')
// 标题行最右的刷新小图标：档案那块换个键重新挂上，各份原地重读（不整页重载）。
const revision = ref(0)
</script>

<template>
  <UiPageHeader :title="`${OBJECT_PROFILE_LABELS.object}档案 · ${/^BOS-INV-/i.test(crystal) ? OBJECT_PROFILE_LABELS.object + '详情' : crystal}`"
    :refresh="Boolean(erpnextBoot && crystal)" @refresh="revision += 1" />
  <ReadBlock :reads="[]" :label="OBJECT_PROFILE_LABELS.object + '档案'">
    <CrystalProfileLookup v-if="erpnextBoot && crystal" :key="`${crystal}:${revision}`" :crystal="crystal" :step="step"
      :selected-batch="batch" @select="router.replace({ query: { ...route.query, batch: $event || undefined } })" />
  </ReadBlock>
</template>
