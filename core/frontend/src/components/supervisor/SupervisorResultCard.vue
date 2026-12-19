<script setup lang="ts">
// 总管只读结果卡（总管提速第一期批 C）：卡上的数由服务端照本轮查账结果原样给出，这里只排版、不算数。
// 按消息容器实际宽度排版（容器查询），不看是不是手机路由：桌面边栏最窄 340 也走窄版。
// 宽：表格，数字右对齐等宽；窄：每行一张带栏名的行卡，标题列左上、金额列在右，长金额放不下就独占一行，不截断。
import { computed } from 'vue'
import { ExternalLink } from '@lucide/vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import { openErpDocument } from '@/erpnext/documentCard'
import { canAccessPath } from '@/stores/auth'
import type { ResultCardDigest, ResultMetricCard, ResultTableCard } from '@/composables/useSupervisorStore'

// 第二期：card_digest 是刷新后读回、卡太大时服务端只存的摘要（标题、一句话、来源、打开对应页）。
const props = defineProps<{ card: ResultTableCard | ResultMetricCard | ResultCardDigest }>()
const emit = defineEmits<{ (event: 'open-view', view: NonNullable<ResultTableCard['open_view']>): void }>()

const table = computed(() => (props.card.kind === 'result_table' ? props.card : null))
const metric = computed(() => (props.card.kind === 'result_metric' ? props.card : null))
const digest = computed(() => (props.card.kind === 'card_digest' ? props.card : null))
const openView = computed(() => (props.card.kind === 'result_metric' ? undefined : props.card.open_view))
const notice = computed(() => (props.card.kind === 'card_digest' ? '' : props.card.notice))
const title = computed(() => props.card.title || '查询结果')
const countText = computed(() => {
  const card = table.value
  if (!card) return ''
  if (card.total_rows == null) return `已取 ${card.shown_rows} 条`
  return card.total_rows > card.shown_rows ? `共 ${card.total_rows} 条，列前 ${card.shown_rows} 条` : `共 ${card.total_rows} 条`
})
const sourceText = computed(() => [...props.card.source.filters_text, props.card.source.read_at ? `${props.card.source.read_at} 查` : '']
  .filter(Boolean).join(' · '))

const titleIndex = computed(() => table.value?.columns.findIndex((col) => col.role === 'title') ?? -1)
const amountIndexes = computed(() => (table.value?.columns || []).flatMap((col, i) => (col.role === 'amount' ? [i] : [])))
const otherIndexes = computed(() => (table.value?.columns || []).flatMap((col, i) =>
  i === titleIndex.value || amountIndexes.value.includes(i) ? [] : [i]))

function rowDoc(index: number) {
  return table.value?.row_docs?.[index] || null
}
function openRow(index: number) {
  const doc = rowDoc(index)
  if (doc) openErpDocument(doc.doctype, doc.name)
}
</script>

<template>
  <section class="sv-rc" :aria-label="title">
    <header class="sv-rc__head">
      <strong class="sv-rc__title">{{ title }}</strong>
      <small v-if="countText" class="sv-rc__count">{{ countText }}</small>
    </header>
    <p v-if="notice" class="sv-rc__notice" role="note">{{ notice }}</p>
    <p v-if="digest" class="sv-rc__digest">{{ digest.headline_text || '明细较多，打开对应页查看' }}</p>

    <UiStatRow v-if="metric" :label="title" class="sv-rc__stats">
      <div v-for="item in metric.items" :key="item.label" class="ui-stat">
        <span>{{ item.label }}</span>
        <b :class="{ 'sv-rc__muted': item.state !== 'value' && item.state !== 'zero' }">{{ item.value_text }}<small v-if="item.unit">{{ item.unit }}</small></b>
      </div>
    </UiStatRow>

    <template v-else-if="table">
      <table class="sv-rc__table">
        <thead>
          <tr><th v-for="col in table.columns" :key="col.label" :class="{ 'is-num': col.align === 'right' }" scope="col">{{ col.label }}</th></tr>
        </thead>
        <tbody>
          <tr v-for="(row, ri) in table.rows" :key="ri" :class="{ 'is-link': rowDoc(ri) }"
            :tabindex="rowDoc(ri) ? 0 : undefined" :role="rowDoc(ri) ? 'button' : undefined"
            @click="openRow(ri)" @keydown.enter.prevent="openRow(ri)" @keydown.space.prevent="openRow(ri)">
            <td v-for="(cell, ci) in row" :key="ci" :class="{ 'is-num': table.columns[ci]?.align === 'right' }">{{ cell ?? '—' }}</td>
          </tr>
        </tbody>
      </table>
      <ul class="sv-rc__rows">
        <li v-for="(row, ri) in table.rows" :key="ri">
          <component :is="rowDoc(ri) ? 'button' : 'div'" class="sv-rc__row" :type="rowDoc(ri) ? 'button' : undefined" @click="openRow(ri)">
            <span class="sv-rc__row-top">
              <span v-if="titleIndex >= 0" class="sv-rc__row-title">{{ row[titleIndex] ?? '—' }}</span>
              <span v-for="ai in amountIndexes" :key="ai" class="sv-rc__row-amount" :aria-label="`${table.columns[ai]?.label} ${row[ai] ?? '—'}`">
                <small v-if="amountIndexes.length > 1 || titleIndex < 0">{{ table.columns[ai]?.label }} </small>{{ row[ai] ?? '—' }}
              </span>
            </span>
            <span v-if="otherIndexes.length" class="sv-rc__row-meta">
              <span v-for="oi in otherIndexes" :key="oi"><em>{{ table.columns[oi]?.label }}</em>{{ row[oi] ?? '—' }}</span>
            </span>
          </component>
        </li>
      </ul>
    </template>

    <footer v-if="sourceText || (openView && canAccessPath(openView.path))" class="sv-rc__foot">
      <span class="sv-rc__source">{{ sourceText }}</span>
      <button v-if="openView && canAccessPath(openView.path)" type="button" class="sv-rc__open"
        @click="emit('open-view', openView)">
        <ExternalLink :size="13" aria-hidden="true" /><span>打开对应页</span>
      </button>
    </footer>
  </section>
