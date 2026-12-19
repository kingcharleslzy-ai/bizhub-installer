"""统一更正入口的通用数据集 ``erpnext.document``：ERPNext 里任意单据改栏位、作废重做（作废＋修订）、作废，
不再按单据类型逐个登记能改的栏。

为什么有这一份（所有者 12-07 原话）：「所以说值班台并没有所有的权限 ，就算不改程序 只改erpnext 里数据的权限都没有吗？
为什么不把这种权限全部放开给值班台？？  非要碰到事情一点一点补吗？」；同意“只守三条底线”的做法后：「好的 就这样做」。
值班台账号在 ERPNext 里本来就是全套权限（owner-decisions 第十二节），卡的是统一更正入口只认逐个登记的数据集，
12-07 一天 77 次交开发大半是“入口不够”。所以这里按 ERPNext 自带的单据定义现查栏位，只守三条底线：

1. 改前备份：原单整份（含明细）存成私有附件挂在原单上；已提交的单另有作废的原单原样留着。
2. 改完回读：扩展包执行器同一事务里逐栏回读、已提交的单再核本单总账借贷平（``verify``），对不上整个请求回滚，
   什么都不留；只预览时一样跑，预览就看得到。入口写后再按本数据集回读一遍。
3. 留记录：原单（和修订出的新单）时间线各记一句“【通用更正】谁（依据）：改了哪几栏”，ERPNext 评论列表搜
   “通用更正”就是全部记录。

守的边界只有：账号、角色、权限、系统设置这类（下面 ``_DENIED_MODULES``）按原规矩要所有者在运维会话亲口说，这里不改；
单例设置不在这里改；值班任务板自己的待办由它自己的入口办。有专门数据集的单据（收款、销售单等）专门那份联动更全，照旧优先。

- 行号：``单据类型:单号``；作废＋修订过的原单号顺 ERPNext 修订链认到现单（明细行优先按稳定行身份匹配）。
- 补丁：``fields`` = {表头栏: 新值}；``rows`` = [{"row": 原单明细行号, 栏: 新值}]（各子表的行号都唯一，不用写哪张子表）。
  补明细行：``{"row": "+子表栏#序号", 栏: 值}``（草稿、非提交单、已提交可改子表、已提交单作废修订和双边订单均支持）。
  删明细行：``{"row": 原单明细行号, "_delete": true}``（``expected_original`` 须带该行关键原值防误删）。
- 已提交的单：提交后允许修改的栏原地保存；销售/采购订单仅改明细自动走原生 ``update_child_qty_rate``；收付款单仅改 ``references``
  自动走原生无损 ``unreconcile + reconcile``；其余走原生作废＋修订（新单 ``amended_from`` 指回原单，原批次包同事务自动克隆）。
- 没提交的单（非提交单、草稿）：原单原生保存；可提交草稿单传 ``docstatus=1`` 走原生 ``submit()``。
- ``void``：已提交的单原生作废；草稿单严禁物理删除，仅存改前快照、在备注/说明栏（若有）与时间线标明“【已弃用】”留痕（所有者 12-10 拍板）。
- ``rename_to`` / ``merge_into``：ERPNext 自带改名、合并（``frappe.rename_doc``），全站指向它的链接栏一次改掉；单独提一次，
  只认单据自己打开了改名（``allow_rename``）的，批次、货品不合并（#4590）。
- ``files``：给单挂上站上已有的文件、解绑挂着的（不删文件记录和原件）；单独提一次（#4596）。
- 新建带 ``from``：ERPNext 自带“从来源单生成”（订单开发货单、开票、退货、收付款等）出底稿再改；
  ``offset``：往来对冲（收付款、日记账、红字票冲发票）；``split_batch``：拆批次；
  ``steps``：几张单按顺序一次办，同一事务，任一步不成整笔撤回（#4596）。
- ``status``：ERPNext v16 全部 6 类单据（销售订单、发货单、采购订单、采购收货单、委外订单、物料需求单）原生“关闭／重新打开”（``Closed`` / ``Open``）。
- 新建：``{"doctype": 单据类型, "fields": {表头栏: 值}, "tables": {子表栏: [{栏: 值}]}, "submit": true|false}``（默认 ``submit=true`` 建完即提，
  显式 ``submit=false`` 留草稿）。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from contextvars import ContextVar
from datetime import datetime
from typing import Any, Mapping

from backend.kernel.runtime.public import is_preview_only
from backend.schemas.source_trace import BusinessEditImpactOut
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec

from .erpnext_client import (
    ErpClient,
    LedgerError,
    current_amendment,
    current_amendment_lines,
    document_label,
    fresh_key,
    native_revision_copy,
    prior_name_target,
)
from .native_document_datasets import plain_refusal

DATASET_KEY = "erpnext.document"
_ROW = "row"
_DELETE = "_delete"
_MARK = "【通用更正】"
_DEPRECATED_MARK = "【已弃用】"
# 草稿弃用时同步的状态值：单据有状态栏且选项里有它才写（生产轮次等），不认单据名（#4589）。
_DEPRECATED_STATUS = "已弃用"
# 补明细行：rows 里行号写“+子表栏#序号”（如 +items#1），补在这张子表现有行后面（草稿/非提交单/提交后可改子表/修订/双边订单均支持）。
_APPEND = "+"
# 高危禁区硬黑名单：账号、角色、权限、自定义栏位与脚本、工作流、桌面、邮件配置、网站等按规矩不在通用单据壳裸开。
_DENIED_MODULES = frozenset({"Core", "Custom", "Integrations", "Desk", "Workflow", "Email", "Website"})
# 公司财务锁账/默认科目、账本底层流水、会计期间与科目表、值班待办与日志、邮件账户：一律硬拦，绝不在日常单据通用壳修改或新建。
_DENIED_DOCTYPES = frozenset({
    "Company", "ToDo", "Email Account", "Email Domain",
    "GL Entry", "Stock Ledger Entry", "Payment Ledger Entry",
    "Account", "Fiscal Year", "Accounting Period", "Currency Exchange",
    "Version", "Access Log", "Activity Log",
    # 重算库存估值：ERPNext 补旧单时自己生成；人工随手新建会全库重排成本，属底层流水（#4596，所有者 12-17 批收口）。
    "Repost Item Valuation",
})
# 显式受控例外：Notification 属 Email 模块，仅允许修改启停与提前天数（严禁改条件表达式/脚本/收件人，禁新建/作废）；
# Note 属 Desk 模块，放行普通便笺/办公日报，硬拦内部加密配置笔记（public==0 且 bizhub_source_key 以 bizhub: 开头）。
_ALLOWED_MODULE_EXCEPTIONS = frozenset({"Notification", "Note"})
_NOTIFICATION_ALLOWED_FIELDS = frozenset({"enabled", "days_in_advance"})
# 系统栏：单号、状态、修订链、建单人和时间、来源键（重放靠它认同一笔）不由人改。
_SYSTEM_FIELDS = frozenset({
    "name", "owner", "creation", "modified", "modified_by", "docstatus", "idx", "amended_from", "parent",
    "parentfield", "parenttype", "doctype", "naming_series", "bizhub_source_key",
})
_NO_DATA = frozenset({
    "Section Break", "Column Break", "Tab Break", "HTML", "Button", "Fold", "Heading", "Image", "Table",
    "Table MultiSelect",
})
_INT_TYPES = frozenset({"Int", "Check"})
_FLOAT_TYPES = frozenset({"Float", "Currency", "Percent"})
# 预演和落账在同一请求内完成，确认时重做预演，进程之间不共享上次确认。
_PREVIEW_SCHEMA: ContextVar[tuple[str, str, str] | None] = ContextVar("erpnext_preview_schema", default=None)
# ERPNext 锁账（会计设置“冻结日期”）拦下改旧单的原话：改冻结日期前的旧收付款单时即触发此报错。
_LOCKED = re.compile(r"You are not authorized to add or update entries before ([0-9]{4}-[0-9]{2}-[0-9]{2})")
# ERPNext v16 全部 6 类可原生关闭/停止与重开单据（及其在 ERPNext 里的关闭态状态名）。
_CLOSABLE_CLOSED_STATUS: dict[str, str] = {
    "Sales Order": "Closed",
    "Delivery Note": "Closed",
    "Purchase Order": "Closed",
    "Purchase Receipt": "Closed",
    "Subcontracting Order": "Closed",
    "Material Request": "Stopped",
}
_CLOSABLE = frozenset(_CLOSABLE_CLOSED_STATUS)
_STATUS = "status"
_DOCSTATUS = "docstatus"
# 改名、合并（ERPNext 自带 rename_doc）：补丁只写这一栏；投影里这两栏就是现在的单号，回读按新单号比。
_RENAME_TO = "rename_to"
_MERGE_INTO = "merge_into"
# 不合并：批次合并会把两个批次的进出和估值混在一起；货品合并要后台重算库存（ERPNext item.py 合并后提示要等几小时），
# 都不在值班更正里做（#4590 只读盘点 ③）。
_NO_MERGE_DOCTYPES = frozenset({"Batch", "Item"})
# ERPNext 自带能力的薄壳（#4596，所有者 12-17「全部一起接」，盘点 A.3 第 11、13、18、19、22 项）：
_FROM = "from"  # 新建时走官方“从来源单生成”，补丁写 {"doctype": 来源单据类型, "name": 来源单号}
_FILES = "files"  # 挂上、解绑站上已有的文件，[{file_url[, _delete: true]}]
_OFFSET = "offset"  # 往来对冲 {"voucher": "单据类型:单号", "invoice": "单据类型:单号", "amount": 数}
_SPLIT = "split_batch"  # 拆批次 {"batch", "warehouse", "qty", "new_batch_id"}
_STEPS = "steps"  # 几张单按顺序一次办 [{"row_key", "patch" | "void": true}]；不写 row_key 的步是新建、对冲、拆批
# 不落在一张单上的请求：执行器同一事务逐项回读（每步 verify、对冲守恒、拆批守恒），对不上整笔撤回；入口回读照提交的回显。
_OPERATIONS = frozenset({_STEPS, _OFFSET, _SPLIT})
# 一次最多几步：防一次请求失控批量改账（ERPNext 的 cancel_all_linked_docs 这种“连带全部作废”不开放，盘点 ④）。
_MAX_STEPS = 6
_EDIT_KEYS = frozenset({"fields", "rows", _STATUS, _DOCSTATUS, _RENAME_TO, _MERGE_INTO, _FILES})
_CREATE_KEYS = frozenset({"doctype", "fields", "tables", "submit", _FROM, _OFFSET, _SPLIT})
# 已提交销售/采购订单走原生 update_child_qty_rate（不作废更新明细）允许修改的栏位。
_ORDER_UPDATE_FIELDS: dict[str, frozenset[str]] = {
    "Sales Order": frozenset({"qty", "rate", "delivery_date", "uom", "conversion_factor", "description"}),
    "Purchase Order": frozenset({"qty", "rate", "schedule_date", "uom", "conversion_factor", "description"}),
}
_ORDER_APPEND_EXTRA = frozenset({"item_code", "warehouse", "fg_item", "fg_item_qty"})
_RECONCILABLE_REF_DOCTYPES = frozenset({"Sales Invoice", "Purchase Invoice", "Sales Order", "Purchase Order"})
_STABLE_ROW_KEYS = ("bizhub_line_key", "dn_detail", "so_detail", "po_detail", "pr_detail")
# 这次请求里新建的单（行号 → 新建时给的栏）：写后回读只比给了的栏（ERPNext 会补默认值、带出栏）；
# 只预览时单已随预览回滚，回读用执行器同一事务 verify 核过的这份（和日记账调整凭证同一做法）。
_CREATED: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("erpnext_document_created", default=None)
# 原地写（草稿补行、订单 update_child_qty_rate 补行、收付款无损对账换新行号）后记录的“请求行号 → 实际行号”映射，供回读核对。
_WRITTEN_ROW_MAP: ContextVar[dict[tuple[str, str], dict[str, str]] | None] = ContextVar("erpnext_document_written_rows", default=None)
# 并发重复确认同一新建请求时，按 (doctype, key) 串行化写入，避免两次判重同时查空而各建一张单。
_CREATE_LOCKS: dict[tuple[str, str], asyncio.Lock] = {}


def _append_slot(key: str) -> tuple[str, int]:
    table, _sep, number = key[len(_APPEND):].partition("#")
    if not table.strip() or not number.strip().isdigit() or int(number) < 1:
        raise BusinessEditError(f"补的明细行号 {key} 写成 +子表栏#序号（如 +items#1）", code="field_not_allowed")
    return table.strip(), int(number)


def _split(ref: Any) -> tuple[str, str]:
    text = str(ref or "").strip()
    if text.startswith(f"{DATASET_KEY}:"):
        text = text[len(DATASET_KEY) + 1:]
    doctype, _, name = text.partition(":")
    doctype, name = doctype.strip(), name.strip()
    if not doctype or not name:
        raise BusinessEditError("行号写成“单据类型:单号”，如 Payment Entry:ACC-PAY-YYYY-NNNNN", code="invalid_row_key")
    return doctype, name


async def _meta(erp: ErpClient, doctype: str) -> dict[str, Any]:
    # 只缓存这次办理的父子表快照。每次预览、确认重新取一包，避免后台改栏后沿用进程旧值。
    try:
        main, *children = await erp.doctype_meta_bundle(doctype)
    except LedgerError as exc:
        raise BusinessEditError(f"ERPNext 里没有“{doctype}”这种单据：{exc}", code="doctype_unknown") from exc
    return {**main, "_children": {child["name"]: child for child in children}}


async def _child_meta(erp: ErpClient, meta: dict[str, Any], name: str) -> dict[str, Any]:
    if name not in meta["_children"]:
        meta["_children"][name] = await _meta(erp, name)
    return meta["_children"][name]


def _schema_digest(meta: dict[str, Any]) -> str:
    # 负责方预览摘要包含 impact.code，字段属性变化即要求重新预览，不重试写入。
    fields = {m["name"]: m["fields"] for m in [meta, *meta["_children"].values()]}
    return hashlib.sha256(json.dumps(fields, sort_keys=True, default=str).encode()).hexdigest()[:24]


def _allowed(meta: Mapping[str, Any], *, creating: bool = False) -> None:
    doctype = str(meta.get("name") or "")
    if int(meta.get("issingle") or 0):
        raise BusinessEditError(f"{doctype} 是系统设置（单例），不在通用更正里改", code="doctype_denied")
    if int(meta.get("istable") or 0):
        raise BusinessEditError(f"{doctype} 是明细表，按它所在的单据改（rows 写明细行号）", code="doctype_denied")
    if doctype in _DENIED_DOCTYPES:
        raise BusinessEditError(f"{doctype} 属公司财务配置、底层账本流水、日志或值班待办，不在通用更正里改", code="doctype_denied")
    if str(meta.get("module") or "") in _DENIED_MODULES and doctype not in _ALLOWED_MODULE_EXCEPTIONS:
        raise BusinessEditError(f"{doctype} 属账号、权限、工作流、系统配置或高危模块，不在通用更正里改", code="doctype_denied")
    if creating and doctype == "Notification":
        raise BusinessEditError("提醒规则（Notification）不在通用更正里新建，只允许修改启用开关和提前天数", code="doctype_denied")


def _check_doc_allowed(doctype: str, doc: Mapping[str, Any]) -> None:
    """单据实例级安全边界：硬拦内部加密配置笔记（public==0 且 bizhub_source_key 以 bizhub: 开头）。"""
    if doctype == "Note" and not int(doc.get("public") or 0) and str(doc.get("bizhub_source_key") or "").startswith("bizhub:"):
        raise BusinessEditError("内部加密配置便笺不在通用更正里修改，请走对应配置入口", code="doctype_denied")


def _fields(meta: Mapping[str, Any]) -> dict[str, dict[str, Any]]:
    return {str(field.get("fieldname")): field for field in meta.get("fields") or () if field.get("fieldname")}


def _tables(meta: Mapping[str, Any]) -> dict[str, str]:
    return {name: str(field.get("options") or "") for name, field in _fields(meta).items()
            if field.get("fieldtype") in {"Table", "Table MultiSelect"}}


def _coerce(doctype: str, meta: Mapping[str, Any], key: str, value: Any, *, creating: bool = False) -> Any:
    """按 ERPNext 自带的栏定义查这栏能不能改、把值写成它的样子。``creating``：新建时只读栏也能填——
    有些只读栏原生是网页表单脚本代填的（如会计维度过滤明细行的“会计维度”），后台新建得自己给；
    ERPNext 保存时自己重算的，同一事务的 verify 会照实报“要 X 存成 Y”、整笔撤回。"""

    field = _fields(meta).get(key)
    if field is None or key in _SYSTEM_FIELDS:
        raise BusinessEditError(f"{document_label(doctype)}没有能改的“{key}”栏", code="field_not_allowed")
    label = field.get("label") or key
    kind = str(field.get("fieldtype") or "")
    if kind in _NO_DATA:
        raise BusinessEditError(f"{label}（{key}）不是能填值的栏" + (
            ("，明细写 tables" if creating else "，明细改 rows") if "Table" in kind else ""), code="field_not_allowed")
    if int(field.get("is_virtual") or 0) or (int(field.get("read_only") or 0) and not creating):
        raise BusinessEditError(f"{label}（{key}）是 ERPNext 自己算或带出来的，改它的来源栏", code="field_not_allowed")
    if value is None or value == "":
        return None
    try:
        if kind in _INT_TYPES:
            if isinstance(value, bool) or str(value).strip().lower() in {"true", "false"}:
                return 1 if str(value).strip().lower() in {"1", "true"} else 0
            number = float(str(value).strip())
            if number != int(number):
                raise ValueError(value)
            return int(number)
        if kind in _FLOAT_TYPES:
            return float(str(value).strip())
        if kind == "Date":
            return datetime.fromisoformat(str(value).strip()[:10]).date().isoformat()
        if kind == "Datetime":
            return datetime.fromisoformat(str(value).strip().replace(" ", "T")).strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        raise BusinessEditError(f"{label}（{key}）的值“{value}”不是有效的{kind}", code="invalid_value") from None
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) if isinstance(value, (list, dict)) else str(value)


def _same(current: Any, wanted: Any) -> bool:
    if current in (None, "") or wanted in (None, ""):
        return current in (None, "") and wanted in (None, "")
    try:
        return float(str(current).strip()) == float(str(wanted).strip())
    except ValueError:
        return str(current).strip() == str(wanted).strip()


def _shown(value: Any) -> Any:
    return "空" if value in (None, "") else value


def _child_rows(doc: Mapping[str, Any], tables: Mapping[str, str]):
    for table in tables:
        for index, row in enumerate(doc.get(table) or ()):
            if isinstance(row, Mapping):
                yield table, index, row


def _project(doc: Mapping[str, Any], tables: Mapping[str, str]) -> dict[str, Any]:
    """统一入口看到的样子：表头栏（不含明细、系统栏和空栏）和全部明细行（行号、所在子表、第几行、各栏）。"""

    def plain(row: Mapping[str, Any], skip: frozenset[str]) -> dict[str, Any]:
        return {key: value for key, value in row.items()
                if key not in skip and not str(key).startswith("_") and value not in (None, "")}

    header_skip = _SYSTEM_FIELDS | frozenset(tables)
    closed_val = _CLOSABLE_CLOSED_STATUS.get(str(doc.get("doctype") or ""))
    closable = {_STATUS: "Closed" if doc.get("status") == closed_val else "Open"} if closed_val else {}
    return {
        "doctype": doc.get("doctype"),
        "docstatus": int(doc.get("docstatus") or 0),
        _RENAME_TO: doc.get("name"),
        _MERGE_INTO: doc.get("name"),
        **closable,
        "fields": plain(doc, header_skip),
        "rows": [{_ROW: row.get("name"), "table": table, "idx": index + 1, **plain(row, _SYSTEM_FIELDS)}
                 for table, index, row in _child_rows(doc, tables)],
    }


async def _load(erp: ErpClient, doctype: str, name: str) -> dict[str, Any] | None:
    rows = await erp.list(doctype, fields=["name"], filters=[["name", "=", name]], live=True)
    return await erp.get(doctype, name, live=True) if rows else None


class ErpDocumentReader:
    header_model = None
    table = DATASET_KEY
    external_ledger = True

    def field_kind(self, name: str) -> str:
        return "text"

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        doctype, name = _split(ref)
        given = (_CREATED.get() or {}).get(f"{doctype}:{name}")
        if given is not None and (is_preview_only() or _OPERATIONS & set(given)):
            return json.loads(json.dumps(given))
        erp = ErpClient.from_settings()
        try:
            meta = await _meta(erp, doctype)
            doc = await _load(erp, doctype, name)
            if doc is None or int(doc.get("docstatus") or 0) == 2:
                return None
            if given is not None:
                return _project_created(doc, given)
            return {**_project(doc, _tables(meta)), _FILES: await _attached(erp, doctype, name)}
        finally:
            await erp.close()


def _project_created(doc: Mapping[str, Any], given: Mapping[str, Any]) -> dict[str, Any]:
    """刚新建的单只拿新建时给了的栏回读（形状同新建内容）。从来源单生成的，明细按来源行号认回那一行
    （官方映射把来源行号写进 so_detail、dn_detail 这类栏），去掉的行回读成“已去掉”；是否挂着来源单由执行器同一事务核过。"""

    def pick(row: Mapping[str, Any], wanted: Mapping[str, Any]) -> dict[str, Any]:
        return {key: row.get(key) for key in wanted}

    def mapped(saved: list[Mapping[str, Any]], wanted: Mapping[str, Any]) -> dict[str, Any]:
        line = wanted.get(_ROW)
        found = next((row for row in saved if line in row.values()), None)
        if _is_delete_flag(wanted.get(_DELETE)):
            return {_ROW: line, _DELETE: 1 if found is None else 0}
        return {} if found is None else {_ROW: line, **pick(found, {k: v for k, v in wanted.items() if k != _ROW})}

    tables = {}
    for table, rows in (given.get("tables") or {}).items():
        saved = [row for row in doc.get(table) or () if isinstance(row, Mapping)]
        tables[table] = ([mapped(saved, row) for row in rows] if _FROM in given else
                         [pick(saved[index], row) if index < len(saved) else {} for index, row in enumerate(rows)])
    out: dict[str, Any] = {"doctype": doc.get("doctype"), "fields": pick(doc, given.get("fields") or {}),
                           **({"tables": tables} if tables else {}), **({_FROM: given[_FROM]} if _FROM in given else {})}
    if "submit" in given:
        out["submit"] = bool(given["submit"])
    return out


async def _attached(erp: ErpClient, doctype: str, name: str) -> list[dict[str, Any]]:
    """这张单现挂着的附件（按文件地址认，同一原件挂几张单地址一样）。"""
    rows = await erp.list("File", fields=["file_url", "file_name"], live=True,
                          filters=[["attached_to_doctype", "=", doctype], ["attached_to_name", "=", name]])
    return sorted(({"file_url": row.get("file_url"), "file_name": row.get("file_name")} for row in rows
                   if row.get("file_url")), key=lambda row: str(row["file_url"]))


def normalize_fields(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, dict) or not value or not all(isinstance(key, str) and key.strip() for key in value):
        raise BusinessEditError("fields 写成 {栏名: 新值}（栏名照 ERPNext 原单）")
    return {key.strip(): (1 if item is True else 0 if item is False else item) for key, item in value.items()}


def normalize_tables(value: Any) -> dict[str, list[dict[str, Any]]]:
    """新建时的明细：{子表栏: [{栏: 值}, …]}（子表栏名照 ERPNext 单据定义，如会计维度过滤的 accounts、dimensions）。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, dict) or not value or not all(
            isinstance(table, str) and table.strip() and isinstance(rows, list) and rows
            and all(isinstance(row, dict) and row for row in rows) for table, rows in value.items()):
        raise BusinessEditError("tables 写成 {子表栏名: [{栏名: 值}, …]}（子表栏名照 ERPNext 单据定义）")
    return {table.strip(): [{str(key).strip(): (1 if item is True else 0 if item is False else item)
                             for key, item in row.items()} for row in rows] for table, rows in value.items()}


