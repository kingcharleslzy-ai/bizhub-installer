<script setup lang="ts">
// 助手卡：点房间从右边滑出。默认只露“现在”和“模型和思考”，工具、经验、规则、近 7 天都折叠着。
// 不放提示词原文、程序栏名：那是写给模型看的（所有者 12-06“页面不放给 AI 看的说明”），原文照旧由后端读口给 AI 和开发看；
// 12-09 详情卡巡检从规则地图点进来，这张卡露出 part_ref、tomorrow_plan 等一串程序词。
// 改主备模型和思考等级只给电脑端所有者账号；保存后当场回读。
import { computed, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import { toast } from 'frappe-ui'
import { snapshotClock } from '@bizhub-shared/snapshotFreshness'
import { useSupervisorStore } from '@/composables/useSupervisorStore'
import UiButton from '../ui/UiButton.vue'
import UiTag from '../ui/UiTag.vue'
import UiEmpty from '../ui/UiEmpty.vue'
import {
  resetAgentRoute, saveAgentRoute,
  type AgentActivity, type AgentEffort, type AgentModelOption, type AgentProfile, type AgentSummary, type AgentUsageRow,
} from '@/api'
import { countText, effortName, modelEffortOptions, modelName, msText, nearestEffort, roomState, tierOf, tokenText, totalTokens, whenText } from './agentTeamDisplay'
import { drawAvatar } from './officeScene'

const props = defineProps<{
  agent: AgentSummary
  profile: AgentProfile | null
  profileError: string
  activity: AgentActivity | null | undefined
  today: string
  usageRows: AgentUsageRow[]
  canEdit: boolean
}>()
const emit = defineEmits<{ (event: 'saved'): void }>()
const router = useRouter()

const avatar = ref<HTMLCanvasElement | null>(null)
onMounted(() => { if (avatar.value) drawAvatar(avatar.value, props.agent.figure) })
watch(() => props.agent.figure, () => { if (avatar.value) drawAvatar(avatar.value, props.agent.figure) })

const now = computed(() => roomState(props.agent, props.activity, props.today))
const steps = computed(() => (now.value.state === 'work' && props.activity?.steps?.length ? props.activity.steps : []))
const usage = computed(() => (props.profile || props.agent).usage)
const recentRuns = computed(() => props.profile?.usage.recent || [])
const costText = (value: number | null) => (value == null ? '未知' : `约 $${value.toFixed(4)}`)
// 已装 / 已授权 / 已收到 / 能办结：读不到写“读不到”，不当成“没有”（三方合议 12-12 第 6.3 节）。
const readiness = computed(() => {
  const ready = props.agent.readiness
  if (!ready) return []
  const steps: Array<[string, boolean | null]> = [['已装', ready.installed], ['已授权', ready.authorized], ['今天收到', ready.received], ['今天办结', ready.completable]]
  return steps.map(([label, value]) => ({
    label, text: value == null ? '：读不到' : value ? '' : '：没有',
    meaning: (value == null ? 'info' : value ? 'done' : 'notice') as 'info' | 'done' | 'notice',
  }))
})

// 模型和思考
const routeView = computed(() => props.profile?.route || props.agent.route)
const options = computed(() => routeView.value.options || [])
const optionGroups = computed(() => ['海外', '国内'].map((region) => ({
  region, items: options.value.filter((option) => option.region === region),
})).filter((group) => group.items.length))
const optionById = computed(() => new Map(options.value.map((option) => [option.model_id, option])))
const draftPrimary = ref('')
const draftFallback = ref('')
const draftEffort = ref<AgentEffort | ''>('')
const saving = ref(false)
const readback = ref('')
const effortReady = computed(() => routeView.value.reasoning_effort !== undefined)
const currentEffort = computed<AgentEffort | ''>(() => routeView.value.reasoning_effort || routeView.value.default_reasoning_effort || '')

function resetDraft() {
  draftPrimary.value = routeView.value.primary?.model_id || ''
  draftFallback.value = routeView.value.fallback?.model_id || ''
  const effortOpts = modelEffortOptions(optionById.value.get(draftPrimary.value) || routeView.value.primary)
  draftEffort.value = currentEffort.value ? nearestEffort(currentEffort.value, effortOpts) : ''
}
watch(() => [props.agent.agent_id, routeView.value], resetDraft, { immediate: true })

// 思考等级随当前所选主模型动态重绘，只渲染该模型真实支持的档位（零灰死按钮）。
const activeEffortOptions = computed(() => {
  const selected = optionById.value.get(draftPrimary.value) || routeView.value.primary
  return modelEffortOptions(selected)
})
watch(activeEffortOptions, (list) => {
  if (!list.length) {
    draftEffort.value = ''
    return
  }
  if (!draftEffort.value || !list.some((item) => item.key === draftEffort.value)) {
    draftEffort.value = nearestEffort(draftEffort.value || currentEffort.value, list)
  }
}, { immediate: true })
const canSwitchEffort = computed(() => props.canEdit && effortReady.value && routeView.value.effort_switchable !== false)
const dirty = computed(() => draftPrimary.value !== (routeView.value.primary?.model_id || '')
  || (draftFallback.value || '') !== (routeView.value.fallback?.model_id || '')
  || (effortReady.value && draftEffort.value !== currentEffort.value))
const problem = computed(() => {
  if (!draftPrimary.value) return '先选主模型'
  if (draftFallback.value && draftFallback.value === draftPrimary.value) return '备用模型要和主模型不同'
  return ''
})
function optionText(option: AgentModelOption) {
  return option.selectable === false ? `${option.label}（${option.channel_status_zh || '未接通'}）` : option.label
}

async function afterChange(message: string, saved: { route: typeof routeView.value }) {
  const route = saved.route
  const time = snapshotClock(new Date())
  const effort = route.reasoning_effort !== undefined ? `，思考“${effortName(route.reasoning_effort || route.default_reasoning_effort)}”` : ''
  readback.value = `${time} 回读：主模型 ${route.primary?.label || '—'}，备用 ${modelName(route.fallback)}${effort}${route.customized ? '' : '（默认）'}`
  if (props.agent.kind === 'supervisor') void useSupervisorStore().refreshModelCapabilities()
  toast.success(message)
  emit('saved')
}
async function save() {
  if (problem.value) return
  saving.value = true
  try {
    const saved = await saveAgentRoute(props.agent.agent_id, {
      expected_digest: routeView.value.digest,
      primary_model: draftPrimary.value, fallback_model: draftFallback.value || null,
      ...(canSwitchEffort.value ? { reasoning_effort: draftEffort.value || null } : {}),
    })
    await afterChange('已保存，下一次干活起生效', saved)
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '没保存上，请重试')
  } finally {
    saving.value = false
  }
}
async function restore() {
  saving.value = true
  try {
    await afterChange('已恢复默认', await resetAgentRoute(props.agent.agent_id, routeView.value.digest))
  } catch (error) {
    toast.error(error instanceof Error ? error.message : '没恢复上，请重试')
  } finally {
    saving.value = false
  }
}

