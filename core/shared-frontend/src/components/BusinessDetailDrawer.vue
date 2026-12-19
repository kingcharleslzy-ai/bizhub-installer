<script setup lang="ts">
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import { ChevronLeft, X } from '@lucide/vue'
import { useModalFocus } from '../composables/useModalFocus'
import { businessIconFor, tagCategoryKey } from '../businessIcons'

// 统一业务详情外壳（电脑端右侧白卡滑入，≤760px 底部抽屉）。颜色、字号、圆角、动效全部取
// 电脑端设计变量 --ds-*（frontend/src/styles/tokens.css）；员工端没有这套变量时用同值兜底，
// 两端同一外观。
export type DrawerTone = 'neutral' | 'success' | 'warn' | 'danger' | 'watch'

const props = withDefaults(defineProps<{
  visible: boolean
  title: string
  subtitle?: string | null
  surface?: 'desktop' | 'mobile' | 'employee'
  closeDisabled?: boolean
  backLabel?: string | null
  typeLabel?: string | null
  typeIcon?: string | null
  statusLabel?: string | null
  statusTone?: DrawerTone | null
  chipLabel?: string | null
  // 品类小标签（如产品类别）：企业登记过专色（businessIcons 的 tagCategories）就用专色，否则灰色。
  chipCategory?: string | null
  ariaLabel?: string | null
}>(), { surface: 'desktop' })
const emit = defineEmits<{ close: []; back: [] }>()
const backdrop = ref<HTMLElement | null>(null)
const closeButton = ref<HTMLButtonElement | null>(null)
const icon = computed(() => businessIconFor(props.typeIcon))
const chipKey = computed(() => tagCategoryKey(props.chipCategory))
const chipStyle = computed(() => (chipKey.value
  ? { color: `var(--ds-${chipKey.value})`, background: `var(--ds-${chipKey.value}-bg)` }
  : undefined))
let previousBodyOverflow = ''

function close() {
  if (props.closeDisabled) return
  emit('close')
}

// 焦点进出、背景 inert、Tab 循环、Escape 关闭与焦点归还统一由 useModalFocus 负责。
useModalFocus({ open: () => props.visible, container: backdrop, initialFocus: closeButton, onEscape: close })

watch(() => props.visible, (visible) => {
  if (visible) {
    previousBodyOverflow = document.body.style.overflow
    document.body.style.overflow = 'hidden'
  } else {
    document.body.style.overflow = previousBodyOverflow
  }
})

onBeforeUnmount(() => {
  document.body.style.overflow = previousBodyOverflow
})
</script>

<template>
  <Teleport to="body">
    <div v-if="visible" ref="backdrop" class="biz-detail-backdrop" :class="`biz-detail-backdrop--${surface}`" @click.self="close">
      <aside class="biz-detail-drawer" role="dialog" aria-modal="true" :aria-label="ariaLabel || title">
        <header class="biz-detail-head">
          <span class="biz-detail-grip" aria-hidden="true"></span>
          <button v-if="backLabel" type="button" class="biz-detail-back" :aria-label="`返回 ${backLabel}`" @click="emit('back')"><ChevronLeft :size="16" aria-hidden="true" /><span>{{ backLabel }}</span></button>
          <button ref="closeButton" type="button" class="biz-detail-close" aria-label="关闭" title="关闭" :disabled="closeDisabled" @click="close"><X :size="18" aria-hidden="true" /></button>
          <div class="biz-detail-heading">
            <span v-if="icon" class="biz-detail-icon" aria-hidden="true"><component :is="icon" :size="18" /></span>
            <div class="biz-detail-heading__text">
              <span v-if="typeLabel" class="biz-detail-type">{{ typeLabel }}</span>
              <h2><span>{{ title }}</span><em v-if="chipLabel" class="biz-detail-tag" :style="chipStyle">{{ chipLabel }}</em><em v-if="statusLabel" class="biz-detail-tag" :class="`biz-detail-tag--${statusTone || 'neutral'}`">{{ statusLabel }}</em></h2>
              <small v-if="subtitle">{{ subtitle }}</small>
            </div>
          </div>
        </header>
        <main class="biz-detail-body"><slot /></main>
        <footer v-if="$slots.actions" class="biz-detail-foot"><slot name="actions" /></footer>
      </aside>
    </div>
  </Teleport>
