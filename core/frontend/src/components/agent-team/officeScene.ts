// 智能助手办公楼的画面：一栋剖面楼，每位助手一间房，是一个会走动的像素小人；最后一间是设备间。
// 只用浏览器自带的二维画布，不引任何依赖。做法（所有者 2026-12-06 批这一页的循环动效例外，条件就是下面这几条）：
// 1. 两层画布：墙和家具只在开页、改大小、换深浅色时画一次；
// 2. 小人每个姿势开页时画一次存成图集，之后只贴图；
// 3. 只重画有变化的房间；4. 每秒最多算 30 次；
// 5. 页面切到后台、滚出屏幕、组件卸载时完全停下；6. 系统开了“减少动态效果”不跑动画，只在状态变化时换画面。
// 小人只表演：有活走到桌前打字，干完把单子送到出件架；没活在屋里转悠。房间牌子上的字才是实话。
// 形象和房间按通用的形象键登记，企业只在配置里说“哪位助手住哪间房、用哪个形象”。

export type FigureKey = 'director' | 'crystal' | 'hardhat' | 'ledger' | 'postman' | 'lens' | 'folder' | 'plain'

type Figure = {
  colors: [string, string, string] // 主色、暗色、亮色
  bw: number
  bh: number
  eye: 'dots' | 'goggles' | 'lens' | 'glasses'
}

// 画布里的像素画用自己的色板（和页面文字、卡片的设计变量分开）；房间描边取主色。
export const FIGURES: Record<FigureKey, Figure> = {
  director: { colors: ['#6d5ae6', '#4a3bb5', '#aba0f8'], bw: 14, bh: 15, eye: 'dots' },
  crystal: { colors: ['#1fa97a', '#14785a', '#74dcb6'], bw: 13, bh: 16, eye: 'dots' },
  hardhat: { colors: ['#d99a10', '#a06f05', '#f5cb62'], bw: 15, bh: 14, eye: 'goggles' },
  ledger: { colors: ['#2f7de1', '#1f58a8', '#7db3f4'], bw: 14, bh: 15, eye: 'dots' },
  postman: { colors: ['#df4f79', '#a83557', '#f593af'], bw: 13, bh: 14, eye: 'dots' },
  lens: { colors: ['#46566f', '#2c3849', '#7387a6'], bw: 14, bh: 14, eye: 'lens' },
  folder: { colors: ['#8a9645', '#626c2c', '#bcc878'], bw: 16, bh: 13, eye: 'glasses' },
  plain: { colors: ['#7a8394', '#555d6c', '#aab2c0'], bw: 14, bh: 15, eye: 'dots' },
}
export const SERVER_COLOR = '#5d6a80'

export function figureOf(key: string | null | undefined): FigureKey {
  return key && key in FIGURES ? (key as FigureKey) : 'plain'
}

// 场景尺寸（逻辑像素）
export const RW = 96
export const RH = 88
// 撑满时房间可以往上加高（多出来的是墙面，家具都贴地画），最高到这么多。
const RH_MAX = 136
export const GAP = 4
export const ROOF = 14
export const BASE = 8
// 地面高 12；家具、小人都以地面线 F 为准往上画。
const FLOOR = 12
const CW = 32
const CH = 32
const CX = 14
const NP = 8
const X_TRAY = 17
const X_DESK = 25
const X_PROP = 62

function gridSize(cols: number, count: number, rh = RH) {
  const rows = Math.max(1, Math.ceil(count / cols))
  return { rows, W: GAP + cols * (RW + GAP), H: ROOF + rows * (rh + GAP) - GAP + BASE }
}

// 排几列：在给的宽、高里（设备像素）按整数倍放大后哪种摆法楼最大就用哪种；窄屏两列。
export function layout(width: number, count: number, height = Infinity, dpr = 1) {
  let cols = width < 560 ? 2 : 4
  if (width >= 560) {
    let best = -1
    for (const option of [2, 4, Math.ceil(count / 2), count]) {
      const size = gridSize(option, count)
      const k = Math.max(1, Math.floor(Math.min((width * dpr) / size.W, (height * dpr) / size.H)))
      const area = k * k * size.W * size.H
      if (area > best) { best = area; cols = option }
    }
  }
  // 给了高度时把房间加高到楼的宽高比贴合可用区域，楼就能上下也撑满。
  let rh = RH
  if (Number.isFinite(height) && width > 0) {
    const base = gridSize(cols, count)
    const wanted = (height / width) * base.W
    rh = Math.min(RH_MAX, Math.max(RH, Math.floor((wanted - ROOF - BASE + GAP) / base.rows - GAP)))
  }
  const { rows, W, H } = gridSize(cols, count, rh)
  const rooms = Array.from({ length: count }, (_, i) => ({ x: GAP + (i % cols) * (RW + GAP), y: ROOF + Math.floor(i / cols) * (rh + GAP) }))
  return { cols, rows, W, H, rh, rooms }
}

