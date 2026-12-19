<script setup lang="ts">
// 智能助手办公楼：同屋合并后按房间数排，最后一间是设备间。
// 画面在两层画布里（见 officeScene.ts），房间名和“现在在干什么”是普通网页文字，键盘和读屏都能用。
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { BASE, FIGURES, GAP, OfficeScene, RH, ROOF, RW, SERVER_COLOR, figureOf } from './officeScene'

export type OfficeRoom = {
  id: string
  room: string
  figure?: string | null
  state: 'work' | 'idle' | 'stuck' | 'watch'
  text: string
  label: string
  // 同住这间房的助手（第一位是点进去先开的那位）；只住一位时可不给。
  members?: string[]
}

const props = defineProps<{
  rooms: OfficeRoom[]
  server: { room: string; text: string; state: 'work' | 'idle' | 'stuck' | 'watch' }
  selectedId?: string | null
  // 整页只有这栋楼时（电脑端）：高度也用满到窗口底。
  fill?: boolean
}>()
const emit = defineEmits<{ (event: 'select', id: string): void }>()

const stage = ref<HTMLElement | null>(null)
const building = ref<HTMLElement | null>(null)
const bg = ref<HTMLCanvasElement | null>(null)
const fg = ref<HTMLCanvasElement | null>(null)
const size = ref({ width: 0, height: 0, W: 1, H: 1, rh: 88, rooms: [] as { x: number; y: number }[] })
const stageHeight = ref<number>()
let scene: OfficeScene | null = null
let resize: ResizeObserver | null = null
let themeWatch: MutationObserver | null = null
let resizeTimer = 0
// 上次排版时的可用宽度。
let fittedWidth = 0
// 页面滚动条出现、消失会让可用宽度来回差十几像素：楼一变高滚动条出来、宽度变窄楼又变矮、滚动条消失又变宽，
// 来回重排就是“一缩一放地抽”。所以变宽不到这么多不重排；变窄到楼放不下时照样重排（缩完不会再触发变宽重排）。
const WIDEN_SLACK = 32
const BOTTOM_GAP = 24
let fittedHeight = 0
function onWindowResize() {
  if (window.innerHeight === fittedHeight) return
  window.clearTimeout(resizeTimer)
  resizeTimer = window.setTimeout(fit, 80)
}

const figures = computed(() => props.rooms.map((room) => figureOf(room.figure)))
const all = computed(() => [
  ...props.rooms.map((room, index) => ({ ...room, color: FIGURES[figures.value[index] ?? 'plain'].colors[0] })),
  { id: 'models', room: props.server.room, state: props.server.state, text: props.server.text,
    label: `${props.server.room}，${props.server.text}`, color: SERVER_COLOR, figure: null },
])

function isDark() {
  return document.documentElement.dataset.theme === 'dark'
}
function fit() {
  if (!scene || !stage.value) return
  fittedWidth = stage.value.clientWidth
  // 楼撑满页面：宽度用满，高度到窗口底为止（不让页面出滚动条）。
  const height = props.fill ? window.innerHeight - stage.value.getBoundingClientRect().top - BOTTOM_GAP : Infinity
  fittedHeight = window.innerHeight
  const room = Math.max(160, height)
  stageHeight.value = props.fill ? room : undefined
  let fitWidth = props.fill ? fittedWidth : Math.min(fittedWidth, 1128)
  let fitHeight = room
  if (props.fill && fittedWidth >= 560) {
    // 给画布整层的整数倍空间，避免侧栏开合时楼层数跳动。奇数间在够宽时铺满一层，不留空房。
    const count = all.value.length
    const floors = count % 2 && fittedWidth >= count * (RW + GAP) ? 1 : 2
    const columns = Math.ceil(count / floors)
    const gridWidth = GAP + columns * (RW + GAP)
    const gridHeight = ROOF + BASE + floors * (RH + GAP) - GAP
    const dpr = window.devicePixelRatio || 1
    const zoom = Math.max(2, Math.ceil(fittedWidth * dpr / gridWidth)) / dpr
    fitWidth = gridWidth * zoom
    fitHeight = Math.max(gridHeight, Math.min(gridHeight * 1.5, room * gridWidth / fittedWidth)) * zoom
  }
  const plan = scene.fit(fitWidth, fitHeight)
  // 撑满时不留整数倍放大剩下的边：画布按整数倍画，再按比例拉到可用宽高（像素保持方块，个别差一个设备像素）。
  const scale = props.fill ? Math.min(fittedWidth / plan.W, room / plan.H) : 0
  const width = scale ? Math.floor(plan.W * scale) : plan.cssWidth
  const tall = scale ? Math.floor(plan.H * scale) : plan.cssHeight
  size.value = { width, height: tall, W: plan.W, H: plan.H, rh: plan.rh, rooms: plan.rooms }
}
function pushStatus() {
  props.rooms.forEach((room, index) => scene?.setStatus(index, { busy: room.state === 'work', stuck: room.state === 'stuck' }))
}

