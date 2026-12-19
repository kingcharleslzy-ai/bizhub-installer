# bizhub_erp

BizHub 在 ERPNext 上的扩展应用（Frappe 官方扩展办法）：ERPNext 原生没有、只有我们才有的栏位和对象都放这里，
ERPNext 升级不会丢。不往备注、长文本里写任何联动。

- 自定义字段：`fixtures/custom_field.json`（来源键 `bizhub_source_key`、客户确认方式和业务开关、订单行号等）。
- 自定义单据类型：开票主体 `Payer Entity`；同时用作会计维度，发票、付款、总账分录都带上主体，报表按主体分开看。
- 只带结构定义，不带任何企业的数据：开票主体的具体记录（公司名等）留在各站点上。
- “一次办完”的批量写入口：白名单方法 `bizhub_erp.ledger_apply.apply`（`ledger_apply.py`），跟镜像走。原来站点上的服务端脚本
  `bizhub_ledger_apply`（服务器部署目录里的旧脚本）等正式站点换上带它的镜像、后端改调新路径后停用。
  同一请求里指回前面新建单某一行写成 `$引用名.明细表.第几行`，只此一份。
- 自定义单据类型：增值税发票 `VAT Invoice`（票号、销项／进项、我方主体 `payer_entity`、对方、开票日期、金额税额、红字票指原票、来源键），
  子表“分配” `VAT Invoice Allocation` 写明这张票分到哪几张销售单（销项）或采购应付单（进项）、各分多少。要提交才算数；分配要改就作废、修订后再提交。
  已开票多少在 ERPNext 里对分配子表按单号分组求和。销售单、采购应付单上原来的税票号、已开票金额两栏停用（只读，只有老单）。
- 开票主体用 ERPNext 自带的会计维度 `payer_entity`（单据单头和账本分录上都有，自带报表按它分开看）；我们自己的主体栏 `bizhub_entity` 停用（只读，只有老单）。
- 单据事件钩子：销售单、采购应付单作废时不因增值税发票的分配指着它而拦下（作废重开后由我们后端的税票负责方把分配改指新单）。
- 报表“按总数对账”（Customer Totals Reconciliation，`bizhub_erp/report/customer_totals_reconciliation/`）：每家客户、每个货品的剩余未开票＝期初未开票订单（那天的底数）＋之后的出货（按计价数量：开过销售单、发货单已关闭或开足的按开的数）－退回－已开票（按销售单自己的货品和数量，期初发票不算），金额＝剩余×最近一次含税单价，再加原生付款台账的应收余额。原生报表一张只读一种单据，“已发货待开票”要销售单行连回发货单行，按月开具的税票销售单不从发货单开，所以登记这一张。客户页“剩余未开票”只读它；按总数对账的客户，发货单开票状态只作参考。
- 以后由扩展包接管：其余页面汇总报表。

页面：扩展包不带页面。给人看的页面只有桌面版一套（仓库根的 `frontend/`，网页版同一套），直读 ERPNext 的单据和报表接口；
启动数据走 `bizhub_erp.api.desktop_boot`。原来由 ERPNext 在 `/bizhub` 提供的网页版前端已随客户端重做（11-29）删掉。

镜像：`Containerfile` 在官方 ERPNext 镜像上加入通用扩展包；企业扩展包由部署单独挂载；GitHub 托管机器构建（`.github/workflows/erpnext-image.yml`），
推到 `ghcr.io/kingcharleslzy-ai/bizhub-erp:<提交号>`，生产机只拉镜像。镜像只写在部署设定 `deploy/erpnext/compose.yml` 开头一处，换镜像、退回、启动的做法见 `deploy/erpnext/README.md`。

首次安装前，在干净的隔离站点用 Frappe 原生的 Module Def 登记 `BizHub ERP`，App Name 填
`bizhub_erp`，使用应用模块。安装钩子会先用这个模块登记字段。已有定义时沿用同一条。
用 `bench --site <测试站点> install-app bizhub_erp` 安装并载入 fixtures。若安装器因预先登记的
同名模块报重复，在核对模块名及 App Name 后，仅在该隔离站用 `install-app bizhub_erp --force` 复用定义。

## 整库搬迁

一次性整库搬迁代码（原 `bizhub_erp/full_migration/`）已于 2026-12-05 随老库物理封存与对账收官清退，不再随仓库提供。
