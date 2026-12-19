import { computed, toValue, type MaybeRefOrGetter } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { applyTableFilters, datasetColumns, decodeTableTransform, describeTransform, sortRows, type PresentRow } from '../dataView'
import { COLUMN_DICTIONARY } from '@bizhub-desktop-profile/generated/columnDictionary'

// Columns of one page table from the generated column dictionary: labels,
// formats, enum translation, aliases and the default-visible fields.
export function useDatasetColumns(datasetId: MaybeRefOrGetter<string | undefined>) {
  return computed(() => {
    const id = toValue(datasetId)
    return id ? datasetColumns(COLUMN_DICTIONARY, id) : null
  })
}

// 不用 DataView 渲染的列表页（一行一件的流水）仍接住总监的表格筛选 ?t=：
// 认出它属于哪个数据集，套筛选条件（按月分组的流水自己排日期，只有 sort: true 的
// 列表才套排序；列选择对一行一件的列表没有意义），并给出一句人话描述与清除动作。
export function useTableTransformFilter(datasetIds: MaybeRefOrGetter<readonly string[]>, options: { sort?: boolean } = {}) {
  const route = useRoute()
  const router = useRouter()

  const active = computed(() => {
    for (const datasetId of toValue(datasetIds)) {
      const dataset = datasetColumns(COLUMN_DICTIONARY, datasetId)
      if (!dataset) continue
      const transform = decodeTableTransform(route.query.t, datasetId, dataset.columns.map((column) => column.field))
      if (transform?.filter?.length || (options.sort && transform?.sort)) return { datasetId, transform, columns: dataset.columns }
    }
    return null
  })

  const description = computed(() => (active.value
    ? describeTransform({
      dataset_id: active.value.datasetId,
      filter: active.value.transform.filter,
      ...(options.sort ? { sort: active.value.transform.sort } : {}),
    }, active.value.columns)
    : ''))

  function apply<T extends PresentRow>(rows: readonly T[], datasetId?: string): T[] {
    const current = active.value
    if (!current || (datasetId && current.datasetId !== datasetId)) return [...rows]
    const filtered = applyTableFilters(rows, current.columns, current.transform.filter || []) as T[]
    const sort = options.sort ? current.transform.sort : undefined
    return sort ? sortRows(filtered, current.columns, { field: sort.field, direction: sort.dir }) as T[] : filtered
  }

  function clear() {
    if (route.query.t === undefined) return
    const query = { ...route.query }
    delete query.t
    void router.replace({ query })
  }

  return { active, description, apply, clear }
}
