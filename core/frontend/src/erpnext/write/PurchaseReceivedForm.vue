<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import { computed, ref } from 'vue'
import { siteToday } from '@/erpnext/documents'
import type { PurchaseDocType } from '../procurement'
import WritePanel from './WritePanel.vue'
import type { MoneyAction } from './gate'

const props = defineProps<{ name: string; doctype: PurchaseDocType; date?: string; hasReceipt: boolean }>()
const emit = defineEmits<{ close: []; saved: [] }>()
const date = ref(props.date || siteToday())
const action = computed<MoneyAction | null>(() => date.value && date.value !== props.date ? {
  method: 'procurement_money.set_received',
  payload: {
    [props.doctype === 'Purchase Order' ? 'purchase_order' : 'purchase_invoice']: props.name,
    received: { date: date.value },
  },
} : null)
</script>

<template>
  <WritePanel :title="hasReceipt ? '改到货日' : '登记收货'" :action="action"
    :summary="date ? `把到货日记为 ${date}` : ''" :problem="action ? '' : '请填写新的到货日。'"
    @close="emit('close')" @saved="emit('saved')">
    <label>到货日 <UiDateField v-model="date" /></label>
  </WritePanel>
</template>
