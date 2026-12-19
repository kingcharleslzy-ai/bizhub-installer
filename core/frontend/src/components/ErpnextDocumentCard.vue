<script setup lang="ts">
// 全站单据卡宿主（#4009，打开方式见 erpnext/documentCard.ts）：App 里只挂一次，电脑右侧滑出，手机和窄屏从底部升起，大屏同一张。
// 打开一张单据先读原单，再按这个顺序：
// 1. 电脑上客户端有能直接对准这一张的页面（采购单、采购应付、采购收货、供应商付款、进项票、炉次）：去那一页并选中它。
//    和待办的“打开原单据”同一个判断（companyActivity 的 pinpointPage）。
// 2. 销售单、发货单、客户收款、销项票：销售页只能筛到那一天，就在原地弹销售页同款详情（SalesDocumentDetail）。
// 3. 其余：通用只读单据卡（ErpnextDocumentContents，登记过的按登记栏目，没登记的按 ERPNext 元数据显示中文）。
// 不放“去 ERPNext 后台”的外跳链接：所有者 12-02 定“清退到后台办外跳链接”（owner-decisions 第十一节），
// 后台在另一个网址要再登录，手机 App 里还会被踢去外部浏览器。
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import SalesDocumentDetail from '@/erpnext/SalesDocumentDetail.vue'
import ErpnextDocumentContents from '@/erpnext/write/ErpnextDocumentContents.vue'
import { translateErpWords } from '@/erpnext/write/nativeDocOps'
import { DOCUMENT_LABELS, useReferenceDoc } from '@/erpnext/attention'
import { pinpointPage } from '@/erpnext/companyActivity'
import { useScopedRead } from '@/erpnext/documents'
import { activeErpDocument, backErpDocument, canGoBackErpDocument, closeErpDocument, pushErpDocument } from '@/erpnext/documentCard'
import type { SalesDocType } from '@/erpnext/sales'
import { canAccessPath } from '@/stores/auth'
import { canExposePathOnCurrentSurface } from '@/productSurface'

const route = useRoute()
const router = useRouter()
const current = activeErpDocument
const key = computed(() => current.value ? JSON.stringify([current.value.doctype, current.value.name]) : '')
const read = useScopedRead(() => key.value, () => current.value ? useReferenceDoc<Record<string, unknown>>(current.value.doctype, current.value.name) : undefined)
const onPhone = computed(() => {
  const path = route.path.toLowerCase()
  return path === '/mobile' || path.startsWith('/mobile/') || String(route.name || '').startsWith('mobile-')
})

type Shown = { kind: 'page'; page: NonNullable<ReturnType<typeof pinpointPage>> } | { kind: 'sales' | 'generic' }
const shown = computed<Shown | null>(() => {
  const target = current.value
  const doc = read.value?.doc
  if (!target || !doc || String(doc.name || '') !== target.name) return null
  const page = onPhone.value ? null : pinpointPage(target.doctype, target.name, doc)
  if (page && canAccessPath(page.path) && canExposePathOnCurrentSurface(page.path)) return { kind: 'page', page }
  const sales = target.doctype === 'Sales Invoice' || target.doctype === 'Delivery Note'
    || (target.doctype === 'Payment Entry' && doc.party_type === 'Customer')
    || (target.doctype === 'VAT Invoice' && doc.direction === '销项')
  return { kind: sales ? 'sales' : 'generic' }
})
watch(shown, (value) => {
  if (value?.kind !== 'page') return
  closeErpDocument(true)
  void router.push(value.page)
})

// 卡片标题：登记过的单据用登记的说法，其余按 ERPNext 单据类型名翻成中文。
const translated = ref<Record<string, string>>({})
watch(() => current.value?.doctype, async (doctype) => {
  if (!doctype || DOCUMENT_LABELS[doctype] || translated.value[doctype]) return
  const words = await translateErpWords([doctype])
  if (words[doctype]) translated.value = { ...translated.value, [doctype]: words[doctype] }
}, { immediate: true })
const title = computed(() => {
  const doctype = current.value?.doctype || ''
  return DOCUMENT_LABELS[doctype] || translated.value[doctype] || '单据'
})
</script>

<template>
  <UiDetailPanel v-if="current && shown?.kind !== 'page'" open :title="title" @close="closeErpDocument()">
    <UiButton v-if="canGoBackErpDocument" variant="link" @click="backErpDocument">返回上一张</UiButton>
    <ReadBlock v-if="!shown" :reads="read || []" :label="title" />
    <SalesDocumentDetail v-else-if="shown.kind === 'sales'" :key="key" :doctype="current.doctype as SalesDocType" :name="current.name"
      @open="pushErpDocument" />
    <ErpnextDocumentContents v-else :key="key" :doctype="current.doctype" :name="current.name" />
  </UiDetailPanel>
</template>
