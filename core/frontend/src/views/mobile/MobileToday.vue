<script setup lang="ts">
import { useList } from 'frappe-ui'
import { erpnextBoot } from '@/erpnext/session'
import { CircleAlert, ChevronRight } from '@lucide/vue'
import { PRODUCTION_PAGE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, reactive, ref } from 'vue'
import { ref as vueRef } from 'vue'
import { useRouter } from 'vue-router'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import ActivityDetail from '@/components/company-activity/ActivityDetail.vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobilePager from '@/components/mobile/MobilePager.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import MobileFacts from '@/components/mobile/MobileFacts.vue'
import MobileStats, { type MobileStat } from '@/components/mobile/MobileStats.vue'
import MobileAttentionSheet from '@/components/mobile/MobileAttentionSheet.vue'
import UiButton from '@/components/ui/UiButton.vue'
import SalesCustomerDetail from '@/components/sales/SalesCustomerDetail.vue'
import SalesDocumentDetail from '@/erpnext/SalesDocumentDetail.vue'
import DirectIntakePanel from '@/components/intake/DirectIntakePanel.vue'
import MobileBossFigures from '@/components/mobile/MobileBossFigures.vue'
import { useOpeningProgress } from '@/erpnext/opening'
import { canDirectIntake } from '@/erpnext/directIntake'
import { bossMonth, canSeeBossFigures, useBossFigures } from '@/erpnext/bossFigures'
import { monthDay, activityDocuments, useMobileReads, wan, wanText, useMobileBoard } from '@/components/mobile/mobileRead'
import { ATTENTION_LABELS, type AttentionItem } from '@/erpnext/attention'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import { useDayActivity, type ActivityEvent } from '@/erpnext/companyActivity'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'
import { itemLabel, salesOrderLines, useDueOrders, useSalesActivityTotals, useTradeNetSales, type SalesDocType } from '@/erpnext/sales'
import { useProcurementTotals } from '@/erpnext/procurement'
import {
  growthSystems,
  hasProductionProfile,
  isGrowthModuleEnabled,
  isProcessingModuleEnabled,
  useGrowthBoard,
} from '@/erpnext/production'
import { useProcessingMonths } from '@/erpnext/processing'
import { processingPageTerms } from '@/erpnext/processingQueue'
import { useElectricityPage, type ElectricityMeter } from '@/erpnext/electricity'
import { useAttendance, type AttendanceSummary } from '@/erpnext/office'
import { getSupervisorTodayBrief, type SupervisorTodayBrief } from '@/api'
import { authEpoch, canAccessPath, hasPermission } from '@/stores/auth'

const today = computed(() => siteToday())
const year = computed(() => Number(today.value.slice(0, 4)))
const yearRef = vueRef(year.value)
const dateLine = computed(() => {
  const [y, m, d] = today.value.split('-').map(Number)
  return `${m} 月 ${d} 日　周${'日一二三四五六'[new Date(Date.UTC(y!, m! - 1, d!)).getUTCDay()]}`
})

const canSales = computed(() => hasPermission('sales.read'))
const canProcurement = computed(() => hasPermission('procurement.read'))
const canGrowth = computed(() => isGrowthModuleEnabled())
const canProcessing = computed(() => isProcessingModuleEnabled())
const canElectricity = computed(() => hasProductionProfile() && hasPermission('operations.read'))
const canAttendance = canElectricity
const canActivity = computed(() => hasProductionProfile() && (hasPermission('operations.read') || hasPermission('dashboard.read')))
const needsCommerceFallbackStats = computed(() => hasProductionProfile() && (!canGrowth.value || !canProcessing.value) && canProcurement.value)

const { board, asks, ready: asksReady } = useMobileBoard()
const productionSales = computed(() => canSales.value && hasProductionProfile())
const sales = useScopedRead(() => productionSales.value ? String(year.value) : '', () => productionSales.value ? useSalesActivityTotals(year.value) : null)
const tradeLinks = computed(() => [
  ...(canSales.value ? [{ label: '销售流水', seg: 'sales' }] : []),
  ...(canProcurement.value ? [{ label: '采购流水', seg: 'purchase' }] : []),
  ...(hasPermission('inventory.read') ? [{ label: '库存结存', seg: 'stock' }] : []),
])
const tradeScope = computed(() => !hasProductionProfile() && erpnextBoot.value?.default_company && tradeLinks.value.length
  ? JSON.stringify([location.host, erpnextBoot.value.user, authEpoch.value, erpnextBoot.value.default_company]) : '')
