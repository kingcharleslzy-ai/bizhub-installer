"""ERPNext 原始查账结果出成表时，栏名和取值照 Frappe 自己界面的显示规矩换成人话（#3994，#4164 回挂）。

为什么（所有者 12-09 原话）：“我问总监问题 他回复卡片的时候 出来的卡片里 还有一些内部用语 和 英文代码，
是因为你直接调用的 erpnext 原生数据的原因吗？ 这个有通用的解决方法吗？”——总监用 ERPNext 官方查账口
（列单、分组求和、跑报表）查到的行原样出表：表头是栏位名（item_code），状态是英文原值（To Bill），
货品是内部货号（BH-M-102），仓库带公司缩写后缀，还混着 docstatus、来源键这类骨架栏。

不写对照表、不按名字猜，全照 Frappe 自带的元数据和翻译（Frappe v16 列表/报表页同一套）：
- 栏名：DocType 元数据的 label，用 Frappe 翻译翻成中文（扩展包读口 ``bizhub_erp.api.translate``，即
  ``frappe._(label, context=doctype)``，请求带 Frappe 自带的 ``_lang``）；报表栏名同样翻。
  为什么带 ``_lang`` 而不靠站点语言：正式站 System Settings 语言是 en（12-09 本机线只读核），接口钥匙请求就按 en
  翻成原文；站点语言不能改成中文——后端有按 ERPNext 英文报错原话认错的地方（如锁账日期）。BizHub 页面一律中文。
- 选择栏（Select）的值：Frappe 前端格式化时对值做翻译，这里同一个翻译口。勾选栏（Check）显示“是/否”。
- 链接栏（Link）：目标单据类型开了 ``show_title_field_in_link`` 且有 ``title_field`` 时显示标题
  （照 ``frappe/desk/link_title.py``）；开关是 ERPNext 自带的“链接栏显示标题”，在扩展包 Property Setter 里开。
  目标单据类型开了 ``translated_doctype``（“翻译链接栏”，如库存凭证类型 Stock Entry Type）时，显示值再翻成中文
  （照 Frappe 前端 ``formatters.js`` 的 ``get_link_display_value``：``__(标题或原值)``）。场合用目标单据类型名：
  扩展包 translations/zh.csv 里带这个场合的说法（和客户端共用说法一致）优先，没有就用 ERPNext 自带译法（#4009）。
- 不出的栏：Frappe 骨架栏（``frappe.model`` 的 default_fields / child_table_fields / optional_fields）；
  元数据里 ``hidden`` 或 ``report_hide``（Frappe 报表里也不出）的栏；可提交单据和明细行的 name（流水号、行号哈希，
  行本身点开就是原单）。
- 分组求和的别名（``{"SUM": "grand_total", "as": "total"}``）：用被求和那一栏的栏名（Frappe 分组侧栏同一说法）。
- 币种（链到 Currency 的栏）：Frappe 里它是金额栏的格式依据（Currency 栏 options 指向它，显示成带符号的金额）。
  整张表只有一种币种时不另列；几种混着时显示币种符号（Currency 自带的 symbol），不显示 CNY 这类代码。
- 表下“来源”：单据类型或报表名翻成中文（``__source__``），不露查账工具名。

读不到元数据或翻译时返回 None，调用方照旧出表（不因为显示不好看就不出）。
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from time import monotonic
from typing import Any, Mapping, Sequence

logger = logging.getLogger(__name__)

META_TTL_SECONDS = 600.0
DISPLAY_TTL_SECONDS = 1800.0
DISPLAY_CACHE_MAX = 256
TRANSLATE_MAX_WORDS = 200
LINK_TITLE_MAX_NAMES = 200

# frappe.model.default_fields / child_table_fields / optional_fields 里除了 std_fields 有人话栏名的那几样：
# 单据类型、提交状态、行序、明细行的上级单据与所在子表、标签/指派/点赞/已读，都是骨架，不是业务栏。
FRAPPE_SKELETON_FIELDS = frozenset({
    "doctype", "docstatus", "idx", "parent", "parentfield", "parenttype",
    "_user_tags", "_assign", "_liked_by", "_seen", "_comments",
})
# frappe.model.std_fields 里的标准栏（栏名照 Frappe 原文，走同一个翻译）。name 另按单据类型处理。
FRAPPE_STD_FIELDS: dict[str, dict[str, str]] = {
    "owner": {"label": "Created By", "fieldtype": "Link", "options": "User"},
    "creation": {"label": "Created On", "fieldtype": "Datetime"},
    "modified": {"label": "Last Updated On", "fieldtype": "Datetime"},
    "modified_by": {"label": "Last Updated By", "fieldtype": "Link", "options": "User"},
}
# frappe.model.no_value_fields + table_fields：没有值可显示的栏。
_NO_VALUE_TYPES = frozenset({
    "Section Break", "Column Break", "Tab Break", "HTML", "Table", "Table MultiSelect", "Button", "Image",
    "Fold", "Heading",
})
_FORMATS = {
    "Currency": "decimal2", "Int": "int", "Long Int": "int", "Date": "date", "Datetime": "datetime",
}
_AGGREGATES = frozenset({"SUM", "COUNT", "AVG", "MIN", "MAX"})
_AGGREGATE_TEXT = re.compile(
    r"^\s*(sum|count|avg|min|max)\s*\(\s*(?:distinct\s+)?(?:`?[\w ]+`?\.)?`?(\w+|\*)`?\s*\)\s+as\s+`?(\w+)`?\s*$",
    re.IGNORECASE,
)
_GET_LIST_METHODS = frozenset({"frappe.client.get_list", "frappe.client.get_value"})
# BizHub 页面的语言（前端数字格式也固定 zh-CN）；Frappe 的 Language 记录名。
DISPLAY_LANGUAGE = "zh"
SOURCE_KEY = "__source__"
_REPORT_METHOD = "frappe.desk.query_report.run"

_META: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
_DISPLAY: dict[str, tuple[float, dict[str, Any] | None]] = {}


def _current_display_scope() -> tuple[str, str]:
    from backend.config import settings
    from backend.kernel.runtime.public import current_acting_agent

    site = f"{str(settings.erpnext_base_url or '').strip().rstrip('/')}|{str(settings.erpnext_site or '').strip()}"
    agent = str(current_acting_agent() or "").strip()
    return site, agent


def erp_source(tool: str, result: Mapping[str, Any], params: Any) -> dict[str, Any] | None:
    """一次查账结果是不是 ERPNext 原始行：是就回单据类型（或报表栏）和分组别名，否则 None。"""

    if not isinstance(params, Mapping):
        return None
    if tool == "erp_list_documents" and params.get("doctype"):
        return {"doctype": str(params["doctype"])}
    if tool != "erp_call_method":
        return None
    method = str(params.get("method") or "")
    args = params.get("args") if isinstance(params.get("args"), Mapping) else {}
    if method in _GET_LIST_METHODS and args.get("doctype"):
        source: dict[str, Any] = {"doctype": str(args["doctype"])}
        aggregates = _aggregates(args.get("fields") if method == "frappe.client.get_list" else args.get("fieldname"))
        if aggregates:
            source["aggregates"] = aggregates
        return source
    if method == _REPORT_METHOD and isinstance(result.get("columns"), list):
        columns = [dict(item) for item in result["columns"] if isinstance(item, Mapping) and item.get("fieldname")]
        report = str(args.get("report_name") or "")
        return {"report_columns": columns, **({"report_name": report} if report else {})} if columns else None
    return None


def _aggregates(fields: Any) -> dict[str, list[str]]:
    """get_list 的分组求和栏：别名 → [函数, 被汇总的栏]。"""

    found: dict[str, list[str]] = {}
    if isinstance(fields, str):
        try:
            fields = json.loads(fields)
        except ValueError:
            fields = [fields]
    for item in fields if isinstance(fields, list) else ():
        if isinstance(item, Mapping):
            func = next((key for key in item if str(key).upper() in _AGGREGATES), None)
            alias = item.get("as")
            if func is not None and alias:
                target = item[func]
                # 汇总明细栏时可写成 "items.qty" 或 "`tabSales Order Item`.qty"：栏名只认最后一段，和下面文字写法同样去前缀（#4004）。
                target = target.rsplit(".", 1)[-1].strip("` ") if isinstance(target, str) else "*"
                found[str(alias)] = [str(func).upper(), target or "*"]
        elif isinstance(item, str) and (match := _AGGREGATE_TEXT.match(item)):
            found[match.group(3)] = [match.group(1).upper(), match.group(2)]
    return found


def _display_key(table: Mapping[str, Any]) -> str:
    site, agent = _current_display_scope()
    text = json.dumps({"site": site, "agent": agent, "erp": table.get("erp"), "columns": table.get("columns"),
                       "rows": [{name: row.get(name) for name in table.get("columns") or ()} for row in table.get("rows") or ()]},
                      ensure_ascii=False, default=str, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def cached_display(table: Mapping[str, Any]) -> dict[str, Any] | None:
    """已经算好的这张表的显示规矩（同步取，没算过或不是 ERPNext 表回 None）。"""

    if not table.get("erp"):
        return None
    entry = _DISPLAY.get(_display_key(table))
    return entry[1] if entry and entry[0] > monotonic() else None


async def table_display(table: Mapping[str, Any]) -> dict[str, Any] | None:
    """这张 ERPNext 原始表各栏怎么显示：{栏: {label, format?, enum?, hidden?}}；不是 ERPNext 表或读不到回 None。"""

    if not table.get("erp"):
        return None
    key = _display_key(table)
    entry = _DISPLAY.get(key)
    if entry and entry[0] > monotonic():
        return entry[1]
    try:
        display = await _compute(table)
    except Exception as exc:  # noqa: BLE001  显示规矩读不到：照旧出表，不挡回答
        logger.warning("ERPNext table display unavailable: %s", type(exc).__name__)
        display = None
    if len(_DISPLAY) >= DISPLAY_CACHE_MAX:
        now = monotonic()
        for stale in [name for name, (expires, _value) in _DISPLAY.items() if expires <= now] or list(_DISPLAY)[:DISPLAY_CACHE_MAX // 4]:
            _DISPLAY.pop(stale, None)
    _DISPLAY[key] = (monotonic() + DISPLAY_TTL_SECONDS, display)
    return display


async def field_labels(doctype: str, fieldnames: Sequence[str]) -> dict[str, str]:
    """这张单据这些栏的中文栏名：照单据元数据取栏名，再用 Frappe 自带翻译（和出表同一套来源）。

    只回认得的栏；元数据或翻译读不到回空，调用方照旧显示原栏名。给确认卡这类“只要栏名、
    不是一张表”的地方用，免得各处手写中文栏名字典（#4268 第 4 条）。
    """

    names = [str(name) for name in fieldnames if name]
    if not doctype or not names:
        return {}
    from .erpnext_client import ErpClient

    erp = ErpClient.from_settings()
    try:
        fields = _field_map(await _meta_bundle(erp, doctype))
        known = {name: fields[name] for name in names if name in fields and fields[name].get("label")}
        by_context: dict[str | None, set[str]] = {}
        for field in known.values():
            by_context.setdefault(field.get("__context"), set()).add(str(field["label"]))
        translated = {context: await _translate(erp, sorted(words), context) for context, words in by_context.items()}
        return {
            name: (translated.get(field.get("__context"), {}).get(str(field["label"])) or str(field["label"]))[:40]
            for name, field in known.items()
        }
    except Exception as exc:  # noqa: BLE001  栏名读不到：照旧显示原栏名，不挡确认卡
        logger.warning("ERPNext field labels unavailable: %s", type(exc).__name__)
        return {}
    finally:
        await erp.close()


def apply_table_display(
    rows: Sequence[Mapping[str, Any]],
    display: Mapping[str, Any],
    *,
    columns: Sequence[str] | None = None,
) -> dict[str, Any]:
    """按 ``table_display`` 的结果把 ERPNext 原始行整理成中文栏名与人话取值的展示表（不改原行）。"""

    col_order: list[str] = list(columns) if columns is not None else []
    if not col_order:
        seen_cols: set[str] = set()
        for row in rows:
            for key in row:
                name = str(key)
                if name not in seen_cols:
                    seen_cols.add(name)
                    col_order.append(name)

    visible_fields = [name for name in col_order if not (display.get(name) or {}).get("hidden")]
    if not visible_fields and col_order:
        # 兜底：若只查了单号列导致全列隐藏，保留非骨架首列（如单号），避免返回空列空表。
        visible_fields = [name for name in col_order if name not in FRAPPE_SKELETON_FIELDS][:1] or [col_order[0]]

    used_labels: dict[str, int] = {}
    resolved_columns: list[dict[str, Any]] = []
    field_to_label: dict[str, str] = {}
    for name in visible_fields:
        spec = display.get(name) if isinstance(display.get(name), Mapping) else {}
        base_label = str(spec.get("label") or name).strip() or name
        count = used_labels.get(base_label, 0) + 1
        used_labels[base_label] = count
        label = base_label if count == 1 else f"{base_label}（{count}）"
        field_to_label[name] = label
        col_entry: dict[str, Any] = {"field": name, "label": label}
        if spec.get("format"):
            col_entry["format"] = str(spec["format"])
        resolved_columns.append(col_entry)

    translated_rows: list[dict[str, Any]] = []
    for row in rows:
        out_row: dict[str, Any] = {}
        for name in visible_fields:
            spec = display.get(name) if isinstance(display.get(name), Mapping) else {}
            enum_map = spec.get("enum") if isinstance(spec.get("enum"), Mapping) else None
            val = row.get(name)
            if enum_map and val is not None:
                if isinstance(val, bool):
                    lookup = "1" if val else "0"
                else:
                    lookup = str(val)
                val = enum_map.get(lookup, val)
            out_row[field_to_label[name]] = val
        translated_rows.append(out_row)

    source_spec = display.get(SOURCE_KEY) if isinstance(display.get(SOURCE_KEY), Mapping) else {}
    return {
        "source": str(source_spec.get("label") or "").strip(),
        "columns": resolved_columns,
        "rows": translated_rows,
    }


async def _meta_bundle(erp: Any, doctype: str) -> list[dict[str, Any]]:
    from backend.kernel.runtime.public import current_acting_agent

    key = (str(getattr(erp, "site_identity", "")), str(current_acting_agent() or "").strip(), doctype)
    entry = _META.get(key)
    if entry and entry[0] > monotonic():
        return entry[1]
    bundle = await erp.doctype_meta_bundle(doctype)
    _META[key] = (monotonic() + META_TTL_SECONDS, bundle)
    return bundle


def _field_map(bundle: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """本单据的栏，加上它各明细表的栏（get_list 选明细栏时行里是不带前缀的栏名）；本单据的优先。"""

    parent = bundle[0]
    tables = {str(field.get("options")) for field in parent.get("fields") or ()
              if field.get("fieldtype") in {"Table", "Table MultiSelect"}}
    fields: dict[str, dict[str, Any]] = {}
    for child in bundle[1:]:
        if str(child.get("name")) in tables:
            for field in child.get("fields") or ():
                if field.get("fieldname"):
                    fields.setdefault(str(field["fieldname"]), {**field, "__context": child.get("name")})
    for field in parent.get("fields") or ():
        if field.get("fieldname"):
            fields[str(field["fieldname"])] = {**field, "__context": parent.get("name")}
    return fields


async def _compute(table: Mapping[str, Any]) -> dict[str, Any] | None:
    from .erpnext_client import ErpClient

    erp_info = table["erp"]
    erp = ErpClient.from_settings()
    try:
        return await _resolve(erp, erp_info, list(table.get("columns") or ()), list(table.get("rows") or ()))
    finally:
        await erp.close()


async def _resolve(erp: Any, erp_info: Mapping[str, Any], columns: list[str], rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    doctype = str(erp_info.get("doctype") or "")
    fields: dict[str, dict[str, Any]] = {}
    parent: dict[str, Any] = {}
    if doctype:
        bundle = await _meta_bundle(erp, doctype)
        parent = bundle[0]
        fields = _field_map(bundle)
    else:
        fields = {str(item["fieldname"]): dict(item) for item in erp_info.get("report_columns") or ()}
    aggregates = erp_info.get("aggregates") or {}

    plan: dict[str, dict[str, Any]] = {}
    for name in columns:
        if name in FRAPPE_SKELETON_FIELDS:
            plan[name] = {"hidden": True}
        elif doctype and name == "name":
            # 单号栏的栏名用单据类型的译名（“发货单”），和 ERPNext 列表页标题一致。
            # 可提交单据的单号是流水号、明细行的 name 是哈希：行本身点开就是原单，不另列（问到单号时调用方可留）。
            internal = bool(int(parent.get("is_submittable") or 0) or int(parent.get("istable") or 0))
            plan[name] = {"label": doctype, "fieldtype": "Link", "options": doctype, "context": None,
                          **({"hidden": True, "id": True} if internal else {})}
        elif name in fields:
            field = fields[name]
            hidden = bool(int(field.get("hidden") or 0) or int(field.get("report_hide") or 0)) \
                or field.get("fieldtype") in _NO_VALUE_TYPES
            plan[name] = {"label": str(field.get("label") or name), "fieldtype": str(field.get("fieldtype") or ""),
                          "options": str(field.get("options") or ""), "context": field.get("__context"),
                          **({"hidden": True} if hidden else {})}
        elif doctype and name in FRAPPE_STD_FIELDS:
            plan[name] = {**FRAPPE_STD_FIELDS[name], "context": None}
        elif name in aggregates:
            func, target = aggregates[name]
            source = fields.get(target)
            if func == "COUNT" or source is None:
                plan[name] = {"label": "Count" if func == "COUNT" else name, "fieldtype": "Int" if func == "COUNT" else "",
                              "context": None, **({"raw_label": True} if func != "COUNT" else {})}
            else:
                plan[name] = {"label": str(source.get("label") or target), "context": source.get("__context"),
                              "fieldtype": str(source.get("fieldtype") or "") if func != "AVG" else "Float"}
        else:
            plan[name] = {"label": name, "raw_label": True}

    # 币种栏：整表一种就不列（金额栏已是这个币种的数）；几种混着换成币种符号。
    for name, item in plan.items():
        if item.get("hidden") or item.get("fieldtype") != "Link" or item.get("options") != "Currency":
            continue
        values = {str(row.get(name)) for row in rows if row.get(name) not in (None, "")}
        if len(values) <= 1:
            item["hidden"] = True
        else:
            item["currency_symbols"] = await _currency_symbols(erp, values)

    # 一次翻译：栏名按各自所在单据作场合，选择栏取值同场合；勾选栏的“是/否”；表下来源（单据类型或报表名）。
    report_name = str(erp_info.get("report_name") or "")
    words_by_context: dict[str | None, set[str]] = {None: {doctype or report_name} - {""}}
    for name, item in plan.items():
        if item.get("hidden"):
            continue
        if not item.get("raw_label"):
            words_by_context.setdefault(item.get("context"), set()).add(item["label"])
        if item.get("fieldtype") == "Select":
            words_by_context.setdefault(item.get("context"), set()).update(
                str(row.get(name)) for row in rows if row.get(name) not in (None, ""))
        if item.get("fieldtype") == "Check":
            words_by_context.setdefault(None, set()).update({"Yes", "No"})
    translated: dict[str | None, dict[str, str]] = {}
    for context, words in words_by_context.items():
        translated[context] = await _translate(erp, sorted(words), context)

    titles: dict[str, dict[str, str]] = {}
    for name, item in plan.items():
        if item.get("hidden") or item.get("fieldtype") != "Link" or not item.get("options") \
                or item.get("options") == "Currency":
            continue
        values = {str(row.get(name)) for row in rows if isinstance(row.get(name), str) and row.get(name)}
        if values:
            target = str(item["options"])
            shown = await _link_titles(erp, target, values)
            if int((await _meta_bundle(erp, target))[0].get("translated_doctype") or 0):
                said = await _translate(erp, sorted({shown.get(value, value) for value in values}), target)
                shown = {value: said.get(shown.get(value, value)) or shown.get(value, value) for value in values}
                shown = {value: text for value, text in shown.items() if text != value}
            titles[name] = shown

    display: dict[str, Any] = {}
    for name, item in plan.items():
        if item.get("hidden"):
            display[name] = {"hidden": True, **({"id": True} if item.get("id") else {})}
            continue
        words = translated.get(item.get("context"), {})
        label = item["label"] if item.get("raw_label") else words.get(item["label"]) or item["label"]
        column: dict[str, Any] = {"label": label[:40]}
        if item.get("raw_label"):
            column["raw_label"] = True
        fmt = _FORMATS.get(str(item.get("fieldtype") or ""))
        if fmt:
            column["format"] = fmt
        if item.get("fieldtype") == "Select":
            enum = {str(row.get(name)): words.get(str(row.get(name))) for row in rows if row.get(name) not in (None, "")}
            enum = {key: value for key, value in enum.items() if value and value != key}
            if enum:
                column["enum"] = enum
        elif item.get("fieldtype") == "Check":
            yes_no = translated.get(None, {})
            column["enum"] = {"1": yes_no.get("Yes") or "Yes", "0": yes_no.get("No") or "No"}
        elif item.get("currency_symbols"):
            column["enum"] = item["currency_symbols"]
        elif titles.get(name):
            column["enum"] = titles[name]
        display[name] = column
    source = doctype or report_name
    if source:
        display[SOURCE_KEY] = {"label": translated.get(None, {}).get(source) or source}
    return display


async def _translate(erp: Any, words: list[str], context: str | None) -> dict[str, str]:
    words = [word for word in words if word][:TRANSLATE_MAX_WORDS]
    if not words:
        return {}
    payload: dict[str, Any] = {"texts": words, "_lang": DISPLAY_LANGUAGE}
    if context:
        payload["context"] = context
    result = await erp.read_method("bizhub_erp.api.translate", **payload)
    return {str(key): str(value) for key, value in result.items() if isinstance(value, str)} if isinstance(result, Mapping) else {}


async def _currency_symbols(erp: Any, codes: set[str]) -> dict[str, str]:
    rows = await erp.list("Currency", fields=["name", "symbol"], filters=[["name", "in", sorted(codes)]], live=True)
    return {str(row["name"]): str(row["symbol"]) for row in rows if row.get("name") and row.get("symbol")}


async def _link_titles(erp: Any, doctype: str, names: set[str]) -> dict[str, str]:
    """照 frappe.desk.link_title：目标类型开了“链接显示标题”且有标题栏才换，标题和原值一样的不换。"""

    meta = (await _meta_bundle(erp, doctype))[0]
    title_field = str(meta.get("title_field") or "").strip()
    if not (int(meta.get("show_title_field_in_link") or 0) and title_field and title_field != "name"):
        return {}
    batch = sorted(names)[:LINK_TITLE_MAX_NAMES]
    rows = await erp.list(doctype, fields=["name", title_field], filters=[["name", "in", batch]], live=True)
    return {str(row["name"]): str(row[title_field]) for row in rows
            if row.get("name") and row.get(title_field) and str(row[title_field]) != str(row["name"])}
