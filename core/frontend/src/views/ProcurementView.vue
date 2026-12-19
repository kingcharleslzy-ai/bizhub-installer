<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRoute } from 'vue-router'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ledgerYears, siteToday, useEarliestYear } from '@/erpnext/documents'
import { ensureErpnextSession, erpnextSessionState } from '@/erpnext/session'
import ProcurementLedger from './ProcurementLedger.vue'
import ProcurementInvoiceView from './ProcurementInvoiceView.vue'

const props = defineProps<{ invoices?: boolean }>()
const route = useRoute()
// 地址参数（总管和收藏会带）：section=payments 看付款，year=年份，month=月份，supplier=供应商名，q=搜索，status=未付/待收票，channel=银行流水/发票。
const first = (raw: unknown) => String((Array.isArray(raw) ? raw[0] : raw) ?? '').trim()
const section = computed(() => first(route.query.section) === 'payments' ? 'payments' : 'purchases')
const currentYear = computed(() => Number(siteToday().slice(0, 4)))
const parsedMonth = computed(() => {
  const raw = first(route.query.month)
  const full = /^(\d{4})-(0?[1-9]|1[0-2])$/.exec(raw)
  if (full) return { year: Number(full[1]), key: `${full[1]}-${full[2]!.padStart(2, '0')}` }
  const short = /^(0?[1-9]|1[0-2])$/.exec(raw)
  if (short) {
    const baseYear = /^\d{4}$/.test(first(route.query.year)) ? Number(first(route.query.year)) : currentYear.value
    return { year: baseYear, key: `${baseYear}-${short[1]!.padStart(2, '0')}` }
  }
  return null
})
const year = computed(() => parsedMonth.value?.year ?? (/^\d{4}$/.test(first(route.query.year)) ? Number(first(route.query.year)) : currentYear.value))
const month = computed(() => parsedMonth.value?.key || '')
const supplier = computed(() => first(route.query.supplier))
const initialQuery = computed(() => first(route.query.q))
const initialStatus = computed(() => first(route.query.status))
const initialChannel = computed(() => first(route.query.channel))
// 年份只列有数据的：采购台账从最早一张采购应付单（进项发票页从最早一张发票）那年起。
const earliestYear = props.invoices ? useEarliestYear('VAT Invoice', 'posting_date', { direction: '进项' }) : useEarliestYear('Purchase Invoice')
const years = computed(() => ledgerYears(currentYear.value, earliestYear.value, year.value))
const revision = ref(0)
const notice = ref('')
function refresh(saved = false) {
  notice.value = saved ? '已执行，正在重新读取正式台账。' : ''
  revision.value++
}

onMounted(() => { void ensureErpnextSession() })
</script>

<template>
  <div class="procurement-page">
    <UiPageHeader :title="props.invoices ? '进项发票' : section === 'payments' ? '采购付款' : '采购流水'">
      <template #actions>
        <span id="procurement-actions" class="procurement-actions"></span>
      </template>
    </UiPageHeader>
    <p v-if="notice" class="purchase-meta" role="status">{{ notice }}</p>
    <ReadBlock :reads="[]" :label="props.invoices ? '进项发票' : '采购台账'">
      <template v-if="erpnextSessionState === 'ready'">
        <ProcurementInvoiceView v-if="props.invoices" :key="`${year}:${revision}`" :year="year" :years="years" :supplier="supplier" @refresh="refresh" />
        <ProcurementLedger v-else :key="`${year}:${section}:${supplier}:${revision}`" :year="year" :years="years" :supplier="supplier" :section="section" :month="month" :data-q="initialQuery || undefined" :data-status="initialStatus || undefined" :data-channel="initialChannel || undefined" @refresh="refresh" />
      </template>
    </ReadBlock>
  </div>
</template>

<style scoped>
.procurement-page { display: flex; flex-direction: column; gap: var(--ds-space-4); min-width: 0; }
.procurement-actions { display: contents; }
</style>
