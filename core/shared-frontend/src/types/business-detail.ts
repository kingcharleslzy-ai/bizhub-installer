export type BusinessDetailField = {
  key: string
  label: string
  value: unknown
  tone?: 'default' | 'success' | 'warning' | 'danger' | 'muted'
}

export type BusinessDetailColumn = {
  field: string
  label: string
  align?: 'left' | 'center' | 'right'
}

export type BusinessDetailSection = {
  key: string
  title: string
  summary?: string | null
  fields?: BusinessDetailField[]
  columns?: BusinessDetailColumn[]
  rows?: Array<Record<string, unknown>>
  emptyLabel?: string
}

export type BusinessEvidenceItem = {
  key: string
  title?: string
  alt?: string
  meta?: string
  previewSource?: string | null
  originalSource: string
}

export type BusinessCapability = {
  key: string
  label: string
  enabled: boolean
  reason?: string | null
}

export type BusinessDetailModel = {
  key: string
  title: string
  subtitle?: string | null
  sections: BusinessDetailSection[]
  evidence?: BusinessEvidenceItem[]
  capabilities?: BusinessCapability[]
}
