<script setup lang="ts">
import type { BusinessDetailSection } from '../types/business-detail'
import { formatBusinessField, formatBusinessTextNumbers } from '../businessNumber'

withDefaults(defineProps<{
  sections: BusinessDetailSection[]
  emptyLabel?: string
}>(), { emptyLabel: '暂无可展示的结构化内容' })

function displayValue(value: unknown, label?: unknown): string {
  return formatBusinessField(label, value, { emptyLabel: '-' })
}
</script>

<template>
  <div class="biz-sections">
    <article v-for="section in sections" :key="section.key" class="biz-section">
      <header><strong>{{ section.title }}</strong><span v-if="section.rows">{{ section.rows.length }} 条</span></header>
      <p v-if="section.summary" class="biz-section__summary">{{ formatBusinessTextNumbers(section.summary, { maxFractionDigits: 2 }) }}</p>
      <dl v-if="section.fields?.length" class="biz-section__fields">
        <template v-for="field in section.fields" :key="field.key"><dt>{{ field.label }}</dt><dd :class="field.tone ? `is-${field.tone}` : ''">{{ displayValue(field.value, field.label) }}</dd></template>
      </dl>
      <div v-if="section.columns?.length && section.rows?.length" class="biz-section__table"><table><thead><tr><th v-for="column in section.columns" :key="column.field" :class="column.align ? `is-${column.align}` : ''">{{ column.label }}</th></tr></thead><tbody><tr v-for="(row,index) in section.rows" :key="index"><td v-for="column in section.columns" :key="column.field" :class="column.align ? `is-${column.align}` : ''">{{ displayValue(row[column.field], column.label) }}</td></tr></tbody></table></div>
      <p v-else-if="!section.summary && !section.fields?.length" class="biz-section__empty">{{ section.emptyLabel || emptyLabel }}</p>
    </article>
  </div>
</template>

<style scoped>
.biz-sections{display:grid;gap:10px}.biz-section{overflow:hidden;border:1px solid #d8dfda;border-radius:6px;background:#fffefa}.biz-section>header{display:flex;align-items:center;justify-content:space-between;gap:12px;padding:10px 12px;border-bottom:1px solid #e4e8e5;background:#f5f7f4}.biz-section>header strong{color:#263a30;font-size:13px}.biz-section>header span{color:#758079;font-size:11px}.biz-section__summary,.biz-section__empty{margin:0;padding:11px 12px;color:#44564d;font-size:12px;line-height:1.65;white-space:pre-wrap}.biz-section__empty{color:#7a857f}.biz-section__fields{display:grid;grid-template-columns:minmax(100px,140px) minmax(0,1fr);margin:0}.biz-section__fields dt,.biz-section__fields dd{margin:0;padding:8px 11px;border-bottom:1px solid #edf0ee;font-size:12px}.biz-section__fields dt{color:#6d7972;background:#fafbf9}.biz-section__fields dd{color:#283b31}.biz-section__fields .is-success{color:#26704f}.biz-section__fields .is-warning{color:#9b681f}.biz-section__fields .is-danger{color:#aa4b35}.biz-section__fields .is-muted{color:#7a857f}.biz-section__table{overflow:auto}.biz-section table{width:100%;border-collapse:collapse;font-size:12px}.biz-section th,.biz-section td{padding:8px 10px;border-bottom:1px solid #e8ece9;text-align:left;white-space:nowrap}.biz-section th{position:sticky;top:0;background:#f6f8f5;color:#637169;font-weight:650}.biz-section .is-center{text-align:center}.biz-section .is-right{text-align:right}@media(max-width:640px){.biz-section__fields{grid-template-columns:110px minmax(0,1fr)}}
</style>
