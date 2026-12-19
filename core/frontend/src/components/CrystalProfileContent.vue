<script setup lang="ts">
import { ATTACHMENT_TAG_CONFIG, INPUT_MATERIAL_LABEL, OBJECT_PROFILE_LABELS } from '@bizhub-desktop-profile/pageConfig'
import { readDoc } from '@/erpnext/write/nativeDocOps'
import NativeDocEditPanel from '@/erpnext/write/NativeDocEditPanel.vue'
import { computed, nextTick, reactive, ref, watch } from 'vue'
import { toast, useCall, useDoc } from 'frappe-ui'
import ObjectHomeSection from './ObjectHomeSection.vue'
import CrystalMovementList from './CrystalMovementList.vue'
import ErpnextOriginals from './ErpnextOriginals.vue'
import UiButton from './ui/UiButton.vue'
import UiTag from './ui/UiTag.vue'
import ReadBlock from '../erpnext/ReadBlock.vue'
import { hasViewSource, siteToday, useLinkedDocuments, humanRemarks } from '../erpnext/documents'
import {
  groupCrystalTransfers, crystalCutSummary, crystalInventoryConfig, crystalOutputLines, useCrystalOutputEntries, useCrystalRuns,
  zeroWeightLiftScrap,
  type CrystalRunStage, type CrystalSale, type StockVoucher,
} from '../erpnext/crystalProfile'
import { batchLabel, batchNote, useBatchMoves, useErpTranslations, type BatchBalance, type BatchMove, type BatchInfo } from '../erpnext/inventory'
import { useCrystalProcessingTasks } from '../erpnext/production'
import { requestCardAction, activeCardAction } from '@/composables/useCardActions'
import { applyBusinessEdit, getBusinessEditPermissions, previewBusinessEdit } from '@/api'
import { hasPermission } from '@/stores/auth'
import { formatHumanText } from '@/utils/businessText'
import { useProcessingQueue } from '../erpnext/processingQueue'
import { lifecycleOf } from '../erpnext/inventoryLifecycle'
import { sayLedgerMove, stockEntryPurpose } from '../erpnext/sayings'
import { originWarehouseLabel } from '../erpnext/numberOrigin'
import { fmtNumber, sayUom } from '@/utils/salesDisplay'

const props = defineProps<{ batch: BatchInfo; step: string; uniqueCrystal: boolean; asOf?: string; readonly?: boolean }>()
const emit = defineEmits<{ batchSaved: []; movementSaved: [] }>()
const batch = reactive({ ...props.batch })
async function reloadBatch() {
  const fresh = await readDoc('Batch', batch.name)
  batch.description = String(fresh.description || '')
  batch.bizhub_crystal_size = String(fresh.bizhub_crystal_size || '')
  batch.manufacturing_date = String(fresh.manufacturing_date || '')
  batch.disabled = Number(fresh.disabled || 0)
  batch.batch_qty = fresh.batch_qty == null ? null : Number(fresh.batch_qty)
  emit('batchSaved')
}
const runs = useCrystalRuns(batch.name)
const tasks = useCrystalProcessingTasks(batch.name)
// 在切队列登记在“在切晶体”页的来源里；没有这页的档案（通用版）不读。
const queue = hasViewSource('processing.overview', 'queue') ? useProcessingQueue() : null
const hasSeedTasks = computed(() => tasks.data?.some(task => task.requirement_kind === 'seed_cut' && task.pickup_stock_entry))
watch(hasSeedTasks, (needed) => { if (needed) void queue?.fetch() }, { immediate: true })
const pendingSeedTasks = computed(() => new Set((queue?.data?.result || [])
  .filter(row => row.batch === batch.name && !row.completed && row.task).map(row => row.task)))
