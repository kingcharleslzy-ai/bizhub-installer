<script setup lang="ts">
import { computed, ref } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ExternalLink, FileText } from '@lucide/vue'
import DirectorConfirmCard from '@/components/DirectorConfirmCard.vue'
import ErpnextOriginals from '@/components/ErpnextOriginals.vue'
import SupervisorResultCard from '@/components/supervisor/SupervisorResultCard.vue'
import { openErpDocument } from '@/erpnext/documentCard'
import { markdownHtml } from '@/markdown'
import { canAccessPath } from '@/stores/auth'
import { buildExtHref, isExtViewPath } from '@/viewCatalogNavigation'
import { privacyLocked } from '@/privacyMask'
import {
  traceRunningLine, traceSummaryLine, useSupervisorStore, type SupervisorMessage, type SupervisorUiAction,
} from '@/composables/useSupervisorStore'

const route = useRoute()
const router = useRouter()
const store = useSupervisorStore()
const { messages, chineseReasoning, sessionState, failedQuestion, busy } = store
const openTraces = ref(new Set<string>())
const isMobileRoute = computed(() => {
  const path = route.path.toLowerCase()
  return path === '/mobile' || path.startsWith('/mobile/')
})

// 手机固定摘要，不读写电脑端的显示偏好。
const displayMode = computed(() => isMobileRoute.value ? 'summary' : store.displayMode.value)

function openActionView(action: Extract<SupervisorUiAction, { kind: 'navigate' }>) {
  if (!canAccessPath(action.path)) return
  if (isExtViewPath(action.path)) {
    window.location.assign(buildExtHref(action.path, action.query))
    return
  }
  void router.push({ path: action.path, query: action.query || {} })
}

function traceOpen(message: SupervisorMessage) {
  return displayMode.value === 'full' || (displayMode.value === 'summary' && !message.streaming && openTraces.value.has(message.key))
}
function toggleTrace(message: SupervisorMessage) {
  const next = new Set(openTraces.value)
  if (next.has(message.key)) next.delete(message.key)
  else next.add(message.key)
  openTraces.value = next
}
const isLast = (message: SupervisorMessage) => messages.value[messages.value.length - 1]?.key === message.key
</script>

