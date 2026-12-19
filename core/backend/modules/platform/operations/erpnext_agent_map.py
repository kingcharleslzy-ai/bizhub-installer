"""公司数据地图：从这家企业自己的 ERPNext 元数据生成，写进 ERPNext 系统设置“给 AI 的说明”（Agent Instructions）。

ERPNext 自带的官方查账口（``/api/v2/mcp``）连上时把这段说明交给 AI（Frappe ``mcp/protocol.py``：默认说明后面接上
``System Settings.agent_instructions``）。总监、读单、值班台、开发会话都连这个口，所以所有查数的 AI 共用这一份；
换一家企业在它自己的站点上重新生成，不改代码。

说明里只有两行标记之间的“生成段”由这里重写；标记以外是人工维护的（企业专属口径、已知数据缺口），重新生成不动。
生成段里不放日期、件数以外会天天变的数（库存、金额），免得说明一天一变、AI 那边的提示词缓存失效。

用法（运维在后端所在主机上，用平台写账账号）：``await refresh_agent_instructions()`` 只比对、不写，回报现存说明是否过期；
``apply=True`` 才写，写后读回核对。写正式站前要所有者点头（常设设置）。
"""
from __future__ import annotations

import json
from collections import defaultdict
from typing import Any

from .erpnext_client import ErpClient, document_label

BEGIN_MARK = "<!-- 以下由 BizHub 按本站 ERPNext 自动生成，会整段覆盖；人工内容写在这段之外 -->"
END_MARK = "<!-- 自动生成段结束 -->"
MANUAL_BEGIN_MARK = "<!-- 以下由企业负责人经 BizHub 维护（自定义厂规）；系统自动刷新不会覆盖 -->"
MANUAL_END_MARK = "<!-- 企业自定义厂规结束 -->"
AGENT_MANUAL_DATASET_KEY = "enterprise.agent_manual"
_AGENT_MANUAL_BACKUP_NOTE = ("enterprise-agent-manual-backup:v1", "企业自定义厂规改前备份")
_AGENT_MANUAL_MAX_CHARS = 8000
_THRESHOLD_IMPACT_WINDOW_DAYS = 120
_THRESHOLD_IMPACT_SAMPLE_LIMIT = 5
_THRESHOLD_IMPACT_TIMEOUT_SECONDS = 8.0

# ERPNext 自带、各企业都常查的业务单据；扩展应用自己的业务单据另从站点读出来。
COMMON_DOCTYPES = (
    "Item", "Batch", "Bin", "Stock Entry", "Stock Reconciliation",
    "Sales Order", "Delivery Note", "Sales Invoice", "Customer",
    "Purchase Order", "Purchase Receipt", "Purchase Invoice", "Supplier",
    "Payment Entry", "Subcontracting Order", "Subcontracting Receipt", "ToDo",
)
# ERPNext 自带的常用报表（报表名，什么时候用）。
COMMON_REPORTS = (
    ("Stock Balance", "结存和进出，可按 item_group、warehouse 筛"),
    ("Stock Ledger", "库存流水，按 batch_no 或 item_code 看来龙去脉"),
    ("Accounts Receivable Summary", "客户欠款，以它为准"),
    ("Accounts Payable Summary", "欠供应商的，以它为准"),
    ("Sales Register", "销售单一张一行（客户、日期、金额）"),
    ("Item-wise Sales Register", "销售单明细，group_by 填 Invoice 按单分组带小计"),
    ("Sales Analytics", "按客户或货品分月汇总销售数量、金额（tree_type、doc_type、value_quantity、range）"),
)
# Frappe 官方的应用；其余已装应用算这家企业的扩展应用，它们的单据和报表要进地图。
_OFFICIAL_APPS = frozenset({"frappe", "erpnext", "hrms", "payments", "lending", "webshop", "crm", "helpdesk",
                            "insights", "wiki", "print_designer", "drive", "builder", "lms", "raven"})
# 我们自己扩展应用里 “BizHub ” 开头的是流程记录（读单批次、流程运行、词表等），不是业务单据，不进地图。
_INTERNAL_DOCTYPE_PREFIX = "BizHub "
_LAYOUT_TYPES = frozenset({"Section Break", "Column Break", "Tab Break", "HTML", "Button", "Fold", "Heading",
                           "Image", "Attach", "Attach Image", "Signature", "Text Editor", "HTML Editor",
                           "Markdown Editor", "Code", "JSON", "Password", "Geolocation"})
_MAX_SAMPLES = 2
_SAMPLE_GROUP_MAX = 40  # 货品太多的分组（如逐件编号的器具）不举例，举了也只是噪音
_MAX_UOMS = 3
# 有业务含义的值：日期、数量、金额、关联、可选项。文字栏、长文本、时间戳只在单据自己标为常用时才列。
_VALUE_TYPES = frozenset({"Date", "Float", "Int", "Currency", "Percent", "Link", "Dynamic Link", "Select"})
# 我们平台写进单据的来源键、来源明细等流程栏统一以此开头，不是业务栏。
_INTERNAL_FIELD_PREFIX = "bizhub_"

PRINCIPLES = """【做事原则】
问得清就直接答，续问沿用上文对象和口径；每个所问指标报数、单位、截至日。宽问按相关大类各报一数，再问想细看哪类。
按业务事件查原单，含期初导入的有效单。某月的订单按下单日，问何时应交才按交期。问未完、待交或待收订单还有多少，查明细，同时报单数和按单位汇总的未交或未收数量。本月至今从月初到业务日，首日也是完整区间。
先用名称、规格或别名认对象。目录核过仍不唯一或无匹配，给候选或指出缺项，只问一句；小歧义说明采用的口径。对象、期间、范围都核全，查无记录可报零。
用对应账表一次分组取数。证据够就答，同一口径不重复找表。报错核栏位，字段空就说明缺什么。答进度时逐项报出已查到的预计日期、确认计划和实际发生的事，同日也分别报，计划或批次为空就说尚未登记。"""

