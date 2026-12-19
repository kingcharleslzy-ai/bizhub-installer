"""规则地图：一页直读四类真源，现在真在生效的规矩是什么、在哪改（所有者 12-12 拍板）。

为什么改成这样（12-12）：原来的地图先爬代码（读单说明逐行、保存时检查连同助手一路带全），再请模型逐条写人话、
另一次模型核对，最后按坐标公式标“待下沉”。结果是两头都不准：核对随机判掉、待核条数来回跳，健康巡检为措辞
一轮轮开待办；“待下沉”把本来就该写在程序里的账本防线和 AI 技能标成假问题。所有者 12-12 定（e1567，
item 163 P2-6）：删掉爬码、模型互校和待下沉公式，只直读已有的四处正本，不另造脚本、缓存或门禁：

1. 账本自带设置：ERPNext 库存、财务、销售、采购设置的真实生效值，表单定制（Property Setter）里改过
   必填、只读、提交后可改的栏，启用中的定价规则。经现有只读客户端现读，每条带 ERPNext 里的去处。
2. 账本事务防线：扩展包在 ERPNext 官方钩子 ``doc_events`` 里登记、能让保存/提交/作废失败的检查，
   说明取检查函数自己写的第一段中文说明。只认登记了的钩子，不顺着助手往下爬。
3. AI 技能与阈值：前台团队岗位手册和按需技能手册（SKILL.md）的名字和一句说明，各模块登记的关注阈值和
   本站覆盖后的当前值。
4. 企业厂规与词典：“给 AI 的说明”里企业负责人维护的人工段（自定义厂规），BizHub 受控词表按用途分组。
   新客户空站这一类为空，页面说“尚未录入”，不报错。

全部通用：企业私有层只提供数据（它自己的钩子登记、阈值登记、厂规文字和词表），这里不写任何企业名词。
"""

from __future__ import annotations

import ast
import asyncio
import logging
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable

logger = logging.getLogger(__name__)

_REPO_ROOT = Path(__file__).resolve().parents[4]

SOURCES: tuple[dict[str, str], ...] = (
    {"key": "official", "name_zh": "账本自带设置"},
    {"key": "guard", "name_zh": "账本事务防线"},
    {"key": "skill", "name_zh": "AI 技能与阈值"},
    {"key": "enterprise", "name_zh": "企业厂规与词典"},
)

# 账本自带设置里管“能不能这样记”的开关和比例（ERPNext 官方栏位，只读现值，不改）。
# 只列会拦单或改变记账结果的那几项：计价方法、负库存、超发超收、冻结、前后单必须挂上、同价、超额开票。
_SETTINGS: tuple[tuple[str, str, str, str], ...] = (
    # (设置单, 栏位, 中文名, 值的写法)
    ("Stock Settings", "valuation_method", "库存计价方法", "select"),
    ("Stock Settings", "allow_negative_stock", "允许负库存", "check"),
    ("Stock Settings", "allow_negative_stock_for_batch", "批次允许负库存", "check"),
    ("Stock Settings", "over_delivery_receipt_allowance", "超发、超收允许比例", "percent"),
    ("Stock Settings", "stock_frozen_upto", "库存冻结到", "text"),
    ("Stock Settings", "stock_auth_role", "冻结期内可改库存的角色", "text"),
    ("Stock Settings", "action_if_quality_inspection_is_rejected", "质检不合格时", "select"),
    ("Selling Settings", "so_required", "发货单、销售单必须先有销售订单", "yesno"),
    ("Selling Settings", "dn_required", "销售单必须先有发货单", "yesno"),
    ("Selling Settings", "maintain_same_sales_rate", "整条销售流程保持同一单价", "check"),
    ("Selling Settings", "validate_selling_price", "售价不得低于进价", "check"),
    ("Buying Settings", "po_required", "采购收货单、应付单必须先有采购订单", "yesno"),
    ("Buying Settings", "pr_required", "采购应付单必须先有收货单", "yesno"),
    ("Buying Settings", "maintain_same_rate", "整条采购流程保持同一单价", "check"),
    ("Accounts Settings", "over_billing_allowance", "超额开票允许比例", "percent"),
    ("Accounts Settings", "check_supplier_invoice_uniqueness", "供应商发票号不得重复", "check"),
    ("Accounts Settings", "unlink_payment_on_cancellation_of_invoice", "作废单据时自动解除收付款核销", "check"),
)
_SELECT_ZH = {"FIFO": "先进先出", "Moving Average": "移动加权平均", "LIFO": "后进先出", "Stop": "拦下", "Warn": "只提醒"}
_SETTING_NAME_ZH = {"Stock Settings": "库存设置", "Selling Settings": "销售设置", "Buying Settings": "采购设置",
                    "Accounts Settings": "财务设置"}