type Ctx = CanvasRenderingContext2D
type Palette = {
  frame: string; roof: string; wall: string; band: string; floor: string; floorD: string; desk: string; deskD: string
  mon: string; paper: string; metal: string; metalD: string; glass: string; star: string; wallT: string; bandT: string
}

const hash = (seed: number) => {
  let n = Math.imul(seed ^ 0x9e3779b9, 0x85ebca6b)
  n ^= n >>> 13
  n = Math.imul(n, 0xc2b2ae35)
  return (n ^ (n >>> 16)) >>> 0
}
const hex = (h: string) => [1, 3, 5].map((i) => parseInt(h.slice(i, i + 2), 16))
const mix = (a: string, b: string, t: number) => {
  const A = hex(a), B = hex(b)
  return `rgb(${A.map((v, i) => Math.round(v + ((B[i] ?? v) - v) * t)).join(',')})`
}
const rnd = (a: number, b: number) => a + Math.random() * (b - a)

function palette(dark: boolean): Palette {
  return dark
    ? { frame: '#0b0c10', roof: '#15171d', wall: '#1c2028', band: '#161920', floor: '#2a2f3a', floorD: '#1e222b', desk: '#4a5265', deskD: '#343a49', mon: '#07080b', paper: '#d9dde6', metal: '#596274', metalD: '#3b4252', glass: '#16223a', star: '#cfd8ff', wallT: '0.86', bandT: '0.84' }
    : { frame: '#2b303b', roof: '#3a4150', wall: '#f3f4f7', band: '#e3e6ec', floor: '#c6cbd5', floorD: '#a9b0bd', desk: '#8a93a6', deskD: '#687185', mon: '#1c2029', paper: '#ffffff', metal: '#9aa3b5', metalD: '#6f788b', glass: '#bfe0fb', star: '#ffffff', wallT: '0.9', bandT: '0.8' }
}

