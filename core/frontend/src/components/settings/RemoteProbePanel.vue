<script setup lang="ts">
// 遥控器与麦克风检测（电视实测用）：按遥控器的每个键，看网页收到的键名、按下和松开；
// 开麦后列出这台设备的麦克风，说话时看音量条动不动。只在本页内看，什么也不上传、不保存。
// 收在“界面与本机设备”底部的折叠区里（事项 #241）；点“开始按键测试”才接管按键，停止或离开即还给全站快捷键。
import { onBeforeUnmount, onMounted, ref } from 'vue'
import { SettingsRow } from 'frappe-ui'
import UiButton from '../ui/UiButton.vue'
import { TV_SHELL_DOWNLOAD } from '@bizhub-desktop-profile/routes'
import { tvShellBridge } from '@/voiceCapture'

type KeyRow = { id: number; kind: '按下' | '松开'; key: string; code: string; keyCode: number; repeat: boolean; heldMs: number | null; at: string }

const keys = ref<KeyRow[]>([])
const capturing = ref(false)
const pressedAt = new Map<string, number>()
let nextId = 0
const devices = ref<Array<{ id: string; label: string }>>([])
const deviceId = ref('')
const level = ref(0)
const micState = ref<'idle' | 'starting' | 'on'>('idle')
const micMessage = ref('')
const peak = ref(0)
let stream: MediaStream | null = null
let context: AudioContext | null = null
let frame = 0
const userAgent = navigator.userAgent
// 在电视小应用里：显示系统语音识别能不能用。
const shell = tvShellBridge()
const shellStatus = () => shell ? `语音桥：${shell.remoteMicStatus?.() ?? '小应用版本太旧'} · 系统识别：${shell.speechStatus()}` : ''
const remoteStatus = ref(shellStatus())
let remoteTimer = 0
const secure = window.isSecureContext

function clock() {
  return new Date().toLocaleTimeString('zh-CN', { hourCycle: 'h23' })
}

// 抢在全站按键之前收（捕获阶段），收完不再往下传：在这一页按语音键、F5 不会开总监、不会刷新页面。
function onKey(event: KeyboardEvent) {
  const down = event.type === 'keydown'
  const id = `${event.key}|${event.code}|${event.keyCode}`
  let heldMs: number | null = null
  if (down && !event.repeat) pressedAt.set(id, performance.now())
  if (!down && pressedAt.has(id)) {
    heldMs = Math.round(performance.now() - pressedAt.get(id)!)
    pressedAt.delete(id)
  }
  if (!(down && event.repeat)) {
    const row: KeyRow = { id: nextId++, kind: down ? '按下' : '松开', key: event.key || '（空）', code: event.code || '（空）',
      keyCode: event.keyCode, repeat: event.repeat, heldMs, at: clock() }
    keys.value = [row, ...keys.value].slice(0, 20)
  }
  if (event.key !== 'Tab') event.preventDefault()
  event.stopImmediatePropagation()
}

async function listDevices() {
  try {
    const all = await navigator.mediaDevices.enumerateDevices()
    devices.value = all.filter((device) => device.kind === 'audioinput')
      .map((device, index) => ({ id: device.deviceId, label: device.label || `麦克风 ${index + 1}` }))
  } catch {
    devices.value = []
  }
}

function stopMic() {
  if (frame) cancelAnimationFrame(frame)
  frame = 0
  stream?.getTracks().forEach((track) => track.stop())
  stream = null
  void context?.close().catch(() => undefined)
  context = null
  level.value = 0
  micState.value = 'idle'
}

async function startMic() {
  stopMic()
  micMessage.value = ''
  peak.value = 0
  if (!secure || !navigator.mediaDevices?.getUserMedia) {
    micMessage.value = '这个浏览器不让网页用麦克风（不是安全连接或不支持）'
    return
  }
  micState.value = 'starting'
  try {
    context = new AudioContext()
    stream = await navigator.mediaDevices.getUserMedia({ audio: deviceId.value ? { deviceId: { exact: deviceId.value } } : true })
  } catch (error) {
    stopMic()
    micMessage.value = `开麦失败：${(error as { name?: string })?.name || '未知原因'}`
    await listDevices()
    return
  }
  await listDevices()
  const track = stream.getAudioTracks()[0]
  micMessage.value = `正在用：${track?.label || '默认麦克风'}`
  const analyser = context.createAnalyser()
  analyser.fftSize = 1024
  context.createMediaStreamSource(stream).connect(analyser)
  const samples = new Float32Array(analyser.fftSize)
  micState.value = 'on'
  const tick = () => {
    analyser.getFloatTimeDomainData(samples)
    let sum = 0
    for (const value of samples) sum += value * value
    level.value = Math.min(1, Math.sqrt(sum / samples.length) * 6)
    peak.value = Math.max(peak.value, level.value)
    frame = requestAnimationFrame(tick)
  }
  tick()
}

