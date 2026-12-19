<script setup lang="ts">
// 工序进度条（在制队列与卡片共用的唯一通用进度条）：一道工序一小格，绿＝做过、蓝＝正在做（轻轻一明一暗）、
// 橙＝过了计划还没见到、灰＝还没到。支持直接传入报表每行的 stage_steps，或传入有序工序名与当前位置（stages + current）。
import { computed } from 'vue'
import type { StageStep } from '@/erpnext/production'

const STATUS_LABELS = { observed: '做过', current: '正在做', overdue: '过了计划', pending: '没到' } as const

const props = defineProps<{
  steps?: readonly StageStep[]
  stages?: readonly string[]
  current?: number | null
  completed?: ReadonlySet<string>
  overdue?: boolean
  label?: string
  attention?: boolean
}>()

const resolvedSteps = computed<readonly StageStep[]>(() => {
  if (props.steps?.length) return props.steps
  return (props.stages || []).map((stage, index) => {
    const reached = props.current != null && index < props.current
    const status = props.completed?.has(stage) || reached
      ? 'observed'
      : index !== props.current ? 'pending' : props.overdue ? 'overdue' : 'current'
    return {
      stage,
      status,
      status_label: STATUS_LABELS[status],
      planned_start_date: null,
      observed_date: null,
      deviation_days: null,
    }
  })
})

function title(step: StageStep) {
  return [
    step.stage,
    step.status_label,
    step.planned_start_date ? `计划 ${step.planned_start_date.slice(5)}` : '',
    step.observed_date ? `实际 ${step.observed_date.slice(5)}` : '',
  ].filter(Boolean).join(' · ')
}
</script>

<template>
  <span class="stage-seq" :class="{ 'is-attention': attention }">
    <span class="stage-seq__bar" role="img" :aria-label="resolvedSteps.map((step) => `${step.stage}${step.status_label}`).join('，')">
      <i v-for="step in resolvedSteps" :key="step.stage" :class="`is-${step.status}`" :title="title(step)"></i>
    </span>
    <span v-if="props.label" class="stage-seq__label">{{ props.label }}</span>
  </span>
</template>

<style scoped>
.stage-seq { display: inline-flex; flex-wrap: wrap; align-items: center; gap: 4px var(--ds-space-2); min-width: 0; }
.stage-seq__bar { display: inline-flex; flex: none; align-items: center; gap: 2px; }
.stage-seq__bar i {
  display: block;
  width: 13px;
  height: 6px;
  border-radius: 2px;
  background: var(--ds-card-soft);
  transform-origin: left;
  animation: stage-seq-grow var(--ds-motion-slide) var(--ds-ease-out) both;
}
.stage-seq__bar i.is-observed { background: var(--ds-chart-1); }
.stage-seq__bar i.is-overdue { background: var(--ds-chart-3); }
.stage-seq__bar i.is-current { background: var(--ds-plan); animation: stage-seq-grow var(--ds-motion-slide) var(--ds-ease-out) both, stage-seq-breathe 2.4s ease-in-out var(--ds-motion-slide) infinite; }
.stage-seq__label { color: var(--ds-secondary); font-size: var(--ds-fs-tag); white-space: nowrap; }
.stage-seq.is-attention .stage-seq__label { color: var(--ds-warn); }
@keyframes stage-seq-grow { from { transform: scaleX(0); } }
@keyframes stage-seq-breathe { 50% { opacity: 0.4; } }
@media (prefers-reduced-motion: reduce) { .stage-seq__bar i { animation: none !important; } }
</style>
