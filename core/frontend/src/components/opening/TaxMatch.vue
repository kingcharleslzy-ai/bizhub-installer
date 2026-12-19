<script setup lang="ts">
import UiButton from '@/components/ui/UiButton.vue'
import UiCard from '@/components/ui/UiCard.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { useTaxMatch } from '@/erpnext/opening'
import { maskMoneyText } from '@/privacyMask'
import type { TaxDirection } from '@/api'

const props = defineProps<{ direction: TaxDirection; compact?: boolean }>()
const { read, match } = useTaxMatch(() => props.direction)
</script>

<template>
  <div v-if="match" :class="compact ? 'tax-current' : 'columns'">
    <UiCard :title="compact ? '未分配税票' : '有票无账'" :subtitle="compact ? '当前销项 · 与应收分列' : '尚未分配'">
      <details :open="!compact">
        <summary>{{ maskMoneyText(match.unallocated_ticket_total) }} · {{ match.ticket_without_invoice.length }} 张</summary>
        <p v-for="ticket in match.ticket_without_invoice" :key="ticket.vat_invoice">
          <NativeDocEditPanel view readonly doctype="VAT Invoice" :name="ticket.vat_invoice" :label="ticket.invoice_no" />
          {{ maskMoneyText(ticket.unallocated) }}
        </p>
      </details>
    </UiCard>
    <template v-if="!compact">
      <UiCard title="有账未配票" :subtitle="match.invoice_without_ticket.length + ' 笔'">
        <strong v-for="(amount, unit) in match.unmatched_invoice_total_by_currency" :key="unit">{{ amount }} {{ unit }} </strong>
        <p v-for="invoice in match.invoice_without_ticket" :key="invoice.invoice">
          <NativeDocEditPanel view readonly :doctype="direction === 'issued' ? 'Sales Invoice' : 'Purchase Invoice'"
            :name="invoice.invoice" :label="invoice.invoice" /> {{ invoice.unmatched }} {{ invoice.currency }}
        </p>
      </UiCard>
      <UiCard title="已全额分配"><strong>{{ match.fully_allocated_invoices }} 笔</strong></UiCard>
    </template>
  </div>
  <p v-else-if="read.error.value" role="alert">税票分配没读到。<UiButton @click="read.refresh()">重读</UiButton></p>
  <p v-else>正在核对税票…</p>
</template>

<style scoped>
.tax-current { margin-block:var(--ds-space-3); }
summary { cursor:pointer; font-variant-numeric:tabular-nums; }
p { display:flex; gap:8px; flex-wrap:wrap; align-items:center; padding-block:5px; }
</style>
