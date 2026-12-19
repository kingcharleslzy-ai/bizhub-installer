// 不带企业层时的企业登记出口（只用于验证通用底座，不发布）：没有企业登记可核对，
// 路由和导航原样放行；规格词、业务说法为空。企业层的同名文件由生成器写出。
export const BUSINESS_TEXT_LABELS: Record<string, string> = {}
export const BUSINESS_TEXT_TOKEN_PATTERNS: ReadonlyArray<{ tokenKey: string, prefix: string, suffix: string, embeddedInFreeText: boolean }> = []
export const BUSINESS_TEXT_HIDDEN_TECHNICAL_PREFIXES: readonly string[] = []

export function resolveDesktopRoutes<T extends { path: string }>(routes: readonly T[]): T[] {
  return [...routes]
}
