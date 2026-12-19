<script setup lang="ts">
// “投一张”的面板（电脑右侧抽屉、手机底部抽屉共用）：选文件或拖进来 → 交给读单 → 回执（收件编号、几件、下一步）→ 看详情或撤回。
// 回执只写“已收到，等待读单”，不写入库、记账；读单给出收发退建议后，在详情里逐行改数量、预演、确认。
import FileDrop from './FileDrop.vue'
import { computed } from 'vue'
import UiButton from '@/components/ui/UiButton.vue'
import UiTag from '@/components/ui/UiTag.vue'
import MovementConfirm from './MovementConfirm.vue'
import {
  INTAKE_ACCEPT, INTAKE_MAX_FILES, SUBMISSION_STATUS_LABELS, receiptHeadline, useDirectIntake, useSubmissionDetail,
} from '@/erpnext/directIntake'

const props = withDefaults(defineProps<{ mobile?: boolean }>(), { mobile: false })
const intake = useDirectIntake()
const detail = useSubmissionDetail()
const size = (bytes: number) => bytes >= 1024 * 1024 ? `${(bytes / 1024 / 1024).toFixed(1)} MB` : `${Math.max(1, Math.round(bytes / 1024))} KB`
const receipt = computed(() => intake.receipt.value)
const headline = computed(() => receiptHeadline(receipt.value))
const showDetail = computed(() => Boolean(detail.detail.value && receipt.value && detail.detail.value.receipt === receipt.value.receipt))
async function openDetail() { if (receipt.value) await detail.load(receipt.value.receipt) }
// 撤回后这批原件不再办收发退：收起逐行确认，已打开的详情按后端重读一次。
const recalled = computed(() => receipt.value?.media_status === 'recalled' || Boolean(detail.detail.value?.status?.startsWith('recalled')))
async function recall() {
  await intake.recall()
  if (showDetail.value && recalled.value) await openDetail()
}
function again() {
  detail.detail.value = null
  intake.reset()
}
</script>

