<script setup lang="ts">
// 本公司配置（三方合议 12-12 第 4.4 节）：存在本公司私有便笺里，只经“预演 → 本人采用 → 回读”改。
// 这里两条路：从通用岗位模板复制一个岗位；或打开 WorkBuddy 起草的链接（地址 #draft= 带草稿，?base= 带起草时的摘要）。
// 工具只能是模板 ∩ 站点启用 ∩ 本人权限，服务端校验；页面只显示，不替服务端判断。
// 采用前可拿同类已办旧单只读试跑：不改模型所见就用存下的读数核；改了说明要先看预计请求数、点头才真重读，什么都不写。
import { computed, onMounted, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { toast } from 'frappe-ui'
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import {
  adoptCompanySettings, getAgentTeamTemplates, getCompanySettings, previewCompanySettings, trialRunCompanySettings,
  type CompanySettingsConfig, type CompanySettingsPreview, type CompanySettingsSummary, type RoleTemplate, type TrialRunResult,
} from '@/api'

const route = useRoute()
const router = useRouter()
const current = ref<{ digest: string; summary: CompanySettingsSummary; config?: CompanySettingsConfig } | null>(null)
const templates = ref<RoleTemplate[]>([])
const failed = ref('')

function errorText(error: any, fallback: string) {
  return error?.response?.data?.detail?.message || error?.response?.data?.detail || error?.message || fallback
}
async function load() {
  try {
    const [settings, list] = await Promise.all([getCompanySettings(), getAgentTeamTemplates()])
    current.value = settings
    templates.value = list.templates
    failed.value = ''
  } catch (error) {
    failed.value = errorText(error, '没读到')
  }
}

// 草稿：WorkBuddy 给的链接把整份配置放在 # 后面（不进服务器日志）。
function draftFromLink(): CompanySettingsConfig | null {
  const token = /(?:^|[#&])draft=([A-Za-z0-9_-]+=*)/.exec(window.location.hash)?.[1]
  if (!token) return null
  try {
    const binary = atob(token.replace(/-/g, '+').replace(/_/g, '/'))
    const text = new TextDecoder().decode(Uint8Array.from(binary, (char) => char.charCodeAt(0)))
    const parsed = JSON.parse(text)
    return parsed && typeof parsed === 'object' && !Array.isArray(parsed) ? parsed : null
  } catch {
    return null
  }
}
const fromLink = ref(false)

// 复制岗位
const pickedTemplate = ref('')
const newLabel = ref('')
const template = computed(() => templates.value.find((item) => item.template === pickedTemplate.value) || null)

// 预演 → 采用
const pending = ref<{ config: CompanySettingsConfig; base: string; preview: CompanySettingsPreview | null } | null>(null)
const reason = ref('')
const busy = ref(false)
const problem = ref('')
async function runPreview(config: CompanySettingsConfig, base: string) {
  busy.value = true
  problem.value = ''
  try {
    pending.value = { config, base, preview: await previewCompanySettings({ config, expected_digest: base }) }
  } catch (error) {
    pending.value = null
    problem.value = errorText(error, '预演没过')
  } finally {
    busy.value = false
  }
}
function copyRole() {
  const base = current.value
  if (!base?.config || !template.value || !newLabel.value.trim()) return
  const roles = [...(base.config.roles || []), { template: template.value.template, label: newLabel.value.trim() }]
  void runPreview({ ...base.config, company: base.config.company || base.summary.company || undefined, roles }, base.digest)
}
async function adopt() {
  const draft = pending.value
  if (!draft?.preview || !reason.value.trim() || busy.value) return
  busy.value = true
  try {
    const saved = await adoptCompanySettings({
      config: draft.preview.config, expected_digest: draft.base, preview_hash: draft.preview.preview_hash, reason: reason.value.trim(),
    })
    if (saved.status === 'adopted') toast.success('已采用并回读')
    else toast.error(saved.message || '配置已保存，但经办记录没记上')
    pending.value = null
    reason.value = ''
    newLabel.value = ''
    if (fromLink.value) {
      fromLink.value = false
      void router.replace({ query: { ...route.query, settings: undefined, base: undefined }, hash: '' })
    }
    await load()
  } catch (error) {
    problem.value = errorText(error, '没采用上，请重新预演')
    pending.value = null
  } finally {
    busy.value = false
  }
}

// 只读试跑
const trialIds = ref('')
const trialInstructions = ref('')
const trial = ref<TrialRunResult | null>(null)
const trialAsked = ref('')
const trialIdList = computed(() => trialIds.value.split(/[\s,，、]+/).map(Number).filter((id) => Number.isInteger(id) && id > 0).slice(0, 5))
const trialInput = computed(() => JSON.stringify([trialIdList.value, trialInstructions.value.trim()]))
// 报了额度之后又改了消息号或说明：旧的点头作废，要重新试跑看额度。
const costStale = computed(() => trial.value?.status === 'needs_cost_confirmation' && trialAsked.value !== trialInput.value)
async function runTrial(confirm = false) {
  if (!trialIdList.value.length || busy.value) return
  const estimated = trial.value
  if (confirm && (costStale.value || !estimated?.confirm_token || !estimated.messages?.length)) return
  busy.value = true
  try {
    // 点头时照报额度那一批原样送回（不再另抽同群新件），服务端用指纹核同一批、同一段说明。
    trial.value = confirm && estimated
      ? await trialRunCompanySettings({ message_ids: estimated.messages || [], instructions: trialInstructions.value.trim(), confirm_token: estimated.confirm_token, sample: 0 })
      : await trialRunCompanySettings({ message_ids: trialIdList.value, instructions: trialInstructions.value.trim() })
    trialAsked.value = trialInput.value
  } catch (error) {
    toast.error(errorText(error, '试跑没做成'))
  } finally {
    busy.value = false
  }
}
const fieldName: Record<string, string> = {
  roles: '岗位', channel_bindings: '渠道绑定', enabled_features: '启用功能', defaults: '默认值',
  model_route_refs: '模型路由', industry: '行业', approval_ref: '审批待办', company: '公司', schema: '版本',
}
function brief(value: unknown) {
  if (value == null) return '无'
  if (Array.isArray(value)) {
    return value.length ? value.map((row) => (row && typeof row === 'object' && 'label' in row ? String((row as { label: unknown }).label) : JSON.stringify(row))).join('、') : '无'
  }
  return typeof value === 'object' ? JSON.stringify(value) : String(value)
}

// 确认卡上逐个岗位写清新增、删掉或改了什么：工具、工作说明、知识都摆出来，本人看清再采用。
type RoleRow = { label?: string; template?: string; allowed_actions?: string[]; instructions?: string; knowledge_refs?: string[] }
const toolLabel = computed(() => new Map(templates.value.flatMap((item) => item.tools.map((tool) => [tool.name, tool.label] as [string, string]))))
function roleChanges(before: unknown, after: unknown) {
  const list = (value: unknown) => (Array.isArray(value) ? value as RoleRow[] : [])
  const old = new Map(list(before).map((role) => [String(role.label), role]))
  const fresh = new Map(list(after).map((role) => [String(role.label), role]))
  const tools = (role: RoleRow) => (role.allowed_actions || []).map((name) => toolLabel.value.get(name) || name).join('、') || '不用工具'
  const rows: Array<{ label: string; state: string; tools?: string; instructions?: string; knowledge?: string }> = []
  for (const [label, role] of fresh) {
    const was = old.get(label)
    if (JSON.stringify(was) === JSON.stringify(role)) continue
    rows.push({
      label, state: was ? '改了' : '新增', tools: tools(role),
      instructions: !was || was.instructions !== role.instructions ? role.instructions || '无' : undefined,
      knowledge: !was || JSON.stringify(was.knowledge_refs) !== JSON.stringify(role.knowledge_refs) ? (role.knowledge_refs || []).join('、') || '无' : undefined,
    })
  }
  for (const label of old.keys()) if (!fresh.has(label)) rows.push({ label, state: '删掉' })
  return rows
}

onMounted(async () => {
  await load()
  const draft = draftFromLink()
  const base = String(route.query.base || '')
  // 链接里只有起草的那几栏：合进现在这份再预演（起草时的摘要不对就由服务端拒收，提示重新起草）。
  if (draft && /^[a-f0-9]{64}$/.test(base) && current.value?.config) {
    fromLink.value = true
    await runPreview({ ...current.value.config, ...draft }, base)
  }
})
</script>

<template>
  <section class="settings-panel" aria-label="本公司岗位">
    <h3>本公司岗位</h3>
    <p v-if="failed" class="settings-panel__error" role="alert">没读到：{{ failed }}</p>
    <template v-else-if="current">
      <ul v-if="current.summary.roles.length" class="settings-panel__roles">
        <li v-for="role in current.summary.roles" :key="role.label">
          <strong>{{ role.label }}</strong>
          <UiTag meaning="info" quiet>{{ templates.find((item) => item.template === role.template)?.name || role.template }}</UiTag>
          <small>{{ role.tools }} 件工具</small>
        </li>
      </ul>
      <p v-else class="settings-panel__muted">还没复制岗位</p>

      <div v-if="current.config && !pending" class="settings-panel__form">
        <label><span>照哪个模板</span>
          <select v-model="pickedTemplate" aria-label="照哪个模板">
            <option value="" disabled>选一个</option>
            <option v-for="item in templates" :key="item.template" :value="item.template">{{ item.name }}</option>
          </select>
        </label>
        <label><span>岗位名称</span><input v-model="newLabel" maxlength="40" /></label>
        <p v-if="template" class="settings-panel__muted">能用：{{ template.tools.map((tool) => tool.label).join('、') || '不用工具' }}</p>
        <div class="settings-panel__actions">
          <UiButton variant="primary" :disabled="busy || !template || !newLabel.trim()" @click="copyRole">预演</UiButton>
        </div>
      </div>
      <p v-if="problem" class="settings-panel__error" role="alert">{{ problem }}</p>

      <div v-if="pending?.preview" class="settings-panel__confirm" role="group" aria-label="采用前确认">
        <h4>{{ fromLink ? '起草的改动' : '要改的' }}</h4>
        <ul v-if="pending.preview.diff.length" class="settings-panel__diff">
          <template v-for="row in pending.preview.diff" :key="row.field">
            <li v-if="row.field !== 'roles'">{{ fieldName[row.field] || row.field }}：{{ brief(row.before) }} → <b>{{ brief(row.after) }}</b></li>
            <template v-else>
              <li v-for="role in roleChanges(row.before, row.after)" :key="`role-${role.label}`" class="settings-panel__role">
                <strong>岗位“{{ role.label }}”{{ role.state }}</strong>
                <span v-if="role.tools">能用：{{ role.tools }}</span>
                <span v-if="role.instructions">工作说明：{{ role.instructions }}</span>
                <span v-if="role.knowledge">知识：{{ role.knowledge }}</span>
              </li>
            </template>
          </template>
        </ul>
        <p v-else class="settings-panel__muted">和现在一样</p>
        <label><span>原因</span><input v-model="reason" maxlength="500" /></label>
        <div class="settings-panel__actions">
          <UiButton variant="primary" :disabled="busy || !reason.trim() || !pending.preview.diff.length" @click="adopt">{{ busy ? '正在采用…' : '采用' }}</UiButton>
          <UiButton variant="link" :disabled="busy" @click="pending = null">取消</UiButton>
        </div>
      </div>

      <details v-if="current.config" class="settings-panel__trial">
        <summary>拿旧单试跑</summary>
        <div>
          <label><span>消息号</span><input v-model="trialIds" inputmode="numeric" /></label>
          <label><span>候选说明</span><textarea v-model="trialInstructions" rows="3" maxlength="2000"></textarea></label>
          <div class="settings-panel__actions">
            <UiButton :disabled="busy || !trialIdList.length" @click="runTrial(false)">试跑</UiButton>
          </div>
          <template v-if="trial">
            <p v-if="trial.status === 'needs_cost_confirmation'" class="settings-panel__muted">
              要真重读 {{ trial.estimate?.requests }} 件；今天已用 {{ trial.estimate?.used_today ?? '读不到' }} 次{{ trial.estimate?.limit != null ? `，上限 ${trial.estimate.limit} 次` : '' }}
              <UiButton variant="link" :disabled="busy || costStale" @click="runTrial(true)">照这个额度试跑</UiButton>
            </p>
            <p v-else-if="trial.status === 'budget_insufficient'" class="settings-panel__error">今天的额度不够</p>
            <ul v-else class="settings-panel__diff">
              <li v-for="row in trial.results || []" :key="row.message">
                {{ row.message }}：<template v-if="row.same">和当时一样</template>
                <template v-else>{{ row.changes.map((change) => change.kind).join('、') }}</template>
              </li>
            </ul>
            <p v-for="row in trial.skipped || []" :key="`s${row.message}`" class="settings-panel__muted">{{ row.message }}：{{ row.reason }}</p>
          </template>
        </div>
      </details>
    </template>
    <p v-else class="settings-panel__muted">正在读取</p>
  </section>
</template>

<style scoped>
.settings-panel { display: grid; gap: var(--ds-space-2); min-width: 0; }
.settings-panel h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.settings-panel h4 { margin: 0; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.settings-panel__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.settings-panel__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.settings-panel__roles { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.settings-panel__roles li { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.settings-panel__roles small { color: var(--ds-muted); }
.settings-panel__form, .settings-panel__confirm { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.settings-panel label { display: grid; grid-template-columns: 6em minmax(0, 1fr); align-items: center; gap: var(--ds-space-3); }
.settings-panel label span { color: var(--ds-secondary); }
.settings-panel input, .settings-panel select, .settings-panel textarea { min-height: 34px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
.settings-panel textarea { padding: var(--ds-space-2); resize: vertical; }
.settings-panel__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.settings-panel__diff { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.settings-panel__role { display: grid; gap: 2px; }
.settings-panel__role span { white-space: pre-wrap; }
.settings-panel__trial { overflow: hidden; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.settings-panel__trial summary { padding: 9px 12px; cursor: pointer; font-weight: var(--ds-weight-medium); }
.settings-panel__trial > div { display: grid; gap: var(--ds-space-2); padding: 4px 12px 12px; }
</style>
