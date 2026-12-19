import { MODULE_HISTORY_CONFIG } from '@bizhub-desktop-profile/pageConfig'

// 模块历史异常（?history=<模块>）认得的模块：通用模块写在这里，企业自己的模块（名字、返回地址）由企业定制层的配置补上。
export type ModuleHistoryEntry = { module: string; label: string; path: string }

const HISTORY_MODULES: Record<string, ModuleHistoryEntry> = {
  sales: { module: 'sales', label: '销售', path: '/sales/anomalies' },
  inventory: { module: 'inventory', label: '库存', path: '/inventory/anomalies' },
  wechat: { module: 'wechat', label: '公司动态', path: '/messages' },
  system: { module: 'system', label: '系统运行', path: '/agents?agent=models' },
  ...MODULE_HISTORY_CONFIG.modules,
}

export function moduleHistoryOf(value: unknown): ModuleHistoryEntry | undefined {
  return HISTORY_MODULES[String(Array.isArray(value) ? value[0] : value || '')]
}
