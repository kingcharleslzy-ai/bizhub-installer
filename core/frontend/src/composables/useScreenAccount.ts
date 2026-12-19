// 按角色落脚的账号（电视专属角色，企业在 routes.ts 的 DESKTOP_ROLE_LANDINGS 配）在各页上的电视用法：
// 普通页面跟大屏同一个小眼睛遮关键数字；闲置到点自动重新上锁（在别的页面同时回落脚页）；遥控器返回键回落脚页。
import { computed, onBeforeUnmount, onMounted, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { authEpoch, roleLanding } from '@/stores/auth'
import { hideSensitive, sensitiveVisible, setPageMasking } from '@/privacyMask'

const ACTIVITY_EVENTS = ['pointerdown', 'keydown', 'wheel', 'touchstart'] as const
// 安卓网页里遥控器返回键多半不交给网页；交给的话是这两个键名之一。
const BACK_KEYS = new Set(['GoBack', 'BrowserBack'])

export function useScreenAccount() {
  const route = useRoute()
  const router = useRouter()
  const landing = computed(() => {
    void authEpoch.value
    return roleLanding()
  })
  let idleTimer: number | null = null

  function clearIdle() {
    if (idleTimer !== null) window.clearTimeout(idleTimer)
    idleTimer = null
  }

  function goLanding() {
    const target = landing.value
    if (!target) return
    hideSensitive()
    if (route.path !== target.path) void router.push(target.path)
  }

  function armIdle() {
    clearIdle()
    const minutes = landing.value?.idleReturnMinutes
    if (!minutes) return
    const onLanding = route.path === landing.value?.path
    // 停在落脚页且已处于锁定状态时无需重复定时；解锁后或在其它页面时闲置到点自动重锁（非落脚页同步回大屏）。
    if (onLanding && !sensitiveVisible.value) return
    idleTimer = window.setTimeout(goLanding, minutes * 60_000)
  }

  function onKeydown(event: KeyboardEvent) {
    if (!landing.value || !BACK_KEYS.has(event.key)) return
    const tvBack = (window as Window & { __bizhubTvBack?: () => boolean }).__bizhubTvBack
    if (tvBack) {
      if (tvBack()) event.preventDefault()
      return
    }
    if (route.path !== landing.value.path) {
      event.preventDefault()
      goLanding()
    }
  }

  watch(landing, (value) => {
    setPageMasking(Boolean(value))
    if (!value) hideSensitive()
  }, { immediate: true })
  watch([landing, () => route.path, sensitiveVisible], armIdle, { immediate: true })

  onMounted(() => {
    for (const name of ACTIVITY_EVENTS) window.addEventListener(name, armIdle, { passive: true })
    window.addEventListener('keydown', onKeydown)
  })
  onBeforeUnmount(() => {
    clearIdle()
    for (const name of ACTIVITY_EVENTS) window.removeEventListener(name, armIdle)
    window.removeEventListener('keydown', onKeydown)
  })

  return { landing }
}
