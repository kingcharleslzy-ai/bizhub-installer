<script setup lang="ts">
import { computed } from 'vue'
import { tagCategoryKey, type TagMeaning } from './tagMeaning'

// 小标签：颜色只按含义取（见 tagMeaning.ts）；给了品类（如产品类别）且企业登记过专色就用专色。
const props = withDefaults(defineProps<{
  meaning?: TagMeaning
  category?: string | null
  // quiet：只上字的颜色、不铺底（表格里的进度用它；要一眼看到的状态用实底）
  quiet?: boolean
}>(), { meaning: 'info', category: undefined, quiet: false })

const categoryKey = computed(() => (props.category === undefined ? '' : tagCategoryKey(props.category)))
const tone = computed(() => (props.category !== undefined ? (categoryKey.value ? 'category' : 'info') : props.meaning))
const categoryStyle = computed(() => (categoryKey.value
  ? { color: `var(--ds-${categoryKey.value})`, background: `var(--ds-${categoryKey.value}-bg)` }
  : undefined))
</script>

<template>
  <span class="ui-tag" :class="[`ui-tag--${tone}`, { 'ui-tag--quiet': quiet && tone !== 'category' }]" :style="categoryStyle"><slot /></span>
</template>

<style scoped>
/* 小标签：6 圆角、12 字、中等字重。颜色只表达六种含义；品类前面带菱形标记，和状态一眼分开。 */
.ui-tag {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 100%;
  min-height: 22px;
  padding: 3px 8px;
  border-radius: var(--ds-radius-tag);
  background: var(--ds-neutral-bg);
  color: var(--ds-neutral);
  font-size: var(--ds-fs-tag);
  font-weight: var(--ds-weight-medium);
  line-height: 1;
  white-space: nowrap;
  transition: background var(--ds-motion-slide) var(--ds-ease-out), color var(--ds-motion-slide) var(--ds-ease-out);
}

.ui-tag--plan { background: var(--ds-plan-bg); color: var(--ds-plan); }
.ui-tag--done { background: var(--ds-success-bg); color: var(--ds-success); }
.ui-tag--notice { background: var(--ds-warn-bg); color: var(--ds-warn); }
.ui-tag--error { background: var(--ds-danger-bg); color: var(--ds-danger); }
.ui-tag--watch { background: var(--ds-watch-bg); color: var(--ds-watch); }

.ui-tag--quiet { height: auto; padding: 0; background: none; }

.ui-tag--category { padding-left: 7px; }
.ui-tag--category::before {
  width: 6px;
  height: 6px;
  border-radius: 1px;
  background: currentColor;
  transform: rotate(45deg);
  content: '';
}
</style>