# 表单定制里管“能不能填、能不能改”的属性；默认值、显示顺序这类不算规矩，不列。
_PROPERTY_ZH: dict[str, dict[str, str]] = {
    "reqd": {"1": "改成必填", "0": "改成不必填"},
    "read_only": {"1": "改成只读", "0": "改成可填"},
    "allow_on_submit": {"1": "提交后仍可改", "0": "提交后不能改"},
    "unique": {"1": "不许重复", "0": "允许重复"},
    "set_only_once": {"1": "填了就不能再改", "0": "填了还能改"},
}

# 能让保存失败的钩子事件，及页面上的说法。
_BLOCKING_EVENTS = {"before_validate": "保存时拦", "validate": "保存时拦", "before_insert": "新建时拦",
                    "before_save": "保存时拦", "before_submit": "提交时拦", "before_cancel": "作废时拦",
                    "on_trash": "删除时拦"}


def _setting_value(kind: str, raw: Any) -> str:
    if raw in (None, ""):
        return "未设"
    if kind == "check":
        return "开" if int(raw or 0) else "关"
    if kind == "yesno":
        return "是" if str(raw) == "Yes" else "否"
    if kind == "percent":
        return f"{Decimal(str(raw)).normalize():f}%"
    if kind == "select":
        return _SELECT_ZH.get(str(raw), str(raw))
    return str(raw)


async def _official_rules(erp: Any) -> list[dict[str, Any]]:
    from .erpnext_client import document_label

    doctypes = list(dict.fromkeys(doctype for doctype, *_ in _SETTINGS))
    # 三处各读各的：一处读不到（比如没权限读表单定制）不连累另两处；三处全读不到才算这一类读不到。
    singles, setters, pricing = await asyncio.gather(
        asyncio.gather(*(erp.get(doctype, doctype) for doctype in doctypes)),
        erp.list("Property Setter", fields=["name", "doc_type", "field_name", "property", "value"],
                 filters=[["property", "in", sorted(_PROPERTY_ZH)]], order_by="doc_type asc", live=True),
        erp.list("Pricing Rule", fields=["name", "title", "apply_on", "selling", "buying"],
                 filters=[["disable", "=", 0]], order_by="priority desc", live=True),
        return_exceptions=True,
    )
    failed = [part for part in (singles, setters, pricing) if isinstance(part, BaseException)]
    if len(failed) == 3:
        raise failed[0]
    for part in failed:
        logger.warning("rule map official part unreadable: %s", part)
    singles = [] if isinstance(singles, BaseException) else singles
    setters = [] if isinstance(setters, BaseException) else setters
    pricing = [] if isinstance(pricing, BaseException) else pricing
    values = dict(zip(doctypes, singles))
    rules = [{
        "id": f"official:{doctype}:{field}", "source": "official", "title": label,
        "value": _setting_value(kind, values[doctype].get(field)), "tag": _SETTING_NAME_ZH.get(doctype, doctype),
        "say": "", "doctype": doctype, "name": "",
    } for doctype, field, label, kind in _SETTINGS if field in values.get(doctype, {})]
    for row in setters:
        meaning = _PROPERTY_ZH.get(str(row.get("property") or ""), {}).get(str(row.get("value") or ""))
        if not meaning:
            continue
        rules.append({
            "id": f"official:ps:{row['name']}", "source": "official",
            "title": f"{document_label(str(row.get('doc_type') or ''))} · {row.get('field_name') or ''}",
            "value": meaning, "tag": "表单定制", "say": "", "doctype": "Property Setter", "name": str(row["name"]),
        })
    for row in pricing:
        sides = "、".join(side for side, on in (("销售", row.get("selling")), ("采购", row.get("buying"))) if on)
        rules.append({
            "id": f"official:pr:{row['name']}", "source": "official", "title": str(row.get("title") or row["name"]),
            "value": "启用中", "tag": "定价规则", "say": sides, "doctype": "Pricing Rule", "name": str(row["name"]),
        })
    return rules