// 近 7 天每天干了几次
const week = computed(() => {
  if (!props.today) return []
  const base = new Date(`${props.today}T00:00:00`)
  return Array.from({ length: 7 }, (_, offset) => {
    const day = new Date(base.getTime() - (6 - offset) * 86400000)
    const key = `${day.getFullYear()}-${String(day.getMonth() + 1).padStart(2, '0')}-${String(day.getDate()).padStart(2, '0')}`
    const runs = props.usageRows.filter((row) => row.day === key).reduce((sum, row) => sum + (row.runs || 0), 0)
    return { key, label: offset === 6 ? '今天' : String(day.getDate()), runs }
  })
})
const weekMax = computed(() => Math.max(1, ...week.value.map((item) => item.runs)))

// 经验里改过的栏位是程序里的路径（如 entries.0.furnace_nos），卡上只说第几行，不露栏名。
function rowOf(path: string) {
  const index = /(?:\.|\[)(\d+)\]?(?:\.|$)/.exec(path)
  return index ? `第 ${Number(index[1]) + 1} 行 ` : ''
}

const tierText = computed(() => {
  if (tierOf(props.agent) === 'foreground_team') {
    return '前台问答'
  }
  return '后台流水线'
})

// 规则地图上助手守的规矩在“技能阈值”一类（岗位手册、技能手册和关注阈值）。
const rulesRoute = computed(() => (router.hasRoute('module-rules') ? { name: 'module-rules', query: { src: 'skill' } } : null))
</script>

