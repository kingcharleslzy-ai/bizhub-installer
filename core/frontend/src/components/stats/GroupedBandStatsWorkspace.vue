<script setup lang="ts">
// 分组区间统计形态（通用骨架）：报表一行是“某组 × 某区间”的统计（样本数、平均、每百单位、最小–最大、置信度），
// 页面按组标题分段，每段一张紧凑表；点样本数在行下展开样本明细（企业用 #row-detail 插槽给明细的样子）。
// 数据直读 ERPNext 报表（企业用 use* 组合函数给进来），挑样本、分段、置信度都在报表里，页面只摆；总监筛选（?t=）照旧。
// 行字段沿用报表列名：分组、区间、样本编号三个字段名由企业给；统计列固定为
//   sample_count / avg_quantity / avg_pieces_per_100g / min_quantity / max_quantity / confidence（high、medium、low、其他）。
import { computed, onMounted, ref, type Ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { RefreshCw } from '@lucide/vue'
import DataView from '@/components/DataView.vue'
import UiIconButton from '@/components/ui/UiIconButton.vue'
import UiPageHeader from '@/components/ui/UiPageHeader.vue'
import UiTag from '@/components/ui/UiTag.vue'
import { type TagMeaning } from '@/components/ui/tagMeaning'
import ReadBlock from '@/erpnext/ReadBlock.vue'
import { ensureErpnextSession } from '@/erpnext/session'
import { siteToday } from '@/erpnext/documents'
import type { DrilldownRead } from './monthlyStats'

const props = defineProps<{
  title: string
  readLabel: string
  emptyTitle: string
  refreshLabel: string
  datasetId: string
  groupField: string
  bandField: string
  sampleIdsField: string
  ungroupedLabel: string
  formatGroupTitle: (value: unknown) => string
  bandUnit: string
  sampleUnit: string
  pieceUnit: string
  useStats: (year: Ref<number>) => DrilldownRead & { loading?: boolean }
  // 总监筛选（?t=）由页面从地址栏读进来传；清掉时写回地址栏。
  transform?: string
}>()

const route = useRoute()
const router = useRouter()

const year = ref(Number(siteToday().slice(0, 4)))
const statsResource = props.useStats(year)
function refresh() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    year.value = Number(siteToday().slice(0, 4))
    void statsResource.reload()
  })
}
onMounted(refresh)
const rows = computed(() => (statsResource.data?.result || []) as any[])
const loading = computed(() => statsResource.loading)
// “样本”悬停/展开查看：展开中的区间。
const expandedBuckets = ref(new Set<string>())

function fmtNumber(value: unknown, digits = 0) {
  if (value == null || value === '') return '-'
  return Number(value).toLocaleString('zh-CN', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })
}

function confidenceText(value?: string | null) {
  if (value === 'high') return '高'
  if (value === 'medium') return '中'
  if (value === 'low') return '低'
  return '不足'
}

// 置信度小标签：高用绿、中用灰、低和不足要留意用橙；表格里只上字色。
function confidenceMeaning(value?: string | null): TagMeaning {
  return value === 'high' ? 'done' : value === 'medium' ? 'info' : 'notice'
}

// 按组分段：组名作小标题，区间一行一条。
const groups = computed(() => {
  const map = new Map<string, any[]>()
  for (const row of rows.value) {
    const key = String(row[props.groupField] || props.ungroupedLabel)
    if (!map.has(key)) map.set(key, [])
    map.get(key)!.push(row)
  }
  return [...map.entries()].map(([key, rows]) => ({ key, rows }))
})

const statKey = (row: any) => `${row[props.groupField]}-${row[props.bandField]}`

