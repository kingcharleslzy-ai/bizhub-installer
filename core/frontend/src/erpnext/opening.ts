import { computed, type MaybeRefOrGetter, toValue } from 'vue'
import { useReadResource } from '@bizhub-shared/composables/useReadResource'
import { getOpeningProgress, getTaxMatch, liveResourceKey, type TaxDirection } from '@/api'
import { hasPermission } from '@/stores/auth'
import { erpnextBoot } from './session'
import { canSeeBossFigures } from './bossFigures'

export interface SetupStep {
  step: number
  title: string
  status: 'done' | 'pending' | 'unknown'
  missing: string[]
  unknown: string[]
  facts: { currency?: string; fiscal_year?: string; time_zone?: string; hrms?: boolean; apps?: string[]
    mode?: 'undecided' | 'opened' | 'new_books'; zero_opening_confirmed?: boolean; channels?: string[]
    workflow_conflicts?: string[] }
}
interface Progress { company: string; steps: SetupStep[]; next: number | null; done: boolean }
export function useOpeningProgress() {
  const read = useReadResource<Progress>({
    key: () => canSeeBossFigures.value && erpnextBoot.value?.default_company
      ? liveResourceKey('opening-progress', { host: location.host, company: erpnextBoot.value.default_company }) : null,
    fetcher: async () => (await getOpeningProgress()).data,
    background: true,
  })
  const progress = computed(() => canSeeBossFigures.value && !read.error.value
    && read.data.value?.company === erpnextBoot.value?.default_company ? read.data.value : undefined)
  const mode = computed(() => progress.value?.steps.find(step => step.step === 5)?.facts.mode)
  const next = computed(() => progress.value?.steps.find(step => step.step === progress.value?.next))
  return { read, progress, mode, next }
}

export const taxReadable = computed(() => hasPermission('sales.read') || hasPermission('procurement.read'))
interface TaxMatch {
  direction: TaxDirection
  ticket_without_invoice: { vat_invoice: string; invoice_no: string; unallocated: string }[]
  invoice_without_ticket: { invoice: string; currency: string; unmatched: string }[]
  fully_allocated_invoices: number
  unallocated_ticket_total: string
  unmatched_invoice_total_by_currency: Record<string, string>
}
export function useTaxMatch(direction: MaybeRefOrGetter<TaxDirection>) {
  const read = useReadResource<TaxMatch>({
    key: () => taxReadable.value && erpnextBoot.value?.default_company
      ? liveResourceKey('tax-match', { host: location.host, company: erpnextBoot.value.default_company, direction: toValue(direction) }) : null,
    fetcher: async () => (await getTaxMatch(toValue(direction))).data,
    background: true,
  })
  const match = computed(() => !read.error.value && taxReadable.value && read.data.value?.direction === toValue(direction)
    ? read.data.value : undefined)
  return { read, match }
}
