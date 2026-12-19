<script setup lang="ts">
// 账号卡里的“扫码登录别的设备”：点了才出码（出码这一下就是在已登录这端确认），平板用系统扫一扫或 App 扫码即以同一账号登录。
// 码和登录都是 ERPNext 自带的一次性登录码（后端 bizhub_erp.api.device_login_qr，议题 #3990）：两分钟内有效、扫过一次就作废；
// 收起、关掉账号卡或离开页面时立刻作废没用过的那张，只在手机屏幕上亮着的那两分钟里能用。
import { onBeforeUnmount, ref, watch } from 'vue'
import { call } from 'frappe-ui'
import UiButton from '@/components/ui/UiButton.vue'

// 同一部手机上的 App 扫不了自己屏幕上的码：手机浏览器里另给“在本机 App 中登录”，出同一张一次性码，
// 经 App 登记的自定义网址 bizhubbos://login 交给 App，App 照扫到这张码一样打开确认页（所有者 12-09）。
const props = defineProps<{ active: boolean; openInApp?: boolean }>()

const image = ref('')
const appLoading = ref(false)
const left = ref(0)
const loading = ref(false)
const failed = ref('')
let timer: number | null = null

function stopTimer() {
  if (timer !== null) window.clearInterval(timer)
  timer = null
}

async function show() {
  if (loading.value) return
  loading.value = true
  failed.value = ''
  try {
    const reply = await call('bizhub_erp.api.device_login_qr') as { svg: string; expires_in: number }
    image.value = `data:image/svg+xml;base64,${reply.svg}`
    left.value = reply.expires_in
    stopTimer()
    timer = window.setInterval(() => {
      left.value -= 1
      if (left.value <= 0) stopTimer()
    }, 1000)
  } catch {
    failed.value = '没出成，稍后再试'
  } finally {
    loading.value = false
  }
}

async function loginInApp() {
  if (appLoading.value) return
  appLoading.value = true
  failed.value = ''
  try {
    const reply = await call('bizhub_erp.api.device_login_qr') as { url: string }
    window.location.href = `bizhubbos://login?link=${encodeURIComponent(reply.url)}`
  } catch {
    failed.value = '没出成，稍后再试'
  } finally {
    appLoading.value = false
  }
}

function hide() {
  const hadCode = Boolean(image.value) && left.value > 0
  stopTimer()
  image.value = ''
  left.value = 0
  if (hadCode) void call('bizhub_erp.api.revoke_device_login_qr').catch(() => undefined)
}

const clock = () => `${Math.floor(left.value / 60)}:${String(left.value % 60).padStart(2, '0')}`

watch(() => props.active, (active) => { if (!active) hide() })
onBeforeUnmount(hide)
</script>

<template>
  <section class="m-acct__row">
    <h4>扫码登录别的设备</h4>
    <template v-if="image">
      <img class="m-qr__code" :class="{ 'm-qr__code--dead': left <= 0 }" :src="image" alt="登录二维码" />
      <p class="m-qr__state" role="status">{{ left > 0 ? `${clock()} 内有效，扫过即作废` : '已过期' }}</p>
      <UiButton variant="secondary" class="m-acct__btn" :disabled="loading" @click="show">换一张</UiButton>
      <UiButton variant="secondary" class="m-acct__btn" @click="hide">收起</UiButton>
    </template>
    <UiButton v-else variant="secondary" class="m-acct__btn" :disabled="loading" @click="show">{{ loading ? '正在出码…' : '出示登录二维码' }}</UiButton>
    <UiButton v-if="openInApp" variant="secondary" class="m-acct__btn" :disabled="appLoading" @click="loginInApp">{{ appLoading ? '正在打开…' : '在本机 App 中登录' }}</UiButton>
    <p v-if="failed" class="m-qr__state" role="alert">{{ failed }}</p>
  </section>
</template>

<style scoped>
.m-acct__row { display: flex; flex-direction: column; gap: var(--ds-space-2); }
.m-acct__row h4 { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.m-acct__btn { width: 100%; min-height: 46px; font-size: var(--ds-fs-body); }
.m-qr__code { align-self: center; width: min(72vw, 280px); aspect-ratio: 1; border-radius: var(--ds-radius); background: #eee; image-rendering: pixelated; }
.m-qr__code--dead { opacity: 0.25; }
.m-qr__state { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); text-align: center; }
</style>
