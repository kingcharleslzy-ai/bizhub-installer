<script setup lang="ts">
import { computed, inject, ref, type Ref } from 'vue'
import { Bell, ChevronLeft } from '@lucide/vue'
import { PageHeaderBase, Switch } from 'frappe-ui'
import { useMobileBoard } from './mobileRead'
import MobileDeviceLogin from '@/components/mobile/MobileDeviceLogin.vue'
import MobileSheet from '@/components/mobile/MobileSheet.vue'
import OwnPasswordForm from '@/components/settings/OwnPasswordForm.vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTabs from '@/components/ui/UiTabs.vue'
import { FONT_SIZE_OPTIONS, useClientPreferences, type ClientFontSize } from '@/composables/useClientPreferences'
import { settingsShellKey } from '@/composables/settingsShell'
import { erpnextBoot, getNativeBridge } from '@/erpnext/session'
import { isPwaStandalone, requestPwaInstall } from '@/pwaUpdate'
import { canAccessPath, getCurrentAccountName, selfPasswordChangeAllowed } from '@/stores/auth'

const props = defineProps<{ title: string; readAt?: string; readFailed?: boolean; mark?: boolean; back?: boolean; runs?: number; inRuns?: boolean }>()
const emit = defineEmits<{ refresh: []; back: []; toggleRuns: [] }>()

const { board, ready, asks, readAll } = useMobileBoard()
const reduced = inject<Ref<boolean>>('mobile-reduced')!
const showBell = computed(() => (!props.back || props.runs != null) && canAccessPath('/mobile/todo') && board.value)
const askCount = computed(() => asks.value.length)
function refresh() {
  emit('refresh')
  if (board.value && !props.back) void readAll()
}

const shell = inject(settingsShellKey, null)
const { preferences, setPreference } = useClientPreferences()
const themeOptions = [
  { key: 'light', label: '浅色' },
  { key: 'dark', label: '深色' },
  { key: 'system', label: '跟随系统' },
]
const fontSizeOptions = [...FONT_SIZE_OPTIONS]
const accountOpen = ref(false)
const accountName = ref(getCurrentAccountName())
const accountId = computed(() => erpnextBoot.value?.user || '')
const companyName = computed(() => erpnextBoot.value?.default_company?.trim() || '')
const initial = computed(() => accountName.value.trim().slice(0, 1) || '我')
const installed = ref(false)
const isNativeApp = ref(Boolean(getNativeBridge()))
const canSwitchWorkspace = ref(typeof getNativeBridge()?.switchWorkspace === 'function')
const installGuide = ref(false)
const installing = ref(false)
const switchingWorkspace = ref(false)
const leaving = ref(false)

// 通用 BizHub BOS 手机 App 的动态最新安装入口（所有者 12-09 给出）：苹果走 TestFlight 公开链接，
// 安卓走官网固定 302 跳转入口，永久指向最新安装包。各企业装的是同一个通用 App，登录后再连到自己企业，
// 所以链接属于通用平台，不放企业配置。只在对应系统的手机/平板浏览器里显示：已经在 App 里就不用再装。
const IOS_APP_INSTALL_URL = 'https://testflight.apple.com/join/7tQy4Bgr'
const ANDROID_APP_INSTALL_URL = 'https://qilinshuzhi.com/bizhub/download/android'
// iPadOS 13 起 Safari 默认报成 Mac，用“Mac + 触屏”认出 iPad。
const isIosBrowser = typeof navigator !== 'undefined'
  && (/iPhone|iPad|iPod/.test(navigator.userAgent) || (navigator.platform === 'MacIntel' && navigator.maxTouchPoints > 1))
const isAndroidBrowser = typeof navigator !== 'undefined' && /Android/.test(navigator.userAgent)
// 手机、平板浏览器（苹果、安卓）才给“在本机 App 中登录”：电脑上没装这个 App。
const isPhoneBrowser = isIosBrowser || isAndroidBrowser

function openAccount() {
  accountName.value = getCurrentAccountName()
  installed.value = isPwaStandalone()
  const bridge = getNativeBridge()
  isNativeApp.value = Boolean(bridge)
  canSwitchWorkspace.value = typeof bridge?.switchWorkspace === 'function'
  accountOpen.value = true
}

async function switchWorkspace() {
  const switcher = getNativeBridge()?.switchWorkspace
  if (switchingWorkspace.value || typeof switcher !== 'function') return
  switchingWorkspace.value = true
  try {
    await switcher()
    accountOpen.value = false
  } finally {
    switchingWorkspace.value = false
  }
}

async function install() {
  if (installing.value) return
  installing.value = true
  try {
    const result = await requestPwaInstall()
    if (result === 'unavailable') installGuide.value = true
    if (result === 'installed' || result === 'accepted') installed.value = true
  } finally {
    installing.value = false
  }
}

function openIosAppInstall() {
  window.location.href = IOS_APP_INSTALL_URL
}

