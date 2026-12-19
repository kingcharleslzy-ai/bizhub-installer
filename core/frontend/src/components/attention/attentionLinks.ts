// 公司动态里的“异常”一栏转到异常和关注工作台（所有者 11-23：公司动态的“异常与关注”跳到工作台）。
// 老深链接照原意思带过去：view=attention / business_anomaly / retained_attention、status=attention、history=<模块>、
// attention_module、attention_history、attention_scope。
import type { LocationQuery, RouteLocationRaw } from 'vue-router'

export const ATTENTION_WORKBENCH_PATH = '/messages/attention'

/** 这个公司动态地址是不是在看“异常”一栏；是就给工作台的地址，不是给 null。 */
export function attentionWorkbenchTarget(query: LocationQuery): RouteLocationRaw | null {
  const view = String(query.view || '')
  const isAttention = ['attention', 'business_anomaly', 'retained_attention'].includes(view)
    || (!view && (Boolean(query.history) || String(query.status || '') === 'attention'))
  if (!isAttention) return null
  const module = String(query.attention_module || (query.history && query.history !== 'true' ? query.history : '') || '')
  const watch = query.attention_scope === 'retained' || view === 'retained_attention' || String(query.status || '') === 'attention'
  const history = query.attention_history === 'true' || Boolean(query.history)
  return {
    path: ATTENTION_WORKBENCH_PATH,
    query: { m: module || 'all', tab: watch ? 'watch' : 'anomaly', ...(history ? { history: '1' } : {}) },
  }
}