const tradeCompany = useScopedRead(() => tradeScope.value, () => tradeScope.value ? useList<{ default_currency: string }>({
  doctype: 'Company', fields: ['default_currency'], filters: { name: erpnextBoot.value?.default_company }, limit: 1,
  cacheKey: ['mobile-trade-company', tradeScope.value],
}) : null)
const currency = computed(() => !tradeCompany.value?.error && tradeCompany.value?.data?.[0]?.default_currency || '')
// 通用档案开了老板五数：“本月净销售”就在五数里（同一口径，公司本位币、扣贷项、不含税），不再单列一段。
const showBossFigures = computed(() => !hasProductionProfile() && canSeeBossFigures.value)
const boss = useBossFigures(() => bossMonth(today.value), showBossFigures)
const netScope = computed(() => !showBossFigures.value && tradeScope.value && canSales.value && currency.value ? tradeScope.value + currency.value + today.value : '')
const net = useScopedRead(() => netScope.value, () => netScope.value ? useTradeNetSales(today.value, netScope.value) : null)
const netRow = computed(() => net.value?.data?.[0])
const growth = useScopedRead(() => (canGrowth.value ? 'growth' : ''), () => (canGrowth.value ? useGrowthBoard() : null))
const processing = useScopedRead(() => (canProcessing.value ? String(year.value) : ''), () => (canProcessing.value ? useProcessingMonths(yearRef) : null))
const purchases = useScopedRead(
  () => (needsCommerceFallbackStats.value ? `${year.value}:p` : ''),
  () => (needsCommerceFallbackStats.value ? useProcurementTotals(year.value, '', 'purchases') : null),
)
const payments = useScopedRead(
  () => (hasProductionProfile() && !canSales.value && canProcurement.value ? `${year.value}:pay` : ''),
  () => (hasProductionProfile() && !canSales.value && canProcurement.value ? useProcurementTotals(year.value, '', 'payments') : null),
)
const activity = useScopedRead(() => (canActivity.value ? today.value : ''), () => (canActivity.value ? useDayActivity(today.value) : null))
// 只要几个数的：在 ERPNext 那边筛好、数好再拿回来（到期没发的订单只读那几张，点开才读清单）。
const orders = useScopedRead(() => (canSales.value ? today.value : ''), () => (canSales.value ? useDueOrders() : null))
const electricity = useScopedRead(() => (canElectricity.value ? 'electricity' : ''), () => (canElectricity.value ? useElectricityPage() : null))
// 这周：周一到今天（考勤报表按天给，今天以后的格子它自己标“以后”）。
const week = computed(() => {
  const [y, m, d] = today.value.split('-').map(Number)
  const date = new Date(Date.UTC(y!, m! - 1, d!))
  const monday = new Date(date.getTime() - ((date.getUTCDay() + 6) % 7) * 86400000)
  return { start: monday.toISOString().slice(0, 10), end: today.value }
})
const weekRef = vueRef(week.value)
const attendance = useScopedRead(() => (canAttendance.value ? week.value.start : ''), () => (canAttendance.value ? useAttendance(weekRef) : null))
// 今天早报里的业内新闻或行情：后端只读当天已生成的早报；读不到或没有就静默，开头照旧写“没有要你回答的事”。
const briefRead = reactive({
  data: null as SupervisorTodayBrief | null,
  reload: async () => { try { briefRead.data = await getSupervisorTodayBrief(today.value) } catch { briefRead.data = null } },
})