<template>
  <!-- 锁定（电视或“遮住金额”）时整块遮：用户原话、思考、步骤、正文、卡片都换成占位，朗读区不播报（所有者 12-13 定）。
       这是给有权的人挡旁人的显示保护，不是权限；解锁后原样显示。 -->
  <div class="sv-feed" :aria-live="privacyLocked ? 'off' : 'polite'">
    <p v-if="sessionState === 'loading' && !messages.length" class="sv-feed__muted">正在读取对话…</p>
    <p v-else-if="sessionState === 'error' && !messages.length" class="sv-feed__muted">
      对话记录暂时没读到。<button type="button" class="sv-feed__link" @click="store.loadSession(true)">再读一次</button>
    </p>
    <p v-else-if="!messages.length" class="sv-feed__empty">今天想查什么？</p>
    <p v-if="store.interrupted.value && sessionState !== 'loading'" class="sv-feed__muted" role="status">
      上次确认结果待核对。请先查阅原单和会话，避免重复提交。
      <button type="button" class="sv-feed__link" @click="store.finishManualReview()">已自行核对，关闭提醒</button>
    </p>
    <template v-for="message in messages" :key="message.key">
      <div v-if="privacyLocked" class="sv-msg sv-msg--masked" :class="{ 'is-user': message.role === 'user' }">已遮住，解锁后显示</div>
      <div v-else-if="message.role === 'user'" class="sv-msg sv-msg--user">{{ message.content }}</div>
      <DirectorConfirmCard
        v-else-if="message.confirm"
        class="sv-card"
        :confirm="message.confirm"
        @confirm="(acknowledged) => store.confirmCard(message.confirm!, acknowledged)"
        @dismiss="store.dismissCard(message.confirm!)"
      />
      <div v-else class="sv-msg sv-msg--assistant">
        <div v-if="displayMode === 'minimal' ? message.streaming && message.trace?.length : (chineseReasoning && message.reasoning) || message.trace?.length" class="sv-trace">
          <button v-if="displayMode === 'summary' && !message.streaming" type="button" class="sv-trace__line"
            :aria-expanded="traceOpen(message)" @click="toggleTrace(message)">
            <span class="sv-trace__caret" aria-hidden="true">{{ traceOpen(message) ? '▾' : '▸' }}</span>
            <span class="sv-trace__text">{{ traceSummaryLine(message) }}</span>
          </button>
          <p v-else-if="message.streaming" class="sv-trace__text" role="status">{{ traceRunningLine(message) }}</p>
          <p v-else class="sv-trace__text">{{ traceSummaryLine(message) }}</p>
          <div v-if="chineseReasoning && message.reasoning && (traceOpen(message) || (displayMode === 'summary' && message.streaming))"
            class="sv-trace__thought" :class="{ 'is-preview': !traceOpen(message) }" aria-live="off">
            <div>{{ message.reasoning }}</div>
          </div>
          <ol v-if="traceOpen(message) && message.trace?.length" class="sv-trace__steps">
            <li v-for="item in message.trace" :key="item.id" :class="{ 'is-pending': !item.done }">{{ item.label }}</li>
          </ol>
        </div>
        <p v-else-if="message.streaming && !message.content" class="sv-thinking">
          正在思考<span class="sv-dots" aria-hidden="true"><i></i><i></i><i></i></span>
        </p>
        <!-- 正文按 Markdown 排版（列表、表格、加粗），已过滤脚本。 -->
        <div v-if="message.content" class="sv-md" v-html="markdownHtml(message.content)"></div>
        <!-- 官方流式轻展示动作：跳页胶囊（手机不自动跳走）、原生单据卡直达、原地只读看原图（复用 ErpnextOriginals 与电视小锁）。 -->
        <div v-if="message.uiActions?.length" class="sv-actions">
          <div class="sv-actions__pills">
            <template v-for="(action, idx) in message.uiActions" :key="`pill-${idx}`">
              <button
                v-if="action.kind === 'navigate' && canAccessPath(action.path)"
                type="button"
                class="sv-action-pill"
                @click="openActionView(action)"
              >
                <ExternalLink :size="13" aria-hidden="true" />
                <span>{{ isMobileRoute ? `打开对应页 · ${action.label} →` : `重新打开 · ${action.label}` }}</span>
              </button>
              <button
                v-else-if="action.kind === 'open_doc'"
                type="button"
                class="sv-action-pill"
                @click="openErpDocument(action.doctype, action.name)"
              >
                <FileText :size="13" aria-hidden="true" />
                <span>{{ action.label || action.name }}</span>
              </button>
            </template>
          </div>
          <template v-for="action in message.uiActions" :key="`card-${'card_id' in action ? action.card_id : ''}`">
            <SupervisorResultCard v-if="action.kind === 'result_table' || action.kind === 'result_metric' || action.kind === 'card_digest'"
              :card="action" @open-view="(view) => openActionView({ kind: 'navigate', ...view })" />
          </template>
          <!-- 刷新、换设备后读回的历史：当时没点的确认卡只留这一行，不恢复成能点的（所有者 12-13，防重复提交）。 -->
          <template v-for="(action, idx) in message.uiActions" :key="`stub-${idx}`">
            <p v-if="action.kind === 'confirm_stub'" class="sv-feed__muted sv-stub" role="note">当时有一张待确认的卡，已失效；要办请让总管重新出卡</p>
          </template>
          <template v-for="(action, idx) in message.uiActions" :key="`ev-${idx}`">
            <div v-if="action.kind === 'show_evidence'" class="sv-evidence-card">
              <div class="sv-evidence-card__head">
                <strong>{{ action.title || action.name }}</strong>
                <button type="button" class="sv-feed__link" @click="openErpDocument(action.doctype, action.name)">查看单据</button>
              </div>
              <ErpnextOriginals :doctype="action.doctype" :name="action.name" readonly />
            </div>
          </template>
        </div>
        <p v-if="message.cancelled && !message.streaming" class="sv-feed__muted">已停下</p>
        <p v-if="message.error" class="sv-feed__error" role="alert">
          {{ message.error }}
          <button v-if="failedQuestion && isLast(message) && !busy" type="button" class="sv-feed__link" @click="store.retry()">重试</button>
        </p>
      </div>
    </template>
  </div>
</template>

