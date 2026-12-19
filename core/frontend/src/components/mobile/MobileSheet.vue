<script setup lang="ts">
// 手机上的弹层：看东西、办事都从底下升起，一次一层；往下拖或点外面关掉（官方零件 BottomSheet）。
// 电脑上的右侧抽屉到手机上就是它。上面标签和标题，中间内容，最下面钉住办事按钮。
import { mobileLayerKey } from '@bizhub-shared/components/EvidenceViewer.vue'
import { X } from '@lucide/vue'
import { inject, ref, watch } from 'vue'

const props = defineProps<{ open: boolean; title?: string; subtitle?: string; depth?: number; locked?: boolean }>()
const emit = defineEmits<{ (event: 'update:open', value: boolean): void }>()

// 单据在同一张底部卡里前进、返回。子单据异步读回时，等内容长到原位置再结束恢复。
const dismiss = () => { if (!props.locked) emit('update:open', false) }
const layer = inject(mobileLayerKey)!(() => props.open, dismiss, () => Boolean(props.locked))!
const body = ref<HTMLElement>()
const positions: number[] = []
watch(() => props.open ? props.depth : undefined, (depth, from, onCleanup) => {
  if (depth == null) { positions.length = 0; return }
  const content = body.value
  const scroller = layer.target.value?.parentElement
  if (!content || !scroller || from == null) return
  if (depth > from) positions[from] = scroller.scrollTop
  const target = depth < from ? positions[depth] || 0 : 0
  positions.length = depth
  scroller.scrollTop = 0
  if (!target) return
  const observer = new ResizeObserver(() => {
    scroller.scrollTop = target
    if (scroller.scrollTop >= target - 1) stop()
  })
  function stop() {
    observer.disconnect()
    content?.removeEventListener('pointerdown', stop)
    content?.removeEventListener('wheel', stop)
  }
  content.addEventListener('pointerdown', stop)
  content.addEventListener('wheel', stop)
  observer.observe(content)
  onCleanup(stop)
})
</script>

<template>
  <Teleport v-if="open && layer.target.value" :to="layer.target.value">
    <section v-show="layer.visible.value" :aria-label="title || '详情'" class="m-sheet">
    <div ref="body" class="m-sheet__body">
      <header class="m-sheet__head">
        <button type="button" class="m-sheet__close" aria-label="关闭" :disabled="locked" @click="dismiss"><X :size="20" /></button>
        <div v-if="$slots.tag" class="m-sheet__tag"><slot name="tag" /></div>
        <h3 v-if="title">{{ title }}</h3>
        <p v-if="subtitle">{{ subtitle }}</p>
      </header>
      <slot />
    </div>
    <footer v-if="$slots.footer" class="m-sheet__foot"><slot name="footer" /></footer>
    </section>
  </Teleport>
</template>

<style scoped>
.m-sheet__body { display: flex; flex-direction: column; gap: var(--ds-space-4); padding: 0 var(--ds-space-4) var(--ds-space-4); color: var(--ds-text); font-size: var(--ds-fs-body); }
.m-sheet__close { position: absolute; right: 0; top: 0; display: grid; place-items: center; width: 44px; height: 44px; border-radius: 50%; background: var(--ds-card-soft); color: var(--ds-text); }
.m-sheet__head { position: relative; padding-right: 50px; min-height: 44px; justify-content: center; display: flex; flex-direction: column; gap: 6px; }
.m-sheet__tag { display: flex; flex-wrap: wrap; align-items: center; gap: 6px; }
.m-sheet__head h3 { margin: 0; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); line-height: 1.25; letter-spacing: 0; text-wrap: balance; }
.m-sheet__head p { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-sheet__foot { position: sticky; bottom: 0; display: flex; flex-direction: column; gap: var(--ds-space-1); padding: var(--ds-space-3) var(--ds-space-4) var(--m-clear); border-top: 1px solid var(--ds-line); background: var(--ds-card); }
</style>