def _first_paragraph(text: str | None) -> str:
    return " ".join(line.strip() for line in str(text or "").strip().split("\n\n", 1)[0].splitlines()).strip()


def _guard_rules(configured: frozenset[str] | None) -> list[dict[str, Any]]:
    """扩展包在官方钩子 ``doc_events`` 里登记的拦截检查，说明取检查函数自己的第一段中文说明。

    ``configured`` 是本站企业规则包（站点配置 ``bizhub_profile_pack.nativeAttention``）里配了的规则类；
    检查开头靠 ``settings_for("<类>")`` 取规则、这一类本站没配就直接放行的，标“本站未启用”
    （12-12 审查：通用空站不能说“会拦”）。只认这一种写明的开关，不从代码形状猜别的。
    读不到本站规则包时为 None，只列不判。
    """

    from .erpnext_client import document_label

    rules: list[dict[str, Any]] = []
    for hooks in sorted((_REPO_ROOT / "erpnext_apps").glob("*/*/hooks.py")):
        app = hooks.parent.name
        try:
            tree = ast.parse(hooks.read_text(encoding="utf-8"))
            events = next(ast.literal_eval(node.value) for node in tree.body if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == "doc_events" for target in node.targets))
        except (OSError, SyntaxError, ValueError, StopIteration):
            continue
        for doctype, handlers in sorted(events.items()):
            if doctype == "*" or not isinstance(handlers, dict):
                continue
            for event, targets in handlers.items():
                if event not in _BLOCKING_EVENTS:
                    continue
                for dotted in [targets] if isinstance(targets, str) else list(targets or ()):
                    function = _hook_function(str(dotted))
                    if function is None:
                        continue
                    say, throws, scopes = function
                    if not throws or not say:
                        continue
                    off = configured is not None and bool(scopes) and not scopes & configured
                    rules.append({
                        "id": f"guard:{doctype}:{event}:{dotted}", "source": "guard",
                        "title": f"{document_label(doctype)}{_BLOCKING_EVENTS[event]}", "say": say,
                        "value": "本站未启用" if off else "", "tag": "通用扩展包" if app == "bizhub_erp" else "企业扩展包",
                        "doctype": "", "name": "",
                    })
    return rules


