import type { DefineComponent, Ref } from 'vue'

// 类型检查用：老桌面版只用 frappe-ui 的取数三样（useList / useCall / useDoc）和右下角浮出提示（toast / ToastProvider），这里写它们对外的样子。
// frappe-ui 发的是源码，按老桌面版更严的类型规矩去查它的源码会报一堆与本项目无关的错；
// 所以类型检查经 tsconfig.app.json 的 paths 只看这一份，打包和运行仍用 node_modules 里的真包。
// 升级 frappe-ui 时对照它 src/data-fetching 下 useList、useCall、useDoc 的 types.ts 核一遍。
type Getter<T> = T | (() => T)
type CacheKey = string | number | (string | number | boolean | null | undefined)[]

interface ReadResult<TData> {
  data: TData | null
  loading: boolean
  error: Error | null
  isFinished: boolean
  reload: () => Promise<unknown>
  fetch: () => Promise<unknown>
}

export interface UseListOptions<T> {
  doctype: string
  fields?: (keyof T | string | Record<string, unknown>)[]
  filters?: Getter<Record<string, unknown>>
  orderBy?: string
  start?: number
  limit?: number
  groupBy?: string
  immediate?: boolean
  refetch?: boolean
  baseUrl?: string
  cacheKey?: CacheKey
  transform?: (data: T[]) => T[]
  onSuccess?: (data: T[]) => void
  onError?: (error: Error) => void
}

export interface UseListResponse<T> extends ReadResult<T[]> {
  hasNextPage: boolean
  next: () => void
}

export function useList<T = Record<string, unknown>>(options: UseListOptions<T>): UseListResponse<T>

export interface UseCallOptions<TResponse, TParams> {
  url: string | Ref<string>
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE'
  params?: TParams | (() => TParams)
  cacheKey?: CacheKey
  immediate?: boolean
  refetch?: boolean
  baseUrl?: string
  initialData?: TResponse
  transform?: (data: TResponse) => TResponse
  onSuccess?: (data: TResponse) => void
  onError?: (error: Error) => void
}

export interface UseCallResponse<TResponse, TParams> extends ReadResult<TResponse> {
  submit: (params?: TParams) => Promise<TResponse>
  reset: () => void
}

export function useCall<TResponse = unknown, TParams = undefined>(
  options: UseCallOptions<TResponse, TParams>,
): UseCallResponse<TResponse, TParams>

export interface UseDocOptions {
  doctype: string
  name: string
  immediate?: boolean
  baseUrl?: string
  url?: string
}

export interface UseDocResponse<T> {
  doc: T | null
  onSuccess: (callback: (doc: T) => void) => void
  loading: boolean
  error: Error | null
  isFinished: boolean
  reload: () => Promise<unknown>
  fetch: () => Promise<unknown>
  setValue: { submit: (values: Partial<T>) => Promise<T>; loading: boolean; error: Error | null }
  delete: { submit: () => Promise<unknown>; loading: boolean; error: Error | null }
}

export function useDoc<T = Record<string, unknown>>(options: UseDocOptions): UseDocResponse<T>

export function frappeRequest<T = unknown>(options: {
  url: string
  method: 'GET' | 'POST'
  params: Record<string, unknown>
  /** 真包 RequestOptions 自带：中断过期请求（左下角搜索边打边搜用）。 */
  signal?: AbortSignal
}): Promise<T>

export function call<T = unknown>(method: string, params?: Record<string, unknown>): Promise<T>

// 办完事右下角浮出一句话：外壳装一次 ToastProvider，页面调 toast.success / toast.error（frappe-ui src/components/Toast）。
type ToastMessage = string
type ToastFn = (message: ToastMessage, options?: { description?: string; duration?: number }) => string | number
export const toast: ToastFn & { success: ToastFn; error: ToastFn; warning: ToastFn; info: ToastFn }
export const ToastProvider: DefineComponent

