<script setup lang="ts">
// 页头只放三样：22px 页面标题、“算于几点几分”（computedFrom 传页面主要读数的响应）、右侧整页按钮插槽。
// 不放说明小字（所有者 11-30）。整页只有一个汇总数时，放标题下面一行（#summary，例如“结存 17 块 · 6,845.4 克”），
// 不单独起一排大数字：所有者 12-09 批，原因是毛坯页一个“结存”占一整排、右上大片空白；2～5 个要对比的数才用汇总条 UiStatRow。
// 日期、搜索、刷新不放页头，进筛选栏 UiFilterBar（日期在最右）；整页没有筛选栏时，刷新小图标（refresh）放标题行最右边，
// 和筛选栏的是同一个图标、同一句提示（所有者 12-13：全站数据页都要能原地再读一次，不整页重载）。
// 主要读数还没读到（computedFrom 里有一项还没有，或页面说 reading）时，页头这一行统一写“读取中”（和 pendingReadLabel 同一说法），
// 不让各页把“没读到”写成“金额未定”“-”“0”这类业务说法。
import { computed } from 'vue'
import { RefreshCw } from '@lucide/vue'
import { computedAtText, snapshotClock } from '@bizhub-shared/snapshotFreshness'
import UiIconButton from './UiIconButton.vue'

// 不靠响应头算时刻的页（自己读、自己记上次成功时刻）传 readAt（毫秒）；这次没读到传 readFailed：
// 绿点旁只写上次读成功的时刻，读失败照旧留着它并给“再读一次”，不把发起读取的时刻当成数据新鲜度（审计 P2-4）。
const props = defineProps<{
  title: string
  computedFrom?: unknown[]
  reading?: boolean
  readAt?: number | null
  readFailed?: boolean
  /** 标题行最右显示刷新小图标（只给没有筛选栏的页；有筛选栏的进 UiFilterBar 的 refresh）。读着的时候按不动，不连点重读 */
  refresh?: boolean
  refreshing?: boolean
}>()
const emit = defineEmits<{ retry: []; refresh: [] }>()
// 一律北京时间（全站口径，所有者 12-08）：不随看页面那台电脑的时区走。
const clock = (at: number) => snapshotClock(new Date(at))
const computedAt = computed(() => computedAtText(props.computedFrom || []) || (props.readAt ? `读于 ${clock(props.readAt)}` : ''))
const pending = computed(() => Boolean(props.reading) || (props.computedFrom || []).some((response) => response === undefined))
</script>

<template>
  <header class="ui-page-header">
    <div class="ui-page-header__main">
      <h1>{{ title }}</h1>
      <p v-if="$slots.summary" class="ui-page-header__summary"><slot name="summary" /></p>
    </div>
    <div class="ui-page-header__side">
      <button v-if="readFailed" type="button" class="ui-page-header__failed" @click="emit('retry')">
        {{ readAt ? `这次没读到（上次读到 ${clock(readAt)}）` : '这次没读到' }} · 再读一次
      </button>
      <span v-else-if="pending" class="ui-page-header__reading">读取中</span>
      <span v-else-if="computedAt" class="ui-page-header__computed-at"><i class="ui-page-header__live" aria-hidden="true"></i>{{ computedAt }}</span>
      <div class="ui-page-header__actions">
        <slot name="actions" />
        <UiIconButton v-if="refresh" label="再读一次" :disabled="refreshing || reading" @click="emit('refresh')">
          <RefreshCw :size="15" aria-hidden="true" />
        </UiIconButton>
      </div>
    </div>
  </header>
</template>

<style scoped>
.ui-page-header {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: var(--ds-space-4);
  min-width: 0;
  padding: var(--ds-space-2) 0;
}

.ui-page-header__main { display: grid; gap: 2px; min-width: 0; }

/* 标题下那一行汇总：正文字号、次要色、数字等宽；里面能点的数用 UiNumberOrigin。 */
.ui-page-header__summary {
  margin: 0;
  color: var(--ds-secondary);
  font-size: var(--ds-fs-body);
  font-variant-numeric: tabular-nums;
  line-height: 1.5;
}

.ui-page-header h1 {
  margin: 0;
  color: var(--ds-text);
  font-size: var(--ds-fs-title);
  font-weight: var(--ds-weight-strong);
  letter-spacing: -0.005em;
  line-height: 1.3;
}

.ui-page-header__reading { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.ui-page-header__failed { min-height: 28px; padding: 0 var(--ds-space-2); border: 0; border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font: inherit; font-size: var(--ds-fs-tag); cursor: pointer; }

/* 数据是最新的那个小点：532 绿 */
.ui-page-header__live {
  display: inline-block;
  width: 6px;
  height: 6px;
  margin-right: 7px;
  border-radius: 50%;
  background: var(--ds-beam);
  vertical-align: 1px;
}

.ui-page-header__side {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-3);
  min-width: 0;
}

.ui-page-header__computed-at {
  color: var(--ds-muted);
  font-size: var(--ds-fs-tag);
  white-space: nowrap;
}

.ui-page-header__actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  min-width: 0;
  gap: var(--ds-space-2);
}
</style>
