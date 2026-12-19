import { computed, shallowRef } from 'vue'

// 全站单据卡（#4009）：点任意一张 ERPNext 单据，在客户端里看，不跳 ERPNext 后台。
// 为什么：后台在另一个网址（bos 子域），Frappe 的登录凭证只认发它的网址，跳过去要再登录；备用网址上拼出的后台地址落进客户端，显示 404；
// 手机 App 里跳别的网址会被踢到外部浏览器。页面规矩也是“点业务单据在原地滑出单据卡”。
// 宿主 ErpnextDocumentCard 在 App 里只挂一次，电脑、手机、大屏同一张。卡里点关联单据压进同一叠，可返回。
export type ErpDocumentRef = { doctype: string; name: string }

const stack = shallowRef<ErpDocumentRef[]>([])
let afterClose: (() => void) | undefined

export const activeErpDocument = computed(() => stack.value[stack.value.length - 1] || null)
export const canGoBackErpDocument = computed(() => stack.value.length > 1)

/** 打开一张单据。onClose：关卡后要做的事（从总监点开的，关卡后回到总监对话）；跳到客户端页面时不调。 */
export function openErpDocument(doctype: string, name: string, options: { onClose?: () => void } = {}) {
  const ref = { doctype: doctype.trim(), name: name.trim() }
  if (!ref.doctype || !ref.name) return
  stack.value = [ref]
  afterClose = options.onClose
}

/** 卡里点关联单据：压进当前这一叠。 */
export function pushErpDocument(doctype: string, name: string) {
  const current = activeErpDocument.value
  if (current?.doctype === doctype && current.name === name) return
  stack.value = [...stack.value, { doctype, name }]
}

export function backErpDocument() {
  if (stack.value.length > 1) stack.value = stack.value.slice(0, -1)
}

/** 关卡。leaving=true 是去了客户端页面，不回到点开它的地方。 */
export function closeErpDocument(leaving = false) {
  if (!stack.value.length) return
  const then = afterClose
  stack.value = []
  afterClose = undefined
  if (!leaving) then?.()
}