function openAndroidAppInstall() {
  window.location.href = ANDROID_APP_INSTALL_URL
}

async function leave() {
  if (leaving.value || !shell) return
  leaving.value = true
  try {
    await shell.logout()
  } finally {
    leaving.value = false
  }
}
</script>

<template>
  <PageHeaderBase class="m-header">
    <div class="m-head">
      <button v-if="back" type="button" class="m-head__icon" aria-label="返回" @click="emit('back')">
        <ChevronLeft :size="24" aria-hidden="true" />
      </button>
      <button v-else type="button" class="m-head__icon m-head__acct" aria-label="账号与设置" aria-haspopup="dialog" @click="openAccount"><span>{{ initial }}</span></button>
      <h1>{{ title }}</h1>
      <span v-if="mark && companyName" class="m-head__company">{{ companyName }}</span>
      <div class="m-head__end">
        <button v-if="readFailed" type="button" class="m-head__fresh m-head__fresh--failed"
          :aria-label="readAt ? `这次没读到，上次读到 ${readAt}，再读一遍` : '这次没读到，再读一遍'" @click="refresh">{{ readAt ? `${readAt} · 没读到` : '没读到' }}</button>
        <button v-else-if="readAt" type="button" class="m-head__fresh" :aria-label="`${readAt} 读到，再读一遍`" @click="refresh">{{ readAt }}</button>
        <div v-if="runs != null || showBell" class="m-head__group m-glass">
          <button v-if="runs != null" type="button" class="m-head__runs" :aria-pressed="inRuns" @click="emit('toggleRuns')">
            {{ inRuns ? '对话' : '在办' }}<span v-if="runs && !inRuns"> {{ runs }}</span>
          </button>
          <RouterLink v-if="showBell" class="m-head__icon" to="/mobile/todo" :aria-label="!ready ? '待办，待同步' : askCount ? '待办，' + askCount + ' 件等你回复' : '待办'">
            <Bell :size="22" aria-hidden="true" />
            <span v-if="askCount" class="m-head__badge" aria-hidden="true">{{ askCount > 99 ? '99+' : askCount }}</span>
            <span v-else-if="!ready" class="m-head__sync">待同步</span>
          </RouterLink>
        </div>
      </div>
    </div>
    <slot />
  </PageHeaderBase>

  <MobileSheet v-model:open="accountOpen" title="账号与设置">
    <section class="m-acct__who" aria-label="当前账号">
      <span class="m-acct__avatar" aria-hidden="true">{{ initial }}</span>
      <div class="m-acct__name">
        <strong>{{ accountName || '当前账号' }}</strong>
        <span v-if="companyName" class="m-acct__company">{{ companyName }}</span>
        <small v-if="accountId && accountId !== accountName">{{ accountId }}</small>
      </div>
    </section>

    <section v-if="isNativeApp && canSwitchWorkspace" class="m-acct__row">
      <h4>企业工作区</h4>
      <UiButton variant="secondary" class="m-acct__btn" :disabled="switchingWorkspace" @click="switchWorkspace">
        {{ switchingWorkspace ? '正在切换…' : '切换企业工作区' }}
      </UiButton>
    </section>

    <MobileDeviceLogin :active="accountOpen" :open-in-app="isPhoneBrowser && !isNativeApp" />

    <!-- 本人改密码：后端核过没挂接口钥匙、不是程序号和电视共用号才出现（事项 #241）。 -->
    <details v-if="selfPasswordChangeAllowed" class="m-acct__row m-acct__fold">
      <summary><h4>修改我的密码</h4></summary>
      <OwnPasswordForm />
    </details>

    <section class="m-acct__row">
      <h4>外观显示</h4>
      <label class="m-head__setting">降低透明度<Switch v-model="reduced" aria-label="降低透明度" /></label>
      <UiTabs
        aria-label="外观显示"
        :tabs="themeOptions"
        :model-value="preferences.theme"
        @update:model-value="value => setPreference({ theme: value as BizHubDesktopPreferences['theme'] })"
      />
    </section>

    <section class="m-acct__row">
      <h4>字体大小</h4>
      <UiTabs
        aria-label="字体大小"
        :tabs="fontSizeOptions"
        :model-value="preferences.fontSize || 'md'"
        @update:model-value="value => setPreference({ fontSize: value as ClientFontSize })"
      />
    </section>

    <section v-if="isIosBrowser && !isNativeApp" class="m-acct__row">
      <h4>安装苹果 App</h4>
      <UiButton class="m-acct__btn" @click="openIosAppInstall">用 TestFlight 安装</UiButton>
    </section>

    <section v-if="isAndroidBrowser && !isNativeApp" class="m-acct__row">
      <h4>安装安卓 App</h4>
      <p class="m-acct__note">下载最新安卓安装包，装好后自动检查更新，语音输入更顺手。</p>
      <UiButton class="m-acct__btn" @click="openAndroidAppInstall">下载最新安卓版</UiButton>
    </section>

    <section v-if="!installed && !isNativeApp" class="m-acct__row">
      <h4>安装到手机桌面</h4>
      <p class="m-acct__note">装好后从桌面图标打开，全屏使用，没有地址栏。</p>
      <UiButton class="m-acct__btn" :disabled="installing" @click="install">{{ installing ? '正在打开…' : '安装到桌面' }}</UiButton>
      <p v-if="installGuide" class="m-acct__guide" role="status">
        这个浏览器不能直接安装。苹果手机点浏览器底部分享，选“添加到主屏幕”；安卓与鸿蒙手机建议用微软浏览器打开本页，点菜单里的“安装应用”，即可全屏无地址栏使用。
      </p>
    </section>

    <template #footer>
      <UiButton class="m-acct__btn" :disabled="leaving || !shell" @click="leave">{{ leaving ? '正在退出…' : '退出登录，换个账号' }}</UiButton>
    </template>
  </MobileSheet>