const registering = ref(false)
async function registerOutput(task: NonNullable<typeof tasks.data>[number]) {
  const pending = () => !props.readonly && task.requirement_kind === 'seed_cut' && pendingSeedTasks.value.has(task.name)
  if (registering.value || !pending()) return
  registering.value = true
  const target = { dataset_key: 'erpnext.document', row_key: `Processing Task:${task.name}` }
  const notice = `保存后这轮加工完结，加工中仓剩余的${INPUT_MATERIAL_LABEL}按自用耗用出库。`
  const editorKey = 'bizhub.businessEdit.editor'
  try {
    const permissions = (await getBusinessEditPermissions())[target.dataset_key]
    if (!permissions?.length || !permissions.every(hasPermission)) throw new Error('没有登记完工的权限')
    const original = (await previewBusinessEdit({ ...target, patch: {} })).data.original_row
    const seen = original?.fields || original
    if (!seen || !pending() || activeCardAction.value) throw new Error('请重新打开在切任务核对')
    let editor = ''
    try { editor = localStorage.getItem(editorKey) || '' } catch { /* 本机不允许保存时手填 */ }
    let confirm = ''
    let save: (() => Promise<void>) | undefined
    const ready = await requestCardAction({
      title: '登记籽晶完结', description: notice, confirmLabel: '预检',
      fields: [
        { key: 'qty', label: '完工条数', inputmode: 'decimal', required: true, value: String(task.seed_quantity || '') },
        { key: 'date', label: '数量确认日', type: 'date', required: true, value: task.seed_quantity_confirmed_date || '' },
        { key: 'editor', label: '编辑人', required: true, value: editor },
        { key: 'reason', label: '修改原因', type: 'textarea', required: true },
      ],
      run: async ({ qty: quantity, date, reason, editor }) => {
        if (!date || !reason?.trim() || !editor?.trim()) throw new Error('请填写确认日、编辑人和修改原因')
        const qty = Number(quantity)
        if (!Number.isSafeInteger(qty) || qty <= 0) throw new Error('请填写正整数条数')
        const fields: Record<string, string | number> = {}
        if (qty !== task.seed_quantity) fields.seed_quantity = qty
        if (date !== task.seed_quantity_confirmed_date) fields.seed_quantity_confirmed_date = date
        if (!Object.keys(fields).length) throw new Error('没有修改内容')
        const request = { ...target, patch: { fields }, reason: reason.trim(), editor: editor.trim() }
        const { data } = await previewBusinessEdit(request)
        const impacts = data.impacts || []
        const messages = impacts.map((i: { message: string }) => formatHumanText(i.message)).join('；')
        if (!data.can_apply || impacts.some((i: { level: string }) => i.level === 'block')) {
          throw new Error(messages || '保存被规则拦截')
        }
        confirm = `${date} 完工 ${qty} 条。${notice}${messages}`
        const expected = Object.fromEntries(Object.keys(fields).map(key => [key, seen[key] ?? null]))
        save = async () => {
          if (!pending()) throw new Error('这条任务已不在切，请重新核对')
          await applyBusinessEdit({ ...request, expected_original: { fields: expected },
            acknowledge_warnings: impacts.some((i: { level: string }) => i.level === 'warn') })
          try { localStorage.setItem(editorKey, request.editor) } catch { /* 不影响登记 */ }
        }
      },
    })
    if (ready && save && await requestCardAction({ title: '确认籽晶完结', description: confirm, fields: [],
      confirmLabel: '确认影响并保存', run: save })) {
      void tasks.reload()
      void queue?.reload()
    }
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '未能读取在切任务')
  } finally {
    registering.value = false
  }
}
const moves = useBatchMoves(batch.name, 10000)
const cuttingOutput = useCrystalOutputEntries(batch, 'processing_slice_count', props.uniqueCrystal)
const finishedOutput = useCrystalOutputEntries(batch, 'finished_product', props.uniqueCrystal)
const item = useDoc<{ name: string; stock_uom: string }>({ doctype: 'Item', name: batch.item })
const balance = useCall<BatchBalance[], Record<string, string>>({
  url: '/api/v2/method/erpnext.stock.doctype.batch.batch.get_batch_qty',
  params: () => ({ batch_no: batch.name, posting_date: props.asOf || siteToday(), posting_time: '23:59:59' }),
  cacheKey: ['desktop-crystal-balance', batch.name, props.asOf || siteToday()],
})
const places = computed(() => (balance.data || []).filter(row => Number(row.qty) !== 0))
const moveRows = computed(() => moves.data || [])
const config = crystalInventoryConfig()
const voucherNames = (doctype: string) => [...new Set(moveRows.value.filter((row) => row.voucher_type === doctype).map((row) => row.voucher_no))]
const entries = useLinkedDocuments<StockVoucher>('Stock Entry',
  ['posting_date', 'stock_entry_type', 'purpose', 'remarks', 'bizhub_pickup_target_spec', 'bizhub_source', 'bizhub_source_key', 'bizhub_stock_operator',
    { items: ['name', 'item_name', 'qty', 'uom', 't_warehouse', 's_warehouse', 'batch_no', 'is_finished_item'] }],
  () => voucherNames('Stock Entry'), batch.name)
