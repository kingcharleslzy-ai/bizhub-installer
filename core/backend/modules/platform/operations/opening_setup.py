"""开箱五步共用进度与期初官方工具预览、续办（三方合议 6.4“五步保留”“旧账由 AI 安装员协助，官方工具执行”）。

全部用本人账本会话、先预览再确认；执行只交 ERPNext 官方工具，不自建第二份配置表、不写网页列映射引擎：
- 五步进度直接从站内公司、系统设置、财年、已装应用和期初单据推导；读不到的写“未知”，不当已完成。
- 六类主档（客户、供方、货品、计量、价格、仓库）按官方 Data Import 字段名出预览；重复、写法冲突、汇总行、公式、
  枚举、链接缺失逐行列出，只把能成的行交 Data Import，已存在的跳过，失败行改好后再提只会补未成行。
- 期初库存走 Stock Reconciliation（Opening Stock）；期初往来走 Opening Invoice Creation Tool。官方工具逐张提交、
  不能一键全回滚（上游 v16.61.0 start_import 每张单独保存点），所以先按原单号回读：已成且金额币种一致的跳过，
  缺号续办，异额、币种冲突、作废占号分开列给会计。重跑不会把已成行再记一遍。
- 余额期初只补没经库存和往来形成的科目，同时把暂记科目（官方 Temporary Opening）冲平；借贷不等、往来库存
  期初没齐都不放行。为什么：已有后续业务后整库清零重入会伪造开账（所有者口径见合议 6.4），这里一律不作废已成单据。
"""

from __future__ import annotations

import hashlib
import json
import re
import unicodedata
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from backend.routers.auth import COST_ROLES, cost_restricted_role

from .erpnext_client import LedgerError, document_label
from .tabular_files import SUMMARY_ROW, is_formula, read_table

_CENT = Decimal("0.01")
_TOOL = "Opening Invoice Creation Tool"
_TOOL_BATCH = 49        # 官方工具 50 张以下同步办完、回得了单号；再多就进后台队列，回读不到结果
_TEMP_ACCOUNT = "erpnext.accounts.doctype.opening_invoice_creation_tool.opening_invoice_creation_tool.get_temporary_opening_account"
ZERO_OPENING_MARKER = "bizhub:zero_opening_confirmed:v1"


class OpeningRefused(ValueError):
    """本次期初不能办，原因写给本人和会计。"""


def _money(value: Any) -> Decimal | None:
    text = re.sub(r"[¥￥,\s元]", "", str(value if value is not None else ""))
    if text == "":
        return Decimal(0)
    try:
        parsed = _bounded(Decimal(text))
    except (InvalidOperation, ValueError):
        return None
    return parsed.quantize(_CENT) if parsed is not None else None


def _bounded(parsed: Decimal) -> Decimal | None:
    """整数位不超过 15 位、小数不超过 9 位：挡住 1e999999 这类写法展开成超长字符串。"""
    if not parsed.is_finite() or (parsed and parsed.adjusted() > 14) or -parsed.as_tuple().exponent > 9:
        return None
    return parsed


def _qty(value: Any) -> Decimal | None:
    try:
        parsed = Decimal(str(value or "").replace(",", "").strip() or "0")
    except (InvalidOperation, ValueError):
        return None
    return _bounded(parsed)


def _date(value: Any) -> str:
    match = re.search(r"(\d{4})\D?(\d{1,2})\D?(\d{1,2})", str(value or ""))
    if not match:
        return ""
    try:
        return date(*(int(p) for p in match.groups())).isoformat()
    except ValueError:
        return ""


def _fold(text: Any) -> str:
    """认“写法不同的同一个”：全半角、空白、大小写、括号统一后比较。"""
    return re.sub(r"[\s()（）]", "", unicodedata.normalize("NFKC", str(text or ""))).casefold()


def _digest(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:16]


async def _rows(erp, doctype: str, fields: list[str], filters: list) -> list[dict]:
    """本人会话直接问账本（live），不走进程共享的只读副本。"""
    return await erp.list(doctype, fields=fields, filters=filters, live=True)


def _rate(value: Any) -> Decimal | None:
    """单价不先舍入到分（0.1234 元照原值写），由 ERPNext 按字段精度存；金额才按分舍入。"""
    text = re.sub(r"[¥￥,\s元]", "", str(value if value is not None else ""))
    try:
        parsed = Decimal(text or "0")
    except (InvalidOperation, ValueError):
        return None
    return _bounded(parsed)


async def _balance(erp, *, company: str, account: str, cutoff: str) -> Decimal:
    """截止日（含）科目余额＝未作废总账借减贷，本人权限用官方列表聚合取（get_balance_on 不对外开放）。"""
    rows = await erp.read_method_get(
        "frappe.client.get_list", doctype="GL Entry",
        fields=json.dumps([{"SUM": "debit", "as": "debit"}, {"SUM": "credit", "as": "credit"}]),
        filters=json.dumps([["company", "=", company], ["account", "=", account], ["is_cancelled", "=", 0],
                            ["posting_date", "<=", cutoff]]), limit_page_length=1)
    if not isinstance(rows, list):
        raise OpeningRefused("读不到科目余额")
    row = rows[0] if rows else {}
    return (Decimal(str(row.get("debit") or 0)) - Decimal(str(row.get("credit") or 0))).quantize(_CENT)


async def _chunked(erp, doctype: str, fields: list[str], field_name: str, values: list[str], extra: list | None = None):
    out: list[dict] = []
    for start in range(0, len(values), 200):
        chunk = values[start:start + 200]
        if chunk:
            out += await _rows(erp, doctype, fields, [[field_name, "in", chunk], *(extra or [])])
    return out


async def _zero_opening_confirmed(erp, company: str) -> bool:
    """零 DDL 读取零期初确认标记：公司档案登记栏为主（只读与管理身份均可读），兼容配置包与时间线备注。"""
    company_doc = await erp.get("Company", company, live=True)
    if ZERO_OPENING_MARKER in str(company_doc.get("registration_details") or ""):
        return True
    try:
        boot = await erp.read_method_get("bizhub_erp.api.desktop_boot")
        pack = boot.get("bizhub_profile_pack") if isinstance(boot, Mapping) else None
        if isinstance(pack, Mapping) and pack.get("openingZeroConfirmed"):
            return True
    except Exception:
        pass
    try:
        return any(ZERO_OPENING_MARKER in item for item in await erp.document_comments("Company", company))
    except Exception:
        return False


async def _require_opening_not_zero_locked(erp, company: str) -> None:
    if await _zero_opening_confirmed(erp, company):
        raise OpeningRefused("本公司已确认零期初直接开工，不能再导入老账期初")


# —— 五步开箱共用进度 ——

def _step(number: int, title: str, missing: list[str], *, unknown: list[str] | None = None, facts=None) -> dict:
    status = "unknown" if unknown else "pending" if missing else "done"
    return {"step": number, "title": title, "status": status, "missing": missing, "unknown": unknown or [],
            "facts": facts or {}}