// 鼠标移上去的文字说明（frappe-ui src/components/Tooltip）：只有图标的按钮统一经 components/ui/UiIconButton.vue 用它。
export const Tooltip: DefineComponent<{ text?: string; side?: 'top' | 'right' | 'bottom' | 'left'; hoverDelay?: number; offset?: number; disabled?: boolean }>
// 点开的浮层（frappe-ui src/components/Popover，reka-ui 底）：共用筛选栏 components/ui/UiFilterBar.vue 的“筛选 (N)”弹层用它。
export const Popover: DefineComponent<{ open?: boolean; side?: 'top' | 'right' | 'bottom' | 'left'; align?: 'start' | 'center' | 'end'; offset?: number; bare?: boolean; arrow?: boolean; dismissible?: boolean; matchTriggerWidth?: boolean }>
// 点开的菜单（frappe-ui src/components/Dropdown）：左下角账户名弹出的菜单用它。
// 可搜索下拉（frappe-ui src/components/Combobox，reka-ui 底）：录入页往来方、货品、仓库的服务器搜索 components/ui/UiLinkPicker.vue 用它。
export interface ComboboxOption { label: string; value: string; description?: string; disabled?: boolean }
export const Combobox: DefineComponent<{ modelValue?: string | null; options?: ComboboxOption[]; query?: string; open?: boolean; filterable?: boolean; openOnFocus?: boolean; size?: 'sm' | 'md' | 'lg' | 'xl'; variant?: 'subtle' | 'outline' | 'ghost'; placeholder?: string; emptyText?: string; loading?: boolean; disabled?: boolean }>
export interface DropdownOption { label: string; icon?: unknown; onClick?: () => void; condition?: () => boolean }
export const Dropdown: DefineComponent<{ options?: (DropdownOption | { group: string; items: DropdownOption[] })[]; side?: 'top' | 'right' | 'bottom' | 'left'; align?: 'start' | 'center' | 'end'; offset?: number; open?: boolean }>
// 手机页外壳（frappe-ui src/components/MobileShell、MobileNav、BottomSheet）：views/mobile 和 components/mobile 用。
export function providePortalTarget(target: string): void
export function usePortalTarget(): Readonly<Ref<string | HTMLElement | undefined>>
export const PageHeaderBase: DefineComponent
export const MobileShell: DefineComponent
export const MobileNav: DefineComponent
export const MobileNavItem: DefineComponent<{ label: string; icon?: unknown; route?: string | Record<string, unknown>; href?: string; active?: boolean }>
export const BottomSheet: DefineComponent<{ open?: boolean; title?: string; dismissible?: boolean }>
// 头像（frappe-ui src/components/Avatar）：没图时写名字首字；消息页聊天流的人名头像用它（components/chat/ChatBubble.vue）。
export const Avatar: DefineComponent<{ image?: string; label?: string; size?: 'xs' | 'sm' | 'md' | 'lg' | 'xl' | '2xl' | '3xl'; shape?: 'circle' | 'square'; theme?: 'gray' | 'blue' | 'green' | 'amber' | 'red' | 'violet' }>

// 已安装的官方设置和表单零件。输入框公开 focus()，供登录页恢复焦点。
type FieldProps = { id?: string; label?: string; required?: boolean; disabled?: boolean; description?: string }
type TextField = DefineComponent<FieldProps & {
  modelValue?: string; placeholder?: string; size?: 'xs' | 'sm' | 'md' | 'lg'; variant?: 'outline' | 'subtle' | 'ghost'
}, { focus: (options?: FocusOptions) => void }>
export const TextInput: TextField
export const Password: TextField
export const Checkbox: DefineComponent<FieldProps & { modelValue?: boolean | 0 | 1 }>
export const Switch: DefineComponent<FieldProps & { modelValue?: boolean; 'onUpdate:modelValue'?: (value: boolean) => void }>
export const SettingsHeader: DefineComponent<{ title?: string; description?: string }>
export const SettingsBody: DefineComponent
export const SettingsRow: DefineComponent<{ title: string; description?: string; labelFor?: string }>
export const Alert: DefineComponent<{ title?: string; description?: string; theme?: 'gray' | 'blue' | 'green' | 'amber' | 'red' }>
export const Button: DefineComponent<{ href?: string; variant?: 'solid' | 'subtle' | 'outline' | 'ghost' }>
