<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { SettingsBody, SettingsHeader, SettingsRow, toast } from 'frappe-ui'
import { desktopDeskRole } from './settingsSurface'
import { canAccessPath } from '../../stores/auth'
import { downloadSupportBundleJson, downloadWorkbuddyPluginZip } from '../../api/bots'
import { deskSiteUrl } from '../../erpnext/documents'
import UiButton from '../ui/UiButton.vue'

defineProps<{ admin: boolean }>()
const router = useRouter()
type DeskLink = [label: string, slug: string]
type DeskCard = [DeskLink, ...DeskLink[]]
const finance: DeskCard[] = [
  [['批量收付款与预收对账', 'payment-reconciliation']],
  [['已核销收付款解绑记录', 'unreconcile-payment']],
  [['会计科目表与银行科目', 'account/view/tree']],
  [['会计期间管理', 'accounting-period']],
]
const management: DeskCard[] = [
  [['库存设置与库存冻结日', 'stock-settings']],
  [['单据打印格式设计器', 'print-format']],
  [['Excel 批量主档导入', 'data-import']],
  [['自定义栏位', 'customize-form'], ['角色权限', 'permission-manager'], ['版本审计', 'version']],
]
const cards = computed(() => desktopDeskRole() === 'System Manager' ? [...finance, ...management]
  : desktopDeskRole() === 'Accounts Manager' ? finance : [])
// 规则、开箱财务、模型设备这些低频配置都有现成页面，这里只给跳转入口，不另做一套表单（FINAL-PLAN 3.2）。
// 只列本构建登记了、本账号能开的页（开箱与财务只有独立商贸档案有）。
const shortcuts = computed(() => [
  { label: '规则地图', path: '/rules', query: {} },
  { label: '开箱与财务', path: '/opening', query: {} },
  { label: '智能助手设备间', path: '/agents', query: { agent: 'models' } },
].filter(({ path }) => {
  const target = router.resolve(path)
  return target.matched.length > 0 && target.name !== 'not-found' && canAccessPath(path)
}))
const copied = ref(false)
let copyTimer: number | undefined
const copyError = ref('')
const exportError = ref('')
const downloadingPlugin = ref(false)
const downloadingSupport = ref(false)
const webBuild = ref<{ version: string; time: string } | null>(null)
const loadingBuild = ref(true)

const deskUrl = (() => {
  try {
    const url = new URL(deskSiteUrl(), window.location.origin)
    return (url.protocol === 'https:' || url.protocol === 'http:') && !url.username && !url.password
      ? url.href
      : null
  } catch {
    return null
  }
})()

async function copyDeskUrl() {
  if (!deskUrl) return
  copyError.value = ''
  try {
    await navigator.clipboard.writeText(deskUrl)
    copied.value = true
    window.clearTimeout(copyTimer)
    copyTimer = window.setTimeout(() => { copied.value = false }, 2000)
  } catch {
    copyError.value = '没能复制，请直接选中网址复制。'
  }
}

async function loadWebBuild() {
  try {
    const response = await fetch('/app/version.json', { cache: 'no-store' })
    if (!response.ok) return
    const manifest = await response.json()
    const version = manifest?.git?.shortCommit || manifest?.git?.commit
    const buildTime = typeof manifest?.buildTime === 'string' ? Date.parse(manifest.buildTime) : NaN
    if (typeof version !== 'string' || !version.trim() || !Number.isFinite(buildTime)) return
    webBuild.value = {
      version,
      time: new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'short' }).format(buildTime),
    }
  } catch {
    // 本地开发或离线时可能没有发布版本文件。
  } finally {
    loadingBuild.value = false
  }
}

async function handleDownloadPlugin() {
  if (downloadingPlugin.value) return
  exportError.value = ''
  downloadingPlugin.value = true
  try {
    await downloadWorkbuddyPluginZip()
    toast.success('已开始下载通用外部助手插件包')
  } catch (error) {
    exportError.value = error instanceof Error ? error.message : '插件包下载失败，请稍后重试。'
  } finally {
    downloadingPlugin.value = false
  }
}

async function handleDownloadSupport() {
  if (downloadingSupport.value) return
  exportError.value = ''
  downloadingSupport.value = true
  try {
    await downloadSupportBundleJson()
    toast.success('已开始下载脱敏诊断包')
  } catch (error) {
    exportError.value = error instanceof Error ? error.message : '脱敏诊断包导出失败，请稍后重试。'
  } finally {
    downloadingSupport.value = false
  }
}

onBeforeUnmount(() => window.clearTimeout(copyTimer))

onMounted(() => {
  void loadWebBuild()
})
</script>

<template>
  <SettingsHeader class="settings-heading" title="系统连接与规则入口" />
  <SettingsBody class="settings-body">
    <template v-if="cards.length && deskUrl">
      <SettingsRow title="底层账本管理后台">
        <template #description><span class="desk-address">{{ deskUrl }}</span></template>
        <UiButton @click="copyDeskUrl">{{ copied ? '已复制' : '复制后台地址' }}</UiButton>
      </SettingsRow>
      <p v-if="copyError" class="connection-error" role="alert">{{ copyError }}</p>
      <div class="desk-links">
        <div v-for="card in cards" :key="card[0][1]" class="shortcut-links">
          <UiButton v-for="[label, slug] in card" :key="slug" :href="deskSiteUrl('/desk/' + slug)" target="_blank" rel="noopener">
            {{ label }}
          </UiButton>
        </div>
      </div>
    </template>
    <SettingsRow v-if="admin && shortcuts.length" title="规则与配置页面">
      <div class="shortcut-links">
        <UiButton v-for="item in shortcuts" :key="item.path" variant="secondary" @click="router.push({ path: item.path, query: item.query })">
          {{ item.label }}
        </UiButton>
      </div>
    </SettingsRow>
    <SettingsRow title="身份认证方式">统一账本身份认证</SettingsRow>
    <SettingsRow title="网页构建版本">{{ webBuild?.version || (loadingBuild ? '读取中…' : '暂时无法读取') }}</SettingsRow>
    <SettingsRow title="构建时间">{{ webBuild?.time || (loadingBuild ? '读取中…' : '暂时无法读取') }}</SettingsRow>
    <SettingsRow v-if="admin" title="外部助手插件包">
      <UiButton :disabled="downloadingPlugin" @click="handleDownloadPlugin">
        {{ downloadingPlugin ? '正在打包…' : '下载通用外部助手插件包（WorkBuddy）' }}
      </UiButton>
    </SettingsRow>
    <SettingsRow v-if="admin" title="脱敏故障诊断包">
      <UiButton :disabled="downloadingSupport" @click="handleDownloadSupport">
        {{ downloadingSupport ? '正在导出…' : '导出脱敏诊断包' }}
      </UiButton>
    </SettingsRow>
    <p v-if="exportError" class="connection-error" role="alert">{{ exportError }}</p>
  </SettingsBody>
</template>

<style scoped>
.desk-links {
  display: grid;
  gap: var(--ds-space-2);
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 280px), 1fr));
}
.desk-links > div {
  padding: var(--ds-space-3);
  border: 1px solid var(--ds-line);
  border-radius: var(--ds-radius-card);
}
.desk-address {
  display: block;
  overflow-wrap: anywhere;
}

.shortcut-links {
  display: flex;
  flex-wrap: wrap;
  gap: var(--ds-space-2);
}

.connection-error {
  margin: var(--ds-space-3) 0;
  color: var(--ds-danger);
  font-size: var(--ds-fs-caption);
}
</style>
