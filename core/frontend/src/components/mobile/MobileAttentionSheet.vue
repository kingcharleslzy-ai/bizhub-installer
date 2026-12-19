<script setup lang="ts">
// 手机上点开一件事（待办、今天页“等你处理”）：和电脑工作台右边的详情同一套内容和办法。
// 值班台在问你：现成答案点一下就选中，点“自己写一句”才展开一行；“回答”就是在这条待办下记一句话（erpnext/attention.ts 的 answerDuty）。
// 异常可以“转为关注”“让值班台结案”（点了才展开一行写原因）；值班台转成关注的可以“恢复为异常”。都是在待办下回一句话，页面不直接改待办。
import { computed, nextTick, ref, watch } from 'vue'
import { toast } from 'frappe-ui'
import { getSupervisorViews } from '@/api'
import UiButton from '@/components/ui/UiButton.vue'
import UiSourceTag from '@/components/ui/UiSourceTag.vue'
import UiTag from '@/components/ui/UiTag.vue'
import AttentionMessageEvidence from '@/components/attention/AttentionMessageEvidence.vue'
import AttentionReference from '@/components/attention/AttentionReference.vue'
import { useAttentionSourceOrigin } from '@/erpnext/sourceOrigin'
import { useHoldToTalk } from '@/composables/useHoldToTalk'
import { useMobileBoard } from './mobileRead'
import { erpnextBoot } from '@/erpnext/session'
import SalesDocumentDetail from '@/erpnext/SalesDocumentDetail.vue'
import { salesDocLabel, type SalesDocType } from '@/erpnext/sales'
import { canAccessPath, hasPermission } from '@/stores/auth'
import { nativeVoiceBridge, releaseVoiceCapture } from '@/voiceCapture'
import MobileSheet from './MobileSheet.vue'
import MobileFacts from './MobileFacts.vue'
import MobileHoldToTalk from './MobileHoldToTalk.vue'
import { ATTENTION_LABELS, linkedDocumentsOf, messageSourceOf, useDutyReview, answerDuty, isShelveOption, parseDutyComment, readTodoComments, recommendedOption, replyTodoOf, attentionModules, type AttentionItem, type Asking, type DutyWork } from '@/erpnext/attention'

const props = defineProps<{
  item: AttentionItem | null
  asking?: Asking | null
  work?: DutyWork | null
  owner: string
}>()
const emit = defineEmits<{ (event: 'close'): void }>()
const { board, ready, readAll, replies } = useMobileBoard()
const tab = computed(() => props.item && board.value?.tabOf(props.item))
const dutyReview = useDutyReview(() => props.item)
const attentionSource = useAttentionSourceOrigin(() => props.item, () => dutyReview.value?.communication)
const messageSource = computed(() => props.item && (messageSourceOf(props.item)
  || (dutyReview.value?.communication ? { name: dutyReview.value.communication } : null)))
const messageKey = computed(() => JSON.stringify(messageSource.value))
const messageDocs = ref<{ doctype: string; name: string }[]>([])
watch([() => props.item?.key, messageKey], () => { messageDocs.value = [] })
const linkedDocs = computed(() => props.item ? linkedDocumentsOf(props.item, messageDocs.value)
  .filter(d => d.doctype !== 'Communication' && !(sale.value && d.doctype === 'Sales Invoice' && d.name === props.item?.referenceName)) : [])
const target = computed(() => {
  const item = props.item
  if (!item) return
  const asked = props.asking && item.rows.find(row => row.status === 'Open' && row.name === props.asking?.todo)
  if (asked) return asked
  const fallback = replyTodoOf(item, props.owner)
  return item.rows.find(row => row.status === 'Open' && row.name === fallback)
})
const writable = computed(() => canAccessPath('/mobile/todo') && erpnextBoot.value?.bizhub_page_write
  && props.owner === erpnextBoot.value.user && target.value && ready.value)
const related = ref<{ doctype: SalesDocType; name: string }[]>([])
const doc = computed(() => related.value[related.value.length - 1])
const sale = computed(() => props.item?.referenceType === 'Sales Invoice' && props.item.referenceName && hasPermission('sales.read'))

const open = computed({ get: () => Boolean(props.item), set: (value) => { if (!value) emit('close') } })
const shortTime = (value: string) => value ? value.slice(5, 16) : ''
const moduleLabel = computed(() => attentionModules.value.find((module) => module.key === props.item?.module)?.label || '其他')
const facts = computed<[string, string][]>(() => {
  const item = props.item
  if (!item) return []
  const rows: [string, string][] = []
  if (item.subject) rows.push(['对象', item.subject])
  for (const [name, value] of Object.entries(item.fields)) if (name !== '原因' && name !== '对象' && value) rows.push([name, value])
  if (item.watchReason) rows.push(['为什么只关注', item.watchReason])
  rows.push(['出现', shortTime(item.since)], ['最后变化', shortTime(item.modified)])
  return rows
})

