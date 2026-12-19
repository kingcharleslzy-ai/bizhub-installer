import { reactive } from 'vue'
import { escapeRegExp } from './businessText'
import { dataVersionSync, getSpecReportLabels } from '../api'
// 规格的报表口径只由服务端按已登记目录给（与后端报表同一函数）；页面不再自带归组规则。
// 还没拿到的写法先按原文显示，拿到后响应式刷新。
const reportLabels = reactive(new Map<string, string>())
const pendingSpecs = new Set<string>()
let generation = 0
const stopVersionListener = dataVersionSync.onChange(() => {
  generation++
  reportLabels.clear()
})
if (import.meta.hot) import.meta.hot.dispose(stopVersionListener)
let flushTimer: ReturnType<typeof setTimeout> | null = null

function requestReportLabel(text: string) {
  pendingSpecs.add(text)
  if (flushTimer) return
  flushTimer = setTimeout(async () => {
    const specs = [...pendingSpecs].slice(0, 200)
    specs.forEach((spec) => pendingSpecs.delete(spec))
    flushTimer = null
    const requestedGeneration = generation
    try {
      const { data } = await getSpecReportLabels(specs)
      if (generation === requestedGeneration) Object.entries((data?.labels || {}) as Record<string, string>).forEach(([raw, label]) => reportLabels.set(raw, label))
    } catch {
      // Keep the fallback for this render. A later request can retry.
    }
    const next = pendingSpecs.values().next()
    if (!next.done) requestReportLabel(next.value)
  }, 0)
}

export function normalizeSpec(value: unknown): string {
  const text = String(value || '').trim()
  if (!text) return ''
  const label = reportLabels.get(text)
  if (label !== undefined) return label
  if (!pendingSpecs.has(text)) requestReportLabel(text)
  return text.replace(/[×xX]/g, '*').replace(/\s+/g, '')
}

// 规格显示统一 × 分隔（与 #834 公司动态后端 _spec_text 同一规则）：
// 7*7*5 → 7×7×5，6.6.3 → 6×6×3。
const SPEC_SEPARATOR_RE = /[*xX×＊]/g
const DOTTED_SPEC_RE = /^\d+\.\d+\.\d+$/

export function formatSpecText(value: unknown): string {
  const text = String(value ?? '').trim()
  if (!text) return ''
  if (DOTTED_SPEC_RE.test(text)) return text.split('.').join('×')
  return text.replace(SPEC_SEPARATOR_RE, '×')
}

export function specMatcher(...names: string[]) {
  const alternatives = names.filter(Boolean).map(name => escapeRegExp(formatSpecText(name))).join('|')
  const pattern = alternatives && new RegExp(`(?:^|[^0-9])(?:${alternatives})(?![.0-9])`)
  return (value: string) => Boolean(pattern && pattern.test(formatSpecText(value).replace(/\s+/g, '')))
}