def _is_delete_flag(value: Any) -> bool:
    return value is True or (isinstance(value, (int, float)) and value == 1) or str(value or "").strip().lower() in {"true", "1"}


def normalize_rows(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            value = None
    if not isinstance(value, list) or not value or not all(
            isinstance(row, dict) and isinstance(row.get(_ROW), str) and row[_ROW].strip() for row in value):
        raise BusinessEditError("rows 写成清单：每行原单明细行号 row 和要改的栏（删行写 _delete: true）")
    rows = []
    for row in value:
        line = row[_ROW].strip()
        if _DELETE in row and _is_delete_flag(row[_DELETE]):
            if line.startswith(_APPEND):
                raise BusinessEditError(f"补加行 {line} 不能同时标 _delete", code="field_not_allowed")
            extras = [key for key in row if key not in {_ROW, _DELETE, "table", "idx"}]
            if extras:
                raise BusinessEditError(f"删明细行 {line} 只写 row 和 _delete: true，不和其他栏一起改", code="field_not_allowed")
            rows.append({_ROW: line, _DELETE: True})
            continue
        fields = {key: (1 if item is True else 0 if item is False else item)
                  for key, item in row.items() if key not in {_ROW, _DELETE, "table", "idx"}}
        if not fields:
            raise BusinessEditError(f"明细行 {row[_ROW]} 没写要改的栏")
        rows.append({_ROW: line, **fields})
    if len({row[_ROW] for row in rows}) != len(rows):
        raise BusinessEditError("同一明细行只列一次")
    return rows


def _json(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _text(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def normalize_from(value: Any) -> dict[str, str]:
    value = _json(value)
    if not isinstance(value, dict) or set(value) != {"doctype", "name"} or not all(_text(item) for item in value.values()):
        raise BusinessEditError('from 写成 {"doctype": 来源单据类型, "name": 来源单号}', code="invalid_value")
    return {"doctype": _text(value["doctype"]), "name": _text(value["name"])}


def normalize_files(value: Any) -> list[dict[str, Any]]:
    value = _json(value)
    if not isinstance(value, list) or not value or not all(isinstance(row, dict) and _text(row.get("file_url")) for row in value):
        raise BusinessEditError("files 写成 [{file_url: 站上已有文件的地址}]，解绑的那份加 _delete: true", code="invalid_value")
    rows = [{"file_url": _text(row["file_url"]), **({_DELETE: True} if _is_delete_flag(row.get(_DELETE)) else {})}
            for row in value]
    if len({row["file_url"] for row in rows}) != len(rows):
        raise BusinessEditError("同一份文件只列一次", code="invalid_value")
    return rows


def _amount(value: Any, label: str) -> float:
    try:
        number = round(float(value), 6)
    except (TypeError, ValueError):
        number = 0
    if not number > 0:
        raise BusinessEditError(f"{label}要写正数", code="invalid_value")
    return number


def normalize_offset(value: Any) -> dict[str, Any]:
    value = _json(value)
    if not isinstance(value, dict) or set(value) != {"voucher", "invoice", "amount"}:
        raise BusinessEditError('offset 写成 {"voucher": "冲账单 单据类型:单号", "invoice": "发票 单据类型:单号", "amount": 金额}',
                                code="invalid_value")
    out = {"voucher": ":".join(_split(value["voucher"])), "invoice": ":".join(_split(value["invoice"]))}
    return {**out, "amount": round(_amount(value["amount"], "对冲金额"), 2)}


def normalize_split(value: Any) -> dict[str, Any]:
    value = _json(value)
    keys = ("batch", "warehouse", "new_batch_id")
    if not isinstance(value, dict) or set(value) != {*keys, "qty"} or not all(_text(value[key]) for key in keys):
        raise BusinessEditError('split_batch 写成 {"batch": 原批次, "warehouse": 仓库, "qty": 拆出数量, "new_batch_id": 新批号}',
                                code="invalid_value")
    return {**{key: _text(value[key]) for key in keys}, "qty": _amount(value["qty"], "拆出数量")}


_STEP_NORMALIZERS = {"fields": normalize_fields, "rows": normalize_rows, "tables": normalize_tables, _FILES: normalize_files,
                     _FROM: normalize_from, _OFFSET: normalize_offset, _SPLIT: normalize_split}


def normalize_steps(value: Any) -> list[dict[str, Any]]:
    """几张单按顺序一次办：[{row_key, patch} | {row_key, void: true} | {patch: 新建、对冲或拆批}]，最多 _MAX_STEPS 步。"""
    value = _json(value)
    if not isinstance(value, list) or not 1 <= len(value) <= _MAX_STEPS:
        raise BusinessEditError(f"steps 写成 1～{_MAX_STEPS} 步的清单（多了分几次办）", code="invalid_value")
    out = []
    for number, step in enumerate(value, 1):
        if not isinstance(step, dict) or not set(step) <= {"row_key", "patch", "void"}:
            raise BusinessEditError(f"第 {number} 步只写 row_key、patch、void", code="invalid_value")
        row_key, void, patch = _text(step.get("row_key")), step.get("void") is True, _json(step.get("patch"))
        if row_key and void == bool(patch) or not row_key and (void or not patch):
            raise BusinessEditError(f"第 {number} 步：改单写 row_key＋patch，作废写 row_key＋void: true；"
                                    "新建、对冲、拆批不写 row_key、只写 patch", code="invalid_value")
        if patch:
            allowed = _EDIT_KEYS if row_key else _CREATE_KEYS
            if not isinstance(patch, dict) or not set(patch) <= allowed:
                raise BusinessEditError(f"第 {number} 步的 patch 只能写 {'、'.join(sorted(allowed))}", code="field_not_allowed")
            patch = {key: _STEP_NORMALIZERS[key](item) if key in _STEP_NORMALIZERS else
                     int(item) if key == _DOCSTATUS else _is_delete_flag(item) if key == "submit" else _text(item)
                     for key, item in patch.items()}
        out.append({"row_key": row_key, "patch": patch} if row_key and patch else
                   {"row_key": row_key, "void": True} if row_key else {"patch": patch})
    return out


async def _current(erp: ErpClient, ref: Any) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, str]]:
    doctype, name = _split(ref)
    meta = await _meta(erp, doctype)
    _allowed(meta)
    doc = await _load(erp, doctype, name)
    if doc is None or int(doc.get("docstatus") or 0) == 2:
        raise BusinessEditError(f"找不到这张有效的{document_label(doctype)} {name}", code="row_missing")
    _check_doc_allowed(doctype, doc)
    return doctype, meta, doc, _tables(meta)


async def _check_payment_mode_account(erp: ErpClient, doc: Mapping[str, Any], header: Mapping[str, Any]) -> None:
    """收付款单改 mode_of_payment 时检查成对科目 paid_from / paid_to，漏传或错配时给出本站合法候选科目名。"""
    if "mode_of_payment" not in header:
        return
    payment_type = str(header.get("payment_type") or doc.get("payment_type") or "")
    bank_field = {"Receive": "paid_to", "Pay": "paid_from"}.get(payment_type)
    if not bank_field:
        return
    company = str(header.get("company") or doc.get("company") or "")
    new_mop = str(header.get("mode_of_payment") or "")
    mop_accounts: list[str] = []
    mop_type = ""
    if new_mop:
        try:
            mop_doc = await _load(erp, "Mode of Payment", new_mop)
        except LedgerError:
            mop_doc = None
        if mop_doc:
            mop_type = str(mop_doc.get("type") or "")
            mop_accounts = [
                str(row.get("default_account"))
                for row in (mop_doc.get("accounts") or ())
                if row.get("default_account") and (not company or row.get("company") == company)
            ]
    filters: list[Any] = [["is_group", "=", 0], ["disabled", "=", 0], ["account_type", "in", ["Bank", "Cash"]]]
    if company:
        filters.insert(0, ["company", "=", company])
    try:
        account_rows = await erp.list("Account", fields=["name", "account_type"], filters=filters, live=True)
    except LedgerError:
        account_rows = []
    acc_types = {str(row["name"]): str(row.get("account_type") or "") for row in account_rows if row.get("name")}
    field_label = "收款科目（paid_to）" if bank_field == "paid_to" else "付款科目（paid_from）"
    candidates = list(dict.fromkeys([
        *mop_accounts,
        *(name for name, kind in acc_types.items() if not mop_type or mop_type not in {"Cash", "Bank"} or kind == mop_type),
        *acc_types.keys(),
    ]))[:12]
    cand_text = "、".join(candidates) if candidates else "（请先查本站银行/现金科目）"
    if bank_field not in header:
        current_acc = str(doc.get(bank_field) or "")
        mismatch = (bool(mop_accounts) and current_acc not in mop_accounts) or (
            not mop_accounts and mop_type in {"Cash", "Bank"} and current_acc in acc_types and acc_types[current_acc] != mop_type
        )
        if mismatch:
            raise BusinessEditError(
                f"付款方式改为“{new_mop}”时必须同时指定对应的{field_label}（当前为“{current_acc or '空'}”不匹配）；"
                f"本站合法候选科目：{cand_text}",
                code="paired_field_required",
            )
    else:
        wanted_acc = str(header.get(bank_field) or "")
        if acc_types and wanted_acc and wanted_acc not in acc_types and wanted_acc not in mop_accounts:
            raise BusinessEditError(
                f"{field_label}“{wanted_acc}”不是本站有效的银行或现金科目；本站合法候选科目：{cand_text}",
                code="invalid_value",
            )


def _draft_remark_field(meta: Mapping[str, Any]) -> str | None:
    """草稿标已弃用时优先找单据元信息里实际存在且可写的 remarks / description 栏，绝不硬写不存在的栏。"""
    fields = _fields(meta)
    for key in ("remarks", "description"):
        field = fields.get(key)
        if field is None:
            continue
        if str(field.get("fieldtype") or "") in _NO_DATA or int(field.get("read_only") or 0) or int(field.get("is_virtual") or 0):
            continue
        return key
    return None


def _draft_discard_status(meta: Mapping[str, Any]) -> dict[str, str]:
    """草稿弃用时要一并改的状态：状态栏的可选值里有“已弃用”就改成它，否则不动。

    为什么（#4589，203 号炉）：只在备注里标【已弃用】，状态还是在产，按状态取数的列表、统计、匹配仍把这张草稿当在产。"""
    field = _fields(meta).get("status")
    if not field or str(field.get("fieldtype") or "") != "Select":
        return {}
    options = {line.strip() for line in str(field.get("options") or "").splitlines()}
    return {"status": _DEPRECATED_STATUS} if _DEPRECATED_STATUS in options else {}


def _plan_order_items(
    doctype: str,
    doc: Mapping[str, Any],
    row_changes: list[tuple[str, int, Mapping[str, Any], dict[str, Any]]],
    appends: list[tuple[str, int, dict[str, Any]]],
    deletes: list[tuple[str, int, Mapping[str, Any]]],
) -> list[dict[str, Any]] | None:
    """已提交 Sales Order / Purchase Order 仅改 items 且无不可改栏时，构造原生 update_child_qty_rate 明细清单。"""
    allowed_update = _ORDER_UPDATE_FIELDS.get(doctype)
    if not allowed_update:
        return None
    if not (row_changes or appends or deletes):
        return None
    if any(table != "items" for table, *_ in (*row_changes, *appends, *deletes)):
        return None
    if any(not set(values) <= allowed_update for _, _, _, values in row_changes):
        return None
    allowed_append = allowed_update | _ORDER_APPEND_EXTRA
    for _table, _num, values in appends:
        if not values.get("item_code") or values.get("qty") is None or not set(values) <= allowed_append:
            return None
    date_field = "delivery_date" if doctype == "Sales Order" else "schedule_date"
    deleted_names = {str(row.get("name")) for _, _, row in deletes}
    edited_by_name = {str(row.get("name")): values for _, _, row, values in row_changes}
    trans_items: list[dict[str, Any]] = []
    for row in doc.get("items") or ():
        row_name = str(row.get("name") or "")
        if row_name in deleted_names:
            continue
        entry = {
            "docname": row_name,
            "item_code": row.get("item_code"),
            "qty": row.get("qty"),
            "rate": row.get("rate"),
            "uom": row.get("uom"),
            "conversion_factor": row.get("conversion_factor"),
            "description": row.get("description"),
            date_field: str(row.get(date_field) or ""),
            **edited_by_name.get(row_name, {}),
        }
        trans_items.append(entry)
    for _table, _num, values in appends:
        entry = dict(values)
        if date_field not in entry and doc.get(date_field):
            entry[date_field] = str(doc.get(date_field))
        trans_items.append(entry)
    return trans_items


def _plan_payment_reconcile(
    doc: Mapping[str, Any],
    row_changes: list[tuple[str, int, Mapping[str, Any], dict[str, Any]]],
    appends: list[tuple[str, int, dict[str, Any]]],
    deletes: list[tuple[str, int, Mapping[str, Any]]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, tuple[str, str]]] | None:
    """已提交 Payment Entry 仅改 references 核销子表时，路由至无损 unreconcile + reconcile，不作废原收付款单。"""
    if not (row_changes or appends or deletes):
        return None
    if any(table != "references" for table, *_ in (*row_changes, *appends, *deletes)):
        return None
    if any(not set(values) <= {"allocated_amount"} for _, _, _, values in row_changes):
        return None
    for _table, _num, values in appends:
        if (not set(values) <= {"reference_doctype", "reference_name", "allocated_amount"}
                or not values.get("reference_doctype") or not values.get("reference_name")
                or values.get("allocated_amount") is None):
            return None
    before_by_pair: dict[tuple[str, str], float] = {}
    deleted_names = {str(row.get("name")) for _, _, row in deletes}
    edited_by_name = {str(row.get("name")): values for _, _, row, values in row_changes}
    after_by_pair: dict[tuple[str, str], float] = {}
    row_pair_lookup: dict[str, tuple[str, str]] = {}
    for row in doc.get("references") or ():
        ref_dt = str(row.get("reference_doctype") or "")
        ref_name = str(row.get("reference_name") or "")
        if ref_dt not in _RECONCILABLE_REF_DOCTYPES or not ref_name:
            return None
        pair = (ref_dt, ref_name)
        amt = float(row.get("allocated_amount") or 0)
        before_by_pair[pair] = before_by_pair.get(pair, 0.0) + amt
        row_name = str(row.get("name") or "")
        if row_name in deleted_names:
            continue
        new_amt = float(edited_by_name[row_name]["allocated_amount"]) if row_name in edited_by_name else amt
        if new_amt < 0:
            return None
        if row_name in edited_by_name:
            row_pair_lookup[row_name] = pair
        if new_amt > 0.005:
            after_by_pair[pair] = after_by_pair.get(pair, 0.0) + new_amt
    for _table, number, values in appends:
        ref_dt = str(values["reference_doctype"])
        ref_name = str(values["reference_name"])
        new_amt = float(values["allocated_amount"])
        if ref_dt not in _RECONCILABLE_REF_DOCTYPES or new_amt <= 0:
            return None
        pair = (ref_dt, ref_name)
        after_by_pair[pair] = after_by_pair.get(pair, 0.0) + new_amt
        row_pair_lookup[f"{_APPEND}references#{number}"] = pair
    to_unreconcile: list[dict[str, Any]] = []
    to_reconcile: list[dict[str, Any]] = []
    for pair in sorted(set(before_by_pair) | set(after_by_pair)):
        old_amt = before_by_pair.get(pair, 0.0)
        new_amt = after_by_pair.get(pair, 0.0)
        if abs(old_amt - new_amt) < 0.005:
            continue
        if old_amt > 0.005:
            to_unreconcile.append({"reference_doctype": pair[0], "reference_name": pair[1]})
        if new_amt > 0.005:
            to_reconcile.append({"reference_doctype": pair[0], "reference_name": pair[1], "allocated_amount": new_amt})
    if not to_unreconcile and not to_reconcile:
        return [], [], {}
    actions: list[dict[str, Any]] = []
    if to_unreconcile:
        actions.append({"op": "unreconcile", "doctype": "Payment Entry", "name": doc["name"], "references": to_unreconcile})
    if to_reconcile:
        actions.append({"op": "reconcile", "doctype": "Payment Entry", "name": doc["name"], "allocations": to_reconcile})
    expected_refs = [{"reference_doctype": dt, "reference_name": nm, "allocated_amount": amt}
                     for (dt, nm), amt in sorted(after_by_pair.items())]
    return actions, expected_refs, row_pair_lookup


async def _plan(erp: ErpClient, ref: Any, patch: Mapping[str, Any] | None, *, reason: str, actor: str):
    """要发给扩展包执行器的一串动作（空 = 已经是要的样子）。``patch`` 为 None 是作废（草稿标已弃用留痕）。"""

    doctype, meta, doc, tables = await _current(erp, ref)
    name = str(doc["name"])
    submitted = int(doc.get("docstatus") or 0) == 1
    label = document_label(doctype)
    in_place = False
    post_write_meta: dict[str, Any] = {}
    note_override: str | None = None
    renaming = patch is not None and bool({_RENAME_TO, _MERGE_INTO} & set(patch))
    if renaming:
        merge = _MERGE_INTO in patch
        key = _MERGE_INTO if merge else _RENAME_TO
        if set(patch) != {key}:
            raise BusinessEditError("改名、合并单独提一次，不和改栏位一起，也不同时写 rename_to 和 merge_into", code="field_not_allowed")
        new_name = str(patch[key] or "").strip()
        if not new_name:
            raise BusinessEditError(f"{key} 要写新单号", code="invalid_value")
        if new_name == name:
            return []
        if doctype == "Notification":
            raise BusinessEditError("提醒规则（Notification）只允许修改 enabled 和 days_in_advance，不改名", code="field_not_allowed")
        if not int(meta.get("allow_rename") or 0):
            raise BusinessEditError(f"{label}在 ERPNext 里没有打开改名，不能改名或合并", code="field_not_allowed")
        if merge and doctype in _NO_MERGE_DOCTYPES:
            raise BusinessEditError(f"{label}不在值班更正里合并（会混进出和估值或要重算库存），只能改名", code="field_not_allowed")
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        snapshot = f"更正前快照-{name.replace('/', '-').replace(':', '-')}-{stamp}.json"
        verb = "并入" if merge else "改名为"
        note = f"{_MARK}{actor}（{reason}）：{name} {verb} {new_name}；改前原样见附件 {snapshot}"
        # 先改名再把改前快照挂到新名上：改名后原名不在了，重发时按新名认“已挂过”“已记过”，整串零写入。
        actions = [
            {"op": "rename", "doctype": doctype, "name": name, "new_name": new_name, "merge": merge},
            {"op": "attach", "doctype": doctype, "name": new_name, "attachments": ["snapshot"]},
            {"op": "comment", "doctype": doctype, "name": new_name, "note": note},
        ]
        content = json.dumps(doc, ensure_ascii=False, indent=1, default=str).encode("utf-8")
        files = {"snapshot": {"file_name": snapshot, "content": base64.b64encode(content).decode("ascii")}}
        return actions, files, post_write_meta, _schema_digest(meta)
    if patch is not None and _FILES in patch:
        # 挂附件、解绑（#4596）：执行器用 Frappe 自带 create_attachment_copy 按原文件地址挂上，解绑只清挂接两栏，
        # 文件记录和原件都不删，所以不另存改前快照，时间线记清挂了、解了哪几份（要恢复照地址再挂）。
        if set(patch) != {_FILES}:
            raise BusinessEditError("挂附件、解绑单独提一次，不和改栏位一起", code="field_not_allowed")
        if doctype == "Notification":
            raise BusinessEditError("提醒规则（Notification）只允许修改 enabled 和 days_in_advance，不挂附件", code="field_not_allowed")
        attached = {row["file_url"] for row in await _attached(erp, doctype, name)}
        attach = [row["file_url"] for row in patch[_FILES] if not row.get(_DELETE) and row["file_url"] not in attached]
        detach = [row["file_url"] for row in patch[_FILES] if row.get(_DELETE) and row["file_url"] in attached]
        if not attach and not detach:
            return []
        changed_text = "；".join([*(f"挂上 {url}" for url in attach), *(f"解绑 {url}（原件不删）" for url in detach)])
        return [
            {"op": "files", "doctype": doctype, "name": name, "attach": attach, "detach": detach},
            {"op": "comment", "doctype": doctype, "name": name, "note": f"{_MARK}{actor}（{reason}）：{changed_text}"},
        ], {}, post_write_meta, _schema_digest(meta)
    if patch is not None and patch.get(_STATUS):
        if set(patch) != {_STATUS}:
            raise BusinessEditError("关闭／重新打开单独提一次，不和改栏位一起", code="field_not_allowed")
        if doctype not in _CLOSABLE or not submitted:
            raise BusinessEditError(
                f"只有已提交的销售订单、发货单、采购订单、采购收货单、委外订单、物料需求单能原生关闭或重新打开，{label} {name} 不行",
                code="field_not_allowed",
            )
        if patch[_STATUS] not in {"Closed", "Open"}:
            raise BusinessEditError("status 只写 Closed（关闭/停止）或 Open（重新打开）", code="invalid_value")
        closing = patch[_STATUS] == "Closed"
        closed_val = _CLOSABLE_CLOSED_STATUS[doctype]
        if (doc.get("status") == closed_val) == closing:
            return []
        changed_text = "关闭" if closing else f"重新打开（原为“{doc.get('status')}”）"
        verify: dict[str, Any] = {"fields": {"status": closed_val}} if closing else {
            "fields": {"docstatus": 1}, "status_not": closed_val,
        }
        core = [{"op": "close_order" if closing else "reopen_order", "doctype": doctype, "name": name}]
        in_place = True
    elif patch is not None and _DOCSTATUS in patch:
        if set(patch) != {_DOCSTATUS}:
            raise BusinessEditError("提交草稿单单独提一次，不和改栏位一起", code="field_not_allowed")
        if int(patch[_DOCSTATUS]) != 1:
            raise BusinessEditError("docstatus 仅支持传 1（将可提交草稿单提交入账）", code="invalid_value")
        if not int(meta.get("is_submittable") or 0):
            raise BusinessEditError(f"{label} {name} 不是可提交单据，无需提交", code="field_not_allowed")
        if submitted:
            return []
        if int(doc.get("docstatus") or 0) != 0:
            raise BusinessEditError(f"{label} {name} 当前不是草稿单，不能提交", code="invalid_value")
        changed_text = "提交草稿单入账"
        verify = {"fields": {"docstatus": 1}}
        core = [{"op": "submit_draft", "doctype": doctype, "name": name, "expected_modified": doc["modified"]}]
        in_place = True
    elif patch is None:
        if doctype == "Notification":
            raise BusinessEditError("提醒规则（Notification）不支持作废，请改为 enabled=0 停用", code="void_not_supported")
        if submitted:
            changed_text, verify = "作废", {"fields": {"docstatus": 2}}
            core = [{"op": "cancel", "doctype": doctype, "name": name, "expected_modified": doc["modified"],
                     "require_active": True}]
            in_place = True
        else:
            # 所有者 2026-12-10 明确拍板：草稿单严禁物理删除，只在备注/说明栏（若有）和时间线标明“【已弃用】”并挂改前快照留痕。
            # 状态栏可选值里有“已弃用”的一并改成它，免得按状态取数仍当在产（#4589）。
            remark_field = _draft_remark_field(meta)
            tag_line = f"{_DEPRECATED_MARK}{actor}（{reason}）"
            values = {key: value for key, value in _draft_discard_status(meta).items() if doc.get(key) != value}
            if remark_field:
                current_remark = str(doc.get(remark_field) or "").strip()
                if tag_line not in current_remark:
                    values[remark_field] = f"{current_remark}\n{tag_line}" if current_remark else tag_line
            if not values and (remark_field or _draft_discard_status(meta)):  # 已标过、状态也已是弃用：不重复留痕
                return []
            core = [{"op": "edit", "doctype": doctype, "name": name, "expected_modified": doc["modified"],
                     "values": values, "rows": []}] if values else []
            verify = {"fields": {**values, "docstatus": 0}}
            changed_text = "草稿已弃用（保留原单，不做物理删除）"
            in_place = True
            stamp = datetime.now().strftime("%Y%m%d%H%M%S")
            snapshot = f"更正前快照-{name.replace('/', '-')}-{stamp}.json"
            note_override = f"{_MARK}草稿已弃用：{actor}（{reason}）；改前原样见附件 {snapshot}"
    else:
        if doctype == "Notification":
            if patch.get("rows"):
                raise BusinessEditError("提醒规则（Notification）只允许修改 enabled 和 days_in_advance，不能改子表", code="field_not_allowed")
            disallowed = sorted(set(patch.get("fields") or {}) - _NOTIFICATION_ALLOWED_FIELDS)
            if disallowed:
                raise BusinessEditError(
                    f"提醒规则（Notification）只允许修改启用（enabled）和提前天数（days_in_advance），禁止修改：{'、'.join(disallowed)}",
                    code="field_not_allowed",
                )
        header = {key: _coerce(doctype, meta, key, value) for key, value in (patch.get("fields") or {}).items()}
        header = {key: value for key, value in header.items() if not _same(doc.get(key), value)}
        if doctype == "Payment Entry":
            await _check_payment_mode_account(erp, doc, header)
        where = {str(row.get("name")): (table, index, row) for table, index, row in _child_rows(doc, tables)}
        row_changes: list[tuple[str, int, Mapping[str, Any], dict[str, Any]]] = []
        deletes: list[tuple[str, int, Mapping[str, Any]]] = []
        appends: list[tuple[str, int, dict[str, Any]]] = []
        meta_fields = _fields(meta)
        header_on_submit = all(int(meta_fields[key].get("allow_on_submit") or 0) for key in header)
        on_submit = header_on_submit
        for item in patch.get("rows") or ():
            if item[_ROW].startswith(_APPEND):
                table, number = _append_slot(item[_ROW])
                if table not in tables:
                    raise BusinessEditError(f"{label}没有“{table}”这张明细表", code="field_not_allowed")
                child = await _child_meta(erp, meta, tables[table])
                values = {key: _coerce(tables[table], child, key, value, creating=True)
                          for key, value in item.items() if key != _ROW}
                appends.append((table, number, {key: value for key, value in values.items() if value is not None}))
                on_submit = on_submit and bool(int(meta_fields[table].get("allow_on_submit") or 0))
                continue
            if item[_ROW] not in where:
                raise BusinessEditError(f"{label} {name} 里没有明细行 {item[_ROW]}", code="row_missing")
            table, index, row = where[item[_ROW]]
            if item.get(_DELETE) is True:
                deletes.append((table, index, row))
                on_submit = on_submit and bool(int(meta_fields[table].get("allow_on_submit") or 0))
                continue
            child = await _child_meta(erp, meta, tables[table])
            values = {key: _coerce(tables[table], child, key, value) for key, value in item.items() if key != _ROW}
            values = {key: value for key, value in values.items() if not _same(row.get(key), value)}
            if values:
                row_changes.append((table, index, row, values))
                table_on_submit = bool(int(meta_fields[table].get("allow_on_submit") or 0))
                on_submit = on_submit and (
                    table_on_submit or all(int(_fields(child)[key].get("allow_on_submit") or 0) for key in values)
                )
        # 合一销售单改行批次不会重过库存流水，禁止在提交后原地换批。
        if submitted and doctype == "Sales Invoice" and int(doc.get("update_stock") or 0) and (
            any("batch_no" in vals for table, _, _, vals in row_changes if table == "items")
            or any("batch_no" in vals for table, _, vals in appends if table == "items")
        ):
            on_submit = False  # 保留原有整单修订，让库存流水一同重过。
        if not header and not row_changes and not appends and not deletes:
            return []
        appends.sort(key=lambda append: (append[0], append[1]))
        for table in {append[0] for append in appends}:
            numbers = [number for tbl, number, _values in appends if tbl == table]
            if numbers != list(range(1, len(numbers) + 1)):
                raise BusinessEditError(f"补的 {table} 明细行号写成 +{table}#1、+{table}#2…依次排", code="field_not_allowed")
        deleted_names = {str(row.get("name")) for _table, _idx, row in deletes}
        # 计算删除后、补加后的目标行位置与最终行数，供同事务 verify 精确核对。
        surviving_index: dict[str, int] = {}
        final_counts: dict[str, int] = {}
        touched_struct_tables = {table for table, *_ in (*appends, *deletes)}
        for table in tables:
            kept = [row for row in (doc.get(table) or ()) if str(row.get("name")) not in deleted_names]
            for pos, row in enumerate(kept):
                surviving_index[str(row.get("name"))] = pos
            final_counts[table] = len(kept)
        appended_at: dict[tuple[str, int], int] = {}
        for table, number, _values in appends:
            appended_at[(table, number)] = final_counts[table]
            final_counts[table] += 1
        labels = {key: meta_fields[key].get("label") or key for key in header}
        changed_text = "；".join([
            *(f"{labels[key]}（{key}）{_shown(doc.get(key))}→{_shown(value)}" for key, value in header.items()),
            *(f"{table} 第 {index + 1} 行 " + "、".join(
                f"{key} {_shown(row.get(key))}→{_shown(value)}" for key, value in values.items())
              for table, index, row, values in row_changes),
            *(f"{table} 删第 {index + 1} 行（{row.get('name')}）" for table, index, row in deletes),
            *(f"{table} 补第 {appended_at[(table, number)] + 1} 行 {_shown_values(values)}"
              for table, number, values in appends),
        ])
        verify = {
            "fields": dict(header),
            "rows": [
                *({"table": table, "index": surviving_index[str(row.get("name"))], "values": values}
                  for table, _index, row, values in row_changes),
                *({"table": table, "index": appended_at[(table, number)], "values": values}
                  for table, number, values in appends),
            ],
            **({"table_counts": {table: final_counts[table] for table in sorted(touched_struct_tables)}}
               if touched_struct_tables else {}),
        }
        # 路径选择（已提交单据）：
        # 1) 全部变更栏位/子表均为 allow_on_submit=1 → 原地 _edit，不作废；
        # 2) Sales Order / Purchase Order 仅改 items（无不可改表头栏）→ 原生 update_child_qty_rate（order_items），不作废下游单；
        # 3) Payment Entry 仅改 references 核销（无不可改表头栏）→ 原生无损 unreconcile + reconcile，不作废原收付款单；
        # 4) 其余已提交单 → 原生作废＋修订（revise），批次包由 Frappe 侧同事务自动克隆；
        # 5) 未提交草稿/非提交单 → 原地 _edit（含改栏、改行、删行、补行）。
        order_trans_items = (
            _plan_order_items(doctype, doc, row_changes, appends, deletes)
            if submitted and not on_submit and header_on_submit else None
        )
        payment_reconcile = (
            _plan_payment_reconcile(doc, row_changes, appends, deletes)
            if submitted and not on_submit and header_on_submit and doctype == "Payment Entry" else None
        )
        in_place = submitted and (on_submit or order_trans_items is not None or payment_reconcile is not None)
        if not submitted or (submitted and on_submit):
            core = [{
                "op": "edit", "doctype": doctype, "name": name, "expected_modified": doc["modified"],
                "values": header,
                "rows": [{"table": table, _ROW: row.get("name"), "values": values}
                         for table, _index, row, values in row_changes],
                **({"deletes": [{"table": table, _ROW: row.get("name")} for table, _index, row in deletes]} if deletes else {}),
                **({"appends": [{"table": table, "values": values} for table, _number, values in appends]} if appends else {}),
            }]
            if appends:
                post_write_meta["appended_slots"] = {
                    f"{_APPEND}{table}#{number}": (table, appended_at[(table, number)])
                    for table, number, _values in appends
                }
        elif order_trans_items is not None:
            core = []
            if header:
                core.append({"op": "edit", "doctype": doctype, "name": name, "expected_modified": doc["modified"],
                             "values": header, "rows": []})
            core.append({
                "op": "order_items", "doctype": doctype, "name": name, "items": order_trans_items,
                "allow_structural": True,
                **({} if header else {"expected_modified": doc["modified"]}),
            })
            if appends:
                post_write_meta["appended_slots"] = {
                    f"{_APPEND}{table}#{number}": (table, appended_at[(table, number)])
                    for table, number, _values in appends
                }
        elif payment_reconcile is not None:
            recon_actions, expected_refs, row_pair_lookup = payment_reconcile
            if not recon_actions and not header:
                return []
            core = []
            if header:
                core.append({"op": "edit", "doctype": doctype, "name": name, "expected_modified": doc["modified"],
                             "values": header, "rows": []})
            core.extend(recon_actions)
            verify = {"fields": dict(header), "payment_references": expected_refs}
            post_write_meta["reconciled_pairs"] = row_pair_lookup
        else:
            after = {**doc, **header}
            # 原单没勾“修改过账日期”时，ERPNext 提交修订单会把过账日期改成今天：照原单日期锁住，回读再核日期没动。
            if "set_posting_time" in meta_fields and "set_posting_time" not in header:
                after["set_posting_time"] = 1
            for key in ("posting_date", "transaction_date"):
                if key in meta_fields and key not in header and doc.get(key) not in (None, ""):
                    verify["fields"][key] = doc[key]
            edited_by_row = {str(row.get("name")): values for _table, _index, row, values in row_changes}
            touched_tables = {table for table, *_ in (*row_changes, *deletes, *appends)}
            for table in touched_tables:
                new_rows = []
                for row in doc.get(table) or ():
                    row_name = str(row.get("name"))
                    if row_name in deleted_names:
                        continue
                    copied = dict(row)
                    if row_name in edited_by_row:
                        copied.update(edited_by_row[row_name])
                    new_rows.append(copied)
                for tbl, _number, values in appends:
                    if tbl == table:
                        new_rows.append(dict(values))
                after[table] = new_rows
            core = [{"ref": "amended", "op": "revise", "doctype": doctype, "name": name,
                     "expected_modified": doc["modified"], "doc": native_revision_copy(doctype, after, clone_bundles=True)}]
    if note_override is None:
        stamp = datetime.now().strftime("%Y%m%d%H%M%S")
        snapshot = f"更正前快照-{name.replace('/', '-')}-{stamp}.json"
        note = f"{_MARK}{actor}（{reason}）：{changed_text}；改前原样见附件 {snapshot}"
    else:
        note = note_override
    target = "$amended" if patch is not None and submitted and not in_place else name
    actions = [
        {"op": "attach", "doctype": doctype, "name": name, "attachments": ["snapshot"]},
        *core,
        {"op": "verify", "doctype": doctype, "name": target, **verify},
        *([{"op": "comment", "doctype": doctype, "name": "$amended", "note": note}] if target != name else []),
        {"op": "comment", "doctype": doctype, "name": name, "note": note},
    ]
    content = json.dumps(doc, ensure_ascii=False, indent=1, default=str).encode("utf-8")
    files = {"snapshot": {"file_name": snapshot, "content": base64.b64encode(content).decode("ascii")}}
    return actions, files, post_write_meta, _schema_digest(meta)


async def _run(ref: Any, patch: Mapping[str, Any] | None, *, reason: str, actor: str) -> BusinessEditImpactOut | None:
    erp = ErpClient.from_settings()
    try:
        planned = await _plan(erp, ref, patch, reason=reason, actor=actor)
        if not planned:
            return
        actions, files, post_write_meta, digest = planned
        preview = is_preview_only()
        identity = (erp.site_identity, str(ref))
        confirmed = _PREVIEW_SCHEMA.get()
        _PREVIEW_SCHEMA.set(None)
        if not preview and confirmed and confirmed[:2] == identity and confirmed[2] != digest:
            raise BusinessEditError("单据栏位已变化，请重新预览。", code="owner_relay_preview_mismatch")
        await erp.apply(actions, preview=preview, files=files)
        if preview:
            _PREVIEW_SCHEMA.set((*identity, digest))
            return BusinessEditImpactOut(level="info", code=f"schema_{digest}", message="已按当前单据栏位核对。")
        if not preview and patch is not None and patch.get(_STATUS) == "Open":
            # #4081：重新打开单据后实单回读，不仅核 docstatus==1，同时核实已实际退出关闭/停止态，
            # 防止 ERPNext 侧静默停在 Closed / Stopped 却被误判成功。
            doctype, name = _split(ref)
            closed_val = _CLOSABLE_CLOSED_STATUS.get(doctype, "Closed")
            after = await _load(erp, doctype, name)
            if after is None or int(after.get("docstatus") or 0) != 1 or after.get("status") == closed_val:
                status_text = after.get("status") if after else "空"
                docstatus_text = after.get("docstatus") if after else "空"
                raise BusinessEditError(
                    f"改完回读对不上：{document_label(doctype)} {name} 重新打开后未退出关闭/停止态（docstatus={docstatus_text}，status={status_text}）",
                    code="readback_mismatch",
                )
        if not preview and post_write_meta:
            doctype, name = _split(ref)
            after = await _load(erp, doctype, name)
            if after is not None:
                row_map: dict[str, str] = {}
                for slot_key, (table, idx) in (post_write_meta.get("appended_slots") or {}).items():
                    rows = after.get(table) or []
                    if 0 <= idx < len(rows) and rows[idx].get("name"):
                        row_map[slot_key] = str(rows[idx]["name"])
                for req_key, (ref_dt, ref_nm) in (post_write_meta.get("reconciled_pairs") or {}).items():
                    matched = next(
                        (str(r.get("name")) for r in (after.get("references") or ())
                         if r.get("reference_doctype") == ref_dt and r.get("reference_name") == ref_nm and r.get("name")),
                        None,
                    )
                    if matched:
                        row_map[req_key] = matched
                if row_map:
                    _WRITTEN_ROW_MAP.set({**(_WRITTEN_ROW_MAP.get() or {}), (doctype, name): row_map})
    except LedgerError as exc:
        locked = _LOCKED.search(str(exc))
        if locked:
            raise BusinessEditError(
                f"这张单在锁账日 {locked[1]} 之前，ERPNext 不让改原单（原话：{locked[0]}）。原单不动：影响科目、金额的，"
                "本期记一张调整凭证（更正清单里的“往来与期初调整凭证”，记账日期写今天，备注写冲哪张原单、为什么）；"
                "要不要临时解锁旧账、调整记到哪个科目拿不准的，问所有者一次。不用交开发。",
                code="period_locked") from exc
        raise BusinessEditError(plain_refusal(exc), code="owner_refused") from exc
    finally:
        await erp.close()


def _shown_values(values: Mapping[str, Any]) -> str:
    return "、".join(f"{key}={_shown(value)}" for key, value in values.items())


def _replay_key(payload: Any) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")).hexdigest()[:24]


async def _plan_create(erp: ErpClient, values: Mapping[str, Any], *, reason: str, actor: str, batch: str = ""):
    """新建一类请求要发给执行器的一串动作：(锁用的单据类型, 重放键, 动作, 附件, 回读行号, 回读回显)。
    回读行号里的 ``$created`` / ``$split`` 等执行完换成执行器回的单号。"""

    if _OFFSET in values or _SPLIT in values:
        if len(values) != 1:
            raise BusinessEditError("对冲、拆批次单独提一次", code="field_not_allowed")
        return _plan_operation(values, reason=reason, actor=actor)
    doctype = str(values.get("doctype") or "").strip()
    if not doctype:
        raise BusinessEditError("新建要写 doctype（ERPNext 单据类型，如 Accounting Dimension Filter）", code="invalid_value")
    source = values.get(_FROM)
    if not source and not values.get("fields"):
        raise BusinessEditError("新建要写 fields（表头栏）；从来源单生成写 from", code="invalid_value")
    submit_opt = values.get("submit")
    should_submit = True if submit_opt is None else bool(submit_opt)
    meta = await _meta(erp, doctype)
    _allowed(meta, creating=True)
    if source:
        _allowed(await _meta(erp, source["doctype"]))
    label = document_label(doctype)
    raw_fields = values.get("fields") or {}
    if doctype == "Payment Entry" and "clearance_date" in raw_fields:
        raise BusinessEditError("收付款单的银行对账日期（clearance_date）为只读清账栏位，不在通用新建里填写", code="field_not_allowed")
    if doctype == "Stock Reconciliation" and len((values.get("tables") or {}).get("items") or ()) > 100:
        raise BusinessEditError("超过 100 行的盘点单请在原生盘点单页面办理，不在通用新建里直接提交", code="doctype_denied")
    header = {key: _coerce(doctype, meta, key, value, creating=True)
              for key, value in raw_fields.items()}
    header = {key: value for key, value in header.items() if value is not None}
    tables, rows, mapped_rows = _tables(meta), {}, []
    for table, items in (values.get("tables") or {}).items():
        if table not in tables:
            raise BusinessEditError(f"{label}没有“{table}”这张明细表", code="field_not_allowed")
        child = await _child_meta(erp, meta, tables[table])
        if source:
            # 从来源单生成：每行写 row=来源明细行号，改它带出的那一行或 _delete 去掉；没列的行照官方底稿。
            for item in items:
                line = str(item.get(_ROW) or "").strip()
                if not line:
                    raise BusinessEditError(f"从来源单生成时 {table} 每行写 row: 来源明细行号（改栏，或 _delete: true 去掉）",
                                            code="field_not_allowed")
                if _is_delete_flag(item.get(_DELETE)):
                    mapped_rows.append({"table": table, "row": line, "delete": True})
                    continue
                changed = {key: _coerce(tables[table], child, key, value, creating=True)
                           for key, value in item.items() if key not in (_ROW, _DELETE)}
                mapped_rows.append({"table": table, "row": line,
                                    "values": {key: value for key, value in changed.items() if value is not None}})
            continue
        rows[table] = [{key: value for key, value in (
            (key, _coerce(tables[table], child, key, item, creating=True)) for key, item in row.items())
            if value is not None} for row in items]
    doc = {**header, **rows}
    hash_payload: dict[str, Any] = {"doctype": doctype, "doc": doc}
    if not should_submit:
        hash_payload["submit"] = False
    if source:
        hash_payload.update({_FROM: source, "rows": mapped_rows})
    if batch:  # 几步一次办里的新建：来源是前一步办出的 $sN，单号执行时才有，按整批的重放键区分不同的几批
        hash_payload["batch"] = batch
    key = _replay_key(hash_payload)
    if "bizhub_source_key" in _fields(meta) and not doc.get("bizhub_source_key"):
        base_source_key = f"ai_dialog_agent:erpnext_document:{key}"
        existing_keys = await erp.list(
            doctype,
            fields=["bizhub_source_key", "docstatus"],
            filters=[["bizhub_source_key", "like", f"{base_source_key}%"]],
            live=True,
        )
        if any(int(row.get("docstatus") or 0) != 2 and row.get("bizhub_source_key") == base_source_key
               for row in existing_keys):
            doc["bizhub_source_key"] = base_source_key
        else:
            doc["bizhub_source_key"] = fresh_key(
                base_source_key,
                {str(row.get("bizhub_source_key") or "") for row in existing_keys},
            )
    content = "；".join([_shown_values(header), *(f"{table} 第 {index + 1} 行 {_shown_values(row)}"
                                                  for table, items in rows.items() for index, row in enumerate(items))])
    if source:
        origin = (f"第 {source['name'][2:]} 步办出的{document_label(source['doctype'])}" if source["name"].startswith("$s")
                  else f"{document_label(source['doctype'])} {source['name']} ")
        content = "；".join(part for part in (f"从{origin}生成", content) if part)
    verb = "新建草稿" if (int(meta.get("is_submittable") or 0) and not should_submit) else "新建"
    note = f"{_MARK}{actor}（{reason}）：{verb}{label}：{content}；重放键 {key}"
    expected_docstatus = 1 if (int(meta.get("is_submittable") or 0) and should_submit) else 0
    actions = [
        {"ref": "created", "op": "create", "doctype": doctype, "key": key, "doc": doc, "submit": should_submit,
         **({_FROM: source, "rows": mapped_rows} if source else {})},
        {"op": "verify", "doctype": doctype, "name": "$created", "fields": {**header, "docstatus": expected_docstatus},
         "rows": [{"table": table, "index": index, "values": row}
                  for table, items in rows.items() for index, row in enumerate(items)]},
        {"op": "comment", "doctype": doctype, "name": "$created", "note": note},
    ]
    given: dict[str, Any] = {"doctype": doctype, "fields": header, **({"tables": rows} if rows else {})}
    if source:
        given.update({_FROM: source, **({"tables": values["tables"]} if values.get("tables") else {})})
    if submit_opt is not None:
        given["submit"] = should_submit
    return doctype, key, actions, None, f"{doctype}:$created", given


def _plan_operation(values: Mapping[str, Any], *, reason: str, actor: str):
    """对冲、拆批次（#4596）：不新建业务单据，执行器调 ERPNext 自带方法后同一事务核守恒；重发按时间线里的重放键认已办过。"""

    key = _replay_key(values)
    if _OFFSET in values:
        spec = values[_OFFSET]
        (voucher_type, voucher_no), (invoice_type, invoice_no) = _split(spec["voucher"]), _split(spec["invoice"])
        note = (f"{_MARK}{actor}（{reason}）：{document_label(voucher_type)} {voucher_no} 冲 "
                f"{document_label(invoice_type)} {invoice_no} {spec['amount']}；重放键 {key}")
        actions = [
            {"op": "offset", "voucher_type": voucher_type, "voucher_no": voucher_no, "invoice_type": invoice_type,
             "invoice_no": invoice_no, "amount": spec["amount"], "key": key},
            {"op": "comment", "doctype": invoice_type, "name": invoice_no, "note": note},
            {"op": "comment", "doctype": voucher_type, "name": voucher_no, "note": note},
        ]
        return invoice_type, key, actions, None, spec["invoice"], dict(values)
    spec = values[_SPLIT]
    note = (f"{_MARK}{actor}（{reason}）：批次 {spec['batch']} 在 {spec['warehouse']} 拆出 {spec['qty']} "
            f"成新批次 {spec['new_batch_id']}；重放键 {key}")
    actions = [
        {"ref": "split", "op": "split_batch", **spec, "key": key},
        {"op": "comment", "doctype": "Batch", "name": spec["batch"], "note": note},
        {"op": "comment", "doctype": "Batch", "name": "$split", "note": note},
    ]
    return "Batch", key, actions, None, f"Batch:{spec['new_batch_id']}", dict(values)


async def _plan_steps(erp: ErpClient, steps: list[dict[str, Any]], *, reason: str, actor: str):
    """几张单按顺序一次办（#4596，盘点 A.3 第 18 项，如先作废下游、再改上游、再从改好的上游重开下游）。

    每步照单步规划（改单、作废、改名、挂附件、新建、从来源单生成、对冲、拆批），拼成一串交执行器同一事务：
    执行器开头一次锁住各步原单、核没被别人动过，任一步不成整笔撤回，预览整体回滚。新建步的 ``from.name`` 可写
    ``$序号`` 指前面某一步办完的那张单（修订出的新单、新建的单）。已经是要的样子的步跳过。
    """

    batch = _replay_key(steps)
    # 整批办过就整批不再办：前面几步办完后单据已变了样，照现状重新规划会把后面的步当新的再办一遍。
    if done := await erp.list("Comment", fields=["reference_doctype", "reference_name"], live=True,
                              filters=[["content", "like", f"%整批重放键 {batch}%"]]):
        return "", batch, [], None, f"{done[0]['reference_doctype']}:{done[0]['reference_name']}", {_STEPS: steps}
    targets = [str(step["row_key"]) for step in steps if step.get("row_key")]
    if len(set(targets)) != len(targets):
        raise BusinessEditError("同一张单在几步里只能出现一次，要改的栏写进同一步", code="invalid_value")
    actions: list[dict[str, Any]] = []
    files: dict[str, Any] = {}
    outputs: dict[int, tuple[str, str]] = {}
    last_ref = ""
    for number, step in enumerate(steps, 1):
        tag, row_key, patch = f"s{number}", step.get("row_key"), step.get("patch")
        if row_key:
            doctype, name = _split(row_key)
            if step.get("void") and (rows := await erp.list(
                    doctype, fields=["docstatus"], filters=[["name", "=", name]], live=True)) and int(rows[0]["docstatus"]) == 2:
                outputs[number], last_ref = (doctype, name), f"{doctype}:{name}"
                continue
            planned = await _plan(erp, row_key, None if step.get("void") else patch, reason=reason, actor=actor)
            part, part_files = (planned[0], planned[1]) if planned else ([], {})
            output = next((action["new_name"] for action in part if action.get("op") == "rename"), name)
            ref = f"{doctype}:{output}"
        else:
            source = patch.get(_FROM)
            if source and source["name"].startswith("$"):
                earlier = source["name"][1:]
                if not earlier.isdigit() or not 1 <= int(earlier) < number:
                    raise BusinessEditError(f"第 {number} 步 from.name 的 $序号 只能指前面的步", code="invalid_value")
                if outputs[int(earlier)][0] != source["doctype"]:
                    raise BusinessEditError(f"第 {number} 步 from 写的是{document_label(source['doctype'])}，第 {earlier} 步办出的是"
                                            f"{document_label(outputs[int(earlier)][0])}", code="invalid_value")
                patch = {**patch, _FROM: {**source, "name": outputs[int(earlier)][1]}}
            _doctype, _key, part, part_files, ref, _given = await _plan_create(erp, patch, reason=reason, actor=actor, batch=batch)
            output = ""
        produced = any(action.get("ref") in ("amended", "created") for action in part)
        for action in part:
            action["step"] = number
            if action.get("ref") in ("amended", "created", "split"):
                action["ref"] = tag
            if action.get("name") in ("$amended", "$created", "$split"):
                action["name"] = f"${tag}"
            if action.get("attachments"):
                action["attachments"] = [f"{tag}.{item}" for item in action["attachments"]]
        files.update({f"{tag}.{key}": item for key, item in (part_files or {}).items()})
        actions += part
        if produced:  # 修订出的新单、新建的单：单号执行时才有，后面的步和回读按 $sN 认
            output, ref = f"${tag}", ref.split(":", 1)[0] + f":${tag}"
        ref_doctype, _sep, ref_name = ref.partition(":")
        outputs[number], last_ref = (ref_doctype, output or ref_name), ref
    if actions:
        doctype, name = last_ref.split(":", 1)
        actions.append({"op": "comment", "doctype": doctype, "name": name, "step": len(steps),
                        "note": f"{_MARK}{actor}（{reason}）：{len(steps)} 步一次办完；整批重放键 {batch}"})
    return "", batch, actions, files or None, last_ref, {_STEPS: steps}


async def _create(db: Any, values: dict[str, Any], *, reason: str, actor: str) -> str:
    """新建一张（可从来源单生成）、对冲、拆批或几步一次办：规划好交执行器同一事务办完、回读、记时间线。"""

    erp = ErpClient.from_settings()
    try:
        if _STEPS in values:
            if len(values) != 1:
                raise BusinessEditError("steps 单独提一次，其余写进各步", code="field_not_allowed")
            doctype, key, actions, files, ref, given = await _plan_steps(erp, values[_STEPS], reason=reason, actor=actor)
        else:
            doctype, key, actions, files, ref, given = await _plan_create(erp, values, reason=reason, actor=actor)
        if not actions:
            result = {"status": "already_done", "created": {}}
        elif is_preview_only():
            result = await erp.apply(actions, preview=True, files=files)
        else:
            lock_key = (doctype, key)
            lock = _CREATE_LOCKS.setdefault(lock_key, asyncio.Lock())
            async with lock:
                result = await erp.apply(actions, preview=False, files=files)
            if not lock.locked():
                _CREATE_LOCKS.pop(lock_key, None)
    except LedgerError as exc:
        raise BusinessEditError(plain_refusal(exc), code="owner_refused") from exc
    finally:
        await erp.close()
    created = result.get("created") or {}
    operation = bool(_OPERATIONS & set(given))
    if result.get("status") == "already_done" and not operation:
        existing_name = str(created.get("created") or "")
        raise BusinessEditError(
            f"这份{document_label(doctype)}已经建过了（{existing_name or '已存在'}），没有重复创建",
            code="already_created",
        )
    ref_doctype, _sep, name = ref.partition(":")
    if name.startswith("$"):
        name = str(created.get(name[1:]) or "")
        if not name and not operation:
            raise BusinessEditError(f"ERPNext 没回新建的{document_label(doctype)}单号", code="owner_refused")
    ref = f"{ref_doctype}:{name}"
    _CREATED.set({**(_CREATED.get() or {}), ref: given})
    return ref


async def _edit(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> BusinessEditImpactOut | None:
    return await _run(ref, patch, reason=reason, actor=actor)


async def _void(db: Any, ref: Any, *, reason: str, actor: str) -> BusinessEditImpactOut | None:
    return await _run(ref, None, reason=reason, actor=actor)


async def _replay(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> bool:
    """同一份更正已经写进去了（现单就是要的样子）：认作已办，不再作废重开。"""
    erp = ErpClient.from_settings()
    try:
        return patch is not None and not await _plan(erp, ref, patch, reason=reason, actor=actor)
    except (BusinessEditError, LedgerError):
        return False
    finally:
        await erp.close()


async def _is_voided(db: Any, ref: Any) -> bool:
    doctype, name = _split(ref)
    erp = ErpClient.from_settings()
    try:
        rows = await erp.list(doctype, fields=["docstatus"], filters=[["name", "=", name]], live=True)
        return bool(rows) and int(rows[0]["docstatus"]) == 2
    except LedgerError:
        return False
    finally:
        await erp.close()


async def _resolve(db: Any, ref: Any, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """给的单号 → 现在有效的那张：换站前的原单号按原单号认；作废＋修订过的顺修订链认到现单，
    明细行号统一经 current_amendment_lines 翻成现单行号（稳定行身份→上游修订链→无身份同表等长兜底）。认不出唯一就拦（ValueError）。"""

    if not str(ref or "").strip():
        return "", values  # 新建：还没有号
    try:
        doctype, name = _split(ref)
    except BusinessEditError as exc:
        raise ValueError(str(exc)) from exc
    erp = ErpClient.from_settings()
    try:
        own = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]], live=True)
        if not own:
            target = await prior_name_target(erp, (doctype,), name)
            name = target[1] if target else name
            own = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]], live=True)
        renamed = str(values.get(_RENAME_TO) or values.get(_MERGE_INTO) or "").strip()
        if not own and renamed and await erp.list(
            "Comment", fields=["name"], live=True,
            filters=[["reference_doctype", "=", doctype], ["reference_name", "=", renamed],
                     ["comment_type", "=", "Edit"], ["content", "like", f"%{name}%"]],
        ):
            # 原名已经改成（并入）补丁里写的新单号：ERPNext 改名时在新单上自己记一句“从原名改名／并入”，
            # 有这句才按新单号认（原名去了别处、新单号本来就有的，不能认成已办过）。
            own = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", renamed]], live=True)
            name = renamed if own else name
        # 没作废的单就是它自己：修订链只在作废（docstatus=2）之后才有。
        # 原地补行或无损对账写完后，若本次请求记录了新行号映射，在此把 +子表栏#序号 / 旧核销行号翻成现单实际行号供回读核对。
        if own and int(own[0].get("docstatus") or 0) != 2:
            written = (_WRITTEN_ROW_MAP.get() or {}).get((doctype, name))
            rows = values.get("rows")
            if written and isinstance(rows, list) and rows:
                mapped = [
                    ({**row, _ROW: written[str(row.get(_ROW))]} if isinstance(row, Mapping) and str(row.get(_ROW)) in written else row)
                    for row in rows
                ]
                values = {**values, "rows": mapped}
            return f"{doctype}:{name}", values
        found = await current_amendment(erp, (doctype,), name)
        if found is None or found[1] == name:
            return f"{doctype}:{name}", values
        current = found[1]
        rows = values.get("rows")
        if isinstance(rows, list) and rows:
            meta = await _meta(erp, doctype)
            tables = _tables(meta)
            old_doc = await erp.get(doctype, name, live=True)
            old = {str(row.get("name")): (table, index, row) for table, index, row in _child_rows(old_doc, tables)}
            current_doc = await erp.get(doctype, current, live=True)
            new_by_slot = {(table, index): str(row.get("name")) for table, index, row in _child_rows(current_doc, tables)}
            # 补的行（+子表栏#序号）：现单是从哪张修订来的，排在修订后保留行后面第几行（扣除本次同批删掉的行数）。
            before = await erp.get(doctype, str(current_doc.get("amended_from") or name), live=True)
            deleted_count: dict[str, int] = {}
            deleted_lines: set[str] = set()
            existing_lines: list[str] = []
            for row in rows:
                if not isinstance(row, Mapping):
                    continue
                line = str(row.get(_ROW) or "")
                if not line or line.startswith(_APPEND):
                    continue
                if line in old:
                    existing_lines.append(line)
                    if row.get(_DELETE) is True:
                        deleted_lines.add(line)
                        tbl = old[line][0]
                        deleted_count[tbl] = deleted_count.get(tbl, 0) + 1
            line_map = (
                await current_amendment_lines(
                    erp, doctype, name, current, existing_lines, _STABLE_ROW_KEYS,
                    old_doc=old_doc, current_doc=current_doc, deleted_lines=deleted_lines,
                )
                if existing_lines
                else {}
            )
            mapped = []
            for row in rows:
                line = str(row.get(_ROW) or "") if isinstance(row, Mapping) else ""
                if line.startswith(_APPEND):
                    table, number = _append_slot(line)
                    base_len = len(before.get(table) or ()) - deleted_count.get(table, 0)
                    slot = (table, base_len + number - 1)
                    mapped.append({**row, _ROW: new_by_slot[slot]} if slot in new_by_slot else row)
                    continue
                if line and line in line_map:
                    mapped.append({**row, _ROW: line_map[line]})
                else:
                    mapped.append(row)
            values = {**values, "rows": mapped}
        return f"{doctype}:{current}", values
    except LedgerError as exc:
        raise ValueError(str(exc)) from exc
    finally:
        await erp.close()


