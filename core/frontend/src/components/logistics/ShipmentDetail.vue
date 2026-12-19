<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
// 运单详情：直读原生运单（轨迹、挂的业务单、评论）；确认收到、撤销确认、标私人件交物流负责方办，办完回读运单。
import { computed, ref } from 'vue'
import { confirmLogisticsShipmentDelivered, markLogisticsShipmentNonBusiness, revokeLogisticsShipmentDelivered } from '@/api'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { requestCardAction } from '@/composables/useCardActions'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { humanRemarks, siteToday } from '@/erpnext/documents'
import { useDocumentSourceOrigin } from '@/erpnext/sourceOrigin'
import { shipmentDirection, shipmentListRow, shipmentParty, shipmentState, useShipment, useShipmentRows, useShipmentBusinessDocs, useShipmentComments } from '@/erpnext/logistics'
import { formatDecimalMoney as money } from '@/utils/salesDisplay'

const props = defineProps<{ name: string }>()
const emit = defineEmits<{ changed: [] }>()
const shipment = useShipment(props.name)
const sourceOrigin = useDocumentSourceOrigin(() => shipment.doc
  ? { doc: shipment.doc as unknown as Record<string, unknown>, doctype: 'Shipment' }
  : null)
const comments = useShipmentComments(props.name)
const projections = useShipmentRows()
const doc = computed(() => shipment.doc && { ...shipment.doc, ...projections.data?.find(row => row.name === props.name) })
const routes = computed(() => [...(doc.value?.bizhub_logistics_routes || [])]
  .sort((a, b) => String(b.event_time || '').localeCompare(String(a.event_time || ''))))
const LINK_LABELS: Record<string, string> = {
  'Delivery Note': '发货单', 'Purchase Receipt': '采购收货', 'Subcontracting Order': '委外订单',
  'Subcontracting Receipt': '委外收货', 'ToDo': '退货案', 'Stock Entry': '库存单据', 'Sales Invoice': '销售单',
}
const business = useShipmentBusinessDocs(props.name)
const links = computed(() => business.docs())
const state = computed(() => doc.value ? shipmentState(doc.value) : 'moving')
const row = computed(() => doc.value ? shipmentListRow(doc.value, Number(siteToday().slice(0, 4))) : null)
const receiving = computed(() => doc.value ? shipmentDirection(doc.value) === 'receiving' : false)
const sentence = computed(() => {
  if (!doc.value) return ''
  const party = shipmentParty(doc.value)
  const way = shipmentDirection(doc.value) === 'receiving' ? `从${party.text}收到` : `寄给${party.text}`
  const goods = doc.value.product_summary || doc.value.description_of_content || ''
  const when = state.value === 'signed' ? `${String(doc.value.bizhub_logistics_signed_time).slice(0, 10)} 签收`
    : state.value === 'manual' ? `${doc.value.bizhub_logistics_manual_received_on} 已收到（人工确认）`
      : doc.value.tracking_status_info || '还在路上'
  return [way, goods, when].filter(Boolean).join(' · ')
})

const busy = ref(false)
const error = ref('')
const arrival = ref(siteToday())
const note = ref('')
async function run(action: () => Promise<unknown>) {
  busy.value = true
  error.value = ''
  try {
    await action()
    await Promise.all([shipment.reload(), projections.reload(), comments.reload(), business.reload()])
    emit('changed')
  } catch (reason: any) {
    error.value = reason?.response?.data?.detail || reason?.message || '没办成，请再试一次'
  } finally {
    busy.value = false
  }
}
const confirm = () => run(() => confirmLogisticsShipmentDelivered(props.name, { delivered_date: arrival.value || null, note: note.value || null }))
const revoke = () => run(() => revokeLogisticsShipmentDelivered(props.name, { reason: note.value || null }))
// 标私人件走确认弹窗（共用 CardActionDialog）；标完回读运单。
async function markPrivate() {
  const saved = await requestCardAction({
    title: '标成私人件',
    description: '标了以后不算业务运单，可在运单详情里改回。',
    fields: [{ key: 'reason', label: '说明', value: note.value, placeholder: '可以不填' }],
    confirmLabel: '标成私人件',
    run: (values) => markLogisticsShipmentNonBusiness(props.name, { scope: 'personal', reason: values.reason || null }),
  })
  if (saved) await run(async () => undefined)
}
const plainComment = (html: string) => humanRemarks(html.replace(/<pre>[\s\S]*<\/pre>/, ''))
</script>