const deliveries = useLinkedDocuments<CrystalSale>('Delivery Note',
  ['customer', 'customer_name', 'is_return', 'po_no', 'lr_no', 'transporter_name',
    { items: ['batch_no', 'serial_and_batch_bundle', 'bizhub_customer_shipment_no'] }],
  () => voucherNames('Delivery Note'), batch.name)
const invoices = useLinkedDocuments<CrystalSale>('Sales Invoice', ['customer', 'customer_name', 'is_return', 'po_no'],
  () => voucherNames('Sales Invoice'), batch.name)
const entryOf = computed(() => new Map((entries.data || []).map((row) => [row.name, row])))
const saleOf = computed(() => new Map([...(deliveries.data || []), ...(invoices.data || [])]
  .map((row) => [row.name, row])))
function reloadMovements() {
  emit('movementSaved')
  for (const read of new Set([balance, ...stockReads.value, ...saleReads.value])) void read.reload()
}
const stockReads = computed(() => [moves, ...(voucherNames('Stock Entry').length ? [entries] : [])])
const saleReads = computed(() => [moves,
  ...(voucherNames('Delivery Note').length ? [deliveries] : []),
  ...(voucherNames('Sales Invoice').length ? [invoices] : []),
])
const translate = useErpTranslations(() => [...moveRows.value.map(row => row.voucher_type),
  ...(entries.data || []).map(row => row.stock_entry_type)], batch.name)