const reply = ref('')
const note = ref('')
const busy = ref(false)
const voiceAllowedByServer = ref(true)
let checkedVoiceConfig = false
const liveVoiceText = ref('')
const voiceBase = ref('')
const activeVoiceField = ref<'reply' | 'note'>('reply')

const canUseVoice = computed(() =>
  (voiceAllowedByServer.value || Boolean(nativeVoiceBridge())) && hasPermission('alerts.read'),
)

function composeVoiceValue(base: string, spoken: string): string {
  const clean = spoken.trim()
  if (!clean) return base
  if (!base) return clean
  return /[，。！？；,.!?;:：\s]$/.test(base) ? `${base}${clean}` : `${base}，${clean}`
}

function setFieldValue(target: 'reply' | 'note', value: string) {
  if (target === 'reply') reply.value = value
  else note.value = value
}

function voiceContext() {
  return {
    pageTitle: moduleLabel.value ? `${moduleLabel.value}待办` : '待办详情',
  }
}

const voice = useHoldToTalk({
  available: () => canUseVoice.value && !busy.value,
  context: voiceContext,
  onPartial: (text) => {
    liveVoiceText.value = text
    setFieldValue(activeVoiceField.value, composeVoiceValue(voiceBase.value, text))
  },
  onFinal: (text) => {
    liveVoiceText.value = ''
    setFieldValue(activeVoiceField.value, composeVoiceValue(voiceBase.value, text))
  },
  onReset: () => {
    liveVoiceText.value = ''
  },
})

function startVoice(target: 'reply' | 'note') {
  activeVoiceField.value = target
  voiceBase.value = (target === 'reply' ? reply.value : note.value).trim()
  liveVoiceText.value = ''
  void voice.start()
}

function cancelVoice() {
  voice.cancel()
  setFieldValue(activeVoiceField.value, voiceBase.value)
}

watch(open, async (isOpen) => {
  if (!isOpen) {
    if (voice.state.value !== 'idle') voice.cancel()
    void releaseVoiceCapture()
    return
  }
  if (writable.value && !checkedVoiceConfig) {
    checkedVoiceConfig = true
    try {
      const payload = await getSupervisorViews()
      if (payload && typeof payload.director_voice_enabled === 'boolean') {
        voiceAllowedByServer.value = payload.director_voice_enabled
      }
    } catch {
      // 接口瞬时未返回时保留按住说话入口，按下连接时再由语音网关给出明确提示。
    }
  }
})

watch(() => props.item?.key, () => {
  if (voice.state.value !== 'idle') voice.cancel()
  reply.value = ''
  note.value = ''
  voiceBase.value = ''
  liveVoiceText.value = ''
  related.value = []
  composing.value = props.asking && writable.value ? 'reply' : null
})

// 点了“自己写一句”（回答）或要写原因的按钮（转为关注、结案）才展开的多行回复框。
const composing = ref<'reply' | 'watch' | 'close' | null>(null)
const lineInput = ref<HTMLTextAreaElement | null>(null)
function resizeLineInput() {
  const el = lineInput.value
  if (!el) return
  el.style.height = 'auto'
  el.style.height = `${Math.min(Math.max(el.scrollHeight, 76), 200)}px`
}
watch([reply, note, composing], () => { void nextTick(resizeLineInput) })
function openLine(kind: 'reply' | 'watch' | 'close') {
  if (composing.value !== kind && kind !== 'reply') note.value = ''
  composing.value = kind
  void nextTick(() => {
    resizeLineInput()
    lineInput.value?.focus()
  })
}

const uncertain = computed(() => replies.value.has(props.item?.key || ''))
async function checkReply(key: string) {
  const expected = replies.value.get(key)
  if (!expected) return false
  await readAll()
  if (replies.value.get(key) !== expected || !ready.value || expected.actor !== props.owner) return false
  const matches = (await readTodoComments(expected.todo)).some(row => {
    const reply = parseDutyComment(row, expected.actor)
    return !expected.before.has(row.name) && row.reference_name === expected.todo
      && reply?.author === expected.actor && reply.tag === 'owner' && reply.text.trim() === expected.text
  })
  if (matches) replies.value.delete(key)
  return Boolean(matches)
}

async function recheck() {
  if (busy.value || !props.item) return
  busy.value = true
  const key = props.item.key
  try {
    if (!await checkReply(key)) { toast.error('尚未查到这次回复'); return }
    toast.success('已核对回复')
    if (props.item?.key === key) emit('close')
  } finally { busy.value = false }
}

