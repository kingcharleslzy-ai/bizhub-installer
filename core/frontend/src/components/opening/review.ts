import { computed, onScopeDispose, ref, shallowRef, watch, type WatchSource } from 'vue'
import { isAxiosError } from 'axios'
import { reviewFinance, type FinanceReview } from '@/api'
import { erpnextBoot } from '@/erpnext/session'
import { writeReady } from '@/erpnext/write/gate'
import { privacyLocked } from '@/privacyMask'
import { authEpoch, hasPermission } from '@/stores/auth'

export const financeWrite = computed(() => writeReady.value && (hasPermission('sales.write') || hasPermission('procurement.write')))
export const scope = () => [location.host, erpnextBoot.value?.user, authEpoch.value, erpnextBoot.value?.default_company]
export function upload(files: File[], fields: Record<string, string> = {}) {
  const form = new FormData()
  for (const file of files) form.append('files', file)
  for (const [key, value] of Object.entries(fields)) form.set(key, value)
  return form
}
export function failure(error: unknown, applying = false) {
  const response = isAxiosError(error) ? error.response : undefined
  const detail = response?.data?.detail
  const message = typeof detail === 'string' ? detail : detail?.message || response?.data?.message
  // 只有预览变化才带回 current。业务拒绝同样用 409，保留负责方的处理要求。
  if (response?.status === 409 && detail?.current) return (message || '账上或文件有变化') + '。请重新预览。'
  if (applying && (!response || response.status >= 500)) return '提交结果未知，请先核对账上记录，再重新预览。'
  if (message) return String(message)
  if (response?.status === 422) return '资料不完整或格式不符，请核对后再预览。'
  return '这次没读到，请稍后重试。'
}

// 表单一动即废弃整份预览。在途结果也只属于发起时的账号、公司、文件和条件。
export function useReview<P, R>(input: WatchSource, request: () => { action: FinanceReview; data: FormData | Record<string, unknown> }) {
  const preview = shallowRef<P & { preview_hash: string }>()
  const result = shallowRef<R>()
  const error = ref('')
  const busy = ref(false)
  let version = 0
  function reset() {
    version++
    preview.value = undefined
    result.value = undefined
    error.value = ''
  }
  watch([input, () => scope(), writeReady, privacyLocked], reset, { deep: true, flush: 'sync' })
  onScopeDispose(reset)
  async function submit(apply = false) {
    if (busy.value || !writeReady.value || privacyLocked.value) return
    const hash = apply ? preview.value?.preview_hash : undefined
    if (apply && (!hash || result.value)) return
    const current = version
    busy.value = true
    error.value = ''
    result.value = undefined
    if (!apply) preview.value = undefined
    try {
      const { action, data } = request()
      const response = await reviewFinance(action, data, hash)
      if (current !== version) return
      if (apply) result.value = response.data
      else if (response.data?.preview_hash) preview.value = response.data
      else error.value = '缺少预览凭据，请重新预览。'
    } catch (cause) {
      if (current !== version) return
      preview.value = undefined
      error.value = failure(cause, apply)
    } finally { busy.value = false }
  }
  return { preview, result, busy, error, reset, submit }
}
