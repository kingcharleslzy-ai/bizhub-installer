import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { normalizeLedgerChannel, type LedgerChannel } from './documents'

export function useProcurementRoute() {
  const route = useRoute()
  const router = useRouter()
  function value(key: string) {
    const query = route.query[key]
    return (Array.isArray(query) ? query[0] : query) || ''
  }
  function set(patch: Record<string, string | undefined>) {
    void router.replace({ query: { ...route.query, ...patch } })
  }
  const channel = computed<LedgerChannel>(() => normalizeLedgerChannel(route.query.channel))
  function setChannel(next: string) {
    const normalized = normalizeLedgerChannel(next)
    set({ channel: normalized || undefined, sel: undefined })
  }
  const search = computed(() => value('q'))
  const draft = ref(search.value)
  watch(search, (next) => { draft.value = next })
  function applySearch() {
    set({ q: draft.value.trim() || undefined })
  }
  return { value, set, channel, setChannel, search, draft, applySearch }
}
