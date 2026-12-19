import { watch, type Ref } from 'vue'
import { useCall } from 'frappe-ui'
import type { BatchMove } from './inventory'
import type { LifecycleConfig } from '@bizhub-shared/businessIcons'

export interface LifecycleEntry {
  name: string
  stock_entry_type: string
  purpose?: string
  remarks?: string
  bizhub_source?: string
  bizhub_source_key?: string
  owner?: string
  items?: { name: string; batch_no?: string; s_warehouse?: string; t_warehouse?: string }[]
}

export const lifecycleEntryFields = ['stock_entry_type', 'purpose', 'bizhub_source', 'bizhub_source_key', 'owner',
  { items: ['name', 'batch_no', 's_warehouse', 't_warehouse'] }]

export const lifecycleOptions = [
  { value: 'sold', label: '已卖', meaning: 'done' },
  { value: 'picked', label: '已领加工', meaning: 'plan' },
  { value: 'scrapped', label: '报废', meaning: 'error' },
  { value: 'stocktake', label: '盘点出库', meaning: 'notice' },
] as const satisfies readonly { value: string; label: string; meaning: 'done' | 'plan' | 'error' | 'notice' }[]

export type Lifecycle = (typeof lifecycleOptions)[number]['value']

export function lifecycleOf(move: BatchMove, batch: string, entry: LifecycleEntry | undefined,
  config: LifecycleConfig | undefined, retained: boolean, customer?: { is_return: number; customer_name: string }) {
  if (!config || move.type_of_transaction !== 'Outward' || customer?.is_return) return
  const type = entry?.stock_entry_type || ''
  if (move.voucher_type === 'Delivery Note' || move.voucher_type === 'Sales Invoice' || config.sold.includes(type)) {
    return { ...lifecycleOptions[0], side: customer?.customer_name ? `卖给 ${customer.customer_name}` : '' }
  }
  if (move.voucher_type === 'Stock Reconciliation' && !retained) return { ...lifecycleOptions[3], side: '' }
  if (!entry) return
  const sameLine = entry.items?.find(row => row.name === move.voucher_detail_no)
  const targets = new Set((sameLine ? [sameLine] : (entry.items || []).filter(row => row.batch_no === batch))
    .filter(row => row.s_warehouse === move.warehouse && row.t_warehouse).map(row => row.t_warehouse!))
  const target = targets.size === 1 ? ([...targets][0] || '').replace(/ - [^-]+$/, '') : ''
  const side = target ? `转去${target}` : ''
  if (config.pickedWarehouses?.includes(target) || config.picked.includes(type)) return { ...lifecycleOptions[1], side }
  if (config.scrappedWarehouses?.includes(target) || config.scrapped.includes(type)
    || (entry.purpose === 'Material Issue' && !config.internalIssueSources?.some(source =>
      entry.bizhub_source === source || entry.bizhub_source_key?.startsWith(source + ':')))) {
    return { ...lifecycleOptions[2], side }
  }
}

/** 同一原生凭证类型的一批单据。用 POST 调原生列表的只读方法，单号多也不塞进地址。 */
export function useVoucherFields<T extends { name: string }>(doctype: string, fields: (string | Record<string, string[]>)[], names: Ref<string[]>, scope: unknown[]) {
  const list = useCall<T[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: () => ({
      doctype,
      fields: ['name', ...fields],
      filters: { name: ['in', names.value] },
      limit_page_length: names.value.length,
    }),
    immediate: false,
    cacheKey: ['desktop-inventory-vouchers', doctype, JSON.stringify(fields), JSON.stringify(scope)],
  })
  watch(names, (value) => {
    if (value.length) list.fetch()
  }, { immediate: true })
  return list
}
