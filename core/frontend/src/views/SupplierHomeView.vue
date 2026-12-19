<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import SupplierHomeContent from '../components/SupplierHomeContent.vue'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { erpnextBoot } from '../erpnext/session'
import { siteToday } from '@/erpnext/documents'

const route = useRoute()
const router = useRouter()
const supplier = computed(() => typeof route.query.supplier === 'string' ? route.query.supplier.trim() : '')
const currentYear = computed(() => Number(siteToday().slice(0, 4)))
const year = computed(() => {
  const value = Number(route.query.year)
  return Number.isInteger(value) && value >= 1900 && value <= currentYear.value ? value : currentYear.value
})

// 标题行最右的刷新小图标：主页那块换个键重新挂上，各份原地重读（不整页重载）。
const revision = ref(0)
function select(supplier: string, year: number) {
  void router.push({ path: '/procurement/supplier', query: { supplier: supplier || undefined, year: String(year) } })
}
</script>

<template>
  <div class="supplier-home-page">
    <UiPageHeader title="供应商主页" :refresh="Boolean(erpnextBoot)" @refresh="revision += 1" />
    <ReadBlock :reads="[]" label="供应商主页">
      <div class="supplier-home-page">
        <SupplierHomeContent v-if="erpnextBoot" :key="JSON.stringify([supplier, year, revision])" :supplier="supplier" :year="year"
          :current-year="currentYear" @select="select" />
      </div>
    </ReadBlock>
  </div>
</template>

<style scoped>
.supplier-home-page { display: flex; flex-direction: column; gap: var(--ds-space-4); min-width: 0; }
</style>