</template>

<style scoped>
.sv-rc {
  container-type: inline-size; display: flex; flex-direction: column; gap: 8px; min-width: 0; padding: 10px 12px;
  border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card);
}
.sv-rc__head { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 2px 8px; min-width: 0; }
.sv-rc__title { min-width: 0; font-weight: var(--ds-weight-strong); overflow-wrap: anywhere; }
.sv-rc__count, .sv-rc__source { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-rc__notice { margin: 0; color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.sv-rc__muted { color: var(--ds-muted); }
.sv-rc__digest { margin: 0; overflow-wrap: anywhere; }
/* 汇总格的名称和值由本轮查账结果给出，可能是一串炉号或长单号：在卡里换行、不截断（首屏汇总条默认一行不换，放到窄边栏会撑出横滚）。 */
.sv-rc__stats .ui-stat > span, .sv-rc__stats .ui-stat b { white-space: normal; overflow-wrap: anywhere; }
.sv-rc__table { display: none; width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.sv-rc__table th, .sv-rc__table td { padding: 6px 8px; border-bottom: 1px solid var(--ds-line); text-align: left; vertical-align: top; overflow-wrap: anywhere; }
.sv-rc__table th { color: var(--ds-muted); font-weight: var(--ds-weight-medium); white-space: nowrap; }
.sv-rc__table .is-num { text-align: right; white-space: nowrap; }
.sv-rc__table tr.is-link { cursor: pointer; }
.sv-rc__table tr.is-link:hover, .sv-rc__table tr.is-link:focus-visible { background: var(--ds-hover); outline: none; }
.sv-rc__rows { display: flex; flex-direction: column; margin: 0; padding: 0; list-style: none; }
.sv-rc__row {
  display: flex; flex-direction: column; gap: 2px; width: 100%; min-height: 44px; padding: 8px 2px;
  border: 0; border-bottom: 1px solid var(--ds-line); background: none; color: var(--ds-text); font: inherit; text-align: left;
}
.sv-rc__rows li:last-child .sv-rc__row { border-bottom: 0; }
button.sv-rc__row { cursor: pointer; }
button.sv-rc__row:hover, button.sv-rc__row:focus-visible { background: var(--ds-hover); }
.sv-rc__row-top { display: flex; flex-wrap: wrap; align-items: baseline; justify-content: space-between; gap: 0 12px; min-width: 0; }
.sv-rc__row-title { flex: 1 1 8em; min-width: 0; font-weight: var(--ds-weight-medium); overflow-wrap: anywhere; }
/* 金额不截断：放不下时整段换到下一行靠右。 */
.sv-rc__row-amount { max-width: 100%; margin-left: auto; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.sv-rc__row-amount small { color: var(--ds-secondary); }
.sv-rc__row-meta { display: flex; flex-wrap: wrap; gap: 0 12px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.sv-rc__row-meta em { margin-right: 4px; color: var(--ds-muted); font-style: normal; }
.sv-rc__foot { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 4px 8px; }
.sv-rc__source { min-width: 0; overflow-wrap: anywhere; }
.sv-rc__open {
  display: inline-flex; align-items: center; gap: 4px; min-height: 32px; padding: 0 10px;
  border: 1px solid var(--ds-line-strong); border-radius: 999px; background: var(--ds-card-soft);
  color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); cursor: pointer;
}
.sv-rc__open:hover { background: var(--ds-hover); }
@container (min-width: 460px) {
  .sv-rc__table { display: table; }
  .sv-rc__rows { display: none; }
}
</style>