// ───────── 小人：8 个姿势 × 左右两个朝向 ─────────
// 姿势：0 站 1 眨眼 2/3 走 4/5 打字 6/7 抱着单子走
function drawSprite(g: Ctx, key: FigureKey, pose: number, ox: number, oy: number) {
  const fig = FIGURES[key]
  const R = (x: number, y: number, w: number, h: number, c: string) => { g.fillStyle = c; g.fillRect(ox + x, oy + y, w, h) }
  const C = (x: number, y: number) => g.clearRect(ox + x, oy + y, 1, 1)
  const [main, dk, lt] = fig.colors
  const walk = pose === 2 || pose === 3 || pose === 6 || pose === 7
  const step = pose === 3 || pose === 7 ? 1 : 0
  const carry = pose >= 6, typing = pose === 4 || pose === 5, blink = pose === 1
  const bob = (walk && step) || pose === 5 ? 1 : 0
  const { bw, bh } = fig
  const x0 = CX - (bw >> 1), y0 = CH - 3 - bh - bob, legY = y0 + bh, full = CH - legY
  R(x0 + 2, legY, 2, walk && step ? full - 1 : full, dk)
  R(x0 + bw - 4, legY, 2, walk && !step ? full - 1 : full, dk)
  R(x0, y0, bw, bh, main); R(x0, y0 + bh - 2, bw, 2, dk); R(x0 + 1, y0, bw - 2, 1, lt); R(x0, y0 + 1, 1, bh - 4, lt)
  C(x0, y0); C(x0 + bw - 1, y0); C(x0, y0 + bh - 1); C(x0 + bw - 1, y0 + bh - 1)
  const vx = x0 + 3, vy = y0 + 3, vw = bw - 4
  R(vx, vy, vw, 5, '#161a26')
  const ec = '#eaf7ff', e1 = vx + vw - 6, e2 = vx + vw - 3
  if (fig.eye === 'lens') {
    R(e1, vy, 5, 5, '#63ecff')
    if (blink) { R(e1, vy, 5, 2, '#161a26'); R(e1, vy + 3, 5, 2, '#161a26') } else { R(e1 + 1, vy + 1, 3, 3, '#0b3442'); R(e1 + 2, vy + 2, 1, 1, '#ffffff') }
  } else if (fig.eye === 'goggles') {
    R(vx, vy + 1, vw, blink ? 1 : 3, '#ffe7a0'); R(e1 + 2, vy + 1, 1, 3, '#161a26')
  } else if (fig.eye === 'glasses') {
    R(e1 - 1, vy + 1, 3, blink ? 1 : 3, ec); R(e2, vy + 1, 3, blink ? 1 : 3, ec); R(e1, vy + 2, 1, 1, '#161a26'); R(e2 + 1, vy + 2, 1, 1, '#161a26')
  } else {
    R(e1, vy + (blink ? 2 : 1), 1, blink ? 1 : 2, ec); R(e2, vy + (blink ? 2 : 1), 1, blink ? 1 : 2, ec)
  }
  // 各自的特点
  if (key === 'director') { R(x0 + 4, y0 - 4, 1, 4, dk); R(x0 + 3, y0 - 6, 3, 2, '#ffd45c'); R(x0 + bw - 5, y0 + 9, 2, 4, '#ffd45c'); R(x0 + bw - 5, y0 + 9, 2, 1, '#f0f2f8') }
  if (key === 'crystal') { R(x0 + 5, y0 - 2, 4, 2, '#b8f5e0'); R(x0 + 6, y0 - 4, 2, 2, '#dffcf2'); R(x0 + 6, y0 - 5, 1, 1, '#ffffff'); R(x0 + 8, y0 - 1, 1, 1, '#74dcb6') }
  if (key === 'hardhat') { R(x0, y0 - 3, bw, 3, '#f3f0e6'); R(x0 + bw - 1, y0 - 1, 3, 1, '#f3f0e6'); R(x0 + 2, y0 - 4, bw - 4, 1, '#f3f0e6'); R(x0, y0 - 1, bw, 1, '#d84b3c') }
  if (key === 'ledger') { R(x0 + 1, y0 - 2, bw - 2, 2, dk); R(x0 + bw - 2, y0 - 1, 4, 1, dk); R(x0 + 2, y0 + 9, 5, 4, '#ffffff'); R(x0 + 3, y0 + 10, 3, 1, main); R(x0 + 3, y0 + 12, 2, 1, main) }
  if (key === 'postman') {
    R(x0 + 1, y0 - 3, bw - 2, 3, dk); R(x0 + bw - 2, y0 - 1, 3, 1, dk); R(x0 + 4, y0 - 2, 2, 1, '#ffd45c'); R(x0 + 2, y0 + 9, 6, 4, '#ffffff')
    for (const [px, py] of [[2, 9], [3, 10], [4, 11], [5, 11], [6, 10], [7, 9]] as const) R(x0 + px, y0 + py, 1, 1, lt)
  }
  if (key === 'lens') { R(x0 + 2, y0 - 2, 1, 2, lt); R(x0 + 1, y0 - 3, 3, 1, '#63ecff'); C(x0 + 1, y0); C(x0 + bw - 2, y0); C(x0, y0 + 1); C(x0 + bw - 1, y0 + 1) }
  if (key === 'folder') { R(x0 + 1, y0 - 2, 6, 2, lt); R(x0 + 3, y0 + 9, 8, 1, '#f0f2e2'); R(x0 + 3, y0 + 11, 6, 1, '#f0f2e2') }
  const ay = y0 + 9
  if (carry) { R(x0 + bw - 3, ay, 5, 2, dk); R(x0 + bw + 1, y0 + 4, 6, 7, '#ffffff'); R(x0 + bw + 2, y0 + 6, 4, 1, '#aeb6c4'); R(x0 + bw + 2, y0 + 8, 3, 1, '#aeb6c4') }
  else if (typing) { R(x0 + bw - 3, ay - (pose === 5 ? 1 : 0), 6, 2, dk); R(x0 + bw + 2, ay - (pose === 5 ? 1 : 0), 1, 2, lt) }
  else R(x0 + (bw >> 1) - 1 + (walk ? (step ? 1 : -1) : 0), ay, 2, 4, dk)
}

function buildAtlas(keys: FigureKey[]): HTMLCanvasElement {
  const atlas = document.createElement('canvas')
  atlas.width = CW * NP
  atlas.height = CH * 2 * Math.max(1, keys.length)
  const g = atlas.getContext('2d')!
  keys.forEach((key, i) => {
    for (let p = 0; p < NP; p++) {
      drawSprite(g, key, p, p * CW, i * 2 * CH)
      g.save(); g.setTransform(-1, 0, 0, 1, p * CW + CW, (i * 2 + 1) * CH)
      g.drawImage(atlas, p * CW, i * 2 * CH, CW, CH, 0, 0, CW, CH); g.restore()
    }
  })
  return atlas
}

