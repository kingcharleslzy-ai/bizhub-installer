<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Checkbox, Password, TextInput } from 'frappe-ui'
import { useRouter, useRoute } from 'vue-router'
import { useI18n } from 'vue-i18n'
import { deskLoginReturn, safeLoginReturnPath } from '../loginRedirect'
import BosMark from '../components/BosMark.vue'
import UiButton from '../components/ui/UiButton.vue'
import { loginWithDeviceCode, loginWithErpnext } from '../stores/auth'
import { getNativeBridge } from '../erpnext/session'

const { t } = useI18n()

const SAVED_ACCOUNT_KEY = 'bizhub_saved_login_account'

function readSavedAccount() {
  try {
    return window.localStorage.getItem(SAVED_ACCOUNT_KEY)?.trim() || ''
  } catch {
    return ''
  }
}

function saveAccount(value: string) {
  try {
    if (value) window.localStorage.setItem(SAVED_ACCOUNT_KEY, value)
    else window.localStorage.removeItem(SAVED_ACCOUNT_KEY)
  } catch {
    // 浏览器禁用本机存储时仍然可以登录。
  }
}

const account = ref(readSavedAccount())
const password = ref('')
const rememberAccount = ref(true)
const accountField = ref<InstanceType<typeof TextInput> | null>(null)
const passwordField = ref<InstanceType<typeof Password> | null>(null)
const error = ref('')
const loading = ref(false)
const router = useRouter()
const route = useRoute()

// 一律用 ERPNext 账号登录（大屏电视也用它自己的只读账号）。
const returnPath = computed(() => safeLoginReturnPath(route.query.returnTo) || safeLoginReturnPath(route.redirectedFrom?.fullPath))

// 扫码登录（议题 #3990）：已登录手机出示的二维码就是本页网址带 device_key。打开本页不用码，点“确认登录”才用：
// 扫码软件、聊天软件常先替人打开一遍网址做检查或预览，码要是一打开就用掉，真人再开已作废。
const deviceKey = computed(() => (typeof route.query.device_key === 'string' ? route.query.device_key.trim() : ''))

async function handleDeviceLogin() {
  if (loading.value || !deviceKey.value) return
  loading.value = true
  error.value = ''
  try {
    await loginWithDeviceCode(deviceKey.value)
    await router.replace('/')
  } catch (e: any) {
    error.value = e?.message || '登录失败'
  } finally {
    loading.value = false
  }
}

// 手机 App 里：回到 App 自己的引导页重新扫码（议题 #4004）。平板可能没有键盘，会话过期、改了密码或码失效落到本页时，
// 没有这个入口就只剩输不了的密码框；App 的“切换企业”会清掉本机登录、回到引导页，那里有“扫描企业二维码”。
const canRescan = typeof getNativeBridge()?.switchWorkspace === 'function'
const rescanning = ref(false)

async function rescanInApp() {
  const switcher = getNativeBridge()?.switchWorkspace
  if (rescanning.value || typeof switcher !== 'function') return
  rescanning.value = true
  try {
    await switcher()
  } catch {
    error.value = '没能回到扫码页，请重开 App 再试'
  } finally {
    rescanning.value = false
  }
}

onMounted(() => {
  if (deviceKey.value) return
  if (account.value) passwordField.value?.focus()
  else accountField.value?.focus()
})

function setRememberAccount(value: boolean | 0 | 1) {
  rememberAccount.value = Boolean(value)
  if (!rememberAccount.value) saveAccount('')
}

async function handleLogin() {
  if (loading.value) return
  error.value = ''
  const loginAccount = account.value.trim()
  // 空提交用页面自己的中文提示（表单 novalidate，不出浏览器英文气泡），#1189。
  if (!loginAccount) {
    error.value = '请输入账号'
    return
  }
  if (!password.value.trim()) {
    error.value = '请输入密码'
    return
  }
  loading.value = true
  try {
    await loginWithErpnext(loginAccount, password.value)
    if (rememberAccount.value) saveAccount(loginAccount)
    password.value = ''
    const desk = deskLoginReturn(route.hash)
    if (desk) window.location.replace(desk)
    else await router.replace(returnPath.value || '/')
  } catch (e: any) {
    error.value = e.response?.data?.detail || e.message || '登录失败'
  } finally {
    loading.value = false
  }
}
</script>