async def setup_progress(erp, *, company: str, today: date, runtime: Mapping[str, Any]) -> dict:
    """五步各自状态。``runtime`` 是部署侧事实（模型、值班、备份、渠道），读不到就为 None，显示“未知”。"""
    steps = []
    try:
        rows = await _rows(erp, "Company", ["name", "default_currency", "country", "chart_of_accounts"],
                           [["name", "=", company]])
        try:
            system = await erp.get("System Settings", "System Settings")
            tz_value = system.get("time_zone")
        except LedgerError as exc:
            if exc.status_code != 403:
                raise
            boot = await erp.read_method_get("bizhub_erp.api.desktop_boot")
            tz_value = boot.get("time_zone") if isinstance(boot, Mapping) else None
        years = await _rows(erp, "Fiscal Year", ["name"], [["year_start_date", "<=", today.isoformat()],
                                                           ["year_end_date", ">=", today.isoformat()],
                                                           ["disabled", "=", 0]])
        accounts = await _rows(erp, "Account", ["name"], [["company", "=", company], ["is_group", "=", 0]]) if rows else []
        info = rows[0] if rows else {}
        missing = [label for label, ok in (("公司主体", bool(rows)), ("本位币", info.get("default_currency")),
                                           ("国家", info.get("country")), ("时区", tz_value),
                                           ("当前财年", years), ("科目表", accounts)) if not ok]
        steps.append(_step(1, "公司主体、币种、时区、财年和科目表", missing,
                           facts={"currency": info.get("default_currency"), "time_zone": tz_value,
                                  "fiscal_year": years[0]["name"] if years else None}))
    except Exception as exc:  # 读不到就是未知，不当完成
        steps.append(_step(1, "公司主体、币种、时区、财年和科目表", [], unknown=[str(exc)[:120]]))
    workflow_conflicts: list[str] = []
    try:
        if await _rows(erp, "Role", ["name"], [["name", "in", list(ENTRY_ROLE_PERMISSIONS)]]):
            workflow_conflicts = await _active_workflow_conflicts(erp)
    except Exception:
        workflow_conflicts = []
    conflict_facts = {"workflow_conflicts": workflow_conflicts} if workflow_conflicts else {}
    try:
        installed = await erp.get("Installed Applications", "Installed Applications")
        apps = [row.get("app_name") for row in installed.get("installed_applications") or []]
        steps.append(_step(2, "预设与模块", [] if "erpnext" in apps else ["ERPNext 未安装"],
                           facts={"apps": apps, "hrms": "hrms" in apps, **conflict_facts}))
    except LedgerError as exc:
        if exc.status_code == 403:
            steps.append(_step(2, "预设与模块", [], unknown=["已装应用清单需系统管理员核对"], facts=conflict_facts))
        else:
            steps.append(_step(2, "预设与模块", [], unknown=[str(exc)[:120]], facts=conflict_facts))
    except Exception as exc:
        steps.append(_step(2, "预设与模块", [], unknown=[str(exc)[:120]], facts=conflict_facts))
    third = [(label, runtime.get(key)) for key, label in (("model", "读单模型"), ("duty", "值班"), ("backup", "离机备份"))]
    missing = [label for label, value in third[:2] if value is False]
    if runtime.get("backup") is False:
        missing.append("未检出离机备份证明，待完成离机演练")
    steps.append(_step(3, "模型、值班和备份", missing,
                       unknown=[f"{label}状态读不到，由安装员核" for label, value in third if value is None]))
    channels = runtime.get("channels")
    steps.append(_step(4, "收件渠道", [] if channels else ["至少接一个直投或获授权渠道"] if channels is not None else [],
                       unknown=None if channels is not None else ["渠道状态读不到"],
                       facts={"channels": runtime.get("channel_details", channels or [])}))
    try:
        opened = await opening_state(erp, company=company)
        missing = [] if opened["mode"] in {"opened", "new_books"} else ["选新账或导入老账期初"]
        steps.append(_step(5, "新账或老账期初", missing, facts=opened))
    except Exception as exc:
        steps.append(_step(5, "新账或老账期初", [], unknown=[str(exc)[:120]]))
    return {"company": company, "steps": steps, "done": all(step["status"] == "done" for step in steps),
            "next": next((step["step"] for step in steps if step["status"] != "done"), None)}


async def opening_state(erp, *, company: str) -> dict:
    """期初现状：官方期初单据各有几张；没有期初也已有业务单据算“新账已开始”。"""
    counts = {
        "opening_stock": len(await _rows(erp, "Stock Reconciliation", ["name"],
                                         [["company", "=", company], ["purpose", "=", "Opening Stock"],
                                          ["docstatus", "=", 1]])),
        "opening_sales": len(await _rows(erp, "Sales Invoice", ["name"], [["company", "=", company],
                                                                          ["is_opening", "=", "Yes"], ["docstatus", "=", 1]])),
        "opening_purchase": len(await _rows(erp, "Purchase Invoice", ["name"], [["company", "=", company],
                                                                                ["is_opening", "=", "Yes"], ["docstatus", "=", 1]])),
        "opening_entries": len(await _rows(erp, "Journal Entry", ["name"], [["company", "=", company],
                                                                            ["voucher_type", "=", "Opening Entry"],
                                                                            ["docstatus", "=", 1]])),
    }
    business = await _rows(erp, "GL Entry", ["name"], [["company", "=", company], ["is_cancelled", "=", 0],
                                                       ["is_opening", "=", "No"]])
    zero_confirmed = False
    if not any(counts.values()) and not business:
        zero_confirmed = await _zero_opening_confirmed(erp, company)
    mode = "opened" if any(counts.values()) else "new_books" if (business or zero_confirmed) else "undecided"
    return {"mode": mode, "zero_opening_confirmed": zero_confirmed, **counts}


async def zero_opening_preview(erp, *, company: str) -> dict:
    """零期初直接开工预览：不改任何表结构，核明尚无老账期初单据后即可登记纯数据确认标记。"""
    state = await opening_state(erp, company=company)
    if state["mode"] == "opened":
        raise OpeningRefused("本公司已存在期初单据，不能再标记为零期初")
    already = bool(state.get("zero_opening_confirmed") or state["mode"] == "new_books")
    return {"action": "zero_opening", "company": company,
            "status": "already_confirmed" if already else "ready",
            "zero_opening_confirmed": already}


async def zero_opening_apply(erp, preview: dict, *, user: str) -> dict:
    """零 DDL 纯数据写入公司标准登记栏并回读确认。"""
    if preview["status"] == "already_confirmed":
        return {"status": "already_recorded", "zero_opening_confirmed": True, "mode": "new_books"}
    company_name = preview["company"]
    company_doc = await erp.get("Company", company_name, live=True)
    existing_reg = str(company_doc.get("registration_details") or "").rstrip()
    if ZERO_OPENING_MARKER not in existing_reg:
        marker_line = f"# {ZERO_OPENING_MARKER}"
        updated_reg = f"{existing_reg}\n{marker_line}" if existing_reg else marker_line
        await erp.update("Company", company_name, {"registration_details": updated_reg})
    try:
        await erp.call("frappe.desk.form.utils.add_comment", reference_doctype="Company",
                       reference_name=company_name, content=f"零期初直接开工确认（{ZERO_OPENING_MARKER}）",
                       comment_email=user, comment_by=user)
    except LedgerError as exc:
        if exc.status_code != 403:
            raise
    after = await opening_state(erp, company=company_name)
    if not after.get("zero_opening_confirmed") and after["mode"] != "new_books":
        raise OpeningRefused("零期初确认标记回读未生效，请稍后重试")
    return {"status": "recorded", "zero_opening_confirmed": True, "mode": after["mode"]}


async def _later_business(erp, company: str, cutoff: str) -> bool:
    """截止日之后已有正式业务总账：期初只许补缺，不许作废重入。"""
    rows = await _rows(erp, "GL Entry", ["name"], [["company", "=", company], ["is_cancelled", "=", 0],
                                                   ["is_opening", "=", "No"], ["posting_date", ">", cutoff]])
    return bool(rows)


# —— 六类主档：对齐官方 Data Import ——

@dataclass(frozen=True)
class MasterSpec:
    doctype: str
    key: str                                  # 判重的官方字段
    columns: dict[str, tuple[str, ...]]       # 官方字段 → 可认的表头
    required: tuple[str, ...]
    enums: dict[str, dict[str, str]] = field(default_factory=dict)
    links: dict[str, str] = field(default_factory=dict)
    numbers: tuple[str, ...] = ()
    dates: tuple[str, ...] = ()
    defaults: dict[str, str] = field(default_factory=dict)
    unique_extra: tuple[str, ...] = ()        # 同值不同名就是写法冲突（如同一税号两个名字）


_YES_NO = {"是": "1", "否": "0", "1": "1", "0": "0", "y": "1", "n": "0", "yes": "1", "no": "0", "true": "1", "false": "0"}
_PARTY_TYPE = {"公司": "Company", "企业": "Company", "个人": "Individual", "company": "Company",
               "individual": "Individual", "合伙": "Partnership", "partnership": "Partnership"}