const unit = computed(() => sayUom(item.doc?.stock_uom))
const taskPickups = computed(() => new Set((tasks.data || []).map(task => task.pickup_stock_entry)))
const isInward = (move: BatchMove) => move.type_of_transaction === 'Inward'
const movementRows = computed(() => {
  const rows = new Map<string, { move: BatchMove; amount: number; route?: string }>()
  const routes = new Map<string, BatchMove[]>()
  for (const move of moveRows.value) {
    if (rows.has(move.name)) continue
    const amount = (move.entries || []).filter(row => row.batch_no === batch.name)
      .reduce((sum, row) => sum + Math.abs(Number(row.qty)), 0)
    rows.set(move.name, { move, amount })
    const entry = move.voucher_type === 'Stock Entry' ? entryOf.value.get(move.voucher_no) : undefined
    if (entry && stockEntryPurpose(entry) === 'Material Transfer') {
      const lines = entry.items || []
      const line = move.voucher_detail_no ? lines.find(row => row.name === move.voucher_detail_no)
        : lines.length === 1 ? lines[0] : undefined
      if (line?.s_warehouse && line.t_warehouse && (!line.batch_no || line.batch_no === batch.name)
        && move.warehouse === (isInward(move) ? line.t_warehouse : line.s_warehouse)) {
        const key = JSON.stringify([entry.name, line.name, line.s_warehouse, line.t_warehouse, amount])
        const legs = routes.get(key)
        if (legs) legs.push(move)
        else routes.set(key, [move])
      }
    }
  }
  for (const legs of routes.values()) {
    const [pair] = groupCrystalTransfers(legs, () => true)
    if (!pair || pair.length < 2) continue
    const outgoing = pair[0]!
    const incoming = pair.find(isInward)!
    const first = rows.get(legs[0]!.name)!
    first.move = outgoing
    first.route = `${originWarehouseLabel(outgoing.warehouse)} → ${originWarehouseLabel(incoming.warehouse)}`
    for (const leg of legs.slice(1)) rows.delete(leg.name)
  }
  return [...rows.values()]
})
const timeline = computed(() => movementRows.value.map(({ move, amount, route }) => {
  const entry = entryOf.value.get(move.voucher_no)
  const sale = saleOf.value.get(move.voucher_no)
  const transfer = !!route
  const where = route || originWarehouseLabel(move.warehouse)
  const status = lifecycleOf(move, batch.name, entry, config, false, sale)
  const pickup = taskPickups.value.has(move.voucher_no) || status?.value === 'picked' || config.picked.includes(entry?.stock_entry_type || '')
  const remigration = entry?.bizhub_source?.startsWith('remigration:sales_orders:') && isInward(move)
  const action = sayLedgerMove({ voucherType: move.voucher_type, qty: isInward(move) ? 1 : -1, entry, party: sale }, translate).action
  const what = remigration ? '销售搬迁补记（非实际入库）' : pickup ? '加工领料' : transfer ? '库存调拨' : action
  return { move, entry, sale, pickup, remigration, where, transfer, what: transfer ? `${what}（${where}）` : what,
    qty: [fmtNumber(amount, 3), unit.value].filter(Boolean).join(' '), remarks: humanRemarks(entry?.remarks), status }
}))
const pickups = computed(() => timeline.value.filter(row => row.pickup))
const inbound = computed(() => timeline.value.filter(row => isInward(row.move) && !row.pickup && !row.sale
  && row.entry?.purpose !== 'Repack' && row.move.voucher_type !== 'Delivery Note' && row.move.voucher_type !== 'Sales Invoice'))
const receipt = computed(() => inbound.value.find(row => !row.remigration && (row.move.voucher_type !== 'Stock Entry' || row.entry)))
// 没有单独实物照时改看入库单（含其来源消息）上的原图：批次登记的来源单加上实际入库流水，销售搬迁补记不算。
const inboundOriginals = computed(() => {
  const docs = [
    ...(batch.reference_doctype === 'Stock Entry' && batch.reference_name ? [{ doctype: 'Stock Entry', name: batch.reference_name }] : []),
    ...inbound.value.filter(row => !row.remigration && ['Stock Entry', 'Purchase Receipt'].includes(row.move.voucher_type))
      .map(row => ({ doctype: row.move.voucher_type, name: row.move.voucher_no })),
  ]
  return docs.filter((doc, i) => docs.findIndex(other => other.doctype === doc.doctype && other.name === doc.name) === i)
})
const receiptDate = computed(() => runs.data?.find(run => run.historical_inbound_date)?.historical_inbound_date
  || receipt.value?.move.posting_datetime.slice(0, 10))