</template>

<style scoped>
.biz-detail-backdrop{
  --card-bg:var(--ds-card,#fff);--card-soft:var(--ds-card-soft,#efebe2);--card-page:var(--ds-bg,#f6f4ef);
  --card-line:var(--ds-line,#ece6d9);--card-line-strong:var(--ds-line-strong,#e2dccf);
  --card-text:var(--ds-text,#1f1b15);--card-secondary:var(--ds-secondary,#5d574b);--card-muted:var(--ds-muted,#8a8476);
  --card-link:var(--ds-link,#7d6113);--card-hover:var(--ds-hover,rgba(31,27,21,.04));--card-selected:var(--ds-selected,rgba(31,27,21,.06));
  --card-accent:var(--ds-accent,#1f1b15);--card-accent-contrast:var(--ds-accent-contrast,#f6f4ef);
  --card-success:var(--ds-success,#2f6a46);--card-success-bg:var(--ds-success-bg,#e4efe6);
  --card-warn:var(--ds-warn,#7a5410);--card-warn-bg:var(--ds-warn-bg,#f6ead0);
  --card-danger:var(--ds-danger,#9a2f22);--card-danger-bg:var(--ds-danger-bg,#f7e4e1);
  --card-watch:var(--ds-watch,#4f437f);--card-watch-bg:var(--ds-watch-bg,#ece8f6);
  --card-neutral:var(--ds-neutral,#5d574b);--card-neutral-bg:var(--ds-neutral-bg,#efebe2);
  --card-fs-title:var(--ds-fs-card,16px);--card-fs-body:var(--ds-fs-body,15px);--card-fs-caption:var(--ds-fs-caption,13px);--card-fs-tag:var(--ds-fs-tag,12px);--card-fs-stat:var(--ds-fs-stat,24px);
  --card-weight-medium:var(--ds-weight-medium,500);--card-radius:var(--ds-radius,8px);--card-radius-card:var(--ds-radius-card,12px);
  --card-motion-fast:var(--ds-motion-fast,150ms);--card-motion-slide:var(--ds-motion-slide,280ms);--card-ease:var(--ds-ease-out,cubic-bezier(.22,1,.36,1));
  /* 旧变量名：外壳内其他专用结构仍可引用 */
  --detail-panel:var(--card-bg);--detail-line:var(--card-line);--detail-line-strong:var(--card-line-strong);--detail-text:var(--card-text);--detail-muted:var(--card-muted);--detail-accent:var(--card-accent);--detail-soft:var(--card-soft);
  position:fixed;inset:0;z-index:2100;display:flex;justify-content:flex-end;background:rgba(31,30,28,.16);color:var(--card-text);font-size:var(--card-fs-body);font-weight:400;animation:biz-detail-fade var(--card-motion-fast) var(--card-ease)}
.biz-detail-drawer{display:grid;grid-template-rows:auto minmax(0,1fr) auto;width:min(600px,94vw);height:100%;overflow:hidden;border-left:1px solid var(--card-line);background:var(--card-bg);box-shadow:-8px 0 24px rgba(31,30,28,.08);animation:biz-detail-slide var(--card-motion-slide) var(--card-ease)}
.biz-detail-head{position:relative;display:grid;gap:8px;padding:16px 64px 16px 24px;border-bottom:1px solid var(--card-line);background:var(--card-bg)}
.biz-detail-grip{display:none}
.biz-detail-type{color:var(--card-muted);font-size:var(--card-fs-caption);line-height:1.4}
.biz-detail-back{display:inline-flex;align-items:center;gap:2px;justify-self:start;min-width:0;max-width:100%;min-height:28px;margin:-4px 0 0 -4px;padding:0 6px 0 0;border:0;background:transparent;color:var(--card-link);font:inherit;font-size:var(--card-fs-caption);cursor:pointer}
.biz-detail-back span{overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.biz-detail-back:hover span{text-decoration:underline;text-underline-offset:3px}
.biz-detail-close{position:absolute;top:12px;right:16px;display:inline-flex;align-items:center;justify-content:center;width:32px;height:32px;border:0;border-radius:var(--card-radius);background:transparent;color:var(--card-muted);cursor:pointer;transition:background var(--card-motion-fast) var(--card-ease),color var(--card-motion-fast) var(--card-ease)}
.biz-detail-close:focus{outline:none}.biz-detail-close:focus-visible{outline:2px solid var(--card-line-strong);outline-offset:-2px}.biz-detail-close:hover:not(:disabled){background:var(--card-hover);color:var(--card-text)}.biz-detail-close:disabled{opacity:.5;cursor:wait}
.biz-detail-heading{display:flex;align-items:flex-start;gap:12px;min-width:0}
.biz-detail-icon{display:inline-flex;flex:none;align-items:center;justify-content:center;width:36px;height:36px;border-radius:var(--card-radius);background:var(--card-soft);color:var(--card-secondary)}
.biz-detail-heading__text{display:grid;gap:2px;min-width:0}
.biz-detail-heading h2{display:flex;flex-wrap:wrap;align-items:center;gap:6px 8px;margin:0;color:var(--card-text);font-size:var(--card-fs-title);font-weight:var(--card-weight-medium);line-height:1.4}
.biz-detail-heading h2>span{overflow-wrap:anywhere}
.biz-detail-heading small{color:var(--card-muted);font-size:var(--card-fs-caption);line-height:1.5;overflow-wrap:anywhere}
.biz-detail-tag{display:inline-flex;align-items:center;padding:1px 8px;border-radius:999px;background:var(--card-neutral-bg);color:var(--card-neutral);font-size:var(--card-fs-tag);font-style:normal;font-weight:400;line-height:1.6;white-space:nowrap}
.biz-detail-tag--success{background:var(--card-success-bg);color:var(--card-success)}.biz-detail-tag--warn{background:var(--card-warn-bg);color:var(--card-warn)}.biz-detail-tag--danger{background:var(--card-danger-bg);color:var(--card-danger)}.biz-detail-tag--watch{background:var(--card-watch-bg);color:var(--card-watch)}
.biz-detail-body{min-height:0;overflow:auto;padding:16px 24px 32px;overscroll-behavior:contain}
.biz-detail-foot{display:flex;align-items:center;justify-content:flex-end;gap:12px;padding:12px 24px;border-top:1px solid var(--card-line);background:var(--card-bg)}
@keyframes biz-detail-slide{from{transform:translateX(100%)}to{transform:translateX(0)}}
@keyframes biz-detail-rise{from{transform:translateY(100%)}to{transform:translateY(0)}}
@keyframes biz-detail-fade{from{opacity:0}to{opacity:1}}
@media(max-width:760px){.biz-detail-backdrop{align-items:flex-end}.biz-detail-drawer{width:100%;height:min(92dvh,920px);border-left:0;border-top:1px solid var(--card-line);border-radius:12px 12px 0 0;box-shadow:0 -8px 24px rgba(31,30,28,.1);animation-name:biz-detail-rise}.biz-detail-backdrop--mobile .biz-detail-drawer,.biz-detail-backdrop--employee .biz-detail-drawer{height:min(94dvh,960px)}.biz-detail-head{padding:20px 56px 12px 16px}.biz-detail-close{top:14px;right:10px}.biz-detail-grip{display:block;position:absolute;top:6px;left:calc(50% - 18px);width:36px;height:4px;border-radius:2px;background:var(--card-line-strong)}.biz-detail-body{padding:12px 16px 24px}.biz-detail-foot{padding:12px 16px calc(12px + env(safe-area-inset-bottom))}.biz-detail-icon{width:32px;height:32px}}
@media(prefers-reduced-motion:reduce){.biz-detail-backdrop,.biz-detail-drawer{animation:none}}
</style>