// 助手卡上的小头像：画一次站姿。
export function drawAvatar(canvas: HTMLCanvasElement, key: string | null | undefined) {
  const g = canvas.getContext('2d')
  if (!g) return
  canvas.width = 24; canvas.height = 24
  g.clearRect(0, 0, 24, 24)
  const one = document.createElement('canvas')
  one.width = CW; one.height = CH
  drawSprite(one.getContext('2d')!, figureOf(key), 0, 0, 0)
  g.imageSmoothingEnabled = false
  g.drawImage(one, 2, 6, 24, 26, 0, -1, 24, 26)
}

// ───────── 场景 ─────────
export type SceneStatus = { busy: boolean; stuck: boolean }

type Actor = {
  key: FigureKey; i: number; x: number; fx: number; tx: number; dir: number
  act: 'walk' | 'type' | 'wait'; t: number; q: Step[]; fr: number; ft: number
  blink: boolean; blinkT: number; carry: boolean; busy: boolean; stuck: boolean
  deliver: boolean; doneT: number; fast: boolean
}
type Step = { go?: number; type?: number; wait?: number; dir?: number; fast?: boolean; pick?: boolean; drop?: boolean }

export class OfficeScene {
  private bg: HTMLCanvasElement
  private fg: HTMLCanvasElement
  private gb: Ctx
  private gf: Ctx
  private actors: Actor[] = []
  private keys: FigureKey[] = []
  private atlas: HTMLCanvasElement | null = null
  private rooms: { x: number; y: number; dirty: boolean }[] = []
  private W = 0
  private H = 0
  private K = 1
  private dark = false
  private P: Palette = palette(false)
  private AF = 0
  private RH = RH
  private F = RH - FLOOR
  private raf = 0
  private lastT = 0
  private ambT = 0
  private stillTimer = 0
  private visible = true
  private observer: IntersectionObserver | null = null
  private reduce = window.matchMedia('(prefers-reduced-motion: reduce)')
  private onRun = () => this.run()

  constructor(bg: HTMLCanvasElement, fg: HTMLCanvasElement, host: HTMLElement) {
    this.bg = bg
    this.fg = fg
    this.gb = bg.getContext('2d')!
    this.gf = fg.getContext('2d')!
    document.addEventListener('visibilitychange', this.onRun)
    this.reduce.addEventListener('change', this.onRun)
    this.observer = new IntersectionObserver((entries) => { this.visible = entries[0]?.isIntersecting ?? true; this.run() })
    this.observer.observe(host)
  }

  destroy() {
    this.stop()
    document.removeEventListener('visibilitychange', this.onRun)
    this.reduce.removeEventListener('change', this.onRun)
    this.observer?.disconnect()
  }

  // 换一批助手（名单变了才重建图集）；状态另由 setStatus 给。
  setFigures(keys: string[]) {
    const next = keys.map(figureOf)
    if (next.join() === this.keys.join() && this.atlas) return
    this.keys = next
    this.atlas = buildAtlas(next)
    const spots = [X_DESK, X_PROP, 40, X_DESK, X_TRAY, X_PROP, 50]
    this.actors = next.map((key, i) => {
      const x = spots[i % spots.length] ?? X_DESK
      return { key, i, x, fx: x, tx: x, dir: 1, act: 'wait', t: rnd(200, 2500), q: [], fr: 0, ft: 0, blink: false, blinkT: rnd(500, 3000),
        carry: false, busy: false, stuck: false, deliver: false, doneT: 0, fast: false }
    })
  }

  setStatus(index: number, status: SceneStatus) {
    const a = this.actors[index]
    if (!a || (a.busy === status.busy && a.stuck === status.stuck)) return
    if (a.busy && !status.busy && !status.stuck) a.deliver = true
    a.busy = status.busy
    a.stuck = status.stuck
    if (a.stuck) { a.carry = false; a.deliver = false }
    // 打断手上的动作，下一步按新状态安排。
    a.q = []
    if (a.act === 'walk') a.tx = Math.round(a.fx)
    else a.t = 0
    if (this.rooms[index]) this.rooms[index].dirty = true
    if (!this.raf) this.stepOnce()
  }

  setDark(dark: boolean) {
    if (dark === this.dark && this.W) return
    this.dark = dark
    this.P = palette(dark)
    if (this.W) this.redrawAll()
  }