<template>
  <div class="agent-card">
    <div class="agent-card__who">
      <canvas ref="avatar" class="agent-card__avatar" width="24" height="24" aria-hidden="true"></canvas>
      <div class="agent-card__meta">
        <UiTag :meaning="tierOf(agent) === 'foreground_team' ? 'plan' : 'info'" quiet>{{ tierText }}</UiTag>
        <p v-if="agent.trigger" class="agent-card__muted">{{ agent.trigger }}</p>
      </div>
    </div>

    <section class="agent-card__section" aria-label="现在">
      <h3>现在</h3>
      <div class="agent-card__now" :class="`is-${now.state}`" role="status">
        <p><i class="agent-card__dot" aria-hidden="true"></i>{{ now.text }}</p>
        <ol v-if="steps.length" class="agent-card__steps">
          <li v-for="(label, index) in steps" :key="label"
            :class="{ 'is-done': activity?.step != null && index < activity.step, 'is-on': activity?.step === index }">{{ label }}</li>
        </ol>
        <p v-if="now.state === 'work' && activity?.started_at" class="agent-card__muted">{{ whenText(activity.started_at, today) }} 开工</p>
      </div>
      <dl class="agent-card__facts">
        <div><dt>今天干了</dt><dd>{{ countText(usage.today.runs) }} 次</dd></div>
        <div><dt>今天用字</dt><dd>{{ tokenText(totalTokens(usage.today)) }}</dd></div>
        <div><dt>平均一次</dt><dd>{{ msText(usage.week.avg_ms) }}</dd></div>
      </dl>
      <ul v-if="readiness.length" class="agent-card__ready" aria-label="就绪">
        <li v-for="step in readiness" :key="step.label"><UiTag :meaning="step.meaning" quiet>{{ step.label }}{{ step.text }}</UiTag></li>
      </ul>
    </section>

    <!-- 房间里另放的活（总监室：微信问答、主动推送和推送记录），由页面塞进来。 -->
    <slot />

    <section class="agent-card__section" aria-label="模型和思考">
      <h3>模型和思考</h3>
      <template v-if="canEdit && routeView.switchable">
        <label class="agent-card__field">
          <span>主模型</span>
          <select v-model="draftPrimary" aria-label="主模型">
            <optgroup v-for="group in optionGroups" :key="group.region" :label="group.region">
              <option v-for="option in group.items" :key="option.model_id" :value="option.model_id" :disabled="option.selectable === false">{{ optionText(option) }}</option>
            </optgroup>
          </select>
        </label>
        <label class="agent-card__field">
          <span>备用模型</span>
          <select v-model="draftFallback" aria-label="备用模型">
            <option value="">不设备用</option>
            <optgroup v-for="group in optionGroups" :key="group.region" :label="group.region">
              <option v-for="option in group.items" :key="option.model_id" :value="option.model_id" :disabled="option.selectable === false || option.model_id === draftPrimary">{{ optionText(option) }}</option>
            </optgroup>
          </select>
        </label>
        <div class="agent-card__field">
          <span id="agent-effort-label">思考等级</span>
          <div
            v-if="canSwitchEffort && activeEffortOptions.length"
            class="agent-card__seg"
            :style="{ '--effort-cols': activeEffortOptions.length }"
            role="radiogroup"
            aria-labelledby="agent-effort-label"
          >
            <label v-for="item in activeEffortOptions" :key="item.key">
              <input v-model="draftEffort" type="radio" name="agent-effort" :value="item.key" />
              <b>{{ item.label }}</b>
            </label>
          </div>
          <b v-else class="agent-card__value">{{ effortName(currentEffort) }}</b>
        </div>
        <div class="agent-card__actions">
          <UiButton variant="primary" :disabled="saving || !dirty || Boolean(problem)" @click="save">{{ saving ? '正在保存…' : '保存' }}</UiButton>
          <UiButton v-if="routeView.customized" variant="link" :disabled="saving" @click="restore">恢复默认</UiButton>
          <span v-if="problem && dirty" class="agent-card__problem">{{ problem }}</span>
        </div>
      </template>
      <template v-else>
        <dl class="agent-card__facts">
          <div><dt>主模型</dt><dd>{{ routeView.primary?.label || '—' }}</dd></div>
          <div><dt>备用</dt><dd>{{ modelName(routeView.fallback) }}</dd></div>
          <div><dt>思考</dt><dd>{{ effortName(currentEffort) }}</dd></div>
        </dl>
      </template>
      <p v-if="readback" class="agent-card__readback" role="status">{{ readback }}</p>
      <p v-else-if="routeView.customized" class="agent-card__hint">
        {{ whenText(routeView.updated_at, today) }} {{ routeView.updated_by || '所有者' }}改过 · 默认 {{ routeView.default_primary_model }}{{ routeView.default_fallback_model ? ` / ${routeView.default_fallback_model}` : '' }}{{ routeView.default_reasoning_effort ? ` · ${effortName(routeView.default_reasoning_effort)}` : '' }}
      </p>
    </section>

    <section class="agent-card__section" aria-label="更多">
      <p v-if="profileError" class="agent-card__problem" role="alert">这位助手的档案没读到：{{ profileError }}</p>
      <details>
        <summary>会用的工具<small>{{ profile ? (profile.tools.length ? `${profile.tools.length} 件` : '不用工具') : `${countText(agent.tool_count)} 件` }}</small></summary>
        <div>
          <p v-if="!profile" class="agent-card__muted">正在读…</p>
          <UiEmpty v-else-if="!profile.tools.length" text="不用工具" />
          <ul v-else class="agent-card__list">
            <li v-for="tool in profile.tools" :key="tool.name">
              <div><strong>{{ tool.label }}</strong><UiTag :meaning="tool.access === '只读' ? 'info' : 'notice'" quiet>{{ tool.access }}</UiTag></div>
            </li>
          </ul>
          <template v-if="profile?.records.length">
            <h4>可交的单据</h4>
            <ul class="agent-card__list">
              <li v-for="record in profile.records" :key="record.record_type"><span>{{ record.label }}</span></li>
            </ul>
          </template>
        </div>
      </details>
      <details>
        <summary>记住的经验<small>{{ countText(profile?.memory.total ?? agent.memory_count) }} 条</small></summary>
        <div>
          <p v-if="!profile" class="agent-card__muted">正在读…</p>
          <template v-else>
            <ol v-if="profile.memory.items.length" class="agent-card__list">
              <li v-for="item in profile.memory.items" :key="item.event_id">
                <div><UiTag :meaning="item.truth_zh.startsWith('只留') ? 'info' : 'done'" quiet>{{ item.truth_zh }}</UiTag><span class="agent-card__muted">{{ whenText(item.at, today) }}</span></div>
                <p v-for="change in item.changes" :key="change.field">
                  {{ rowOf(change.field) }}读成 <b>{{ change.value }}</b><span v-if="change.before" class="agent-card__muted">（原来 {{ change.before }}）</span>
                </p>
                <p v-if="item.more" class="agent-card__muted">另有 {{ item.more }} 处</p>
              </li>
            </ol>
          </template>
        </div>
      </details>
      <RouterLink v-if="rulesRoute" :to="rulesRoute" class="agent-card__link">它守的规矩</RouterLink>
      <details>
        <summary>近 7 天干了多少<small>共 {{ countText(usage.week.runs) }} 次</small></summary>
        <div>
          <div class="agent-card__bars" :style="{ '--agent-bar': 'var(--ds-accent)' }">
            <i v-for="item in week" :key="item.key" :style="{ height: `${Math.max(4, (item.runs / weekMax) * 100)}%` }" :data-d="item.label" :title="`${item.runs} 次`"></i>
          </div>
        </div>
      </details>
      <details v-if="recentRuns.length">
        <summary>最近几次<small>{{ recentRuns.length }} 次</small></summary>
        <ol class="agent-card__runs">
          <li v-for="run in recentRuns" :key="`${run.at}-${run.ref}-${run.elapsed_ms}`">
            <p>{{ whenText(run.at, today) }} · {{ run.ok ? '成功' : '失败' }}{{ run.fallback ? '（备用）' : '' }} · {{ msText(run.elapsed_ms) }} · {{ tokenText(run.input_tokens + run.output_tokens) }} 字 · 费用 {{ costText(run.cost_usd) }}</p>
            <p class="agent-card__muted">{{ run.model_label }}<template v-if="run.ref"> · {{ run.ref }}</template></p>
          </li>
        </ol>
      </details>
    </section>
  </div>
