import type { TagMeaningName } from '@bizhub-shared/businessIcons'

// 小标签颜色只有一套含义，全站通用（所有者 2026-11-12）。页面只报“这是哪种意思”，
// 颜色在这里一处决定；不在页面里按状态挑颜色。
//   plan   蓝   计划、安排、进行中
//   done   绿   办成了、对上了、结清了
//   notice 橙   要留意、有改动、没办完
//   error  红   出错、作废、报废
//   watch  淡紫 持续关注
//   info   灰   普通说明
// 品类专色（某企业的产品类别）不属于含义：有哪些品类、什么颜色由企业登记
// （@bizhub-shared/businessIcons 的 tagCategories），通用层不写具体品类。
// 企业自己的状态词/工序名的含义也由企业登记（tagMeanings），页面用 registeredTagMeaning 取。
export type TagMeaning = TagMeaningName

export { registeredTagMeaning, tagCategoryKey, tagCategoryOfRef } from '@bizhub-shared/businessIcons'
