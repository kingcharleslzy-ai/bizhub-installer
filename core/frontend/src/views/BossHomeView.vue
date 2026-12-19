<script setup lang="ts">
// 通用档案的电脑首屏（方案 6.4 第 2 批）：顶上写明月份、公司、币种、截至哪天，右边“投一张”和“遮住金额”；
// 下面严格五个能点的数（账上资金、客户还欠、还欠供方、库存占款、本月净销售），读法和手机“今天”同一份（erpnext/bossFigures.ts）。
// 企业档案不走这页：它们的首页由企业路由定，这页只在通用档案路由里登记。
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import UiButton from '@/components/ui/UiButton.vue'
import UiDetailPanel from '@/components/ui/UiDetailPanel.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import BossFigures from '@/components/boss/BossFigures.vue'
import DirectIntakePanel from '@/components/intake/DirectIntakePanel.vue'
import { bossMonth, canSeeBossFigures, useBossFigures } from '@/erpnext/bossFigures'
import { canDirectIntake } from '@/erpnext/directIntake'
import { siteToday, sayDay } from '@/erpnext/documents'
import { erpnextBoot } from '@/erpnext/session'
import { ownerMaskingOn, setOwnerMasking } from '@/privacyMask'

const route = useRoute()
const router = useRouter()
const thisMonth = bossMonth(siteToday())
const month = computed(() => {
  const value = String(route.query.month || '')
  return /^\d{4}-\d{2}$/.test(value) && value <= thisMonth ? value : thisMonth
})
function chooseMonth(event: Event) {
  const value = (event.target as HTMLInputElement).value
  void router.replace({ query: { ...route.query, month: value && value !== thisMonth ? value : undefined } })
}
const figures = useBossFigures(month)
const payload = figures.payload
const meta = computed(() => {
  const data = payload.value
  const company = data?.company || erpnextBoot.value?.default_company || ''
  return [month.value, company, data?.currency, data?.as_of ? `截至 ${sayDay(data.as_of)}` : ''].filter(Boolean).join(' · ')
})
const intakeOpen = ref(false)
</script>

<template>
  <div class="boss-home">
    <UiPageHeader title="经营概况" :reading="figures.loading.value && !payload" :read-at="figures.readAt.value" :read-failed="figures.failed.value"
      refresh :refreshing="figures.loading.value" @retry="figures.refresh()" @refresh="figures.refresh()">
      <template #summary>{{ meta }}</template>
      <template #actions>
        <label class="boss-home__month"><span class="sr-only">月份</span>
          <input type="month" :value="month" :max="thisMonth" aria-label="月份" @change="chooseMonth">
        </label>
        <UiButton :aria-pressed="ownerMaskingOn" @click="setOwnerMasking(!ownerMaskingOn)">{{ ownerMaskingOn ? '显示金额' : '遮住金额' }}</UiButton>
        <UiButton v-if="canDirectIntake" variant="primary" @click="intakeOpen = true">投一张</UiButton>
      </template>
    </UiPageHeader>
    <BossFigures v-if="canSeeBossFigures" :figures="figures" :month="month" />
    <p v-else class="boss-home__none">当前账号没有经营数字的查看权限</p>
    <UiDetailPanel :open="intakeOpen" title="投一张" @close="intakeOpen = false">
      <DirectIntakePanel />
    </UiDetailPanel>
  </div>
</template>

<style scoped>
.boss-home { display: grid; align-content: start; gap: var(--ds-space-5, 24px); min-width: 0; }
.boss-home__month input { min-height: 32px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); }
.boss-home__none { margin: 0; color: var(--ds-muted); }
.sr-only { position: absolute; width: 1px; height: 1px; overflow: hidden; clip: rect(0 0 0 0); white-space: nowrap; }
</style>
