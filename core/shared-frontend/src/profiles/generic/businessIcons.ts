import { registerBusinessIcons, type BusinessIconPack } from '../../businessIcons'

// 不带企业层时的图标包（只用于验证通用底座，不发布）：只有通用图标，没有企业专用图标和品类专色。
export const profileBusinessIcons: BusinessIconPack = { icons: {}, textRules: [] }

export function registerProfileBusinessIcons(): void {
  registerBusinessIcons(profileBusinessIcons)
}
