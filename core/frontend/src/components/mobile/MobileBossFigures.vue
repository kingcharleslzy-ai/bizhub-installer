<script setup lang="ts">
// 手机“今天”的老板五数（只看不改）：两列四格，最后一条全宽“本月净销售”；和电脑首屏同一份读法（erpnext/bossFigures.ts）。
// 点一格从底下升起这个数的来源（构成＋逐笔，翻到最后一笔），逐笔点进原单。手机上没有任何办事按钮。
import { computed, ref } from 'vue'
import MobileSection from '@/components/mobile/MobileSection.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import NumberOriginStatement from '@/components/ui/NumberOriginStatement.vue'
import UiButton from '@/components/ui/UiButton.vue'
import { useBossFigureOrigin } from '@/erpnext/numberOrigin'
import { bossFigureOpenable, bossFigureTarget, type BossFigureView, type useBossFigures } from '@/erpnext/bossFigures'
import { sayDay } from '@/erpnext/documents'
import { wan } from '@/components/mobile/mobileRead'
import { ownerMaskingOn, setOwnerMasking } from '@/privacyMask'

const props = defineProps<{ figures: ReturnType<typeof useBossFigures>; month: string }>()
const origin = useBossFigureOrigin()
const items = computed(() => props.figures.items.value)
const aside = computed(() => {
  const data = props.figures.payload.value
  return [data?.currency, data?.as_of ? `截至 ${sayDay(data.as_of)}` : ''].filter(Boolean).join(' · ')
})
function amount(item: BossFigureView) {
  return item.value == null ? { value: item.text, unit: '' } : wan(item.value)
}
const sheetOpen = ref(false)
function open(item: BossFigureView) {
  if (!bossFigureOpenable(item)) return
  sheetOpen.value = true
  void origin.open(bossFigureTarget(item, props.month, props.figures.payload.value?.currency))
}
function close(value: boolean) {
  if (value) return
  sheetOpen.value = false
  origin.close()
}
</script>

<template>
  <MobileSection label="经营五数" :aside="aside">
    <div class="m-boss" role="list">
      <button v-for="item in items" :key="item.key" type="button" role="listitem" class="m-boss__cell"
        :class="[`m-boss__cell--${item.state}`, { 'm-boss__cell--wide': item.key === 'net_sales', 'm-boss__cell--notice': item.mismatch }]"
        :aria-label="`${item.label}：${amount(item).value}${amount(item).unit}${bossFigureOpenable(item) ? '，看来源' : ''}`"
        :disabled="!bossFigureOpenable(item)" @click="open(item)">
        <span>{{ item.label }}</span>
        <b>{{ amount(item).value }}<small v-if="amount(item).unit">{{ amount(item).unit }}</small></b>
        <em v-if="item.sub">{{ item.sub }}</em>
      </button>
    </div>
    <div class="m-boss__foot">
      <button v-if="figures.failed.value" type="button" class="m-boss__retry" @click="figures.refresh()">这次没读到 · 再读一次</button>
      <UiButton variant="link" :aria-pressed="ownerMaskingOn" @click="setOwnerMasking(!ownerMaskingOn)">{{ ownerMaskingOn ? '显示金额' : '遮住金额' }}</UiButton>
    </div>
  </MobileSection>
  <MobileSheet :open="sheetOpen" title="数字来源" :subtitle="origin.target?.label" @update:open="close">
    <NumberOriginStatement :statement="origin.statement" :loading="origin.loading" :error="origin.error" :reload="origin.reload"
      :more="origin.more" :more-loading="origin.moreLoading" :more-error="origin.moreError" inline />
  </MobileSheet>
</template>

<style scoped>
.m-boss { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
.m-boss__cell { display: flex; flex-direction: column; gap: 6px; min-width: 0; min-height: 96px; padding: 16px; border: 0; border-radius: 19px; background: var(--ds-card); box-shadow: var(--m-card-shadow); color: var(--ds-text); font: inherit; text-align: left; cursor: pointer; -webkit-tap-highlight-color: transparent; }
.m-boss__cell:active { background: var(--ds-selected); }
.m-boss__cell:focus-visible { outline: 2px solid var(--m-blue); outline-offset: 2px; }
.m-boss__cell--wide { grid-column: 1 / -1; }
.m-boss__cell span { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-boss__cell b { overflow-wrap: anywhere; font-size: var(--ds-fs-stat); font-weight: var(--ds-weight-strong); line-height: 1.15; letter-spacing: -0.02em; font-variant-numeric: tabular-nums; }
.m-boss__cell b small { margin-left: 3px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); letter-spacing: 0; }
.m-boss__cell em { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-style: normal; }
/* 不是数的四态写成次要色正文，和金额分开。 */
.m-boss__cell--uninitialized b, .m-boss__cell--forbidden b, .m-boss__cell--queued b, .m-boss__cell--loading b { color: var(--ds-secondary); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.m-boss__cell--error b { color: var(--m-overdue, var(--ds-warn)); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.m-boss__cell--notice b { color: var(--ds-warn); }
.m-boss__foot { display: flex; flex-wrap: wrap; align-items: center; justify-content: flex-end; gap: var(--ds-space-2); }
.m-boss__retry { min-height: 44px; padding: 0 var(--ds-space-3); border: 0; border-radius: 12px; background: var(--ds-warn-bg); color: var(--ds-warn); font: inherit; font-size: var(--ds-fs-caption); cursor: pointer; }
.m-boss__foot :deep(.ui-button) { min-height: 44px; }
</style>
