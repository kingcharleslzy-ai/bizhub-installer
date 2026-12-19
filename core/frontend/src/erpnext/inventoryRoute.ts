import { computed, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { asOfDate } from '@/utils/inventoryAsOf'
import { siteToday } from './documents'

// 快捷日期与旧月份书签都按站点当天解读。
export function inventorySiteDay() {
  const day = siteToday()
  return new Date(Number(day.slice(0, 4)), Number(day.slice(5, 7)) - 1, Number(day.slice(8, 10)))
}

export function useInventoryRoute() {
  const route = useRoute()
  const router = useRouter()
  const routeName = route.name
  const viewQuery = shallowRef(route.query)
  watch(() => route.query, (query) => {
    if (route.name === routeName) viewQuery.value = query
  }, { flush: 'sync' })
  const current = (key: string) => {
    const value = viewQuery.value[key]
    return String((Array.isArray(value) ? value[0] : value) ?? '').trim()
  }
  function update(patch: Record<string, string | undefined>) {
    if (route.name !== routeName) return
    const query = { ...route.query }
    for (const [key, value] of Object.entries(patch)) {
      if (value) query[key] = value
      else delete query[key]
    }
    void router.replace({ query })
  }
  const search = computed(() => current('q'))
  const draft = ref(search.value)
  const searchOpen = ref(Boolean(search.value))
  watch(search, (value) => {
    draft.value = value
    if (value) searchOpen.value = true
  })
  const asOf = computed(() => asOfDate(current('as_of'), inventorySiteDay()) || siteToday())
  const pickDate = (date: string) => update({ as_of: date === siteToday() ? undefined : date })
  return { current, update, search, draft, searchOpen, asOf, pickDate }
}