const bossRead = { reload: () => boss.refresh(), get error() { return boss.failed.value } }
const { readAll, readAt, readFailed } = useMobileReads(() => {
  const resources: Record<string, any[]> = {
    Note: [...(canElectricity.value ? [electricity.value] : []), ...(hasProductionProfile() ? [briefRead] : [])],
  }
  if (showBossFigures.value) resources['Sales Invoice|Payment Entry|Purchase Invoice|Journal Entry|Stock Entry|Stock Reconciliation|Delivery Note|Purchase Receipt|Bank Transaction'] = [bossRead]
  if (canSales.value) {
    resources['Sales Invoice'] = [sales.value?.monthSales, net.value]
    resources['Sales Order|Delivery Note'] = [orders.value]
  }
  const paymentReads = [
    ...(canSales.value ? [sales.value?.monthPaid] : []),
    ...(hasProductionProfile() && !canSales.value && canProcurement.value ? (payments.value || []) : []),
  ]
  if (paymentReads.length) resources['Payment Entry'] = paymentReads
  if (needsCommerceFallbackStats.value) resources['Purchase Invoice|Purchase Order|Purchase Receipt'] = [...(purchases.value || [])]
  if (canGrowth.value) resources['Production Run|Stock Entry'] = [growth.value]
  if (canProcessing.value) resources['Processing Task|Stock Entry|Job Card'] = [processing.value]
  if (canAttendance.value) resources.Attendance = [attendance.value]
  if (canActivity.value) resources[activityDocuments] = activity.value?.reads || []
  return resources
})

// ---- 等你处理：值班台在问你、还没回的事 ----
const late = computed(() => asks.value.filter(item => {
  const due = board.value?.deadline(item)
  return due && due < today.value
}).length)
const selectedKey = ref('')
const brief = computed(() => (briefRead.data && briefRead.data.kind !== 'none' && briefRead.data.title ? briefRead.data : null))
const briefOpen = ref(false)
const selected = computed<AttentionItem | null>(() => board.value?.items.value.find((item) => item.key === selectedKey.value) || null)

// ---- 商贸首日开箱：通用商贸站首屏给“投一张”主按钮，加最多两件真实等你处理的事（没有就不列），不放假数字 ----
const setup = useOpeningProgress()
const openingHint = computed(() => setup.mode.value === 'undecided' && setup.progress.value
  ? { count: setup.progress.value.steps.filter(step => step.status === 'done').length, next: setup.next.value?.title } : null)
const showOpenCard = computed(() => !hasProductionProfile() && canDirectIntake.value)
// 记一笔（员工手动录入，事项 #220、#268）：仅在挂载了手机录入路由的档案且本人有录入权时出现。
const router = useRouter()
const showEntry = computed(() => {
  void authEpoch.value
  return router.hasRoute('mobile-entry') && canAccessPath('/mobile/entry')
})
// 扫一扫（第四期 4.1）：同记一笔，挂了手机扫码路由的档案、本人有录入权（员工录入开关开着）才出现；没挂这条路由的档案不显示。
const showScan = computed(() => {
  void authEpoch.value
  return router.hasRoute('mobile-scan') && canAccessPath('/mobile/scan')
})
const openGuides = computed(() => asks.value.slice(0, 2))
const intakeOpen = ref(false)

