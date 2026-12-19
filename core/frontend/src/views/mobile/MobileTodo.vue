<script setup lang="ts">
// 手机“待办”：要你处理的、异常、关注、值班台在办四段切换，每段一列；点一件升起详情，当场回答或交值班台办。
// 哪件落在哪一段和电脑工作台同一份认法（erpnext/attention.ts 的 useAttentionBoard）。
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { CircleCheck } from '@lucide/vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import UiTag from '@/components/ui/UiTag.vue'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import MobilePage from '@/components/mobile/MobilePage.vue'
import MobilePageHead from '@/components/mobile/MobilePageHead.vue'
import MobileRow from '@/components/mobile/MobileRow.vue'
import MobileAttentionSheet from '@/components/mobile/MobileAttentionSheet.vue'
import { monthDay, useMobileBoard } from '@/components/mobile/mobileRead'
import { siteToday } from '@/erpnext/documents'
import { ATTENTION_LABELS, attentionModules, type AttentionItem, type AttentionTab } from '@/erpnext/attention'

const route = useRoute()
const router = useRouter()
function goBack() {
  const previous = window.history.state?.back
  if (previous && router.resolve(previous).path !== '/mobile/todo') router.back()
  else void router.replace('/mobile')
}

const { board: resource, readAll, readAt, readFailed, ready, asks } = useMobileBoard()
const board = resource.value!

type Seg = AttentionTab
const SEGS: { key: Seg; label: string; empty: string }[] = [
  { key: 'todo', label: ATTENTION_LABELS.todo, empty: '现在没有要你回答的事' },
  { key: 'anomaly', label: ATTENTION_LABELS.anomaly, empty: '现在没有异常' },
  { key: 'watch', label: ATTENTION_LABELS.watch, empty: '现在没有关注的事' },
  { key: 'duty', label: ATTENTION_LABELS.duty, empty: '值班台现在没有在办的事' },
]
// 选的段记在地址上（?seg=），今天页“全部 N 件”直接进“要你处理”。
// 原来的“待审”段并进了“在办”（12-09），旧链接 ?seg=review 落到在办。
const seg = computed<Seg>(() => route.query.seg === 'review' ? 'duty' : (SEGS.find((item) => item.key === route.query.seg)?.key || 'todo'))
function choose(key: string) { void router.replace({ query: { ...route.query, seg: key } }) }

const listOf = (key: Seg) => key === 'todo' ? asks.value : board.items.value.filter((item) => board.tabOf(item) === key)
const tabs = computed(() => SEGS.map((item) => ({ key: item.key, label: item.label, count: ready.value ? listOf(item.key).length : null })))
const rows = computed(() => listOf(seg.value))
const moduleLabel = (key: string) => attentionModules.value.find((module) => module.key === key)?.label || '其他'

const selectedKey = ref('')
const selected = computed<AttentionItem | null>(() => board.items.value.find((item) => item.key === selectedKey.value) || null)
function sub(item: AttentionItem) {
  const due = board.deadline(item)
  return [moduleLabel(item.module), item.subject, due ? monthDay(due) + ' 前回复' : monthDay(item.since)].filter(Boolean).join(' · ')
}
</script>

<template>
  <MobilePage>
    <MobilePageHead title="待办" back @back="goBack" :read-at="readAt" :read-failed="readFailed" @refresh="readAll" />
    <UiTabs class="m-segs" :tabs="tabs" :model-value="seg" @update:model-value="choose" />
    <ReadBlock :reads="board.open" label="待办">
      <button v-if="!ready" type="button" class="m-empty" @click="readAll">待同步，点此重读</button>
      <div v-else-if="!rows.length" class="m-empty">
        <CircleCheck :size="28" aria-hidden="true" />
        <b>{{ SEGS.find((item) => item.key === seg)?.empty }}</b>
      </div>
      <MobileRow v-for="item in ready ? rows : []" :data-scroll-key="item.key" :key="item.key" :title="item.label" :sub="sub(item)" wrap clickable @select="selectedKey = item.key">
        <template #tag>
          <span v-if="seg === 'todo' && board.deadline(item) && board.deadline(item) < siteToday()" class="m-late">已超回复期</span>
          <UiTag v-else :meaning="seg === 'watch' ? 'watch' : seg === 'anomaly' ? 'notice' : 'plan'">{{ ATTENTION_LABELS[seg] }}</UiTag>
        </template>
      </MobileRow>
    </ReadBlock>
    <MobileAttentionSheet :item="selected" :asking="selected ? board.askings.value.get(selected.key) : null"
      :work="selected ? board.dutyWorks.value.get(selected.key) : null" :owner="board.owner.value"
      @close="selectedKey = ''" />
  </MobilePage>
</template>

<style scoped>
.m-late { color: var(--m-overdue); font-size: var(--ds-fs-tag); }
.m-segs.m-segs { display: flex; align-self: stretch; }
.m-segs :deep(.ui-tabs__tab) { flex: 1 1 0; justify-content: center; padding: 0 6px; }
.m-empty { width: 100%; background: var(--ds-card); border-radius: var(--ds-radius-card); display: flex; flex-direction: column; align-items: center; gap: 6px; padding: 56px 24px; color: var(--ds-muted); text-align: center; }
.m-empty b { color: var(--ds-text); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.m-empty span { font-size: var(--ds-fs-caption); }
</style>
