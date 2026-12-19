// 运行状态、微信推送两页直读 ERPNext（照消息块第二条线 11-29 定的口径）：
// - 发出、收到的微信（早报、晚报、考勤条、运行告警、私聊问答）记在往来记录里，类型“聊天”，
//   来源键 wechat_out|wechat_in:<类型>:<轻重>:<来源>:<身份>；投递状态用自带 delivery_status；
//   发给谁看 recipients，私聊问题看 sender_full_name；发送出错另有报错日志挂在那条往来记录上。
// - 运行状态平常成功不留记录，页面看一段时间内的报错日志（按标题合并计数）和发出的运行告警。
// 老推送记录没搬进往来记录，最早只到这次切换以后。
import type { Ref } from 'vue'
import { useCall, useDoc, useList } from 'frappe-ui'

export interface WechatRecord {
  name: string
  subject: string
  content?: string | null
  sent_or_received: string
  recipients?: string | null
  sender_full_name?: string | null
  communication_date: string
  delivery_status?: string | null
  bizhub_source_key: string
  creation: string
}

const WECHAT_FIELDS: (keyof WechatRecord)[] = ['name', 'subject', 'content', 'sent_or_received', 'recipients', 'sender_full_name',
  'communication_date', 'delivery_status', 'bizhub_source_key', 'creation']

export function parseWechatKey(key: string) {
  const [prefix = '', kind = '', severity = '', source = '', identity = ''] = String(key || '').split(':')
  return { inbound: prefix === 'wechat_in', kind, severity: severity || 'info', source, identity }
}

// 站点时间是北京时间、不带时区：补上时区，页面里按北京时间显示。
function siteIso(value?: string | null) {
  const text = String(value || '').trim()
  return text ? `${text.slice(0, 19).replace(' ', 'T')}+08:00` : null
}

// 投递状态 → 页面里认的发送状态（“failed” 开头算没发出去，“pending” 是等着发）。
const STATUS_OF_DELIVERY: Record<string, string> = {
  Sent: 'sent', Sending: 'pending', Scheduled: 'pending', Rejected: 'failed_rejected', Expired: 'failed_expired', Error: 'failed',
}
export const DELIVERY_LABELS: Record<string, string> = {
  Sent: '已发', Sending: '发送中', Rejected: '没发（被拦或通道没准备好）', Scheduled: '排着重发', Expired: '重发用完', Error: '出错',
}

/** 一条往来记录 → 推送页认的一件事（类型、方向、对方、轻重、发送状态、正文、时间）。 */
export function wechatEvent(record: WechatRecord) {
  const parsed = parseWechatKey(record.bizhub_source_key)
  const inbound = parsed.inbound || record.sent_or_received === 'Received'
  const delivery = String(record.delivery_status || '')
  const at = siteIso(record.communication_date)
  return {
    id: record.name,
    event_type: parsed.kind || 'outbound_reply',
    direction: inbound ? 'inbound' : 'outbound',
    recipient_name: (inbound ? record.sender_full_name : record.recipients) || '',
    severity: parsed.severity,
    status: inbound ? 'received' : STATUS_OF_DELIVERY[delivery] || 'failed',
    delivery,
    content: record.content || '',
    sent_at: !inbound && delivery === 'Sent' ? at : null,
    received_at: inbound ? at : null,
    created_at: at || siteIso(record.creation),
    error: !inbound && ['Rejected', 'Expired', 'Error'].includes(delivery) ? DELIVERY_LABELS[delivery] : '',
  }
}

/** 推送记录，最新的在前，一次 100 条，“看更早的”接着往下读。 */
export function useWechatRecords() {
  return useList<WechatRecord>({
    doctype: 'Communication',
    fields: WECHAT_FIELDS,
    filters: { communication_medium: 'Chat', bizhub_source_key: ['like', 'wechat_%'] } as never,
    orderBy: 'communication_date desc, name desc',
    limit: 100,
    cacheKey: ['desktop-supervisor-wechat'],
  })
}

export interface ErrorLogRow {
  name: string
  method: string | null
  creation: string
  reference_doctype?: string | null
  reference_name?: string | null
}

export interface ErrorLogGroupRow {
  method: string | null
  n: number
  last: string
}

/**
 * 近几天的报错日志按标题分组计数（运行状态“出过的错”）。服务器分组计数，给真实总数，不受读取条数限制；
 * 读报错日志要系统管理员权限，所有者有。
 */
export function useErrorLogGroups(since: Ref<string>, key: string) {
  return useCall<ErrorLogGroupRow[], Record<string, unknown>>({
    url: '/api/v2/method/frappe.client.get_list',
    method: 'POST',
    params: () => ({
      doctype: 'Error Log',
      fields: ['method', { COUNT: 'name', as: 'n' }, { MAX: 'creation', as: 'last' }],
      filters: [['creation', '>=', since.value]],
      group_by: 'method',
      order_by: 'method asc',
      limit_page_length: 200,
    }),
    cacheKey: ['desktop-supervisor-error-groups', key, since.value],
  })
}

/** 最近一条报错日志：详情里给出错全文用。 */
export function useLatestErrorLog(since: Ref<string>) {
  return useList<ErrorLogRow>({
    doctype: 'Error Log',
    fields: ['name', 'method', 'creation'],
    filters: () => ({ creation: ['>=', since.value] }) as never,
    orderBy: 'creation desc',
    limit: 1,
    cacheKey: ['desktop-supervisor-error-latest'],
  })
}

/** 一条报错日志的全文：选中才读。 */
export function useErrorLog(name: string) {
  return useDoc<{ name: string; method: string | null; error: string | null; creation: string }>({ doctype: 'Error Log', name })
}

/** 一条推送的发送出错记录（报错日志挂在那条往来记录上）。 */
export function useSendErrors(name: string) {
  return useList<ErrorLogRow>({
    doctype: 'Error Log',
    fields: ['name', 'method', 'creation'],
    filters: { reference_doctype: 'Communication', reference_name: name } as never,
    orderBy: 'creation desc',
    limit: 20,
    cacheKey: ['desktop-supervisor-send-errors', name],
  })
}
