<script setup lang="ts">
// 大屏最下面一栏（所有者 2026-11-30“按草图改”，12-01 改成左右两栏）：
// 左“需要你看”：异常红、等你确认黄，最多 3 条，多了写“还有 N 件”；没有就是一张平稳卡，远看一眼安心。
// 右“今日动态”：每页 2 列 × 3 行平铺，超过一页每 7 秒翻一页（可点页码，减少动态时不自动翻）。
// 一条写事本身，点了到工作台。数据和说法都来自工作台（erpnext/bigScreenNow.ts）。
import { computed, onBeforeUnmount, ref, watch } from 'vue'
import type { NowBeltItem, NowPin } from '@/erpnext/bigScreenNow'

const props = defineProps<{
  pins: NowPin[]
  morePins: number
  pinsUnknown: boolean
  canOpen: boolean
  belt: NowBeltItem[]
  beltUnknown: boolean
}>()

const emit = defineEmits<{
  navigate: [route?: string]
}>()

const PAGE_SIZE = 6
const PAGE_MS = 7000
const reduceMotion = typeof window !== 'undefined' && window.matchMedia('(prefers-reduced-motion: reduce)').matches

const calm = computed(() => !props.pins.length && !props.pinsUnknown)
const pinTotal = computed(() => props.pins.length + props.morePins)
const pages = computed(() => {
  const out: NowBeltItem[][] = []
  for (let index = 0; index < props.belt.length; index += PAGE_SIZE) out.push(props.belt.slice(index, index + PAGE_SIZE))
  return out
})
const page = ref(0)
const pageItems = computed(() => pages.value[page.value] || [])

let pageTimer: number | null = null
function restartPaging() {
  if (pageTimer != null) window.clearInterval(pageTimer)
  pageTimer = null
  if (reduceMotion || pages.value.length < 2) return
  pageTimer = window.setInterval(() => { page.value = (page.value + 1) % pages.value.length }, PAGE_MS)
}
function showPage(index: number) {
  page.value = index
  restartPaging()
}
watch(() => pages.value.length, (count) => {
  if (page.value >= count) page.value = 0
  restartPaging()
}, { immediate: true })
onBeforeUnmount(() => { if (pageTimer != null) window.clearInterval(pageTimer) })
</script>

<template>
  <footer class="now-band" aria-label="现在">
    <section class="now-col now-col--pins" aria-label="需要你看">
      <header class="now-col__head">
        <span class="now-col__title">需要你看</span>
        <span class="now-col__aside">
          <button v-if="morePins && canOpen" type="button" class="now-more" @click="emit('navigate', '/messages/attention')">还有 {{ morePins }} 件 · 看工作台</button>
          <small v-else-if="morePins">还有 {{ morePins }} 件</small>
          <em v-if="pinsUnknown" class="now-badge is-amber">未读到</em>
          <em v-else-if="pinTotal" class="now-badge is-alert">{{ pinTotal }} 件</em>
          <em v-else class="now-badge is-calm">平稳</em>
        </span>
      </header>
      <div v-if="pinsUnknown && !pins.length" class="now-calm is-unknown">
        <i aria-hidden="true"></i>
        <div><strong>待办这次没读到</strong><small>要你看的事暂时不知道，下次刷新会再读</small></div>
      </div>
      <div v-else-if="calm" class="now-calm">
        <i aria-hidden="true"></i>
        <div><strong>当前无异常与待确认事项</strong><small>各环节运行正常，有需要处理的事项会固定显示在这里</small></div>
      </div>
      <div v-else class="now-pins">
        <button v-for="pin in pins" :key="pin.key" type="button" class="now-pin" :disabled="!canOpen" :class="`is-${pin.tone}`" @click="emit('navigate', pin.route)">
          <em>{{ pin.tone === 'red' ? '异常' : '等你确认' }}</em><span>{{ pin.text }}</span>
        </button>
      </div>
    </section>

    <section class="now-col now-col--belt" aria-label="今日动态">
      <header class="now-col__head">
        <span class="now-col__title">今日动态</span>
        <span class="now-col__aside">
          <small v-if="belt.length" class="now-count">{{ belt.length }} 件事</small>
          <span v-if="pages.length > 1" class="now-pager" role="tablist" aria-label="翻页">
            <button
              v-for="(_, index) in pages"
              :key="index"
              type="button"
              role="tab"
              :aria-selected="index === page"
              :aria-label="`第 ${index + 1} 页`"
              :class="{ 'is-current': index === page }"
              @click="showPage(index)"
            ></button>
            <small>{{ page + 1 }} / {{ pages.length }}</small>
          </span>
        </span>
      </header>
      <Transition name="now-page" mode="out-in">
        <div v-if="belt.length" :key="page" class="now-grid">
          <button v-for="item in pageItems" :key="item.key" type="button" class="now-item" :disabled="!canOpen" @click="emit('navigate', item.route)">
            <small>{{ item.time }}</small><span>{{ item.text }}</span>
          </button>
        </div>
        <p v-else class="now-empty">{{ beltUnknown ? '动态这次没读到' : '今天还没有新动态' }}</p>
      </Transition>
    </section>
  </footer>
</template>

<style scoped>
.now-band {
  display: grid;
  grid-template-columns: minmax(0, 34fr) minmax(0, 66fr);
  min-width: 0;
  min-height: 0;
  padding: 16px 0 20px;
  border-top: 1px solid var(--tv-rule);
  overflow: hidden;
}

.now-col {
  display: grid;
  grid-template-rows: auto minmax(0, 1fr);
  gap: 12px;
  min-width: 0;
  min-height: 0;
}