# 只放 ERPNext／Frappe 本身的用法，各企业通用；不放针对某次答错补的句子。
# 买卖额一句（#3767）：原来只写了销售，采购没写，模型照着“销售看发票”去汇总应付单，漏了已下单、已收货还没开应付单的采购。
# 12-07 又发现不挂订单直接收货、还没开应付单的（如直接收货尚未开票的委外或采购批次）也漏了。所有者原意“有采购就算，不管收货开票”，
# 协调员定：订单 + 没挂订单的收货/发货单 + 没挂前序单的直接发票，按明细上的链接去重；销售对称。
# 不挂批次的货追去向（#3767）：一批料拆成不挂批次的产出后，批次流水到拆分那张单就断了，后面的出库单上没有批次可筛。
# ERPNext 对这种货只记“货品＋仓库”的数量，所以只能沿货品和仓库往下看、拿当时的结存推断，并照实说是推断。
# 一单一行不靠这里的话（#4030 12-09 复盘）：#4032 曾在这里加“先一张单一行”“同来源消息合成一行”两句，说明送到了模型也照旧逐行列，
# 因为出表只能原样展示查账结果。现在出表处按单号把明细合成一行（director_dock._by_document），
# 搬迁时拆成多张的老单在 ERPNext 里合并成一张多行单（所有者 12-09“老单合并”），两句删掉。
RECIPES = """【查法】frappe.client.get_list 可用 {"SUM":"栏","as":"名"} 加 group_by；未取全用聚合或翻页。
货品编号 item_code 不是品名；按品名、规格先在 Item 查出 item_code 再筛。仓名、公司名照上面原样写。
明细表不单独查，跟着父单查：fields 写 "`tab明细表`.栏"，filters 写 ["明细表","栏","=",值]。
报表的 item_code、warehouse 等多选条件只收列表，如 "item_code":["货号"]；带公司的报表 company 必填。
问的事对得上业务页面已登记的取数来源（如销售流水、采购台账），优先照页面同一份来源取数；若页面无对应来源，或明确要看含未开单订单、收发货在内的全量成交（不管收没收货、开没开增值税发票、收没收付款），只算已提交（docstatus=1）的单，按每单最早一张汇总、沿明细链接去重：
采购＝Purchase Order（transaction_date）＋明细 purchase_order 为空的 Purchase Receipt（posting_date）＋明细 purchase_order、purchase_receipt 都为空的 Purchase Invoice（posting_date）；
销售＝Sales Order（transaction_date）＋明细 against_sales_order 为空的 Delivery Note＋明细 sales_order、delivery_note 都为空的 Sales Invoice（posting_date）。金额用 grand_total，退货单是负数，一并计入。
单张未收未付看 outstanding_amount；往来欠款以应收、应付汇总报表为准。
追一批料的去向：先用 Stock Ledger 按批次看到最后一张单；若产出的货不挂批次，接着按产出货品＋入库仓查之后从该仓出去的单（Stock Entry、Delivery Note 等，看 s_warehouse），再对照出库前后该仓这个货的结存（Stock Balance 或 Stock Ledger 按 item_code、warehouse）判断这批是否已随之出去。这是按数量推断，回答写明依据；该仓还有余量、分不清是哪批时照实说分不清。"""


CONFIG_LOOKUP = """【官方配置只读查证】
先按当前身份查官方配置和 /desk 原生工具（自定义栏位、打印格式、批量核销等）。分开报告字段定义、本站现值、修改授权。无读权写“未查现值”，不提权，不拿默认值当现值。确实不能满足时附官方出处和缺口再转开发。
账号、角色、权限、自定义栏位、系统设置、批量导入历史数据及以下配置，值班台、总管和普通确认卡都不得自行修改。须老板在运维会话明确授权后，由管理员在 /desk 或固定运维入口办理。
企业厂规的人工段仍由总管按原权限通过 enterprise.agent_manual 专用确认卡办理，不得改自动生成段或设置字段。
以下为 v16.61.0 字段类型与源码默认值，空表示未设，前五组是单例，Company 按具体公司名查。

Selling Settings
1. selling_price_list（Link 空）默认销售价目表，核实在用名称。
2. fallback_to_default_price_list（Check 0）客户专价缺价时回退默认价，须财务核准。
3. allow_multiple_items（Check 0）同品多行，核对多批次和赠品。
4. editable_price_list_rate（Check 0）手改基准价，日常议价另看成交价 rate。
5. so_required（Select 空按 No）强制销售订单会拦散客和样品，核对客户例外和 POS。
6. dn_required（Select 空按 No）不扣库销售单须先发货时会拦服务费。退货、客户例外、update_stock=1 合一单跳过。
7. maintain_same_sales_rate（Check 0）跨单同价，maintain_same_rate_action 的 Stop 拦调价，Warn 仅提示。
8. validate_selling_price（Check 0）校验进价或估值底价，跳过 is_free_item，普通低价或零价报错可能暴露成本。

Buying Settings
9. buying_price_list（Link 空）默认采购价目表，核对下单、收货和应付参考价。
10. allow_multiple_items（Check 0）采购同品多行，适用分批、分交期和赠品。
11. bill_for_rejected_quantity_in_purchase_invoice（Check 1）拒收量默认计费，须财务核结算口径。
12. po_required / pr_required（Select 空按 No）强制采购订单或收货单会拦零采和直补，核对供应商例外。

Stock Settings
13. valuation_method（Select 空）FIFO、Moving Average、LIFO。已有非零估值库存流水时拒绝切换。
14. over_delivery_receipt_allowance（Float 空）超收发百分比，履约入口仍严核余量。
15. stock_frozen_upto（Date 空）截至当日禁补录或作废，另核 stock_frozen_upto_days 和 role_allowed_to_create_edit_back_dated_transactions。
16. use_serial_batch_fields（Check 1）明细直填序列号或批号，兼容批次包。
17. allow_negative_stock / allow_negative_stock_for_batch（Check 0）全局负库存及倒签批次例外，另核 Item.allow_negative_stock。全局放开会使缺货等待入库重试失效。

Accounts Settings
18. unlink_payment_on_cancellation_of_invoice（Check 1）作废时解绑保留收付款，新修订单仍需原负责方同事务重挂。
19. automatically_fetch_payment_terms（Check 0）从前置单带出付款条件，直开单不会因此套公司账期。
20. check_supplier_invoice_uniqueness（Check 0）同供应商同财年核发票号 bill_no 重复。
21. over_billing_allowance（Currency 空）超额开票容差按百分比算，核对尾差。
22. auto_reconcile_payments（Check 0）自动核销另查 Process Payment Reconciliation 计划与主体队列。逐笔指定时保持关闭。

System Settings
23. session_expiry（Data 170:00）连续空闲超时，按小时和分钟计，登出或清除登录凭证可提前失效。
24. logout_on_password_reset（Check 1）改密注销其他设备旧会话，建议保持。
25. allow_login_using_user_name（Check 0，安装器设 1）邮箱仍可登录，依赖纯用户名的员工需保持 1。

Company
26. default_warehouse_for_sales_return / accounts_frozen_till_date（Link / Date 空）逐公司查销售退货默认仓与会计冻结截止日，核对财务授权。"""


