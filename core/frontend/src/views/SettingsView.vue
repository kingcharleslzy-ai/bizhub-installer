<script setup lang="ts">
import { computed, inject, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { Bell, Cable, Monitor, UserRound, UsersRound, Waypoints } from '@lucide/vue'
import { Alert, SettingsBody, SettingsHeader, SettingsRow } from 'frappe-ui'
import { desktopNotificationBridge } from '@bizhub-shared/pwaNotifications'
import { currentUserIsAdmin } from '../erpnext/accounts'
import { ensureErpnextSession } from '../erpnext/session'
import { hasPermission } from '../stores/auth'
import { useClientPreferences } from '../composables/useClientPreferences'
import { settingsShellKey } from '../composables/settingsShell'
import UiButton from '../components/ui/UiButton.vue'
import UiPageHeader from '../components/ui/UiPageHeader.vue'
import PersonalAccountPanel from '../components/settings/PersonalAccountPanel.vue'
import AccountPasswordPanel from '../components/settings/AccountPasswordPanel.vue'
import AppearancePanel from '../components/settings/AppearancePanel.vue'
import ConnectorHubPanel from '../components/settings/ConnectorHubPanel.vue'
import SystemConnectionPanel from '../components/settings/SystemConnectionPanel.vue'
import NotificationSwitchPanel from '../components/company-operations/NotificationSwitchPanel.vue'
import { desktopDeskRole, isPhoneSettingsSurface } from '../components/settings/settingsSurface'

const shell = inject(settingsShellKey)!
const { notificationState } = shell
const { isDesktop, switchDesktopAccount, busy, error } = useClientPreferences()
const route = useRoute()
const router = useRouter()
const accountsAdmin = ref<boolean | null>(null)
const canManageMessages = hasPermission('messages.review')
const canReadConnectors = hasPermission('operations.read')
const supportsNotifications = isDesktop ? !!desktopNotificationBridge()
  : 'serviceWorker' in navigator && 'PushManager' in window && 'Notification' in window
// 手机（App 壳或窄屏浏览器）直开设置页：企业管理区和全公司外发开关只读，只留本人改密码和本机外观、通知（事项 #241）。
const phone = isPhoneSettingsSurface()
// 只读账号（电视、只读查看员）也有消息查看权，能看开关但不能改；能写管理接口的账号才给改。
const canWriteCompanySwitches = hasPermission('operations.write')

// 前 3 组管自己和这台设备，细线下管全公司（连接器中心对有运维只读权的账号开放只读查看）。
const groups = computed(() => [
  { key: 'account', label: '个人账号与安全', icon: UserRound, company: false },
  { key: 'appearance', label: '界面与本机设备', icon: Monitor, company: false },
  { key: 'notifications', label: '消息与提醒', icon: Bell, company: false, hidden: !canManageMessages && !supportsNotifications },
  { key: 'connectors', label: '连接器中心', icon: Waypoints, company: true, hidden: !canReadConnectors },
  { key: 'team', label: '团队成员与岗位', icon: UsersRound, company: true, hidden: !accountsAdmin.value },
  { key: 'system', label: '系统连接与规则入口', icon: Cable, company: true, hidden: !accountsAdmin.value && !desktopDeskRole() },
].filter(group => !group.hidden))
const personalGroups = computed(() => groups.value.filter(group => !group.company))
const companyGroups = computed(() => groups.value.filter(group => group.company))

// 原“遥控器与麦克风检测”页签并进“界面与本机设备”底部折叠区：旧链接 ?tab=remote 照样能开，并自动展开。
const requestedTab = computed(() => String(route.query.tab || 'account'))
const probeRequested = computed(() => requestedTab.value === 'remote')
const selected = computed(() => groups.value.find(group => group.key === (probeRequested.value ? 'appearance' : requestedTab.value)))
onMounted(async () => {
  accountsAdmin.value = await ensureErpnextSession() === 'ready' && await currentUserIsAdmin()
})
watch([selected, accountsAdmin], () => {
  if (!selected.value && accountsAdmin.value !== null) {
    void router.replace({ path: '/settings', query: { ...route.query, tab: 'account' } })
  }
})
</script>

<template>
  <section class="settings-page">
    <UiPageHeader title="系统设置" />
    <div class="settings-layout">
      <nav class="settings-nav" aria-label="设置分组">
        <RouterLink
          v-for="group in personalGroups" :key="group.key"
          :to="{ path: '/settings', query: { ...route.query, tab: group.key } }"
          :aria-current="selected?.key === group.key ? 'page' : undefined"
        >
          <component :is="group.icon" :size="16" :stroke-width="1.7" aria-hidden="true" />
          {{ group.label }}
        </RouterLink>
        <hr v-if="companyGroups.length" class="settings-nav__divider" />
        <RouterLink
          v-for="group in companyGroups" :key="group.key"
          :to="{ path: '/settings', query: { ...route.query, tab: group.key } }"
          :aria-current="selected?.key === group.key ? 'page' : undefined"
        >
          <component :is="group.icon" :size="16" :stroke-width="1.7" aria-hidden="true" />
          {{ group.label }}
        </RouterLink>
      </nav>
      <section class="settings-content" :aria-label="selected?.label">
        <PersonalAccountPanel v-if="selected?.key === 'account'">
          <h3 class="settings-section-title">会话操作</h3>
          <SettingsRow v-if="isDesktop" title="切换企业账号">
            <UiButton :disabled="busy" @click="switchDesktopAccount">切换企业账号</UiButton>
          </SettingsRow>
          <Alert v-if="isDesktop && error" theme="red" :title="error" role="alert" />
          <SettingsRow title="退出当前账号" description="结束此设备上的登录会话。">
            <UiButton @click="shell.logout">退出当前账号</UiButton>
          </SettingsRow>
        </PersonalAccountPanel>
        <AppearancePanel v-else-if="selected?.key === 'appearance'" :key="probeRequested ? 'probe' : 'plain'" :probe-open="probeRequested" />
        <template v-else-if="selected?.key === 'notifications'">
          <SettingsHeader title="消息与提醒" class="settings-heading" />
          <SettingsBody class="settings-body">
            <h3 class="settings-subsection-title">本机通知</h3>
            <SettingsRow title="系统通知" :description="supportsNotifications ? notificationState.message : '当前设备不支持系统通知'">
              <UiButton v-if="supportsNotifications" @click="shell.openNotificationSettings">通知设置</UiButton>
            </SettingsRow>
            <template v-if="canManageMessages">
              <h3 class="settings-section-title">全公司外发与告警</h3>
              <NotificationSwitchPanel :read-only="phone || !canWriteCompanySwitches" />
            </template>
          </SettingsBody>
        </template>
        <ConnectorHubPanel v-else-if="selected?.key === 'connectors'" :read-only="phone || !canWriteCompanySwitches" />
        <AccountPasswordPanel v-else-if="selected?.key === 'team'" :read-only="phone" />
        <SystemConnectionPanel v-else-if="selected?.key === 'system'" :admin="!!accountsAdmin" />
        <p v-else class="settings-loading" role="status">正在读取账号权限…</p>
      </section>
    </div>
  </section>
</template>

<style scoped>
.settings-page {
  display: grid;
  gap: var(--ds-space-4);
  max-width: 1180px;
  margin-inline: auto;
}
.settings-layout {
  display: grid;
  grid-template-columns: 184px minmax(0, 1fr);
  align-items: start;
  gap: var(--ds-space-6);
}
.settings-nav {
  display: flex;
  flex-direction: column;
  gap: var(--ds-space-1);
  padding-top: var(--ds-space-2);
}
.settings-nav a {
  display: inline-flex;
  align-items: center;
  gap: var(--ds-space-3);
  padding: var(--ds-space-3);
  border-radius: var(--ds-radius);
  color: var(--ds-secondary);
  font-size: var(--ds-fs-caption);
  text-decoration: none;
  white-space: nowrap;
}
.settings-nav a:hover { background: var(--ds-hover); }
.settings-nav__divider {
  width: 100%;
  margin: var(--ds-space-2) 0;
  border: 0;
  border-top: 1px solid var(--ds-line);
}
.settings-nav a[aria-current="page"] {
  color: var(--ds-accent-contrast);
  background: var(--ds-accent);
  font-weight: var(--ds-weight-medium);
}
.settings-content {
  min-width: 0;
  color: var(--ds-text);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  --settings-inset: var(--ds-space-6);
}
.settings-content :deep(.settings-heading) {
  padding: var(--ds-space-6) var(--settings-inset) var(--ds-space-4);
  border-bottom: 1px solid var(--ds-line);
}
.settings-content :deep(.settings-heading h2) {
  margin: 0;
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}
.settings-content :deep(.settings-body [data-slot="scroll-area-viewport"]) {
  box-sizing: border-box;
  padding: var(--ds-space-3) var(--settings-inset) var(--ds-space-6);
}
.settings-content :deep(.settings-body [data-slot="scroll-area-viewport"] > div) {
  display: block !important;
}
.settings-section-title {
  margin: 0 0 var(--ds-space-1);
  padding-top: var(--ds-space-4);
  border-top: 1px solid var(--ds-line);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}
.settings-subsection-title {
  margin: 0 0 var(--ds-space-1);
  padding-top: var(--ds-space-2);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}
.settings-loading { padding: var(--ds-space-6); color: var(--ds-muted); }
@media (max-width: 900px) {
  .settings-layout { grid-template-columns: minmax(0, 1fr); gap: var(--ds-space-3); }
  /* 折行而不是横向滚动：电视上用遥控器翻不到右边被挡住的那几项 */
  .settings-nav { flex-direction: row; flex-wrap: wrap; padding: 0 0 var(--ds-space-1); }
  .settings-nav a { flex: none; padding: var(--ds-space-2) var(--ds-space-3); }
  .settings-nav__divider { display: none; }
  .settings-content { --settings-inset: var(--ds-space-4); }
}
</style>
