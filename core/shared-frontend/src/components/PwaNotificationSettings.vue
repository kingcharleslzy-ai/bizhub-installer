<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import {
  togglePwaNotifications,
  updatePwaNotificationTopics,
  type PwaNotificationState,
  type PwaNotificationTopic,
} from '../pwaNotifications'

const props = defineProps<{ state: PwaNotificationState }>()
const open = ref(false)

const topicMeta: Record<PwaNotificationTopic, { label: string; detail: string }> = {
  system_critical: { label: '系统严重故障', detail: '正式运行健康确认的关键服务中断' },
  urgent_attention: { label: '重要业务风险', detail: '结构冲突、客户交付与高价值资产风险' },
  review_required: { label: '待人工复核', detail: '5 分钟内相关待复核消息合并提醒' },
}

// 客户端里同一个开关和类别，由客户端弹系统通知：只有这两类，说明按客户端的提醒方式写。
const desktopTopicMeta: Partial<Record<PwaNotificationTopic, { label: string; detail: string }>> = {
  review_required: { label: '要你处理', detail: '新增一件要你处理的事时提醒，点通知直接打开' },
  urgent_attention: { label: '紧急异常', detail: '出现紧急异常时提醒，点通知直接打开' },
}

const visibleTopics = computed(() => props.state.allowedTopics.map((key) => ({
  key,
  ...((props.state.desktop && desktopTopicMeta[key]) || topicMeta[key]),
})))

function close() { open.value = false }
function openDialog() { open.value = true }
// 外壳的账户菜单从菜单项里直接打开这个设置（不一定放触发按钮）。
defineExpose({ open: openDialog })
function onKeydown(event: KeyboardEvent) { if (event.key === 'Escape' && open.value) close() }

async function toggle() {
  await togglePwaNotifications()
}

async function changeTopic(topic: PwaNotificationTopic, checked: boolean) {
  const selected = new Set(props.state.topics)
  if (checked) selected.add(topic)
  else selected.delete(topic)
  await updatePwaNotificationTopics([...selected])
}

function changeTopicEvent(topic: PwaNotificationTopic, event: Event) {
  void changeTopic(topic, (event.target as HTMLInputElement).checked)
}

onMounted(() => window.addEventListener('keydown', onKeydown))
onBeforeUnmount(() => window.removeEventListener('keydown', onKeydown))
</script>

<template>
  <slot name="trigger" :open="openDialog" />
  <Teleport to="body">
    <div v-if="open" class="pwa-notification-overlay" role="presentation" @mousedown.self="close">
      <section class="pwa-notification-panel" role="dialog" aria-modal="true" aria-labelledby="pwa-notification-title">
        <header>
          <div>
            <h2 id="pwa-notification-title">通知设置</h2>
            <p>{{ state.enabled ? '当前设备已接收所选类别' : '当前设备尚未开启系统通知' }}</p>
          </div>
          <button type="button" class="pwa-notification-close" aria-label="关闭通知设置" @click="close">×</button>
        </header>

        <div class="pwa-notification-master">
          <span><strong>系统通知</strong><small>{{ state.message }}</small></span>
          <button
            type="button"
            :class="{ active: state.enabled }"
            :disabled="state.busy || state.phase === 'denied' || state.phase === 'unsupported'"
            @click="toggle"
          >{{ state.busy ? '处理中' : state.enabled ? '关闭' : '开启' }}</button>
        </div>

        <div class="pwa-notification-topics" :aria-disabled="!state.enabled">
          <label v-for="topic in visibleTopics" :key="topic.key">
            <span><strong>{{ topic.label }}</strong><small>{{ topic.detail }}</small></span>
            <input
              type="checkbox"
              :checked="state.topics.includes(topic.key)"
              :disabled="!state.enabled || state.busy"
              @change="changeTopicEvent(topic.key, $event)"
            >
          </label>
        </div>
      </section>
    </div>
  </Teleport>
</template>

<style scoped>
.pwa-notification-overlay { position: fixed; inset: 0; z-index: 2400; display: grid; place-items: center; padding: 20px; background: rgb(23 35 31 / 38%); }
.pwa-notification-panel { width: min(100%, 440px); max-height: min(620px, calc(100vh - 40px)); overflow: auto; border: 1px solid var(--notification-line, #d7dfdb); border-radius: 14px; background: var(--notification-panel, #fff); color: var(--notification-text, #23362f); box-shadow: 0 18px 50px rgb(20 43 34 / 18%); }
.pwa-notification-panel header { display: flex; align-items: flex-start; justify-content: space-between; gap: 16px; padding: 20px 20px 16px; border-bottom: 1px solid var(--notification-line, #e7ece9); }
.pwa-notification-panel h2 { margin: 0; font-size: 18px; line-height: 1.35; }
.pwa-notification-panel p { margin: 4px 0 0; color: var(--notification-muted, #738079); font-size: 12px; }
.pwa-notification-close { display: grid; width: 32px; height: 32px; place-items: center; flex: 0 0 auto; border: 1px solid var(--notification-line-strong, #d8e0dc); border-radius: 8px; background: var(--notification-panel, #fff); color: var(--notification-muted, #53635c); font-size: 22px; line-height: 1; cursor: pointer; }
.pwa-notification-master { display: flex; align-items: center; justify-content: space-between; gap: 16px; padding: 16px 20px; border-bottom: 1px solid var(--notification-line, #edf0ee); }
.pwa-notification-master span, .pwa-notification-topics label span { min-width: 0; display: grid; gap: 3px; }
.pwa-notification-master strong, .pwa-notification-topics strong { font-size: 14px; font-weight: 650; }
.pwa-notification-master small, .pwa-notification-topics small { color: var(--notification-muted, #77847e); font-size: 12px; line-height: 1.45; }
.pwa-notification-master button { min-width: 62px; height: 34px; border: 1px solid var(--notification-line-strong, #b9c8c0); border-radius: 8px; background: var(--notification-control, #f7faf8); color: var(--notification-control-text, #365247); cursor: pointer; }
.pwa-notification-master button.active { border-color: var(--notification-active-line, #8bb19f); background: var(--notification-active-bg, #edf6f1); color: var(--notification-active-text, #1f6d50); }
.pwa-notification-master button:disabled { cursor: not-allowed; opacity: .58; }
.pwa-notification-topics { display: grid; padding: 4px 20px 12px; }
.pwa-notification-topics label { display: flex; min-width: 0; align-items: center; justify-content: space-between; gap: 18px; padding: 14px 0; border-bottom: 1px solid var(--notification-line, #edf0ee); }
.pwa-notification-topics label:last-child { border-bottom: 0; }
.pwa-notification-topics input { width: 18px; height: 18px; flex: 0 0 auto; accent-color: #2b785a; }
.pwa-notification-topics input:disabled { opacity: .45; }
@media (max-width: 760px) {
  .pwa-notification-overlay { align-items: end; padding: 0; }
  .pwa-notification-panel { width: 100%; max-height: min(78vh, 620px); border-width: 1px 0 0; border-radius: 16px 16px 0 0; }
}
@media (prefers-reduced-motion: reduce) {
  .pwa-notification-overlay, .pwa-notification-panel { scroll-behavior: auto; }
}
</style>

<style>
:root[data-theme='dark'] .pwa-notification-panel { --notification-panel: #211f1b; --notification-text: #f1eee6; --notification-muted: #b8af9f; --notification-line: #3d3930; --notification-line-strong: #5b5548; --notification-control: #292720; --notification-control-text: #e5dfd2; --notification-active-line: #8a7137; --notification-active-bg: #342e1f; --notification-active-text: #e0c368; }
</style>
