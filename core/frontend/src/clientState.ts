export const STOCKTAKE_DRAFT_KEY = 'bizhub.inventory-stocktake-demo.v1'
export const USER_STATE_CLEARED_EVENT = 'bizhub:user-state-cleared'

export function clearUserScopedBrowserState() {
  if (typeof window === 'undefined') return
  window.localStorage.removeItem(STOCKTAKE_DRAFT_KEY)
  window.dispatchEvent(new Event(USER_STATE_CLEARED_EVENT))
}