def _hook_function(dotted: str) -> tuple[str, bool, frozenset[str]] | None:
    """``bizhub_erp.money_common.check_duplicate_payment`` → (第一段说明, 会不会抛错拦下, 按哪几类企业规则生效)。

    会不会拦：看被登记的函数和它在同一文件里调到的函数（检查常把抛错交给同文件的小函数，12-12 审查：
    生产轮次的工序核对就在同文件的 ``normalize_stages`` 里抛），不跨文件往下读。
    """

    app, *module, name = dotted.split(".")
    base = _REPO_ROOT / "erpnext_apps" / app / app
    for path in (base.joinpath(*module).with_suffix(".py"), base.joinpath(*module, "__init__.py")):
        if not path.is_file():
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, ValueError):
            return None
        functions = {node.name: node for node in tree.body if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
        if name not in functions:
            return None
        seen, queue, throws = set(), [name], False
        while queue:
            current = queue.pop()
            if current in seen:
                continue
            seen.add(current)
            for item in ast.walk(functions[current]):
                if isinstance(item, ast.Call):
                    called = getattr(item.func, "attr", getattr(item.func, "id", ""))
                    throws = throws or called == "throw"
                    if isinstance(item.func, ast.Name) and called in functions:
                        queue.append(called)
        # 按哪类企业规则生效：只看被登记的函数自己开头取的规则（直接 settings_for，或一行包装如 _growth_config()）。
        # 深处小函数顺带读规则（比如推算预计日）不算开关：生产轮次的工序核对不管配没配生长规则都拦。
        scopes: set[str] = set()
        for item in ast.walk(functions[name]):
            if not isinstance(item, ast.Call) or not isinstance(item.func, ast.Name):
                continue
            target = functions.get(item.func.id)
            wrapper = target is not None and len(target.body) == 1 and isinstance(target.body[0], ast.Return)
            for call in [item, *(ast.walk(target) if wrapper else ())]:
                if (isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "settings_for"
                        and call.args and isinstance(call.args[0], ast.Constant)):
                    scopes.add(str(call.args[0].value))
        return _first_paragraph(ast.get_docstring(functions[name])), throws, frozenset(scopes)
    return None


async def _configured_scopes(erp: Any) -> frozenset[str] | None:
    """本站企业规则包里配了的规则类（扩展包自带的开机读口 ``desktop_boot`` 原样带回站点配置）。"""

    try:
        boot = await erp.read_method_get("bizhub_erp.api.desktop_boot")
    except Exception as exc:  # noqa: BLE001 - 读不到就只列防线、不判本站开没开
        logger.warning("profile pack unreadable for rule map: %s", exc)
        return None
    pack = boot.get("bizhub_profile_pack") if isinstance(boot, dict) else None
    native = pack.get("nativeAttention") if isinstance(pack, dict) else None
    return frozenset(key for key, value in (native if isinstance(native, dict) else {}).items() if value)


async def _skill_rules(can_read: Callable[[str], bool]) -> list[dict[str, Any]]:
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.agent_attention.public import attention_policy, module_label
    from backend.modules.platform.agent_runtime.public import (
        get_owner_threshold,
        list_owner_threshold_defaults,
        load_owner_thresholds,
    )

    # 经运行时能力登记读技能目录：platform.agent_interface 依赖本模块，不能反过来静态导入。
    summaries = get_runtime_registry().resolve_capability("platform.agent_interface.read", "skill_summaries")
    rules = []
    for row in summaries():
        # 技能手册的说明写成“名字：做什么”，冒号前就是中文名；岗位手册另有中文名。
        head, _, rest = str(row["description"]).partition("：")
        title, say = (row["name_zh"], row["description"]) if row["name_zh"] else (head, rest) if rest else (row["name"], head)
        rules.append({"id": f"skill:{row['name']}", "source": "skill", "title": title, "say": say, "value": "",
                      "tag": "岗位手册" if row["kind"] == "bot" else "技能手册", "doctype": "", "name": ""})
    try:
        await load_owner_thresholds(None)
        overrides_read = True
    except Exception as exc:  # noqa: BLE001 - 读不到本站改过的值：照登记默认值列，并写明没核实（12-12 审查）
        logger.warning("owner thresholds unreadable for rule map: %s", exc)
        overrides_read = False
    # 阈值按模块读权限筛：这位登录看不了某模块的待办，也不给看它的阈值（和异常规则同一张权限表）。
    nav = attention_policy().nav_badges
    permissions = dict(nav.module_permissions) if nav is not None else {}
    for module_id, specs in sorted(list_owner_threshold_defaults().items()):
        permission = permissions.get(module_id) or permissions.get(module_id.removesuffix("_extensions"))
        if permission and not can_read(permission):
            continue
        for key, spec in specs.items():
            default = spec.get("value")
            current = get_owner_threshold(module_id, key, default) if overrides_read else default
            unit = str(spec.get("unit") or "")
            say = ("本站改过的值这次没读到，这是登记默认值" if not overrides_read
                   else "" if current == default else f"登记默认 {_threshold_text(default, unit)}，本站已改")
            rules.append({
                "id": f"threshold:{module_id}:{key}", "source": "skill", "title": str(spec.get("note") or key),
                "value": _threshold_text(current, unit), "tag": " · ".join(filter(None, (_module_name(module_label, module_id), "阈值"))),
                "say": say, "doctype": "", "name": "",
            })
    return rules


def _module_name(module_label: Any, module_id: str) -> str:
    """模块的中文名；企业扩展模块按惯例叫“<通用模块>_extensions”，没单独登记名字时用它扩展的那个通用模块的名字。
    都没有中文名的给空串（页面只写“阈值”，不露程序名）。"""

    for candidate in (module_id, module_id.removesuffix("_extensions")):
        label = module_label(candidate)
        if label and label != candidate:
            return label
    return ""


def _threshold_text(value: Any, unit: str) -> str:
    if unit == "yyyymmdd" and len(str(value)) == 8:
        text = str(value)
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    if isinstance(value, Decimal):
        value = f"{value.normalize():f}"
    return f"{value} {unit}".strip()


async def _enterprise_rules(erp: Any) -> list[dict[str, Any]]:
    from .erpnext_agent_map import extract_manual_instructions

    # 整段原文直读（不走给模型的说明读口：那里有长度上限，截断后会把生成段当成厂规）。
    full = await erp.read_method("frappe.client.get_single_value", doctype="System Settings", field="agent_instructions")
    lines = [line.strip().lstrip("-•·*").strip() for line in extract_manual_instructions(str(full or "")).splitlines()]
    rules = [{
        "id": f"manual:{index}", "source": "enterprise", "title": line, "say": "", "value": "", "tag": "自定义厂规",
        "doctype": "System Settings", "name": "",
    } for index, line in enumerate(line for line in lines if line)]
    words = await erp.list("BizHub Vocabulary", fields=["purpose", "display_name"], filters=[["disabled", "=", 0]],
                           order_by="purpose asc", live=True)
    by_purpose: dict[str, list[str]] = {}
    for row in words:
        by_purpose.setdefault(str(row.get("purpose") or ""), []).append(str(row.get("display_name") or ""))
    for purpose, names in by_purpose.items():
        rules.append({
            "id": f"vocabulary:{purpose}", "source": "enterprise", "title": purpose, "say": "、".join(names),
            "value": f"{len(names)} 个", "tag": "词表", "doctype": "BizHub Vocabulary", "name": "",
        })
    return rules


async def _read(label: str, reader: Any) -> list[dict[str, Any]] | None:
    """一类读不到不拖垮整页：如实记下这类“读不到”，其余照常显示。"""

    try:
        return list(await reader)
    except Exception as exc:  # noqa: BLE001
        logger.warning("rule map source %s unreadable: %s", label, exc)
        return None


async def build_rule_map(*, can_read: Callable[[str], bool]) -> dict[str, Any]:
    """四类真源各读一次，合成一张规矩清单。不缓存、不核对、不打分：读到什么就是什么。"""

    from .erpnext_client import ErpClient

    async def guards() -> list[dict[str, Any]]:
        return _guard_rules(await _configured_scopes(erp))

    erp = ErpClient.from_settings()
    try:
        official, guard, skill, enterprise = await asyncio.gather(
            _read("official", _official_rules(erp)),
            _read("guard", guards()),
            _read("skill", _skill_rules(can_read)),
            _read("enterprise", _enterprise_rules(erp)),
        )
    finally:
        await erp.close()
    read = {"official": official, "guard": guard, "skill": skill, "enterprise": enterprise}
    return {
        "contract": "rule_map.four_sources.v1",
        "sources": [{**source, "count": len(read[source["key"]] or ()), "unreadable": read[source["key"]] is None}
                    for source in SOURCES],
        "rules": [rule for source in SOURCES for rule in read[source["key"]] or ()],
    }


__all__ = ["SOURCES", "build_rule_map"]
