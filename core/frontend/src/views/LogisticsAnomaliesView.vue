<script setup lang="ts">
// 物流菜单里的“异常”：进异常和关注工作台，预先筛好物流（所有者 11-23 定，各模块异常页合成一页）。
// 物流自己的处理动作“这是私人件”照老物流异常页保留：对“寄出/收到没对上业务”和“顺丰运单缺业务说明”的运单，
// 按待办挂着的那张 ERPNext 运单（单据名）确认后标为私人件；后台标完会按编号关掉这条物流待办。
import { ref } from 'vue'
import { markLogisticsShipmentNonBusiness } from '@/api'
import AttentionWorkbench from '@/components/attention/AttentionWorkbench.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { requestCardAction } from '@/composables/useCardActions'
import type { AttentionItem } from '@/erpnext/attention'

const PRIVATE_SHIPMENT_RULES = new Set([
  'sf_waybill_missing_wechat_form',
  'receiving_shipment_business_attribution_missing',
  'sending_shipment_business_attribution_missing',
])

const marking = ref('')
const message = ref('')
const failed = ref(false)

function waybillOf(item: AttentionItem) {
  return PRIVATE_SHIPMENT_RULES.has(item.code) ? item.subject || item.fields['运单号'] || '' : ''
}

function shipmentOf(item: AttentionItem) {
  return item.referenceType === 'Shipment' ? item.referenceName || '' : ''
}

function isReceiving(item: AttentionItem) {
  return item.code === 'receiving_shipment_business_attribution_missing'
}

async function markPrivate(item: AttentionItem, refresh: () => Promise<unknown>) {
  const waybill = waybillOf(item)
  if (!waybill || marking.value) return
  message.value = ''
  failed.value = false
  const id = shipmentOf(item)
  if (!id) {
    failed.value = true
    message.value = '这条待办还没挂上运单，没法在这里标私人件；请到运单页按运单号找到那张单再办。'
    return
  }
  const kind = isReceiving(item) ? '私人收件' : '私人寄件'
  const requirement = isReceiving(item) ? '不属于公司收货业务' : '不需要销售单'
  // 确认走共用确认弹窗；没办成的原因由弹窗原样显示。
  marking.value = waybill
  try {
    const saved = await requestCardAction({
      title: `标成${kind}`,
      description: `运单 ${waybill} 是${kind}，${requirement}。确认后这条物流待办会关掉。`,
      fields: [],
      confirmLabel: `标成${kind}`,
      run: () => markLogisticsShipmentNonBusiness(id, {
        scope: 'personal',
        reason: `用户确认：${kind}，非销售/公司业务${isReceiving(item) ? '收货' : '发货'}`,
        reviewer: 'dashboard',
      }),
    })
    if (!saved) return
    message.value = `${waybill} 已标成${kind}，这条物流待办已关掉。`
    await refresh()
  } finally {
    marking.value = ''
  }
}
</script>

<template>
  <AttentionWorkbench module="logistics">
    <template #notice>
      <p v-if="message" class="logistics-anomaly-result" :class="{ failed }" role="status">{{ message }}</p>
    </template>
    <template #item-actions="{ item, refresh }">
      <UiButton v-if="item && waybillOf(item)" :disabled="marking === waybillOf(item)" @click="markPrivate(item, refresh)">
        {{ marking === waybillOf(item) ? '确认中' : '这是私人件' }}
      </UiButton>
    </template>
  </AttentionWorkbench>
</template>

<style scoped>
.logistics-anomaly-result { margin: 0; color: var(--ds-success); font-size: var(--ds-fs-caption); }
.logistics-anomaly-result.failed { color: var(--ds-danger); }
</style>