function toggleBucket(row: any) {
  const key = statKey(row)
  const next = new Set(expandedBuckets.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  expandedBuckets.value = next
}

const isBucketExpanded = (row: any) => expandedBuckets.value.has(statKey(row))

function bucketHoverTitle(row: any) {
  return (row[props.sampleIdsField] || []).join('、')
}

function clearTableTransform() {
  if (props.transform === undefined) return
  const query = { ...route.query }
  delete query.t
  void router.replace({ query })
}

</script>

<template>
  <div class="band-stats-page">
    <UiPageHeader :title="title">
      <template #actions>
        <UiIconButton :label="refreshLabel" :disabled="loading" @click="refresh"><RefreshCw :size="16" aria-hidden="true" /></UiIconButton>
      </template>
    </UiPageHeader>

    <ReadBlock :reads="statsResource" :label="readLabel">
    <p v-if="statsResource.data?.message" class="band-stats-alert">{{ statsResource.data.message }}</p>
    <div v-if="!groups.length" class="band-stats-empty">
      <EmptyState icon="box" :title="emptyTitle" />
    </div>
    <section v-else class="band-stats-groups">
      <article v-for="group in groups" :key="group.key" class="band-stats-group">
        <h2 class="band-stats-group__title">{{ props.formatGroupTitle(group.key) }}<small>{{ group.rows.length }} {{ bandUnit }}</small></h2>
        <DataView
          :dataset-id="datasetId"
          :rows="group.rows"
          :transform="transform"
          :row-key="statKey"
          :row-expanded="isBucketExpanded"
          fixed-columns
          compact
          @clear-transform="clearTableTransform"
        >
          <template #cell-sample_count="{ row }">
            <button
              type="button"
              class="band-stats-samples"
              :title="bucketHoverTitle(row)"
              :aria-expanded="isBucketExpanded(row)"
              @click.stop="toggleBucket(row)"
            >
              {{ fmtNumber(row.sample_count) }} {{ sampleUnit }}
            </button>
          </template>
          <template #cell-avg_quantity="{ row }">{{ fmtNumber(row.avg_quantity, 1) }} {{ pieceUnit }}</template>
          <template #cell-avg_pieces_per_100g="{ row }">{{ fmtNumber(row.avg_pieces_per_100g, 1) }}</template>
          <template #cell-min_quantity="{ row }">{{ fmtNumber(row.min_quantity) }}–{{ fmtNumber(row.max_quantity) }} {{ pieceUnit }}</template>
          <template #cell-confidence="{ row }">
            <UiTag :meaning="confidenceMeaning(row.confidence)" quiet>{{ confidenceText(row.confidence) }}</UiTag>
          </template>
          <template #row-detail="{ row }">
            <div class="band-stats-samples-detail">
              <slot name="row-detail" :row="row" :sample-ids="row[props.sampleIdsField] || []" />
            </div>
          </template>
        </DataView>
      </article>
    </section>
    </ReadBlock>
  </div>
</template>

<style scoped>
.band-stats-page { display: flex; min-width: 0; flex-direction: column; gap: 22px; }
.band-stats-alert { margin: 0; color: var(--ds-warn); font-size: var(--ds-fs-caption); }
.band-stats-empty { padding: var(--ds-space-8) var(--ds-space-4); color: var(--ds-muted); text-align: center; }
/* 按组分段：组名一行标题、下面一段一行；不套框，靠细线分开 */
.band-stats-groups { display: grid; gap: 18px; }
.band-stats-group { min-width: 0; border-top: 1px solid var(--ds-line); }
.band-stats-group__title { display: flex; align-items: baseline; gap: 10px; margin: 0; padding: 12px 4px 6px; color: var(--ds-text); font-size: var(--ds-fs-body); font-weight: var(--ds-weight-medium); }
.band-stats-group__title small { color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-regular); }
.band-stats-group :deep(.data-view--page) { margin: 0; }
/* “样本”既是数字又是展开开关：悬停提示样本，点开在行下展开明细。 */
.band-stats-samples { padding: 0; border: 0; background: transparent; color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; text-decoration: underline; text-decoration-color: var(--ds-line-strong); text-underline-offset: 3px; cursor: pointer; }
.band-stats-samples-detail { padding: 6px 16px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
</style>
