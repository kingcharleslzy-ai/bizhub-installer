<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { SettingsBody, SettingsHeader, SettingsRow, Switch } from 'frappe-ui'
import RemoteProbePanel from './RemoteProbePanel.vue'
import { FONT_SIZE_OPTIONS, useClientPreferences, type ClientFontSize } from '../../composables/useClientPreferences'
import UiButton from '../ui/UiButton.vue'
import UiTabs from '../ui/UiTabs.vue'

const {
  isDesktop, preferencesSupported, preferences, desktopInfo, busy, error, desktopUpdateLabel,
  refreshDesktopInfo, setPreference, checkDesktopUpdate, checkWebUpdate,
} = useClientPreferences()

const disabled = computed(() => busy.value || !preferencesSupported)
const themeOptions = [
  { key: 'system', label: '跟随系统' },
  { key: 'light', label: '浅色' },
  { key: 'dark', label: '深色' },
]
const densityOptions = [
  { key: 'standard', label: '标准' },
  { key: 'compact', label: '紧凑' },
]
const fontSizeOptions = [...FONT_SIZE_OPTIONS]
const zoomOptions = [90, 100, 110].map(value => ({ key: String(value), label: `${value}%` }))
const closeOptions = [
  { key: 'background', label: '留在后台' },
  { key: 'quit', label: '退出应用' },
]
// 通用 BizHub BOS 客户端动态最新安装入口（所有者 12-09、12-10 给出）：各企业共用同一通用客户端，属于通用平台，不放企业配置。
const MACOS_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/macos'
const WINDOWS_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/windows'
const IOS_APP_INSTALL_URL = 'https://testflight.apple.com/join/7tQy4Bgr'
const ANDROID_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/android'
const ALL_DOWNLOADS_URL = 'https://qilinshuzhi.com/bizhub#download'

// 语音与遥控器检测（原独立页签，事项 #241 收进本页底部、默认折叠）：?tab=remote 打开时自动展开；收起即卸下检测。
const props = defineProps<{ probeOpen?: boolean }>()
const probeExpanded = ref(Boolean(props.probeOpen))
const probeSection = ref<HTMLDetailsElement | null>(null)

onMounted(() => {
  void refreshDesktopInfo()
  if (props.probeOpen) probeSection.value?.scrollIntoView({ block: 'start' })
})
</script>

