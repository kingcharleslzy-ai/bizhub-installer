<script setup lang="ts">
// 规则地图（所有者 12-12 改版）：一页直读四类真源——账本自带设置、账本事务防线、AI 技能与阈值、企业厂规与词典，
// 首屏就是具体生效的规矩卡片和搜索框。为什么：旧版摘要、3×3 矩阵和标签争首屏，规矩被挤到折线下面（item 163 P2-6），
// “待下沉”提示又是按公式猜出来的，把本来就该写在程序里的防线标成假问题（e1567）。数全由后端现读（/api/attention/rule-map），
// 页面只做分类、搜索和显示，不另算。
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import api, { liveResourceKey } from '@/api'
import BusinessSearchField from '@bizhub-shared/components/BusinessSearchField.vue'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import UiEmpty from '../components/ui/UiEmpty.vue'
import UiFilterBar from '../components/ui/UiFilterBar.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import UiStatRow from '../components/ui/UiStatRow.vue'
import UiTabs, { type UiTabItem } from '../components/ui/UiTabs.vue'
import type { RuleItem, RuleMap, RuleSource, RuleSourceKey } from '../components/rule-map/ruleMapTypes'
import { accountRoleLabel } from '@/components/settings/accountPresentation'
import { desktopDeskRole } from '@/components/settings/settingsSurface'
import { deskDocument, deskSiteUrl } from '@/erpnext/documents'

const route = useRoute()
const router = useRouter()

// 规矩随设置、发布和厂规变，不跟业务版本走：十分钟内复用。
const read = useReadResource<RuleMap>({
  key: () => liveResourceKey('attention/rule-map', {}),
  fetcher: () => api.get('/api/attention/rule-map').then((response) => response.data as RuleMap),
  readOptions: { versioned: false, ttlMs: 600_000 },
})
const view = computed(() => read.data.value)
const sources = computed(() => view.value?.sources || [])
const rules = computed(() => view.value?.rules || [])

// 地址上的筛选：src 哪一类真源，q 搜索词。
const sourceKey = computed(() => String(route.query.src || 'all') as RuleSourceKey | 'all')
const applied = computed(() => String(route.query.q || '').trim())
const draft = ref(applied.value)
watch(applied, (value) => { draft.value = value })
function setQuery(patch: Record<string, string | undefined>) {
  void router.replace({ query: { ...route.query, ...patch } })
}

const SHORT: Record<RuleSourceKey, string> = { official: '账本自带', guard: '事务防线', skill: '技能阈值', enterprise: '厂规词典' }
const UNIT: Record<RuleSourceKey, string> = { official: '项', guard: '处', skill: '条', enterprise: '条' }
const tabs = computed<UiTabItem[]>(() => [
  { key: 'all', label: '全部' },
  ...sources.value.map((source) => ({ key: source.key, label: SHORT[source.key] })),
])
// 汇总格下面那一个补充数：同一类里另一种出处的条数（表单定制、阈值、词表）。
const extra = (source: RuleSource) => {
  const mine = rules.value.filter((rule) => rule.source === source.key)
  const count = (tag: string) => mine.filter((rule) => rule.tag.endsWith(tag)).length
  if (source.key === 'official') return count('表单定制') ? `表单定制 ${count('表单定制')} 处` : ''
  if (source.key === 'skill') return count('阈值') ? `阈值 ${count('阈值')} 个` : ''
  if (source.key === 'enterprise') return count('词表') ? `词表 ${count('词表')} 类` : ''
  return ''
}

const matched = computed(() => {
  const words = applied.value.toLowerCase().split(/\s+/).filter(Boolean)
  return rules.value.filter((rule) => (sourceKey.value === 'all' || rule.source === sourceKey.value)
    && words.every((word) => `${rule.title} ${rule.say} ${rule.value} ${rule.tag}`.toLowerCase().includes(word)))
})
// “全部”时按四类分段排，每段一个小标题；单看一类时不再写段名。
const sections = computed(() => sources.value
  .filter((source) => sourceKey.value === 'all' || source.key === sourceKey.value)
  .map((source) => ({ source, items: matched.value.filter((rule) => rule.source === source.key) })))
const shownCount = computed(() => matched.value.length)

function emptyText(source: RuleSource) {
  if (source.unreadable) return '这一类没读到，稍后再试'
  if (applied.value) return '没有对上的规矩'
  return source.key === 'enterprise' ? '尚未录入自定义厂规' : '这一类还没有规矩'
}
function deskHref(rule: RuleItem) {
  if (!desktopDeskRole() || !rule.doctype) return ''
  return rule.name ? deskDocument(rule.doctype, rule.name) : deskSiteUrl(`/desk/${rule.doctype.toLowerCase().replace(/ /g, '-')}`)
}
const clearable = computed(() => sourceKey.value !== 'all' || !!applied.value)
function clear() {
  draft.value = ''
  setQuery({ src: undefined, q: undefined })
}
</script>