.now-col--pins {
  padding-right: 36px;
  border-right: 1px solid var(--tv-rule);
}

.now-col--belt {
  padding-left: 36px;
}

.now-col__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  min-width: 0;
  height: 30px;
}

.now-col__title {
  color: var(--tv-laser);
  font-size: 20px;
  letter-spacing: 0.2em;
  white-space: nowrap;
}

.now-col__aside {
  display: inline-flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
  white-space: nowrap;
}

.now-badge {
  padding: 2px 10px;
  border-radius: 4px;
  font-size: 17px;
  font-style: normal;
  letter-spacing: 0.08em;
}

.now-badge.is-calm { background: rgba(88, 192, 126, 0.14); color: var(--tv-laser); }
.now-badge.is-alert { background: rgba(255, 92, 79, 0.14); color: var(--tv-danger); }
.now-badge.is-amber { background: rgba(232, 176, 75, 0.16); color: var(--tv-amber); }

.now-more {
  padding: 0;
  border: 0;
  background: none;
  color: var(--tv-muted);
  font: inherit;
  font-size: 17px;
  letter-spacing: 0.04em;
  cursor: pointer;
}

.now-count {
  color: var(--tv-muted);
  font-size: 17px;
  letter-spacing: 0.06em;
}

/* ---------- 左：需要你看 ---------- */
.now-pins {
  display: grid;
  grid-template-rows: repeat(3, minmax(0, 1fr));
  min-height: 0;
}

.now-pin {
  display: flex;
  align-items: center;
  gap: 14px;
  min-width: 0;
  padding: 0;
  border: 0;
  border-bottom: 1px solid var(--tv-rule-2);
  background: none;
  color: var(--tv-ink);
  font: inherit;
  font-size: 22px;
  text-align: left;
  cursor: pointer;
}

.now-pin:last-child { border-bottom: 0; }

.now-pin span {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.now-pin em {
  flex: none;
  padding: 2px 10px;
  border-radius: 4px;
  font-size: 17px;
  font-style: normal;
  letter-spacing: 0.08em;
}

.now-pin.is-red em { background: rgba(255, 92, 79, 0.16); color: var(--tv-danger); }
.now-pin.is-amber em { background: rgba(232, 176, 75, 0.16); color: var(--tv-amber); }

.now-calm {
  display: flex;
  align-items: center;
  gap: 18px;
  min-width: 0;
  padding: 0 22px;
  border: 1px solid rgba(88, 192, 126, 0.18);
  border-radius: 8px;
  background: rgba(88, 192, 126, 0.05);
}

.now-calm i {
  flex: none;
  width: 14px;
  height: 14px;
  border-radius: 50%;
  background: var(--tv-laser);
  box-shadow: 0 0 0 6px rgba(88, 192, 126, 0.14);
}

.now-calm div {
  display: grid;
  gap: 8px;
  min-width: 0;
}

.now-calm strong {
  color: var(--tv-ink);
  font-size: 24px;
  font-weight: 500;
  letter-spacing: 0.06em;
  white-space: nowrap;
  overflow: hidden;
  text-overflow: ellipsis;
}

.now-calm small {
  color: var(--tv-muted);
  font-size: 17px;
  letter-spacing: 0.04em;
  line-height: 1.35;
}

.now-calm.is-unknown {
  border-color: rgba(232, 176, 75, 0.28);
  background: rgba(232, 176, 75, 0.06);
}

.now-calm.is-unknown i {
  background: var(--tv-amber);
  box-shadow: 0 0 0 6px rgba(232, 176, 75, 0.14);
}

.now-calm.is-unknown strong { color: var(--tv-amber); }

/* ---------- 右：今日动态 ---------- */
.now-pager {
  display: inline-flex;
  align-items: center;
  gap: 8px;
}

.now-pager button {
  width: 10px;
  height: 10px;
  padding: 0;
  border: 0;
  border-radius: 50%;
  background: var(--tv-rule);
  cursor: pointer;
}

.now-pager button.is-current { background: var(--tv-laser); }

.now-pager small {
  margin-left: 4px;
  color: var(--tv-muted);
  font-family: var(--tv-font-num);
  font-size: 17px;
  letter-spacing: 0.06em;
  font-variant-numeric: tabular-nums;
}

.now-grid {
  display: grid;
  grid-template-columns: repeat(2, minmax(0, 1fr));
  grid-template-rows: repeat(3, minmax(0, 1fr));
  grid-auto-flow: column;
  column-gap: 44px;
  min-height: 0;
}

.now-item {
  display: flex;
  align-items: center;
  gap: 16px;
  min-width: 0;
  padding: 0;
  border: 0;
  border-bottom: 1px solid var(--tv-rule-2);
  background: none;
  color: var(--tv-ink);
  font: inherit;
  font-size: 22px;
  text-align: left;
  cursor: pointer;
}

.now-item:nth-child(3n) { border-bottom: 0; }

.now-item small {
  flex: none;
  min-width: 64px;
  color: var(--tv-laser);
  font-family: var(--tv-font-num);
  font-size: 22px;
  font-weight: 600;
  letter-spacing: 0.04em;
  font-variant-numeric: tabular-nums;
}

.now-item span {
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}

.now-empty {
  align-self: center;
  margin: 0;
  color: var(--tv-muted);
  font-size: 22px;
}

.now-page-enter-active,
.now-page-leave-active { transition: opacity 0.45s ease; }
.now-page-enter-from,
.now-page-leave-to { opacity: 0; }

@media (prefers-reduced-motion: reduce) {
  .now-page-enter-active,
  .now-page-leave-active { transition: none; }
}
</style>
