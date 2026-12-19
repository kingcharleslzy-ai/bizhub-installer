<script setup lang="ts">
// 只有图标的按钮：全站统一用这一个。鼠标移上去用 frappe-ui 自带的 Tooltip 显示文字说明（所有者 11-29：
// “这个适用于所有只有图标的位置”），同一句话也给读屏用（aria-label），不再各处自己写 title。
// 给了 to 就是去别的页（RouterLink），否则是本页动作（button）。
import { Tooltip } from 'frappe-ui'
import type { RouteLocationRaw } from 'vue-router'

withDefaults(defineProps<{
  /** 文字说明：鼠标移上去显示，也是读屏读的那句 */
  label: string
  /** 提示出在哪一边，默认下方 */
  side?: 'top' | 'right' | 'bottom' | 'left'
  to?: RouteLocationRaw
  disabled?: boolean
  pressed?: boolean
}>(), { side: 'bottom', to: undefined, disabled: false, pressed: undefined })
// 外面给的 class 落到按钮本身（Tooltip 不收外来属性）。
defineOptions({ inheritAttrs: false })
const emit = defineEmits<{ click: [event: MouseEvent] }>()
</script>

<template>
  <Tooltip :text="label" :side="side" :hover-delay="300">
    <RouterLink v-if="to && !disabled" v-bind="$attrs" :to="to" class="ui-icon-button" :aria-label="label">
      <slot />
    </RouterLink>
    <button
      v-else
      v-bind="$attrs"
      type="button"
      class="ui-icon-button"
      :aria-label="label"
      :aria-pressed="pressed"
      :disabled="disabled"
      @click="emit('click', $event)"
    >
      <slot />
    </button>
  </Tooltip>
</template>

<style scoped>
.ui-icon-button {
  display: inline-grid;
  flex: none;
  place-items: center;
  width: 28px;
  height: 28px;
  padding: 0;
  border: 0;
  border-radius: var(--ds-radius);
  background: transparent;
  color: var(--ds-muted);
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), color var(--ds-motion-fast) var(--ds-ease-out);
  -webkit-app-region: no-drag;
}

.ui-icon-button:hover { background: var(--ds-hover); color: var(--ds-text); }
.ui-icon-button:disabled { opacity: 0.4; cursor: default; }
.ui-icon-button[aria-pressed='true'] { color: var(--ds-text); }
</style>
