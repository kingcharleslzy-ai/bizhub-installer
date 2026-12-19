<script setup lang="ts">
// 事件卡：全站一件事只有这一张卡（设计规矩“事件卡”，所有者 2026-11-30 批）。工作台的待审、关注、异常，公司动态，
// 消息变成的事都用它。固定顺序：标题／涉及／为什么要你看／系统的判断／你能怎么办／来源；缺哪行不显示那行。
// 内容由页面按 erpnext/eventCard.ts 摆好交进来；挂的单据、实物链接、原图、动作按钮从插槽放。
import { computed, useSlots } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import type { EventCardModel } from '@/erpnext/eventCard'
import type { SourceOrigin } from '@/erpnext/sourceOrigin'

const props = withDefaults(defineProps<{
  model: EventCardModel
  /** 标题上面一小行（模块名、往来方） */
  kicker?: string
  /** 是不是有“为什么要你看”“你能怎么办”两行（公司动态里没有） */
  asking?: boolean
  /** 统一数据来源标签 */
  sourceTag?: SourceOrigin | null
  sourceLinkable?: boolean
}>(), { kicker: '', asking: true, sourceTag: null, sourceLinkable: true })

const slots = useSlots()
const hasInvolves = computed(() => props.model.involves.length > 0 || Boolean(slots.involves))
const hasSource = computed(() => Boolean(props.model.source) || Boolean(slots.source))
</script>

<template>
  <article class="event-card">
    <header class="event-card__head">
      <p v-if="kicker" class="event-card__kicker">{{ kicker }}</p>
      <h2>{{ model.title }}</h2>
      <p v-if="$slots.tags || sourceTag" class="event-card__tags">
        <slot name="tags" />
        <UiSourceTag v-if="sourceTag" :origin="sourceTag" :linkable="sourceLinkable" />
      </p>
    </header>

    <slot name="lead" />

    <dl class="event-card__rows">
      <template v-if="hasInvolves">
        <dt>涉及</dt>
        <dd>
          <dl v-if="model.involves.length" class="event-card__facts">
            <template v-for="[label, value] in model.involves" :key="label">
              <dt>{{ label }}</dt>
              <dd><slot name="fact" :label="label" :value="value">{{ value }}</slot></dd>
            </template>
          </dl>
          <slot name="involves" />
        </dd>
      </template>
      <template v-if="asking && model.why">
        <dt>为什么要你看</dt>
        <dd class="event-card__text">{{ model.why }}</dd>
      </template>
      <template v-if="model.judgment">
        <dt>系统的判断</dt>
        <dd class="event-card__text">{{ model.judgment }}</dd>
      </template>
      <template v-if="hasSource">
        <dt>来源</dt>
        <dd>
          <p v-if="model.source" class="event-card__text">
            {{ model.source.text }}
            <UiButton v-if="model.source.link" variant="link" :to="model.source.link">看原消息</UiButton>
          </p>
          <slot name="source" />
        </dd>
      </template>
    </dl>

    <section v-if="asking && $slots.actions" class="event-card__actions" aria-label="你能怎么办">
      <h3>你能怎么办</h3>
      <slot name="actions" />
    </section>

    <!-- 卡下面这件事自己的补充段（货品、修改记录……）。 -->
    <slot />

    <footer v-if="$slots.footer" class="event-card__foot"><slot name="footer" /></footer>
  </article>
</template>

<style scoped>
.event-card { display: grid; gap: var(--ds-space-4); width: 100%; max-width: 880px; }
.event-card__head { display: grid; gap: 2px; }
.event-card__kicker { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.event-card h2 { margin: 0; font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); overflow-wrap: anywhere; }
.event-card__tags { display: flex; flex-wrap: wrap; gap: var(--ds-space-1); margin: var(--ds-space-1) 0 0; }
.event-card__rows { display: grid; grid-template-columns: 6.5rem minmax(0, 1fr); gap: var(--ds-space-3) var(--ds-space-4); margin: 0; font-size: var(--ds-fs-body); }
.event-card__rows > dt { color: var(--ds-muted); font-size: var(--ds-fs-caption); padding-top: 2px; }
.event-card__rows > dd { display: grid; gap: var(--ds-space-3); margin: 0; min-width: 0; }
.event-card__facts { display: grid; grid-template-columns: max-content minmax(0, 1fr); gap: var(--ds-space-1) var(--ds-space-3); margin: 0; }
.event-card__facts dt { color: var(--ds-secondary); }
.event-card__facts dd { margin: 0; overflow-wrap: anywhere; }
.event-card__text { margin: 0; white-space: pre-line; overflow-wrap: anywhere; }
.event-card__actions { display: grid; gap: var(--ds-space-2); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.event-card__actions h3 { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.event-card__foot { color: var(--ds-muted); font-size: var(--ds-fs-tag); }

@media (max-width: 640px) {
  .event-card__rows { grid-template-columns: minmax(0, 1fr); gap: var(--ds-space-1); }
  .event-card__rows > dd { margin-bottom: var(--ds-space-2); }
}
</style>
