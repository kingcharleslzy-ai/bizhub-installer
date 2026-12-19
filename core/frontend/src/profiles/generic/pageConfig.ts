import type { Change, Field, NativeDoc } from '@/erpnext/write/nativeDocOps'
import type { TagMeaning } from '@/components/ui/tagMeaning'

export const ATTACHMENT_TAG_CONFIG = {
  options: ['实物主图', '多件合拍入库照', '加工过程照', '发货实拍照', '退货实拍照', '生产记录表',
    '入库留底', '领料产出单', '装箱发货单', '采购收货单', '合同协议', '发票回单', '日常办公文档'] as readonly string[],
  objectPhotoSectionTitle: '实物照片',
  primaryObjectPhotoTag: '实物主图',
  groupInboundPhotoTag: '多件合拍入库照',
  emptyObjectPhotoHint: '暂无单独实物照片；各环节原图可在上方对应记录内展开查看。',
  inboundPhotoFallbackNote: '入库原图（暂无单独实物照片）',
  legacyObjectPhotoPath: '',
}

export const PRODUCTION_PAGE_CONFIG = {
  station: '工作站',
  stationId: '工作站编号',
  numberedStation: '号工作站',
  run: '生产轮次',
  runningStations: '生产中的工作站',
  stationType: '设备型号',
  installed: '在用',
  loading: '装载',
  scrap: '废料',
  batchSizeSuffix: '',
  growthSection: '生产轮次',
  processingSection: '加工',
  activeStationSuffix: '运行中',
  elapsedDaysLabel: '已运行',
  liftStage: '完工',
  startStage: '开工',
  stopStage: '停工',
  batchLabel: '批次',
  batchMeasure: '个',
  pieceUnit: '件',
  inProcessWord: '在制',
  inputWeightLabel: '投入重量',
  pickupLabel: '投料',
  monthlyPickupLabel: '本月投料',
  outputLabel: '产出',
  monthlyOutputLabel: '本月产出',
  predictedOutputLabel: '预估产出',
  outputUnit: '件',
  targetSpecLabel: '排产规格',
}

export const OBJECT_PROFILE_LABELS = { object: '实物', id: '实物编号', shortId: '实物编号', seed: '种料',
  missingBatchLabel: undefined, editObject: '改实物资料', jump: '实物档案分段',
  editRun: '改生产轮次资料', runDetail: '看生产轮次详情' }

// 不带企业层时通用页面的配置：没有企业自己的模块、品类、来源和专项页。
export const MESSAGE_SOURCE_CONFIG = {
  wechatGroups: [] as readonly string[],
  runMailPath: '',
  mailLabel: '',
  groupPrefixes: [] as string[],
  mail: { key: 'reconciliation', label: '对账邮件', keyword: '对账邮件', customerLabel: '客户', evidenceLabel: '对账四项证据',
    statementPage: '对账明细页', imageLabel: '对账证据原图', evidencePath: '', sourceKeys: ['reconciliation_mail'] },
}

export const PLAN_ORDER_CONFIG: {
  extraSources: ReadonlyArray<{ key: string, label: string, originTitle: string, mail: boolean, origin: { path: string, query: Record<string, string> } | null }>
} = { extraSources: [] }
export const MODULE_HISTORY_CONFIG: { modules: Readonly<Record<string, { module: string, label: string, path: string }>> } = { modules: {} }

// “投一张”直投：通用档案的后端开着本人收件口（#4279），网页和手机出投件入口。
export const DIRECT_INTAKE_CONFIG = { enabled: true }
// 老板五数：通用档案的后端开着 figures 口子（#4285），电脑首屏和手机“今天”出五个数。
export const BOSS_FIGURES_CONFIG = { enabled: true }

// 供应商主页“资料核对”：不带企业层时列出挂在供应商上的全部原件。
export const SUPPLIER_HOME_CONFIG = { archiveSourcePrefix: '' }

// 专项客户页用正式客户名称与客户列表的链接对应。
export const SALES_CUSTOMER_PAGE_CONFIG = {
  returnItemIdField: '',
  specialCustomerPath: '',
  specialCustomer: '',
  specialCustomerProducts: [] as { key: string; label: string }[],
}

export const SALES_DISPLAY_CONFIG = {
  productTypes: [] as string[],
  sourceLabels: {} as Record<string, string>,
  sourceDetailLabels: {} as Record<string, { label: string; showRow?: boolean }>,
  sourceFragments: {} as Record<string, string>,
  reasonLabels: {} as Record<string, string>,
  internalRefPatterns: [] as RegExp[],
  hiddenNotePrefixes: [] as string[],
  productShortNames: [] as Array<{ pattern: RegExp; label: string }>,
  productPrefixSuffix: /^\s*/,
}

export const MESSAGE_FAILURE_LABELS: Array<{ pattern: RegExp; label: string }> = []
export const PROCESSING_REVIEW_LABELS: Record<string, string> = {}
export const SUBCONTRACT_REVIEW_LABELS: Record<string, string> = {}
export const STAGE_COLORS: Record<string, string> = {}
export const INPUT_MATERIAL_LABEL = '原料'
export const MARKET_MATERIAL_LABEL = '贵金属'
export const EXTERNAL_ROUTE_LABEL = '外协加工'
export const PROCUREMENT_CATEGORY_LABELS = { platinum: '贵金属', furnace: '设备配件', wafer: '片材' }

export const SHIPMENT_KIND_FILTERS: Record<string, string[]> = {
  subcontract: ['subcontract'],
  sales: ['sale'],
  purchase: ['purchase'],
  stock: ['stock'],
  return: ['customer_return'],
  private: ['private'],
}
export const SHIPMENT_KIND_TAGS: Record<string, { label: string; meaning: TagMeaning }> = {
  sale: { label: '销售', meaning: 'done' },
  purchase: { label: '采购', meaning: 'done' },
  stock: { label: '库存', meaning: 'info' },
  subcontract: { label: '委外', meaning: 'plan' },
  customer_return: { label: '客户退货', meaning: 'notice' },
  private: { label: '私人', meaning: 'info' },
  other: { label: '其他', meaning: 'info' },
}
export const SHIPMENT_FILTER_LABELS = { subcontract: '委外', sales: '销售', purchase: '采购', stock: '库存', return: '退货', private: '私人' }

export const MAIL_CANDIDATE_LABELS: Record<string, string> = {}

export const STOCK_SPEC_FAMILY = { primary: '', primaryLabel: '', related: '', relatedLabel: '' }

export const SALES_BATCH_CONFIG = {
  itemNameOmission: undefined as RegExp | undefined,
  weightUnits: ['Gram', 'g'],
  waybillPattern: undefined as RegExp | undefined,
}

export const NATIVE_DOC_FIELDS: Record<string, Field[]> = {}

export const NATIVE_DOC_RULES = {
  showField: (_doc: NativeDoc, _field: Field) => true,
  sliceLabel: (_doc: NativeDoc, _item: string) => '',
  problem: (_doc: NativeDoc, _changes: Change[], _values: Record<string, string>) => '',
}

export const SOURCE_ORIGIN_PREFIXES: ReadonlyArray<{
  prefix: string
  kind: 'wechat' | 'im' | 'mail' | 'office' | 'manual' | 'ai_dialog' | 'system' | 'opening'
}> = []