# 先导主档后导价格：价格里的货品、价目表、单位要先在账上。
MASTER_ORDER = ("customer", "supplier", "uom", "item", "warehouse", "item_price")
MASTER_SPECS: dict[str, MasterSpec] = {
    "customer": MasterSpec("Customer", "customer_name", {
        "customer_name": ("客户名称", "客户", "名称", "customer_name"), "customer_type": ("客户类型", "类型", "customer_type"),
        "customer_group": ("客户分组", "客户组", "customer_group"), "territory": ("区域", "地区", "territory"),
        "tax_id": ("税号", "统一社会信用代码", "纳税人识别号", "tax_id"), "default_currency": ("币种", "default_currency")},
        ("customer_name",), enums={"customer_type": _PARTY_TYPE},
        links={"customer_group": "Customer Group", "territory": "Territory", "default_currency": "Currency"},
        defaults={"customer_type": "Company"}, unique_extra=("tax_id",)),
    "supplier": MasterSpec("Supplier", "supplier_name", {
        "supplier_name": ("供应商名称", "供方名称", "供应商", "名称", "supplier_name"),
        "supplier_type": ("供应商类型", "类型", "supplier_type"), "supplier_group": ("供应商分组", "supplier_group"),
        "tax_id": ("税号", "统一社会信用代码", "纳税人识别号", "tax_id"), "default_currency": ("币种", "default_currency")},
        ("supplier_name",), enums={"supplier_type": _PARTY_TYPE},
        links={"supplier_group": "Supplier Group", "default_currency": "Currency"},
        defaults={"supplier_type": "Company"}, unique_extra=("tax_id",)),
    "uom": MasterSpec("UOM", "uom_name", {
        "uom_name": ("单位", "计量单位", "单位名称", "uom_name"),
        "must_be_whole_number": ("必须整数", "整数", "must_be_whole_number")},
        ("uom_name",), enums={"must_be_whole_number": _YES_NO}, defaults={"must_be_whole_number": "0"}),
    "item": MasterSpec("Item", "item_code", {
        "item_code": ("货品编码", "物料编码", "编码", "货号", "item_code"), "item_name": ("货品名称", "物料名称", "品名", "item_name"),
        "item_group": ("货品分组", "物料组", "分类", "item_group"), "stock_uom": ("库存单位", "单位", "stock_uom"),
        "is_stock_item": ("是否库存", "库存货品", "is_stock_item"), "description": ("规格", "描述", "说明", "description")},
        ("item_code", "item_name", "item_group", "stock_uom"), enums={"is_stock_item": _YES_NO},
        links={"item_group": "Item Group", "stock_uom": "UOM"}, defaults={"is_stock_item": "1"}),
    "warehouse": MasterSpec("Warehouse", "warehouse_name", {
        "warehouse_name": ("仓库名称", "仓库", "warehouse_name"), "parent_warehouse": ("上级仓库", "parent_warehouse"),
        "warehouse_type": ("仓库类型", "warehouse_type"), "is_group": ("是否分组", "is_group")},
        ("warehouse_name",), enums={"is_group": _YES_NO}, links={"parent_warehouse": "Warehouse",
                                                                 "warehouse_type": "Warehouse Type"},
        defaults={"is_group": "0"}),
    "item_price": MasterSpec("Item Price", "item_code", {
        "item_code": ("货品编码", "物料编码", "编码", "item_code"), "price_list": ("价目表", "价格表", "price_list"),
        "price_list_rate": ("单价", "价格", "未税单价", "price_list_rate"), "currency": ("币种", "currency"),
        "uom": ("单位", "uom"), "valid_from": ("生效日期", "生效日", "valid_from")},
        ("item_code", "price_list", "price_list_rate"),
        links={"item_code": "Item", "price_list": "Price List", "currency": "Currency", "uom": "UOM"},
        numbers=("price_list_rate",), dates=("valid_from",)),
}


def _map_header(header: list[str], spec: MasterSpec) -> dict[str, int]:
    # Data Import 的列标题用空格，字段名用下划线。仅对列名等同处理，主档编号判重仍保留下划线。
    def column_key(text: str) -> str:
        return _fold(text).replace("_", "")

    folded = [column_key(cell) for cell in header]
    found: dict[str, int] = {}
    for fieldname, names in spec.columns.items():
        for alias in names:
            key = column_key(alias)
            if key in folded and fieldname not in found:
                position = folded.index(key)
                if position not in found.values():
                    found[fieldname] = position
                    break
    return found


def _identity(spec: MasterSpec, values: dict[str, str]) -> str:
    if spec.doctype == "Item Price":
        return "|".join(values.get(f, "") for f in ("item_code", "price_list", "uom", "valid_from"))
    return values[spec.key]


async def master_preview(erp, *, company: str, kind: str, content: bytes) -> dict:
    """一类主档的映射预览：ready 行按官方字段名给，Data Import 模板列就是 ``template_columns``。"""
    spec = MASTER_SPECS.get(kind)
    if spec is None:
        raise OpeningRefused("主档只认客户、供方、货品、计量、价格、仓库六类")
    table = read_table(content)
    start = next((i for i, row in enumerate(table[:20]) if len(_map_header(row, spec)) >= len(spec.required)
                  and all(f in _map_header(row, spec) for f in spec.required)), None)
    if start is None:
        raise OpeningRefused(f"表头缺必填列：{'、'.join(spec.required)}")
    columns = _map_header(table[start], spec)
    company_rows = await _rows(erp, "Company", ["name", "abbr", "default_currency"], [["name", "=", company]])
    abbr = (company_rows[0].get("abbr") if company_rows else "") or ""
    parsed, dropped, errors = [], [], []
    for number, row in enumerate(table[start + 1:], start=start + 2):
        cells = {f: (str(row[p]).strip() if p < len(row) else "") for f, p in columns.items()}
        first = next((c for c in row if str(c).strip()), "")
        if not first:
            continue
        if SUMMARY_ROW.match(str(first).strip()):
            dropped.append({"row": number, "text": str(first)[:40]})
            continue
        problems = [f"{f} 是公式，请填结果值" for f, v in cells.items() if is_formula(v)]
        values = {f: v for f, v in cells.items() if v}
        for f, default in spec.defaults.items():
            values.setdefault(f, default)
        problems += [f"缺 {f}" for f in spec.required if not values.get(f)]
        for f, table_ in spec.enums.items():
            if f in values:
                mapped = table_.get(values[f].strip().lower(), table_.get(values[f].strip()))
                if mapped is None:
                    problems.append(f"{f} 只能填 {'、'.join(sorted(set(table_)))}")
                else:
                    values[f] = mapped
        for f in spec.numbers:
            if f in values and ((amount := _rate(values[f])) is None or amount < 0):
                problems.append(f"{f} 不是非负数")
            elif f in values:
                values[f] = format(amount, "f")
        for f in spec.dates:
            if f in values:
                values[f] = _date(values[f])
                if not values[f]:
                    problems.append(f"{f} 不是日期")
        if spec.doctype == "Warehouse":
            values["company"] = company
        parsed.append({"row": number, "values": values, "problems": problems})
    # 文件内重复与写法冲突
    by_key: dict[str, list[dict]] = {}
    for item in parsed:
        if not item["problems"]:
            by_key.setdefault(_fold(_identity(spec, item["values"])), []).append(item)
    for group in by_key.values():
        raws = {_identity(spec, item["values"]) for item in group}
        for item in group[1:]:
            item["problems"].append("与第 %d 行%s" % (group[0]["row"], "重复" if len(raws) == 1 else "写法不同但疑似同一个"))
    for extra in spec.unique_extra:
        owners: dict[str, dict] = {}
        for item in parsed:
            value = item["values"].get(extra)
            if value and not item["problems"]:
                first_item = owners.setdefault(_fold(value), item)
                if first_item is not item and _fold(first_item["values"][spec.key]) != _fold(item["values"][spec.key]):
                    item["problems"].append(f"{extra} 与第 {first_item['row']} 行相同但名称不同（别名冲突）")
    # 链接与已存在
    clean = [item for item in parsed if not item["problems"]]
    for f, target in spec.links.items():
        wanted = sorted({item["values"][f] for item in clean if item["values"].get(f)})
        if not wanted:
            continue
        candidates = [f"{w} - {abbr}" if target == "Warehouse" and abbr and not w.endswith(f" - {abbr}") else w
                      for w in wanted]
        have = {row["name"] for row in await _chunked(erp, target, ["name"], "name", candidates)}
        for item in clean:
            value = item["values"].get(f)
            if not value:
                continue
            resolved = f"{value} - {abbr}" if target == "Warehouse" and abbr and not value.endswith(f" - {abbr}") else value
            if resolved not in have:
                item["problems"].append(f"{f}“{value}”在账上没有，先导入或改成已有的")
            elif target == "Warehouse":
                item["values"][f] = resolved
    existing, ready = [], []
    clean = [item for item in parsed if not item["problems"]]
    known = await _existing_masters(erp, spec, clean, company)
    for item in clean:
        mark = known.get(_fold(_identity(spec, item["values"])))
        if mark and mark["exact"]:
            existing.append({"row": item["row"], "name": mark["name"]})
        elif mark:
            item["problems"].append(f"账上已有写法不同的“{mark['name']}”，疑似同一个，请改成同名或确认是新的")
        else:
            ready.append({"row": item["row"], "values": item["values"]})
    errors = [{"row": item["row"], "problems": item["problems"]} for item in parsed if item["problems"]]
    template = list(spec.columns) + (["company"] if spec.doctype == "Warehouse" else [])
    return {"kind": kind, "doctype": spec.doctype, "template_columns": template, "ready": ready,
            "existing": existing, "errors": errors, "dropped": dropped, "csv": _import_csv(template, ready),
            "note": "失败行改好后再提一次，已存在的会自动跳过，只补未成行"}


