<script setup lang="ts">
import { ArrowRight } from '@lucide/vue'
import type { RouteLocationRaw } from 'vue-router'

// 按钮三种：实心主按钮（每页最多一个）、细线白底次按钮、文字链接。
// 给了 to 或 href 就是“去别的页”：画成链接、默认文字链接样子，后面固定带一个右箭头；页面里不再自己写“→”。
// 没给 to 的文字链接是本页里的动作（清除搜索、返回上一张），不带箭头。
const props = withDefaults(defineProps<{
  variant?: 'primary' | 'secondary' | 'link'
  type?: 'button' | 'submit'
  disabled?: boolean
  href?: string
  to?: RouteLocationRaw
}>(), { variant: undefined, type: 'button', disabled: false, to: undefined })
const look = () => props.variant || (props.to || props.href ? 'link' : 'secondary')
</script>

<template>
  <a v-if="href && !disabled" :href="href" class="ui-button" :class="`ui-button--${look()}`">
    <slot />
    <ArrowRight :size="14" aria-hidden="true" />
  </a>
  <RouterLink v-else-if="to && !disabled" :to="to" class="ui-button" :class="`ui-button--${look()}`">
    <slot />
    <ArrowRight :size="14" aria-hidden="true" />
  </RouterLink>
  <button
    v-else
    :type="type"
    class="ui-button"
    :class="`ui-button--${look()}`"
    :disabled="disabled"
  >
    <slot />
    <ArrowRight v-if="to || href" :size="14" aria-hidden="true" />
  </button>
</template>

<style scoped>
.ui-button {
  box-sizing: border-box;
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 5px;
  min-height: 32px;
  padding: 0 14px;
  border-radius: var(--ds-radius);
  font: inherit;
  font-size: var(--ds-fs-caption);
  font-weight: var(--ds-weight-medium);
  white-space: nowrap;
  text-decoration: none;
  cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), opacity var(--ds-motion-fast) var(--ds-ease-out), transform var(--ds-motion-fast) var(--ds-ease-out);
}

.ui-button:not(:disabled):active { transform: scale(0.97); }

.ui-button:disabled {
  cursor: not-allowed;
  opacity: 0.55;
}

.ui-button--primary {
  border: 1px solid var(--ds-accent);
  background: var(--ds-accent);
  color: var(--ds-accent-contrast);
}

.ui-button--primary:not(:disabled):hover { opacity: 0.88; }

.ui-button--secondary {
  border: 1px solid var(--ds-line-strong);
  background: var(--ds-card);
  color: var(--ds-text);
}

.ui-button--secondary:not(:disabled):hover { background: var(--ds-card-soft); }

.ui-button--link {
  min-height: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--ds-link);
}

.ui-button--link {
  font-weight: var(--ds-weight-regular);
  text-decoration: underline;
  text-decoration-color: var(--ds-line-strong);
  text-underline-offset: 3px;
}

.ui-button--link:not(:disabled):hover { color: var(--ds-text); text-decoration-color: var(--ds-muted); }
.ui-button--link:not(:disabled):active { transform: none; }
</style>
