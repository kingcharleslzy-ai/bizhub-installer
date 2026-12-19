// 页面读数失败的共用登记：第一次就没读到（手上没有上次的数）的读取登记在这里，
// 页面外壳（ReadFailureGate）看到有登记就盖住页面，显示“读取失败＋重试”，
// 页面不会把空当成“没有”“0”“暂无”给人看。useReadResource 默认登记；其他自己取数的共用读取也调 reportReadFailure。
import { computed, reactive } from 'vue'

export type ReadFailure = { message: string; retry: () => void }

const failures = reactive(new Map<symbol, ReadFailure>())

// failure 为 null 表示这一处已读到（或已卸载），撤掉登记。
export function reportReadFailure(id: symbol, failure: ReadFailure | null) {
  if (failure) failures.set(id, failure)
  else failures.delete(id)
}

export const pageReadFailures = computed(() => [...failures.values()])
