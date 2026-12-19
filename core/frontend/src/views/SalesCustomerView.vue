<script setup lang="ts">
import { SALES_CUSTOMER_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, watch } from 'vue'
import { useRoute, useRouter, type LocationQuery } from 'vue-router'
import SalesCustomerHome from '@/components/sales/SalesCustomerHome.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiEmpty from '@/components/ui/UiEmpty.vue'
import { thisYear } from '@/erpnext/documents'
import { salesMonthlyProfile } from '@/erpnext/customerSales'
import { erpnextSessionState } from '@/erpnext/session'

const props = defineProps<{ fixedCustomer?: string; filters?: Partial<LocationQuery>; productTabs?: { key: string; label: string }[] }>()
const route = useRoute()
const router = useRouter()
const customer = computed(() => props.fixedCustomer || (typeof route.query.customer === 'string' ? route.query.customer.trim() : ''))
const year = computed(() => /^\d{4}$/.test(String(route.query.year || '')) ? Number(route.query.year) : thisYear())
const special = computed(() => Boolean(SALES_CUSTOMER_PAGE_CONFIG.specialCustomerPath && !props.fixedCustomer && customer.value && customer.value === salesMonthlyProfile()?.customer))

// 客户与年份改地址即可。分开挂载读数，缓存键跟着客户和年份换。
watch(special, (enabled) => {
  if (!enabled) return
  const query = { ...route.query }
  delete query.customer
  void router.replace({ path: SALES_CUSTOMER_PAGE_CONFIG.specialCustomerPath, query })
}, { immediate: true })
</script>

<template>
  <ReadBlock :reads="[]" label="客户主页">
    <SalesCustomerHome v-if="erpnextSessionState === 'ready' && customer && !special" :key="`${customer}:${year}`" :customer="customer" :year="year" :product-tabs="productTabs" :filters="filters || route.query" />
    <!-- 没带客户直进：给一个回客户列表的按钮（审计 P2-5）。 -->
    <UiEmpty v-else-if="erpnextSessionState === 'ready' && !customer" text="还没选客户">
      <UiButton variant="primary" to="/sales/customers">去客户列表选一位</UiButton>
    </UiEmpty>
  </ReadBlock>
</template>