async def _existing_masters(erp, spec: MasterSpec, items: list[dict], company: str) -> dict[str, dict]:
    if not items:
        return {}
    if spec.doctype == "Item Price":
        codes = sorted({item["values"]["item_code"] for item in items})
        rows = await _chunked(erp, "Item Price", ["name", "item_code", "price_list", "uom", "valid_from"], "item_code", codes)
        return {_fold("|".join(str(r.get(f) or "")[:10] if f == "valid_from" else str(r.get(f) or "")
                               for f in ("item_code", "price_list", "uom", "valid_from"))): {"name": r["name"], "exact": True}
                for r in rows}
    extra = [["company", "=", company]] if spec.doctype == "Warehouse" else []
    # 写法不同的同一个：按折叠后比较，所以把文件里的写法和账上同字段的候选都取来。
    values = sorted({item["values"][spec.key] for item in items})
    rows = await _chunked(erp, spec.doctype, ["name", spec.key], spec.key, values, extra)
    out = {_fold(r[spec.key]): {"name": r["name"], "exact": True} for r in rows}
    for item in items:
        folded = _fold(item["values"][spec.key])
        if folded not in out:
            like = await _rows(erp, spec.doctype, ["name", spec.key],
                               [[spec.key, "like", f"%{item['values'][spec.key].strip()[:20]}%"], *extra])
            for r in like:
                if _fold(r[spec.key]) == folded:
                    out[folded] = {"name": r["name"], "exact": r[spec.key] == item["values"][spec.key]}
    return out


def blank_template_csv(kind: str) -> tuple[str, str]:
    """按 MASTER_SPECS（及期初四表）每项的首选标准中文表头生成空白 CSV，与保底上传预览 100% 往返一致。"""
    import csv
    import io

    specs = {**{k: s.columns for k, s in MASTER_SPECS.items()}, "stock": _STOCK_COLUMNS,
             "sales_invoices": _INVOICE_COLUMNS, "purchase_invoices": _INVOICE_COLUMNS, "balance": _TB_COLUMNS}
    if kind not in specs:
        raise OpeningRefused("未登记的空白表格模板类别")
    buf = io.StringIO()
    csv.writer(buf).writerow([aliases[0] for aliases in specs[kind].values()])
    return f"opening-{kind}-template.csv", "\ufeff" + buf.getvalue()


def _import_csv(columns: list[str], ready: list[dict]) -> str:
    import csv
    import io

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(columns)
    for item in ready:
        writer.writerow([item["values"].get(column, "") for column in columns])
    return buffer.getvalue()


async def master_apply(erp, preview: dict) -> dict:
    """交官方 Data Import（新建记录、不提交）：建导入单、挂私有 CSV、开始导入；结果在原生导入单和日志里看，
    导完再预览一次，已成的变“已存在”，只剩失败行。"""
    if not preview["ready"]:
        return {"status": "nothing_to_import", "existing": len(preview["existing"])}
    doc = await erp.insert("Data Import", {"reference_doctype": preview["doctype"], "import_type": "Insert New Records",
                                           "submit_after_import": 0, "mute_emails": 1})
    name = doc["name"]
    await erp.upload_private_file("Data Import", name, f"{preview['kind']}-{_digest(preview['ready'])}.csv",
                                  preview["csv"].encode("utf-8"), classify=False)
    files = await _rows(erp, "File", ["file_url"], [["attached_to_doctype", "=", "Data Import"],
                                                     ["attached_to_name", "=", name]])
    if not files:
        raise OpeningRefused("导入文件没挂上，请在原生 Data Import 页面查看")
    await erp.update("Data Import", name, {"import_file": files[0]["file_url"]})
    await erp.call("frappe.core.doctype.data_import.data_import.form_start_import", data_import=name)
    return {"status": "import_started", "data_import": name, "rows": len(preview["ready"])}


# —— 期初库存：Stock Reconciliation（Opening Stock） ——

_STOCK_COLUMNS = {"item_code": ("货品编码", "物料编码", "编码", "item_code"), "warehouse": ("仓库", "warehouse"),
                  "qty": ("数量", "期初数量", "qty"), "valuation_rate": ("单价", "成本单价", "valuation_rate"),
                  "batch_no": ("批号", "批次", "batch_no")}


def _table_records(content: bytes, columns: dict[str, tuple[str, ...]], required: tuple[str, ...]) -> tuple[list, list]:
    spec = MasterSpec("", "", columns, required)
    table = read_table(content)
    start = next((i for i, row in enumerate(table[:20]) if all(f in _map_header(row, spec) for f in required)), None)
    if start is None:
        raise OpeningRefused(f"表头缺必填列：{'、'.join(required)}")
    mapping = _map_header(table[start], spec)
    records, dropped = [], []
    for number, row in enumerate(table[start + 1:], start=start + 2):
        first = next((str(c).strip() for c in row if str(c).strip()), "")
        if not first:
            continue
        if SUMMARY_ROW.match(first):
            dropped.append({"row": number, "text": first[:40]})
            continue
        records.append({"row": number, **{f: (str(row[p]).strip() if p < len(row) else "") for f, p in mapping.items()}})
    return records, dropped


def _stock_key(item: str, warehouse: str, batch: str) -> tuple[str, str, str]:
    return item, warehouse, batch or ""


_LATER_STOCK_REFUSAL = "截止日之后已有库存流水，期初库存不能再补或重入，请转会计复核"


async def _later_stock(erp, company: str, cutoff: str) -> bool:
    return bool(await _rows(erp, "Stock Ledger Entry", ["name"], [
        ["company", "=", company], ["is_cancelled", "=", 0], ["posting_date", ">", cutoff]]))