// ---- 这个月核心统计格（按企业启用的模块与配置动态装配，无生产模块时平滑呈现购销与待发统计） ----
const processingTerms = computed(() => processingPageTerms())
const statReads = computed<Array<{ loading?: boolean; error?: unknown; data?: unknown }>>(() => [
  ...(canSales.value ? [sales.value?.monthSales || {}, sales.value?.monthPaid || {}] : []),
  ...(canGrowth.value ? [growth.value || {}] : []),
  ...(canProcessing.value ? [processing.value || {}] : []),
  ...(needsCommerceFallbackStats.value ? (purchases.value || []) : []),
  ...(hasProductionProfile() && !canSales.value && canProcurement.value ? (payments.value || []) : []),
])
const stats = computed<MobileStat[]>(() => {
  const items: MobileStat[] = []
  const money = (value: unknown) => wan(value)
  if (!hasProductionProfile()) return items
  if (canSales.value) {
    const monthRows = sales.value?.monthSales.data || []
    const sold = monthRows.filter((row) => !row.is_return)
    const soldTotal = sold.reduce((sum, row) => sum + Number(row.total || 0), 0)
    const soldCount = sold.reduce((sum, row) => sum + Number(row.n || 0), 0)
    const paid = sales.value?.monthPaid.data?.[0]
    if (soldCount) items.push({ label: '销售', ...money(soldTotal), note: `${soldCount} 笔`, to: '/mobile/business' })
    if (paid?.n && paid.total != null) items.push({ label: '回款', ...money(paid.total), note: `${paid.n} 笔`, to: '/mobile/business' })
  }
  if (canGrowth.value) {
    const stations = (growth.value?.data?.result || []).filter((row) => row.row_kind === 'station')
    const growing = stations.filter((row) => row.state === 'growing')
    const bySystem = growthSystems().map((system) => `${system} ${growing.filter((row) => row.system === system).length}`).join(' · ')
    items.push({
      label: PRODUCTION_PAGE_CONFIG.runningStations,
      value: String(growing.length),
      unit: '台',
      note: bySystem,
      to: '/mobile/production',
    })
  }
  if (canProcessing.value) {
    const month = (processing.value?.data?.result || []).find((row) => row.month === today.value.slice(0, 7))
    const pTerms = processingTerms.value
    items.push({
      label: pTerms.outputLabel,
      value: Number(month?.cut_quantity || 0).toLocaleString('zh-CN'),
      unit: pTerms.outputUnit,
      note: `${pTerms.pickupLabel} ${month?.pickup_count || 0} ${pTerms.pieceUnit}`,
      to: { path: '/mobile/production', query: { seg: 'processing' } },
    })
  }
  if (!canGrowth.value || !canProcessing.value) {
    if (canProcurement.value && items.length < 4) {
      const purchaseTotals = purchases.value?.[0]?.data?.[0]
      if (purchaseTotals?.n && purchaseTotals.total != null) items.push({
        label: '今年采购',
        ...money(purchaseTotals?.total),
        note: `${purchaseTotals?.n || 0} 笔`,
        to: { path: '/mobile/business', query: { seg: 'purchase' } },
      })
    }
    if (!canSales.value && canProcurement.value && items.length < 4) {
      const paymentTotals = payments.value?.[0]?.data?.[0]
      if (paymentTotals?.n && paymentTotals.total != null) items.push({
        label: '今年付款',
        ...money(paymentTotals?.total),
        note: `${paymentTotals?.n || 0} 笔`,
        to: { path: '/mobile/business', query: { seg: 'purchase' } },
      })
    }
    if (canSales.value && items.length < 4 && hasProductionProfile()) {
      items.push({
        label: '到期待发',
        value: String(dueLines.value.length),
        unit: '批',
        note: dueLines.value.length ? '待安排发货' : '无逾期未发',
        to: '/mobile/business',
      })
    }
  }
  return items
})

// ---- 今天公司里 ----
const events = computed(() => activity.value?.events.value || [])
const eventKey = ref('')
const event = computed<ActivityEvent | null>(() => (activity.value?.events.value || []).find((item) => item.key === eventKey.value) || null)
const eventOpen = computed({ get: () => Boolean(event.value), set: (value) => { if (!value) eventKey.value = '' } })

// ---- 其他 ----
const orderRead = computed(() => !orders.value || (orders.value.data == null && !orders.value.error) ? { loading: canSales.value } : orders.value)
const dueLines = computed(() => salesOrderLines(orders.value?.data || [], 'due').sort((a, b) => a.due.localeCompare(b.due)))
const meters = computed(() => ((electricity.value?.data?.result || []) as { row_kind?: string }[]).filter((row): row is ElectricityMeter => row.row_kind === 'meter'))
const attendanceSum = computed(() => ((attendance.value?.data?.result || []) as { row_kind?: string }[]).find((row): row is AttendanceSummary => row.row_kind === 'summary') || null)
const showElectricity = computed(() => canElectricity.value && !electricity.value?.error && meters.value.length > 0)
const showAttendance = computed(() => canAttendance.value && !attendance.value?.error && Boolean(attendanceSum.value?.personCount || attendanceSum.value?.policyLoaded))
const showOtherSection = computed(() => (canSales.value && (hasProductionProfile() || dueLines.value.length > 0)) || showElectricity.value || showAttendance.value)