</template>

<style scoped>
:global(.mobile-surface .m-header) { position: relative; z-index: 20; padding: 10px max(16px, env(safe-area-inset-right)) 10px max(16px, env(safe-area-inset-left)); }
.m-head, .m-head__end, .m-head__group, .m-head__setting { display: flex; align-items: center; gap: 8px; }
.m-head { flex-wrap: wrap; min-height: 48px; gap: 6px; }
.m-head h1 { margin: 0; color: var(--m-title); font-size: calc(2.125rem * var(--ds-font-scale)); font-weight: 700; line-height: 1.2; letter-spacing: 0; }
.m-folded .m-head h1 { font-size: calc(1.375rem * var(--ds-font-scale)); line-height: 1.27; }
.m-head__company { flex: 1 1 0; min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-size: var(--ds-fs-caption); color: var(--ds-muted); }
.m-head__end { margin-left: auto; }
.m-head__group { gap: 0; }
.m-head__fresh, .m-head__runs, .m-head__icon { min-height: 44px; color: var(--ds-text); cursor: pointer; }
.m-head__fresh { min-width: 44px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-head__fresh--failed { color: var(--m-overdue, var(--ds-warn)); }
.m-head__runs { padding-inline: 14px; font-size: var(--ds-fs-body); font-weight: 500; }
.m-head__runs + a::before { content: ''; position: absolute; left: 0; height: 18px; width: 1px; background: var(--ds-line-strong); }
.m-head__icon { position: relative; display: grid; place-items: center; width: 44px; text-decoration: none; }
.m-head__acct { margin-left: -5px; }
.m-head__acct span { display: grid; place-items: center; min-width: 34px; min-height: 34px; padding: 0 4px; border-radius: 999px; background: var(--ds-line); font-size: var(--ds-fs-body); font-weight: 600; }
.m-head__badge, .m-head__sync { position: absolute; top: -3px; right: -4px; min-width: 20px; min-height: 20px; padding: 1px 4px; border-radius: 12px; background: var(--m-badge); color: var(--m-badge-ink); font-size: var(--ds-fs-tag); font-weight: 600; line-height: 1.25; text-align: center; }
.m-head__sync { top: auto; bottom: -4px; background: var(--ds-card); color: var(--ds-muted); white-space: nowrap; }
.m-head__setting { min-height: 44px; justify-content: space-between; }
.m-acct__who { display: flex; align-items: center; gap: var(--ds-space-3); padding-bottom: var(--ds-space-4); border-bottom: 1px solid var(--ds-line); }
.m-acct__avatar { display: grid; flex: none; place-items: center; width: 44px; height: 44px; border-radius: 50%; background: var(--ds-accent); color: var(--ds-accent-contrast); font-size: var(--ds-fs-card); font-weight: var(--ds-weight-strong); }
.m-acct__name { display: flex; flex-direction: column; gap: 2px; min-width: 0; }
.m-acct__name strong { overflow: hidden; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-strong); line-height: 1.3; text-overflow: ellipsis; white-space: nowrap; }
.m-acct__company { overflow: hidden; color: var(--ds-secondary); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.m-acct__name small { overflow: hidden; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-overflow: ellipsis; white-space: nowrap; }
.m-acct__row { display: flex; flex-direction: column; gap: var(--ds-space-2); }
.m-acct__fold > summary { display: flex; align-items: center; min-height: 44px; cursor: pointer; list-style: none; }
.m-acct__fold > summary::after { content: '›'; margin-left: auto; color: var(--ds-muted); transition: transform var(--ds-motion-fast, 0.15s); }
.m-acct__fold[open] > summary::after { transform: rotate(90deg); }
.m-acct__row h4 { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.m-acct__note, .m-acct__guide { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); line-height: 1.5; }
.m-acct__guide { padding: var(--ds-space-2) var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); color: var(--ds-secondary); }
.m-acct__btn { width: 100%; min-height: 46px; font-size: var(--ds-fs-body); }
</style>