async def opening_stock_preview(erp, *, company: str, cutoff: date, content: bytes) -> dict:
    await _require_opening_not_zero_locked(erp, company)
    records, dropped = _table_records(content, _STOCK_COLUMNS, ("item_code", "warehouse", "qty", "valuation_rate"))
    when = cutoff.isoformat()
    company_rows = await _rows(erp, "Company", ["abbr"], [["name", "=", company]])
    abbr = (company_rows[0].get("abbr") if company_rows else "") or ""
    items = {r["name"]: r for r in await _chunked(erp, "Item", ["name", "is_stock_item", "has_batch_no", "disabled"],
                                                     "name", sorted({r["item_code"] for r in records}))}
    names = sorted({r["warehouse"] if r["warehouse"].endswith(f" - {abbr}") or not abbr else f"{r['warehouse']} - {abbr}"
                    for r in records})
    warehouses = {r["name"]: r for r in await _chunked(erp, "Warehouse", ["name", "company", "is_group"], "name", names)}
    done = await _opening_stock_done(erp, company)
    ready, already, conflicts, errors, seen = [], [], [], [], set()
    for record in records:
        problems = [f"{f} 是公式" for f in ("item_code", "warehouse", "qty", "valuation_rate") if is_formula(record.get(f))]
        warehouse = record["warehouse"] if record["warehouse"].endswith(f" - {abbr}") or not abbr \
            else f"{record['warehouse']} - {abbr}"
        item = items.get(record["item_code"])
        qty, rate = _qty(record.get("qty")), _rate(record.get("valuation_rate"))
        if not item or item.get("disabled"):
            problems.append("货品不在账上或已停用")
        elif not item.get("is_stock_item"):
            problems.append("不是库存货品")
        elif item.get("has_batch_no") and not record.get("batch_no"):
            problems.append("这个货品按批号管，缺批号")
        target = warehouses.get(warehouse)
        if not target or target.get("company") != company or target.get("is_group"):
            problems.append("仓库不在本公司或是分组仓")
        if qty is None or qty <= 0:
            problems.append("数量须大于 0")
        if rate is None or rate <= 0:
            problems.append("期初成本单价须大于 0")
        key = _stock_key(record["item_code"], warehouse, record.get("batch_no", ""))
        if not problems and key in seen:
            problems.append("同货品同仓同批号重复")
        if problems:
            errors.append({"row": record["row"], "problems": problems})
            continue
        seen.add(key)
        line = {"row": record["row"], "item_code": key[0], "warehouse": key[1], "batch_no": key[2],
                "qty": format(qty, "f"), "valuation_rate": format(rate, "f"), "amount": str((qty * rate).quantize(_CENT))}
        prior = done.get(key)
        if prior is None:
            ready.append(line)
        elif prior["posting_date"] == when and Decimal(prior["qty"]) == qty and Decimal(prior["valuation_rate"]) == rate:
            already.append({**line, "document": prior["document"]})
        else:
            conflicts.append({**line, "document": prior["document"], "recorded_qty": prior["qty"],
                              "recorded_rate": prior["valuation_rate"], "reason": "已记期初与本次不同，不覆盖，请会计核"})
    # 已有后续出入库时，只允许原截止日全部已记的非空表重投，不能回写改变后续库存。
    later = await _later_stock(erp, company, when)
    if later and (ready or conflicts or errors or not already):
        raise OpeningRefused(_LATER_STOCK_REFUSAL)
    return {"action": "opening_stock", "company": company, "cutoff": when, "ready": ready, "already": already,
            "conflicts": conflicts, "errors": errors, "dropped": dropped, "later_business": later,
            "total": str(sum((Decimal(r["amount"]) for r in ready + already), Decimal(0)))}


async def _opening_stock_done(erp, company: str) -> dict[tuple[str, str, str], dict]:
    done = {}
    for row in await _rows(erp, "Stock Reconciliation", ["name"], [["company", "=", company],
                                                                    ["purpose", "=", "Opening Stock"], ["docstatus", "=", 1]]):
        document = await erp.get("Stock Reconciliation", row["name"], live=True)
        for item in document.get("items") or []:
            done[_stock_key(item["item_code"], item["warehouse"], item.get("batch_no") or "")] = {
                "qty": format(_qty(item.get("qty")), "f"), "valuation_rate": format(_rate(item.get("valuation_rate")), "f"),
                "document": row["name"], "posting_date": str(document.get("posting_date") or "")[:10]}
    return done


async def opening_stock_apply(erp, preview: dict) -> dict:
    await _require_opening_not_zero_locked(erp, preview["company"])
    if preview["conflicts"] or preview["errors"]:
        raise OpeningRefused("还有冲突或坏行，先改好再办（已成行不会重记）")
    if not preview["ready"]:
        return {"status": "nothing_to_record", "already": len(preview["already"])}
    temporary = await erp.read_method_get(_TEMP_ACCOUNT, company=preview["company"])
    if not temporary:
        raise OpeningRefused("本公司没有暂记期初科目（Temporary Opening），先在科目表里补")
    key = f"bizhub:opening_stock:{preview['company']}:{_digest(preview['ready'])}"
    existing = await _rows(erp, "Stock Reconciliation", ["name"], [["bizhub_source_key", "=", key], ["docstatus", "=", 1]])
    # 预览后可能又有出入库，待写行在提交前最后一次读账时复查，旧预览即使同来源也不能绕过。
    if await _later_stock(erp, preview["company"], preview["cutoff"]):
        raise OpeningRefused(_LATER_STOCK_REFUSAL)
    if existing:
        return {"status": "already_recorded", "source_key": key}
    doc = await erp.insert("Stock Reconciliation", {
        "company": preview["company"], "purpose": "Opening Stock", "posting_date": preview["cutoff"],
        "posting_time": "23:59:59", "set_posting_time": 1, "expense_account": temporary, "bizhub_source_key": key,
        "items": [{"item_code": r["item_code"], "warehouse": r["warehouse"], "qty": float(Decimal(r["qty"])),
                   "valuation_rate": float(Decimal(r["valuation_rate"])),
                   **({"batch_no": r["batch_no"], "use_serial_batch_fields": 1} if r["batch_no"] else {})}
                  for r in preview["ready"]], "docstatus": 1})
    return {"status": "recorded", "document": doc["name"], "rows": len(preview["ready"])}


# —— 期初往来：Opening Invoice Creation Tool ——

_INVOICE_COLUMNS = {"party": ("往来方", "客户", "供应商", "供方", "party"), "invoice_number": ("原单号", "单号", "发票号", "invoice_number"),
                    "outstanding_amount": ("未结金额", "余额", "金额", "outstanding_amount"),
                    "due_date": ("到期日", "due_date"), "posting_date": ("单据日期", "日期", "posting_date"),
                    "currency": ("币种", "currency")}


async def opening_invoice_preview(erp, *, company: str, cutoff: date, invoice_type: str, content: bytes) -> dict:
    """先按原单号回读官方工具已成的单（工具把原单号作单据名），缺号续办，异额、币种冲突、作废占号分开列。"""
    if invoice_type not in {"Sales", "Purchase"}:
        raise OpeningRefused("期初往来只认 Sales 或 Purchase")
    await _require_opening_not_zero_locked(erp, company)
    doctype, party_type, party_field = (("Sales Invoice", "Customer", "customer") if invoice_type == "Sales"
                                        else ("Purchase Invoice", "Supplier", "supplier"))
    records, dropped = _table_records(content, _INVOICE_COLUMNS, ("party", "invoice_number", "outstanding_amount"))
    company_rows = await _rows(erp, "Company", ["default_currency"], [["name", "=", company]])
    base = (company_rows[0].get("default_currency") if company_rows else "") or ""
    numbers = sorted({r["invoice_number"] for r in records if r.get("invoice_number")})
    recorded = {r["name"]: r for r in await _chunked(
        erp, doctype, ["name", party_field, "grand_total", "outstanding_amount", "currency", "is_opening", "docstatus"],
        "name", numbers)}
    parties = {r["name"]: r for r in await _chunked(erp, party_type, ["name", "default_currency"], "name",
                                                    sorted({r["party"] for r in records}))}
    later = await _later_business(erp, company, cutoff.isoformat())
    ready, already, conflicts, errors, seen = [], [], [], [], set()
    for record in records:
        problems = [f"{f} 是公式" for f in ("party", "invoice_number", "outstanding_amount") if is_formula(record.get(f))]
        amount = _money(record.get("outstanding_amount"))
        currency = (record.get("currency") or "").upper() or base
        if not record.get("invoice_number"):
            # 官方工具见空号会自动编号，回读就对不上原单，重跑会再建一张：空号一律不收。
            problems.append("缺原单号")
        if record["party"] not in parties:
            problems.append(f"{party_type}“{record['party']}”不在账上，先导入主档")
        if amount is None or amount <= 0:
            problems.append("未结金额须大于 0")
        if record.get("invoice_number") and record["invoice_number"] in seen:
            problems.append("原单号重复")
        posting = _date(record.get("posting_date")) or cutoff.isoformat()
        if posting > cutoff.isoformat():
            problems.append("单据日期晚于期初截止日")
        if problems:
            errors.append({"row": record["row"], "problems": problems})
            continue
        seen.add(record["invoice_number"])
        line = {"row": record["row"], "party": record["party"], "invoice_number": record["invoice_number"],
                "outstanding_amount": str(amount), "currency": currency, "posting_date": posting,
                "due_date": _date(record.get("due_date")) or posting}
        prior = recorded.get(record["invoice_number"])
        party_currency = (parties[record["party"]].get("default_currency") or base).upper()
        if prior is None:
            if currency != party_currency:
                conflicts.append({**line, "kind": "currency", "reason": f"币种 {currency} 与往来方 {party_currency} 不同"})
            else:
                ready.append(line)
        elif prior.get("docstatus") != 1 or prior.get("is_opening") != "Yes":
            conflicts.append({**line, "kind": "number_taken", "document": prior["name"],
                              "reason": "原单号已被作废单或非期初单占用，官方工具不能用这个号，请会计处理"})
        elif str(prior.get("currency") or "").upper() != currency:
            conflicts.append({**line, "kind": "currency", "document": prior["name"],
                              "reason": f"已记期初币种 {prior.get('currency')} 与本次 {currency} 不同"})
        elif _money(prior.get("grand_total")) != amount or prior.get(party_field) != record["party"]:
            conflicts.append({**line, "kind": "amount", "document": prior["name"],
                              "recorded": str(_money(prior.get("grand_total"))),
                              "reason": "已记期初金额或往来方与本次不同，不作废重入，请会计核"
                                        + ("（截止日后已有业务）" if later else "")})
        else:
            already.append({**line, "document": prior["name"]})
    return {"action": "opening_invoices", "company": company, "cutoff": cutoff.isoformat(), "invoice_type": invoice_type,
            "doctype": doctype, "ready": ready, "already": already, "conflicts": conflicts, "errors": errors,
            "dropped": dropped, "later_business": later,
            "already_total": str(sum((Decimal(r["outstanding_amount"]) for r in already), Decimal(0))),
            "ready_total": str(sum((Decimal(r["outstanding_amount"]) for r in ready), Decimal(0)))}


