// 通用商贸离线样板数据（对齐 desktop/electron/guest-demo.cjs，全部为客户中立的虚构示例）
export const DEMO_WORKSPACE_META = {
  companyName: "示例商贸公司",
  subtitle: "样板数据，退出后自动重置",
  tabCount: 4,
};

export const DEMO_TODOS = [
  {
    id: "todo-po-001",
    tag: "待收货",
    tagTone: "pending",
    title: "采购到货，确认入库",
    party: "原料供应商甲",
    detail: "标准装配组件 80 件已到总仓，送货单与采购单数量一致。",
    docLabel: "采购单 PO-0001",
    when: "今天 09:40 到货",
    facts: [
      { label: "采购数量", value: "120 件" },
      { label: "本次到货", value: "80 件" },
      { label: "还差", value: "40 件" },
    ],
    actionLabel: "确认入库",
    doneLabel: "已入库",
  },
  {
    id: "todo-so-001",
    tag: "待放行",
    tagTone: "pending",
    title: "客户发货，确认放行",
    party: "设备客户甲",
    detail: "标准装配组件 32 件已拣货复核，等你确认后发运。",
    docLabel: "销售单 SO-0001",
    when: "今天 10:20 复核完成",
    facts: [
      { label: "订购数量", value: "50 件" },
      { label: "本次发货", value: "32 件" },
      { label: "发货后待交", value: "18 件" },
    ],
    actionLabel: "确认放行",
    doneLabel: "已放行",
  },
  {
    id: "todo-stock-001",
    tag: "库存偏低",
    tagTone: "info",
    title: "原料粉低于安全库存",
    party: "生产备料区",
    detail: "通用原料粉还剩 160 千克，按近两周用量建议本周补采 200 千克。",
    docLabel: "安全库存 200 千克",
    when: "今天 08:00 盘点",
    facts: [
      { label: "当前可用", value: "160 千克" },
      { label: "安全库存", value: "200 千克" },
      { label: "建议补采", value: "200 千克" },
    ],
    actionLabel: "设为关注",
    doneLabel: "已关注",
  },
];

export const DEMO_LEDGER_ITEMS = [
  {
    id: "SO-0001",
    kind: "sales",
    kindLabel: "销售",
    party: "设备客户甲",
    itemSummary: "标准装配组件 50 件，已发 32 件",
    amount: "¥64,000",
    date: "今天",
    status: "部分发货",
  },
  {
    id: "SO-0002",
    kind: "sales",
    kindLabel: "销售",
    party: "设备客户乙",
    itemSummary: "精密安装座 120 件，已全部发货",
    amount: "¥122,400",
    date: "昨天",
    status: "已完成",
  },
  {
    id: "PO-0001",
    kind: "procurement",
    kindLabel: "采购",
    party: "原料供应商甲",
    itemSummary: "标准装配组件 120 件，已收 80 件",
    amount: "¥45,600",
    date: "12月6日",
    status: "收货中",
  },
  {
    id: "PO-0002",
    kind: "procurement",
    kindLabel: "采购",
    party: "包装供应商乙",
    itemSummary: "通用原料粉 500 千克",
    amount: "¥28,500",
    date: "12月5日",
    status: "待到货",
  },
];

export const DEMO_METRICS = [
  { label: "本月销售", value: "¥186,400", trend: "比上月多 12.4%" },
  { label: "本月采购入库", value: "¥74,100", trend: "2 笔在收货" },
  { label: "库存货值", value: "¥215,800", trend: "约 19 天卖完" },
  { label: "待收货款", value: "¥38,000", trend: "都在账期内" },
];

export const DEMO_STOCK_BARS = [
  { name: "标准装配组件", location: "总仓", qty: "88 件", percent: 74 },
  { name: "精密安装座", location: "总仓", qty: "145 件", percent: 88 },
  { name: "通用原料粉", location: "备料区", qty: "160 千克", percent: 38 },
];

export const DEMO_ACTIVITY = [
  { time: "10:20", text: "仓库为设备客户甲拣货 32 件" },
  { time: "09:40", text: "原料供应商甲送到标准装配组件 80 件" },
  { time: "08:00", text: "备料区盘点，通用原料粉剩 160 千克" },
];

export const DEMO_ASK_SUGGESTIONS = [
  {
    id: "sales",
    question: "这个月卖了多少？",
    answer: "本月销售 ¥186,400，比上月多 12.4%。最大一笔是设备客户乙 ¥122,400，已全部发货。",
  },
  {
    id: "pending",
    question: "还有哪些货没交？",
    answer: "设备客户甲订了标准装配组件 50 件，已发 32 件，还有 18 件待交。",
  },
  {
    id: "todo",
    question: "今天要我批什么？",
    answer: "有 2 件等你拍板：采购到货确认入库、客户发货确认放行。另有原料粉库存偏低提醒。",
  },
];