<style scoped>
.sv-feed { display: flex; flex-direction: column; gap: var(--ds-space-3); min-width: 0; }
.sv-feed__muted, .sv-feed__empty { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-feed__empty { padding: var(--ds-space-6) 0; text-align: center; }
.sv-feed__error { margin: 4px 0 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.sv-feed__link { margin-left: 4px; padding: 0; border: 0; background: none; color: var(--ds-link); font: inherit; text-decoration: underline; cursor: pointer; }
.sv-msg { min-width: 0; overflow-wrap: anywhere; }
.sv-msg--user {
  align-self: flex-end; max-width: 86%; padding: 7px 12px; border-radius: 12px 12px 4px 12px;
  background: var(--ds-accent); color: var(--ds-accent-contrast); white-space: pre-wrap;
}
.sv-msg--assistant { align-self: stretch; color: var(--ds-text); }
.sv-msg--masked { align-self: stretch; padding: 7px 12px; border: 1px dashed var(--ds-line-strong); border-radius: 12px; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.sv-msg--masked.is-user { align-self: flex-end; max-width: 86%; }
.sv-card { align-self: stretch; }
.sv-trace { margin-bottom: 6px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.sv-trace__line {
  display: inline-flex; align-items: baseline; gap: 6px; max-width: 100%; padding: 2px 0; border: 0;
  background: none; color: inherit; font: inherit; text-align: left; cursor: pointer;
}
.sv-trace__line:hover { color: var(--ds-text); }
.sv-trace__caret { flex: none; width: 10px; color: var(--ds-muted); }
.sv-trace__text { min-width: 0; margin: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sv-trace__thought {
  margin: 4px 0 6px 4px; padding-left: 12px; border-left: 2px solid var(--ds-line);
  line-height: 1.55; white-space: pre-wrap; overflow-wrap: anywhere;
}
.sv-trace__thought.is-preview {
  display: flex; flex-direction: column; justify-content: flex-end; max-height: 4.65em; overflow: hidden;
  mask-image: linear-gradient(to bottom, transparent, black .6em);
}
.sv-trace__thought > div { flex: none; min-width: 0; }
.sv-trace__steps { margin: 4px 0 0 4px; padding: 0 0 0 12px; border-left: 2px solid var(--ds-line); list-style: none; }
.sv-trace__steps li { padding: 1px 0; }
.sv-trace__steps li::before { content: '✓ '; color: var(--ds-muted); }
.sv-trace__steps li.is-pending { color: var(--ds-text); }
.sv-trace__steps li.is-pending::before { content: '… '; color: var(--ds-muted); }
.sv-thinking { margin: 0; color: var(--ds-muted); }
.sv-dots { display: inline-flex; gap: 3px; margin-left: 4px; }
.sv-dots i { width: 4px; height: 4px; border-radius: 50%; background: currentColor; animation: sv-dot 1.2s ease-in-out infinite; }
.sv-dots i:nth-child(2) { animation-delay: .2s; }
.sv-dots i:nth-child(3) { animation-delay: .4s; }
@keyframes sv-dot { 0%, 80%, 100% { opacity: .25; } 40% { opacity: 1; } }
@media (prefers-reduced-motion: reduce) {
  .sv-dots i { animation: none; }
}
.sv-md { min-width: 0; max-width: 100%; line-height: 1.6; }
.sv-md :deep(p), .sv-md :deep(ul), .sv-md :deep(ol) { margin: 0 0 6px; }
.sv-md :deep(:last-child) { margin-bottom: 0; }
.sv-md :deep(ul), .sv-md :deep(ol) { padding-left: 1.2em; }
.sv-md :deep(ul) { list-style: disc; }
.sv-md :deep(ol) { list-style: decimal; }
.sv-md :deep(h1), .sv-md :deep(h2), .sv-md :deep(h3), .sv-md :deep(h4) { margin: 8px 0 4px; font-size: var(--ds-fs-body); font-weight: var(--ds-weight-strong); }
.sv-md :deep(table) { display: block; width: 100%; max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; margin: 4px 0 6px; border-collapse: collapse; font-size: var(--ds-fs-caption); font-variant-numeric: tabular-nums; }
.sv-md :deep(th), .sv-md :deep(td) { padding: 4px 8px; border: 1px solid var(--ds-line); text-align: left; }
.sv-md :deep(th) { background: var(--ds-card-soft); font-weight: var(--ds-weight-strong); white-space: nowrap; }
.sv-md :deep(td) { max-width: 180px; white-space: normal; overflow-wrap: anywhere; }
.sv-md :deep(pre) { max-width: 100%; overflow-x: auto; -webkit-overflow-scrolling: touch; margin: 4px 0 6px; }
.sv-md :deep(code) { padding: 0 3px; border-radius: 4px; background: var(--ds-card-soft); font-size: .92em; }
.sv-md :deep(a) { color: var(--ds-link); }
.sv-actions { display: flex; flex-direction: column; gap: 8px; margin-top: 8px; min-width: 0; }
.sv-actions__pills { display: flex; flex-wrap: wrap; gap: 6px; }
.sv-actions__pills:empty { display: none; }
.sv-action-pill {
  display: inline-flex; align-items: center; gap: 5px; max-width: 100%; padding: 5px 10px;
  border: 1px solid var(--ds-line-strong); border-radius: 999px; background: var(--ds-card-soft);
  color: var(--ds-text); font: inherit; font-size: var(--ds-fs-caption); cursor: pointer;
  transition: background var(--ds-motion-fast) var(--ds-ease-out), border-color var(--ds-motion-fast) var(--ds-ease-out);
}
.sv-action-pill:hover { background: var(--ds-hover); border-color: var(--ds-text); }
.sv-action-pill span { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.sv-stub { padding: 6px 10px; border: 1px dashed var(--ds-line-strong); border-radius: var(--ds-radius); }
.sv-evidence-card {
  display: flex; flex-direction: column; gap: 6px; padding: 10px;
  border: 1px solid var(--ds-line); border-radius: var(--ds-radius); background: var(--ds-card-soft);
}
.sv-evidence-card__head { display: flex; align-items: center; justify-content: space-between; gap: 8px; font-size: var(--ds-fs-caption); }
.sv-evidence-card__head strong { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: var(--ds-weight-medium); }
.sv-evidence-card__head .sv-feed__link { white-space: nowrap; flex-shrink: 0; }
</style>