async def opening_invoice_apply(erp, preview: dict) -> dict:
    """只把缺号行交官方工具，49 张一批同步办；办完按原单号回读，成了几张、还缺哪几张如实回报。"""
    await _require_opening_not_zero_locked(erp, preview["company"])
    if not preview["ready"]:
        return {"status": "nothing_to_record", "already": len(preview["already"])}
    temporary = await erp.read_method_get(_TEMP_ACCOUNT, company=preview["company"])
    if not temporary:
        raise OpeningRefused("本公司没有暂记期初科目（Temporary Opening），先在科目表里补")
    label = "期初应收" if preview["invoice_type"] == "Sales" else "期初应付"
    for start in range(0, len(preview["ready"]), _TOOL_BATCH):
        rows = preview["ready"][start:start + _TOOL_BATCH]
        await erp.run_doc_method({
            "doctype": _TOOL, "name": _TOOL, "__islocal": 1, "company": preview["company"],
            "invoice_type": preview["invoice_type"], "create_missing_party": 0,
            "invoices": [{"doctype": "Opening Invoice Creation Tool Item", "party": r["party"],
                          "invoice_number": r["invoice_number"], "outstanding_amount": float(Decimal(r["outstanding_amount"])),
                          "posting_date": r["posting_date"], "due_date": r["due_date"], "currency": r["currency"],
                          "qty": 1, "item_name": label, "temporary_opening_account": temporary} for r in rows]},
            "make_invoices")
    numbers = [r["invoice_number"] for r in preview["ready"]]
    created = {r["name"] for r in await _chunked(erp, preview["doctype"], ["name"], "name", numbers,
                                                  [["docstatus", "=", 1], ["is_opening", "=", "Yes"]])}
    missing = [n for n in numbers if n not in created]
    return {"status": "recorded" if not missing else "partial", "created": sorted(created), "missing": missing,
            "note": "缺的号看原生错误日志改好后再预览续办，已成的不会重记" if missing else ""}


# —— 余额期初：试算表核平、只补未形成的余额、冲平暂记科目 ——

_TB_COLUMNS = {"account": ("科目", "会计科目", "科目名称", "account"), "debit": ("借方", "借方余额", "debit"),
               "credit": ("贷方", "贷方余额", "credit")}
_FORMED_BY_TOOLS = {"Receivable", "Payable", "Stock"}


async def opening_balance_preview(erp, *, company: str, cutoff: date, content: bytes) -> dict:
    await _require_opening_not_zero_locked(erp, company)
    records, dropped = _table_records(content, _TB_COLUMNS, ("account", "debit", "credit"))
    when = cutoff.isoformat()
    accounts = {r["name"]: r for r in await _chunked(
        erp, "Account", ["name", "company", "account_type", "root_type", "is_group", "disabled"], "name",
        sorted({r["account"] for r in records}))}
    errors, lines, formed = [], [], []
    debit_total = credit_total = Decimal(0)
    for record in records:
        debit, credit = _money(record.get("debit")), _money(record.get("credit"))
        account = accounts.get(record["account"])
        problems = [f"{f} 是公式" for f in ("debit", "credit") if is_formula(record.get(f))]
        if debit is None or credit is None or debit < 0 or credit < 0:
            problems.append("借贷金额须是非负数")
        if not account or account.get("company") != company or account.get("is_group") or account.get("disabled"):
            problems.append("科目不在本公司、是分组科目或已停用")
        if problems:
            errors.append({"row": record["row"], "problems": problems})
            continue
        debit_total, credit_total = debit_total + debit, credit_total + credit
        net = debit - credit
        if account.get("account_type") == "Temporary":
            errors.append({"row": record["row"], "problems": ["试算表里不应有暂记期初科目余额"]})
        elif account.get("account_type") in _FORMED_BY_TOOLS:
            formed.append({"row": record["row"], "account": record["account"], "expected": str(net)})
        elif net:
            lines.append({"account": record["account"], "debit": str(max(net, Decimal(0))),
                          "credit": str(max(-net, Decimal(0)))})
    balanced = debit_total == credit_total
    for item in formed:
        ledger = await _balance(erp, company=company, account=item["account"], cutoff=when)
        item["ledger"] = str(ledger)
        item["ok"] = ledger == Decimal(item["expected"])
    temporary = await erp.read_method_get(_TEMP_ACCOUNT, company=company)
    temp_balance = await _balance(erp, company=company, account=temporary, cutoff=when) if temporary else None
    entry = list(lines)
    if temporary and temp_balance:
        entry.append({"account": temporary, "debit": str(max(-temp_balance, Decimal(0))),
                      "credit": str(max(temp_balance, Decimal(0)))})
    entry_debit = sum((Decimal(r["debit"]) for r in entry), Decimal(0))
    entry_credit = sum((Decimal(r["credit"]) for r in entry), Decimal(0))
    existing = await _rows(erp, "Journal Entry", ["name", "bizhub_source_key"],
                           [["company", "=", company], ["voucher_type", "=", "Opening Entry"], ["docstatus", "=", 1]])
    blockers = []
    if not balanced:
        blockers.append(f"试算表借方 {debit_total} 与贷方 {credit_total} 不等")
    if errors:
        blockers.append("有坏行")
    if not temporary:
        blockers.append("本公司没有暂记期初科目")
    if any(not item["ok"] for item in formed):
        blockers.append("往来或库存期初还没齐或与试算表不符，先续办期初往来、期初库存")
    # 冲平暂记科目后补记行会变，来源只取原表的目标净额，不取行号或当时的账面余额。
    targets = {"cutoff": when,
               "lines": sorted((r["account"], r["debit"], r["credit"]) for r in lines),
               "formed": sorted((r["account"], r["expected"]) for r in formed)}
    key = f"bizhub:opening_balance:{company}:{_digest(targets)}"
    if existing and any(row.get("bizhub_source_key") != key for row in existing):
        status = "conflict"
        blockers.append("本公司已有期初分录且与本次不同，不作废重入，请会计核")
    elif existing:
        if temp_balance:
            blockers.append("已记期初分录，但暂记期初科目余额未清零，请会计核")
        status = "blocked" if blockers else "already_recorded"
    else:
        if entry_debit != entry_credit:
            blockers.append(f"补记分录借 {entry_debit} 贷 {entry_credit} 不平")
        status = "blocked" if blockers else "ready"
    return {"action": "opening_balance", "company": company, "cutoff": when, "status": status,
            "blockers": blockers, "debit_total": str(debit_total),
            "credit_total": str(credit_total), "formed_by_tools": formed, "entry": entry,
            "temporary_account": temporary, "temporary_balance": str(temp_balance or 0),
            "temporary_after": "0" if status in ("ready", "already_recorded") else None,
            "errors": errors, "dropped": dropped,
            "source_key": key, "existing": [row["name"] for row in existing]}


