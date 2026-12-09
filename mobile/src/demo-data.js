// 通用商贸与轻制造离线样板数据（对齐 desktop/electron/guest-demo.cjs，100% 客户中立）
export const DEMO_WORKSPACE_META = {
  companyName: "示例商贸企业（样板间）",
  subtitle: "采购 · 销售 · 库存 · 经营待办",
  tabCount: 4,
};

export const DEMO_TODOS = [
  {
    id: "todo-po-001",
    tag: "收货核对",
    tagTone: "pending",
    title: "采购到货待确认入库",
    party: "原料供应商甲（演示）",
    detail: "标准装配组件 80 件已到样板总仓，送货单与采购合同数量一致。",
    refCode: "DEMO-PO-001",
    actionLabel: "确认入库",
    doneLabel: "已确认入库",
  },
  {
    id: "todo-so-001",
    tag: "发货复核",
    tagTone: "pending",
    title: "客户出库单待签字放行",
    party: "设备客户甲（演示）",
    detail: "标准装配组件 32 件已完成拣货复核，待主管确认出库并发运。",
    refCode: "DEMO-SO-001",
    actionLabel: "确认放行",
    doneLabel: "已放行出库",
  },
  {
    id: "todo-stock-001",
    tag: "库存提醒",
    tagTone: "info",
    title: "备料区安全库存提醒",
    party: "生产备料区",
    detail: "通用原料粉当前可用库存 160 千克，建议本周补采 200 千克。",
    refCode: "INV-SAFE-03",
    actionLabel: "转为关注",
    doneLabel: "已设为关注",
  },
];

export const DEMO_LEDGER_ITEMS = [
  {
    id: "DEMO-SO-001",
    kind: "sales",
    kindLabel: "销售订单",
    party: "设备客户甲（演示）",
    itemSummary: "标准装配组件 · 50 件（已发 32 件）",
    amount: "¥ 64,000",
    date: "今日 10:20",
    status: "部分发货",
  },
  {
    id: "DEMO-SO-002",
    kind: "sales",
    kindLabel: "销售订单",
    party: "设备客户乙（演示）",
    itemSummary: "精密安装座 · 120 件（已全发）",
    amount: "¥ 122,400",
    date: "昨日 16:45",
    status: "已完成",
  },
  {
    id: "DEMO-PO-001",
    kind: "procurement",
    kindLabel: "采购订单",
    party: "原料供应商甲（演示）",
    itemSummary: "标准装配组件 · 120 件（已收 80 件）",
    amount: "¥ 45,600",
    date: "2 天前",
    status: "收货中",
  },
  {
    id: "DEMO-PO-002",
    kind: "procurement",
    kindLabel: "采购订单",
    party: "包装供应商乙（演示）",
    itemSummary: "通用原料粉 · 500 千克",
    amount: "¥ 28,500",
    date: "3 天前",
    status: "待到货",
  },
];

export const DEMO_METRICS = [
  { label: "本月销售签约", value: "¥ 186,400", trend: "较上月 +12.4%" },
  { label: "本月采购入库", value: "¥ 74,100", trend: "2 笔执行中" },
  { label: "在库可用货值", value: "¥ 215,800", trend: "周转 19 天" },
  { label: "待收客户货款", value: "¥ 38,000", trend: "账期内正常" },
];

export const DEMO_STOCK_BARS = [
  { name: "标准装配组件", location: "样板总仓", qty: "88 件", percent: 74 },
  { name: "精密安装座", location: "样板总仓", qty: "145 件", percent: 88 },
  { name: "通用原料粉", location: "生产备料区", qty: "160 千克", percent: 38 },
];