  // 按容器宽度排版，返回逻辑尺寸给外面摆房间按钮。
  // 按给的宽、高（CSS 像素）放到最大，整数倍放大保持像素清晰。
  fit(width: number, height = Infinity) {
    const dpr = window.devicePixelRatio || 1
    const plan = layout(width, this.actors.length + 1, height, dpr)
    this.W = plan.W
    this.H = plan.H
    this.RH = plan.rh
    this.F = plan.rh - FLOOR
    this.K = Math.max(1, Math.floor(Math.min((width * dpr) / this.W, (height * dpr) / this.H)))
    for (const canvas of [this.bg, this.fg]) { canvas.width = this.W * this.K; canvas.height = this.H * this.K }
    this.rooms = plan.rooms.map((room) => ({ ...room, dirty: true }))
    this.gf.setTransform(this.K, 0, 0, this.K, 0, 0)
    this.gf.imageSmoothingEnabled = false
    this.redrawAll()
    this.run()
    return { ...plan, cssWidth: (this.W * this.K) / dpr, cssHeight: (this.H * this.K) / dpr }
  }

  private redrawAll() {
    this.drawBg()
    this.rooms.forEach((_, i) => this.drawRoom(i))
  }

  stop() {
    cancelAnimationFrame(this.raf)
    window.clearInterval(this.stillTimer)
    this.raf = 0
    this.stillTimer = 0
  }

  run() {
    this.stop()
    if (!this.visible || document.hidden || !this.W) return
    if (!this.reduce.matches) {
      this.lastT = performance.now()
      const tick = (now: number) => {
        this.raf = requestAnimationFrame(tick)
        const dt = now - this.lastT
        if (dt < 30) return
        this.lastT = now
        this.step(Math.min(dt, 100), false)
      }
      this.raf = requestAnimationFrame(tick)
    } else {
      this.stillTimer = window.setInterval(() => this.step(700, true), 700)
    }
  }

  private stepOnce() {
    if (this.W && this.visible && !document.hidden) this.step(0, true)
  }

  private step(dt: number, still: boolean) {
    let amb = false
    this.ambT += dt
    if (this.ambT > 250 && !still) { this.ambT = 0; this.AF++; amb = true }
    for (let i = 0; i < this.rooms.length; i++) {
      const room = this.rooms[i]!
      let changed = room.dirty
      room.dirty = false
      const a = this.actors[i]
      if (a) {
        if (this.update(a, dt, still)) changed = true
        if (amb && (a.act === 'type' || a.busy || a.stuck || a.key === 'crystal' || (a.key === 'director' && this.AF % 4 === 0) || (a.act === 'wait' && a.x === X_PROP))) changed = true
      } else if (amb && this.AF % 2 === 0) changed = true
      if (changed) this.drawRoom(i)
    }
  }

  private plan(a: Actor) {
    if (a.stuck) { a.q = [{ go: 46 }, { wait: 1e9, dir: 1 }]; return }
    if (a.busy) { a.q = [{ go: X_DESK, fast: true }, { type: 4000, dir: 1, fast: true }]; return }
    if (a.deliver) { a.deliver = false; a.q = [{ pick: true }, { go: X_TRAY, fast: true }, { wait: 500, dir: -1 }, { drop: true }]; return }
    const r = Math.random()
    a.q = r < 0.4 ? [{ go: X_DESK }, { type: rnd(3000, 6500), dir: 1 }]
      : r < 0.7 ? [{ go: X_PROP }, { wait: rnd(2200, 4500), dir: 1 }]
        : r < 0.85 ? [{ go: X_TRAY }, { wait: rnd(900, 1800), dir: -1 }]
          : [{ go: Math.round(rnd(34, 56)) }, { wait: rnd(800, 1600) }]
  }

  private next(a: Actor) {
    if (!a.q.length) this.plan(a)
    const s = a.q.shift()!
    if (s.go != null) { a.act = 'walk'; a.tx = s.go; a.fast = !!s.fast; if (a.tx !== a.x) a.dir = Math.sign(a.tx - a.x) }
    else if (s.type) { a.act = 'type'; a.t = s.type; a.fast = !!s.fast; a.dir = 1 }
    else if (s.wait) { a.act = 'wait'; a.t = s.wait; if (s.dir) a.dir = s.dir }
    else if (s.pick) { a.carry = true; a.act = 'wait'; a.t = 1 }
    else if (s.drop) { a.carry = false; a.doneT = 1400; a.act = 'wait'; a.t = 1 }
  }