type Other = 'due' | 'electricity' | 'attendance' | ''
const other = ref<Other>('')
const otherOpen = computed({ get: () => Boolean(other.value), set: (value) => { if (!value) { other.value = ''; docs.value = [] } } })
// 到期没发的订单：点一行在同一层看订单卡，卡里的关联单接着点，“返回”退回上一张或列表（和经营页同一张卡）。
type DueDoc = { doctype: 'Sales Order'; name: string; customer: string; itemName?: string; itemIndex?: number } | { doctype: SalesDocType; name: string; customer: string }
const docs = ref<DueDoc[]>([])
const doc = computed(() => docs.value[docs.value.length - 1] || null)
const openDoc = (next: DueDoc) => { docs.value = [...docs.value, next] }
const otherTitle = computed(() => ({ due: '到期没发的订单', electricity: '电费余额', attendance: '这周考勤', '': '' })[other.value])
const meterName = (meter: ElectricityMeter) => meter.account_name || meter.key
const money2 = (value: unknown) => Number(value || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
</script>

<template>
  <MobilePage>
    <MobilePageHead title="今天" :read-at="hasProductionProfile() || stats.length || showBossFigures ? readAt : undefined" :read-failed="readFailed" mark @refresh="readAll">
      <button v-if="asks.length" class="m-urgent" type="button" @click="selectedKey = asks[0]!.key">
        <CircleAlert :size="21" /><b>{{ asks.length }} 件{{ ATTENTION_LABELS.todo }}</b>
        <span v-if="late">{{ late }} 件已超回复期</span><ChevronRight :size="18" />
      </button>
    </MobilePageHead>

    <section v-if="(!board || asksReady) && !asks.length && brief" class="m-ask-card">
      <button type="button" class="m-brief" @click="briefOpen = true">
        <span>{{ brief.label }}</span><b :class="{ 'm-brief--market': brief.kind === 'market' }">{{ brief.title }}</b><em v-if="brief.sub">{{ brief.sub }}</em>
      </button>
    </section>
    <section v-if="asksReady && asks.length && brief" class="m-brief-strip">
      <button type="button" class="m-brief-strip__main" @click="briefOpen = true">
        <span>{{ brief.label }}</span><b>{{ brief.title }}</b>
      </button>
    </section>

    <section v-if="showOpenCard || openingHint || showEntry || showScan" class="m-open" aria-label="开箱与投件">
      <MobileRow v-if="openingHint" title="开箱进度" :right="openingHint.count + ' / 5 步已就绪'"
        :sub="openingHint.next && '待核对 · ' + openingHint.next" wrap />
      <UiButton v-if="showOpenCard" variant="primary" class="m-open__main" @click="intakeOpen = true">投一张单据试试</UiButton>
      <MobileRow v-if="showEntry" title="记一笔" clickable @select="$router.push('/mobile/entry')" />
      <MobileRow v-if="showScan" title="扫一扫" sub="查批次在哪、移库、报工、质检" clickable @select="$router.push('/mobile/scan')" />
      <MobileRow v-for="item in openGuides" :key="item.key" :title="item.label || item.subject" :sub="item.reason" clickable @select="selectedKey = item.key" />
    </section>

    <MobileBossFigures v-if="showBossFigures" :figures="boss" :month="bossMonth(today)" />

    <MobileSection v-if="!hasProductionProfile()" :aside="dateLine" label="经营">
      <MobileRow v-for="link in tradeLinks" :key="link.seg" :title="link.label" clickable
        @select="$router.push({ path: '/mobile/business', query: { seg: link.seg } })" />
      <MobileRow v-if="canAccessPath('/mobile/ask')" title="问一问" clickable @select="$router.push('/mobile/ask')" />
      <p v-if="!tradeLinks.length && !canAccessPath('/mobile/ask')" class="m-mute">当前账号还没有可查看的业务</p>
    </MobileSection>
    <MobileSection v-if="!showBossFigures && (netRow?.n || net?.error || tradeCompany?.error)" label="本月净销售" :aside="today">
      <ReadBlock :reads="[tradeCompany || {}, net || {}]" label="本月净销售">
        <MobileRow v-if="netRow?.net != null && Number.isFinite(Number(netRow.net))" title="未税净额" :sub="netRow.n + ' 笔，含退货'"
          :right="money2(netRow.net) + ' ' + currency" wrap clickable @select="$router.push('/mobile/business')" />
        <p v-else class="m-mute">净额待核对</p>
      </ReadBlock>
    </MobileSection>
    <MobileSection v-if="stats.length || statReads.some(read => read?.error || read?.loading)" :label="hasProductionProfile() ? '这个月' : '购销概况'">
      <ReadBlock :reads="statReads" label="购销概况">
        <MobileStats v-if="stats.length" :stats="stats" />
      </ReadBlock>
    </MobileSection>

    <MobileSection v-if="canActivity" :aside="dateLine" label="今日动态">
      <ReadBlock :reads="activity?.reads || {}" label="今天的动态">
        <p v-if="!events.length" class="m-mute">今天还没有办事</p>
        <MobilePager :key="today" :items="events" v-slot="{ rows }">
          <MobileRow v-for="item in rows" :key="item.key" :data-scroll-key="item.key" :title="item.text" :sub="item.customerName"
            :right="item.amount !== null ? money2(item.amount) : ''" clickable @select="eventKey = item.key">
            <template #tag><UiTag :meaning="item.version === '作废' ? 'error' : item.tone">{{ item.version === '登记' ? item.note : item.version }}</UiTag></template>
          </MobileRow>
        </MobilePager>
      </ReadBlock>
    </MobileSection>

    <MobileSection v-if="showOtherSection" label="其他">
      <ReadBlock v-if="canSales" :reads="orderRead" label="到期没发的订单">
        <MobileRow title="到期没发的订单" :sub="dueLines[0] ? `${dueLines[0].order.customer_name || dueLines[0].order.customer} 等` : '没有到期没发的'" clickable @select="other = 'due'">
          <template #right><UiTag v-if="dueLines.length" meaning="notice">{{ dueLines.length }} 批</UiTag><span v-else>0</span></template>
        </MobileRow>
      </ReadBlock>
      <MobileRow v-if="showElectricity" title="电费余额" :sub="meters[0]?.latest ? `截至 ${monthDay(meters[0].latest)}` : ''" :right="meters.map((meter) => `${meterName(meter)} ${wanText(meter.balance).replace(' ', ' ')}`).join('　')" clickable @select="other = 'electricity'" />
      <MobileRow v-if="showAttendance" title="这周考勤" :sub="attendanceSum ? `${attendanceSum.personCount} 人` : ''" :right="attendanceSum ? `迟到 ${attendanceSum.counts.late}　没打卡 ${attendanceSum.counts.none}` : ''" clickable @select="other = 'attendance'" />
    </MobileSection>

    <MobileAttentionSheet v-if="board" :item="selected" :asking="selected ? board.askings.value.get(selected.key) : null" :owner="board.owner.value"
      @close="selectedKey = ''" />

    <MobileSheet v-if="showOpenCard" v-model:open="intakeOpen" title="投一张">
      <DirectIntakePanel mobile />
    </MobileSheet>

    <MobileSheet v-model:open="eventOpen">
      <ActivityDetail v-if="event" :key="event.key" :event="event" />
    </MobileSheet>

    <MobileSheet v-model:open="otherOpen" :depth="docs.length" :title="otherTitle">
      <template v-if="other === 'due' && doc">
        <UiButton variant="link" @click="docs = docs.slice(0, -1)">{{ docs.length > 1 ? '返回上一张' : '返回列表' }}</UiButton>
        <SalesCustomerDetail v-if="doc.doctype === 'Sales Order'" :key="`order:${doc.name}`" :record="doc" :customer="doc.customer"
          @open="(record) => openDoc({ ...record, customer: doc!.customer } as DueDoc)" @saved="readAll" @close="docs = []" />
        <SalesDocumentDetail v-else :key="`${doc.doctype}:${doc.name}`" :doctype="doc.doctype" :name="doc.name"
          @open="(doctype, name) => openDoc({ doctype, name, customer: doc!.customer })" @saved="readAll" />
      </template>
      <ReadBlock v-else-if="other === 'due'" :reads="orderRead" label="到期没发的订单">
        <p v-if="!dueLines.length" class="m-mute">没有到期没发的订单</p>
        <MobileRow v-for="line in dueLines" :key="line.key" :title="line.order.customer_name || line.order.customer"
          :sub="[itemLabel(line.item), line.order.po_no && `订单号 ${line.order.po_no}`, `交期 ${monthDay(line.due)}`].filter(Boolean).join(' · ')"
          :right="`还剩 ${fmtNumber(line.remaining, 3)} ${sayUom(line.item.uom)}`" wrap clickable
          @select="openDoc({ doctype: 'Sales Order', name: line.order.name, customer: line.order.customer, itemName: line.item.name, itemIndex: line.index })" />
      </ReadBlock>
      <MobileFacts v-else-if="other === 'electricity'" :facts="meters.flatMap((meter) => [[`${meterName(meter)} 余额`, money2(meter.balance)], [`${meterName(meter)} 每天扣`, meter.average == null ? '—' : money2(meter.average)], [`${meterName(meter)} 还够`, meter.remainingDays == null ? '—' : `${meter.remainingDays} 天`]] as [string, string][])" />
      <MobileFacts v-else-if="other === 'attendance' && attendanceSum" :facts="[['人数', `${attendanceSum.personCount} 人`], ['正常出勤', `${attendanceSum.counts.work} 人次`], ['夜班', `${attendanceSum.counts.nights} 人次`], ['迟到', `${attendanceSum.counts.late} 人次`], ['只打一次卡', `${attendanceSum.counts.single} 人次`], ['没打卡', `${attendanceSum.counts.none} 人次`]]" />
    </MobileSheet>

    <MobileSheet v-model:open="briefOpen" :title="brief?.label">
      <template v-if="brief">
        <p class="m-brief-title">{{ brief.title }}</p>
        <p v-if="brief.summary" class="m-brief-text">{{ brief.summary }}</p>
        <MobileFacts :facts="([['来源', brief.source_label], ['日期', brief.published_date ? monthDay(brief.published_date) : '']] as [string, string][]).filter(([, value]) => value)" />
        <a v-if="brief.source_url" class="m-brief-link" :href="brief.source_url" target="_blank" rel="noopener noreferrer">查看原文</a>
      </template>
    </MobileSheet>
  </MobilePage>
</template>

<style scoped>
.m-urgent { display: flex; align-items: center; gap: 8px; width: 100%; min-height: 52px; margin-top: 10px; padding: 10px 14px; background: var(--ds-card); border-radius: 18px; box-shadow: var(--m-card-shadow); text-align: left; font-size: var(--ds-fs-body); }
.m-urgent b { font-weight: 500; }
.m-urgent svg:first-child { color: var(--m-blue); }
.m-urgent span { color: var(--m-overdue); font-size: var(--ds-fs-caption); }
.m-urgent svg:last-child { margin-left: auto; color: var(--m-secondary); }
.m-ask-card { padding: 16px 16px 0; border-radius: var(--ds-radius-card); background: var(--ds-card); }
.m-brief { display: flex; flex-direction: column; gap: 4px; width: 100%; min-height: 44px; padding: 0 0 14px; border: 0; background: none; color: var(--ds-text); font: inherit; text-align: left; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-brief:active { background: var(--ds-selected); }
.m-brief span, .m-brief em { color: var(--ds-muted); font-size: var(--ds-fs-caption); font-style: normal; }
.m-brief b { font-size: var(--ds-fs-card); font-weight: var(--ds-weight-strong); line-height: 1.35; display: -webkit-box; overflow: hidden; -webkit-line-clamp: 2; -webkit-box-orient: vertical; }
.m-brief b.m-brief--market { font-size: var(--ds-fs-stat); line-height: 1.15; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; }
.m-brief-title { margin: 0; font-weight: var(--ds-weight-medium); line-height: 1.5; }
.m-brief-text { margin: 0; line-height: 1.6; }
.m-brief-strip { display: flex; align-items: center; gap: 10px; padding: 10px var(--ds-space-4); border: 1px solid var(--ds-line); border-radius: var(--ds-radius-card); background: var(--ds-card); }
.m-brief-strip__main { display: flex; flex: 1 1 auto; min-width: 0; flex-direction: column; gap: 2px; padding: 0; border: 0; background: none; color: var(--ds-text); font: inherit; text-align: left; cursor: pointer; }
.m-brief-strip__main span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-brief-strip__main b { font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.m-brief-link { display: inline-flex; align-items: center; min-height: 44px; color: var(--ds-accent); text-decoration: none; }
.m-open { display: grid; gap: 4px; padding: 16px; border-radius: var(--ds-radius-card); background: var(--ds-card); box-shadow: var(--m-card-shadow); }
.m-open__main.m-open__main { width: 100%; min-height: 50px; font-size: var(--ds-fs-body); }
.m-mute { margin: 0; padding: var(--ds-space-3) 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
