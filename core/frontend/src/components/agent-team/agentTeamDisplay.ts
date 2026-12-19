// 智能助手页（电脑、手机共用）的读数说法：数字、时间、状态各一处写法。
import type { ComputedRef, InjectionKey } from 'vue'
import type { AgentActivity, AgentChannel, AgentEffort, AgentModelOption, AgentSummary, AgentTier, AgentUsageTotal } from '@/api'
import type { NavBadge } from '@/composables/useNavBadges'
import type { OfficeRoom } from './AgentOffice.vue'

export const ROLE_GROUPS: Record<string, string> = {
  supervisor: '统筹', director: '问答', brief: '简报', reader: '读单', visual: '复核', office: '归档',
}

export function tierOf(agent: Pick<AgentSummary, 'tier' | 'kind'>): AgentTier {
  if (agent.tier === 'foreground_team' || agent.tier === 'background_pipeline') return agent.tier
  return agent.kind === 'supervisor' || agent.kind === 'director'
    ? 'foreground_team'
    : 'background_pipeline'
}

export function tierLabel(tier: AgentTier | undefined): string {
  return tier === 'foreground_team' ? '前台问答' : '后台流水线岗位'
}

export function countText(value: number | null | undefined): string {
  if (value == null) return '—'
  return value.toLocaleString('zh-CN')
}

// 字数按模型计费的词元数计：一万以上写“万”。
export function tokenText(value: number | null | undefined): string {
  if (value == null) return '—'
  if (value >= 100_000_000) return `${(value / 100_000_000).toFixed(2)} 亿`
  if (value >= 10_000) return `${(value / 10_000).toFixed(value >= 1_000_000 ? 0 : 1)} 万`
  return value.toLocaleString('zh-CN')
}

export function totalTokens(total: AgentUsageTotal | null | undefined): number {
  return (total?.input_tokens || 0) + (total?.output_tokens || 0)
}

export function msText(value: number | null | undefined): string {
  if (value == null) return '—'
  return value >= 10_000 ? `${(value / 1000).toFixed(1)} 秒` : `${value.toLocaleString('zh-CN')} 毫秒`
}

export function whenText(value: string | null | undefined, today: string): string {
  if (!value) return '—'
  const day = value.slice(0, 10)
  const time = value.slice(11, 16)
  if (day === today) return `今天 ${time}`
  return `${day.slice(5)} ${time}`.trim()
}

export function modelName(model: AgentModelOption | null | undefined): string {
  return model ? model.label : '不设备用'
}

export function channelTone(status: string | undefined): 'done' | 'error' | 'notice' | 'info' {
  if (status === 'ok') return 'done'
  if (status === 'rejected' || status === 'down') return 'error'
  if (status === 'unconfigured') return 'notice'
  return 'info'
}

export function agentState(agent: AgentSummary): { label: string; tone: 'done' | 'error' | 'notice' | 'info' } {
  const primary = agent.route.primary
  if (!primary) return { label: '未设主模型', tone: 'error' }
  if (primary.channel_status === 'ok') return { label: '主模型渠道正常', tone: 'done' }
  if (agent.route.fallback?.channel_status === 'ok') return { label: '主模型不通，走备用', tone: 'notice' }
  return { label: `主模型${primary.channel_status_zh || '不通'}`, tone: 'error' }
}

export function channelModels(channel: AgentChannel): string {
  return channel.models.map((model) => model.label).join('、') || '—'
}

// 各模型思考等级的统一中文说法（与后端 agent_model_routing.EFFORT_LABELS_ZH 同源）。
export const EFFORT_LABELS: Record<AgentEffort, string> = {
  none: '不思考',
  low: '快',
  medium: '标准',
  high: '深',
  xhigh: '最深',
  max: '最深',
}
const EFFORT_RANK: Record<AgentEffort, number> = {
  none: 0,
  low: 1,
  medium: 2,
  high: 3,
  xhigh: 4,
  max: 4,
}
const FALLBACK_EFFORTS: Array<{ key: AgentEffort; label: string }> = [
  { key: 'low', label: EFFORT_LABELS.low },
  { key: 'medium', label: EFFORT_LABELS.medium },
  { key: 'high', label: EFFORT_LABELS.high },
  { key: 'xhigh', label: EFFORT_LABELS.xhigh },
]
export function effortName(value: string | null | undefined): string {
  if (!value) return '—'
  return EFFORT_LABELS[value as AgentEffort] || '—'
}
export function modelEffortOptions(
  model: Pick<AgentModelOption, 'efforts' | 'effort_options'> | null | undefined,
): Array<{ key: AgentEffort; label: string }> {
  if (model?.effort_options?.length) {
    return model.effort_options.map((item) => ({ key: item.key, label: item.label || effortName(item.key) }))
  }
  if (model?.efforts?.length) {
    return model.efforts.map((key) => ({ key, label: effortName(key) }))
  }
  return FALLBACK_EFFORTS
}
export function nearestEffort(
  current: AgentEffort | '' | null | undefined,
  options: Array<{ key: AgentEffort; label: string }>,
): AgentEffort | '' {
  if (!options.length) return ''
  if (current && options.some((item) => item.key === current)) return current
  const targetRank = current && current in EFFORT_RANK ? EFFORT_RANK[current] : 3
  let best = options[0]!
  for (const item of options.slice(1)) {
    const bestRank = EFFORT_RANK[best.key] ?? 0
    const itemRank = EFFORT_RANK[item.key] ?? 0
    const diff = Math.abs(itemRank - targetRank) - Math.abs(bestRank - targetRank)
    if (diff < 0 || (diff === 0 && itemRank > bestRank)) best = item
  }
  return best.key
}