</template>

<style scoped>
.agent-card { display: grid; gap: var(--ds-space-6); min-width: 0; overflow-wrap: anywhere; }
.agent-card__who { display: flex; gap: var(--ds-space-3); align-items: center; }
.agent-card__meta { display: grid; gap: 4px; min-width: 0; justify-items: start; }
.agent-card__avatar { flex: none; width: 56px; height: 56px; border-radius: var(--ds-radius-card); background: var(--ds-card-soft); image-rendering: pixelated; }
.agent-card__link { color: var(--ds-link); font-size: var(--ds-fs-caption); text-decoration: none; }
.agent-card__muted { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-card__runs { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-card__runs p { margin: 0; }
.agent-card__section { display: grid; gap: var(--ds-space-2); min-width: 0; }
.agent-card__section h3 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.agent-card__now { display: grid; gap: var(--ds-space-2); padding: var(--ds-space-3); border-radius: var(--ds-radius); background: var(--ds-card-soft); }
.agent-card__now > p:first-child { display: flex; align-items: center; gap: var(--ds-space-2); margin: 0; font-weight: var(--ds-weight-medium); }
.agent-card__now.is-work { background: var(--ds-success-bg); }
.agent-card__now.is-stuck { background: var(--ds-danger-bg); color: var(--ds-danger); }
.agent-card__dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--ds-neutral); }
.is-work .agent-card__dot { background: var(--ds-success); }
.is-stuck .agent-card__dot { background: var(--ds-danger); }
.agent-card__steps { display: flex; gap: 6px; margin: 0; padding: 0; list-style: none; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.agent-card__steps li { flex: 1; padding: 3px 6px; border-radius: var(--ds-radius-tag); background: var(--ds-card); text-align: center; white-space: nowrap; }
.agent-card__steps li.is-on { color: var(--ds-success); font-weight: var(--ds-weight-medium); box-shadow: inset 0 0 0 1px var(--ds-success); animation: agent-card-pulse 1.6s ease-in-out infinite; }
.agent-card__steps li.is-done { color: var(--ds-muted); text-decoration: line-through; }
@keyframes agent-card-pulse { 50% { opacity: 0.55; } }
@media (prefers-reduced-motion: reduce) { .agent-card__steps li.is-on { animation: none; } }
.agent-card__ready { display: flex; flex-wrap: wrap; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-card__facts { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: var(--ds-space-2); margin: 0; }
.agent-card__facts div { display: grid; gap: 2px; min-width: 0; }
.agent-card__facts dt { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.agent-card__facts dd { margin: 0; font-weight: var(--ds-weight-medium); font-variant-numeric: tabular-nums; }
.agent-card__field { display: grid; grid-template-columns: 5em minmax(0, 1fr); align-items: center; gap: var(--ds-space-3); }
.agent-card__field > span { color: var(--ds-secondary); }
.agent-card__field select { width: 100%; min-height: 34px; padding: 0 var(--ds-space-2); border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; }
.agent-card__value { font-weight: var(--ds-weight-medium); }
.agent-card__seg { display: grid; grid-template-columns: repeat(var(--effort-cols, 4), minmax(0, 1fr)); overflow: hidden; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.agent-card__seg label { position: relative; display: grid; min-height: 34px; border-left: 1px solid var(--ds-line); cursor: pointer; }
.agent-card__seg label:first-child { border-left: 0; }
.agent-card__seg input { position: absolute; inset: 0; margin: 0; opacity: 0; cursor: pointer; }
.agent-card__seg b { display: grid; place-items: center; font-weight: var(--ds-weight-regular); }
.agent-card__seg input:checked + b { background: var(--ds-accent); color: var(--ds-accent-contrast); }
.agent-card__seg input:focus-visible + b { outline: 2px solid var(--ds-text); outline-offset: -3px; }
.agent-card__hint { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; }
.agent-card__actions { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-3); }
.agent-card__problem { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.agent-card__readback { margin: 0; padding: 6px 10px; border-radius: var(--ds-radius); background: var(--ds-success-bg); color: var(--ds-success); font-size: var(--ds-fs-caption); }
.agent-card details { overflow: hidden; border: 1px solid var(--ds-line); border-radius: var(--ds-radius); }
.agent-card summary { display: flex; justify-content: space-between; gap: var(--ds-space-2); padding: 9px 12px; cursor: pointer; list-style: none; font-weight: var(--ds-weight-medium); }
.agent-card summary::-webkit-details-marker { display: none; }
.agent-card summary small { color: var(--ds-muted); font-weight: var(--ds-weight-regular); }
.agent-card summary:hover { background: var(--ds-hover); }
.agent-card details > div { display: grid; gap: var(--ds-space-2); padding: 4px 12px 12px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.agent-card details h4 { margin: var(--ds-space-2) 0 0; color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); }
.agent-card__list { display: grid; gap: var(--ds-space-2); margin: 0; padding: 0; list-style: none; }
.agent-card__list li { display: grid; gap: 2px; }
.agent-card__list li > div { display: flex; flex-wrap: wrap; align-items: center; gap: var(--ds-space-2); }
.agent-card__list p { margin: 0; }
.agent-card__bars { display: flex; align-items: flex-end; gap: 6px; height: 56px; margin-bottom: 16px; }
.agent-card__bars i { position: relative; flex: 1; display: block; min-height: 2px; border-radius: 3px 3px 0 0; background: var(--agent-bar); }
.agent-card__bars i::after { content: attr(data-d); position: absolute; top: 100%; left: 50%; padding-top: 2px; transform: translateX(-50%); color: var(--ds-muted); font-size: var(--ds-fs-tag); font-style: normal; }
</style>
