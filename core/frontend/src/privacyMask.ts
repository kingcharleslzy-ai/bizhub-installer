// 全站会议隐私模式（仅电视专属角色启用，大屏右上角与客户端顶栏共用同一开关）：
// 1. 隐私锁定（privacyLocked）时同步给 <html> 挂 data-privacy="masked"，驱动原图模糊等全局 CSS 语义遮罩；
// 2. 全站所有金额格式化函数统一收口到 maskMoneyText / maskPageNumber，输出定长 ****（绝不暴露位数、小数或零值）；
// 3. 大屏受控指标走 maskMetricText，同样输出定长 ****。
import { computed, ref, watch } from 'vue'

export const PRIVACY_MASK_TEXT = '****'

// 每次打开页面默认处于隐私遮挡态（电视开机默认保护，点小眼睛后临时解锁，闲置 5 分钟自动重锁）。
export const sensitiveVisible = ref(false)
const screenMasking = ref(false)
// 老板首屏上本人手动“遮住金额”（会议投屏、旁边有人时）：和电视角色同一套遮挡，本次打开有效，退出或刷新即恢复。
const ownerMasking = ref(false)
const pageMasking = computed(() => screenMasking.value || ownerMasking.value)

export const pageMaskingEnabled = computed(() => pageMasking.value)
export const ownerMaskingOn = computed(() => ownerMasking.value)
export const privacyLocked = computed(() => pageMasking.value && !sensitiveVisible.value)

export const sensitiveToggleLabel = computed(() => (sensitiveVisible.value ? '隐藏关键数字' : '显示关键数字'))

export function toggleSensitiveVisible() {
  sensitiveVisible.value = !sensitiveVisible.value
}

export function hideSensitive() {
  sensitiveVisible.value = false
}

/** 外壳按角色打开或关掉隐私模式（仅电视专属角色打开）。 */
export function setPageMasking(enabled: boolean) {
  screenMasking.value = enabled
}

/** 老板首屏的“遮住金额 / 显示金额”：打开即遮（不留解锁态），关上回到按角色的默认。 */
export function setOwnerMasking(enabled: boolean) {
  ownerMasking.value = enabled
  if (enabled) sensitiveVisible.value = false
}

// 同步根节点语义属性，供全局 CSS 零延迟驱动原件模糊等保护（学 Sentry / rrweb 的 data-sensitive 规范）。
watch(
  privacyLocked,
  (locked) => {
    if (typeof document === 'undefined') return
    if (locked) document.documentElement.setAttribute('data-privacy', 'masked')
    else document.documentElement.removeAttribute('data-privacy')
  },
  { immediate: true },
)

/** 将金额字符串格式化为定长掩码（带货币符号输出 ¥ ****，带“元”输出 **** 元，其余输出 ****）。 */
export function formatMaskedMoney(text: string): string {
  const raw = String(text ?? '').trim()
  if (!raw || raw === '-' || raw === '—') return raw
  if (/[¥￥]/.test(raw)) return `¥ ${PRIVACY_MASK_TEXT}`
  if (raw.endsWith('元')) return `${PRIVACY_MASK_TEXT} 元`
  return PRIVACY_MASK_TEXT
}

/** 全站金额唯一遮罩总阀门：隐私锁定时输出定长 ****，解锁或非电视角色原样返回。 */
export function maskMoneyText(text: string): string {
  return privacyLocked.value ? formatMaskedMoney(text) : text
}

/** 保留既有导出名（供模块登记与各金额排版口统一调用），与 maskMoneyText 完全等价。 */
export function maskPageNumber(text: string): string {
  return maskMoneyText(text)
}

/** 大屏受控指标定长遮罩：将所有数字段替换为定长 ****（含 0，不留位数或零值线索）。 */
export function maskMetricText(value: unknown): string {
  const raw = String(value ?? '').trim()
  if (!raw) return ''
  if (/^[−-]?\d+(?:,\d+)*(?:\.\d+)?$/.test(raw)) return PRIVACY_MASK_TEXT
  return raw.replace(/[−-]?\d+(?:,\d+)*(?:\.\d+)?/g, PRIVACY_MASK_TEXT)
}