  private update(a: Actor, dt: number, still: boolean): boolean {
    let changed = false
    a.blinkT -= dt
    if (a.blinkT < 0 && !still) { a.blink = !a.blink; a.blinkT = a.blink ? 130 : rnd(1800, 4800); changed = true }
    if (a.doneT > 0) { a.doneT -= dt; if (a.doneT <= 0) changed = true }
    if (a.act === 'walk') {
      if (still) a.fx = a.tx
      else { const sp = ((a.fast ? 34 : 19) * dt) / 1000, d = a.tx - a.fx; a.fx += Math.abs(d) <= sp ? d : Math.sign(d) * sp }
      const nx = Math.round(a.fx)
      if (nx !== a.x) { a.x = nx; changed = true }
      a.ft += dt
      if (a.ft > (a.fast ? 110 : 160)) { a.ft = 0; a.fr ^= 1; changed = true }
      if (a.fx === a.tx) { a.fr = 0; this.next(a); changed = true }
    } else {
      a.t -= dt
      if (a.act === 'type' && !still) { a.ft += dt; if (a.ft > (a.fast ? 105 : 230)) { a.ft = 0; a.fr ^= 1; changed = true } }
      if (a.t <= 0) { a.fr = 0; this.next(a); changed = true }
    }
    return changed
  }