def erpnext_document_dataset() -> tuple[DatasetSpec, tuple[tuple[str, Any], ...]]:
    """通用数据集和补丁归一（交统一更正入口登记）。"""

    any_number = {"*": "number"}
    spec = DatasetSpec(
        key=DATASET_KEY, rows=ErpDocumentReader(), row_prefix=DATASET_KEY, ref_rows=True,
        allowed_fields=_EDIT_KEYS,
        # 新建一张要 doctype 和 fields（或 from），对冲、拆批、几步一次办各自单独提，由 _plan_create 核。
        create_fields=_CREATE_KEYS | {_STEPS},
        field_kinds={"fields": "text", "rows": "text", "doctype": "text", "tables": "text",
                     _STATUS: "text", _DOCSTATUS: "int", "submit": "bool", _RENAME_TO: "text", _MERGE_INTO: "text",
                     _FILES: "text", _FROM: "text", _OFFSET: "text", _SPLIT: "text", _STEPS: "text"},
        # 原值和回读按栏比：数字按数比（100 和 100.0 一样），其余按文字比；只比这次列了的栏和行。
        row_field_kinds={"fields": any_number, "rows": any_number, "tables": {"*": any_number}},
        patch_mapping_fields=frozenset({"fields"}),
        patch_row_fields={"rows": _ROW, _FILES: "file_url"},
        field_labels_zh={"fields": "表头栏", "rows": "明细行", _STATUS: "关闭／重新打开", _DOCSTATUS: "提交草稿单",
                         _RENAME_TO: "改名为（新单号）", _MERGE_INTO: "并入（已有的单号）", _FILES: "附件（挂上／解绑）",
                         _FROM: "从来源单生成（新建）", _OFFSET: "往来对冲", _SPLIT: "拆批次", _STEPS: "几步一次办",
                         "doctype": "单据类型（新建）", "tables": "明细表（新建）", "submit": "建完即提交（新建）"},
        label_zh="任意 ERPNext 单据（通用更正）", write_permissions=("operations.write",),
        owner_edit=_edit, owner_void=_void, owner_create=_create, owner_replay=_replay, row_is_voided=_is_voided, resolve_refs=_resolve,
        allow_manual_create=True,
        risk_label=("在 ERPNext 原单上改：提交后可改栏原地保存；已提交销售/采购订单仅改明细自动走原生更新明细（不作废下游单）；"
                    "已提交收付款单仅改核销行自动走无损对账（不作废收付款单）；其余已提交单同一事务原生作废＋修订并自动克隆批次包；"
                    "未提交单与草稿原地保存（支持补行/删行/提交，废除草稿只标【已弃用】留痕不做物理删除）。"
                    "改前整份备份成原单附件，改完同一事务回读并核总账借贷，对不上整笔撤回；原单和新单时间线记“【通用更正】”。"),
        agent_hint=("专门数据集办不了时用这一份，任何合法单据都能改。行号写“单据类型:单号”（如 Payment Entry:ACC-PAY-YYYY-NNNNN），"
                    "先用 erpnext 查账工具 get_document 看原单。fields 写 {栏名: 新值}，rows 写 [{row: 原单明细行号(name), 栏名: 新值}]；"
                    "expected_original 照原单当前值写同样的形状。日期写 YYYY-MM-DD，日期时间写 YYYY-MM-DD HH:MM:SS，勾选写 1/0，数字栏清零写 0。"
                    "补明细行：rows 里加 {row: \"+子表栏#1\", 栏名: 值}（草稿、非提交单、提交后可改子表、已提交修订与双边订单均支持）。"
                    "删明细行：rows 里加 {row: 原单明细行号, _delete: true}，expected_original 的 rows 必带该行关键原值防误删。"
                    "已提交 Sales Order / Purchase Order 仅改 items（数量/单价/交期/单位/说明或增删未履约行）自动走原生 update_child_qty_rate 不作废下游单。"
                    "已提交 Payment Entry 仅改 references 核销行自动走无损对账不作废原单；改 mode_of_payment 须同时传匹配的 paid_from/paid_to。"
                    "已提交草稿单提交入账：patch 只写 {docstatus: 1}，expected_original 写 {docstatus: 0}。"
                    "void=true：已提交单原生作废；草稿单严禁物理删除，仅在备注/说明栏（若有）与时间线标明【已弃用】并存改前快照留痕。"
                    "原生关闭／重开（Sales Order / Delivery Note / Purchase Order / Purchase Receipt / Subcontracting Order / Material Request）："
                    "patch 只写 {status: Closed} 或 {status: Open}，expected_original 写 {status: 原单当前 Closed 或 Open}（Material Request 关闭对应 Stopped）。"
                    "新建（create=true，不写 row_key）：doctype、fields、可选 tables、可选 submit=false（留草稿，默认 true 建完即提）。"
                    "改名（批号写错、客户或供应商改名等，ERPNext 自带改名，所有用到它的单据包括已提交的一起改，数量金额不动）："
                    "patch 只写 {rename_to: 新单号}，expected_original 写 {rename_to: 现单号}；重复的客户、供应商并成一个："
                    "patch 只写 {merge_into: 保留的单号}，expected_original 写 {merge_into: 现单号}；批次、货品不合并。"
                    "挂附件：patch 只写 {files: [{file_url: 站上已有文件地址}]}，expected_original 写 {files: []}；"
                    "解绑：{files: [{file_url, _delete: true}]}，expected_original 写 {files: [{file_url, file_name}]}（只解挂接，原件不删）。"
                    "从来源单生成（订单开发货单或开票、发货单开票或退货、开票退货、采购订单收货或开票、收货开票或退货、"
                    "采购开票退货、物料需求下采购单或库存单、报价转订单，以及从订单或发票生成收付款单）："
                    "create=true，patch {doctype: 要生成的单据类型, from: {doctype: 来源单据类型, name: 来源单号}, 可选 fields 改表头, "
                    "可选 tables {子表栏: [{row: 来源明细行号, 栏: 值} 或 {row: 来源明细行号, _delete: true}]}}，关联栏官方带全。"
                    "往来对冲（收付款单、日记账或红字票冲一张发票）：create=true，patch 只写 "
                    "{offset: {voucher: \"单据类型:单号\", invoice: \"Sales Invoice 或 Purchase Invoice:单号\", amount: 金额}}。"
                    "拆批次：create=true，patch 只写 {split_batch: {batch, warehouse, qty, new_batch_id}}。"
                    f"几张单按顺序一次办（同一事务，任一步不成整笔撤回，最多 {_MAX_STEPS} 步）：create=true，patch 只写 "
                    "{steps: [{row_key, patch} 改单 | {row_key, void: true} 作废 | {patch} 新建、对冲、拆批]}，"
                    "后面新建步的 from.name 可写 \"$序号\" 指前面某步修订出或新建的单。"
                    "Company、Account、GL/Stock/Payment Ledger Entry、Repost Item Valuation、ToDo、核心权限/工作流/邮件模块及内部加密配置 Note 禁止修改；"
                    "Notification 仅允许修改 enabled 与 days_in_advance。"),
    )
    # status 不登记归一：栏名归一是全入口共用的（别的数据集也有 status 栏），取值在 _plan 里核。
    return spec, (("fields", normalize_fields), ("rows", normalize_rows), ("tables", normalize_tables),
                  (_FILES, normalize_files), (_FROM, normalize_from), (_OFFSET, normalize_offset),
                  (_SPLIT, normalize_split), (_STEPS, normalize_steps))


__all__ = ["DATASET_KEY", "erpnext_document_dataset"]
