// 事件卡（设计规矩“事件卡”一节，所有者 2026-11-30 批）：待审、关注、异常、公司动态里的一件事都摆成同一张卡，
// 固定六行：标题／涉及／为什么要你看／系统的判断／你能怎么办（按钮由页面给）／来源。缺哪行就不显示那行。
// 这里只把 ERPNext 原生待办（ToDo，已由 erpnext/attention.ts 的 groupTodos 并好、去掉了机器代码）摆进这六行；
// 说明里“名：值”那几行按 EVENT_ROW_LABELS 归到哪一行——企业层要认新的说法，往这张表里加，不在页面里写分支。
import { readable, plainText, type AttentionItem, type TodoComment } from '@/erpnext/attention'

export type EventRow = 'involves' | 'why' | 'judgment' | 'source'

/** 说明里的“名：值”归到哪一行（通用说法；企业层可扩充）。没登记的名字算“涉及”的一项。 */
export const EVENT_ROW_LABELS: Record<string, EventRow> = {
  对象: 'involves', 涉及: 'involves',
  原因: 'why', 为什么: 'why', 发生了什么: 'why',
  关注依据: 'judgment', 判断: 'judgment', 系统判断: 'judgment', 系统的判断: 'judgment', 为什么只关注: 'judgment', 建议: 'judgment',
  来源: 'source', 原文: 'source', 原话: 'source',
}

export interface EventSource {
  text: string
  link?: { path: string; query?: Record<string, string> }
}

export interface EventCardModel {
  title: string
  /** 涉及：几项“名：值”（对象、运单号、业务时间……）；挂的单据由页面放进卡的“涉及”插槽。 */
  involves: [label: string, value: string][]
  why: string
  judgment: string
  source: EventSource | null
}

/** 同一段话里一模一样的句子只留一句（同一个原因写两遍的老说明）。 */
function onceEach(text: string): string {
  const seen = new Set<string>()
  return text.split('\n').map((line) => line.split(/(?<=[。！？])/).filter((part) => {
    const key = part.trim()
    if (!key || seen.has(key)) return false
    seen.add(key)
    return true
  }).join('')).filter(Boolean).join('\n')
}

/** 评论里留给程序看的长串（编码数据）不上页面。 */
function humanComment(html: string | null): string {
  return readable(plainText(html))
    .replace(/[A-Za-z0-9+/=_-]{40,}/g, '')
    .split('\n')
    // 只剩英文键名、编码的行（程序留的数据行）整行不上页面；有中文的行照留。
    .filter((line) => /[\u4e00-\u9fff]/.test(line))
    .map((line) => line.replace(/[ \t　]{2,}/g, ' ').trim())
    // 去掉代码后只剩一个行名（如“来源”）的行也不要。
    .filter((line) => line && !(line.replace(/[：:]$/, '') in EVENT_ROW_LABELS))
    .join('\n')
}

const isDutyComment = (content: string | null) => /data-bizhub-duty=/.test(String(content || ''))

/** 一条待办（同一编号已并好）摆成卡。comments 是页面已读回的这几份待办下的评论（值班台的问答不算说明）。 */
export function eventFromAttention(item: AttentionItem, comments: readonly TodoComment[] = []): EventCardModel {
  const involves: [string, string][] = []
  const rows: Record<Exclude<EventRow, 'involves'>, string[]> = { why: [], judgment: [], source: [] }
  for (const [label, value] of Object.entries(item.fields)) {
    if (!value || label === item.label) continue
    const row = EVENT_ROW_LABELS[label] || 'involves'
    if (row === 'involves') involves.push([label, value])
    else rows[row].push(value)
  }
  if (item.subject && !involves.some(([, value]) => value === item.subject)) involves.unshift(['对象', item.subject])

  // 为什么：说明里的“原因”，否则说明本身（groupTodos 已去掉开头重复的标题）。
  let why = onceEach(rows.why.join('\n') || (item.reason !== item.subject ? item.reason : ''))
  let title = item.label
  // 说明只有一行、又没写“名：值”的（比如“退货案 往来方”）：那一行就是标题，经过写在待办下第一条不是值班台问答的评论里。
  const single = !Object.keys(item.fields).length && !item.reason.includes('\n')
  if (single) {
    const ids = new Set(item.rows.map((row) => row.name))
    const story = comments.find((row) => ids.has(row.reference_name) && !isDutyComment(row.content))
    title = [item.label, item.reason === item.label ? '' : item.reason].filter(Boolean).join(' ').replace(/\s+/g, ' ').trim() || item.label
    why = story ? onceEach(humanComment(story.content)) : ''
  }
  const judgment = onceEach([...rows.judgment, item.watchReason].filter(Boolean).join('\n'))
  const sourceText = rows.source.join('；')
  const link = item.referenceType === 'Communication' && item.referenceName
    ? { path: '/messages/inbox', query: { msg: item.referenceName } } : undefined
  return {
    title,
    involves,
    why,
    judgment,
    source: sourceText || link ? { text: sourceText || '原来那条消息', link } : null,
  }
}