function startKeys() {
  if (capturing.value) return
  window.addEventListener('keydown', onKey, { capture: true })
  window.addEventListener('keyup', onKey, { capture: true })
  capturing.value = true
}

function stopKeys() {
  window.removeEventListener('keydown', onKey, { capture: true })
  window.removeEventListener('keyup', onKey, { capture: true })
  pressedAt.clear()
  capturing.value = false
}

onMounted(() => {
  if (navigator.mediaDevices) void listDevices()
})
onMounted(() => {
  if (shell) remoteTimer = window.setInterval(() => { remoteStatus.value = shellStatus() }, 1000)
})
onBeforeUnmount(() => {
  if (remoteTimer) window.clearInterval(remoteTimer)
  stopKeys()
  stopMic()
})
</script>

<template>
  <div class="probe">
    <SettingsRow
      v-if="TV_SHELL_DOWNLOAD"
      title="电视大屏小应用"
      :description="`版本 ${TV_SHELL_DOWNLOAD.version}。开机全屏打开大屏；按住遥控器语音键说话，由电视自带的语音识别来听。建议用电视上的谷歌浏览器点下载，下载完点开安装；提示不允许安装未知应用就按提示允许一次。`"
    >
      <a class="probe__download" :href="TV_SHELL_DOWNLOAD.url" :download="`bizhub-tv-${TV_SHELL_DOWNLOAD.version}.apk`">下载安装包</a>
    </SettingsRow>
    <SettingsRow v-if="shell" title="电视遥控器语音" :description="remoteStatus" />
    <SettingsRow title="浏览器" :description="`${secure ? '安全连接' : '不是安全连接'} · ${userAgent}`" />
    <SettingsRow title="麦克风" :description="micMessage || (devices.length ? `找到 ${devices.length} 个` : '还没查到（开麦后才显示名字）')">
      <select v-if="devices.length > 1" v-model="deviceId" class="probe__select" aria-label="选麦克风">
        <option value="">默认</option>
        <option v-for="device in devices" :key="device.id" :value="device.id">{{ device.label }}</option>
      </select>
      <UiButton v-if="micState === 'idle'" @click="startMic">开麦</UiButton>
      <UiButton v-else @click="stopMic">关麦</UiButton>
    </SettingsRow>
    <div v-if="micState === 'on'" class="probe__meter" role="meter" :aria-valuenow="Math.round(level * 100)" aria-valuemin="0" aria-valuemax="100">
      <span :style="{ transform: `scaleX(${level})` }" />
      <b>最大 {{ Math.round(peak * 100) }}</b>
    </div>
    <ul v-if="devices.length" class="probe__devices">
      <li v-for="device in devices" :key="device.id">{{ device.label }}</li>
    </ul>
    <SettingsRow title="按键（最近 20 下）" :description="capturing ? '正在接管按键，按停止后还原快捷键' : ''">
      <UiButton v-if="!capturing" @click="startKeys">开始按键测试</UiButton>
      <UiButton v-else @click="stopKeys">停止</UiButton>
    </SettingsRow>
    <p v-if="capturing && !keys.length" class="probe__hint">还没收到按键。</p>
    <table v-if="keys.length" class="probe__keys">
      <thead><tr><th>时间</th><th>动作</th><th>键名</th><th>键位</th><th>键码</th><th>按了多久</th></tr></thead>
      <tbody>
        <tr v-for="row in keys" :key="row.id">
          <td>{{ row.at }}</td><td>{{ row.kind }}</td><td>{{ row.key }}</td><td>{{ row.code }}</td><td>{{ row.keyCode }}</td>
          <td>{{ row.heldMs === null ? '' : `${row.heldMs} 毫秒` }}</td>
        </tr>
      </tbody>
    </table>
  </div>
</template>

<style scoped>
.probe { display: grid; gap: var(--ds-space-3); }
.probe__hint { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.probe__select { max-width: 260px; }
.probe__download { display: inline-flex; align-items: center; height: 32px; padding: 0 14px; border-radius: var(--ds-radius); background: var(--ds-accent); color: var(--ds-accent-contrast); font-size: var(--ds-fs-caption); text-decoration: none; white-space: nowrap; }
.probe__meter { position: relative; height: 18px; overflow: hidden; border-radius: 9px; background: var(--ds-card-soft); }
.probe__meter span { position: absolute; inset: 0; transform-origin: left center; background: var(--ds-accent); }
.probe__meter b { position: absolute; right: 8px; top: 0; font-size: 12px; line-height: 18px; }
.probe__devices { margin: 0; padding-left: 18px; font-size: var(--ds-fs-caption); }
.probe__keys { width: 100%; border-collapse: collapse; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.probe__keys th, .probe__keys td { padding: 4px 8px; border-bottom: 1px solid var(--ds-line); text-align: left; }
</style>