  // ───────── 背景 ─────────
  private drawBg() {
    const g = this.gb, P = this.P, K = this.K, W = this.W, H = this.H, F = this.F, RH = this.RH
    const R = (x: number, y: number, w: number, h: number, c: string) => { g.fillStyle = c; g.fillRect(x, y, w, h) }
    g.setTransform(K, 0, 0, K, 0, 0)
    g.imageSmoothingEnabled = false
    R(0, 0, W, H, P.frame); R(0, 0, W, ROOF - 3, P.roof)
    const cols = Math.round((W - GAP) / (RW + GAP))
    for (let i = 0; i < cols; i++) { const x = GAP + i * (RW + GAP); R(x + 10, 4, 14, 4, P.frame); R(x + 60, 2, 3, 6, P.metalD); R(x + 58, 1, 7, 1, P.metalD); R(x + 74, 5, 10, 3, P.frame) }
    R(0, H - BASE + 2, W, BASE - 2, P.roof)
    this.rooms.forEach((room, i) => {
      const key = this.actors[i]?.key
      const col = key ? FIGURES[key].colors[0] : SERVER_COLOR
      const L = (lx: number, ly: number, w: number, h: number, c: string) => R(room.x + lx, room.y + ly, w, h, c)
      L(0, 0, RW, F, mix(col, P.wall, Number(P.wallT))); L(0, F - 16, RW, 16, mix(col, P.band, Number(P.bandT))); L(0, F - 17, RW, 1, mix(col, P.band, 0.55))
      L(0, F, RW, RH - F, P.floor); L(0, F, RW, 1, P.floorD)
      for (let t = 8; t < RW; t += 16) L(t, F + 1, 1, RH - F - 1, P.floorD)
      L(44, 0, 8, 2, P.metalD); L(46, 2, 4, 1, this.dark ? '#ffe9a8' : '#fff7d6')
      if (!key) {
        for (let k = 0; k < 3; k++) {
          const rx = 8 + k * 29
          L(rx, F - 52, 22, 52, P.mon); L(rx + 1, F - 51, 20, 50, this.dark ? '#141821' : '#2a303d')
          for (let r = 0; r < 6; r++) L(rx + 2, F - 48 + r * 8, 18, 1, P.mon)
        }
        L(4, F - 58, 88, 2, P.metalD); L(18, F - 56, 1, 4, P.metalD); L(47, F - 56, 1, 4, P.metalD); L(76, F - 56, 1, 4, P.metalD)
        return
      }
      if (key !== 'ledger' && key !== 'postman') {
        L(76, 26, 14, 11, P.metalD); L(77, 27, 12, 9, P.glass); L(82, 27, 1, 9, P.metalD)
        if (this.dark) { L(79, 29, 1, 1, P.star); L(86, 31, 1, 1, P.star); L(84, 28, 2, 2, '#f4e6a6') } else { L(78, 30, 4, 2, '#ffffff'); L(85, 32, 3, 1, '#ffffff') }
      }
      // 出件架、办公桌和屏幕
      L(3, F - 17, 11, 2, P.desk); L(4, F - 15, 1, 15, P.deskD); L(12, F - 15, 1, 15, P.deskD); L(5, F - 19, 7, 2, P.paper); L(5, F - 20, 6, 1, P.paper); L(3, F - 8, 11, 1, P.desk); L(5, F - 10, 6, 2, P.paper)
      L(27, F - 13, 24, 2, P.desk); L(28, F - 11, 2, 11, P.deskD); L(48, F - 11, 2, 11, P.deskD); L(37, F - 25, 13, 10, P.mon); L(42, F - 15, 3, 2, P.mon); L(31, F - 14, 6, 1, P.mon)
      const [, c2, c3] = FIGURES[key].colors
      if (key === 'director') { L(58, F - 50, 16, 14, P.mon); L(86, F - 7, 6, 7, P.deskD); L(87, F - 13, 4, 6, '#3fae6a'); L(85, F - 11, 2, 3, '#3fae6a'); L(91, F - 10, 2, 3, '#3fae6a'); L(56, F - 12, 22, 2, P.desk); L(58, F - 10, 2, 10, P.deskD); L(74, F - 10, 2, 10, P.deskD); L(62, F - 16, 8, 4, P.paper) }
      if (key === 'crystal') { L(66, F - 32, 24, 32, P.metal); L(66, F - 32, 24, 2, P.metalD); L(66, F - 4, 24, 4, P.metalD); L(71, F - 24, 13, 10, P.metalD); L(76, F - 44, 4, 12, P.metalD); L(68, F - 11, 2, 2, '#e2574c'); L(72, F - 11, 2, 2, '#3fae6a'); L(86, F - 20, 2, 8, P.metalD) }
      if (key === 'hardhat') { L(60, F - 12, 32, 2, P.desk); L(62, F - 10, 2, 10, P.deskD); L(88, F - 10, 2, 10, P.deskD); L(79, F - 18, 2, 6, P.metalD); L(62, F - 16, 5, 4, '#a8dcf5'); L(68, F - 15, 4, 3, '#c9ecfb'); L(63, F - 19, 3, 3, '#c9ecfb') }
      if (key === 'ledger') {
        L(64, F - 42, 1, 42, P.deskD); L(92, F - 42, 1, 42, P.deskD)
        for (const s of [42, 28, 14]) L(64, F - s, 29, 1, P.desk)
        for (const [bx, by, w, h] of [[66, -50, 8, 8], [76, -48, 6, 6], [84, -51, 7, 9], [67, -35, 10, 7], [80, -36, 9, 8], [66, -22, 7, 8], [75, -20, 6, 6], [83, -23, 8, 9], [68, -9, 9, 9], [80, -8, 8, 8]] as const) {
          L(bx, F + by, w, h, '#c79a62'); L(bx, F + by, w, 1, '#a57a45'); L(bx + (w >> 1), F + by, 1, h, '#a57a45')
        }
      }
      if (key === 'postman') {
        L(62, F - 46, 30, 26, P.deskD)
        for (let r = 0; r < 3; r++) for (let q = 0; q < 4; q++) { L(64 + q * 7, F - 44 + r * 8, 6, 7, P.mon); if (hash(r * 7 + q) % 3) L(65 + q * 7, F - 41 + r * 8, 4, 3, P.paper) }
        L(68, F - 12, 14, 12, '#b9895a'); L(70, F - 14, 10, 2, '#a57a45'); L(72, F - 9, 6, 4, P.paper); L(86, F - 6, 5, 6, P.paper); L(86, F - 6, 5, 1, c3)
      }
      if (key === 'lens') { L(60, F - 12, 32, 2, P.desk); L(62, F - 10, 2, 10, P.deskD); L(88, F - 10, 2, 10, P.deskD); L(90, F - 34, 1, 22, P.metalD); L(80, F - 34, 10, 1, P.metalD); L(77, F - 34, 5, 3, P.metalD); L(60, F - 52, 13, 11, P.metalD); L(61, F - 51, 11, 9, P.paper); L(63, F - 48, 5, 1, P.metal); L(63, F - 46, 7, 1, P.metal) }
      if (key === 'folder') {
        for (const cx of [63, 78]) { L(cx, F - 36, 14, 36, P.metal); L(cx, F - 36, 14, 1, P.metalD); for (let d = 0; d < 3; d++) { L(cx + 1, F - 34 + d * 11, 12, 10, P.metalD); L(cx + 5, F - 31 + d * 11, 4, 1, P.paper); L(cx + 5, F - 28 + d * 11, 4, 1, P.mon) } }
        L(65, F - 41, 9, 5, c3); L(64, F - 42, 4, 1, c2); L(80, F - 39, 8, 3, P.paper)
      }
      if (key === 'plain') { L(60, F - 12, 32, 2, P.desk); L(62, F - 10, 2, 10, P.deskD); L(88, F - 10, 2, 10, P.deskD); L(66, F - 16, 8, 4, P.paper) }
    })
  }