<template>
  <main class="login-stage">
    <section v-if="deviceKey" class="login-panel" aria-labelledby="device-login-title">
      <BosMark class="login-mark" />
      <h1 id="device-login-title">{{ t('app.shell.brandName') }}</h1>
      <p v-if="t('app.shell.companyName')" class="login-company">{{ t('app.shell.companyName') }}</p>
      <p class="login-device-lead">扫码登录这台设备</p>
      <p v-if="error" id="login-error" class="login-error" role="alert">{{ error }}</p>
      <UiButton variant="primary" class="login-btn" :disabled="loading" @click="handleDeviceLogin">
        {{ loading ? '正在登录…' : '确认登录' }}
      </UiButton>
      <UiButton v-if="canRescan && error" variant="secondary" class="login-btn" :disabled="rescanning" @click="rescanInApp">
        重新扫码
      </UiButton>
    </section>
    <form v-else class="login-panel" novalidate @submit.prevent="handleLogin">
      <BosMark class="login-mark" />
      <h1>{{ t('app.shell.brandName') }}</h1>
      <p v-if="t('app.shell.companyName')" class="login-company">{{ t('app.shell.companyName') }}</p>
      <label class="login-label" for="login-account">账号</label>
      <TextInput
        id="login-account"
        ref="accountField"
        v-model="account"
        class="login-input"
        name="username"
        autocomplete="username"
        size="lg"
        variant="outline"
        placeholder="邮箱或用户名"
        :aria-describedby="error ? 'login-error' : undefined"
        required
      />
      <label class="login-label" for="login-password">密码</label>
      <Password
        id="login-password"
        ref="passwordField"
        v-model="password"
        class="login-input"
        size="lg"
        variant="outline"
        name="password"
        autocomplete="current-password"
        placeholder="输入密码"
        :aria-describedby="error ? 'login-error' : undefined"
        required
      />
      <Checkbox
        class="login-remember"
        label="记住账号"
        :model-value="rememberAccount"
        @update:model-value="setRememberAccount"
      />
      <p v-if="error" id="login-error" class="login-error" role="alert">{{ error }}</p>
      <UiButton variant="primary" type="submit" class="login-btn" :disabled="loading">
        {{ loading ? '正在登录…' : '进入工作台' }}
      </UiButton>
      <UiButton v-if="canRescan" variant="secondary" class="login-btn" :disabled="rescanning" @click="rescanInApp">
        扫码登录
      </UiButton>
      <p class="login-foot">登录即代表同意内部数据保密约定</p>
    </form>
  </main>
</template>

<style scoped>
.login-stage {
  display: grid;
  min-height: 100dvh;
  place-items: center;
  padding: 24px 16px;
  background: var(--ds-bg);
}

.login-panel {
  display: grid;
  width: min(340px, 100%);
  gap: 12px;
  padding: 32px 28px 24px;
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
  background: var(--ds-card);
  box-shadow: var(--ds-shadow-float);
  text-align: center;
  animation: login-rise var(--ds-motion-slide) var(--ds-ease-out) both;
}

@keyframes login-rise { from { opacity: 0; transform: translateY(12px); } }

.login-mark { width: 44px; height: auto; margin: 0 auto 4px; color: var(--ds-text); }
.login-mark :deep(.bos-mark__dot) { fill: var(--ds-beam); }

h1 { font-size: var(--ds-fs-title); font-weight: var(--ds-weight-strong); line-height: 1.2; }
.login-company { margin-top: -8px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.login-label { margin-top: 8px; color: var(--ds-muted); font-size: var(--ds-fs-tag); text-align: left; }

.login-input { text-align: left; }
.login-panel :deep(.login-input input:focus) {
  border-color: var(--ds-text);
  outline: none;
  box-shadow: none;
}
.login-remember { justify-self: start; }
.login-remember :deep(input) { accent-color: var(--ds-accent); }

.login-error {
  padding: 8px 10px;
  border-radius: var(--ds-radius);
  background: var(--ds-danger-bg);
  color: var(--ds-danger);
  font-size: var(--ds-fs-caption);
  text-align: left;
}

.login-btn { min-height: 40px; font-size: var(--ds-fs-body); }
.login-foot { color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.login-device-lead { margin-top: 8px; color: var(--ds-secondary); font-size: var(--ds-fs-body); }

@media (prefers-reduced-motion: reduce) { .login-panel { animation: none; } }
</style>