<template>
  <div class="intake" :class="{ 'intake--mobile': props.mobile }">
    <template v-if="!receipt">
      <FileDrop :accept="INTAKE_ACCEPT" multiple :disabled="intake.busy.value"
        :button="props.mobile ? '拍照或从相册选' : '选文件'" @select="intake.add">
        {{ props.mobile ? '一次最多 ' + INTAKE_MAX_FILES + ' 件，可多选' : '或把送货单、发票、表格拖到这里，一次最多 ' + INTAKE_MAX_FILES + ' 件' }}
      </FileDrop>

      <ul v-if="intake.files.value.length" class="intake__files" aria-label="要交的原件">
        <li v-for="(file, index) in intake.files.value" :key="`${file.name}:${file.size}:${index}`">
          <span>{{ file.name }}</span><small>{{ size(file.size) }}</small>
          <UiButton variant="link" :disabled="intake.busy.value" @click="intake.remove(index)">移除</UiButton>
        </li>
      </ul>
      <p v-if="intake.problem.value" class="intake__error" role="alert">{{ intake.problem.value }}</p>

      <label v-if="intake.files.value.length" class="intake__note">
        <span>补一句（可不填）</span>
        <textarea v-model="intake.note.value" rows="2" maxlength="4000" :disabled="intake.busy.value || intake.phase.value === 'failed'" placeholder="比如：这是今天到的第二批"></textarea>
      </label>

      <p v-if="intake.error.value" class="intake__error" role="alert">{{ intake.error.value }}</p>
      <div class="intake__actions">
        <UiButton variant="primary" :disabled="!intake.files.value.length || Boolean(intake.problem.value) || intake.busy.value" @click="intake.submit()">
          {{ intake.phase.value === 'sending' ? '正在交…' : intake.phase.value === 'failed' ? '重试' : '交给读单' }}
        </UiButton>
      </div>
    </template>

    <section v-else class="intake__receipt" aria-live="polite">
      <p class="intake__headline">
        <UiTag :meaning="receipt.media_status === 'recalled' ? 'info' : receipt.media_status === 'ready' ? 'done' : 'notice'">{{ headline }}</UiTag>
      </p>
      <dl class="intake__facts">
        <div><dt>收件编号</dt><dd>{{ receipt.receipt }}</dd></div>
        <div><dt>原件</dt><dd>{{ receipt.item_count }} 件</dd></div>
        <div><dt>下一步</dt><dd>{{ receipt.next_action }}</dd></div>
      </dl>
      <p v-if="intake.error.value" class="intake__error" role="alert">{{ intake.error.value }}</p>
      <div class="intake__actions">
        <UiButton :disabled="detail.loading.value" @click="openDetail">{{ detail.loading.value ? '正在读…' : showDetail ? '再看一次' : '查看详情' }}</UiButton>
        <UiButton v-if="intake.phase.value === 'received' || intake.phase.value === 'recalling'" :disabled="intake.busy.value" @click="recall">
          {{ intake.phase.value === 'recalling' ? '正在撤回…' : '撤回' }}
        </UiButton>
        <UiButton variant="link" :disabled="intake.busy.value" @click="again">再投一张</UiButton>
      </div>

      <p v-if="detail.error.value" class="intake__error" role="alert">{{ detail.error.value }}</p>
      <section v-if="showDetail && detail.detail.value" class="intake__detail" aria-label="收件详情">
        <p class="intake__status">读单进度：{{ SUBMISSION_STATUS_LABELS[detail.detail.value.status] || '处理中' }}</p>
        <ul class="intake__files">
          <li v-for="media in detail.detail.value.source?.media || []" :key="media.index">
            <span>{{ media.index }}. {{ media.filename }}</span><small>{{ size(media.bytes) }}</small>
          </li>
        </ul>
        <p v-for="(line, index) in detail.detail.value.result.unresolved || []" :key="index" class="intake__unresolved">{{ line }}</p>
        <template v-if="!recalled">
          <MovementConfirm v-for="(suggestion, index) in detail.detail.value.result.suggestions || []"
            :key="`${suggestion.movement.record_type}:${suggestion.movement.original}:${suggestion.movement.voucher}:${index}`"
            :receipt="detail.detail.value.receipt" :movement="suggestion.movement" :suggestion="suggestion.preview" />
        </template>
      </section>
    </section>
  </div>
</template>

<style scoped>
.intake { display: grid; gap: var(--ds-space-3); font-size: var(--ds-fs-body); }
.intake__files { display: grid; gap: 4px; margin: 0; padding: 0; list-style: none; }
.intake__files li { display: flex; align-items: center; gap: 10px; min-height: 36px; }
.intake__files span { flex: 1 1 auto; min-width: 0; overflow-wrap: anywhere; }
.intake__files small { flex: none; color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.intake__note { display: grid; gap: 4px; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.intake__note textarea { padding: 8px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: 16px; resize: vertical; }
.intake__actions { display: flex; flex-wrap: wrap; align-items: center; gap: 10px; }
.intake__error { margin: 0; color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.intake__receipt { display: grid; gap: var(--ds-space-3); }
.intake__headline { margin: 0; }
.intake__headline :deep(.ui-tag) { font-size: var(--ds-fs-body); }
.intake__facts { display: grid; gap: 6px; margin: 0; }
.intake__facts div { display: flex; justify-content: space-between; gap: var(--ds-space-3); }
.intake__facts dt { color: var(--ds-muted); font-size: var(--ds-fs-caption); }
.intake__facts dd { margin: 0; text-align: right; overflow-wrap: anywhere; font-variant-numeric: tabular-nums; }
.intake__detail { display: grid; gap: var(--ds-space-2); padding-top: var(--ds-space-3); border-top: 1px solid var(--ds-line); }
.intake__status { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); }
.intake__unresolved { margin: 0; padding: 8px 12px; border-radius: var(--ds-radius); background: var(--ds-warn-bg); color: var(--ds-warn); font-size: var(--ds-fs-caption); }
/* 手机抽屉里所有按钮（选文件、移除、回执操作、逐行预演和确认）点按高度都够 44。 */
.intake--mobile :deep(.ui-button) { min-height: 44px; }
</style>
