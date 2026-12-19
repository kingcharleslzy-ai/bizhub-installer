/** Shared display-only transformations; never change stored source values. */
export function maskPhone(value: unknown): string {
  return String(value ?? '').replace(/(?<!\d)(1\d{2})\d{4}(\d{4})(?!\d)/g, '$1****$2')
}

export function cleanRowText(value: unknown): string {
  return String(value ?? '')
    .replace(/[（(]\s*建议类型[^）)]*[）)]/g, '')
    .replace(/(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?/g,
      (_all, _year, month, day, hour, minute) => `${Number(month)}/${Number(day)} ${hour}:${minute}`)
    .replace(/\bOwner\b/gi, '业务模块')
    .replace(/\s*\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/g, '')
    .split(/\s*·\s*/).filter((part, index, parts) => part && parts.indexOf(part) === index).join(' · ')
    .replace(/\s{2,}/g, ' ').trim()
}

export function healthDetailText(value: unknown): string {
  return String(value || '未提供')
    .replace(/状态[：:]\s*|说明[：:]\s*/g, '')
    .replace(/Freshness[：:]\s*fresh/gi, '数据新鲜度正常')
    .replace(/Freshness[：:]\s*idle/gi, '当前为非工作时段')
    .replace(/(?:[，,]?\s*最新游标\s*)?\bseq=\d+/gi, '')
    .replace(/游标/g, '消息同步进度')
    .replace(/长轮询/g, '消息接收')
    .replace(/bridge ready/gi, '发送链路已就绪')
    .replace(/\bruntime\b/gi, '运行')
    .replace(/\bagents?\b/gi, '自动处理')
    .replace(/ClawBot\s*|WorkTool\s*/gi, '')
    .replace(/\s+/g, ' ')
    .replace(/([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, '$1').trim()
}

export function recordedAnswerText(entry: any, request: any): string {
  const questions: any[] = request?.questions || []
  const optionLabel = (qid: string, oid: string) => questions.find(q => q.question_id === qid)
    ?.options?.find((o: any) => String(o.option_id) === oid)?.label || '已选择（原选项未提供）'
  if (Array.isArray(entry?.answers) && entry.answers.length) {
    return entry.answers.map((item: any) => [item.option_id != null ? optionLabel(String(item.question_id), String(item.option_id)) : '',
      String(item.free_text || '').trim()].filter(Boolean).join(' ')).filter(Boolean).join('；')
  }
  return String(entry?.answer || '').trim().split(/\s*[;；,，/]\s*(?=q\w*=)/).map(part => {
    const pair = /^(q\w*)=(.+)$/.exec(part)
    if (!pair) return part
    return pair[2]!.startsWith('free:') ? pair[2]!.slice(5) : optionLabel(pair[1]!, pair[2]!)
  }).join('；')
}

export type PendingResource = {
  data: { value: unknown }
  initialLoading: { value: boolean }
  error: { value: unknown }
}

/** Undefined data is pending/failed, never an observed zero; refresh keeps known data. */
export function pendingReadLabel(...resources: PendingResource[]): string {
  if (resources.every(resource => resource.data.value !== undefined)) return ''
  if (resources.some(resource => resource.data.value === undefined && resource.initialLoading.value)) return '读取中'
  return resources.some(resource => resource.data.value === undefined && resource.error.value) ? '读取失败' : '—'
}

const decimalMoney = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
type MoneyMasker = (formatted: string) => string
let moneyMasker: MoneyMasker | null = null

/** 客户端启动时挂接全局金额遮罩（如电视隐私模式）；未注册时原样返回。 */
export function registerMoneyMask(masker: MoneyMasker | null) {
  moneyMasker = masker
}

// 负数用“−”（设计规矩“金额两位小数带千分位，负数用−”；12-14 实拍销售流水写成短横“-26,368.55”）。
export function formatDecimalMoney(value?: number | null) {
  const formatted = decimalMoney.format(Number(value ?? 0)).replace('-', '−')
  return moneyMasker ? moneyMasker(formatted) : formatted
}

/** 按 ERPNext 站点时区取日期。 */
export function siteDateFormatter(timeZone?: string) {
  return new Intl.DateTimeFormat('en-CA', {
    timeZone: timeZone || undefined, year: 'numeric', month: '2-digit', day: '2-digit',
  })
}

export function vatNumber(value?: string | null) {
  return !value || value.startsWith('UNNUMBERED-') ? '无号票' : value
}

/** 从批次说明或批次名提取业务编号。 */
/** 迁移批次去掉内部前缀后的后缀：in_stock 这类程序词不是实物编号，按没记编号说。后端已去前缀的批次文字也走这里。 */
export function batchSuffixLabel(suffix: string | null | undefined, missingLabel = '未记录编号'): string {
  const text = String(suffix || '').trim()
  return /^[a-z_]+$/.test(text) ? missingLabel : text
}

export function batchLabel(batch: { name: string; description?: string | null }, missingLabel = '未记录编号'): string {
  const label = ((batch.description || batch.name).split(/[＠@；]/)[0] || '').trim()
  const name = (batch.name.split(/[＠@；]/)[0] || '').trim()
  // 迁移批次为同货品加了内部前缀。有些批次的说明只有货品名，或迁移后缀是 in_stock 这类程序词。
  const migrated = name.match(/^BOS-INV-[a-f0-9]+:(.+)$/i)
  if (migrated) {
    const code = label.match(/\b[A-Z]+\d+-\d+[A-Z]?\b/i)?.[0]
    if (code) return code
    return batchSuffixLabel(migrated[1]!, missingLabel)
  }
  return /^BOS-INV-[a-f0-9]+$/i.test(label) ? missingLabel : label
}
