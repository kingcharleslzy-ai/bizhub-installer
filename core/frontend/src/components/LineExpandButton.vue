<script setup lang="ts">
// 多行单子的“›”：点开在这一行下面逐块列（配 DataView 的 row-expanded 和 LineDetailTable）。
// trailing：放在货品数量文字后面（销售流水、客户主页），让日期列顶格对齐。
// 各台账共用这一个，不再各写“逐规格”按钮（所有者 11-30 批的台账改版）。
import UiIconButton from './ui/UiIconButton.vue'

defineProps<{ open: boolean; trailing?: boolean }>()
const emit = defineEmits<{ toggle: [] }>()
</script>

<template>
  <UiIconButton class="line-expand" :class="{ 'is-open': open, 'line-expand--trailing': trailing }" :label="open ? '收起' : '展开逐块'" :pressed="open"
    @click.stop="emit('toggle')" @keydown.stop>›</UiIconButton>
</template>

<style>
.line-expand { margin-right: 2px; transition: transform var(--ds-motion-mid) var(--ds-ease-out); }
.line-expand.is-open { transform: rotate(90deg); }
/* 跟在文字后面的箭头靠格子右边，各行箭头上下对齐（12-14 实拍：跟着文字长短左右飘）。浮动要排在文字前面，才和第一行字同一行。 */
.line-expand--trailing { float: right; margin-right: 0; margin-left: var(--ds-space-1); vertical-align: middle; }
</style>
