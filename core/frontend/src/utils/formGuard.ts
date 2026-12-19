// 全站手动输入表单共用的两件小事，只在这一处写：
// 1. 有上限的数量、金额框，填超了当场改成上限（clampNumberValue + v-clamp）；
// 2. 点“保存 / 预览”时把没填好的栏就地标红、旁边写原因，并滚到第一个错处聚焦（useFormGuard + FieldError）。
// 为什么：以前按钮在没填全时静默灰掉、原因写在底部一行，员工要自己猜哪栏错了（所有者 12-14 拍板改成点了再就地提示）。
// 做法照浏览器原生表单的无障碍写法：错的栏 aria-invalid="true"，原因用 aria-describedby 只在出错时挂上；
// 提交失败把焦点移到第一个错栏，读屏会读出原因。不引第三方表单库。
import { computed, nextTick, reactive, ref, type Directive } from 'vue'

export interface ClampOptions {
  min?: number | null
  max?: number | null
  /** 截到上限时保留几位小数，金额默认 2 位。 */
  decimals?: number
}

/** 填超上限改成上限，负数改成下限；空着、填到一半（如 “10.”）、不是数字的照原样，不打断输入。 */
export function clampNumberValue<T extends string | number | null | undefined>(raw: T, options: ClampOptions): T | number {
  if (raw === '' || raw == null) return raw
  const value = Number(raw)
  if (!Number.isFinite(value)) return raw
  const { min, max, decimals = 2 } = options
  const scale = 10 ** decimals
  // 上限往下取到小数位，保证改后的数一定不超过上限。
  if (max != null && Number.isFinite(max) && value > max + 0.5 / scale) return Math.max(Math.floor(max * scale + 1e-6) / scale, min ?? -Infinity)
  if (min != null && Number.isFinite(min) && value < min) return min
  return raw
}

export interface ClampBinding extends ClampOptions {
  /** 刚改过时告诉页面一声：bound 是 max（填超了改成上限，页面可提示“已按上限填入”）或 min（负数改成下限）。 */
  onClamp?: (value: number, bound: 'max' | 'min') => void
}

const clampState = new WeakMap<HTMLInputElement, { options: ClampBinding; listener: () => void }>()

/** 数字框指令：v-clamp="{ max: 810 }"。改输入框的值后补发一次 input 事件，v-model 随之拿到改后的数。
 *  只挂在业务数量、金额这种有明确上限的框上；年份筛选这类边输边查的框不要挂，免得输 2026 时把中间的 2 改掉。 */
export const vClamp: Directive<HTMLInputElement, ClampBinding | null | undefined> = {
  mounted(el, binding) {
    const state = { options: binding.value || {}, listener: () => {} }
    state.listener = () => {
      const raw = el.value
      const fixed = clampNumberValue(raw, state.options)
      if (fixed === raw) return
      el.value = String(fixed)
      el.dispatchEvent(new Event('input', { bubbles: true }))
      if (typeof fixed === 'number') state.options.onClamp?.(fixed, Number(raw) > fixed ? 'max' : 'min')
    }
    clampState.set(el, state)
    el.addEventListener('input', state.listener)
  },
  updated(el, binding) {
    const state = clampState.get(el)
    if (state) state.options = binding.value || {}
  },
  beforeUnmount(el) {
    const state = clampState.get(el)
    if (state) el.removeEventListener('input', state.listener)
    clampState.delete(el)
  },
}

export type FieldErrors = Record<string, string | false | null | undefined>

let guardCount = 0

/** 字段级校验状态。errors 是“每栏现在错在哪”的实时计算，点过一次保存后才显示，改对了立刻消失。
 *  栏位用 v-bind="guard.bind('amount')" 挂上，原因用 <FieldError :guard="guard" name="amount" /> 写在框下。 */
export function useFormGuard(...initial: Array<() => FieldErrors>) {
  const sources = reactive<Array<() => FieldErrors>>([...initial])
  const attempted = ref(false)
  const prefix = `field-error-${++guardCount}`
  const errors = computed(() => {
    const all: Record<string, string> = {}
    for (const source of sources) {
      for (const [key, message] of Object.entries(source())) if (message && !all[key]) all[key] = message
    }
    return all
  })
  const invalid = computed(() => Object.keys(errors.value).length > 0)
  const message = (key: string) => (attempted.value && errors.value[key]) || ''
  const id = (key: string) => `${prefix}-${key.replace(/[^\w-]/g, '_')}`
  function bind(key: string) {
    const text = message(key)
    const invalid: 'true' | 'false' = text ? 'true' : 'false'
    return { 'data-field': key, 'aria-invalid': invalid, 'aria-describedby': text ? id(key) : undefined }
  }
  /** 点保存时调用：全对返回 true；有错就标红并滚到第一个错栏聚焦，返回 false。 */
  function check(root?: Element | null) {
    attempted.value = true
    if (!invalid.value) return true
    void nextTick(() => focusFirst(root, Object.keys(errors.value)))
    return false
  }
  return reactive({
    attempted, errors, invalid, message, id, bind, check,
    extend: (source: () => FieldErrors) => { sources.push(source) },
    reset: () => { attempted.value = false },
  })
}

export type FormGuard = ReturnType<typeof useFormGuard>

/** 按页面上的先后顺序找第一个出错的栏，滚到屏幕中间再聚焦；栏本身不能聚焦（一组分配行）就聚焦里面第一个框。 */
export function focusFirst(root: Element | null | undefined, keys: string[], fallback?: Element | null) {
  const wanted = new Set(keys)
  const scope = root || document
  const target = [...scope.querySelectorAll<HTMLElement>('[data-field]')].find((el) => wanted.has(el.dataset.field || ''))
  const element = target || (fallback as HTMLElement | null | undefined)
  if (!element) return
  element.scrollIntoView({ behavior: 'smooth', block: 'center' })
  const focusable = element.matches('input, select, textarea, button, [tabindex]')
    ? element : element.querySelector<HTMLElement>('input:not([disabled]), select:not([disabled]), textarea:not([disabled]), button:not([disabled])')
  focusable?.focus({ preventScroll: true })
}