async def opening_balance_apply(erp, preview: dict) -> dict:
    await _require_opening_not_zero_locked(erp, preview["company"])
    if preview["status"] == "already_recorded":
        return {"status": "already_recorded", "documents": preview["existing"]}
    if preview["status"] != "ready":
        raise OpeningRefused("；".join(preview["blockers"]) or "余额期初未核平")
    if not preview["entry"]:
        return {"status": "nothing_to_record"}
    doc = await erp.insert("Journal Entry", {
        "voucher_type": "Opening Entry", "is_opening": "Yes", "company": preview["company"],
        "posting_date": preview["cutoff"], "user_remark": "期初余额（试算表核平、暂记科目冲平）",
        "bizhub_source_key": preview["source_key"],
        "accounts": [{"account": r["account"], "debit_in_account_currency": float(Decimal(r["debit"])),
                      "credit_in_account_currency": float(Decimal(r["credit"]))} for r in preview["entry"]],
        "docstatus": 1})
    return {"status": "recorded", "document": doc["name"]}


# —— 开通录单角色（员工手动录入，事项 #220） ——
#
# 为什么这样开（方案终稿 1.2、1.4，第零期核对 2.1）：
# - 只用 ERPNext 自带的权限管理方法（permission_manager.add / update），绝不直接插 Custom DocPerm：某类单据只要有
#   一行自定义权限，标准权限就整张不认了；官方方法会先把标准行原样抄过来，原有角色的权限一个字不变。
# - 官方“添加”判重只认“不限本人”那一行，录单角色改成“只看自己建的”后再跑一遍会多插一行“能看全部”（越权）。
#   所以每个（单据，角色）先查有没有这个角色的行：有就只改不一致的栏，没有才加；有两行以上就停下交人核。
# - update 的值一律传字符串 "1"/"0"：官方用字符串比较，传整数时“设了只看本人就自动关报表”那步不触发。
# - 新行官方默认 read=1、export=1（Custom DocPerm 字段默认值），录单角色不给导出，逐栏改到位。
# - 录单角色不给提交、取消、删除：员工只存草稿，入账永远要有权的人点（所有者 12-13 拍板二、四）；
#   丢弃草稿走“已弃用”标记不物理删除（所有者 12-10）。不给 Item Price 读（防看到进价，拍板三）。
# - 不启用审批流（Workflow）：它的“只许谁改”服务器不核，还会改写单据状态（方案 1.5）；装了就停。
# - 开完逐行回读：除录单角色外，受影响单据上所有角色的权限行逐栏不变；录单角色每单据恰好 1 行、逐栏和下表一致。

ENTRY_ROLE_PROFILES = {
    "销售录单员": "BizHub 销售录单",
    "仓管收发货员": "BizHub 仓管录单",
    "采购录单员": "BizHub 采购录单",
}
# 角色 → (单据, 给哪几项, 只看本人建的)。仓管要从全公司订单转发货、收货，订单读不限本人。
ENTRY_ROLE_PERMISSIONS: dict[str, tuple[tuple[str, tuple[str, ...], bool], ...]] = {
    "BizHub 销售录单": (
        ("Sales Order", ("read", "write", "create"), True),
        ("Customer", ("read",), False),
        ("Item", ("read",), False),
        ("Price List", ("select",), False),
        # 客户和客户组都没设价目表时，录入取价要读“销售设置 → 默认价目表”（官方 get_single_value 核读权）。
        # 只给读：销售设置里没有成本和进价，写、提交、删除一律不给（事项 #227）。
        ("Selling Settings", ("read",), False),
    ),
    "BizHub 仓管录单": (
        ("Sales Order", ("read",), False),
        ("Purchase Order", ("read",), False),
        # 从订单生成发货单、收货单时 ERPNext 会核往来方读权（空白机实测 make_delivery_note 403「Customer」）。
        ("Customer", ("read",), False),
        ("Supplier", ("read",), False),
        ("Delivery Note", ("read", "write", "create"), True),
        ("Purchase Receipt", ("read", "write", "create"), True),
        ("Item", ("read",), False),
        ("Warehouse", ("read",), False),
    ),
    "BizHub 采购录单": (
        ("Purchase Order", ("read", "write", "create"), True),
        ("Supplier", ("read",), False),
        ("Item", ("read",), False),
        ("Price List", ("select",), False),
    ),
}
_PTYPES = ("read", "write", "create", "delete", "submit", "cancel", "amend", "mask", "report", "export",
           "import", "share", "print", "email", "select")
_PERM_METHOD = "frappe.core.page.permission_manager.permission_manager."
_ENTRY_DOCTYPES = tuple(sorted({row[0] for rows in ENTRY_ROLE_PERMISSIONS.values() for row in rows}))
# 录单场景涉及、也不许开审批流的核心单据。
_NO_WORKFLOW_DOCTYPES = ("Sales Order", "Purchase Order", "Delivery Note", "Purchase Receipt")


def _wanted_columns(ptypes: tuple[str, ...], if_owner: bool) -> dict[str, int]:
    return {**{ptype: int(ptype in ptypes) for ptype in _PTYPES}, "if_owner": int(if_owner)}


def _columns(row: Mapping[str, Any]) -> dict[str, int]:
    return {key: int(row.get(key) or 0) for key in (*_PTYPES, "if_owner")}


async def _permission_rows(erp) -> list[dict]:
    """受影响单据当前生效的权限行：有自定义行就只认自定义行，否则认标准行（和 ERPNext get_valid_perms 同口径）。"""
    fields = json.dumps(["parent", "role", "permlevel", "if_owner", *_PTYPES])
    filters = json.dumps([["parent", "in", list(_ENTRY_DOCTYPES)]])
    custom = await erp.read_method_get("frappe.client.get_list", doctype="Custom DocPerm", fields=fields,
                                       filters=filters, limit_page_length=0)
    standard = await erp.read_method_get("frappe.client.get_list", doctype="DocPerm", parent="DocType",
                                         fields=fields, filters=filters, limit_page_length=0)
    if not isinstance(custom, list) or not isinstance(standard, list):
        raise OpeningRefused("读不到单据权限表，请用系统管理员本人登录")
    customised = {row["parent"] for row in custom}
    return [*custom, *(row for row in standard if row["parent"] not in customised)]


def _others_snapshot(rows: list[dict], *, cost_only: bool) -> list:
    entry_roles = set() if cost_only else set(ENTRY_ROLE_PERMISSIONS)
    return sorted(
        ([row["parent"], row["role"], int(row.get("permlevel") or 0), sorted(_columns(row).items())]
         for row in rows if row["role"] not in entry_roles),
        key=lambda item: json.dumps(item, ensure_ascii=False),
    )


# 仅保护成本和毛利。成交价、价目表价必须仍在零级，否则录单员保存会被账本清空。
_COST_FIELDS = {
    "Item": ("valuation_rate", "last_purchase_rate", "standard_rate"),
    "Sales Order Item": ("valuation_rate", "gross_profit"),
    "Delivery Note Item": ("incoming_rate",),
}
_COST_PARENTS = ("Item", "Sales Order", "Delivery Note")


async def _cost_setters(erp) -> list[dict]:
    existing = await _rows(erp, "Property Setter", ["name", "doc_type", "field_name", "value", "property_type"],
                           [["doc_type", "in", list(_COST_FIELDS)], ["property", "=", "permlevel"],
                            ["doctype_or_field", "=", "DocField"]])
    changes = []
    for dt, fields in _COST_FIELDS.items():
        for fieldname in fields:
            matches = [r for r in existing if r["doc_type"] == dt and r["field_name"] == fieldname]
            if len(matches) > 1 or (matches and str(matches[0]["value"]) not in ("0", "1")):
                raise OpeningRefused(f"{dt}.{fieldname} 已有冲突的权限级别，请先核对")
            if not matches or str(matches[0]["value"]) != "1" or matches[0]["property_type"] != "Int":
                changes.append({"doc_type": dt, "field_name": fieldname, "name": matches[0]["name"] if matches else None})
    return changes


