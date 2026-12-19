<script setup lang="ts">
// 页面里一块直读 ERPNext 的内容：读着时显示“正在读”，读不出来只在这一块写“这一块没读到”并给重试，
// 页面其余照常显示（不再像老读失败外壳那样一处没读到就盖住整页）。
// 没登录 ERPNext 时说清楚是没登录，不当成读失败。桌面客户端登录时用同一个密码顺带登 ERPNext（客户端 0.1.27），
// 登完还是没登上，多半是 ERPNext 那边的密码和 BizHub 不一致：只提示，不改任何人的密码。
import { computed, onMounted, watch } from 'vue'
import { ensureErpnextSession, erpnextSessionState } from './session'
import { preparedAgoText } from './documents'
import { pulseReadBeam } from '../composables/readBeam'

interface ReadState {
  loading?: boolean
  error?: unknown
  data?: unknown
  reload?: () => unknown
  // 预先生成的报表（documents.ts 的 useReport）：后台在算、算完的时间。
  preparing?: boolean
  preparedAt?: string | null
}

const props = withDefaults(defineProps<{
  reads: ReadState | ReadState[]
  // 这一块叫什么，出错时说“××没读到”。
  label?: string
  // 已知内容大概多高（如汇总块、图表、列表首段）：读着、算着、读失败时先占住这么高，数回来不把下面的正文推走（审计 P1-5）。
  reserve?: string
}>(), { label: '这一块', reserve: undefined })

const list = computed(() => (Array.isArray(props.reads) ? props.reads : [props.reads]))
// 启动读口没问到（网络或服务出错）也算这一块没读到；还在问启动读口、或第一次还没读回来，都算“正在读”。
const failed = computed(() => erpnextSessionState.value === 'failed' || list.value.some((read) => read.error))
const waiting = computed(() => erpnextSessionState.value === 'loading'
  || list.value.some((read) => read.loading && read.data == null))
// 预先生成的报表还没有结果、后台正在算：说“正在算”，算好自动换上。
const computing = computed(() => list.value.some((read) => read.preparing && read.data == null))
// 摆出来的是后台算好的那一份：在这一块下面小字写“几分钟前算的”（几份取最早算的那份）。
const stamp = computed(() => {
  const stamps = list.value.map((read) => read.preparedAt).filter((value): value is string => Boolean(value)).sort()
  if (!stamps.length) return ''
  const text = preparedAgoText(stamps[0])
  return list.value.some((read) => read.preparing) ? `${text}，正在重算` : text
})

onMounted(() => { void ensureErpnextSession() })
// 一开始读就扫一道光；超过 0.3 秒还没回来才出灰色占位条（样子里的延迟）。
watch(waiting, (now) => { if (now) pulseReadBeam() }, { immediate: true })

function retry() {
  void ensureErpnextSession().then((state) => {
    if (state !== 'ready') return
    for (const read of list.value) if (read.error || read.data == null) void read.reload?.()
  })
}
</script>

<template>
  <div v-if="erpnextSessionState === 'signed_out'" class="read-block read-block--notice" role="status">
    ERPNext 的登录已失效，{{ label }}读不到。请退出后用 ERPNext 账号重新登录。
  </div>
  <div v-else-if="failed" class="read-block read-block--failed" role="alert" :style="reserve ? { minHeight: reserve } : undefined">
    <span>{{ label }}没读到。</span>
    <button type="button" class="read-block__retry" @click="retry">再读一次</button>
  </div>
  <div v-else-if="computing" class="read-block--computing" role="status" aria-busy="true" :style="reserve ? { minHeight: reserve } : undefined">
    <p>{{ label === '这一块' ? '' : label }}正在算，算好自动换上。</p>
    <i></i><i class="w8"></i>
  </div>
  <div v-else-if="waiting" class="read-block--loading" aria-busy="true" :style="reserve ? { minHeight: reserve } : undefined" :aria-label="`正在读${label === '这一块' ? '' : label}`">
    <i></i><i class="w8"></i><i class="w6"></i>
  </div>
  <template v-else>
    <slot />
    <p v-if="stamp" class="read-block__stamp">{{ stamp }}</p>
  </template>
</template>

<style scoped>
.read-block {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: var(--ds-space-3);
  padding: 14px 16px;
  border-radius: var(--ds-radius);
  background: var(--ds-card-soft);
  color: var(--ds-secondary);
  font-size: var(--ds-fs-caption);
}

.read-block--failed { background: var(--ds-danger-bg); color: var(--ds-danger); }
.read-block--notice { background: var(--ds-warn-bg); color: var(--ds-warn); }

.read-block__retry {
  height: 24px;
  padding: 0 10px;
  border: 1px solid currentColor;
  border-radius: var(--ds-radius-tag);
  background: transparent;
  color: inherit;
  font: inherit;
  font-size: var(--ds-fs-tag);
  cursor: pointer;
}

/* 灰色占位条：0.3 秒内回来的就不出现 */
.read-block--loading {
  display: grid;
  align-content: start;
  gap: 12px;
  padding: 6px 0;
  opacity: 0;
  animation: read-block-show 1ms linear 300ms forwards;
}

.read-block--loading i.w8 { width: 84%; }
.read-block--loading i.w6 { width: 60%; }

/* 后台正在算：一句话加两条占位，不等 0.3 秒，直接出 */
.read-block--computing { display: grid; align-content: start; gap: 12px; padding: 6px 0; }
.read-block--computing p { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.read-block--computing i, .read-block--loading i {
  display: block; height: 14px; border-radius: 5px;
  background: linear-gradient(90deg, var(--ds-card-soft) 30%, var(--ds-line) 50%, var(--ds-card-soft) 70%);
  background-size: 300% 100%; animation: read-block-shimmer 1.2s linear infinite;
}
.read-block--computing i.w8 { width: 84%; }
.read-block__stamp { margin: 6px 0 0; color: var(--ds-muted); font-size: var(--ds-fs-tag); text-align: right; }

@keyframes read-block-show { to { opacity: 1; } }
@keyframes read-block-shimmer { from { background-position: 100% 0; } to { background-position: 0 0; } }

@media (prefers-reduced-motion: reduce) {
  .read-block--loading { opacity: 1; animation: none; }
  .read-block--loading i, .read-block--computing i { animation: none; }
}
</style>