<template>
  <SettingsHeader class="settings-heading" title="界面与本机设备" />
  <SettingsBody class="settings-body">
    <SettingsRow title="外观主题">
      <fieldset class="preference-options" :disabled="disabled">
        <UiTabs
          aria-label="外观主题"
          :tabs="themeOptions"
          :model-value="preferences.theme"
          @update:model-value="value => setPreference({ theme: value as BizHubDesktopPreferences['theme'] })"
        />
      </fieldset>
    </SettingsRow>
    <SettingsRow title="信息密度" description="紧凑模式减少留白，保留业务内容。">
      <fieldset class="preference-options" :disabled="disabled">
        <UiTabs
          aria-label="信息密度"
          :tabs="densityOptions"
          :model-value="preferences.density"
          @update:model-value="value => setPreference({ density: value as BizHubDesktopPreferences['density'] })"
        />
      </fieldset>
    </SettingsRow>
    <SettingsRow title="字体大小">
      <fieldset class="preference-options" :disabled="busy">
        <UiTabs
          aria-label="字体大小"
          :tabs="fontSizeOptions"
          :model-value="preferences.fontSize || 'md'"
          @update:model-value="value => setPreference({ fontSize: value as ClientFontSize })"
        />
      </fieldset>
    </SettingsRow>
    <template v-if="isDesktop">
      <h3 class="appearance-section-title">桌面客户端</h3>
      <SettingsRow title="页面缩放" description="登录页、云端和本地工作区统一生效。">
        <fieldset class="preference-options" :disabled="disabled">
          <UiTabs
            aria-label="页面缩放"
            :tabs="zoomOptions"
            :model-value="String(preferences.zoomPercent)"
            @update:model-value="value => setPreference({ zoomPercent: Number(value) as BizHubDesktopPreferences['zoomPercent'] })"
          />
        </fieldset>
      </SettingsRow>
      <SettingsRow title="关闭窗口时">
        <fieldset class="preference-options" :disabled="disabled">
          <UiTabs
            aria-label="关闭窗口时"
            :tabs="closeOptions"
            :model-value="preferences.closeBehavior"
            @update:model-value="value => setPreference({ closeBehavior: value as BizHubDesktopPreferences['closeBehavior'] })"
          />
        </fieldset>
      </SettingsRow>
      <SettingsRow title="开机自动启动" description="登录电脑后自动打开客户端。">
        <Switch
          :model-value="preferences.launchAtLogin"
          :disabled="disabled"
          @update:model-value="launchAtLogin => setPreference({ launchAtLogin })"
        />
      </SettingsRow>
      <SettingsRow title="自动检查客户端更新" description="关闭后仍可手动检查。">
        <Switch
          :model-value="preferences.automaticUpdates"
          :disabled="disabled"
          @update:model-value="automaticUpdates => setPreference({ automaticUpdates })"
        />
      </SettingsRow>
      <p v-if="!preferencesSupported" class="appearance-note">更新到新版客户端后可调整以上设置。</p>
      <SettingsRow title="客户端版本">
        {{ desktopInfo?.appVersion || (busy ? '读取中…' : '未知') }}
      </SettingsRow>
      <SettingsRow title="客户端更新" :description="desktopUpdateLabel">
        <UiButton :disabled="busy" @click="checkDesktopUpdate">检查更新</UiButton>
      </SettingsRow>
      <p v-if="error" class="appearance-error" role="alert">{{ error }}</p>
    </template>
    <SettingsRow v-else title="网页更新" description="外观、信息密度和字体大小保存在当前浏览器。网页会自动检查更新。">
      <UiButton @click="checkWebUpdate">检查更新</UiButton>
    </SettingsRow>
    <h3 class="appearance-section-title">客户端下载</h3>
    <SettingsRow title="macOS 电脑端（Apple 芯片）" description="固定地址下载最新苹果电脑安装包，装好后自动更新。">
      <UiButton
        variant="secondary"
        :href="MACOS_APP_INSTALL_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        下载 macOS 版
      </UiButton>
    </SettingsRow>
    <SettingsRow title="Windows 电脑端（64 位）" description="固定地址下载最新 Windows 安装包，装好后自动更新。">
      <UiButton
        variant="secondary"
        :href="WINDOWS_APP_INSTALL_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        下载 Windows 版
      </UiButton>
    </SettingsRow>
    <SettingsRow title="苹果手机 / iPad" description="通过苹果 TestFlight 安装，自动同步最新内测版。">
      <UiButton
        variant="secondary"
        :href="IOS_APP_INSTALL_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        打开 TestFlight
      </UiButton>
    </SettingsRow>
    <SettingsRow title="安卓手机 / 平板" description="固定地址随时下载最新安卓安装包，装好后自动检查更新。">
      <UiButton
        variant="secondary"
        :href="ANDROID_APP_INSTALL_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        下载最新安卓版
      </UiButton>
    </SettingsRow>
    <SettingsRow title="全部安装包下载页" description="电脑版与手机版安装包汇总，方便转发给团队成员。">
      <UiButton
        variant="secondary"
        :href="ALL_DOWNLOADS_URL"
        target="_blank"
        rel="noopener noreferrer"
      >
        打开官网下载页
      </UiButton>
    </SettingsRow>
    <details ref="probeSection" class="probe-section" :open="probeExpanded" @toggle="probeExpanded = ($event.target as HTMLDetailsElement).open">
      <summary class="appearance-section-title">语音与遥控器检测</summary>
      <RemoteProbePanel v-if="probeExpanded" />
    </details>
  </SettingsBody>
</template>

<style scoped>
.preference-options {
  margin: 0;
  padding: 0;
  border: 0;
}

.preference-options:disabled {
  opacity: 0.55;
}

.preference-options:disabled :deep(button) {
  cursor: not-allowed;
}

.appearance-section-title {
  margin: var(--ds-space-6) 0 0;
  padding-top: var(--ds-space-4);
  border-top: 1px solid var(--ds-line);
  color: var(--ds-text);
  font-size: var(--ds-fs-card);
  font-weight: var(--ds-weight-medium);
}

.probe-section > summary {
  cursor: pointer;
}

.appearance-note,
.appearance-error {
  margin: var(--ds-space-3) 0;
  font-size: var(--ds-fs-caption);
}

.appearance-note { color: var(--ds-muted); }
.appearance-error { color: var(--ds-danger); }
</style>