<template>
  <div class="rule-map">
    <UiPageHeader title="规则地图" :reading="read.initialLoading.value" />

    <UiEmpty v-if="read.error.value && !view" text="规则地图没读到，稍后再试" />
    <template v-else-if="view">
      <UiStatRow label="四类真源">
        <div v-for="source in sources" :key="source.key" class="ui-stat" :class="{ 'is-notice': source.unreadable }">
          <span>{{ source.name_zh }}</span>
          <button type="button" :aria-pressed="sourceKey === source.key" @click="setQuery({ src: sourceKey === source.key ? undefined : source.key })">
            <b v-if="source.unreadable">读不到</b>
            <b v-else>{{ source.count }}<small>{{ UNIT[source.key] }}</small></b>
          </button>
          <small v-if="extra(source)">{{ extra(source) }}</small>
        </div>
      </UiStatRow>

      <UiFilterBar label="规则筛选" :clearable="clearable" refresh :refreshing="read.refreshing.value" @clear="clear" @refresh="read.refresh()">
        <template #lead>
          <UiTabs :tabs="tabs" :model-value="sourceKey" aria-label="按真源看" @update:model-value="setQuery({ src: $event === 'all' ? undefined : $event })" />
          <BusinessSearchField v-model="draft" class="rule-map__search" placeholder="搜规矩、设置或阈值" @submit="setQuery({ q: draft.trim() || undefined })" />
        </template>
        <template #end>
          <span class="rule-map__count">{{ shownCount }} 条</span>
        </template>
      </UiFilterBar>

      <section v-for="{ source, items } in sections" :key="source.key" class="rule-map__sec" :aria-label="source.name_zh">
        <h2 v-if="sourceKey === 'all'">{{ source.name_zh }}<small>{{ items.length }}</small></h2>
        <div v-if="items.length" class="rule-map__list">
          <article v-for="rule in items" :key="rule.id" class="rule-map__item" :class="`S-${rule.source}`">
            <span class="top">
              <span class="tg">{{ rule.tag }}</span>
              <b v-if="rule.value" class="val">{{ accountRoleLabel(rule.value) }}</b>
            </span>
            <span class="t">{{ rule.title }}</span>
            <span v-if="rule.say" class="say" :title="rule.say">{{ rule.say }}</span>
            <a v-if="deskHref(rule)" class="go" :href="deskHref(rule)" target="_blank" rel="noopener">在账本里看</a>
          </article>
        </div>
        <UiEmpty v-else :text="emptyText(source)" />
      </section>
    </template>
  </div>
</template>

<style scoped>
.rule-map { display: flex; flex-direction: column; gap: var(--ds-space-3); min-width: 0; }
.rule-map :deep(.ui-stat > button[aria-pressed='true'] b) { text-decoration: underline; text-underline-offset: 4px; }
.rule-map__search { min-width: 220px; }
.rule-map__count { color: var(--ds-muted); font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }

/* 四类各用一种层色：账本自带＝自带色，事务防线＝通用规则色，技能阈值＝助手色，厂规词典＝提醒色。 */
.S-official { --c: var(--ds-layer-official); --cb: var(--ds-layer-official-bg); }
.S-guard { --c: var(--ds-layer-generic); --cb: var(--ds-layer-generic-bg); }
.S-skill { --c: var(--ds-layer-agent); --cb: var(--ds-layer-agent-bg); }
.S-enterprise { --c: var(--ds-warn); --cb: var(--ds-warn-bg); }

.rule-map__sec { display: flex; flex-direction: column; gap: var(--ds-space-2); }
.rule-map__sec h2 { display: flex; align-items: baseline; gap: 8px; margin: var(--ds-space-2) 0 0; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-strong); }
.rule-map__sec h2 small { color: var(--ds-muted); font-size: var(--ds-fs-tag); font-weight: var(--ds-weight-regular); font-variant-numeric: tabular-nums; }

.rule-map__list { display: grid; grid-template-columns: repeat(auto-fill, minmax(280px, 1fr)); gap: 8px; }
.rule-map__item { display: flex; flex-direction: column; gap: 6px; min-width: 0; padding: 10px 12px; border: 1px solid var(--ds-line); border-left: 3px solid var(--c); border-radius: var(--ds-radius); background: var(--ds-card); }
.rule-map__item .top { display: flex; align-items: center; gap: 6px; min-width: 0; }
.rule-map__item .tg { padding: 0 6px; border-radius: var(--ds-radius-tag); background: var(--cb); color: var(--c); font-size: var(--ds-fs-tag); line-height: 18px; white-space: nowrap; }
.rule-map__item .val { margin-left: auto; overflow: hidden; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-strong); font-variant-numeric: tabular-nums; text-overflow: ellipsis; white-space: nowrap; }
.rule-map__item .t { font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); line-height: 1.45; overflow-wrap: anywhere; }
.rule-map__item .say { display: -webkit-box; overflow: hidden; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.5; -webkit-box-orient: vertical; -webkit-line-clamp: 3; }
.rule-map__item .go { align-self: flex-start; color: var(--ds-secondary); font-size: var(--ds-fs-tag); text-decoration: none; }
.rule-map__item .go:hover { color: var(--ds-text); text-decoration: underline; text-underline-offset: 3px; }

@media (max-width: 767px) {
  .rule-map__search { min-width: 0; flex: 1 1 100%; }
  .rule-map__list { grid-template-columns: 1fr; }
}
</style>
