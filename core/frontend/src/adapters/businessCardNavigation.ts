import { ref, watch } from 'vue'
import type { Router } from 'vue-router'
import type { BusinessCardOpenRequest } from '@bizhub-shared/types/business-card'
import { ensureErpnextSession } from '../erpnext/session'

const CRYSTAL_QUERY_KEY = 'crystal_card'

export const activeDesktopCrystal = ref<{ crystal: string; step: string; batch?: string } | null>(null)
let boundRouter: Router | null = null

export function closeDesktopCrystal(syncHistory = true) {
  activeDesktopCrystal.value = null
  if (!syncHistory || !boundRouter) return
  const current = boundRouter.currentRoute.value
  if (current.query[CRYSTAL_QUERY_KEY] == null) return
  const query = { ...current.query }
  delete query[CRYSTAL_QUERY_KEY]
  const target = { path: current.path, query, hash: current.hash }
  if (typeof window !== 'undefined' && window.history.state?.back === boundRouter.resolve(target).fullPath) {
    boundRouter.back()
  } else {
    void boundRouter.replace(target)
  }
}

export function openDesktopCrystal(router: Router, request: BusinessCardOpenRequest, batch?: string) {
  if (request.cardType !== 'crystal' || !router.hasRoute('crystal-profile')) return false
  const crystal = String(request.crystalRequest?.crystalId || request.recordRef || '').replace(/\s+/g, '').toUpperCase()
  if (!crystal) return false
  boundRouter = router
  void ensureErpnextSession()
  activeDesktopCrystal.value = {
    crystal,
    step: request.crystalRequest?.defaultStep || request.defaultSection || '',
    batch,
  }
  const current = router.currentRoute.value
  if (String(current.query[CRYSTAL_QUERY_KEY] || '').replace(/\s+/g, '').toUpperCase() !== crystal) {
    void router.push({
      path: current.path,
      query: { ...current.query, [CRYSTAL_QUERY_KEY]: crystal },
      hash: current.hash,
    })
  }
  return true
}

export function bindCrystalCardEvents(router: Router) {
  if (typeof window === 'undefined') return () => {}
  boundRouter = router
  const stopQuery = watch(
    () => router.currentRoute.value.query[CRYSTAL_QUERY_KEY],
    (raw) => {
      const crystal = String(Array.isArray(raw) ? raw[0] || '' : raw || '').replace(/\s+/g, '').toUpperCase()
      if (!crystal) {
        activeDesktopCrystal.value = null
        return
      }
      if (!router.hasRoute('crystal-profile')) return
      if (activeDesktopCrystal.value?.crystal === crystal) return
      void ensureErpnextSession()
      activeDesktopCrystal.value = { crystal, step: '' }
    },
    { immediate: true },
  )
  const handler = (event: Event) => {
    const detail = (event as CustomEvent<BusinessCardOpenRequest>).detail
    if (!detail || detail.cardType !== 'crystal') return
    openDesktopCrystal(router, detail)
  }
  window.addEventListener('bizhub:open-object-card', handler)
  return () => {
    stopQuery()
    window.removeEventListener('bizhub:open-object-card', handler)
    if (boundRouter === router) boundRouter = null
  }
}
