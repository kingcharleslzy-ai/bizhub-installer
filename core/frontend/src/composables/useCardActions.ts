import { ref } from 'vue'

export type CardActionField = {
  key: string
  label: string
  type?: 'text' | 'date' | 'textarea'
  inputmode?: 'decimal'
  required?: boolean
  value?: string
  placeholder?: string
}

export type CardActionRequest = {
  title: string
  description?: string
  fields: CardActionField[]
  confirmLabel: string
  run: (values: Record<string, string>) => Promise<unknown>
}

export const activeCardAction = ref<(CardActionRequest & { resolve: (saved: boolean) => void }) | null>(null)

// 弹出操作框；保存成功 resolve(true)，关掉 resolve(false)。
export function requestCardAction(request: CardActionRequest): Promise<boolean> {
  activeCardAction.value?.resolve(false)
  return new Promise((resolve) => {
    activeCardAction.value = { ...request, resolve }
  })
}

export function finishCardAction(saved: boolean) {
  const current = activeCardAction.value
  activeCardAction.value = null
  current?.resolve(saved)
}