def _label(meta: dict[str, Any]) -> str:
    name = str(meta.get("name") or "")
    chinese = document_label(name)
    return f"{chinese}（{name}）" if chinese != name else name


def _marked(meta: dict[str, Any], field: dict[str, Any]) -> bool:
    """单据自己标为常用的栏：列表显示、标准筛选、加粗、必填（打印不显示的必填是记账参数，不算）、标题或搜索栏。"""

    fieldname = str(field.get("fieldname") or "")
    search = {name.strip() for name in str(meta.get("search_fields") or "").split(",")}
    return bool(field.get("in_list_view") or field.get("in_standard_filter") or field.get("bold")
                or (field.get("reqd") and not field.get("print_hide"))
                or fieldname in search or fieldname == meta.get("title_field"))


def _fields(meta: dict[str, Any], *, extension: bool) -> list[str]:
    """按元数据挑业务栏。ERPNext 自带单据一张上百栏、大半是记账参数，只取它自己标为常用的；
    企业扩展单据栏少、都是业务值，日期、数量、金额、关联、可选项全列，文字栏取标为常用的。中文名只给非英文标签。"""

    picked: list[str] = []
    for field in meta.get("fields") or []:
        if not isinstance(field, dict) or field.get("fieldtype") in _LAYOUT_TYPES or field.get("fieldtype") == "Table":
            continue
        fieldname, label = str(field.get("fieldname") or ""), str(field.get("label") or "")
        if not fieldname or field.get("hidden") or fieldname.startswith(_INTERNAL_FIELD_PREFIX) or "停用" in label:
            continue
        if _marked(meta, field) or (extension and field.get("fieldtype") in _VALUE_TYPES):
            picked.append(f"{fieldname}（{label}）" if label and not label.isascii() else fieldname)
    return picked


def _child_tables(meta: dict[str, Any], *, extension: bool) -> list[dict[str, Any]]:
    """要列出的明细表：自带单据取必填的明细（如订单行），扩展单据全取；平台流程明细不列。"""

    return [field for field in meta.get("fields") or []
            if isinstance(field, dict) and field.get("fieldtype") == "Table" and field.get("options")
            and not field.get("hidden") and not str(field.get("fieldname") or "").startswith(_INTERNAL_FIELD_PREFIX)
            and (extension or field.get("reqd"))]


def _doctype_line(meta: dict[str, Any], metas: dict[str, dict[str, Any]], ext_doctypes: set[str]) -> str:
    extension = meta["name"] in ext_doctypes
    lifecycle = "提交制" if meta.get("is_submittable") else "非提交制"
    line = f"- {_label(meta)}〔{lifecycle}〕"
    fields = {f["fieldname"]: f for f in meta["fields"] if f.get("fieldname")}
    picked = _fields(meta, extension=extension)
    if picked:
        line += "：" + "、".join(picked)
    status = fields.get("status", {})
    if extension and status.get("fieldtype") == "Select" and not status.get("hidden"):
        options = (status.get("options") or "").splitlines()
        if options:
            line += "；status 可选 " + "／".join(filter(None, options))
    for table in _child_tables(meta, extension=extension):
        child = metas.get(str(table["options"]))
        if not child:
            continue
        child_fields = {f.get("fieldname"): f for f in child.get("fields") or [] if f.get("fieldname")}
        child_picked = _fields(child, extension=extension)
        if child_picked:
            line += f"；明细 {child['name']}：" + "、".join(child_picked)
        # 父单和明细都有的日期（如交期）：父单只有一个值，逐行各不相同，按行查。
        shared = [name for name, field in fields.items() if field.get("fieldtype") == "Date"
                  and child_fields.get(name, {}).get("fieldtype") == "Date" and not child_fields[name].get("hidden")]
        if shared:
            line += "；" + "、".join(shared) + " 明细行各有一个，按行查"
        for progress, done, label in (("per_delivered", "delivered_qty", "未交"), ("per_received", "received_qty", "未收")):
            # 只有订单（带下单日）才有“未交、未收”；发票上的同名百分比不是这个意思。
            if progress in fields and "transaction_date" in fields and {"qty", "uom", done} <= set(child_fields):
                line += f"；{progress} 是整单百分比，{label}量逐行取 qty - {done} 的正数，按 uom 汇总"
                # ERPNext 自带“不用发货”标记的订单（如期初已交未开票）整单只待开票、明细已交量留 0，不算未交（#3739）。
                if progress == "per_delivered" and "skip_delivery_note" in fields:
                    line += "，skip_delivery_note=1 的订单不用发货、不算未交"
    return line


