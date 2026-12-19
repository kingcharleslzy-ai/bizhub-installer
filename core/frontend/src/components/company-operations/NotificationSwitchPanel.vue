<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { Alert, SettingsRow, Switch } from 'frappe-ui'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { requestCardAction } from '../../composables/useCardActions'
import { liveRead, setNotificationSwitch, type NotificationSwitchKey } from '../../api'
import UiButton from '../ui/UiButton.vue'
import { actorDisplayName } from '../../utils/businessText'

// 手机打开设置页时全公司开关只读（所有者手机端边界，事项 #241）。
const props = defineProps<{ readOnly?: boolean }>()
const saveError = ref('')

type SwitchItem = { key: NotificationSwitchKey; label: string; offNote: string; onNote: string }

const SWITCH_ITEMS: SwitchItem[] = [
  {
    key: 'wechat_followup',
    label: '微信追问',
    offNote: '关闭后 AI 新的追问不再发微信，重新打开也不会补发关闭期间的追问。',
    // 微信追问要所有者本人亲口说才重开（owner-decisions）：重开前醒目提示。
    onNote: '重新打开后 AI 的新追问会照常发到微信群。微信追问须所有者本人确认后才能重新打开。',
  },
  {
    key: 'runtime_alert',
    label: '运行严重告警',
    offNote: '与连接器中心同步。关闭后暂停微信告警，重开后继续提醒仍未解决的问题。',
    onNote: '重新打开后，仍在持续的运行问题会按规则继续发微信告警。',
  },
]

const busyKey = ref('')
// 走统一读缓存（进入通知设置才读）。开关存在服务器文件里、不在主库，业务版本反映不了它：
// 不跟版本走，按缓存默认有效期复读；本页刚保存的结果先顶上，直到读回新值。
const switchesRead = liveRead('/api/message-platform/notification-switches')
const switchesRes = useReadResource({
  key: () => switchesRead.key,
  fetcher: switchesRead.fetcher,
  readOptions: { versioned: false },
  background: true,  // 由设置页报错
})
const saved = ref<any>(null)
watch(() => switchesRes.data.value, (result) => {
  if (saved.value && result?.data?.updated_at >= saved.value.updated_at) saved.value = null
})
const state = computed(() => saved.value ?? switchesRes.data.value?.data ?? null)
const switches = computed<Record<NotificationSwitchKey, boolean> | null>(() => (state.value
  ? {
      wechat_followup: Boolean(state.value.wechat_followup),
      runtime_alert: Boolean(state.value.runtime_alert),
    }
  : null))
const updatedAt = computed(() => String(state.value?.updated_at || ''))
const updatedBy = computed(() => String(state.value?.updated_by || ''))
const loading = computed(() => switchesRes.initialLoading.value)

async function toggle(item: SwitchItem, enabled: boolean) {
  if (props.readOnly || !switches.value || busyKey.value || switches.value[item.key] === enabled) return
  saveError.value = ''
  // 关和重开都影响全公司外发，统一弹确认框（取消就什么都不改）。
  await requestCardAction({
    title: `${enabled ? '重新打开' : '关闭'}${item.label}`,
    description: enabled ? item.onNote : item.offNote,
    fields: [],
    confirmLabel: enabled ? '确认打开' : '确认关闭',
    run: async () => {
      busyKey.value = item.key
      try {
        saved.value = (await setNotificationSwitch({ key: item.key, enabled })).data
      } catch {
        saveError.value = '通知设置保存失败，请重试'
      } finally {
        busyKey.value = ''
      }
    },
  })
}

function time(value: string) {
  if (!value) return ''
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? '' : date.toLocaleString('zh-CN', { timeZone: 'Asia/Shanghai', hour12: false })
}
</script>

<template>
  <p v-if="loading && !switches" class="switch-status" role="status">读取中…</p>
  <div v-else-if="!switches" class="switch-failure">
    <Alert title="通知设置读取失败，请重试" theme="red" role="alert" />
    <UiButton @click="switchesRes.refresh">重试</UiButton>
  </div>
  <template v-else>
    <SettingsRow
      v-for="item in SWITCH_ITEMS"
      :key="item.key"
      :title="item.label"
      :description="busyKey === item.key ? '保存中…' : item.offNote"
      class="switch-row"
    >
      <Switch
        :model-value="switches[item.key]"
        :disabled="readOnly || Boolean(busyKey)"
        @update:model-value="toggle(item, $event)"
      />
    </SettingsRow>
    <Alert v-if="saveError" :title="saveError" theme="red" role="alert" />
    <p v-if="updatedBy && updatedAt" class="switch-status">
      最近由 {{ actorDisplayName(updatedBy) }} 于 {{ time(updatedAt) }} 修改
    </p>
  </template>
</template>

<style scoped>
.switch-failure { display: grid; justify-items: start; gap: var(--ds-space-2); }
.switch-row { border-bottom: 1px solid var(--ds-line); }

.switch-status {
  margin: var(--ds-space-2) 0 0;
  color: var(--ds-muted);
  font-size: var(--ds-fs-caption);
}
</style>
