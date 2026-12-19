<script setup lang="ts">
// 全站的日期框（事项 #238 录入页先做，12-14 挪成共用零件）：浏览器自带的日期框跟着系统语言走，
// 英文系统下露出“mm/dd/yyyy”，所有者 12-13 嫌看不懂。框上固定显示“2026-12-14 周一”，
// 点框弹浏览器自带的日历（showPicker），不另引日期库（frappe-ui 的 DatePicker 月份、星期写死英文，不合用）。
// 值仍是 YYYY-MM-DD；min、max、disabled、required 这些照样透传给底下的自带日期框。
// size：普通页面 32 高，录入页 36 高。compact：筛选栏里只写“月-日”，不是今年的才带年份。
import { computed, ref } from 'vue'
import { CalendarDays } from '@lucide/vue'
import { siteToday } from '@/erpnext/documents'

defineOptions({ inheritAttrs: false })
const value = defineModel<string>({ default: '' })
const props = withDefaults(defineProps<{ ariaLabel?: string; placeholder?: string; size?: 32 | 36; compact?: boolean }>(), { size: 32 })

const input = ref<HTMLInputElement | null>(null)
const WEEK = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']
const valid = computed(() => /^\d{4}-\d{2}-\d{2}$/.test(value.value))
const weekday = computed(() => valid.value ? WEEK[new Date(`${value.value}T00:00:00Z`).getUTCDay()] || '' : '')
const today = computed(() => value.value === siteToday())
const text = computed(() => props.compact && value.value.startsWith(`${siteToday().slice(0, 4)}-`) ? value.value.slice(5) : value.value)
function open() {
  const el = input.value
  if (!el || el.disabled) return
  el.focus()
  try { el.showPicker?.() } catch { /* 不支持就靠键盘输入 */ }
}
</script>

<template>
  <div class="ui-date" :class="{ 'ui-date--tall': props.size === 36 }" @click="open">
    <CalendarDays :size="15" aria-hidden="true" class="ui-date__icon" />
    <span v-if="value" class="ui-date__text">{{ text }}<template v-if="!compact"><span class="ui-date__week">{{ weekday }}</span><span v-if="today" class="ui-date__today">今天</span></template></span>
    <span v-else class="ui-date__text ui-date__text--empty">{{ placeholder || (compact ? '某天' : '选日期') }}</span>
    <input ref="input" v-model="value" v-bind="$attrs" class="ui-date__native" type="date" :aria-label="ariaLabel" />
  </div>
</template>

<style scoped>
.ui-date {
  position: relative;
  display: inline-flex;
  align-items: center;
  gap: 8px;
  box-sizing: border-box;
  height: 32px;
  padding: 0 10px;
  border: 1px solid var(--ds-line-strong);
  border-radius: var(--ds-radius);
  background: var(--ds-card);
  color: var(--ds-text);
  font-size: var(--ds-fs-caption);
  font-variant-numeric: tabular-nums;
  white-space: nowrap;
  cursor: pointer;
  transition: border-color var(--ds-motion-fast) var(--ds-ease-out), box-shadow var(--ds-motion-fast) var(--ds-ease-out);
}
.ui-date--tall { height: 36px; }
.ui-date:hover { border-color: color-mix(in oklch, var(--ds-line-strong) 60%, var(--ds-text)); }
.ui-date:focus-within { border-color: var(--ds-accent); box-shadow: 0 0 0 3px var(--ds-selected); }
.ui-date:has(.ui-date__native:disabled) { opacity: .55; cursor: default; }
.ui-date__icon { flex: none; color: var(--ds-muted); }
.ui-date__text { display: inline-flex; align-items: baseline; gap: 8px; min-width: 0; }
.ui-date__text--empty { color: var(--ds-muted); }
.ui-date__week { color: var(--ds-secondary); }
.ui-date__today { padding: 1px 6px; border-radius: var(--ds-radius-tag); background: var(--ds-card-soft); color: var(--ds-secondary); font-size: var(--ds-fs-tag); }
/* 自带日期框铺在下面接键盘和日历，看不见；写两层类名，压过 shell.css 给页面里日期框的统一样子。 */
.ui-date .ui-date__native { position: absolute; inset: 0; width: 100%; height: 100%; margin: 0; padding: 0; border: 0; opacity: 0; pointer-events: none; }
</style>
