<script setup lang="ts">
// 筛选栏，全站列表共用这一个（所有者 2026-12-09 批）。
// 为什么：以前各页自己摆筛选，项一多就折到第二、第三行（所有者 12-08 截图：“连第三行都另起一行了，看起来好别扭”）。
// 规矩照成熟做法（Shopify IndexFilters 一行：视图页签＋搜索＋筛选按钮；Carbon 表格工具栏最多 5 个操作，多的收进菜单；
// Baymard：已选筛选要单独列出、可逐个删、带“清除全部”）：
// - 一行：左边分段切换和搜索（#lead），中间 2～4 个常用下拉（默认插槽），其余收进“筛选 (N)”弹层（#more），
//   最右边日期和刷新小图标（#end、refresh）。真放不下才整组换行（窄屏），控件不互相压住、不出现横向溢出。
//   分段切换本身就宽的页，搜索用收起来的 UiSearchToggle（放大镜，点开才是框）。
// - 一行排不下（比如 1440 宽展开总管，主区只剩约 807）：最右边那组（#end，年份、日期）收进“筛选”弹层，
//   “筛选”按钮只留图标和数字；宽回来再放回原处（12-14 实拍 6 页折成两行后加的）。用浏览器自带的 ResizeObserver 判断。
// - 收进弹层的已选筛选（applied）在下面列成可删小标签，最后一个“清除全部”。行里看得见的下拉、搜索框不重复列标签；
//   只有这些看得见的选了（clearable）时，下面只留一个“清除全部”。什么都没选就不占这一行。
// 弹层用 frappe-ui 自带 Popover（点开、点外面或 Esc 关、焦点都由它管），不自己写浮层。
import { computed, onBeforeUnmount, onMounted, ref, useSlots } from 'vue'
import { Popover } from 'frappe-ui'
import { RefreshCw, SlidersHorizontal, X } from '@lucide/vue'
import UiIconButton from './UiIconButton.vue'

export interface AppliedFilter {
  /** 删掉这一项时回传给页面的键 */
  key: string
  /** 标签上的字，写成“状态：未付”这样 */
  label: string
}

const props = withDefaults(defineProps<{
  /** 给读屏的名字，例如“采购筛选” */
  label?: string
  applied?: AppliedFilter[]
  /** 有任何筛选（含行里看得见的）在起作用：显示“清除全部” */
  clearable?: boolean
  /** “筛选 (N)”里的 N：弹层里选了几项 */
  moreCount?: number
  /** 显示刷新小图标（读数时主区顶上已有扫光，这里不另加转圈，只在读的时候按不动） */
  refresh?: boolean
  refreshing?: boolean
}>(), { label: '筛选', applied: () => [], clearable: false, moreCount: 0, refresh: false, refreshing: false })

const emit = defineEmits<{ remove: [key: string]; clear: []; refresh: [] }>()
const slots = useSlots()
const moreLabel = computed(() => props.moreCount ? `筛选 (${props.moreCount})` : '筛选')

// 收起：一行里有控件掉到下一行就收；记下排不下时的宽度，比它宽了再放回去试，免得来回跳。
const row = ref<HTMLElement | null>(null)
const folded = ref(false)
let tooNarrowAt = 0
let observer: ResizeObserver | undefined
function fit() {
  const el = row.value
  if (!el || !slots.end) return
  const width = el.clientWidth
  if (folded.value) {
    if (width > tooNarrowAt) folded.value = false
    return
  }
  const items = Array.from(el.querySelectorAll<HTMLElement>(':scope > :not(.ui-filter-bar__lead), :scope > .ui-filter-bar__lead > *'))
  const top = Math.min(...items.map((item) => item.getBoundingClientRect().top))
  if (items.some((item) => item.getBoundingClientRect().top > top + 8)) {
    tooNarrowAt = Math.max(tooNarrowAt, width)
    folded.value = true
  }
}
onMounted(() => {
  if (typeof ResizeObserver === 'undefined' || !row.value) return
  observer = new ResizeObserver(fit)
  observer.observe(row.value)
})
onBeforeUnmount(() => observer?.disconnect())
const hasMore = computed(() => Boolean(slots.more) || (folded.value && Boolean(slots.end)))
</script>

