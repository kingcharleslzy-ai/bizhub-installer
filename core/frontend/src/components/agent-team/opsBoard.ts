// 运行状态与微信推送（原“运行预警”两页，12-06 所有者定并进智能助手页）：总监室卡里看微信问答、主动推送和推送记录，
// 设备间卡里看收群消息、后台、外面拉来的数据和后台报错。读数口径不变——
// 推送记录、出过的错直读 ERPNext（往来记录“聊天”、报错日志，口径见 erpnext/supervisor.ts）；
// “当下健康”（运行快照、今天早晚报发没发）和外部同步状态走后端实时接口——声明的例外：本来就要实时；
// 考勤导入批次直读 ERPNext 便笺（Note，见 erpnext/office.ts）。推送记录只在总监室卡打开时读，报错日志只在设备间卡打开时读。
import { PRODUCTION_PAGE_CONFIG, MARKET_MATERIAL_LABEL, MESSAGE_SOURCE_CONFIG } from '@bizhub-desktop-profile/pageConfig'
import { computed, ref } from 'vue'
import { parseServerTime } from '@bizhub-shared/snapshotFreshness'
import { getExternalSyncStatus, getSupervisorWechat } from '@/api'
import { siteToday, useScopedRead } from '@/erpnext/documents'
import { useAttendanceImportBatches } from '@/erpnext/office'
import { useErrorLog, useErrorLogGroups, useLatestErrorLog, useSendErrors, useWechatRecords, wechatEvent } from '@/erpnext/supervisor'
import { type TagMeaning } from '../ui/tagMeaning'

export type AnyRow = Record<string, any>
export type Level = 'ok' | 'busy' | 'watch' | 'bad'
export type Jump = { text: string, action: string, to: string }

export type StatusRow = {
  key: string
  group: string
  name: string
  scope: string
  last: string
  level: Level
  title: string
  lines: string[]
  evidence: string[]
  jump?: Jump
  sourceKey?: string
  // 黄色但不用人管：外部同步只是没按时（等下一次）或先观察；需人工的才算“要你处理”。
  hold?: '没按时' | '先观察'
}

export type Channel = { name: string, status: string, time: Date | null, error: string }
export type PushItem = {
  key: string
  kind: 'brief' | 'attendance' | 'confirm' | 'alert' | 'chat' | 'other'
  tag: string
  meaning: TagMeaning
  time: Date | null
  // 同一天同一句话并成一行时最后一次的时刻（主、备微信各发一次也算）；只有一次时和 time 一样。
  lastTime: Date | null
  day: string
  text: string
  hint: string
  muted: string
  channels: Channel[]
  originals: string[]
  jump?: Jump
}

export type OpsBoardOptions = {
  // 总监室卡开着才读推送记录；设备间卡开着才读报错日志。
  pushOn: () => boolean
  errorsOn: () => boolean
  // 推送类型筛选（地址里的 type）。
  pushType: () => string
}