onMounted(() => {
  if (!bg.value || !fg.value || !building.value) return
  scene = new OfficeScene(bg.value, fg.value, building.value)
  scene.setDark(isDark())
  scene.setFigures(figures.value)
  fit()
  pushStatus()
  // 只看宽度：楼自己变高引起的回调（宽度没变）不重排。
  resize = new ResizeObserver(() => {
    const width = stage.value?.clientWidth || 0
    const tooNarrow = width < size.value.width
    if (!tooNarrow && width - fittedWidth < WIDEN_SLACK) return
    window.clearTimeout(resizeTimer)
    resizeTimer = window.setTimeout(fit, 80)
  })
  if (stage.value) resize.observe(stage.value)
  window.addEventListener('resize', onWindowResize)
  themeWatch = new MutationObserver(() => scene?.setDark(isDark()))
  themeWatch.observe(document.documentElement, { attributes: true, attributeFilter: ['data-theme'] })
})
onBeforeUnmount(() => {
  window.clearTimeout(resizeTimer)
  resize?.disconnect()
  window.removeEventListener('resize', onWindowResize)
  themeWatch?.disconnect()
  scene?.destroy()
  scene = null
})

watch(() => figures.value.join(), () => { scene?.setFigures(figures.value); fit(); pushStatus() })
watch(() => props.rooms.map((room) => room.state).join(), pushStatus)

function place(index: number) {
  const room = size.value.rooms[index]
  if (!room) return { display: 'none' }
  const { W, H } = size.value
  return { left: `${(room.x / W) * 100}%`, top: `${(room.y / H) * 100}%`, width: `${(RW / W) * 100}%`, height: `${(size.value.rh / H) * 100}%` }
}
</script>

<template>
  <div ref="stage" class="office" :style="{ height: stageHeight ? `${stageHeight}px` : undefined }">
    <div ref="building" class="office__building" :style="{ width: `${size.width}px`, height: `${size.height}px` }">
      <canvas ref="bg" aria-hidden="true"></canvas>
      <canvas ref="fg" aria-hidden="true"></canvas>
      <button v-for="(room, index) in all" :key="room.id" type="button" class="office__room"
        :class="[`is-${room.state}`, { 'is-open': selectedId === room.id }]"
        :style="{ ...place(index), '--office-room': room.color }" :aria-label="room.label" @click="emit('select', room.id)">
        <span class="office__plate">
          <strong>{{ room.room }}</strong>
          <span class="office__status"><i class="office__dot" aria-hidden="true"></i><em>{{ room.text }}</em></span>
        </span>
      </button>
    </div>
  </div>
</template>

<style scoped>
.office { display: grid; place-items: center; min-width: 0; }
.office__building { position: relative; max-width: 100%; border-radius: var(--ds-radius-card); overflow: hidden; }
.office__building canvas { position: absolute; inset: 0; width: 100%; height: 100%; display: block; image-rendering: pixelated; }
.office__room { position: absolute; margin: 0; padding: 0; border: 0; border-radius: 3px; background: none; text-align: left; cursor: pointer; }
.office__room::after { content: ''; position: absolute; inset: 0; border-radius: 3px; box-shadow: inset 0 0 0 2px var(--office-room); opacity: 0; transition: opacity var(--ds-motion-fast) var(--ds-ease-out); }
.office__room:hover::after, .office__room:focus-visible::after, .office__room.is-open::after { opacity: 1; }
.office__room:focus-visible { outline: none; }
.office__plate { position: absolute; left: var(--ds-space-1); top: var(--ds-space-1); display: grid; max-width: calc(100% - var(--ds-space-2)); padding: var(--ds-space-1) var(--ds-space-2); border-radius: var(--ds-radius-tag); background: color-mix(in oklch, var(--ds-card) 84%, transparent); }
.office__plate strong { color: var(--ds-text); font-size: var(--ds-fs-caption); font-weight: var(--ds-weight-medium); line-height: 1.5; }
.office__status { display: flex; align-items: baseline; gap: var(--ds-space-1); min-width: 0; color: var(--ds-secondary); font-size: var(--ds-fs-tag); line-height: 1.45; }
.office__plate em { min-width: 0; font-style: normal; font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.office__dot { flex: none; width: 6px; height: 6px; border-radius: 50%; background: var(--ds-neutral); }
.is-work .office__dot { background: var(--ds-success); box-shadow: 0 0 0 3px var(--ds-success-bg); }
.is-work .office__status { color: var(--ds-text); }
.is-stuck .office__dot { background: var(--ds-danger); box-shadow: 0 0 0 3px var(--ds-danger-bg); }
.is-stuck .office__status { color: var(--ds-danger); }
.is-watch .office__dot { background: var(--ds-warn); box-shadow: 0 0 0 3px var(--ds-warn-bg); }
.is-watch .office__status { color: var(--ds-warn); }
</style>
