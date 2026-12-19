// 大屏（设计规矩“大屏”形态，所有者 2026-11-30“按草图改”）：骨架在通用层，企业只给这份配置——
// 公司那一行的说法、看哪几家电费户头、哪几个健康项算邮件、隐私遮挡遮哪几个数、图上的几个词、工序上什么色。
// 没给的项用这里的通用默认；企业层不另写大屏页面。

/** 工序颜色名（对应大屏的几种色）：ember 火光、laser 主色、laser-dim 暗主色、ink-2 中性亮。 */
export type BigScreenTone = 'ember' | 'laser' | 'laser-dim' | 'ink-2'

export interface BigScreenConfig {
  /** 标题下一行：“生产控制屏 · A · B 产品”，products 那几个词加亮。 */
  subtitle: { lead: string; products: string[]; noun: string }
  /** 控制室接口没给标题时用的标题。 */
  fallbackTitle: string
  /** 电费户头的简称：户头名里含哪个词就简写成哪个；状态栏写“简称 余额”。 */
  electricityShortNames: string[]
  /** 邮件：哪些健康项算邮件同步、哪些告警词算邮件，事实报表快照过期时那句话。 */
  mail: { coverageNames: string[]; alertKeywords: string[]; factReportStale: string }
  /** 隐私遮挡：除了大数字，每栏还要遮哪几个小数（按栏位名），或数里带哪个量词就遮。 */
  maskedMetrics: Array<{ module: string; labels?: string[]; valueIncludes?: string }>
  /** 图上的几个词：每日柱子说的是什么、按规格占比条说的是什么及单位、两类应收各叫什么。 */
  words: { dailyBars: string; specShare: string; specUnit: string; receivableA: string; receivableB: string }
  /** 工序上色：工序名里含这些词就用这个色；火光色的那几格会“呼吸”。 */
  stageTones: Array<{ pattern: string; tone: BigScreenTone }>
}

export const DEFAULT_BIG_SCREEN_CONFIG: BigScreenConfig = {
  subtitle: { lead: '控制屏', products: [], noun: '' },
  fallbackTitle: '控制屏',
  electricityShortNames: [],
  mail: { coverageNames: ['邮件同步'], alertKeywords: ['邮件', 'mail', 'outlook'], factReportStale: '邮件快照待刷新' },
  maskedMetrics: [],
  words: { dailyBars: '每日产出', specShare: '库存', specUnit: ' 件', receivableA: '甲类', receivableB: '乙类' },
  stageTones: [],
}

export function withBigScreenDefaults(config?: Partial<BigScreenConfig>): BigScreenConfig {
  const base = DEFAULT_BIG_SCREEN_CONFIG
  return {
    ...base,
    ...config,
    subtitle: { ...base.subtitle, ...config?.subtitle },
    mail: { ...base.mail, ...config?.mail },
    words: { ...base.words, ...config?.words },
  }
}