const sales = computed(() => timeline.value.filter(row => row.status?.value === 'sold'))
const scrapped = computed(() => timeline.value.filter(row => row.status?.value === 'scrapped'))
const zeroWeightScrap = computed(() => zeroWeightLiftScrap(batch, runs.data, moves.data))
const returns = computed(() => timeline.value.filter(row => Number(row.sale?.is_return) === 1))
const requirementLabels = new Map([['exact_spec', '指定规格'], ['seed_cut', '切' + OBJECT_PROFILE_LABELS.seed], ['multi_spec', '多规格']])
const cutRows = computed(() => (props.uniqueCrystal ? cuttingOutput.data || [] : []).flatMap((entry) => {
  const rows = crystalOutputLines(entry, batch)
  return rows.length ? [{ entry, rows }] : []
}))
const cutSummary = computed(() => crystalCutSummary(cutRows.value))
const finishedRows = computed(() => (finishedOutput.data || []).flatMap((entry) => {
  const rows = crystalOutputLines(entry, batch)
  return rows.length ? [{ entry, rows }] : []
}))
// 只展示 ERPNext 在同一张凭证上登记的产出行。凭证有多块投料时仍按单展示产出。
const outputs = computed(() => (entries.data || []).flatMap((entry) => {
  if (entry.purpose !== 'Repack' || cutRows.value.some((cut) => cut.entry.name === entry.name)) return []
  const rows = (entry.items || []).filter((row) => Number(row.is_finished_item) === 1
    || (config.finishedWarehouse && row.t_warehouse?.replace(/ - [^-]+$/, '') === config.finishedWarehouse))
  return rows.length ? [{ entry, rows }] : []
}))
const stages = (rows: CrystalRunStage[] | undefined) => (rows || []).filter((row) => !Number(row.voided)
  && row.stage_date && row.stage_date <= siteToday()).sort((a, b) => a.stage_date.localeCompare(b.stage_date) || a.idx - b.idx)

// 和在切队列、超期关注同一个口径（processing_completion）：挂了领料凭证的切种子条数才算正式完结；
// 没挂凭证的条数照实显示但不计完结，提示先补挂凭证。
type SeedTask = { seed_quantity?: number; seed_quantity_confirmed_date?: string; pickup_stock_entry?: string }
function seedWords(task: SeedTask) {
  if (!(task.seed_quantity && task.seed_quantity > 0)) return ''
  return task.pickup_stock_entry
    ? `${OBJECT_PROFILE_LABELS.seed} ${task.seed_quantity} 条${task.seed_quantity_confirmed_date ? ` · 数量确认 ${task.seed_quantity_confirmed_date}` : ''}`
    : `切种子 ${task.seed_quantity} 条（未挂领料凭证，未计入完结）`
}

const sections = [
  { key: 'growth', label: '生长' }, { key: 'inbound', label: '入库' }, { key: 'pickup', label: '领料' },
  { key: 'cutting', label: '切割' }, { key: 'finished', label: '成品' }, { key: 'sale', label: '卖给谁' },
  { key: 'returns', label: '退货' }, { key: 'photos', label: ATTACHMENT_TAG_CONFIG.objectPhotoSectionTitle },
]
const opened = reactive(new Set<string>())
const root = ref<HTMLElement | null>(null)
function goTo(section: string) {
  root.value?.querySelector(`[id="crystal-${section}"]`)?.scrollIntoView({ block: 'start' })
}
watch(() => props.step, async (step) => {
  const aliases: Record<string, string> = { return: 'returns', exception: 'returns', product: 'finished' }
  const section = aliases[step] || step
  if (!sections.some((entry) => entry.key === section)) return
  await nextTick()
  goTo(section)
}, { immediate: true, flush: 'post' })
</script>

