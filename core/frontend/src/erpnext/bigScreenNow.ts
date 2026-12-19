import { computed, type Ref } from 'vue'
import { PRIVACY_MASK_TEXT, maskMetricText } from '@/privacyMask'

export interface NowPin { key: string; tone: 'red' | 'amber'; text: string; route: string; pinned?: boolean }
export interface NowBeltItem { key: string; time: string; text: string; route: string }

export interface ControlRoomNow {
  pins: NowPin[]
  belt: (NowBeltItem & { amount: number | null })[]
  pins_unknown: boolean
  belt_unknown: boolean
}

const PIN_LIMIT = 3
const money = (value: number) => (Math.abs(value) >= 10_000
  ? `${(value / 10_000).toLocaleString('zh-CN', { maximumFractionDigits: 1 })} 万`
  : value.toLocaleString('zh-CN', { maximumFractionDigits: 2 }))

export function beltOf(rows: ControlRoomNow['belt'], masked: boolean): NowBeltItem[] {
  return rows.map(({ amount, text, ...row }) => {
    const total = amount ? money(amount) : ''
    return { ...row, text: [text, masked && total ? PRIVACY_MASK_TEXT : total].filter(Boolean).join(' · ') }
  })
}

/** The existing control-room response owns data access for every screen identity. */
export function useBigScreenNow(feed: Readonly<Ref<ControlRoomNow | null>>, extraRed: Ref<NowPin[]>, masked: Readonly<Ref<boolean>>) {
  const pinsAll = computed(() => [...extraRed.value, ...(feed.value?.pins || [])]
    .sort((a, b) => Number(Boolean(b.pinned)) - Number(Boolean(a.pinned))
      || Number(b.tone === 'red') - Number(a.tone === 'red'))
    .map((pin) => masked.value ? { ...pin, text: maskMetricText(pin.text) } : pin))
  const pins = computed(() => pinsAll.value.slice(0, PIN_LIMIT))
  const morePins = computed(() => Math.max(0, pinsAll.value.length - PIN_LIMIT))
  const pinsUnknown = computed(() => feed.value?.pins_unknown ?? true)
  const belt = computed(() => beltOf(feed.value?.belt || [], masked.value))
  const beltUnknown = computed(() => feed.value?.belt_unknown ?? true)
  return { pins, morePins, pinsUnknown, belt, beltUnknown }
}
