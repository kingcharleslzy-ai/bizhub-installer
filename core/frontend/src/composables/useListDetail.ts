import { computed, onBeforeUnmount, onMounted } from 'vue'
import { useRoute, useRouter } from 'vue-router'

// 列表+详情通用组合函数：选中项写进地址栏（刷新/分享可还原），返回时恢复滚动与筛选。
// - 选中项：query 参数（默认 sel），select/clear 后地址栏可还原
// - 筛选：调用方把筛选也放进 query（如 ?room=、?filter=），返回本页时自动恢复
// - 滚动：离开页面前记住滚动容器位置，回到同一页时还原
const scrollMemory = new Map<string, number>()

export function useListDetail(options?: {
  param?: string
  scrollContainer?: () => HTMLElement | null
}) {
  const param = options?.param ?? 'sel'
  const route = useRoute()
  const router = useRouter()
  const getContainer = options?.scrollContainer

  const selectedKey = computed<string>(() => String(route.query[param] ?? ''))

  function select(key: string) {
    const query: Record<string, string> = {}
    for (const [name, value] of Object.entries(route.query)) {
      if (value != null) query[name] = String(value)
    }
    query[param] = key
    // 从列表打开详情记一条历史，浏览器“返回”先关详情；详情之间切换只替换，不堆历史（#1205/#1207）。
    void (selectedKey.value ? router.replace({ query }) : router.push({ query }))
  }

  function clear() {
    if (route.query[param] === undefined) return
    const query = { ...route.query }
    delete query[param]
    // 上一条历史正好是没开详情的本页：退回去，避免“关了详情再按返回又打开它”。
    if (window.history.state?.back === router.resolve({ query }).fullPath) {
      router.back()
      return
    }
    void router.replace({ query })
  }

  function rememberScroll() {
    const container = getContainer?.()
    if (container) scrollMemory.set(route.path, container.scrollTop)
  }

  onMounted(() => {
    const container = getContainer?.()
    if (container) container.scrollTop = scrollMemory.get(route.path) ?? 0
    window.addEventListener('pagehide', rememberScroll)
  })

  onBeforeUnmount(() => {
    rememberScroll()
    window.removeEventListener('pagehide', rememberScroll)
  })

  return { selectedKey, select, clear }
}
