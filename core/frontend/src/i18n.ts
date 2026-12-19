// 显示名可配置（所有者 2026-11-13）：给人看的文字按不变的键取，通用层给通用说法，
// 企业层（@bizhub-desktop-profile/locales）只给覆盖；以后换叫法、换语言都只改文字，不改键和含义。
import { createI18n } from 'vue-i18n'
import genericZhCN from './locales/zh-CN.json'
// 英文：目前只有业务名词标准表（term）和界面动作（common）两节，未校对，默认不启用。
import genericEnUS from './locales/en-US.json'
import profileZhCN from '@bizhub-desktop-profile/locales/zh-CN.json'

type Messages = { [key: string]: string | Messages }

// 企业覆盖只能覆盖通用层已有的键，同一个键只认一份覆盖。
export function mergeMessages(base: Messages, override: Messages, path = ''): Messages {
  const merged: Messages = { ...base }
  for (const [key, value] of Object.entries(override)) {
    const at = path ? `${path}.${key}` : key
    const current = base[key]
    if (current === undefined) throw new Error(`企业层覆盖了通用层没有的显示名键：${at}`)
    if (typeof current === 'string' || typeof value === 'string') {
      if (typeof current !== typeof value) throw new Error(`显示名键的层级不一致：${at}`)
      merged[key] = value
    } else {
      merged[key] = mergeMessages(current, value, at)
    }
  }
  return merged
}

export const DISPLAY_MESSAGES = mergeMessages(genericZhCN, profileZhCN)

export const i18n = createI18n({
  legacy: false,
  locale: 'zh-CN',
  fallbackLocale: 'zh-CN',
  messages: { 'zh-CN': DISPLAY_MESSAGES, 'en-US': genericEnUS },
})
