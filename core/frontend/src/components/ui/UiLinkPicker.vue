<script setup lang="ts">
// 录入页的往来方、货品、仓库搜索下拉（事项 #238）：替掉原生 datalist（会露出货品编码、各浏览器样子不一）。
// 用 frappe-ui 自带的 Combobox 做服务器搜索（官方用法：绑 query、filterable=false、选中项留在选项里），不自己写下拉。
// 搜索仍走 erpnext/entry.ts 的 searchLink（官方 search_link，本人会话现取，权限由 ERPNext 判）。
// AI 预填给了几个候选（黄）时，点开先列候选；人一打字就改成搜索。
import { computed, ref, useAttrs, watch } from 'vue'
import { Combobox } from 'frappe-ui'
import { searchLink, type LinkOption, type LinkTarget } from '@/erpnext/entry'

defineOptions({ inheritAttrs: false })

const props = withDefaults(defineProps<{
  modelValue: string
  doctype: LinkTarget
  company?: string; includeServices?: boolean
  /** 已选值的中文名（打开草稿、预填、复制上一张时带进来，免得框里只剩编码）。 */
  label?: string
  /** AI 预填给的几个候选（黄）：点开先列这些。 */
  candidates?: LinkOption[]
  placeholder?: string
  tone?: '' | 'green' | 'yellow' | 'red'
  ariaLabel?: string
}>(), { label: '', candidates: undefined, placeholder: '', tone: '', ariaLabel: '' })

const emit = defineEmits<{
  'update:modelValue': [value: string]
  /** 人选定了一项（带选中项的中文名）。 */
  picked: [option: { value: string; label: string }]
  /** 人在框里打字（往来方据此认定“人接手了”，AI 不再覆盖）。 */
  typed: []
}>()

type Option = { value: string; label: string; description?: string }

// 外面给的 class 落在外框（管宽度、排版），其余属性（data-entry-field、aria）落到输入框上。
const attrs = useAttrs()
const rootClass = computed(() => attrs.class)
const inputAttrs = computed(() => Object.fromEntries(Object.entries(attrs).filter(([key]) => key !== 'class')))

// search_link 回 value（编码）、label（标题栏，可能没有）、description（逗号分隔的名称、规格）。
// 页面只露中文名和规格，编码不上屏（所有者 12-13 批评下拉露出内部货品编码）。
function toOption(option: LinkOption): Option {
  const item = props.doctype === 'Item'
  // 库存登记在说明末尾附加 ITEM_MARKER 和结构数据，先截掉再拆规格，避免把内部标识当说明。
  const description = String(option.description || '')
  const text = item ? description.replace(/BizHub 库存货品：.*/s, '') : description
  const parts = text.split(/,\s*/).map(part => part.trim()).filter(part => part && part !== option.value)
  // 只有货品的 value 是需隐藏的编码。往来方和仓库的标题可以与名称相同。
  const label = item && (!option.label || option.label === option.value)
    ? parts.shift() || option.value : option.label || option.value
  // 预填候选可能把外文名称放在唯一一段说明里，保留它供人辨认。
  const keepName = !option.label && parts.length === 1
  const rest = parts.filter(part => part !== label && (item || keepName || /\p{Script=Han}/u.test(part)))
  return { value: option.value, label, ...(rest.length ? { description: rest.slice(0, 2).join(' · ') } : {}) }
}

const found = ref<Option[]>([])
const query = ref('')
const open = ref(false)
const searching = ref(false)
const typedSinceOpen = ref(false)

const selected = computed<Option | null>(() => (props.modelValue
  ? { value: props.modelValue, label: props.label || found.value.find(item => item.value === props.modelValue)?.label || props.modelValue }
  : null))
const options = computed<Option[]>(() => {
  const list = !typedSinceOpen.value && props.candidates?.length ? props.candidates.map(toOption) : found.value
  const current = selected.value
  return current && !list.some(item => item.value === current.value) ? [current, ...list] : list
})

let timer = 0
let seq = 0
function search(text: string) {
  window.clearTimeout(timer)
  timer = window.setTimeout(async () => {
    const id = ++seq
    searching.value = true
    const rows = await searchLink(props.doctype, text, props.company, !props.includeServices).catch(() => [])
    if (id !== seq) return
    found.value = rows.map(toOption)
    searching.value = false
  }, 200)
}

function onOpen(value: boolean) {
  open.value = value
  if (!value) { typedSinceOpen.value = false; query.value = selected.value?.label || ''; return }
  if (!props.candidates?.length) search('')
}
function onQuery(value: string) {
  query.value = value
  if (!open.value || value === selected.value?.label) return
  typedSinceOpen.value = true
  emit('typed')
  search(value.trim())
}
function onPick(value: unknown) {
  const code = value == null ? '' : String(value)
  emit('update:modelValue', code)
  const option = options.value.find(item => item.value === code)
  if (code) emit('picked', { value: code, label: option?.label || code })
}
// 聚焦时全选框里的字：直接打字就是重新搜，不用先删。
function selectAll(event: FocusEvent) {
  const input = event.target as HTMLInputElement | null
  if (input && typeof input.select === 'function') window.requestAnimationFrame(() => input.select())
}
// 外面换了值（预填、打开草稿）：框里跟着显示中文名。
watch(() => [props.modelValue, props.label] as const, () => { if (!open.value) query.value = selected.value?.label || '' }, { immediate: true })
</script>

<template>
  <div class="entry-picker" :class="rootClass" :data-tone="tone || undefined">
    <Combobox
      v-bind="inputAttrs"
      :model-value="modelValue || null"
      :options="options"
      :query="query"
      :open="open"
      :filterable="false"
      open-on-focus
      size="md"
      variant="outline"
      :placeholder="placeholder"
      :empty-text="searching ? '正在找…' : '没找到，换个字试试'"
      :aria-label="ariaLabel || placeholder"
      @update:model-value="onPick"
      @update:query="onQuery"
      @update:open="onOpen"
      @focus="selectAll"
    />
  </div>
</template>

<style scoped>
/* 框的样子对齐录入页其它输入框：高 36、8 圆角、细线；AI 标记用底色（绿对上、黄待选、红没对上）。 */
.entry-picker { min-width: 0; }
.entry-picker :deep([data-slot='trigger']) {
  box-sizing: border-box;
  width: 100%;
  min-height: 36px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  box-shadow: none;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), background var(--ds-motion-fast) var(--ds-ease-out);
}
.entry-picker :deep([data-slot='trigger']:hover) { border-color: color-mix(in oklch, var(--ds-line-strong) 60%, var(--ds-text)); }
.entry-picker :deep([data-slot='trigger']:focus-within) { border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.entry-picker :deep([data-slot='input']) { color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); }
.entry-picker :deep([data-slot='input']::placeholder) { color: var(--ds-muted); }
.entry-picker[data-tone='green'] :deep([data-slot='trigger']) { border-color: color-mix(in oklch, var(--ds-success) 35%, var(--ds-line-strong)); background: var(--ds-success-bg); }
.entry-picker[data-tone='yellow'] :deep([data-slot='trigger']) { border-color: color-mix(in oklch, var(--ds-warn) 40%, var(--ds-line-strong)); background: var(--ds-warn-bg); }
.entry-picker[data-tone='red'] :deep([data-slot='trigger']) { border-color: color-mix(in oklch, var(--ds-danger) 35%, var(--ds-line-strong)); background: var(--ds-danger-bg); }
</style>