<template>
  <section class="ui-filter-bar" :aria-label="label">
    <div ref="row" class="ui-filter-bar__row">
      <div v-if="slots.lead" class="ui-filter-bar__lead" role="none"><slot name="lead" /></div>
      <div v-if="slots.default || hasMore" class="ui-filter-bar__main">
        <slot />
        <Popover v-if="hasMore" bare align="start" :offset="6">
          <template #trigger>
            <button type="button" class="ui-filter-bar__more" :class="{ 'is-active': moreCount > 0, 'is-icon': folded }" :aria-label="moreLabel">
              <SlidersHorizontal :size="14" aria-hidden="true" /><template v-if="!folded">{{ moreLabel }}</template><template v-else-if="moreCount">{{ moreCount }}</template>
            </button>
          </template>
          <div class="ui-filter-bar__panel" :aria-label="`更多${label}`" role="group"><slot name="more" /><slot v-if="folded" name="end" /></div>
        </Popover>
      </div>
      <div v-if="(slots.end && !folded) || refresh" class="ui-filter-bar__end">
        <slot v-if="!folded" name="end" />
        <UiIconButton v-if="refresh" label="再读一次" :disabled="refreshing" @click="emit('refresh')">
          <RefreshCw :size="15" aria-hidden="true" />
        </UiIconButton>
      </div>
    </div>
    <div v-if="applied.length || clearable" class="ui-filter-bar__applied" aria-label="已选的筛选">
      <span v-for="item in applied" :key="item.key" class="ui-filter-bar__chip">
        {{ item.label }}
        <button type="button" :aria-label="`去掉 ${item.label}`" @click="emit('remove', item.key)"><X :size="12" aria-hidden="true" /></button>
      </span>
      <button type="button" class="ui-filter-bar__clear" @click="emit('clear')">清除全部</button>
    </div>
  </section>
</template>

<style>
/* 不加 scoped：插槽里的下拉、搜索框、日期由页面传进来，要在这里统一收窄；弹层挂在 body 下也要认得到。 */
.ui-filter-bar { display: flex; flex-direction: column; gap: var(--ds-space-2); min-width: 0; }
/* 一行排下是要求，页面按这个挑放什么；真放不下（比如窗口很窄）整组换到下一行，不让控件互相压住。 */
.ui-filter-bar__row { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); min-width: 0; }
.ui-filter-bar__main,
.ui-filter-bar__end { display: flex; flex-wrap: nowrap; align-items: center; gap: var(--ds-space-2); min-width: 0; }
/* 从左往右挨着排，日期和刷新顶到最右。左段拆开直接排进这一行，好让搜索框吃掉多出来的地方（最宽 320）。 */
.ui-filter-bar__lead { display: contents; }
.ui-filter-bar__main,
.ui-filter-bar__end { flex: none; }
.ui-filter-bar__end { margin-left: auto; }
.ui-filter-bar__row > *,
.ui-filter-bar__lead > *,
.ui-filter-bar__main > *,
.ui-filter-bar__end > * { flex: none; }
.ui-filter-bar .business-search-field { flex: 1 1 200px; width: auto; min-width: 200px; max-width: 320px; }
.route-viewport .ui-filter-bar__main select { max-width: 10em; }
.ui-filter-bar .ui-tabs { align-self: center; }

.ui-filter-bar__more {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  height: 32px;
  padding: 0 12px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font: inherit;
  font-size: var(--ds-fs-caption);
  white-space: nowrap;
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out);
}
.ui-filter-bar__more:hover,
.ui-filter-bar__more[aria-expanded='true'] { background: var(--ds-card-soft); }
.ui-filter-bar__more.is-active { border-color: var(--ds-text); }
.ui-filter-bar__more.is-icon { gap: 4px; padding: 0 9px; }

/* 弹层：浮在上面的东西才给框和阴影（设计规矩“间距、圆角、线”）。一项一行。 */
.ui-filter-bar__panel {
  display: grid;
  gap: var(--ds-space-3);
  min-width: 240px;
  max-width: min(360px, calc(100vw - 32px));
  padding: var(--ds-space-4);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow-float);
  color: var(--ds-text);
  font-family: var(--ds-font);
  font-size: var(--ds-fs-caption);
}
.ui-filter-bar__panel label { display: grid; gap: var(--ds-space-1); color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.ui-filter-bar__panel select,
.ui-filter-bar__panel .ui-date { width: 100%; max-width: none; }

.ui-filter-bar__applied { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); min-width: 0; }
.ui-filter-bar__chip {
  display: inline-flex;
  align-items: center;
  gap: 2px;
  max-width: 100%;
  height: 24px;
  padding: 0 2px 0 8px;
  border-radius: var(--ds-radius-tag);
  background: var(--ds-card-soft);
  color: var(--ds-secondary);
  font-size: var(--ds-fs-tag);
  white-space: nowrap;
}
.ui-filter-bar__chip button {
  display: inline-grid;
  place-items: center;
  width: 20px;
  height: 20px;
  padding: 0;
  border: 0;
  border-radius: 4px;
  background: none;
  color: var(--ds-muted);
  cursor: pointer;
}
.ui-filter-bar__chip button:hover { background: var(--ds-hover); color: var(--ds-text); }
.ui-filter-bar__clear { padding: 0 4px; border: 0; background: none; color: var(--ds-link); font: inherit; font-size: var(--ds-fs-tag); cursor: pointer; }
.ui-filter-bar__clear:hover { text-decoration: underline; }

/* 窄屏：组内也可以折行，搜索框占满一行。 */
@media (max-width: 760px) {
  .ui-filter-bar__main,
  .ui-filter-bar__end { flex-wrap: wrap; }
  .ui-filter-bar__end { margin-left: 0; }
  .ui-filter-bar .business-search-field { flex-basis: 100%; max-width: none; }
}
</style>
