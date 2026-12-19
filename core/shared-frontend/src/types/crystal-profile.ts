import type { BusinessCardKeyNumber, BusinessCardRelated, BusinessCardStatusTone, OfficeReferences } from "./business-card"
import type { ProtectedMediaLoader } from '../composables/useProtectedMedia'

export type CrystalProfileStepKey = 'growth' | 'inbound' | 'photos' | 'pickup' | 'cutting' | 'sale' | 'exception'
export type CrystalProfileAnchorType = 'crystal' | 'stock' | 'movement' | 'receipt_detail' | 'pickup' | 'task' | 'slice' | 'sale_item' | 'growth_run'

export type CrystalProfileOpenRequest = {
  crystalId: string
  defaultStep: CrystalProfileStepKey
  anchorType?: CrystalProfileAnchorType
  anchorId?: number | null
}

export type CrystalProfileStepSummary = {
  key: CrystalProfileStepKey
  label: string
  available: boolean
  item_count: number
  media_count: number
  summary: string
}

export type CrystalProfileManifest = {
  crystal_ref: string
  type_label?: string | null
  crystal_id: string
  crystal_type: string
  instance_label: string
  state_label: string
  state_tone?: BusinessCardStatusTone | null
  inbound_date?: string | null
  weight_g?: number | null
  key_numbers?: BusinessCardKeyNumber[]
  related?: BusinessCardRelated[]
  steps: CrystalProfileStepSummary[]
}

export type CrystalProfileMedia = {
  key: string
  title: string
  kind: 'wechat' | 'office'
  preview_kind?: 'image' | 'pdf' | 'office_html' | 'unavailable'
  preview_url: string
  original_url: string
  meta?: string
}

export type CrystalProfileStep = {
  crystal_ref: string
  key: CrystalProfileStepKey
  label: string
  summary: string
  fields: Record<string, unknown>
  references?: OfficeReferences
  items: Array<{ date?: string | null; title: string; detail?: string | null; record_id?: number }>
  media: CrystalProfileMedia[]
}

export type CrystalProfileDataSource = {
  fallbackTypeLabel?: string
  loadManifest: (request: CrystalProfileOpenRequest, signal: AbortSignal) => Promise<CrystalProfileManifest>
  loadStep: (crystalRef: string, step: CrystalProfileStepKey, signal: AbortSignal) => Promise<CrystalProfileStep>
  mediaLoader: ProtectedMediaLoader
}