// 房间牌子上的实话：卡住（主模型不通又没有可用的备用）、正在干活、待命。
// 后端还没给“正在干什么”时，两分钟内有过调用就算在干活。
const RECENT_MS = 2 * 60 * 1000
export type RoomState = { state: 'work' | 'idle' | 'stuck'; text: string }
export function roomState(agent: AgentSummary, activity: AgentActivity | null | undefined, today: string, now = Date.now()): RoomState {
  const health = agentState(agent)
  if (health.tone === 'error') return { state: 'stuck', text: `卡住了：${health.label}` }
  const last = agent.usage.week.last_at
  if (activity) {
    if (activity.busy) return { state: 'work', text: activity.text || '正在干活' }
  } else if (last && now - Date.parse(last) < RECENT_MS) {
    return { state: 'work', text: '正在干活' }
  }
  if (!last) return { state: 'idle', text: '待命' }
  const time = last.slice(0, 10) === today ? last.slice(11, 16) : whenText(last, today)
  return { state: 'idle', text: `待命 · ${time}` }
}

// 总管和简报是两个独立岗位，但共用总管室（所有者 12-08、12-12：不单开简报室把设备间挤到下一层）。
// 房里状态取最要紧的那位：卡住 > 要留意 > 在干活 > 待命；点进去先开排在前面的那位，同屋的在卡片里切换。
const STATE_RANK: Record<OfficeRoom['state'], number> = { stuck: 3, watch: 2, work: 1, idle: 0 }
export function shareRooms(rooms: OfficeRoom[]): OfficeRoom[] {
  const groups = new Map<string, OfficeRoom[]>()
  const supervisor = rooms.find((room) => room.id === 'supervisor')
  for (const room of rooms) {
    const name = room.id === 'director-brief' && supervisor ? supervisor.room : room.room
    groups.set(name, [...(groups.get(name) || []), room])
  }
  return [...groups.values()].map(([first, ...rest]): OfficeRoom => {
    if (!rest.length) return { ...first!, members: [first!.id] }
    const group = [first!, ...rest]
    const lead = group.reduce((best, room) => (STATE_RANK[room.state] > STATE_RANK[best.state] ? room : best))
    return { ...first!, state: lead.state, text: lead.text, members: group.map((room) => room.id),
      label: [first!.room, ...group.map((room) => room.label.split('，').slice(1).join('，'))].join('；') }
  })
}
// 选中的助手落在哪间房（同屋的那几位都点亮同一间）。
export function roomOf(rooms: OfficeRoom[], id: string | null | undefined): string | null {
  if (!id) return null
  return rooms.find((room) => room.id === id || room.members?.includes(id))?.id || id
}

// 设备间房牌：模型通道通不通（“5 条通道，5 条通”读着像没写完，改成都通 / 几条不通）。
export function channelText(summary: { channels_total: number; channels_connected: number }): string {
  const down = summary.channels_total - summary.channels_connected
  return down > 0 ? `${summary.channels_total} 条通道，${down} 条不通` : `${summary.channels_total} 条通道都通`
}

// 侧栏“智能助手”角标数的是哪几件事：应用壳读到什么就把同一份交给智能助手页，
// 页面在设备间门牌和卡片里逐件列出来，不另读一份，免得角标亮着页面上找不到（所有者 12-06）。
export type AiBadgeAlert = { severity?: string; module?: string; title?: string; message?: string; detected_at?: string }
export type AiBadgeReasons = {
  // 运行检查里还在响的告警（严重和提醒两级），角标的数就是它们的条数。
  alerts: AiBadgeAlert[]
  // 外部来源在“异常和关注”里待处理的件数。
  sync: NavBadge | null
  // 告警没读到：角标显示“!”。
  failed: boolean
}
export const aiBadgeKey: InjectionKey<ComputedRef<AiBadgeReasons>> = Symbol('aiBadge')
