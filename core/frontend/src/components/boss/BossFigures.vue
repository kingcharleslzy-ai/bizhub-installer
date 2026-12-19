<script setup lang="ts">
import TaxMatch from '@/components/opening/TaxMatch.vue'
import { taxReadable } from '@/erpnext/opening'
// 电脑首屏的老板五数：一排五格（汇总条 UiStatRow），每格能点，点开在同一张右侧卡里看这个数的来源（构成＋逐笔，翻到最后一笔），
// 再点逐笔进原单（同一张卡里往下一层）。账上资金的卡里另有“记一笔手续费”“核内部划转”（先预览再确认，电脑端本人有写权才出）。
// 每格五态分开写，未开账、无权、排队、没读到都不写成 0；读失败只留上次读成功的时刻和“再读一次”。
import { computed, watch } from 'vue'
import NumberOriginDrawer from '@/components/ui/NumberOriginDrawer.vue'
import UiStatRow from '@/components/ui/UiStatRow.vue'
import FundsActionPanel from './FundsActionPanel.vue'
import { useBossFigureOrigin } from '@/erpnext/numberOrigin'
import { bossFigureOpenable, bossFigureTarget, type BossFigureView, type useBossFigures } from '@/erpnext/bossFigures'

const props = defineProps<{ figures: ReturnType<typeof useBossFigures>; month: string }>()
const origin = useBossFigureOrigin()
const items = computed(() => props.figures.items.value)

function open(item: BossFigureView) {
  if (!bossFigureOpenable(item)) return
  void origin.open(bossFigureTarget(item, props.month, props.figures.payload.value?.currency))
}
const openFigure = computed(() => {
  const target = origin.target as { figure?: string } | undefined
  return target?.figure
})
// 手续费、划转办完：等五数重读成功，再用新的资金格（各账户余额、应有合计）重开来源卡，不拿办之前的构成去比新明细。
let reopenFunds = false
function afterFunds() {
  reopenFunds = true
  void props.figures.refresh()
}
watch(() => props.figures.readAt.value, () => {
  if (!reopenFunds || openFigure.value !== 'funds') return
  reopenFunds = false
  const item = items.value.find((row) => row.key === 'funds')
  if (item && bossFigureOpenable(item)) void origin.open(bossFigureTarget(item, props.month, props.figures.payload.value?.currency))
})
</script>

<template>
  <UiStatRow label="经营五数" class="boss-figures">
    <div v-for="item in items" :key="item.key" class="ui-stat" :class="{ 'is-notice': item.mismatch, [`boss-figure--${item.state}`]: true }">
      <span>{{ item.label }}</span>
      <button type="button" :aria-label="`${item.label}：${item.text}${bossFigureOpenable(item) ? '，看来源' : ''}`" :disabled="!bossFigureOpenable(item)" @click="open(item)">
        <b>{{ item.text }}</b>
      </button>
      <small v-if="item.sub">{{ item.sub }}</small>
    </div>
  </UiStatRow>
  <NumberOriginDrawer :origin="origin" @close="origin.close()">
    <TaxMatch v-if="openFigure === 'receivable' && taxReadable" direction="issued" compact />
    <FundsActionPanel v-if="openFigure === 'funds'" @done="afterFunds" />
  </NumberOriginDrawer>
</template>

<style scoped>
/* 五个数要能排一排对比：开着总管时主区约 820 宽，按汇总条默认每格 180 会掉成 4＋1，这里每格放到 148（数字字号随格宽缩，不截断）。 */
.boss-figures.ui-stats { grid-template-columns: repeat(auto-fit, minmax(min(100%, 148px), 1fr)); }
.boss-figures :deep(.ui-stat > button:disabled) { cursor: default; }
.boss-figures :deep(.ui-stat > button:focus-visible) { outline: 2px solid var(--ds-accent); outline-offset: 2px; border-radius: var(--ds-radius); }
/* 不是数的四态（未开账、无权、排队、没读到）用次要色正文字号，和真有数的大字分开，免得看成金额。 */
.boss-figure--uninitialized b, .boss-figure--forbidden b, .boss-figure--queued b, .boss-figure--loading b {
  color: var(--ds-secondary); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium);
}
.boss-figure--error b { color: var(--ds-warn); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
</style>