<template>
  <div ref="root" class="crystal-profile">
    <div class="crystal-overview">
      <strong>{{ batchLabel(batch) }}</strong>
      <UiTag>{{ batch.item_name }}</UiTag>
      <UiTag v-if="batch.bizhub_crystal_size">{{ batch.bizhub_crystal_size }}</UiTag>
      <UiTag v-if="zeroWeightScrap">{{ zeroWeightScrap.reason }}</UiTag>
      <span v-if="batch.manufacturing_date">生产日期 {{ batch.manufacturing_date }}</span>
    </div>
    <p v-if="batchNote(batch)">{{ batchNote(batch) }}</p>
    <p v-if="receiptDate">入库日期 {{ receiptDate }}</p>
    <ReadBlock :reads="balance" label="仓库结存">
      <p>{{ asOf ? `截至 ${asOf}` : '当前结存' }} · {{ places.map(row => `${originWarehouseLabel(row.warehouse)} ${fmtNumber(Number(row.qty), 3)} ${unit || ''}`).join('、') || '无结存' }}</p>
    </ReadBlock>
    <div v-if="!readonly" class="crystal-overview">
      <NativeDocEditPanel doctype="Batch" :name="batch.name" :label="OBJECT_PROFILE_LABELS.editObject" @saved="reloadBatch" />
      <NativeDocEditPanel v-if="receipt" :doctype="receipt.move.voucher_type" :name="receipt.move.voucher_no" label="改入库单" @saved="reloadMovements" />
    </div>
    <div class="crystal-jumps" :aria-label="OBJECT_PROFILE_LABELS.jump">
      <UiButton v-for="section in sections" :key="section.key" @click="goTo(section.key)">{{ section.label }}</UiButton>
    </div>

    <ObjectHomeSection id="crystal-growth" title="生长">
      <ReadBlock :reads="runs" label="生长轮次">
        <p v-if="!runs.data?.length">这个批次没有挂接生长轮次。</p>
        <details v-for="run in runs.data" :key="run.name" :open="step === 'growth' && runs.data?.length === 1"
          @toggle="($event.target as HTMLDetailsElement).open && opened.add(run.name)">
          <summary>
            {{ run.start_date }} · {{ run.workstation }}
            <span v-if="run.run_no && !run.run_no.startsWith('计划-')"> · {{ run.run_no }}</span>
            <UiTag>{{ run.status }}</UiTag>
          </summary>
          <p>{{ [run.crystal_system, run.run_size, run.end_date ? `结束 ${run.end_date}` : '', run.grade,
            run.crystal_weight_g != null ? `${run.crystal_weight_g} 克` : '',
            run.historical_inbound_date ? `入库 ${run.historical_inbound_date}` : ''].filter(Boolean).join(' · ') }}</p>
          <ul class="timeline">
            <li v-for="(stage, index) in stages(run.stages)" :key="index">
              <time>{{ stage.stage_date }}</time> {{ stage.stage }} {{ stage.operator }}
              <small v-if="humanRemarks(stage.remarks)">{{ humanRemarks(stage.remarks) }}</small>
            </li>
          </ul>
          <NativeDocEditPanel v-if="!readonly" doctype="Production Run" :name="run.name" :label="OBJECT_PROFILE_LABELS.editRun" @saved="runs.reload()" />
          <RouterLink v-if="!readonly" :to="{ path: '/growth/current', query: { run: run.name, pane: run.crystal_system.toLowerCase() } }">{{ OBJECT_PROFILE_LABELS.runDetail }}</RouterLink>
          <ErpnextOriginals v-if="opened.has(run.name)" doctype="Production Run" :name="run.name" />
        </details>
        <UiButton v-if="runs.hasNextPage" :disabled="runs.loading" @click="runs.next()">加载更多轮次</UiButton>
      </ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-inbound" title="入库">
      <ReadBlock :reads="stockReads" label="入库流水"><CrystalMovementList :readonly="readonly" @saved="reloadMovements" :rows="inbound" /></ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-pickup" title="领料">
      <ReadBlock :reads="stockReads" label="领料流水">
        <CrystalMovementList :readonly="readonly" edit-label="改领料单" @saved="reloadMovements" :rows="pickups.map((row) => ({ ...row, remarks: [row.entry?.bizhub_stock_operator, row.entry?.bizhub_pickup_target_spec, row.remarks].filter(Boolean).join(' · ') }))" />
      </ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-cutting" title="切割">
      <ReadBlock :reads="tasks" label="加工任务">
        <p v-if="!tasks.data?.length">没有挂接加工任务。</p>
        <div v-for="task in tasks.data" :key="task.name">
          <details @toggle="($event.target as HTMLDetailsElement).open && opened.add(task.name)">
            <summary>{{ task.business_date }} · {{ task.operation }} {{ task.operator }}</summary>
            <p>{{ [task.spec, requirementLabels.get(task.requirement_kind || ''), task.target_thickness_mm ? `厚 ${task.target_thickness_mm} 毫米` : '',
              seedWords(task),
              humanRemarks(task.remarks), humanRemarks(task.source_detail)].filter(Boolean).join(' · ') }}</p>
            <UiButton v-if="!readonly && task.requirement_kind === 'seed_cut' && pendingSeedTasks.has(task.name)" :disabled="registering" @click="registerOutput(task)">登记完工条数</UiButton>
            <NativeDocEditPanel view :readonly="readonly" doctype="Processing Task" :name="task.name" label="查看加工任务" @saved="tasks.reload(); moves.reload()" />
            <ErpnextOriginals v-if="opened.has(task.name)" doctype="Processing Task" :name="task.name" />
          </details>
          <NativeDocEditPanel v-if="!readonly" doctype="Processing Task" :name="task.name" label="改工序记录" @saved="tasks.reload(); moves.reload()" />
        </div>
        <UiButton v-if="tasks.hasNextPage" :disabled="tasks.loading" @click="tasks.next()">加载更多加工任务</UiButton>
      </ReadBlock>
      <ReadBlock v-if="uniqueCrystal" :reads="cuttingOutput" label="出片记录">
        <p v-if="!cutRows.length">没有挂接出片记录。</p>
        <p v-if="cutSummary.cuts.length">切了 {{ cutSummary.cuts.length }} 次 · 合计 {{ cutSummary.totals.map((total) => `${total.item} ${fmtNumber(total.qty, 3)} ${total.uom}`).join('，') }}</p>
        <div v-for="{ entry, rows, order } in cutSummary.cuts" :key="entry.name">
          <details :open="cutSummary.cuts.length <= 3" @toggle="($event.target as HTMLDetailsElement).open && opened.add(entry.name)">
            <summary>第 {{ order }} 次 · {{ entry.posting_date }} · {{ rows.map((row) => `${row.item_name} ${fmtNumber(Number(row.qty), 3)} ${row.uom}`).join('，') }} · 出片 {{ entry.bizhub_stock_operator }}</summary>
            <ul class="timeline"><li v-for="row in rows" :key="row.name">{{ row.item_name }} · {{ fmtNumber(Number(row.qty), 3) }} {{ row.uom }} · {{ originWarehouseLabel(row.t_warehouse || '') }}</li></ul>
            <NativeDocEditPanel view :readonly="readonly" doctype="Stock Entry" :name="entry.name" label="查看出片凭证" @saved="cuttingOutput.reload(); moves.reload()" />
            <ErpnextOriginals v-if="opened.has(entry.name)" doctype="Stock Entry" :name="entry.name" />
          </details>
          <NativeDocEditPanel v-if="!readonly" doctype="Stock Entry" :name="entry.name" label="改切割片数" @saved="cuttingOutput.reload(); reloadMovements()" />
        </div>
      </ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-finished" title="成品">
      <p v-if="!uniqueCrystal">同一{{ OBJECT_PROFILE_LABELS.shortId }}有多个批次，仅显示能沿这批库存流水查到的产出。</p>
      <ReadBlock v-if="uniqueCrystal" :reads="finishedOutput" label="成品入库">
        <p v-if="!finishedRows.length">没有挂接成品入库记录。</p>
        <details v-for="{ entry, rows } in finishedRows" :key="entry.name" @toggle="($event.target as HTMLDetailsElement).open && opened.add(entry.name)">
          <summary>{{ entry.posting_date }} · 成品入库 {{ entry.bizhub_stock_operator }}</summary>
          <ul class="timeline"><li v-for="row in rows" :key="row.name">{{ row.item_name }} · {{ fmtNumber(Number(row.qty), 3) }} {{ row.uom }} · {{ originWarehouseLabel(row.t_warehouse || '') }}</li></ul>
          <NativeDocEditPanel view :readonly="readonly" doctype="Stock Entry" :name="entry.name" label="查看成品入库凭证" @saved="finishedOutput.reload(); moves.reload()" />
          <ErpnextOriginals v-if="opened.has(entry.name)" doctype="Stock Entry" :name="entry.name" />
        </details>
      </ReadBlock>
      <ReadBlock :reads="stockReads" label="同单产出">
        <p v-if="!outputs.length">没有查到同一张库存凭证上的成品产出。</p>
        <details v-for="{ entry, rows } in outputs" :key="entry.name" @toggle="($event.target as HTMLDetailsElement).open && opened.add(entry.name)">
          <summary>{{ entry.posting_date }} · 加工出片的整单产出</summary>
          <ul class="timeline"><li v-for="row in rows" :key="row.name">{{ row.item_name }} · {{ fmtNumber(Number(row.qty), 3) }} {{ row.uom }}</li></ul>
          <NativeDocEditPanel view :readonly="readonly" doctype="Stock Entry" :name="entry.name" label="查看产出凭证" @saved="entries.reload(); moves.reload()" />
          <ErpnextOriginals v-if="opened.has(entry.name)" doctype="Stock Entry" :name="entry.name" />
        </details>
      </ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-sale" title="卖给谁">
      <ReadBlock :reads="[...saleReads, ...stockReads.slice(1)]" label="发货记录"><CrystalMovementList :readonly="readonly" @saved="reloadMovements" :rows="sales" /></ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-returns" title="退货">
      <template v-if="!readonly" #actions>
        <RouterLink :to="{ path: '/messages/attention', query: { q: batchLabel(batch) } }">查这个{{ OBJECT_PROFILE_LABELS.shortId }}的异常</RouterLink>
      </template>
      <ReadBlock :reads="saleReads" label="退货记录"><CrystalMovementList :readonly="readonly" @saved="reloadMovements" :rows="returns" /></ReadBlock>
      <ReadBlock :reads="stockReads" label="报废记录">
        <template v-if="scrapped.length">
          <h3>报废</h3>
          <CrystalMovementList :readonly="readonly" @saved="reloadMovements" :rows="scrapped" />
        </template>
      </ReadBlock>
      <ReadBlock v-if="!scrapped.length" :reads="[...stockReads, runs]" label="提炉报废记录">
        <template v-if="zeroWeightScrap">
          <h3>报废</h3>
          <ul class="timeline">
            <li><time>{{ zeroWeightScrap.date }}</time> {{ zeroWeightScrap.reason }}</li>
          </ul>
        </template>
      </ReadBlock>
    </ObjectHomeSection>

    <ObjectHomeSection id="crystal-photos" :title="ATTACHMENT_TAG_CONFIG.objectPhotoSectionTitle">
      <ErpnextOriginals doctype="Batch" :name="batch.name" :label="ATTACHMENT_TAG_CONFIG.objectPhotoSectionTitle"
        :only-tags="[ATTACHMENT_TAG_CONFIG.primaryObjectPhotoTag]"
        :related="batch.reference_doctype === 'Stock Entry' && batch.reference_name
          ? [{ doctype: 'Stock Entry', name: batch.reference_name }] : []"
        :fallback="inboundOriginals" :fallback-note="ATTACHMENT_TAG_CONFIG.inboundPhotoFallbackNote"
        :empty-text="ATTACHMENT_TAG_CONFIG.emptyObjectPhotoHint" images-only show-empty />
    </ObjectHomeSection>

    <ObjectHomeSection title="全部库存流水">
      <ReadBlock :reads="[...saleReads, ...stockReads.slice(1)]" label="库存流水"><CrystalMovementList :readonly="readonly" @saved="reloadMovements" :rows="timeline" /></ReadBlock>
    </ObjectHomeSection>
  </div>
</template>

<style scoped>
.crystal-overview, .crystal-jumps { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); margin-block: var(--ds-space-3); }
.crystal-jumps { gap: var(--ds-space-2); }
details { padding-block: var(--ds-space-2); border-bottom: 1px solid var(--ds-line); }
summary { cursor: pointer; }
.timeline { padding-left: 0; list-style: none; }
.timeline small { display: block; color: var(--ds-secondary); }
.timeline time { color: var(--ds-secondary); margin-right: var(--ds-space-2); }
</style>