async function send(todo: string, text: string, done: string) {
  if (busy.value || !writable.value || !board.value || uncertain.value || todo !== target.value?.name) return
  const current = board.value
  const key = props.item!.key
  const round = props.asking?.at
  busy.value = true
  try {
    await readAll()
    if (!writable.value || current !== board.value || key !== props.item?.key || round !== props.asking?.at
      || target.value?.name !== todo || uncertain.value) {
      toast.error('待办已变化，请重新核对')
      return
    }
    const before = new Set((await readTodoComments(todo)).map(row => row.name))
    replies.value.set(key, { todo, text, before, actor: props.owner })
    try { await answerDuty(todo, text) } catch { /* 可能只丢了回执，先重读评论。 */ }
    if (!await checkReply(key)) {
      toast.error('回复还没核实，请重读待办')
      return
    }
    toast.success(done)
    if (key === props.item?.key) emit('close')
  } finally {
    busy.value = false
  }
}
function answer() {
  if (props.asking && reply.value.trim()) void send(props.asking.todo, reply.value.trim(), '回答了，值班台接着办')
}
function act(kind: 'watch' | 'close' | 'restore') {
  if (!target.value) return
  if (kind !== 'restore' && !note.value.trim()) { openLine(kind); return }
  const text = kind === 'watch' ? `转为关注，原因：${note.value.trim()}` : kind === 'close' ? `结案，原因：${note.value.trim()}` : '恢复为异常'
  void send(target.value.name, text, '已交给值班台办')
}

function confirmLine() {
  if (composing.value === 'watch' || composing.value === 'close') act(composing.value)
}
</script>

<template>
  <MobileSheet v-model:open="open" :locked="busy" :title="item?.label" :subtitle="item ? `${moduleLabel} · ${shortTime(item.since)}` : ''">
    <template #tag>
      <UiTag v-if="tab" :meaning="tab === 'watch' ? 'watch' : tab === 'duty' ? 'plan' : 'notice'">{{ ATTENTION_LABELS[tab] }}</UiTag>
      <UiSourceTag v-if="attentionSource" :origin="attentionSource" />
    </template>
    <template v-if="item">
      <section v-if="asking" class="m-ask">
        <p class="m-ask__kicker">值班台问你 · {{ shortTime(asking.at) }}</p>
        <p class="m-ask__question">{{ asking.question }}</p>
        <div v-if="writable && asking.suggestions.length" class="m-ask__picks" role="radiogroup" aria-label="现成的答案">
          <button v-for="option in asking.suggestions" :key="option" type="button" role="radio" :aria-checked="reply === option" class="m-ask__pick" :class="{ 'm-ask__pick--on': reply === option, 'm-ask__pick--quiet': isShelveOption(option) }" @click="reply = option">
            <span class="m-ask__pick-text">{{ option }}</span>
            <UiTag v-if="option === recommendedOption(asking.suggestions)">推荐</UiTag>
          </button>
        </div>
      </section>
      <section v-else-if="work" class="m-ask">
        <p class="m-ask__kicker">{{ work.state === 'dev' ? '程序在修' : '值班台在办' }} · {{ shortTime(work.at) }} 起</p>
        <p class="m-ask__question">{{ work.text || '值班台还没记进度。' }}</p>
      </section>
      <p class="m-reason">{{ item.reason || '这条没有写说明，看下面挂的单据。' }}</p>
      <MobileFacts :facts="facts" />
      <UiButton v-if="sale" variant="link" @click="related.push({ doctype: 'Sales Invoice', name: item.referenceName! })">查看销售单</UiButton>
      <AttentionMessageEvidence v-if="messageSource" :key="messageKey" :source="messageSource" @documents="messageDocs = $event" />
      <AttentionReference v-for="linked in linkedDocs" :key="`${linked.doctype}:${linked.name}`" v-bind="linked" />
      <!-- 点了“自己写一句”或要写原因的按钮才展开的多行回复框（也能按住说话）。 -->
      <div v-if="writable && composing && item.status === 'Open'" class="m-note-box">
        <textarea
          v-if="composing === 'reply'"
          ref="lineInput"
          v-model="reply"
          rows="3"
          class="m-field"
          placeholder="自己写一句回答"
          aria-label="你的回答"
          @input="resizeLineInput"
        />
        <textarea
          v-else
          ref="lineInput"
          v-model="note"
          rows="3"
          class="m-field"
          :placeholder="composing === 'watch' ? '写一句为什么只关注' : '写一句为什么结案'"
          aria-label="原因"
          @input="resizeLineInput"
        />
        <MobileHoldToTalk
          v-if="canUseVoice"
          compact
          label="按住说话"
          :state="voice.state.value"
          :text="liveVoiceText"
          :disabled="busy"
          @press="startVoice(composing === 'reply' ? 'reply' : 'note')"
          @release="voice.stop"
          @cancel="cancelVoice"
        />
        <p v-if="voice.error.value" class="m-voice-err" role="alert">{{ voice.error.value }}</p>
      </div>
    </template>
    <template v-if="writable && item && item.status === 'Open' && (asking || !item.review)" #footer>
      <UiButton v-if="uncertain" :disabled="busy" @click="recheck">重新核对回复</UiButton>
      <template v-else-if="composing === 'watch' || composing === 'close'">
        <UiButton variant="primary" class="m-btn" :disabled="busy || !note.trim()" @click="confirmLine">{{ busy ? '正在记…' : composing === 'watch' ? '确认转为关注' : '确认结案' }}</UiButton>
        <UiButton variant="link" class="m-btn m-btn--link" :disabled="busy" @click="composing = null">取消</UiButton>
      </template>
      <template v-else-if="asking">
        <UiButton v-if="reply.trim()" variant="primary" class="m-btn" :disabled="busy" @click="answer">{{ busy ? '正在记…' : '回答' }}</UiButton>
        <UiButton v-if="composing !== 'reply'" variant="link" class="m-btn m-btn--link" :disabled="busy" @click="openLine('reply')">自己写一句</UiButton>
      </template>
      <div v-else class="m-btn-row">
        <UiButton v-if="item.watchReason" class="m-btn" :disabled="busy" @click="act('restore')">恢复为异常</UiButton>
        <template v-else>
          <UiButton v-if="!item.watched" class="m-btn" :disabled="busy" @click="openLine('watch')">转为关注</UiButton>
          <UiButton class="m-btn" :disabled="busy" @click="openLine('close')">让值班台结案</UiButton>
        </template>
      </div>
    </template>
  </MobileSheet>
  <MobileSheet :open="Boolean(doc)" :title="doc ? salesDocLabel[doc.doctype] : ''" :depth="related.length" @update:open="related.pop()">
    <UiButton variant="link" @click="related.pop()">返回上一张</UiButton>
    <SalesDocumentDetail v-if="doc" :key="doc.doctype + doc.name" v-bind="doc" @open="(doctype, name) => related.push({ doctype, name })" />
  </MobileSheet>