async def _extension_doctypes(erp: ErpClient) -> tuple[list[str], list[str]]:
    """这家企业扩展应用里的业务单据和报表（只看站点，不手写名单）。"""

    modules = await erp.read_method("frappe.client.get_list", doctype="Module Def",
                                    fields=["name", "app_name"], limit_page_length=0) or []
    ext_modules = sorted(row["name"] for row in modules if row.get("app_name") not in _OFFICIAL_APPS)
    if not ext_modules:
        return [], []
    doctypes: list[str] = []
    for module in ext_modules:
        found = await erp.read_method_get("frappe.desk.search.search_link", doctype="DocType", txt="",
                                          page_length=500, filters=json.dumps({"module": module})) or []
        doctypes += [row["value"] for row in found if not str(row.get("value", "")).startswith(_INTERNAL_DOCTYPE_PREFIX)]
    reports = await erp.read_method("frappe.client.get_list", doctype="Report",
                                    fields=["name", "ref_doctype"], filters=[["module", "in", ext_modules],
                                                                             ["disabled", "=", 0]],
                                    limit_page_length=0) or []
    return sorted(set(doctypes)), sorted(str(row["name"]) for row in reports)


def _tree(rows: list[dict[str, Any]], counts: dict[str, int], samples: dict[str, list[str]], uoms: dict[str, set[str]]):
    children: dict[str, list[str]] = defaultdict(list)
    for row in rows:
        children[str(row.get("parent_item_group") or "")].append(str(row["name"]))

    def total(name: str) -> int:
        return counts.get(name, 0) + sum(total(child) for child in children.get(name, []))

    lines: list[str] = []

    def walk(name: str, depth: int) -> None:
        for child in sorted(children.get(name, []), key=lambda item: -total(item)):
            n = total(child)
            if n == 0:
                continue
            text = f"- {child}：{n} 种"
            subgroups = [(sub, total(sub)) for sub in sorted(children.get(child, []), key=lambda item: -total(item))]
            if subgroups:  # 下级分组压成一行，细项按需查
                text += "，下分 " + "、".join(f"{sub} {count}" for sub, count in subgroups if count)
            else:
                if uoms.get(child):
                    units = sorted(uoms[child])
                    text += "，单位 " + "、".join(units[:_MAX_UOMS]) + ("等" if len(units) > _MAX_UOMS else "")
                if samples.get(child) and n <= _SAMPLE_GROUP_MAX:
                    text += "，如 " + "、".join(samples[child])
            lines.append(text)

    roots = [str(row["name"]) for row in rows if not row.get("parent_item_group")]
    for root in roots:
        walk(root, 0)
    return lines


def _common_suffix(names: list[str]) -> str:
    """仓库名共同的公司缩写后缀（ERPNext 惯例“ - 缩写”）；没有就是空串。"""

    tails = {name.rsplit(" - ", 1)[1] for name in names if " - " in name}
    if len(names) > 1 and len(tails) == 1 and all(" - " in name for name in names):
        return " - " + tails.pop()
    return ""


# 货怎么流转（#3767）：所有者要总监懂“一件货从哪来、经过哪些单、到哪去”。为什么不写成固定长文：
# 流转各家不同、也会变，按这家站点近期真实提交的库存单据归纳出来，换企业重新生成即可，不手写链名、不写关键词。
# 只写走法（仓到仓、哪种单、哪类货变哪类货），不写件数、金额，免得说明随数量天天变、提示词缓存失效。
_FLOW_WINDOW_DAYS = 365
_FLOW_MIN_VOUCHERS = 2       # 一年里只出现过一次的走法多是更正或一次性，不进地图
_FLOW_MAX_LINES = 40
_FLOW_PAGE = 1000
_FLOW_MAX_PAGES = 40
_OUTSIDE_IN = "外部"
_OUTSIDE_OUT = "外部"


