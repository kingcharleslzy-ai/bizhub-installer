<script setup lang="ts">
export type TouchHealthItem = {
  key: string
  title: string
  category: string
  value: string
  detail: string
  status: string
  route: string
  // 最近一次采到数据的时间（短文本）
  collectedAt?: string
}

defineProps<{
  items: TouchHealthItem[]
  // 每次控制室接口返回新数据加一，六个点依次向外扩一圈
  pulse?: number
}>()

const emit = defineEmits<{
  open: [item: TouchHealthItem]
}>()
</script>

<template>
  <div class="touch-sentinels" aria-label="联通哨兵">
    <button
      v-for="(item, index) in items"
      :key="item.key"
      type="button"
      class="touch-health-item"
      :class="[`status-${item.status}`, { 'is-long': item.value.length > 8 }]"
      :title="`${item.category} · ${item.detail}`"
      :aria-label="`${item.title} ${item.value}`"
      @click="emit('open', item)"
    >
      <span class="touch-health-item__name"><i :key="pulse || 0" :class="{ 'is-got': pulse }" :style="{ '--got-delay': `${index * 90}ms` }" aria-hidden="true"></i>{{ item.title }}</span>
      <strong class="touch-health-item__value">{{ item.value }}</strong>
      <small v-if="item.collectedAt" class="touch-health-item__at">采 {{ item.collectedAt }}</small>
    </button>
  </div>
</template>

<style scoped>
.touch-sentinels {
  display: grid;
  /* 一项一格：六个联通哨兵＋“今天读了几条”那一格 */
  grid-auto-flow: column;
  grid-auto-columns: 132px;
  justify-content: center;
  align-items: center;
}

.touch-health-item {
  display: grid;
  gap: 8px;
  justify-items: center;
  padding: 6px 0;
  border: 0;
  background: none;
  color: var(--tv-muted);
  font: inherit;
  font-size: 19px;
  letter-spacing: 0.12em;
  cursor: pointer;
}

.touch-health-item__name {
  display: flex;
  align-items: center;
  gap: 9px;
  white-space: nowrap;
}

.touch-health-item__name i {
  position: relative;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--tv-laser-dim);
}

/* 采到新数据：点向外扩一圈，六个点依次来 */
.touch-health-item__name i::after {
  content: '';
  position: absolute;
  inset: -1px;
  border: 1.5px solid var(--tv-laser);
  border-radius: 50%;
  opacity: 0;
}

.touch-health-item__name i.is-got::after {
  animation: touch-ring 1.1s var(--tv-ease) both;
  animation-delay: var(--got-delay, 0ms);
}

.touch-health-item__at {
  font: 500 17px/1 var(--tv-font-num);
  color: var(--tv-muted);
  letter-spacing: 0.08em;
  opacity: 0.85;
  white-space: nowrap;
}

.touch-health-item__value {
  max-width: 100%;
  font-size: 24px;
  font-weight: 500;
  color: var(--tv-ink);
  letter-spacing: 0.02em;
  line-height: 1.15;
  text-align: center;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
  font-variant-numeric: tabular-nums;
}

/* 两家余额这种长值允许折成两行，但不能撑破自己那一格 */
.touch-health-item.is-long .touch-health-item__value {
  font-size: 22px;
  white-space: normal;
  overflow-wrap: anywhere;
}

.touch-health-item.status-warning .touch-health-item__name i,
.touch-health-item.status-info .touch-health-item__name i {
  background: var(--tv-amber);
  animation: touch-ping-amber 1.8s var(--tv-ease) infinite;
}

.touch-health-item.status-warning .touch-health-item__value,
.touch-health-item.status-info .touch-health-item__value {
  color: var(--tv-amber);
}

.touch-health-item.status-critical .touch-health-item__name i {
  background: var(--tv-danger);
  animation: touch-ping-red 1.8s var(--tv-ease) infinite;
}

.touch-health-item.status-critical .touch-health-item__value {
  color: var(--tv-danger);
}

@keyframes touch-ring {
  0% { transform: scale(1); opacity: 0.9; }
  100% { transform: scale(3.2); opacity: 0; }
}

@keyframes touch-ping-amber {
  0% { box-shadow: 0 0 0 0 rgba(232, 176, 75, 0.5); }
  100% { box-shadow: 0 0 0 10px rgba(232, 176, 75, 0); }
}

@keyframes touch-ping-red {
  0% { box-shadow: 0 0 0 0 rgba(255, 92, 79, 0.5); }
  100% { box-shadow: 0 0 0 12px rgba(255, 92, 79, 0); }
}

@media (prefers-reduced-motion: reduce) {
  .touch-health-item__name i,
  .touch-health-item__name i::after { animation: none !important; }
}
</style>
