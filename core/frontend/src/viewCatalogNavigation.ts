// Pure view-catalog projections for the management shell: sidebar derivation
// and director-launcher matching. Only type imports so node --test can load it.
import type { ViewCatalogEntry } from './profileContract'

// 业务块按需显示（第四期 4.2 b，企业配置 enabledBlocks）：和后端 view_catalog_router.block_visible 同一条规矩，
// 后端筛总管和外部助手读的目录，这里筛导航、搜索和落地页（前端导航按打包的目录算，不经后端目录）。
// 外壳和平台页总是留着；hr 只在名单里明确列出才显示（公开安装器也只在那时装官方人事应用）。
const OPT_IN_BLOCKS = new Set(['hr'])

export function enabledBlocksOf(pack: unknown): ReadonlySet<string> | null {
  const raw = pack && typeof pack === 'object' ? (pack as { enabledBlocks?: unknown }).enabledBlocks : undefined
  if (!Array.isArray(raw) || !raw.length || !raw.every((item) => typeof item === 'string' && /^[a-z0-9_.]{1,64}$/.test(item))) return null
  return new Set(raw as string[])
}

export function viewBlockVisible(view: Pick<ViewCatalogEntry, 'module' | 'block'>, blocks: ReadonlySet<string> | null): boolean {
  const block = view.block || view.module
  if (OPT_IN_BLOCKS.has(block)) return Boolean(blocks?.has(block))
  if (!blocks || block === 'customer_pack' || block.startsWith('kernel.') || block.startsWith('platform.')) return true
  return blocks.has(block)
}

export type ViewAccess = {
  canAccessPath: (path: string) => boolean
  canExposePath: (path: string) => boolean
}

export type CatalogModuleNavItem = {
  label: string
  icon: string
  to: string
  badgeKey?: string
  activePrefixes: string[]
}

export type CatalogModuleNavGroup = {
  label: string
  items: CatalogModuleNavItem[]
}

export type CatalogSectionNavItem = {
  label: string
  to: string
  badgeKey?: string
  match: 'exact' | 'prefix'
}