export function useOpsBoard(options: OpsBoardOptions) {

  // 一张卡里同时只展开一行（状态行或一条推送）。
  const selectedKey = ref('')
  const wechat = ref<AnyRow | null>(null)
  const syncStatus = ref<AnyRow | null>(null)
  const loading = ref(false)
  const error = ref('')
  const syncError = ref('')


  // ---------- 时间 ----------
  // 时刻一律经共用 parseServerTime 读（全站北京时间口径，不带时区的当北京时间，#3880）。
  const serverTime = (value: unknown): Date | null => parseServerTime(value)

  const WEEKDAYS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六']

  function bj(date: Date) {
    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'Asia/Shanghai', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false, weekday: 'short',
    }).formatToParts(date).reduce<Record<string, string>>((acc, part) => ({ ...acc, [part.type]: part.value }), {})
    const hour = parts.hour === '24' ? '00' : parts.hour
    const weekday = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'].indexOf(parts.weekday || '')
    return {
      day: `${parts.year}-${parts.month}-${parts.day}`,
      md: `${Number(parts.month)}/${Number(parts.day)}`,
      hm: `${hour}:${parts.minute}`,
      weekday: WEEKDAYS[weekday] || '',
    }
  }

  const todayKey = bj(new Date()).day

  function hm(date: Date | null) {
    return date ? bj(date).hm : ''
  }

  // 今天只写时分，别的日子写 M/D 时分。
  function when(date: Date | null) {
    if (!date) return ''
    const parts = bj(date)
    return parts.day === todayKey ? parts.hm : `${parts.md} ${parts.hm}`
  }

  function dayTitle(day: string) {
    const date = new Date(`${day}T12:00:00+08:00`)
    const parts = bj(date)
    return `${parts.md} ${parts.weekday}`
  }

  // ---------- 文字清理 ----------
  function plain(value: unknown) {
    return String(value ?? '')
      .replace(/\*\*([^*]+)\*\*/g, '$1')
      .replace(/`([^`]+)`/g, '$1')
      .replace(/【[^】]*】/g, '')
      .replace(/\b(REV|OBS)-\d+\b/g, '')
      .replace(/ClawBot\s*/gi, '')
      .replace(/WorkTool\s*/gi, '')
      .replace(/企业微信\s*ingest/gi, '群消息同步')
      .replace(/\bCLIProxyAPI\b/g, '模型代理')
      .replace(/\bVPS\b/g, '服务器')
      .replace(/\bagents?\b/gi, '自动处理')
      .replace(/bridge ready/gi, '发送通道已就绪')
      .replace(/\bruntime\s*health\b/gi, '运行检查')
      .replace(/\bruntime\b/gi, '运行')
      .replace(/Freshness[：:]\s*\w+[，,]?\s*约\s*[\d.]+\s*分钟。?/gi, '')
      .replace(/Freshness[：:]\s*\w+。?/gi, '')
      .replace(/[，,]?\s*最新游标\s*seq=\d+/gi, '')
      .replace(/\bseq=\d+/gi, '')
      .replace(/来源[：:]\s*外部采集中心。?/g, '')
      .replace(/状态[：:]\s*/g, '')
      .replace(/说明[：:]\s*/g, '')
      .replace(/\s+/g, ' ')
      .replace(/([\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])/g, '$1')
      .trim()
  }

  function sentences(value: unknown) {
    return plain(value).split(/(?<=[。；])\s*/).map((item) => item.trim()).filter(Boolean)
  }

  function safeError(value: unknown) {
    const text = String(value ?? '')
    if (!text) return ''
    if (/搜索结果错误|errorCode/.test(text)) return '微信里没找到收件人，没发出去'
    if (text.includes('409')) return '发送通道被占用，没发出去'
    if (/401|unauthorized/i.test(text)) return '发送权限失效，没发出去'
    if (/timeout/i.test(text)) return '发送超时，没发出去'
    return '没发出去'
  }

  function channelName(value: unknown) {
    const text = String(value ?? '').trim().toLowerCase()
    if (text === 'wx-a') return '主微信'
    if (text === 'wx-b') return '备用微信'
    return text ? plain(value) : '系统'
  }

  // ---------- 数据 ----------
  const snapshot = computed<AnyRow>(() => wechat.value?.snapshot || {})
  const digests = computed<AnyRow>(() => snapshot.value.module_digests || {})
  const coverage = computed<AnyRow[]>(() => wechat.value?.health_coverage || [])
  const todayBriefs = computed<AnyRow[]>(() => wechat.value?.today_briefs || [])
  const currentAlerts = computed<AnyRow[]>(() => wechat.value?.alert_summary?.alerts || [])
  const syncSources = computed<AnyRow[]>(() => syncStatus.value?.sources || [])

  function levelOf(status: unknown): Level {
    const text = String(status ?? '').toLowerCase()
    if (['critical', 'error', 'blocked', 'failed'].includes(text)) return 'bad'
    if (['warning', 'watch', 'stale', 'needs_human'].includes(text)) return 'watch'
    return 'ok'
  }

  const EXTERNAL: Record<string, { name: string, scope: string, jump?: Jump }> = {
    sf_laas: { name: '顺丰运单', scope: '上班时间每 10 分钟', jump: { text: '运单本身在物流页看', action: '去物流', to: '/logistics' } },
    deli_attendance: { name: '得力考勤', scope: '每天早晚各拉一次', jump: { text: '每个人几点到在考勤页看', action: '去考勤', to: '/attendance' } },
    attendance: { name: '得力考勤', scope: '每天早晚各拉一次', jump: { text: '每个人几点到在考勤页看', action: '去考勤', to: '/attendance' } },
    ...Object.fromEntries(MESSAGE_SOURCE_CONFIG.mail.sourceKeys.map(key => [key, {
      name: MESSAGE_SOURCE_CONFIG.mail.label, scope: '上班时间每 30 分钟',
      jump: { text: '邮件在消息审核里看', action: '去邮件', to: '/messages/review?channel=mail' },
    }])),
    sgcc_electricity: { name: '国家电网', scope: '每天早上 8 点后拉一次', jump: { text: '余额和电费在办公室 · 用电看', action: '去用电', to: '/ops/electricity' } },
    sgcc: { name: '国家电网', scope: '每天早上 8 点后拉一次', jump: { text: '余额和电费在办公室 · 用电看', action: '去用电', to: '/ops/electricity' } },
    tax_invoice_archive: { name: '好会计发票', scope: '每周一早上拉一次' },
  }

  // 健康覆盖里的外部来源：新接口带 source_key；老数据只有名字，按名字认。
  const SOURCE_BY_NAME: Array<[RegExp | string, string[]]> = [
    [/顺丰/, ['sf_laas']],
    [/考勤/, ['deli_attendance', 'attendance']],
    [MESSAGE_SOURCE_CONFIG.mail.keyword, MESSAGE_SOURCE_CONFIG.mail.sourceKeys],
    [/电网|用电/, ['sgcc_electricity', 'sgcc']],
    [/发票/, ['tax_invoice_archive']],
  ]

  function sourceKeysFor(item: AnyRow): string[] {
    if (item.source_key) return [String(item.source_key)]
    const name = String(item.name || '')
    if (item.key === 'backend' || /ingest|消息同步|私聊|agent/i.test(name)) return []
    return SOURCE_BY_NAME.find(([pattern]) => typeof pattern === 'string' ? name.includes(pattern) : pattern.test(name))?.[1] || []
  }

  const AGENT_GROUPS: Array<[string, string]> = [['growth', '生长群'], ['processing', '加工群'], ['trade', '采购销售群']]

  function externalWhen(date: Date | null) {
    if (!date) return '还没拉过'
    const parts = bj(date)
    if (parts.day === todayKey) return parts.hm
    const days = Math.round((new Date(`${todayKey}T00:00:00+08:00`).getTime() - new Date(`${parts.day}T00:00:00+08:00`).getTime()) / 86400000)
    return days < 7 ? `${parts.md} ${parts.weekday}` : parts.md
  }

  function externalRow(item: AnyRow, source: AnyRow | undefined, guessed = ''): StatusRow {
    const key = String(source?.source_key || item.source_key || guessed || '')
    const meta = EXTERNAL[key] || { name: plain(source?.display_name || item.name), scope: '' }
    let level = levelOf(source ? source.severity : item.status)
    if (source?.needs_human && level === 'ok') level = 'watch'
    if (item.status && levelOf(item.status) === 'bad') level = 'bad'
    // 是否要人处理只看后台统一口径 needs_human；没按时 = 错过了最近一次该同步的时间。
    const hold = level === 'watch' && source && !source.needs_human
      ? (source.freshness?.status === 'stale' ? '没按时' : '先观察')
      : undefined
    const lastAt = serverTime(source?.last_success_at || source?.last_data_at)
    const last = externalWhen(lastAt)
    const lines: string[] = []
    const word = level === 'ok' ? '正常' : level === 'bad' ? '出问题了' : hold === '没按时' ? '没按时更新，等下一次' : hold || '等你确认'
    const nextAt = serverTime(source?.next_run_at)
    if (nextAt) lines.push(`下次 ${when(nextAt)}。`)
    const counts = source?.counts || {}
    if (key === 'sf_laas' && counts.records_collected != null) {
      lines.push(`这次拉到 ${counts.records_collected} 单${Number(counts.records_imported || 0) > 0 ? `，新入库 ${counts.records_imported} 单` : '，没有新东西要入库'}。`)
    }
    if ((key === 'deli_attendance' || key === 'attendance') && counts.latest_attendance_date) {
      lines.push(`最新考勤到 ${counts.latest_attendance_date.slice(5).replace('-', '/').replace(/^0/, '')}。`)
    }
    if ((key === 'sgcc_electricity' || key === 'sgcc') && counts.accounts_collected != null) {
      lines.push(`两个户头这次拉到 ${counts.accounts_collected} 个。`)
    }
    if (key === 'tax_invoice_archive') {
      const detail = source?.detail || {}
      lines.push(`本地最新销项开票日：${detail.latest_invoice_date || '未提供'}。`)
      lines.push(`本次完整扫描：${detail.scan_complete === true ? '已确认' : detail.scan_complete === false ? '未完成' : '未提供'}。`)
      lines.push(counts.new_invoice_count == null ? '本次新增张数：未提供。'
        : `本次新增 ${counts.new_invoice_count} 张，已读取 ${counts.invoice_count ?? '未提供'} 张。`)
      if (counts.new_invoice_count === 0 && detail.scan_complete !== true) lines.push('尚不能确认零新增。')
    }
    if (Number(source?.consecutive_failures || 0) > 0) {
      const firstFailed = serverTime(source?.first_failed_at)
      lines.push(`连续失败 ${source?.consecutive_failures} 次${firstFailed ? `，从 ${when(firstFailed)} 起` : ''}。`)
    }
    for (const text of [source?.error_message_zh, source?.human_action_zh, source?.alert_reason_zh]) {
      if (text) lines.push(plain(text))
    }
    if (!source && level !== 'ok') lines.push(...sentences(item.detail))
    const evidence = [
      source?.schedule_label ? `拉取方式：${plain(source.schedule_label)}` : '',
      source?.status ? `原始状态：${String(source.status)}` : '',
      source?.freshness?.age_minutes != null ? `距上次拉取约 ${Math.round(Number(source.freshness.age_minutes))} 分钟` : '',
      source?.checked_at ? `检查时间：${when(serverTime(source.checked_at))}` : '',
      item.detail ? plain(item.detail) : '',
    ].filter(Boolean)
    return {
      key: `src:${key || meta.name}`,
      group: '外面拉来的数据',
      name: meta.name,
      scope: meta.scope,
      last,
      level,
      title: `${meta.name}：${lastAt ? `${last} 拉过，` : ''}${word}`,
      lines,
      evidence,
      jump: meta.jump,
      sourceKey: key,
      hold,
    }
  }

  function agentsRow(item: AnyRow): StatusRow {
    const agents = digests.value.group_agents?.agents || {}
    let level = levelOf(item.status)
    const busy: string[] = []
    const idle: string[] = []
    const lines: string[] = []
    let oldest: Date | null = null
    for (const [key, label] of AGENT_GROUPS) {
      const agent = agents[key]
      if (!agent) continue
      const pending = Number(agent.pending_count || 0)
      const failures = Number(agent.backoff?.consecutive_failures || 0)
      const lastDone = serverTime(agent.backoff?.last_success_at)
      if (pending > 0) {
        busy.push(`${label}还有 ${pending} 条在处理`)
        const since = serverTime(agent.oldest_pending_at)
        if (since && (!oldest || since < oldest)) oldest = since
        lines.push(`${label}：还有 ${pending} 条在处理${since ? `，最早一条 ${when(since)} 收到` : ''}${failures ? `，连续失败 ${failures} 次` : ''}。`)
      } else {
        idle.push(label)
        lines.push(`${label}：空着${lastDone ? `，上次处理完是 ${when(lastDone)}` : ''}。`)
      }
    }
    if (level === 'ok' && busy.length) level = 'busy'
    const scope = busy.length
      ? `${idle.length ? `${idle.join('、')}空着；` : ''}${busy.join('；')}`
      : '三个群的消息自动认成业务；现在都空着'
    if (levelOf(item.status) !== 'ok') lines.unshift(...sentences(item.detail))
    return {
      key: 'agents',
      group: '后台',
      name: '群消息自动处理',
      scope,
      last: oldest ? `${hm(oldest)} 起` : '',
      level,
      title: busy.length ? `群消息自动处理：${busy.join('；')}` : `群消息自动处理：${level === 'ok' ? '都空着，正常' : '出问题了'}`,
      lines,
      evidence: [plain(item.detail)].filter(Boolean),
    }
  }

  // The backend row comes with key=backend and the live target's own name (site configuration).
  const BASIC: Array<{ key: string, match: RegExp, group: string, name: string, scope: string }> = [
    { key: 'ingest', match: /ingest|消息同步/i, group: '微信', name: '收群消息', scope: '三个业务群的消息进系统' },
    { key: 'private-qa', match: /私聊/, group: '微信', name: '微信里问系统', scope: '你在私聊里提问、系统回答' },
    { key: 'backup-qa', match: /备用|ClawBot/i, group: '微信', name: '备用问答', scope: '主问答坏了时顶上；没人问时在休眠' },
    { key: 'push', match: /主动|WorkTool|发送/i, group: '微信', name: '主动发微信', scope: '早晚报、告警、问你确认' },
    { key: 'backend', match: /^$/, group: '后台', name: '', scope: '页面、接口、数据库' },
  ]

  function briefLine(kind: string) {
    const rows = todayBriefs.value.filter((item) => item.kind === kind)
    if (!rows.length) return ''
    const label = rows[0]?.label || ''
    const sent = rows.filter((item) => String(item.status).startsWith('sent'))
    const failed = rows.filter((item) => String(item.status).startsWith('failed'))
    if (failed.length) return `${label}：${failed.map((item) => channelName(item.recipient_name)).join('、')}没发出去`
    if (sent.length) return `${label}：${sent.map((item) => `${channelName(item.recipient_name)} ${hm(serverTime(item.updated_at))}`).join('、')}发了`
    const due = serverTime(rows[0]?.due_at)
    return `${label} ${hm(due)} 发`
  }

  function basicRow(item: AnyRow, meta: typeof BASIC[number]): StatusRow {
    const level = levelOf(item.status)
    const lines: string[] = []
    let last = ''
    if (meta.key === 'ingest') {
      const latest = serverTime(digests.value.wechat_ops?.latest_message_at)
      if (latest) {
        last = `${when(latest)} 收到`
        lines.push(`最近一条群消息 ${when(latest)} 收到。`)
      }
    } else if (meta.key === 'backup-qa') {
      const channel = wechat.value?.channel_status || digests.value.supervisor_channel || {}
      const used = serverTime(channel.last_used_at)
      if (used) lines.push(`上次用到是 ${when(used)}。`)
    } else if (meta.key === 'push') {
      // 最近发的那一种（早报 / 晚报），写最先发出的那个时间（主微信先发）。
      const sent = todayBriefs.value
        .filter((brief) => String(brief.status).startsWith('sent'))
        .map((brief) => ({ brief, at: serverTime(brief.updated_at) }))
        .filter((entry): entry is { brief: AnyRow, at: Date } => Boolean(entry.at))
      const latestKind = [...sent].sort((a, b) => b.at.getTime() - a.at.getTime())[0]?.brief.kind
      const first = sent.filter((entry) => entry.brief.kind === latestKind).sort((a, b) => a.at.getTime() - b.at.getTime())[0]
      if (first) last = `${hm(first.at)} 发${first.brief.label || ''}`
      for (const kind of ['morning', 'evening']) {
        const line = briefLine(kind)
        if (line) lines.push(`今天${line}。`)
      }
      // 每一条推送就在下面“发出去的微信”里，不再跳页。
    } else if (meta.key === 'backend') {
      lines.push(...sentences(snapshot.value.status_text))
    }
    if (level !== 'ok') lines.push(...sentences(item.detail))
    const word = level === 'ok' ? '正常' : level === 'bad' ? '出问题了' : '等你确认'
    const name = meta.name || plain(item.name)
    return {
      key: meta.key,
      group: meta.group,
      name,
      scope: meta.scope,
      last,
      level,
      title: `${name}：${word}`,
      lines,
      evidence: [plain(item.detail)].filter(Boolean),
    }
  }

  const statusRows = computed<StatusRow[]>(() => {
    const rows: StatusRow[] = []
    const usedSources = new Set<string>()
    for (const item of coverage.value) {
      const name = String(item.name || '')
      const keys = sourceKeysFor(item)
      if (keys.length) {
        const source = syncSources.value.find((entry) => keys.includes(String(entry.source_key)) || entry.coverage_name === name)
        if (source) usedSources.add(String(source.source_key))
        rows.push(externalRow(item, source, keys[0]))
        continue
      }
      if (/三群|群\s*agent|agent/i.test(name)) {
        rows.push(agentsRow(item))
        continue
      }
      const meta = BASIC.find((entry) => (item.key ? entry.key === item.key : entry.match.test(name)))
      if (meta) {
        rows.push(basicRow(item, meta))
        continue
      }
      const level = levelOf(item.status)
      rows.push({
        key: `other:${name}`, group: '后台', name: plain(name), scope: '', last: '', level,
        title: `${plain(name)}：${level === 'ok' ? '正常' : '出问题了'}`, lines: sentences(item.detail), evidence: [plain(item.detail)].filter(Boolean),
      })
    }
    // 健康覆盖里没有、外部同步里有的来源也列上（两边说的是同一批东西）。
    for (const source of syncSources.value) {
      if (!usedSources.has(String(source.source_key)) && !rows.some((row) => row.sourceKey === source.source_key)) {
        rows.push(externalRow({ name: source.coverage_name || source.display_name, status: source.severity }, source))
      }
    }
    return rows.sort((a, b) => rowRank(a) - rowRank(b))
  })

  const GROUP_ORDER = ['微信', '后台', '外面拉来的数据']
  const ROW_ORDER = ['ingest', 'private-qa', 'backup-qa', 'push', 'backend', 'agents',
    'src:sf_laas', 'src:deli_attendance', 'src:attendance', ...MESSAGE_SOURCE_CONFIG.mail.sourceKeys.map(key => 'src:' + key), 'src:sgcc_electricity', 'src:sgcc', 'src:tax_invoice_archive']
  function rowRank(row: StatusRow) {
    const index = ROW_ORDER.indexOf(row.key)
    return index < 0 ? ROW_ORDER.length : index
  }
  const problemRows = computed(() => statusRows.value
    .filter((row) => row.level === 'bad' || row.level === 'watch')
    .sort((a, b) => problemRank(a) - problemRank(b)))
  function problemRank(row: StatusRow) {
    return row.level === 'bad' ? 0 : row.hold ? 2 : 1
  }
  const statusGroups = computed(() => GROUP_ORDER
    .map((group) => ({ group, rows: statusRows.value.filter((row) => row.group === group && row.level !== 'bad' && row.level !== 'watch') }))
    .filter((entry) => entry.rows.length))

  const checkedAt = computed(() => serverTime(snapshot.value.generated_at))
  // 顶上汇总条：出问题、等你确认（不含只是没按时、先观察的）、正常；没按时和先观察写在等你确认那格的小字里。
  const badCount = computed(() => statusRows.value.filter((row) => row.level === 'bad').length)
  const watchCount = computed(() => statusRows.value.filter((row) => row.level === 'watch' && !row.hold).length)
  const okCount = computed(() => statusRows.value.filter((row) => row.level === 'ok' || row.level === 'busy').length)
  const holdText = computed(() => {
    const late = statusRows.value.filter((row) => row.level === 'watch' && row.hold === '没按时').length
    const observe = statusRows.value.filter((row) => row.level === 'watch' && row.hold === '先观察').length
    return [late ? `另 ${late} 项没按时` : '', observe ? `${observe} 项先观察` : ''].filter(Boolean).join('、')
  })

  // 推送记录：直读往来记录，最新的在前，一次 100 条；“看更早的推送”接着往下读。
  const wechatRecords = useScopedRead(() => (options.pushOn() ? 'wechat' : ''), () => (options.pushOn() ? useWechatRecords() : null))
  const events = computed<AnyRow[]>(() => (wechatRecords.value?.data || []).map(wechatEvent))
  const hasMorePush = computed(() => Boolean(wechatRecords.value?.hasNextPage))
  const pushLoading = computed(() => Boolean(wechatRecords.value?.loading) && !wechatRecords.value?.data)

  // 出过的错：近 7 天的报错日志，服务器按标题分组计数（真实总数），另数最近 24 小时，最新的在前。
  // 一次性冒出的一批会把 7 天的数撑大，所以列表的次数看最近 24 小时，7 天总数放在旁边。读报错日志要系统管理员权限。
  const errorSince = computed(() => {
    const day = new Date(`${siteToday()}T12:00:00+08:00`)
    day.setDate(day.getDate() - 6)
    return `${bj(day).day} 00:00:00`
  })
  const errorReads = useScopedRead(() => (options.errorsOn() ? errorSince.value : ''), () => {
    if (!options.errorsOn()) return null
    const recent = bj(new Date(Date.now() - 24 * 3600 * 1000))
    const recentSince = ref(`${recent.day} ${recent.hm.slice(0, 2)}:00:00`)
    return {
      week: useErrorLogGroups(errorSince, 'week'),
      day: useErrorLogGroups(recentSince, 'day'),
      latest: useLatestErrorLog(errorSince),
    }
  })
  type ErrorGroup = { key: string, title: string, count: number, recent: number, last: string }
  const errorGroups = computed<ErrorGroup[]>(() => {
    const recent = new Map<string, number>()
    for (const row of errorReads.value?.day.data || []) {
      const title = plain(row.method || '') || '没写标题的出错'
      recent.set(title, (recent.get(title) || 0) + (Number(row.n) || 0))
    }
    const groups = new Map<string, ErrorGroup>()
    for (const row of errorReads.value?.week.data || []) {
      const title = plain(row.method || '') || '没写标题的出错'
      const at = String(row.last || '').slice(5, 16)
      const group = groups.get(title)
      if (group) {
        group.count += Number(row.n) || 0
        if (at > group.last) group.last = at
      } else {
        groups.set(title, { key: `err:${title}`, title, count: Number(row.n) || 0, recent: recent.get(title) || 0, last: at })
      }
    }
    return [...groups.values()].sort((x, y) => y.last.localeCompare(x.last))
  })
  const errorsUnread = computed(() => Boolean(errorReads.value?.week.error))

  // 报错标题是程序里的原话（英文、函数名），列表只放一行“后台报错”，原话收在详情的“更多依据”里。
  const errorTotal = computed(() => errorGroups.value.reduce((sum, group) => sum + group.count, 0))
  const errorRecent = computed(() => errorGroups.value.reduce((sum, group) => sum + group.recent, 0))
  const errorRecentKinds = computed(() => errorGroups.value.filter((group) => group.recent > 0).length)
  const errorLatest = computed(() => errorGroups.value.map((group) => group.last).sort().pop() || '')
  const ERROR_KEY = 'err:summary'
  const selectedError = computed(() => {
    const latest = errorReads.value?.latest.data?.[0]?.name
    return selectedKey.value === ERROR_KEY && errorGroups.value.length ? { key: ERROR_KEY, latest: latest || '' } : null
  })
  const selectedRow = computed(() => (selectedError.value ? null
    : statusRows.value.find((row) => row.key === selectedKey.value) || null))
  const errorDetail = useScopedRead(() => selectedError.value?.latest || '', () => (selectedError.value?.latest ? useErrorLog(selectedError.value.latest) : null))

  // 考勤导入批次：选中考勤来源时直读 ERPNext 便笺（Note，按导出与建单时刻从新到旧）。
  const importBatchRead = useScopedRead(
    () => {
      const source = selectedRow.value?.sourceKey
      return source === 'deli_attendance' || source === 'attendance' ? 'attendance-batches' : ''
    },
    () => {
      const source = selectedRow.value?.sourceKey
      return source === 'deli_attendance' || source === 'attendance' ? useAttendanceImportBatches(8) : null
    },
  )
  const importBatches = computed<AnyRow[] | null>(() => {
    const rows = importBatchRead.value?.data
    if (!rows) return null
    return rows.map((row) => ({
      id: row.name,
      attendance_date: row.bizhub_attendance_date,
      row_count: row.bizhub_attendance_row_count,
      status: 'imported',
      imported_at: row.creation,
    }))
  })

  function batchLine(batch: AnyRow) {
    const at = serverTime(batch.imported_at)
    const date = String(batch.attendance_date || '').slice(5).replace('-', '/').replace(/^0/, '').replace('/0', '/')
    return `${date} 的考勤 ${batch.row_count ?? '-'} 人 · ${when(at)} 导入${batch.status && batch.status !== 'imported' ? ` · ${plain(batch.status)}` : ''}`
  }

  // ---------- 微信推送 ----------
  const KIND_OF: Record<string, PushItem['kind']> = {
    morning_brief: 'brief', evening_brief: 'brief', manual_daily_report: 'brief',
    morning_attendance: 'attendance',
    ai_patrol_escalation: 'confirm',
    runtime_alert: 'alert',
    inbound_user: 'chat', outbound_reply: 'chat',
  }

  function eventTime(event: AnyRow) {
    return serverTime(event.sent_at || event.received_at || event.created_at)
  }

  function cut(text: string, label: string, stops: string[]) {
    const start = text.indexOf(label)
    if (start < 0) return ''
    let rest = text.slice(start + label.length)
    for (const stop of stops) {
      const index = rest.indexOf(stop)
      if (index >= 0) rest = rest.slice(0, index)
    }
    return rest.trim()
  }

  function briefSentence(event: AnyRow) {
    const text = String(event.content || '')
    if (event.event_type === 'evening_brief') {
      const conclusion = cut(text, '结论：', ['\n', '  '])
      return plain(conclusion || text.replace(/^晚报｜\S+\s*/, '')).slice(0, 80)
    }
    if (event.event_type === 'morning_brief') {
      const parts: string[] = []
      const weather = /当前([-\d.]+℃)，([^，\s]+)/.exec(text)
      if (weather) parts.push(`${weather[1]} ${weather[2]}`)
      const unitPrice = /(\d+(?:\.\d+)?)\s*元\/克/.exec(text)
      if (unitPrice) parts.push(`${MARKET_MATERIAL_LABEL} ${unitPrice[1]} 元/克`)
      const todo = cut(text, '待处理：', ['\n', '。'])
      if (todo) parts.push(`待处理：${plain(todo)}`)
      return parts.length ? parts.join('；') : plain(text.replace(/^早报｜\S+\s*/, '')).slice(0, 80)
    }
    return plain(text).slice(0, 80)
  }

  function attendanceSentence(event: AnyRow) {
    const text = String(event.content || '')
    const working = /已上班：\s*(\d+)\s*人/.exec(text)
    const absent = /未上班：\s*(\d+)\s*人/.exec(text)
    const night = /昨夜生长夜班[：:]?\s*([^\n]*)/.exec(text)
    const parts: string[] = []
    if (working) parts.push(`已上班 ${working[1]} 人`)
    if (absent) parts.push(`没打卡 ${absent[1]} 人`)
    let line = parts.join('、')
    const nightNames = night?.[1]?.replace(/[|｜].*$/, '').trim()
    if (nightNames) line += `；昨夜夜班 ${plain(nightNames).replace(/[。.]$/, '')}`
    return line || plain(text).slice(0, 80)
  }

  // 系统里的说法换成人话（没有收录的原样留着）。
  const CONFIRM_WORDS: Array<[RegExp, string]> = [
    [/正式业务关系仍有多个候选/, '对得上的记录不止一条，要你选'],
    [/正式生命周期不允许当前动作/, '跟系统里的进度对不上'],
  ]

  function groupShort(name: string) {
    if (/采购销售/.test(name)) return '采购销售群'
    if (/生长/.test(name)) return '生长群'
    if (/加工/.test(name)) return '加工群'
    return name
  }

  // “采购销售发货群·某人 10/4 09:36 发的物料入库（图）” → “采购销售群 09:36 那条物料入库（图）”
  function subjectText(raw: string, day: string) {
    const matched = /^(.+?)·.+?\s+(\d{1,2}\/\d{1,2})\s+(\d{1,2}:\d{2})\s*发的(.+)$/.exec(raw)
    if (!matched) return raw
    const [, group, date, time, what] = matched
    const sameDay = bj(new Date(`${day}T12:00:00+08:00`)).md === date
    return `${groupShort(group || '')} ${sameDay ? '' : `${date} `}${time} 那条${what}`
  }

  function confirmParts(event: AnyRow, day: string) {
    const text = String(event.content || '')
    const subject = subjectText(plain(cut(text, '哪条：', ['问题', '回复：'])), day)
    let problem = cut(text, '问题', ['回复：'])
    problem = problem.replace(/^（[^）]*）/, '').replace(/^[：:]\s*/, '')
    problem = plain(problem)
    if (subject && problem.startsWith(subject)) problem = problem.slice(subject.length).replace(/^[：:]\s*/, '')
    for (const [pattern, words] of CONFIRM_WORDS) problem = problem.replace(pattern, words)
    return { subject, problem: problem.replace(/[。.]$/, '') }
  }

  function alertParts(event: AnyRow) {
    const text = String(event.content || '')
    const recovery = /恢复/.test(text.split(/\n/)[0] || '')
    const title = plain(cut(text, recovery ? '恢复：' : '告警：', ['\n', '影响：'])) || plain(text).slice(0, 40)
    const impact = plain(cut(text, '影响：', ['\n', '时间：', '检查：'])).replace(/。$/, '')
    return { recovery, title, impact }
  }

  // 这一行最后一次发出的时刻（毫秒）；恢复通知另算，不计入。
  function lastOccurrence(item: PushItem) {
    const times = item.channels.filter((channel) => !channel.name.endsWith('（恢复通知）')).map((channel) => channel.time?.getTime() || 0)
    return Math.max(item.time?.getTime() || 0, ...times)
  }

  const pushItems = computed<PushItem[]>(() => {
    const sorted = [...events.value].sort((a, b) => (eventTime(a)?.getTime() || 0) - (eventTime(b)?.getTime() || 0))
    const merged: Array<{ head: AnyRow, list: AnyRow[] }> = []
    const byKey = new Map<string, { head: AnyRow, list: AnyRow[] }>()
    for (const event of sorted) {
      const at = eventTime(event)
      const day = at ? bj(at).day : ''
      // 早晚报、早上考勤一天一份，主、备微信各发一次（正文里的实时气温会差一点），按天合并；其余按正文合并。
      const daily = ['morning_brief', 'evening_brief', 'morning_attendance'].includes(String(event.event_type))
      const key = daily ? `${day}|${event.event_type}` : `${day}|${event.event_type}|${String(event.content || '').replace(/\s+/g, '')}`
      const found = byKey.get(key)
      if (found) {
        found.list.push(event)
        continue
      }
      const entry = { head: event, list: [event] }
      byKey.set(key, entry)
      merged.push(entry)
    }

    const items: PushItem[] = []
    const confirmByTemplate = new Map<string, PushItem & { ids: string[] }>()
    const subjectsSeen = new Map<string, number>()
    let lastAlert: PushItem | null = null
    for (const { head, list } of merged) {
      const at = eventTime(head)
      const day = at ? bj(at).day : ''
      const kind = KIND_OF[String(head.event_type)] || 'other'
      const channels: Channel[] = list.map((event) => ({
        name: channelName(event.recipient_name),
        status: String(event.status || ''),
        time: eventTime(event),
        error: event.error ? safeError(event.error) : '',
      }))
      const failed = channels.filter((channel) => channel.status.startsWith('failed'))
      const failHint = failed.length ? `${failed.map((channel) => channel.name).join('、')}没发出去` : ''
      const base = {
        key: `ev:${head.id}`,
        kind, time: at, lastTime: at, day, hint: failHint, muted: '', channels, originals: list.map((event) => String(event.content || '')),
      }
      if (kind === 'alert') {
        const { recovery, title, impact } = alertParts(head)
        if (recovery && lastAlert && lastAlert.day === day && !lastAlert.muted) {
          // 恢复通知说的是整条关键链路恢复：同一天还开着的告警都一起收尾，不只收最后一条。
          // 只收最后一次在恢复之前的；同一句告警恢复后又来了，这一行还算开着，等后面的恢复。
          for (const open of items) {
            if (open.kind === 'alert' && open.tag === '告警' && open.day === day && !open.muted && lastOccurrence(open) <= (at?.getTime() || 0)) open.muted = `${hm(at)} 恢复`
          }
          if (failHint) lastAlert.hint = `恢复通知${failHint}`
          lastAlert.channels.push(...channels.map((channel) => ({ ...channel, name: `${channel.name}（恢复通知）` })))
          lastAlert.originals.push(...base.originals)
          continue
        }
        const item: PushItem = { ...base, tag: recovery ? '恢复' : '告警', meaning: recovery ? 'info' : 'error', text: impact ? `${title}，${impact}` : title }
        items.push(item)
        if (!recovery) lastAlert = item
        continue
      }
      if (kind === 'confirm') {
        const { subject, problem } = confirmParts(head, day)
        const template = problem.replace(/K\d+-\d+/g, '#').replace(/\d+(\.\d+)?/g, '#').replace(/切割|切片统计/g, '#')
        const ids = [...new Set((subject.match(/K\d+-\d+/g) || []))]
        const templateKey = `${day}|${template}`
        const sameKind = ids.length ? confirmByTemplate.get(templateKey) : undefined
        if (sameKind) {
          sameKind.ids.push(...ids)
          sameKind.channels.push(...channels)
          sameKind.originals.push(...base.originals)
          const sample = sameKind.ids.slice(0, 2).join('、')
          sameKind.text = /没有对应领料记录/.test(problem)
            ? `${sameKind.ids.length} 个${PRODUCTION_PAGE_CONFIG.stationId}切割了，但找不到领料记录（${sample} 等）`
            : `同类 ${sameKind.ids.length} 件：${problem.replace(/K\d+-\d+/g, '').trim()}（${sample} 等）`
          continue
        }
        const subjectKey = `${day}|${subject}|${problem}`
        const seen = subjectsSeen.get(subjectKey) || 0
        subjectsSeen.set(subjectKey, seen + 1)
        const item = {
          ...base, tag: '问你确认', meaning: 'notice' as const,
          text: [subject, problem].filter(Boolean).join('：') || plain(head.content).slice(0, 80),
          hint: failHint || (seen ? '重复问了' : ''),
          jump: { text: '这条在工作台“要你处理的”里', action: '去工作台看', to: '/messages/attention?tab=todo' },
          ids,
        }
        if (ids.length) confirmByTemplate.set(templateKey, item)
        items.push(item)
        continue
      }
      if (kind === 'attendance') {
        items.push({ ...base, tag: '考勤', meaning: 'info', text: attendanceSentence(head), jump: { text: '每个人几点到', action: '去考勤', to: '/attendance' } })
        continue
      }
      if (kind === 'brief') {
        const tag = head.event_type === 'evening_brief' ? '晚报' : head.event_type === 'morning_brief' ? '早报' : '日报'
        items.push({ ...base, tag, meaning: 'info', text: briefSentence(head) })
        continue
      }
      if (kind === 'chat') {
        items.push({ ...base, tag: head.direction === 'inbound' ? '你问' : '回答', meaning: 'info', text: plain(head.content).slice(0, 80) })
        continue
      }
      items.push({ ...base, tag: '记录', meaning: 'info', text: plain(head.content).slice(0, 80) || safeError(head.error) })
    }
    // 并成一行的标“第一次～最后一次”，整页按最后一次排（总管 11-29）；恢复通知另写在“几点恢复”里，不算进时间段。
    for (const item of items) {
      const last = lastOccurrence(item)
      if (last) item.lastTime = new Date(last)
    }
    return items.sort((a, b) => (a.lastTime?.getTime() || 0) - (b.lastTime?.getTime() || 0))
  })

  // 最后一次和第一次不在同一分钟时才有时间段。
  function pushTimeEnd(item: PushItem) {
    const last = hm(item.lastTime)
    return last && last !== hm(item.time) ? last : ''
  }

  function pushTimeText(item: PushItem) {
    const end = pushTimeEnd(item)
    return end ? `${hm(item.time)}～${end}` : hm(item.time)
  }

  const TYPE_TABS = [
    { key: 'all', label: '全部' },
    { key: 'brief', label: '早晚报' },
    { key: 'attendance', label: '考勤' },
    { key: 'confirm', label: '问你确认' },
    { key: 'alert', label: '告警' },
  ]
  const typeFilter = computed(() => {
    const raw = options.pushType()
    return TYPE_TABS.some((tab) => tab.key === raw) ? raw : 'all'
  })

  const visibleItems = computed(() => {
    const filter = typeFilter.value
    if (filter === 'all') return pushItems.value
    return pushItems.value.filter((item) => item.kind === filter)
  })

  const TAG_ORDER = ['早报', '考勤', '晚报', '日报', '告警', '恢复', '问你确认', '你问', '回答', '记录']
  const pushDays = computed(() => {
    const days = new Map<string, PushItem[]>()
    for (const item of visibleItems.value) {
      if (!days.has(item.day)) days.set(item.day, [])
      days.get(item.day)?.push(item)
    }
    return [...days.entries()]
      .sort((a, b) => b[0].localeCompare(a[0]))
      .map(([day, items]) => {
        const counts = new Map<string, number>()
        for (const item of items) counts.set(item.tag, (counts.get(item.tag) || 0) + 1)
        const summary = [...counts.entries()]
          .sort((a, b) => TAG_ORDER.indexOf(a[0]) - TAG_ORDER.indexOf(b[0]))
          .map(([tag, count]) => {
            const name = tag === '考勤' ? '早上考勤' : tag
            return count > 1 || tag === '问你确认' || tag === '告警' ? `${name} ${count} ${tag === '告警' ? '次' : '件'}` : name
          })
          .join('、')
        const failed = items.filter((item) => item.channels.some((channel) => channel.status.startsWith('failed'))).length
        const hasAlert = items.some((item) => item.kind === 'alert' && item.tag === '告警')
        return { day, items, summary, failed, hasAlert }
      })
  })

  const openDays = ref<Set<string>>(new Set())
  const closedDays = ref<Set<string>>(new Set())
  function dayOpen(entry: { day: string, failed: number, hasAlert: boolean }) {
    if (openDays.value.has(entry.day)) return true
    if (closedDays.value.has(entry.day)) return false
    return entry.day === todayKey || entry.day === pushDays.value[0]?.day || entry.hasAlert || entry.failed > 0
  }
  function toggleDay(entry: { day: string, failed: number, hasAlert: boolean }) {
    const open = dayOpen(entry)
    const nextOpen = new Set(openDays.value)
    const nextClosed = new Set(closedDays.value)
    if (open) { nextOpen.delete(entry.day); nextClosed.add(entry.day) } else { nextClosed.delete(entry.day); nextOpen.add(entry.day) }
    openDays.value = nextOpen
    closedDays.value = nextClosed
  }

  // 今天的晚报还没发时，几点发（写在“今天”那一天的标题行上）。
  const eveningDue = computed(() => {
    const evening = todayBriefs.value.find((item) => item.kind === 'evening' && !String(item.status).startsWith('sent'))
    return evening ? `${evening.label || '晚报'} ${hm(serverTime(evening.due_at))} 发` : ''
  })

  // 右边详情一直开着：没选就看最新的一件。
  const selectedPush = computed(() => pushItems.value.find((item) => item.key === selectedKey.value) || null)

  function channelSummary(item: PushItem) {
    const sent = item.channels.filter((channel) => !channel.status.startsWith('failed') && channel.status !== 'pending')
    const failed = item.channels.filter((channel) => channel.status.startsWith('failed'))
    const lines: string[] = []
    if (sent.length) {
      const names = sent.map((channel) => `${channel.name} ${hm(channel.time)}`).join('、')
      lines.push(`${names} ${sent.length > 1 ? '都' : ''}${item.kind === 'chat' ? '记下了' : '发了'}`)
    }
    for (const channel of failed) lines.push(`${channel.name}${channel.error || '没发出去'}`)
    return lines
  }

  // 更多依据里每个通道的状态说人话（发送记录里存的是 sent / pending / failed…）。
  function channelStatusText(status: string) {
    if (status.startsWith('failed')) return '没发出去'
    if (status === 'pending') return '等着发'
    return status.startsWith('sent') ? '发了' : /[\u4e00-\u9fff]/.test(status) ? status : '已记下'
  }

  function pushSubtitle(item: PushItem) {
    if (!item.time) return item.tag
    const parts = bj(item.time)
    const channels = [...new Set(item.channels.map((channel) => channel.name.replace(/（恢复通知）$/, '')))]
    return `${parts.md} ${pushTimeText(item)} · ${item.kind === 'chat' ? '' : `发到${channels.join('、')} · `}${item.tag}`
  }

  // 运行状态页头下那一张告警小卡：现在有告警写现在的；没有就写最近一次（都已恢复）。
  const alertCard = computed(() => {
    if (currentAlerts.value.length) {
      const first = currentAlerts.value[0] || {}
      // 只写告警标题；原始报错（服务名等）在对应那一行的详情“更多依据”里。
      return { tone: 'danger' as const, text: `现在：${plain(first.title) || '有告警'}${currentAlerts.value.length > 1 ? `（共 ${currentAlerts.value.length} 条）` : ''}` }
    }
    const alerts = pushItems.value.filter((item) => item.kind === 'alert' && item.tag === '告警')
    const latest = alerts[alerts.length - 1]
    if (!latest?.time) return { tone: 'neutral' as const, text: '最近没有告警' }
    const parts = bj(latest.time)
    const sameDay = alerts.filter((item) => item.day === latest.day)
    const allRecovered = sameDay.every((item) => item.muted)
    const since = new Date(`${latest.day}T12:00:00+08:00`)
    since.setDate(since.getDate() + 1)
    const sinceText = bj(since).day <= todayKey ? `${bj(since).md} 以来没有告警；` : ''
    const title = latest.text.split('，')[0]
    return {
      tone: 'neutral' as const,
      text: `${sinceText}${parts.md} ${title}${sameDay.length > 1 ? ` ${sameDay.length} 次` : ''}${allRecovered ? `，${sameDay.length > 1 ? '都' : ''}已恢复` : '，还没恢复'}`,
    }
  })

  // ---------- 读取 ----------
  async function loadAll() {
    loading.value = true
    error.value = ''
    syncError.value = ''
    // 运行快照和外部同步状态：后端实时接口（声明的例外：本来就要实时）。推送记录、出过的错走上面的直读。
    const [wechatResult, syncResult] = await Promise.allSettled([
      getSupervisorWechat(),
      getExternalSyncStatus(),
    ])
    if (wechatResult.status === 'fulfilled') wechat.value = wechatResult.value as AnyRow
    else error.value = '运行状态读取失败，稍后再试。'
    if (syncResult.status === 'fulfilled') syncStatus.value = (syncResult.value as AnyRow | null)?.data || null
    else syncError.value = '外面拉来的数据状态读取失败'
    loading.value = false
  }

  function reloadPush() {
    void wechatRecords.value?.reload()
  }

  function loadMore() {
    wechatRecords.value?.next()
  }

  // 选中的推送没发出去时，读挂在它上面的发送出错记录。
  const failedPushId = computed(() => {
    const item = selectedPush.value
    return item && item.channels.some((channel) => channel.status.startsWith('failed')) ? item.key.replace(/^ev:/, '') : ''
  })
  const sendErrors = useScopedRead(() => failedPushId.value, () => (failedPushId.value ? useSendErrors(failedPushId.value) : null))


  // 分房间：微信里问系统、备用问答、主动发微信归总监室；收群消息（喂读单助手）、后台、外面拉来的数据归设备间。
  const DIRECTOR_KEYS = ['private-qa', 'backup-qa', 'push']
  const directorRows = computed(() => statusRows.value.filter((row) => DIRECTOR_KEYS.includes(row.key)))
  const deviceRows = computed(() => statusRows.value.filter((row) => !DIRECTOR_KEYS.includes(row.key)))
  const DEVICE_GROUPS: Array<[string, string]> = [['微信', '收群消息'], ['后台', '后台'], ['外面拉来的数据', '外面拉来的数据']]
  const deviceGroups = computed(() => DEVICE_GROUPS
    .map(([group, label]) => ({ group: label, rows: deviceRows.value.filter((row) => row.group === group) }))
    .filter((entry) => entry.rows.length))
  // 出事的（红）和要人确认的（黄，不含只是没按时、先观察）：页顶那句话钉出来，房间亮红点。
  const isProblem = (row: StatusRow) => row.level === 'bad' || (row.level === 'watch' && !row.hold)
  const directorProblems = computed(() => directorRows.value.filter(isProblem))
  const deviceProblems = computed(() => deviceRows.value.filter(isProblem))

  return {
    selectedKey, loading, error, syncError, loaded: computed(() => Boolean(wechat.value)),
    statusRows, directorRows, deviceRows, deviceGroups, directorProblems, deviceProblems, checkedAt,
    selectedRow, importBatches, batchLine,
    errorGroups, errorsUnread, errorTotal, errorRecent, errorRecentKinds, errorLatest, ERROR_KEY, selectedError, errorDetail,
    currentAlerts, alertCard,
    wechatRecords, pushDays, hasMorePush, pushLoading, typeFilter, TYPE_TABS, eveningDue, dayOpen, toggleDay,
    selectedPush, channelSummary, channelStatusText, pushSubtitle, pushTimeEnd, sendErrors,
    loadAll, reloadPush, loadMore,
    todayKey, hm, when, dayTitle, plain, serverTime,
  }
}


export type OpsBoard = ReturnType<typeof useOpsBoard>