</template>

<style scoped>
.m-ask { display: flex; flex-direction: column; gap: var(--ds-space-3); }
.m-ask__kicker { margin: 0; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.m-ask__question { margin: calc(var(--ds-space-2) * -1) 0 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.m-ask__picks { display: flex; flex-direction: column; gap: var(--ds-space-2); }
.m-ask__pick { display: flex; align-items: center; justify-content: space-between; gap: var(--ds-space-3); min-height: 46px; padding: 10px 14px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); text-align: left; overflow-wrap: anywhere; cursor: pointer; -webkit-tap-highlight-color: transparent; transition: border-color var(--ds-motion-mid) var(--ds-ease-out), background var(--ds-motion-mid) var(--ds-ease-out); }
.m-ask__pick:active { background: var(--ds-card-soft); }
.m-ask__pick::after { flex: none; width: 18px; height: 18px; border: 1.5px solid var(--ds-line-strong); border-radius: 50%; content: ''; transition: border var(--ds-motion-mid) var(--ds-ease-out); }
.m-ask__pick--on { border-color: var(--ds-accent); background: var(--ds-card-soft); }
.m-ask__pick--on::after { border: 5.5px solid var(--ds-accent); }
/* “先挂着”画轻：不铺底、淡边淡字，和要他定的几项分开；推荐标签不被挤窄。 */
.m-ask__pick--quiet { min-height: 40px; border-color: var(--ds-line); background: transparent; color: var(--ds-secondary); }
.m-ask__pick-text { flex: 1 1 auto; min-width: 0; }
.m-ask__pick .ui-tag { flex: none; }
.m-reason { margin: 0; color: var(--ds-secondary); white-space: pre-wrap; }
.m-field { box-sizing: border-box; width: 100%; min-height: 76px; max-height: 200px; padding: 10px 14px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; overflow-y: auto; resize: vertical; field-sizing: content; }
.m-field::placeholder { color: var(--ds-muted); }
.m-note-box { display: flex; flex-direction: column; gap: var(--ds-space-3); }
.m-voice-err { margin: calc(var(--ds-space-1) * -1) 0 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.m-btn { width: 100%; min-height: 48px; font-size: var(--ds-fs-body); }
.m-btn--link { min-height: 40px; }
.m-btn-row { display: flex; gap: var(--ds-space-2); }
.m-btn-row .m-btn { flex: 1 1 0; min-width: 0; }
</style>
