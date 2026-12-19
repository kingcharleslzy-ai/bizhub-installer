export interface ConsumablesConfig {
  warehouses: { label: string; name: string }[]
  stockEntryTypes: string[]
}

export interface Warehouse {
  name: string
  warehouse_name: string
}

export interface Item {
  name: string
  item_name: string
  stock_uom: string
  disabled: 0 | 1
}

export interface EntryType {
  name: string
  purpose: 'Material Receipt' | 'Material Issue' | 'Material Transfer'
}

export interface Movement {
  name: string
  item_code: string
  stock_uom: string
  actual_qty: number
  qty_after_transaction: number
  posting_date: string
  posting_time: string
  voucher_type: 'Stock Entry' | 'Stock Reconciliation'
  voucher_no: string
}

export interface CountLine {
  item_code: string
  warehouse: string
  quantity_difference: number
}