async def _paged_rows(erp: ErpClient, doctype: str, fields: list[str], filters: list[list[Any]]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(_FLOW_MAX_PAGES):
        batch = await erp.read_method("frappe.client.get_list", doctype=doctype, fields=fields, filters=filters,
                                      order_by=f"`tab{doctype}`.name asc", limit_start=page * _FLOW_PAGE,
                                      limit_page_length=_FLOW_PAGE) or []
        rows += batch
        if len(batch) < _FLOW_PAGE:
            break
    return rows


def _flow_edges(stock_rows: list[dict[str, Any]], party_rows: list[tuple[str, str, list[dict[str, Any]]]],
                group_of: dict[str, str]) -> dict[tuple[str, str, str, str, str], set[str]]:
    """走法 → 出现过的单号。走法＝（来源仓, 单据/类型, 去向仓, 来源货类, 去向货类）。

    库存单（Stock Entry）按单归纳：同一行有出有进是调拨（货类不变）；一张单里只出的行和只进的行同时存在，
    是“消耗这些、产出那些”（如切片、重新打包），两两配成一条；只有进或只有出就是从外部来、到外部去。
    收货、发货、委外收回按明细行的仓和货类。"""

    edges: dict[tuple[str, str, str, str, str], set[str]] = defaultdict(set)
    vouchers: dict[str, dict[str, Any]] = {}
    for row in stock_rows:
        name = str(row.get("name") or "")
        group = str(row.get("item_group") or group_of.get(str(row.get("item_code") or ""), "") or "")
        source, target = str(row.get("s_warehouse") or ""), str(row.get("t_warehouse") or "")
        entry = vouchers.setdefault(name, {"via": str(row.get("stock_entry_type") or row.get("purpose") or "Stock Entry"),
                                           "out": set(), "in": set()})
        if source and target:
            edges[(source, entry["via"], target, group, group)].add(name)
        elif source:
            entry["out"].add((source, group))
        elif target:
            entry["in"].add((target, group))
    for name, entry in vouchers.items():
        if entry["out"] and entry["in"]:
            for source, from_group in entry["out"]:
                for target, to_group in entry["in"]:
                    edges[(source, entry["via"], target, from_group, to_group)].add(name)
        for source, group in entry["out"] if not entry["in"] else ():
            edges[(source, entry["via"], _OUTSIDE_OUT, group, group)].add(name)
        for target, group in entry["in"] if not entry["out"] else ():
            edges[(_OUTSIDE_IN, entry["via"], target, group, group)].add(name)
    for via, direction, rows in party_rows:
        for row in rows:
            group = str(row.get("item_group") or group_of.get(str(row.get("item_code") or ""), "") or "")
            warehouse = str(row.get("warehouse") or "")
            if not warehouse:
                continue
            # 委外收回的料原先发在外协仓（单头 supplier_warehouse），从那里接上，链才连得起来。
            origin = str(row.get("supplier_warehouse") or "") or _OUTSIDE_IN
            key = ((origin, via, warehouse, group, group) if direction == "in"
                   else (warehouse, via, _OUTSIDE_OUT, group, group))
            edges[key].add(str(row.get("name") or ""))
    return edges


def _flow_lines(edges: dict[tuple[str, str, str, str, str], set[str]], suffix: str) -> list[str]:
    """按货从外部进来的先后排（离入口近的仓先写），同一走法的几类货并成一行。"""

    kept = {key: len(names) for key, names in edges.items() if len(names) >= _FLOW_MIN_VOUCHERS}
    depth: dict[str, int] = {_OUTSIDE_IN: 0}
    frontier = [_OUTSIDE_IN]
    while frontier:
        nxt = []
        for node in frontier:
            for source, _via, target, _g1, _g2 in kept:
                if source == node and target not in depth:
                    depth[target] = depth[node] + 1
                    nxt.append(target)
        frontier = nxt
    merged: dict[tuple[str, str, str], dict[str, int]] = defaultdict(dict)
    for (source, via, target, from_group, to_group), count in kept.items():
        goods = from_group if from_group == to_group else f"{from_group}→{to_group}"
        merged[(source, via, target)][goods or "未分组"] = count

    def short(warehouse: str) -> str:
        return warehouse[: len(warehouse) - len(suffix)] if suffix and warehouse.endswith(suffix) else warehouse

    ordered = sorted(merged.items(), key=lambda item: (depth.get(item[0][0], len(depth) + 1),
                                                         -sum(item[1].values()), item[0]))
    lines = []
    for (source, via, target), goods in ordered[:_FLOW_MAX_LINES]:
        names = "、".join(sorted(goods, key=lambda name: -goods[name]))
        lines.append(f"- {short(source)} →〔{via}〕→ {short(target)}：{names}")
    return lines


async def _flow_section(erp: ErpClient, group_of: dict[str, str], suffix: str) -> list[str]:
    from datetime import date, timedelta

    since = (date.today() - timedelta(days=_FLOW_WINDOW_DAYS)).isoformat()
    submitted = [["docstatus", "=", 1], ["posting_date", ">=", since]]
    stock_rows = await _paged_rows(erp, "Stock Entry", [
        "name", "stock_entry_type", "purpose", "`tabStock Entry Detail`.s_warehouse",
        "`tabStock Entry Detail`.t_warehouse", "`tabStock Entry Detail`.item_group",
        "`tabStock Entry Detail`.item_code"], submitted)
    party_rows: list[tuple[str, str, list[dict[str, Any]]]] = []
    # 委外收货明细没有货品分组栏，按货号对回分组。
    for doctype, child, direction, has_group in (
            ("Purchase Receipt", "Purchase Receipt Item", "in", True),
            ("Subcontracting Receipt", "Subcontracting Receipt Item", "in", False),
            ("Delivery Note", "Delivery Note Item", "out", True)):
        fields = ["name", f"`tab{child}`.warehouse", f"`tab{child}`.item_code"]
        if has_group:
            fields.append(f"`tab{child}`.item_group")
        else:
            fields.append("supplier_warehouse")
        try:
            rows = await _paged_rows(erp, doctype, fields, submitted + [["is_return", "=", 0]])
        except Exception:  # 这家企业没装或没权限读的单据就不列
            continue
        party_rows.append((_label({"name": doctype}), direction, rows))
    lines = _flow_lines(_flow_edges(stock_rows, party_rows, group_of), suffix)
    if not lines:
        return []
    return ["货怎么流转（按本站近一年已提交的库存单据归纳：来源仓 →〔单据或库存单类型〕→ 去向仓：货品分组，"
            "“甲→乙”是消耗甲产出乙；“外部”指采购、客户、外协或盘点进出；一件货的来龙去脉沿这些走法查对应单据）："] + lines


def _hook_line(metas: dict[str, dict[str, Any]], ext_doctypes: list[str]) -> str:
    """扩展单据（生产、加工等记录）挂到哪张库存单或哪批货上：从字段的关联类型读出，接上上面的流转。"""

    stock_links = {"Batch", "Item", "Stock Entry", "Warehouse", "Delivery Note", "Purchase Receipt",
                   "Subcontracting Order", "Subcontracting Receipt", "Sales Order", "Purchase Order"}
    parts = []
    for doctype in ext_doctypes:
        meta = metas.get(doctype) or {}
        if not meta or meta.get("istable"):
            continue
        links = [f"{field['fieldname']}→{field['options']}" for field in meta.get("fields") or []
                 if isinstance(field, dict) and field.get("fieldtype") == "Link" and field.get("options") in stock_links
                 and not field.get("hidden") and not str(field.get("fieldname") or "").startswith(_INTERNAL_FIELD_PREFIX)]
        if links:
            parts.append(f"{_label(meta)} " + "、".join(links))
    return ("生产、加工等记录挂到货上的栏（顺着它接上面的流转）：" + "；".join(parts)) if parts else ""


async def render_generated_section(erp: ErpClient) -> str:
    """生成段正文（含首尾两行标记）。只读。"""

    groups = await erp.list("Item Group", fields=["name", "parent_item_group"], live=True)
    items = await erp.list("Item", fields=["name", "item_name", "item_group", "stock_uom"],
                           filters=[["disabled", "=", 0]], live=True)
    counts: dict[str, int] = defaultdict(int)
    samples: dict[str, list[str]] = defaultdict(list)
    uoms: dict[str, set[str]] = defaultdict(set)
    for item in items:
        group = str(item.get("item_group") or "")
        counts[group] += 1
        if item.get("stock_uom"):
            uoms[group].add(str(item["stock_uom"]))
        if len(samples[group]) < _MAX_SAMPLES and item.get("item_name"):
            samples[group].append(str(item["item_name"]))

    warehouses = await erp.list("Warehouse", fields=["name", "warehouse_type", "is_group", "disabled"], live=True)
    by_type: dict[str, list[str]] = defaultdict(list)
    for row in warehouses:
        if not row.get("is_group") and not row.get("disabled"):
            by_type[str(row.get("warehouse_type") or "未设类型")].append(str(row["name"]))

    ext_doctypes, ext_reports = await _extension_doctypes(erp)
    metas: dict[str, dict[str, Any]] = {}

    async def meta_of(doctype: str) -> dict[str, Any] | None:
        if doctype not in metas:
            try:
                metas[doctype] = await erp.doctype_meta(doctype)
            except Exception:  # 这家企业没装或没权限读的单据类型就不列
                metas[doctype] = {}
        return metas[doctype] or None

    doctype_lines: list[str] = []
    for doctype in (*COMMON_DOCTYPES, *ext_doctypes):
        meta = await meta_of(doctype)
        if not meta or meta.get("istable") or meta.get("issingle"):
            continue
        for table in _child_tables(meta, extension=doctype in ext_doctypes):
            await meta_of(str(table["options"]))
        doctype_lines.append(_doctype_line(meta, {key: value for key, value in metas.items() if value},
                                           set(ext_doctypes)))

    companies = await erp.list("Company", fields=["name", "abbr"], live=True)
    parts = [BEGIN_MARK, PRINCIPLES, "", "【公司数据地图】"]
    if companies:
        parts.append("公司（报表和单据的 company 照此原样写）：" + "、".join(
            f"{row['name']}（缩写 {row['abbr']}）" if row.get("abbr") else str(row["name"]) for row in companies))
    parts.append("货品分组（在用种数、单位、品名举例）：")
    parts += _tree(groups, counts, samples, uoms)
    names = [name for names_ in by_type.values() for name in names_]
    suffix = _common_suffix(names)
    parts.append("仓库类型及仓名（warehouse_type"
                 + (f"；筛仓名须加后缀“{suffix}”" if suffix else "") + "）：")
    for wtype in sorted(by_type, key=lambda key: (key == "未设类型", key)):
        parts.append(f"- {wtype}：" + "、".join(sorted(name[: len(name) - len(suffix)] if suffix else name
                                                      for name in by_type[wtype])))
    parts += await _flow_section(erp, {str(item.get("name") or ""): str(item.get("item_group") or "") for item in items},
                                 suffix)
    hook = _hook_line(metas, ext_doctypes)
    if hook:
        parts.append(hook)
    parts.append("单据按本站 is_submittable 标记。提交制：已提交生效单据查 docstatus=1，0 草稿，2 作废。"
                 "非提交制：正常保存即 docstatus=0。查持续登记的在制进度，按业务 status 筛未作废记录（docstatus<2），"
                 "包括仍在更新的草稿。数不同对象用 group_by 按对象标识分组，取全后数组数。")
    parts += doctype_lines
    parts.append("报表（frappe.desk.query_report.run；预生成加 ignore_prepared_report:true）：")
    parts += [f"- {name}：{use}" for name, use in COMMON_REPORTS]
    if ext_reports:
        parts.append("- 本企业扩展报表：" + "、".join(ext_reports))
    parts += ["", RECIPES, "", CONFIG_LOOKUP, END_MARK]
    return "\n".join(parts)


def merge_instructions(current: str, generated: str) -> str:
    """把生成段放进现存说明：有标记就整段替换，没有就放最前面；标记外的人工内容原样保留。"""

    current = current or ""
    start, end = current.find(BEGIN_MARK), current.find(END_MARK)
    if start != -1 and end != -1 and end > start:
        return current[:start] + generated + current[end + len(END_MARK):]
    manual = current.strip()
    return generated + ("\n\n" + manual if manual else "")


def _strip_generated_block(full_text: str) -> str:
    text = str(full_text or "")
    start, end = text.find(BEGIN_MARK), text.find(END_MARK)
    if start != -1 and end != -1 and end > start:
        return (text[:start] + text[end + len(END_MARK):]).strip()
    return text.strip()


def extract_manual_instructions(full_text: str) -> str:
    """读取 System Settings.agent_instructions 自动生成段以外的企业自定义厂规人工段。"""

    outside = _strip_generated_block(full_text)
    if not outside:
        return ""
    m_start, m_end = outside.find(MANUAL_BEGIN_MARK), outside.find(MANUAL_END_MARK)
    if m_start != -1 and m_end != -1 and m_end > m_start:
        return outside[m_start + len(MANUAL_BEGIN_MARK):m_end].strip()
    return outside


def merge_manual_instructions(current: str, manual_text: str) -> str:
    """仅替换 System Settings.agent_instructions 的企业自定义人工段，自动生成段逐字节保留不破坏。"""

    text = str(current or "")
    cleaned = str(manual_text or "").strip()
    block = f"{MANUAL_BEGIN_MARK}\n{cleaned}\n{MANUAL_END_MARK}" if cleaned else ""

    m_start, m_end = text.find(MANUAL_BEGIN_MARK), text.find(MANUAL_END_MARK)
    if m_start != -1 and m_end != -1 and m_end > m_start:
        prefix = text[:m_start].rstrip()
        suffix = text[m_end + len(MANUAL_END_MARK):].lstrip()
        parts = [p for p in (prefix, block, suffix) if p]
        return "\n\n".join(parts)

    g_start, g_end = text.find(BEGIN_MARK), text.find(END_MARK)
    if g_start != -1 and g_end != -1 and g_end > g_start:
        gen_part = text[g_start:g_end + len(END_MARK)]
        parts = [p for p in (gen_part, block) if p]
        return "\n\n".join(parts)

    return block


def _manual_digest(text: str) -> str:
    import hashlib
    return hashlib.sha256(text.encode()).hexdigest()


class _AgentManualRows:
    table = AGENT_MANUAL_DATASET_KEY
    header_model = "EnterpriseAgentManual"
    external_ledger = True

    async def __call__(self, db: Any, row_id: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        _ = (db, fresh)
        if str(row_id or "").strip() not in {"default", f"{AGENT_MANUAL_DATASET_KEY}:default", "agent_manual:default"}:
            return None
        erp = ErpClient.from_settings()
        try:
            full_text = await _current_instructions(erp)
        finally:
            await erp.close()
        return {
            "id": "default",
            "manual_rules": extract_manual_instructions(full_text),
            "content_digest": _manual_digest(full_text),
        }


async def _edit_agent_manual(db: Any, row_id: Any, patch: dict[str, Any], *, reason: str, actor: str, expected_digest: str = "") -> None:
    """将企业自定义厂规安全写入 ERPNext System Settings.agent_instructions 人工段，并在写前备份原文到账本私有便笺。"""
    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.evidence.public import BusinessEditError
    from backend.timeutils import utc_now

    _ = db
    if str(row_id or "").strip() not in {"default", f"{AGENT_MANUAL_DATASET_KEY}:default", "agent_manual:default"}:
        raise BusinessEditError("企业厂规行号固定为 default", code="row_missing")
    if set(patch) != {"manual_rules"}:
        raise BusinessEditError("企业厂规只允许修改 manual_rules 栏位", code="field_not_allowed")
    new_manual = str(patch.get("manual_rules") or "").strip()
    if len(new_manual) > _AGENT_MANUAL_MAX_CHARS:
        raise BusinessEditError(f"企业厂规长度不能超过 {_AGENT_MANUAL_MAX_CHARS} 字", code="invalid_value")
    if (any(ord(c) < 32 and c not in "\n\r\t" for c in new_manual)
            or any(c in new_manual for c in ("<", ">", "\x60\x60\x60", "{{", "}}", "\u202e"))):
        raise BusinessEditError("厂规只接受纯文本", code="invalid_value")
    for forbidden in (BEGIN_MARK, END_MARK, MANUAL_BEGIN_MARK, MANUAL_END_MARK):
        if forbidden in new_manual:
            raise BusinessEditError("企业厂规内容不能包含系统保留标记", code="invalid_value")

    erp = ErpClient.from_settings()
    try:
        doc = await erp.get("System Settings", "System Settings", live=True)
        current = str(doc.get("agent_instructions") or "")
        if not is_preview_only() and (not doc.get("modified") or expected_digest != _manual_digest(current)):
            raise BusinessEditError("厂规已变化，请重新预览", code="stale_config")
        before_manual = extract_manual_instructions(current)
        desired = merge_manual_instructions(current, new_manual)
        if is_preview_only():
            return
        if desired == current:
            return
        # 写前将改前原文备份进 ERPNext 私有便笺（随每晚账本自动备份，最多留最近 10 版，绝不写代码发布目录）。
        def _record_backup(state: dict[str, Any]) -> None:
            history = list(state.get("history") or [])
            history.append({
                "at": utc_now().isoformat(),
                "actor": str(actor or "owner"),
                "reason": str(reason or ""),
                "before": before_manual,
                "after": new_manual,
            })
            state["history"] = history[-10:]
            state["latest_before"] = before_manual
            state["latest_after"] = new_manual

        await erp.private_note_state(*_AGENT_MANUAL_BACKUP_NOTE, _record_backup)
        await erp.save({**doc, "agent_instructions": desired})
        readback = await _current_instructions(erp)
        if extract_manual_instructions(readback) != new_manual:
            raise BusinessEditError("写后回读企业厂规与预期不一致，请核对账本系统设置", code="readback_mismatch")
    finally:
        await erp.close()

    try:
        from backend.modules.platform.agent_runtime.public import clear_erpnext_site_instructions_cache

        clear_erpnext_site_instructions_cache()
    except Exception:
        pass


def enterprise_agent_manual_dataset() -> Any:
    """统一更正入口里的「企业自定义厂规」数据集（读写 ERPNext System Settings.agent_instructions 人工段）。"""
    from backend.modules.platform.evidence.public import DatasetSpec

    return DatasetSpec(
        key=AGENT_MANUAL_DATASET_KEY,
        rows=_AgentManualRows(),
        ref_rows=True,
        row_prefix="agent_manual",
        allowed_fields=frozenset({"manual_rules"}),
        field_kinds={"manual_rules": "text"},
        label_zh="企业自定义厂规（账本人工段）",
        field_labels_zh={"manual_rules": "自定义厂规正文"},
        owner_edit=_edit_agent_manual,
        requires_content_digest=True,
        write_permissions=("operations.write",),
        risk_label=(
            "写入 ERPNext 系统设置（System Settings）的人工说明段：总管、值班台与读单助手会同源读取生效；"
            "自动生成的数据地图段逐字节保留不覆盖，写入前自动备份改前原文到账本私有便笺，随时可一键恢复。"
        ),
        agent_hint=(
            "企业自定义厂规固定行号 default，仅改 manual_rules（纯中文条款文本）。"
            "先读现有人工作业段再把新增或修改后的完整人工段文本放入 patch.manual_rules，严禁修改自动生成段。"
        ),
    )


async def preview_threshold_impact(
    threshold_key: str,
    new_value: Any,
    *,
    module_id: str = "",
    erp_read_fn: Any = None,
    today: Any = None,
) -> dict[str, Any]:
    """调整业务阈值前的 8 秒有界历史影响预演（限近 120 天、最多 5 条真单样例、严禁全表扫）。

    由各业务模块经只读能力 ``THRESHOLD_IMPACT_PREVIEWERS`` 提供与正式巡检 100% 同源的筛选口径，
    平台层不再另写一套粗筛查询（#4190）。
    """
    from decimal import Decimal, InvalidOperation

    from backend.config import settings
    from backend.modules.platform.agent_runtime.public import (
        list_owner_threshold_defaults,
        owner_threshold,
        resolve_owner_threshold_previewer,
    )

    raw_key = str(threshold_key or "").strip()
    mod = str(module_id or "").strip()
    if "/" in raw_key and not mod:
        mod, _, raw_key = raw_key.partition("/")
        mod, raw_key = mod.strip(), raw_key.strip()
    if not raw_key:
        return {"status": "rejected", "reason": "invalid_argument", "hint": "需要提供要预演的阈值名（如 bank_payment_proof_attention_days）"}

    try:
        parsed_new = Decimal(str(new_value))
        if not parsed_new.is_finite():
            raise ValueError("not finite")
    except (InvalidOperation, ValueError, TypeError):
        return {"status": "rejected", "reason": "invalid_value", "hint": f"新阈值「{new_value}」不是合法数字"}

    # 在已注册阈值模块中定位目标阈值及其当前值、单位和说明。
    matched_mod = ""
    matched_spec: dict[str, Any] | None = None
    candidates: list[str] = []
    try:
        all_defaults = list_owner_threshold_defaults()
    except Exception:
        all_defaults = {}
    target_modules = [mod] if mod else list(all_defaults)
    for cand_mod in target_modules:
        defs = all_defaults.get(cand_mod) or {}
        for k, sp in defs.items():
            candidates.append(f"{cand_mod}/{k}")
            if k == raw_key:
                matched_mod = cand_mod
                matched_spec = dict(sp)
                break
        if matched_spec is not None:
            break

    if matched_spec is None:
        # 兜底支持冷启动或未启用 finance_evidence 模块时的基础阈值元数据解析
        if raw_key == "bank_payment_proof_attention_days":
            matched_mod = mod or "finance_evidence"
            matched_spec = {
                "value": int(settings.bank_payment_proof_attention_days or 90),
                "unit": "days",
                "note": "银行转账收付款满期未补回单转关注的宽限天数",
            }
        else:
            return {
                "status": "rejected",
                "reason": "threshold_not_found",
                "hint": f"未找到已登记的阈值「{threshold_key}」",
                "registered_keys": candidates[:20],
            }

    try:
        current_val = owner_threshold(matched_mod, raw_key)
    except Exception:
        current_val = matched_spec.get("value")
    current_dec = Decimal(str(current_val))
    row_key = f"{matched_mod}/{raw_key}"
    unit = str(matched_spec.get("unit") or "")
    note = str(matched_spec.get("note") or "")
    base_result: dict[str, Any] = {
        "status": "ok",
        "degraded": False,
        "dataset_key": "owner_thresholds",
        "row_key": row_key,
        "module_id": matched_mod,
        "threshold_key": raw_key,
        "unit": unit,
        "note": note,
        "current_value": int(current_dec) if current_dec == current_dec.to_integral_value() else float(current_dec),
        "new_value": int(parsed_new) if parsed_new == parsed_new.to_integral_value() else float(parsed_new),
        "window_days": _THRESHOLD_IMPACT_WINDOW_DAYS,
        "sample_limit": _THRESHOLD_IMPACT_SAMPLE_LIMIT,
        "timeout_seconds": _THRESHOLD_IMPACT_TIMEOUT_SECONDS,
        "timed_out": False,
    }

    if parsed_new == current_dec:
        return {
            **base_result,
            "delta_direction": "unchanged",
            "affected_count": 0,
            "samples": [],
            "impact_summary": f"新值与当前值均为 {base_result['current_value']} {unit}，无变化。",
        }

    previewer = resolve_owner_threshold_previewer(matched_mod, raw_key)
    if previewer is None:
        direction = "tighter" if parsed_new < current_dec else "looser"
        return {
            **base_result,
            "delta_direction": direction,
            "affected_count": None,
            "samples": [],
            "impact_summary": (
                f"该阈值将从 {base_result['current_value']} {unit} 调整为 {base_result['new_value']} {unit}（{note}）；"
                "此项不对应单表固定时间窗，确认后按新值对后续核对生效。"
            ),
        }

    read_fn = erp_read_fn
    if read_fn is None:
        from backend.modules.platform.agent_runtime.public import run_erp_read

        read_fn = run_erp_read

    return await previewer(
        current_value=current_dec,
        new_value=parsed_new,
        base_result=base_result,
        read_fn=read_fn,
        today=today,
        window_days=_THRESHOLD_IMPACT_WINDOW_DAYS,
        sample_limit=_THRESHOLD_IMPACT_SAMPLE_LIMIT,
        timeout_seconds=_THRESHOLD_IMPACT_TIMEOUT_SECONDS,
    )


async def _current_instructions(erp: ErpClient) -> str:
    value = await erp.read_method("frappe.client.get_single_value", doctype="System Settings",
                                  field="agent_instructions")
    return str(value or "")


async def refresh_agent_instructions(*, apply: bool = False, erp: ErpClient | None = None) -> dict[str, Any]:
    """比对（默认）或写入本站“给 AI 的说明”的生成段；写入后读回核对。"""

    erp = erp or ErpClient.from_settings()
    current = await _current_instructions(erp)
    generated = await render_generated_section(erp)
    desired = merge_instructions(current, generated)
    result: dict[str, Any] = {"current_chars": len(current), "desired_chars": len(desired),
                              "generated_chars": len(generated), "up_to_date": current == desired, "applied": False}
    if apply and current != desired:
        doc = await erp.get("System Settings", "System Settings", live=True)
        if str(doc.get("agent_instructions") or "") != current:
            raise ValueError("厂规已变化，请重新生成")
        await erp.save({**doc, "agent_instructions": desired})
        result["applied"] = True
        result["readback_matches"] = await _current_instructions(erp) == desired
    result["text"] = desired
    return result


async def _cli(apply: bool) -> dict[str, Any]:
    erp = ErpClient.from_settings()
    try:
        result = await refresh_agent_instructions(apply=apply, erp=erp)
        if result["applied"]:
            result["up_to_date_after"] = (await refresh_agent_instructions(erp=erp))["up_to_date"]
    finally:
        await erp.close()
    result.pop("text", None)
    return result


if __name__ == "__main__":  # 运维入口：scripts/refresh_agent_instructions.sh（默认只比对，--apply 才写）
    import argparse
    import asyncio

    parser = argparse.ArgumentParser(description="比对或写入本站“给 AI 的说明”的生成段")
    parser.add_argument("--apply", action="store_true", help="写入并读回（默认只比对）")
    args = parser.parse_args()
    print(json.dumps(asyncio.run(_cli(args.apply)), ensure_ascii=False, indent=2))
