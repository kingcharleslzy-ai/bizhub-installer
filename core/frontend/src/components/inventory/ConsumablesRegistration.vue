<script setup lang="ts">
import UiDateField from '@/components/ui/UiDateField.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { erpnextBoot } from '@/erpnext/session'
import { computed, ref, watch } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useCall, useList } from 'frappe-ui'
import { sayUom } from '@/utils/salesDisplay'
import { siteToday as today } from '@/erpnext/documents'
import type { EntryType, Item, Warehouse } from '@/erpnext/consumables'

const props = defineProps<{
  warehouse: string
  targets: (Warehouse & { label: string })[]
  items: Item[]
  typeNames: string[]
}>()
const emit = defineEmits<{ submitted: [] }>()

const date = ref(today())
const type = ref(props.typeNames[0] || '')
const itemCode = ref('')
const search = ref('')
const quantity = ref<number | string>('')
const target = ref('')
const remarks = ref('')
const error = ref('')
const registered = ref(false)
const saving = ref(false)
const lastAttempt = defineModel<{ contents: string; sourceKey: string }>('attempt')

// 办事前现场核对：打开登记时读取最新可用凭证类型，库存凭证由 ERPNext 校验并提交。
const types = useList<EntryType>({
  doctype: 'Stock Entry Type',
  fields: ['name', 'purpose'],
  filters: { name: ['in', props.typeNames] } as never,
  limit: props.typeNames.length,
  cacheKey: ['desktop-consumables-entry-types', props.typeNames.join()],
})
const options = computed(() => props.typeNames.flatMap((name) =>
  types.data?.some((row) => row.name === name) ? [{ label: name, value: name }] : [],
))
const items = computed(() => props.items.filter((item) => item.name === itemCode.value || item.item_name.includes(search.value.trim())))
const item = computed(() => props.items.find((entry) => entry.name === itemCode.value))
const purpose = computed(() => types.data?.find((entry) => entry.name === type.value)?.purpose)
const transfer = computed(() => purpose.value === 'Material Transfer')
watch(() => props.warehouse, () => { target.value = ''; registered.value = false })

const save = useCall<{ name: string; docstatus: number }, { doc: Record<string, unknown> }>({
  url: '/api/v2/method/frappe.client.submit',
  method: 'POST',
  immediate: false,
})
const read = useCall<{ docstatus: number }[], Record<string, unknown>>({
  url: '/api/v2/method/frappe.client.get_list',
  method: 'POST',
  immediate: false,
})

async function readSubmission(sourceKey: string) {
  return (await read.submit({
    doctype: 'Stock Entry',
    fields: ['name', 'docstatus'],
    filters: { bizhub_source_key: sourceKey },
    limit_page_length: 1,
  }) as { docstatus: number }[] | null)?.[0]
}

async function register() {
  if (saving.value || !erpnextBoot.value?.bizhub_page_write || !item.value || !purpose.value) return
  error.value = ''
  registered.value = false
  if (!date.value || date.value > today()) {
    error.value = '请选择启用当天至今天之间的日期。'
    return
  }
  if (!Number.isFinite(Number(quantity.value)) || Number(quantity.value) <= 0 || (transfer.value && !target.value)) {
    error.value = '数量须大于零，调拨时请选择调入车间。'
    return
  }

  const doc = {
    doctype: 'Stock Entry',
    company: erpnextBoot.value?.default_company,
    stock_entry_type: type.value,
    purpose: purpose.value,
    posting_date: date.value,
    set_posting_time: 1,
    remarks: remarks.value.trim(),
    items: [{
      item_code: item.value.name,
      qty: Number(quantity.value),
      uom: item.value.stock_uom,
      conversion_factor: 1,
      s_warehouse: purpose.value === 'Material Receipt' ? undefined : props.warehouse,
      t_warehouse: transfer.value ? target.value : purpose.value === 'Material Receipt' ? props.warehouse : undefined,
      allow_zero_valuation_rate: 1,
      basic_rate: 0,
      set_basic_rate_manually: 1,
    }],
  }
  const contents = JSON.stringify(doc)
  if (lastAttempt.value?.contents !== contents) {
    lastAttempt.value = { contents, sourceKey: `consumables-page:${crypto.randomUUID()}` }
  }
  const sourceKey = lastAttempt.value.sourceKey
  saving.value = true
  try {
    // The standard API submits an unsaved document in one request.
    const failure = await save.submit({ doc: { ...doc, bizhub_source_key: sourceKey } }).then(() => undefined, (error) => error)
    // A response can be lost after posting. Read the stable source key before reporting failure.
    const posted = await readSubmission(sourceKey).catch(() => undefined)
    if (posted?.docstatus !== 1) throw failure || new Error('提交结果尚未读回，请用原内容重试。')
    lastAttempt.value = undefined
    quantity.value = ''
    remarks.value = ''
    registered.value = true
    emit('submitted')
  } catch (failure) {
    error.value = failure instanceof Error ? failure.message : '登记失败，请核对后重试。'
  } finally {
    saving.value = false
  }
}
</script>


<template>
  <ReadBlock :reads="types" label="耗材登记类型">
    <p v-if="types.data && options.length !== typeNames.length" class="inv-alert">本站的耗材凭证类型尚未装齐。</p>
    <form v-else class="inventory-form" @submit.prevent="register">
      <label class="inventory-field">日期<UiDateField v-model="date" :max="today()" :disabled="saving" required /></label>
      <label class="inventory-field">类型
        <select v-model="type" :disabled="saving || !types.data" required><option v-for="option in options" :key="option.value" :value="option.value">{{ option.label }}</option></select>
      </label>
      <label class="inventory-field">搜索物料<input v-model="search" type="search" :disabled="saving" /></label>
      <label class="inventory-field">物料
        <select v-model="itemCode" :disabled="saving" required>
          <option value="">选择物料</option>
          <option v-for="row in items" :key="row.name" :value="row.name">{{ row.item_name }} · {{ sayUom(row.stock_uom) }}</option>
        </select>
      </label>
      <label class="inventory-field">{{ item ? `数量（${sayUom(item.stock_uom)}）` : '数量' }}
        <input v-model="quantity" type="number" min="0" step="any" :disabled="saving" required />
      </label>
      <label v-if="transfer" class="inventory-field">调入车间
        <select v-model="target" :disabled="saving" required>
          <option value="">选择调入车间</option><option v-for="row in targets" :key="row.name" :value="row.name">{{ row.label }}</option>
        </select>
      </label>
      <label class="inventory-field">备注<textarea v-model="remarks" maxlength="1000" :disabled="saving" /></label>
      <UiButton variant="primary" type="submit" :disabled="saving || !item || !purpose">{{ saving ? '正在登记…' : '提交登记' }}</UiButton>
      <p v-if="error" class="inv-alert" role="alert">{{ error }}</p>
      <p v-if="registered" role="status">已登记</p>
    </form>
  </ReadBlock>
</template>