const NAV_GROUP_ORDER = ['日常', '业务', '系统'] as const
export function isExtViewPath(path: string): boolean {
  if (typeof path !== 'string') return false
  const cleaned = path.trim()
  return cleaned.startsWith('/ext/') && cleaned.length > 5 && cleaned.length <= 128 && !cleaned.includes('..') && !/[\s?#\\]/.test(cleaned)
}

export function buildExtHref(path: string, query?: Record<string, string>): string {
  if (!isExtViewPath(path)) return '/app/'
  const entries = Object.entries(query || {}).filter(([, val]) => val != null && String(val).trim() !== '')
  if (!entries.length) return path.trim()
  const qs = new URLSearchParams(entries.map(([k, v]) => [k, String(v)])).toString()
  return qs ? `${path.trim()}?${qs}` : path.trim()
}

export function extractRuntimeExtViews(
  rawViews: unknown,
  builtinViews: readonly ViewCatalogEntry[],
): ViewCatalogEntry[] {
  if (!Array.isArray(rawViews) || !rawViews.length) return []
  const reservedIds = new Set(builtinViews.map((v) => v.view_id))
  const reservedPaths = new Set(builtinViews.map((v) => v.route_path))
  const out: ViewCatalogEntry[] = []
  const strList = (v: unknown) => (Array.isArray(v) ? v.filter((x): x is string => typeof x === 'string' && x.trim().length > 0).map((x) => x.trim()) : [])
  for (const raw of rawViews) {
    if (!raw || typeof raw !== 'object') continue
    const row = raw as Record<string, unknown>
    const viewId = typeof row.view_id === 'string' ? row.view_id.trim() : ''
    const routePath = typeof row.route_path === 'string' ? row.route_path.trim() : ''
    if (!viewId || !isExtViewPath(routePath) || reservedIds.has(viewId) || reservedPaths.has(routePath)) continue
    if ('permissions' in row && !Array.isArray(row.permissions)) continue
    if ('nav' in row && row.nav !== null && typeof row.nav !== 'object') continue
    const idx = out.length
    const title = (typeof row.title === 'string' && row.title.trim()) || viewId
    let nav: ViewCatalogEntry['nav'] = null
    if (row.nav && typeof row.nav === 'object') {
      const rn = row.nav as Record<string, unknown>
      const group = NAV_GROUP_ORDER.includes(rn.group as (typeof NAV_GROUP_ORDER)[number]) ? (rn.group as (typeof NAV_GROUP_ORDER)[number]) : '业务'
      const label = (typeof rn.label === 'string' && rn.label.trim()) || title
      const prefixes = Array.isArray(rn.active_prefixes) ? rn.active_prefixes.filter((p): p is string => isExtViewPath(p)).map((p) => p.trim()) : []
      const rawLanding = 'landing' in rn ? rn.landing : { rank: 0 }
      nav = {
        group,
        module_order: typeof rn.module_order === 'number' && Number.isInteger(rn.module_order) ? rn.module_order : 1000 + idx,
        module_label: (typeof rn.module_label === 'string' && rn.module_label.trim()) || label,
        icon: (typeof rn.icon === 'string' && rn.icon.trim()) || 'Waypoints',
        active_prefixes: prefixes.length ? prefixes : [routePath],
        section_catalog: typeof rn.section_catalog === 'string' && rn.section_catalog.trim() ? rn.section_catalog.trim() : null,
        label,
        order: typeof rn.order === 'number' && Number.isInteger(rn.order) ? rn.order : 100 + idx,
        match: rn.match === 'prefix' ? 'prefix' : 'exact',
        badge_key: null,
        landing: rawLanding === null ? null : {
          rank: rawLanding && typeof rawLanding === 'object' && typeof (rawLanding as Record<string, unknown>).rank === 'number'
            ? ((rawLanding as Record<string, unknown>).rank as number)
            : 0,
          badge_key: null,
        },
      }
    }
    const rawSurface = row.surface && typeof row.surface === 'object' ? (row.surface as Record<string, unknown>) : {}
    const rawHints = row.hints && typeof row.hints === 'object' ? (row.hints as Record<string, unknown>) : {}
    const params: ViewCatalogEntry['params'] = Array.isArray(row.params)
      ? row.params
          .filter((p): p is Record<string, unknown> => Boolean(p && typeof p === 'object' && typeof (p as Record<string, unknown>).name === 'string' && String((p as Record<string, unknown>).name).trim()))
          .map((p) => ({
            name: String(p.name).trim(),
            type: (['string', 'month', 'date', 'enum', 'int'].includes(String(p.type)) ? String(p.type) : 'string') as ViewCatalogEntry['params'][number]['type'],
            in: 'query',
            required: p.required === true,
            applied_by_page: p.applied_by_page !== false,
            ...(p.default != null && String(p.default).trim() ? { default: String(p.default).trim() } : {}),
            ...(Array.isArray(p.values) && strList(p.values).length ? { values: strList(p.values) } : {}),
          }))
      : []
    reservedIds.add(viewId)
    reservedPaths.add(routePath)
    out.push({
      view_id: viewId,
      title,
      aliases: strList(row.aliases),
      description: typeof row.description === 'string' ? row.description.trim() : '',
      entity: null,
      module: 'customer_pack',
      kind: row.kind === 'subview' ? 'subview' : 'page',
      route: { name: `ext:${viewId}` },
      route_path: routePath,
      params,
      discover: { searchable: true, voice: true, default_for: [] },
      nav,
      surface: { web: true, desktop: rawSurface.desktop !== false },
      permissions: strList(row.permissions),
      hints: {
        example_questions: strList(rawHints.example_questions),
        metrics: strList(rawHints.metrics),
        dimensions: strList(rawHints.dimensions),
      },
    })
  }
  return out
}

export function isUnderPrefix(path: string, prefix: string) {
  return path === prefix || path.startsWith(`${prefix}/`)
}

function placed(views: readonly ViewCatalogEntry[]) {
  return views.filter((view) => view.nav !== null)
}

export function deriveModuleNavGroups(views: readonly ViewCatalogEntry[], access: ViewAccess): CatalogModuleNavGroup[] {
  const nav = placed(views)
  return NAV_GROUP_ORDER.map((group) => {
    const orders = [...new Set(nav.filter((view) => view.nav!.group === group).map((view) => view.nav!.module_order))]
      .sort((left, right) => left - right)
    const items = orders.flatMap((order) => {
      const landings = nav
        .filter((view) => view.nav!.group === group && view.nav!.module_order === order && view.nav!.landing)
        .sort((left, right) => left.nav!.landing!.rank - right.nav!.landing!.rank)
      const chosen = landings.find(({ route_path }) => access.canAccessPath(route_path) && access.canExposePath(route_path))
      if (!chosen) return []
      const moduleNav = chosen.nav!
      const item: CatalogModuleNavItem = {
        label: moduleNav.module_label,
        icon: moduleNav.icon,
        to: chosen.route_path,
        activePrefixes: [...moduleNav.active_prefixes],
      }
      if (moduleNav.landing!.badge_key) item.badgeKey = moduleNav.landing!.badge_key
      return [item]
    })
    return { label: group, items }
  }).filter((group) => group.items.length > 0)
}

export function deriveSectionNavItems(
  views: readonly ViewCatalogEntry[],
  activePath: string,
  access: ViewAccess,
): CatalogSectionNavItem[] {
  const nav = placed(views)
  const active = nav.find((view) => view.nav!.section_catalog
    && view.nav!.active_prefixes.some((prefix) => isUnderPrefix(activePath, prefix)))
  if (!active) return []
  const catalog = active.nav!.section_catalog
  return nav
    .filter((view) => view.nav!.section_catalog === catalog)
    .sort((left, right) => left.nav!.order - right.nav!.order)
    .map((view) => {
      const item: CatalogSectionNavItem = { label: view.nav!.label, to: view.route_path, match: view.nav!.match }
      if (view.nav!.badge_key) item.badgeKey = view.nav!.badge_key
      return item
    })
    .filter((item) => access.canAccessPath(item.to) && access.canExposePath(item.to))
}

export function isSectionItemActive(item: CatalogSectionNavItem, activePath: string) {
  return item.match === 'exact' ? activePath === item.to : isUnderPrefix(activePath, item.to)
}

export type ViewHit = {
  view: ViewCatalogEntry
  score: number
  exact: boolean
  // Every query word hit a title or alias (exact, substring or pinyin initials).
  strong: boolean
  // Every query word hit a title or alias, allowing one wrong character.
  named: boolean
}

const SCORE_TITLE_EXACT = 100
const SCORE_ALIAS_EXACT = 90
const SCORE_TITLE_CONTAINS = 40
const SCORE_ALIAS_CONTAINS = 35
const SCORE_INITIALS = 25
const SCORE_FUZZY_NAME = 20
const SCORE_HINT = 12
const SCORE_DESCRIPTION = 10
const MIN_SPLIT_PART = 2
const MAX_SPLIT_TOKEN = 8
// Spoken lead-ins and page suffixes, as in the backend T1 rules: "打开示例客户"
// also searches "示例客户".
const LEAD_WORDS = ['麻烦你', '麻烦', '请你', '请', '帮我', '给我', '我想要', '我要', '我想']
const VERBS = ['切换到', '切到', '打开', '进入', '显示', '看一下', '看看', '看下', '看', '去']
const TAIL_WORDS = ['页面', '界面', '页']
const CJK = /[一-鿿]/

export function normalizeSearchText(text: string) {
  return text.toLowerCase().replace(/[\s，。！？、,.!?；;：:"'“”‘’]+/g, '')
}

function initialsOptions(text: string, initials: Readonly<Record<string, string>>): string[] {
  const options: string[] = []
  for (const character of text.toLowerCase()) {
    if (/[a-z0-9]/.test(character)) options.push(character)
    else if (initials[character]) options.push(initials[character])
  }
  return options
}

function initialsMatch(text: string, token: string, initials: Readonly<Record<string, string>>) {
  const options = initialsOptions(text, initials)
  for (let start = 0; start + token.length <= options.length; start += 1) {
    let matched = true
    for (let offset = 0; offset < token.length; offset += 1) {
      if (!options[start + offset]?.includes(token[offset] ?? '')) {
        matched = false
        break
      }
    }
    if (matched) return true
  }
  return false
}

// Some substring of text is within edit distance 1 of token (Sellers' algorithm).
export function fuzzyContains(text: string, token: string) {
  const pattern = [...token]
  let previous = pattern.map((_, index) => index + 1)
  previous.unshift(0)
  for (const character of normalizeSearchText(text)) {
    const current = [0]
    for (let index = 1; index <= pattern.length; index += 1) {
      current[index] = Math.min(
        (previous[index] ?? 0) + 1,
        (current[index - 1] ?? 0) + 1,
        (previous[index - 1] ?? 0) + (pattern[index - 1] === character ? 0 : 1),
      )
    }
    if ((current[pattern.length] ?? 2) <= 1) return true
    previous = current
  }
  return false
}

function hintTexts(view: ViewCatalogEntry) {
  const hints = view.hints
  return hints ? [...hints.example_questions, ...hints.metrics, ...hints.dimensions] : []
}

function tokenScore(view: ViewCatalogEntry, token: string, initials: Readonly<Record<string, string>>) {
  const title = normalizeSearchText(view.title)
  const aliases = view.aliases.map(normalizeSearchText)
  if (title === token) return SCORE_TITLE_EXACT
  if (aliases.includes(token)) return SCORE_ALIAS_EXACT
  if (title.includes(token)) return SCORE_TITLE_CONTAINS
  if (aliases.some((alias) => alias.includes(token))) return SCORE_ALIAS_CONTAINS
  if (/^[a-z]+$/.test(token) && [view.title, ...view.aliases].some((text) => initialsMatch(text, token, initials))) return SCORE_INITIALS
  // One wrong/missing/extra character, e.g. a speech-to-text slip.
  if ([...token].length >= 3 && CJK.test(token) && [view.title, ...view.aliases].some((text) => fuzzyContains(text, token))) {
    return SCORE_FUZZY_NAME
  }
  if (hintTexts(view).some((text) => normalizeSearchText(text).includes(token))) return SCORE_HINT
  if (normalizeSearchText(view.description).includes(token)) return SCORE_DESCRIPTION
  return 0
}

// An unspaced word that matches nothing as a whole may be two names in either
// order ("订单客户" = "客户 订单"): best two-part split where both parts hit.
function splitScore(view: ViewCatalogEntry, token: string, initials: Readonly<Record<string, string>>) {
  const characters = [...token]
  if (!CJK.test(token) || characters.length < MIN_SPLIT_PART * 2 || characters.length > MAX_SPLIT_TOKEN) return null
  let best: { score: number; low: number } | null = null
  for (let cut = MIN_SPLIT_PART; cut <= characters.length - MIN_SPLIT_PART; cut += 1) {
    const left = tokenScore(view, characters.slice(0, cut).join(''), initials)
    const right = tokenScore(view, characters.slice(cut).join(''), initials)
    if (!left || !right) continue
    const candidate = { score: left + right, low: Math.min(left, right) }
    if (!best || candidate.score > best.score) best = candidate
  }
  return best
}

function stripLeading(text: string, words: readonly string[]) {
  const word = words.find((item) => text.startsWith(item))
  return word ? text.slice(word.length) : text
}

// Query words with a spoken lead-in/verb and a page suffix removed, or null
// when nothing was removed.
export function spokenQueryTokens(tokens: readonly string[]) {
  if (!tokens.length) return null
  const stripped = [...tokens]
  stripped[0] = stripLeading(stripLeading(stripped[0] ?? '', LEAD_WORDS), VERBS)
  const last = stripped.length - 1
  const tail = TAIL_WORDS.find((word) => (stripped[last] ?? '').endsWith(word) && (stripped[last] ?? '').length > word.length)
  if (tail) stripped[last] = (stripped[last] ?? '').slice(0, -tail.length)
  const result = stripped.filter(Boolean)
  const changed = result.length !== tokens.length || result.some((token, index) => token !== tokens[index])
  return changed && result.join('').length >= 2 ? result : null
}

function queryTokens(query: string) {
  return query.toLowerCase().split(/[\s，,、]+/).map(normalizeSearchText).filter(Boolean)
}

function matchView(view: ViewCatalogEntry, tokens: readonly string[], initials: Readonly<Record<string, string>>): ViewHit | null {
  let score = 0
  let low = Infinity
  for (const token of tokens) {
    const value = tokenScore(view, token, initials)
    if (value) {
      score += value
      low = Math.min(low, value)
      continue
    }
    const split = splitScore(view, token, initials)
    if (!split) return null
    score += split.score
    low = Math.min(low, split.low)
  }
  const whole = tokens.join('')
  const exact = [view.title, ...view.aliases].some((text) => normalizeSearchText(text) === whole)
  return {
    view,
    score: score + (exact ? 200 : 0) + (view.kind === 'page' ? 1 : 0),
    exact,
    strong: exact || low >= SCORE_INITIALS,
    named: exact || low >= SCORE_FUZZY_NAME,
  }
}

// Catalog views the launcher may open right now: searchable, no unfilled
// required parameter, route permission and product surface both allowed.
export function paletteViews(views: readonly ViewCatalogEntry[], access: ViewAccess) {
  return views.filter((view) => view.discover.searchable
    && !view.params.some((param) => param.required && param.default === undefined)
    && access.canAccessPath(view.route_path)
    && access.canExposePath(view.route_path))
}

// Word order free, one-character typo tolerant, title/alias above semantic
// hints above description. The raw words and their spoken-verb-stripped form
// both count; each view keeps its better hit.
export function searchViews(
  views: readonly ViewCatalogEntry[],
  query: string,
  initials: Readonly<Record<string, string>>,
): ViewHit[] {
  const tokens = queryTokens(query)
  if (!tokens.length) return []
  const variants = [tokens, spokenQueryTokens(tokens)].filter((item): item is string[] => Boolean(item))
  const hits: ViewHit[] = []
  views.forEach((view) => {
    let best: ViewHit | null = null
    for (const variant of variants) {
      const hit = matchView(view, variant, initials)
      if (hit && (!best || hit.score > best.score)) best = hit
    }
    if (best) hits.push(best)
  })
  return hits.sort((left, right) => right.score - left.score)
}

// Direct open only when unambiguous among the hits found by name (semantic
// hint/description hits only list): one such hit, the entity default among
// them, or the single one whose name equals the whole query.
export function resolveDirectTarget(allHits: readonly ViewHit[]): ViewCatalogEntry | null {
  const hits = allHits.filter((hit) => hit.named)
  const [first] = hits
  if (first && hits.length === 1) return first.view
  const entities = new Set(hits.map((hit) => hit.view.entity).filter((entity): entity is string => Boolean(entity)))
  const defaults = hits.filter((hit) => hit.view.discover.default_for.some((entity) => entities.has(entity)))
  if (defaults.length === 1) return defaults[0]?.view ?? null
  const exact = hits.filter((hit) => hit.exact)
  return exact.length === 1 ? exact[0]?.view ?? null : null
}

export const SEMANTIC_MIN_CHARACTERS = 2

// Semantic (T2) candidates are only worth a request when no title/alias hit
// already answers the text.
export function needsSemanticCandidates(text: string, hits: readonly ViewHit[]) {
  return [...normalizeSearchText(text)].length >= SEMANTIC_MIN_CHARACTERS && !hits.some((hit) => hit.strong)
}

// A semantic reply is shown only while the input still holds the text it was
// asked for and no newer request started.
export function semanticReplyIsCurrent(
  request: { seq: number; text: string },
  current: { seq: number; text: string },
) {
  return request.seq === current.seq && normalizeSearchText(request.text) === normalizeSearchText(current.text)
}

export type LauncherRow =
  | { kind: 'view'; view: ViewCatalogEntry; section: 'pages' | 'semantic'; reason?: string }
  | { kind: 'doc'; doctype: string; name: string; title: string }
  | { kind: 'ask'; text: string }

export type LauncherEnterAction =
  | { kind: 'open'; view: ViewCatalogEntry }
  | { kind: 'doc'; doctype: string; name: string }
  | { kind: 'ask'; text: string }
  | { kind: 'none' }

// Enter: an arrow-key selection wins; else the unambiguous local target; else
// the sentence goes to the director (when that entry is available).
export function launcherEnterAction(options: {
  rows: readonly LauncherRow[]
  selectedIndex: number | null
  directTarget: ViewCatalogEntry | null
  text: string
  askAvailable: boolean
}): LauncherEnterAction {
  const selected = options.selectedIndex === null ? null : options.rows[options.selectedIndex]
  if (selected?.kind === 'view') return { kind: 'open', view: selected.view }
  // 单据只在用户用 ↑↓ 或鼠标选中时打开；没选时回车照旧（唯一页面就打开，否则问总管）。
  if (selected?.kind === 'doc') return { kind: 'doc', doctype: selected.doctype, name: selected.name }
  if (selected?.kind === 'ask') return { kind: 'ask', text: selected.text }
  if (options.directTarget) return { kind: 'open', view: options.directTarget }
  const text = options.text.trim()
  if (options.askAvailable && text) return { kind: 'ask', text }
  return { kind: 'none' }
}

// Voice transcripts: the ASR hears the right syllables but may pick a common
// homophone (订丹 for 订单). Replace any 2-4 hanzi window whose full pinyin
// equals a catalog spoken key (title / alias / param alias) with that key;
// earlier catalog keys win, longer windows first, non-hanzi text is untouched.
const HOMOPHONE_WORD = /^[一-鿿]{2,4}$/
const homophoneIndexes = new WeakMap<readonly ViewCatalogEntry[], { words: Set<string>; byPinyin: Map<string, string> }>()

function pinyinKeys(word: string, pinyin: Readonly<Record<string, string>>): string[] {
  let keys = ['']
  for (const character of word) {
    const readings = pinyin[character]?.split('|')
    if (!readings) return []
    keys = keys.flatMap((prefix) => readings.map((reading) => (prefix ? `${prefix} ${reading}` : reading)))
  }
  return keys
}

export function homophoneWords(views: readonly ViewCatalogEntry[]): string[] {
  const words: string[] = []
  for (const view of views) {
    const keys = [view.title, ...view.aliases, ...view.params.flatMap((param) => Object.keys(param.aliases || {}))]
    for (const key of keys) {
      if (HOMOPHONE_WORD.test(key) && !words.includes(key)) words.push(key)
    }
  }
  return words
}

function homophoneIndex(views: readonly ViewCatalogEntry[], pinyin: Readonly<Record<string, string>>) {
  let index = homophoneIndexes.get(views)
  if (!index) {
    const words = homophoneWords(views)
    const byPinyin = new Map<string, string>()
    for (const word of words) {
      for (const key of pinyinKeys(word, pinyin)) {
        if (!byPinyin.has(key)) byPinyin.set(key, word)
      }
    }
    index = { words: new Set(words), byPinyin }
    homophoneIndexes.set(views, index)
  }
  return index
}

export function correctHomophones(text: string, views: readonly ViewCatalogEntry[], pinyin: Readonly<Record<string, string>>) {
  const { words, byPinyin } = homophoneIndex(views, pinyin)
  const characters = Array.from(text)
  let output = ''
  let index = 0
  scan: while (index < characters.length) {
    for (let length = 4; length >= 2; length -= 1) {
      if (index + length > characters.length) continue
      const window = characters.slice(index, index + length).join('')
      if (!HOMOPHONE_WORD.test(window)) continue
      const word = words.has(window) ? window : pinyinKeys(window, pinyin).map((key) => byPinyin.get(key)).find(Boolean)
      if (word) {
        output += word
        index += length
        continue scan
      }
    }
    output += characters[index]
    index += 1
  }
  return output
}