  // ───────── 会动的那层：只画这一间 ─────────
  private drawRoom(i: number) {
    const room = this.rooms[i]
    if (!room) return
    const a = this.actors[i], g = this.gf, P = this.P, AF = this.AF, x = room.x, y = room.y, F = this.F, RH = this.RH
    const L = (lx: number, ly: number, w: number, h: number, c: string) => { g.fillStyle = c; g.fillRect(x + lx, y + ly, w, h) }
    g.clearRect(x, y, RW, RH)
    if (!a) {
      for (let k = 0; k < 3; k++) for (let r = 0; r < 6; r++) for (let q = 0; q < 3; q++) {
        const v = hash(AF * 31 + k * 97 + r * 13 + q) % 7
        if (v < 4) L(11 + k * 29 + q * 3, F - 45 + r * 8, 2, 2, v === 0 ? '#ffb84d' : v === 1 ? '#5fb3ff' : '#58e08f')
      }
      return
    }
    const [main, , light] = FIGURES[a.key].colors
    const typing = a.act === 'type', atProp = a.act === 'wait' && a.x === X_PROP
    L(38, F - 24, 11, 8, typing ? mix(main, '#0c0f16', 0.72) : this.dark ? '#12151c' : '#2b313d')
    if (typing) for (let r = 0; r < 3; r++) L(39, F - 23 + r * 2, 3 + (hash(AF + r * 5 + i) % 7), 1, light)
    else L(39, F - 23, 4, 1, this.dark ? '#2b313d' : '#4a5263')
    if (a.key === 'director') for (let b = 0; b < 4; b++) { const h = 3 + (hash((AF >> 2) + b * 11) % 8); L((60 + b * 3.5) | 0, F - 38 - h, 2, h, b === 3 ? '#ffd45c' : light) }
    if (a.key === 'crystal') { const f = hash(AF) % 3; L(72, F - 23, 11, 8, ['#ff8a3c', '#ffa24a', '#ff7a2c'][f] ?? '#ff8a3c'); L(74 + f, F - 20, 4, 4, '#ffd98a'); L(76, F - 19, 2, 2, '#fff4d0') }
    if (a.key === 'hardhat') {
      L(75, F - 26, 10, 10, P.metal)
      for (const [cx, cy] of [[75, F - 26], [84, F - 26], [75, F - 17], [84, F - 17]] as const) g.clearRect(x + cx, y + cy, 1, 1)
      L(79, F - 22, 2, 2, P.metalD)
      const s = atProp ? AF % 4 : 0
      L([79, 83, 79, 76][s] ?? 79, [F - 25, F - 22, F - 18, F - 22][s] ?? F - 25, 2, 2, P.metalD)
      if (atProp && AF % 2) { L(73, F - 15, 1, 1, '#ffd45c'); L(71, F - 17, 1, 1, '#ffb84d') }
    }
    if (a.key === 'lens') { L(63, F - 13, 24, 1, atProp ? '#fff3b0' : this.dark ? '#5a5f4a' : '#e9e4c4'); if (atProp) { L(76, F - 31, 7, 1, '#fff3b0'); L(70, F - 16, 6, 3, P.paper) } }
    if (this.atlas) {
      const pose = a.act === 'walk' ? (a.carry ? 6 : 2) + a.fr : typing ? 4 + a.fr : a.carry ? 6 : a.blink ? 1 : 0
      const left = a.dir < 0
      g.drawImage(this.atlas, pose * CW, (a.i * 2 + (left ? 1 : 0)) * CH, CW, CH, x + a.x - (left ? CW - CX : CX), y + F - CH, CW, CH)
    }
    // 头顶的小气泡：卡住“!”、干活“…”、刚送完“√”
    const bubble = a.stuck ? '!' : a.busy && typing ? '.' : a.doneT > 0 ? 'v' : ''
    if (bubble) {
      const bx = a.x, by = F - FIGURES[a.key].bh - 11
      L(bx - 7, by - 10, 14, 10, '#20242e'); L(bx - 6, by - 9, 12, 8, '#ffffff'); L(bx - 1, by, 3, 1, '#20242e'); L(bx, by - 1, 1, 1, '#ffffff'); L(bx, by + 1, 1, 1, '#20242e')
      if (bubble === '.') for (let d = 0; d < 3; d++) L(bx - 4 + d * 3, by - 5 - (AF % 3 === d ? 1 : 0), 2, 2, '#2b313d')
      if (bubble === '!') { L(bx - 1, by - 8, 2, 4, '#d8382f'); L(bx - 1, by - 3, 2, 1, '#d8382f') }
      if (bubble === 'v') for (const [dx, dy] of [[-4, -5], [-3, -4], [-2, -3], [-1, -4], [0, -5], [1, -6], [2, -7]] as const) L(bx + dx, by + dy, 1, 1, '#1f9a5c')
    }
  }
}