<template>
  <ReadBlock :reads="[shipment, projections]" label="运单">
    <div v-if="doc" class="shipment-detail">
      <p class="shipment-sentence">{{ sentence }}</p>
      <div class="shipment-tags">
        <UiTag :meaning="row?.kindMeaning || 'notice'">{{ row?.kindLabel }}</UiTag>
        <UiTag :meaning="row?.statusMeaning || 'plan'">{{ row?.status }}</UiTag>
        <UiSourceTag :origin="sourceOrigin" />
      </div>
      <dl class="shipment-fields">
        <dt>运单号</dt><dd>{{ doc.awb_number || '—' }}<template v-if="doc.carrier_service"> · {{ doc.carrier_service }}</template></dd>
        <dt>寄件人</dt><dd>{{ doc.bizhub_logistics_sender || '—' }}</dd>
        <dt>收件人</dt><dd>{{ doc.bizhub_logistics_receiver || '—' }}</dd>
        <template v-if="row?.business_product"><dt>货物</dt><dd>{{ row.business_product }}</dd></template>
        <template v-if="doc.bizhub_logistics_weight_kg"><dt>重量</dt><dd>{{ doc.bizhub_logistics_weight_kg }} 千克</dd></template>
        <template v-if="doc.shipment_amount"><dt>运费</dt><dd>{{ money(doc.shipment_amount) }} 元</dd></template>
        <template v-if="doc.bizhub_logistics_customer_order_no"><dt>业务订单号</dt><dd>{{ doc.bizhub_logistics_customer_order_no }}</dd></template>
        <template v-if="doc.bizhub_logistics_billing_tail"><dt>月结尾号</dt><dd>{{ doc.bizhub_logistics_billing_tail }}</dd></template>
      </dl>

      <section>
        <h3>挂的业务单</h3>
        <ReadBlock :reads="business.reads" label="挂的业务单">
          <p v-if="!links.length" class="shipment-note">还没对上业务单。</p>
          <ul v-else>
            <li v-for="link in links" :key="`${link.doctype}:${link.name}`">
              <NativeDocEditPanel view :doctype="link.doctype" :name="link.name" :label="[LINK_LABELS[link.doctype] || '业务单', link.date, link.party].filter(Boolean).join(' · ') + (link.count > 1 ? ' ×' + link.count + ' 张' : '')" @saved="business.reload()" />
            </li>
          </ul>
        </ReadBlock>
      </section>

      <section>
        <h3>轨迹</h3>
        <p v-if="!routes.length" class="shipment-note">{{ humanRemarks(doc.bizhub_logistics_remark) || '还没有轨迹。' }}</p>
        <ol v-else class="shipment-routes">
          <li v-for="route in routes" :key="route.name">
            <time>{{ String(route.event_time || '').slice(5, 16) }}</time>
            <span>{{ [route.status_text, route.location, humanRemarks(route.remark)].filter(Boolean).join(' · ') }}</span>
          </li>
        </ol>
      </section>

      <ReadBlock :reads="comments" label="处理记录">
        <section v-if="comments.data?.length">
          <h3>处理记录</h3>
          <ul>
            <li v-for="item in comments.data" :key="item.name">{{ String(item.creation).slice(5, 16) }} · {{ plainComment(item.content) }}</li>
          </ul>
        </section>
      </ReadBlock>

      <section>
        <h3>办理</h3>
        <p v-if="state === 'signed'" class="shipment-note">顺丰已签收，以顺丰为准，不用人工确认。</p>
        <div v-else class="shipment-form">
          <label>收到日期 <UiDateField v-model="arrival" :disabled="busy" /></label>
          <label>说明 <input v-model="note" placeholder="可以不填" :disabled="busy"></label>
        </div>
        <div class="shipment-actions">
          <UiButton v-if="state === 'moving'" variant="primary" :disabled="busy" @click="confirm">{{ receiving ? '确认已收到' : '确认对方已收到' }}</UiButton>
          <UiButton v-if="state === 'manual'" :disabled="busy" @click="revoke">撤销人工确认</UiButton>
          <UiButton v-if="doc.business_kind !== 'private'" :disabled="busy" @click="markPrivate">标成私人件</UiButton>
          <NativeDocEditPanel doctype="Shipment" :name="name" label="改运单" @saved="run(async () => undefined)" />
        </div>
        <p v-if="error" class="shipment-error" role="alert">{{ error }}</p>
      </section>
    </div>
  </ReadBlock>
</template>

<style scoped>
.shipment-detail { display: grid; gap: var(--ds-space-4); font-size: var(--ds-fs-caption); }
.shipment-detail section { display: grid; gap: var(--ds-space-1); }
.shipment-detail h3 { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.shipment-detail ul, .shipment-detail p { margin: 0; }
.shipment-detail ul { padding-left: var(--ds-space-4); }
.shipment-sentence { font-size: var(--ds-fs-body); }
.shipment-tags { display: flex; flex-wrap: wrap; gap: 6px; }
.shipment-fields { display: grid; grid-template-columns: auto minmax(0, 1fr); gap: 9px 20px; margin: 0; }
.shipment-fields dt { color: var(--ds-muted); }
.shipment-fields dd { margin: 0; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.shipment-routes { display: grid; gap: var(--ds-space-1); margin: 0; padding: 0; list-style: none; }
.shipment-routes li { display: grid; grid-template-columns: 92px minmax(0, 1fr); gap: var(--ds-space-2); }
.shipment-routes time { color: var(--ds-muted); font-variant-numeric: tabular-nums; }
.shipment-form { display: grid; gap: var(--ds-space-2); }
.shipment-form label { display: grid; gap: 4px; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.shipment-form input { height: 32px; padding: 0 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); }
.shipment-actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); padding-top: var(--ds-space-2); }
.shipment-note { color: var(--ds-muted); }
.shipment-error { color: var(--ds-danger); }
</style>
