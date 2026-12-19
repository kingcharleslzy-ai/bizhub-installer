<script setup lang="ts">
// 总监主动发的微信（原“运行预警 · 微信推送”页）：一件事一行（主、备微信合并，同一天同类确认合并），按天折叠，
// 可按类型看；点一行就地展开发到哪、几点发的，微信原文和发送出错记录收在“更多依据”。
import UiButton from '../ui/UiButton.vue'
import UiTabs from '../ui/UiTabs.vue'
import UiTag from '../ui/UiTag.vue'
import type { OpsBoard } from './opsBoard'

const props = defineProps<{ board: OpsBoard }>()
const emit = defineEmits<{ (event: 'type', key: string): void }>()

function toggle(key: string) {
  props.board.selectedKey.value = props.board.selectedKey.value === key ? '' : key
}
</script>

<template>
  <div class="push">
    <div class="push__bar">
      <UiTabs :tabs="board.TYPE_TABS" :model-value="board.typeFilter.value" aria-label="推送类型" @update:model-value="(key: string) => emit('type', key)" />
      <UiButton variant="link" @click="board.reloadPush">刷新</UiButton>
    </div>
    <p v-if="board.wechatRecords.value?.error" class="push__muted">推送记录读取失败，稍后再试。</p>
    <p v-if="board.pushLoading.value" class="push__muted">正在读取</p>
    <p v-else-if="!board.pushDays.value.length" class="push__muted">{{ board.typeFilter.value === 'all' ? '最近没有推送' : '最近没有这类推送' }}</p>
    <section v-for="entry in board.pushDays.value" :key="entry.day" class="push__day">
      <button type="button" class="push__head" :aria-expanded="board.dayOpen(entry)" @click="board.toggleDay(entry)">
        <strong>{{ board.dayTitle(entry.day) }}</strong>
        <span class="push__summary">· {{ entry.summary }}<template v-if="entry.day === board.todayKey && board.eveningDue.value"> · {{ board.eveningDue.value }}</template></span>
        <span v-if="entry.failed" class="push__hint">{{ entry.failed }} 条没发出去</span>
        <span aria-hidden="true">{{ board.dayOpen(entry) ? '▾' : '▸' }}</span>
      </button>
      <template v-if="board.dayOpen(entry)">
        <div v-for="item in entry.items" :key="item.key" class="push__item" :class="{ 'is-open': board.selectedKey.value === item.key }">
          <button type="button" class="push__row" :aria-expanded="board.selectedKey.value === item.key" @click="toggle(item.key)">
            <span class="push__time">{{ board.hm(item.time) }}<small v-if="board.pushTimeEnd(item)">～{{ board.pushTimeEnd(item) }}</small></span>
            <UiTag :meaning="item.meaning">{{ item.tag }}</UiTag>
            <span class="push__text">
              {{ item.text }}
              <span v-if="item.muted" class="push__muted-inline">· {{ item.muted }}</span>
              <span v-if="item.hint" class="push__hint">{{ item.hint }}</span>
            </span>
          </button>
          <div v-if="board.selectedKey.value === item.key" class="push__detail">
            <p class="push__kicker">{{ board.pushSubtitle(item) }}</p>
            <p v-if="item.muted">{{ item.muted }}。</p>
            <p v-for="(line, index) in board.channelSummary(item)" :key="index">{{ line }}。</p>
            <div v-if="item.jump" class="push__jump"><UiButton :to="item.jump.to">{{ item.jump.action }}</UiButton></div>
            <details class="push__more">
              <summary>更多依据</summary>
              <p class="push__muted">微信原文</p>
              <pre v-for="(text, index) in [...new Set(item.originals)]" :key="index">{{ text }}</pre>
              <p v-for="(channel, index) in item.channels" :key="`c${index}`">{{ channel.name }}：{{ board.when(channel.time) }} · {{ board.channelStatusText(channel.status) }}</p>
              <template v-if="board.sendErrors.value?.data?.length">
                <p class="push__muted">发送出错记录：</p>
                <p v-for="row in board.sendErrors.value.data" :key="row.name">{{ row.creation.slice(5, 16) }} {{ board.plain(row.method || '') }}</p>
              </template>
            </details>
          </div>
        </div>
      </template>
    </section>
    <UiButton v-if="board.hasMorePush.value && !board.pushLoading.value" variant="secondary" :disabled="board.wechatRecords.value?.loading" @click="board.loadMore">
      {{ board.wechatRecords.value?.loading ? '正在读取' : '看更早的推送' }}
    </UiButton>
  </div>
</template>

<style scoped>
.push { display: grid; gap: var(--ds-space-2); min-width: 0; }
.push__bar { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-2); }
.push__day { display: grid; gap: 2px; min-width: 0; }
.push__head {
  display: flex; align-items: baseline; gap: var(--ds-space-2); width: 100%; padding: 6px var(--ds-space-2);
  border: 0; border-bottom: 1px solid var(--ds-line); background: transparent; color: var(--ds-text);
  font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer;
}
.push__summary { flex: 1; min-width: 0; overflow: hidden; color: var(--ds-secondary); text-overflow: ellipsis; white-space: nowrap; }
.push__item { border-radius: var(--ds-radius); }
.push__item.is-open { background: var(--ds-card-soft); }
.push__row {
  display: grid; grid-template-columns: 5.5em auto minmax(0, 1fr); align-items: center; gap: var(--ds-space-2);
  width: 100%; padding: 5px var(--ds-space-2); border: 0; border-radius: var(--ds-radius); background: transparent;
  color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); text-align: left; cursor: pointer;
}
.push__row:hover { background: var(--ds-hover); }
.push__time { color: var(--ds-muted); font-variant-numeric: tabular-nums; white-space: nowrap; }
.push__text { min-width: 0; overflow-wrap: anywhere; }
.push__muted-inline { color: var(--ds-muted); }
.push__hint { margin-left: var(--ds-space-1); color: var(--ds-warn); font-size: var(--ds-fs-tag); }
.push__detail { display: grid; gap: var(--ds-space-2); padding: 0 var(--ds-space-2) var(--ds-space-3) calc(5.5em + var(--ds-space-4)); font-size: var(--ds-fs-caption); }
.push__detail p { margin: 0; }
.push__kicker { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.push__jump { display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: var(--ds-space-2); color: var(--ds-secondary); }
.push__more summary { color: var(--ds-muted); cursor: pointer; }
.push__more p { margin: var(--ds-space-1) 0 0; color: var(--ds-secondary); }
.push__more pre { max-height: 240px; margin: var(--ds-space-1) 0 0; overflow: auto; font-size: var(--ds-fs-tag); white-space: pre-wrap; }
.push__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
</style>
