<script setup lang="ts">
// 业务卡片操作框：标题、说明、几项输入和一个确认按钮；保存走正式接口，失败原样显示原因。
import { ref, watch } from 'vue'
import { useModalFocus } from '@bizhub-shared/composables/useModalFocus'
import { activeCardAction, finishCardAction } from '../composables/useCardActions'

const values = ref<Record<string, string>>({})
const saving = ref(false)
const error = ref('')
const form = ref<HTMLElement | null>(null)
// 叠在卡片上的模态框：打开时焦点进框、Tab 不跑到背后、Esc 关闭，关掉后焦点回到原按钮。
useModalFocus({ open: () => Boolean(activeCardAction.value), container: form, onEscape: () => close() })

watch(activeCardAction, (action) => {
  values.value = Object.fromEntries((action?.fields || []).map((field) => [field.key, field.value || '']))
  saving.value = false
  error.value = ''
}, { immediate: true })

function close() {
  if (!saving.value) finishCardAction(false)
}

async function submit() {
  const action = activeCardAction.value
  if (!action || saving.value) return
  const missing = action.fields.find((field) => field.required && !String(values.value[field.key] || '').trim())
  if (missing) {
    error.value = `请填写${missing.label}`
    return
  }
  saving.value = true
  error.value = ''
  try {
    await action.run({ ...values.value })
    saving.value = false
    finishCardAction(true)
  } catch (reason: any) {
    const detail = reason?.response?.data?.detail
    error.value = (typeof detail === 'string' ? detail : detail?.message) || reason?.message || '没保存成功，再试一次'
    saving.value = false
  }
}
</script>

<template>
  <Teleport to="body">
    <div v-if="activeCardAction" class="card-action-backdrop" @click.self="close">
      <form ref="form" class="card-action" role="dialog" aria-modal="true" :aria-label="activeCardAction.title" @submit.prevent="submit">
        <h2>{{ activeCardAction.title }}</h2>
        <p v-if="activeCardAction.description" class="card-action__desc">{{ activeCardAction.description }}</p>
        <label v-for="field in activeCardAction.fields" :key="field.key" class="card-action__field">
          <span>{{ field.label }}<em v-if="field.required">必填</em></span>
          <textarea v-if="field.type === 'textarea'" v-model="values[field.key]" rows="3" :placeholder="field.placeholder" />
          <input v-else v-model="values[field.key]" :type="field.type === 'date' ? 'date' : 'text'" :inputmode="field.inputmode" :placeholder="field.placeholder" />
        </label>
        <p v-if="error" class="card-action__error" role="alert">{{ error }}</p>
        <footer>
          <button type="button" class="card-action__secondary" :disabled="saving" @click="close">取消</button>
          <button type="submit" class="card-action__primary" :disabled="saving">{{ saving ? '保存中…' : activeCardAction.confirmLabel }}</button>
        </footer>
      </form>
    </div>
  </Teleport>
</template>

<style scoped>
/* 弹窗：只给撤不回来的事和小设置面板。略微放大着淡入，背后压暗。 */
.card-action-backdrop { position: fixed; inset: 0; z-index: 2200; display: flex; align-items: center; justify-content: center; padding: 16px; background: oklch(0.2 0.01 255 / 0.28); animation: card-action-fade var(--ds-motion-mid) var(--ds-ease-out); }
.card-action { display: grid; gap: 12px; width: min(420px, 100%); padding: 20px 22px; border: 1px solid var(--ds-line); border-radius: var(--ds-radius-card); background: var(--ds-card); color: var(--ds-text); box-shadow: var(--ds-shadow-float); animation: card-action-pop var(--ds-motion-mid) var(--ds-ease-out); }
@keyframes card-action-fade { from { opacity: 0; } }
@keyframes card-action-pop { from { opacity: 0; transform: scale(0.97); } }
.card-action h2 { margin: 0; font-size: var(--ds-fs-card); font-weight: var(--ds-weight-medium); }
.card-action__desc { margin: 0; color: var(--ds-secondary); font-size: var(--ds-fs-caption); line-height: 1.6; }
.card-action__field { display: grid; gap: 4px; color: var(--ds-muted); font-size: var(--ds-fs-tag); }
.card-action__field em { margin-left: 6px; color: var(--ds-muted); font-style: normal; }
.card-action__field input, .card-action__field textarea { width: 100%; padding: 7px 10px; border: 1px solid var(--ds-line-strong); border-radius: var(--ds-radius); background: var(--ds-card); color: var(--ds-text); font: inherit; font-size: var(--ds-fs-body); }
.card-action__field input:focus, .card-action__field textarea:focus { outline: 2px solid var(--ds-beam); outline-offset: 1px; }
.card-action__error { margin: 0; padding: 8px 10px; border-radius: var(--ds-radius); background: var(--ds-danger-bg); color: var(--ds-danger); font-size: var(--ds-fs-caption); }
.card-action footer { display: flex; justify-content: flex-end; gap: 8px; }
.card-action footer button { height: 32px; padding: 0 14px; border-radius: var(--ds-radius); font: inherit; font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); cursor: pointer; transition: transform var(--ds-motion-fast) var(--ds-ease-out); }
.card-action footer button:active:not(:disabled) { transform: scale(0.97); }
.card-action__secondary { border: 1px solid var(--ds-line-strong); background: var(--ds-card); color: var(--ds-text); }
.card-action__primary { border: 1px solid transparent; background: var(--ds-accent); color: var(--ds-accent-contrast); }
.card-action footer button:disabled { opacity: 0.55; cursor: wait; }
@media (prefers-reduced-motion: reduce) { .card-action-backdrop, .card-action { animation: none; } }
</style>