def _cost_permissions(rows: list[dict], operations: list[dict]) -> list:
    # Frappe 要求同角色先有零级，不能为字段权限扩大整单读取范围。模拟改后的行供保存后逐列比对。
    missing = []
    for dt in _COST_PARENTS:
        for row in rows.copy():
            if row["parent"] == dt and int(row["permlevel"] or 0) == 1 and cost_restricted_role(row["role"]):
                operations.append({"doctype": dt, "role": row["role"], "permlevel": 1, "action": "remove",
                                   "if_owner": _columns(row)["if_owner"]})
                rows.remove(row)
        for role in COST_ROLES:
            mine = [r for r in rows if r["parent"] == dt and r["role"] == role]
            base = [r for r in mine if not int(r["permlevel"] or 0)]
            if not base:
                missing.append([dt, role])
                continue
            grants = [r for r in mine if int(r["permlevel"] or 0) == 1 and not _columns(r)["if_owner"]]
            if len(grants) > 1:
                raise OpeningRefused(f"{dt} 上「{role}」一级权限重复，请先核对")
            if not grants:
                row = dict(parent=dt, role=role, permlevel=1, **_wanted_columns(("read", "export"), False))
                rows.append(row)
            else:
                row = grants[0]
            wanted = {"read": 1, "write": int(any(_columns(r)["write"] and not _columns(r)["if_owner"] for r in base))}
            if not grants:
                wanted["export"] = 0
            changes = {k: str(v) for k, v in wanted.items() if _columns(row)[k] != v}
            if changes or not grants:
                operations.append({"doctype": dt, "role": role, "permlevel": 1,
                                   "action": "update" if grants else "add", "changes": changes})
                row.update(changes)
    return missing


async def _active_workflow_conflicts(erp) -> list[str]:
    workflows = await erp.read_method_get(
        "frappe.client.get_list", doctype="Workflow", fields=json.dumps(["name", "document_type"]),
        filters=json.dumps([["document_type", "in", list(_NO_WORKFLOW_DOCTYPES)], ["is_active", "=", 1]]),
        limit_page_length=0)
    conflicts: list[str] = []
    for flow in workflows if isinstance(workflows, list) else []:
        dt = str(flow.get("document_type") or "")
        flow_name = str(flow.get("name") or "")
        conflicts.append(
            f"「{document_label(dt)}」当前启用了活动审批流「{flow_name}」，与简化录单岗位（员工存草稿、主管审单提交）冲突；"
            "请在底层管理后台停用这四类核心单据（销售订单、采购订单、销售发货单、采购收货单）的活动审批流后再启用录单岗位"
            "（其他单据审批流不受影响；若确需订单多级审批，请停用简化录单岗并改走标准后台角色）。"
        )
    return conflicts


async def entry_roles_preview(erp, *, cost_only: bool = False) -> dict:
    """要开的录单角色、模板和逐行权限改动；有审批流或重复行就不放行。只读。"""
    rows = await _permission_rows(erp)
    operations: list[dict] = []
    setters = await _cost_setters(erp)
    missing = _cost_permissions(rows, operations)
    existing_roles = {row["name"] for row in await _rows(erp, "Role", ["name"], [["name", "in", list(ENTRY_ROLE_PERMISSIONS)]])}
    workflow_conflicts = await _active_workflow_conflicts(erp) if (not cost_only or existing_roles) else []
    preview = {
        "cost_only": cost_only,
        "cost_setters": setters,
        "missing_base_permissions": missing,
        "operations": operations,
        "others_digest": _digest(_others_snapshot(rows, cost_only=cost_only)),
        "workflow_conflicts": workflow_conflicts,
    }
    # 已有站点可以只收紧字段。不开新岗位，不碰任何零级权限，回读时连录单角色也逐行核对。
    if cost_only:
        return {**preview, "status": "ready" if operations or setters else "already_done",
                "roles_to_create": [], "profiles_to_create": [], "blockers": []}
    blockers: list[str] = list(workflow_conflicts)
    existing_profiles = {row["name"] for row in await _rows(erp, "Role Profile", ["name"],
                                                             [["name", "in", list(ENTRY_ROLE_PROFILES)]])}
    for role, grants in ENTRY_ROLE_PERMISSIONS.items():
        for doctype, ptypes, if_owner in grants:
            mine = [row for row in rows if row["parent"] == doctype and row["role"] == role
                    and int(row.get("permlevel") or 0) == 0]
            wanted = _wanted_columns(ptypes, if_owner)
            if len(mine) > 1:
                blockers.append(f"{doctype} 上「{role}」已有 {len(mine)} 行权限，请在权限管理里核对后只留一行")
                continue
            current = _columns(mine[0]) if mine else {**_wanted_columns(("read", "export"), False)}
            changes = {key: str(value) for key, value in wanted.items() if current.get(key) != value}
            if mine and not changes:
                continue
            operations.append({"doctype": doctype, "role": role, "action": "update" if mine else "add",
                               "changes": changes})
    return {
        **preview,
        "status": "blocked" if blockers else "ready" if operations or setters or len(existing_roles) < len(ENTRY_ROLE_PERMISSIONS)
        or len(existing_profiles) < len(ENTRY_ROLE_PROFILES) else "already_done",
        "blockers": blockers,
        "roles_to_create": [role for role in ENTRY_ROLE_PERMISSIONS if role not in existing_roles],
        "profiles_to_create": [name for name in ENTRY_ROLE_PROFILES if name not in existing_profiles],
    }


async def entry_roles_apply(erp, preview: dict) -> dict:
    """按预览开通，开完逐行回读。回读不一致就报“结果待核”和哪几行，不再往下改。"""
    if preview["status"] == "blocked":
        raise OpeningRefused("；".join(preview["blockers"]))
    if preview["status"] == "already_done":
        return {"status": "already_done", "problems": []}
    for role in preview["roles_to_create"]:
        # 录单员要能登录我们的页面（拿防伪令牌靠后台会话），角色保留后台访问。
        await erp.insert("Role", {"role_name": role, "desk_access": 1})
    for name in preview["profiles_to_create"]:
        await erp.insert("Role Profile", {"role_profile": name, "roles": [{"role": ENTRY_ROLE_PROFILES[name]}]})
    for op in preview["operations"]:
        level = op.get("permlevel", 0)
        if op["action"] == "remove":
            await erp.call(_PERM_METHOD + "remove", doctype=op["doctype"], role=op["role"],
                           permlevel=level, if_owner=op["if_owner"])
            continue
        if op["action"] == "add":
            await erp.call(_PERM_METHOD + "add", parent=op["doctype"], role=op["role"], permlevel=level)
        if_owner = op["changes"].get("if_owner", "1" if any(
            dt == op["doctype"] and owner for dt, _p, owner in ENTRY_ROLE_PERMISSIONS.get(op["role"], ())) else "0")
        # 先开后关（官方每改一栏就校验“至少留一项基本权限”，价目表要先开“可选”再关“读”），最后设只看本人
        # （官方设只看本人时顺手关报表）。
        for ptype, value in sorted(op["changes"].items(), key=lambda item: (item[0] == "if_owner", item[1] == "0")):
            await erp.call(_PERM_METHOD + "update", doctype=op["doctype"], role=op["role"], permlevel=level,
                           ptype=ptype, value=value, if_owner=if_owner)
    for change in preview["cost_setters"]:
        values = {"value": "1", "property_type": "Int"}
        if change["name"]:
            await erp.update("Property Setter", change["name"], values)
        else:
            await erp.insert("Property Setter", {**values, "doctype_or_field": "DocField", "property": "permlevel",
                                                 "doc_type": change["doc_type"], "field_name": change["field_name"]})
    after = await _permission_rows(erp)
    problems: list[str] = []
    if await _cost_setters(erp):
        problems.append("成本和毛利字段的权限级别未全部生效")
    if any(r["parent"] in _COST_PARENTS and int(r["permlevel"] or 0) == 1 and cost_restricted_role(r["role"])
           for r in after):
        problems.append("录单或只读角色仍有成本字段权限")
    if _digest(_others_snapshot(after, cost_only=preview["cost_only"])) != preview["others_digest"]:
        problems.append("开通后其他角色在录入相关单据上的权限和预览不一致，请在权限管理里逐行核对")
    for role, grants in (() if preview["cost_only"] else ENTRY_ROLE_PERMISSIONS.items()):
        for doctype, ptypes, if_owner in grants:
            mine = [row for row in after if row["parent"] == doctype and row["role"] == role
                    and int(row.get("permlevel") or 0) == 0]
            if len(mine) != 1:
                problems.append(f"{doctype} 上「{role}」应恰好 1 行，实际 {len(mine)} 行")
            elif _columns(mine[0]) != _wanted_columns(ptypes, if_owner):
                problems.append(f"{doctype} 上「{role}」的权限和预期不一致")
    return {"status": "done" if not problems else "needs_review", "problems": problems,
            "checked_doctypes": list(_ENTRY_DOCTYPES)}
