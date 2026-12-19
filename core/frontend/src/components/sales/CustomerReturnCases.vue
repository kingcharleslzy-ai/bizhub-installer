<script setup lang="ts">
import { SALES_CUSTOMER_PAGE_CONFIG, OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { watch } from 'vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { returnCaseLabel, useReturnCases } from '@/erpnext/customerSales'
import { fmtNumber } from '@/utils/salesDisplay'

// 退货案件过程（老页“拒收事件过程”）：客户提出 → 我方同意 → 寄出 → 签收复称 → 闭合；点开看逐块原发货和复称。
const props = defineProps<{ names: string[] }>()
const emit = defineEmits<{ open: [name: string] }>()
const cases = useReturnCases(() => props.names)
watch(() => props.names.join('|'), () => { if (props.names.some(Boolean)) void cases.reload() }, { immediate: true })
const grams = (value: number | string | null | undefined) => value == null || value === '' ? '—' : `${fmtNumber(Number(value), 1)} 克`
</script>

<template>
  <h3>退货案件</h3>
  <ReadBlock :reads="cases" label="退货案件">
    <p v-if="!cases.data?.length">没有退货案件。</p>
    <div v-else class="sales-customer-scroll">
      <table class="sales-customer-table">
        <thead><tr><th>日期</th><th>案件</th><th>进度</th><th>实物</th><th>申报 → 复称</th><th>原发货</th><th>库存</th><th>财务</th></tr></thead>
        <tbody>
          <template v-for="row in cases.data" :key="row.name">
            <tr>
              <td>{{ row.date || '—' }}</td>
              <td><button type="button" @click="emit('open', row.name)">第 {{ row.case_no }} 件</button>
                <small v-if="row.po_number">客户采购号 {{ row.po_number }}</small></td>
              <td><UiTag :meaning="row.lifecycle_status === 'closed' ? 'done' : 'notice'">{{ returnCaseLabel('lifecycle', row.lifecycle_status) }}</UiTag></td>
              <td>{{ returnCaseLabel('physical', row.physical_return_mode) }}</td>
              <td>{{ grams(row.claimed_weight_g) }} → {{ grams(row.actual_received_weight_g) }}</td>
              <td>{{ grams(row.original_shipped_weight_g) }}</td>
              <td>{{ returnCaseLabel('inventory', row.inventory_resolution_status) }}</td>
              <td>{{ returnCaseLabel('financial', row.financial_adjustment_status) }}</td>
            </tr>
            <tr v-if="row.items?.length">
              <td colspan="8">
                <details>
                  <summary>逐块 {{ row.items.length }} 块</summary>
                  <table class="sales-customer-table">
                    <thead><tr><th v-if="SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField">{{ OBJECT_PROFILE_LABELS.id }}</th><th>品名规格</th><th>原发货</th><th>申报</th><th>复称</th></tr></thead>
                    <tbody><tr v-for="(item, index) in row.items" :key="index">
                      <td v-if="SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField">{{ item[SALES_CUSTOMER_PAGE_CONFIG.returnItemIdField] || '—' }}</td><td>{{ [item.item_name, item.spec].filter(Boolean).join(' ') || '—' }}</td>
                      <td>{{ grams(item.original_weight_g) }}</td>
                      <td>{{ grams(item.claimed_weight_g) }}</td><td>{{ grams(item.actual_weight_g) }}</td>
                    </tr></tbody>
                  </table>
                </details>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
    </div>
  </ReadBlock>
</template>
