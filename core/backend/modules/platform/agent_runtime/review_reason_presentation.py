"""复核“人话原因”的统一翻译口（创建 Review 与读取历史 Review 共用）。

主句永远由本文件的固定程序从结构化事实生成：哪一行（第 N 条 + 行身份）、
哪个字段（登记过的中文名）、看到的值、系统先填的值、要你做什么。
整条记录级的问题不说字段名，直接说“这条记录”。结构化事实的来源只有四类，
按优先级依次取用：

1. ``risk.observed_value`` 的结构化键（生产者在产生冲突处写入）；
2. ``risk.audit`` / ``formal_context_summary`` 里的结构化 JSON（如
   ``growth_owner_checks``，键是规则号、炉号、工序，不是散文）——由所属
   模块登记的规则渲染器翻译；
3. 该 risk 所属决策的 Owner payload（行身份、系统先填的值；关系查无命中时
   字段自己的值也进主句）与
   ``evidence.visual_verification.blind_reads`` / ``field_evidence``
   （读不清、两次读值不一致时原图上看到什么）；
4. 都没有时只出大白话标题（按原因代码 + 字段中文名套模板）。

各业务模块登记的东西（不写进平台层）：

- 单据目录 ``DocumentTypeSpec.field_labels_zh``（record_type 与 doc_type
  同名时直接用）与 ``review_row_identity_fields``；
- ``AgentContribution.review_field_labels_zh`` /
  ``review_row_identity_fields``（目录覆盖不到的记录类型）；
- ``AgentContribution.review_value_labels_zh``：枚举值的中文标签
  （如生长日报 worksheet_kind：today_work=今日工作）；
- ``AgentContribution.review_rule_renderers_zh``：Owner 冲突规则 id →
  中文句式渲染器，句式用结构化参数（炉号、工序、候选单号）填。

值的显示一律经过 :func:`format_review_value`：列表用“、”连接，字典拼成
带中文字段名的短语，登记过的枚举值翻成中文，翻不出来的内部标识符不显示
原文。智能体自写的 ``formal_context_summary`` 只在是干净中文（无英文标识
符、无 JSON 片段）时以“系统说明：……”放进 ``audit_note_zh``，不进主句。
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Literal, Mapping


# 平台层只保留与客户无关的通用词；业务字段中文名由各模块登记。
GENERIC_FIELD_LABELS_ZH: dict[str, str] = {
    "material_opening_quantity": "期初在外数量",
    "material_sent_quantity": "累计发出数量",
    "material_returned_quantity": "累计收回数量",
    "material_outstanding_quantity": "在外结存数量",
    "material_loss_quantity": "损耗报废数量",
    "material_opening_attribution": "期初结存归属",
    "material_event_type": "委外发出收回或借还类型",
    "crystal_id": "晶体编号",
    "furnace_no": "炉号",
    "furnace_nos": "炉号",
    "weight_g": "重量",
    "quantity": "数量",
    "unit": "单位",
    "customer_name": "客户",
    "supplier_name": "供应商",
    "vendor_name": "供应商",
    "processor_name": "加工方",
    "phone": "手机号",
    "tracking_no": "物流单号",
    "po_number": "PO 号",
    "business_date": "业务日期",
    "spec": "规格",
    "quality": "质量",
    "stage": "工序",
    "crystal_type": "晶体类型",
    "item_name": "品名",
    "item_code": "编号",
    "items": "明细",
    "entries": "明细",
    "lines": "明细",
    "notes": "备注",
    "note": "备注",
    "reason": "原因",
    "date": "日期",
    "event_date": "日期",
    "inbound_date": "入库日期",
    "operator": "经办人",
    "carrier": "承运商",
    "amount": "金额",
    "total_amount": "总金额",
    "line_amount": "行金额",
    "unit_price": "单价",
    "price_expression": "价格写法",
    "tax_mode": "计税方式",
    "tax_rate": "税率",
    "business_classification": "业务分类",
    "worksheet_kind": "表单类别",
    "crystal_system": "晶体系统",
    "document_role": "单据角色",
    "shipment_num": "发货序号",
    "packing_slip_no": "装箱单号",
    "customer_order_no": "客户订单号",
    "recipient_name": "收件人",
    "recipient_phone": "收件人手机号",
    "recipient_address": "收件地址",
    "logistics_requirement": "物流要求",
    "announced_total_weight_g": "报出总重量",
    "event_type": "业务类型",
    "material_source": "物料来源",
    "inventory_effect": "库存方向",
    "logistics_mode": "物流方式",
    "source_procurement_batch_id": "采购批次",
    "category": "类别",
    "asset_code": "资产编号",
    "commercial_purpose": "业务用途",
    "fulfillment_status": "履约状态",
    "direction": "方向",
    "location": "库位",
    "batch_no": "批次号",
    "invoice_no": "发票号",
    "payer_name": "付款方",
    "payee_name": "收款方",
    "currency": "币种",
    "reference_no": "参考号",
    "payment_date": "付款日期",
    "payment_method": "付款方式",
    "ship_date": "发货日期",
    "product_name": "品名",
    "returned_quantity": "退货数量",
    "sold_quantity": "销售数量",
    "weight": "重量",
    "outbound_weight_g": "外发重量",
    "return_weight_g": "回库重量",
    "quantity_text": "数量",
    "item_summary": "物品摘要",
    "event_id": "事件号",
    "status": "状态",
    "sent_date": "发出日期",
    "sent_quantity": "发出数量",
    "received_quantity": "收回数量",
    "remaining_quantity": "剩余数量",
    # 平台共享记录类型（纠错关系、ignore）里的字段与通用单据词。
    "target_source_ref": "要纠正的原记录",
    "correction_ref": "纠错引用",
    "unresolved_handwritten_business_content": "手写内容",
    "reference_tracking_no": "参考运单号",
    # 邮件类记录类型的通用字段词（记录类型归各模块，字段词与客户无关）。
    "message_date": "消息日期",
    "subject": "主题",
    "sender": "发件人",
    "summary": "内容摘要",
    "requires_reply": "需要回复",
    "attachment_refs": "附件",
    "requested_delivery_date": "要求交期",
    "customer_arrival_date": "客户到货日期",
    "dispatch_date": "发货日期",
    "dispatch_status": "寄出状态",
    "return_disposition": "退货方式",
    "rejected_quantity": "拒收数量",
    "rejected_weight_g": "拒收重量",
    "deduction_percentage": "扣减比例",
    "physical_return_required": "是否退实物",
    "original_weight_g": "原发重量",
    "invoice_number": "发票号",
    "invoice_date": "开票日期",
    "seller_name": "销售方",
    "buyer_name": "购买方",
    "tax_amount": "税额",
    "part_number": "料号",
    "line_no": "行号",
}

OBSERVED_VALUE_LABELS_ZH: dict[str, str] = {
    "source_original": "原消息",
    "formal_candidate": "系统记的",
    "current_candidate": "系统当前先按",
    "formal_candidates": "能对上的记录",
    "expected_identity": "按顺序应是",
    "expected_next_identity": "按顺序下一编号",
    "previous_formal_inbound": "最近正式入库",
    "allowed_identity_candidates": "允许的编号",
    "primary": "主读",
    "blind": "独立盲读",
    "required_format": "要求格式",
    "expected_label_count": "应有标签数",
    "detected_label_count": "识别标签数",
    "visible_label_count": "原图标签数",
    "returned_label_count": "模型返回标签数",
    "source_weight_g": "原图重量",
    "maximum_weight_g": "允许上限",
    "crystal_type": "晶体类型",
    "commercial_purpose": "业务用途",
    "conflicting_fields": "冲突字段",
    "notes_fragment": "文字数字",
    "notes_segment": "原文段落",
    "numeric_value": "数值",
    "unit": "单位",
}

# 这些“字段名”太泛，不能当具体字段说：整条记录级的问题改说“这条记录”。
RECORD_LEVEL_LABELS_ZH = frozenset({"字段", "明细", "原因"})
RECORD_SUBJECT_ZH = "这条记录"

INDEXED_FIELD_PATTERN = re.compile(r"(?:^|\.)([^.\[]+)\[(\d+)\](?:\.|$)")
FIELD_PATH_PATTERN = re.compile(
    r"^(?:(?P<collection>[A-Za-z_]+)\[(?P<index>\d+)\]\.)?(?P<leaf>[A-Za-z_]+)$"
)
UNKNOWN_FIELD_LABEL_ZH = "字段"
_CHINESE_NOTE_RE = re.compile(r"[一-鿿]")
_ENGLISH_IDENTIFIER_RE = re.compile(r"[A-Za-z_][A-Za-z_0-9]{2,}")
# 内部枚举值（today_work、in_stock 这类蛇形命名，以及 received 这种单词枚举）
# 没有登记中文时不显示原文。
_INTERNAL_VALUE_RE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")
# 字典值拼短语时先说日期/主体，再说规格、数量，最后说状态。
_DICT_KEY_ORDER = (
    "business_date",
    "customer_name",
    "vendor_name",
    "processor_name",
    "item_name",
    "crystal_type",
    "spec",
    "sent_date",
    "coating_order_id",
    "subcontracting_order",
    "sent_quantity",
    "received_quantity",
    "remaining_quantity",
    "status",
    "quantity",
    "weight_g",
    "notes",
)

# 大白话标题模板：{head} 为“第N条 身份的字段”或具体字段名；记录级用 record 句。
PLAIN_REVIEW_TITLES_ZH: dict[str, tuple[str, str]] = {
    "visual_value_unreadable": ("{head}看不清", "这张图有内容看不清"),
    "visual_value_conflict": ("{head}两次读得不一样", "这张图有内容两次读得不一样"),
    "source_text_conflict": ("{head}前后说法不一致", "这条记录前后说法不一致"),
    "source_required_field_missing": ("{head}原消息里没写", "这条记录原消息里没写全"),
    "master_data_ambiguous": ("{head}在系统里找不到唯一对应", "这条记录的信息在系统里找不到唯一对应"),
    "formal_relation_ambiguous": (
        "{head}能对上好几条已有记录，定不了是哪一条",
        "这条记录能对上好几条已有记录，定不了是哪一条",
    ),
    "formal_relation_multiple_matches": (
        "{head}能对上好几条已有记录，定不了是哪一条",
        "这条记录能对上好几条已有记录，定不了是哪一条",
    ),
    "party_role_record_type_mismatch": (
        "{head}的身份和这类记录对不上",
        "这方的身份和这类记录对不上",
    ),
    "missing_item_detail": ("{head}缺装箱单或逐件明细", "这条记录缺装箱单或逐件明细"),
    "owner_lifecycle_conflict": ("{head}和系统里已有的记录对不上", "这条记录和系统里已有的记录对不上"),
    "duplicate_identity_conflict": ("{head}和已有记录重复但内容不一样", "这条记录和已有记录重复但内容不一样"),
    "business_direction_conflict": (
        "{head}分不清是进还是出（收还是付）",
        "这条记录分不清是进还是出（收还是付）",
    ),
    "numeric_closure_failed": ("{head}的数加起来对不上", "这条记录的数加起来对不上"),
    "formal_state_conflict": (
        "{head}在检查之后系统里的数据又变了，需要重新确认",
        "这条记录在检查之后系统里的数据又变了，需要重新确认",
    ),
}

PLAIN_REVIEW_ACTIONS_ZH: dict[str, tuple[str, str]] = {
    "visual_value_unreadable": (
        "请对照原图确认；对就直接保存，不对就改这一格。",
        "请对照原图确认；对就直接保存，不对就改。",
    ),
    "visual_value_conflict": (
        "请对照原图，选对的那个。",
        "请对照原图，选对的那个。",
    ),
    "source_text_conflict": (
        "请对照原消息和原图，确认{head}以哪个说法为准。",
        "请对照原消息和原图，确认以哪个说法为准。",
    ),
    "source_required_field_missing": (
        "请补上{head}的值（看原消息或原图）。",
        "请补上这条记录缺的内容。",
    ),
    "master_data_ambiguous": (
        "请从系统已有记录里选一个；确实是新的就确认新建。",
        "请从系统已有记录里选一个；确实是新的就确认新建。",
    ),
    "formal_relation_ambiguous": (
        "请确认{head}对应哪一条已有记录。",
        "请确认这条记录对应哪一条已有记录。",
    ),
    "formal_relation_multiple_matches": (
        "请确认{head}对应哪一条已有记录。",
        "请确认这条记录对应哪一条已有记录。",
    ),
    "party_role_record_type_mismatch": (
        "请确认按这方身份应记成哪类单据，或补上它的正式信息。",
        "请确认按这方身份应记成哪类单据，或补上它的正式信息。",
    ),
    "missing_item_detail": (
        "请补装箱单或逐件明细，或说明对应哪次已有出入库。",
        "请补装箱单或逐件明细，或说明对应哪次已有出入库。",
    ),
    "owner_lifecycle_conflict": (
        "请核对{head}和已有记录，确认哪边是对的。",
        "请核对这条记录和已有记录，确认哪边是对的。",
    ),
    "duplicate_identity_conflict": (
        "请确认这次和已有记录是不是同一件事；不是的话写明区别。",
        "请确认这次和已有记录是不是同一件事；不是的话写明区别。",
    ),
    "business_direction_conflict": (
        "请确认这条是进还是出（收还是付）。",
        "请确认这条是进还是出（收还是付）。",
    ),
    "numeric_closure_failed": (
        "请核对数字，把对不上的那几格改对。",
        "请核对数字，把对不上的地方改对。",
    ),
    "formal_state_conflict": (
        "请按系统里最新的数据重新确认一次。",
        "请按系统里最新的数据重新确认一次。",
    ),
}


@dataclass(frozen=True)
class ReviewRulePresentation:
    """Owner-provided wording and explicit answer semantics for one risk."""

    reason: str
    action: str
    question_intent: Literal["value_correction", "evidence_request"] = "value_correction"


@dataclass(frozen=True)
class ReviewSentenceContext:
    """翻译一条 risk 所需的决策上下文（创建与读取投影都提供同样的键）。"""

    record_type: str = ""
    agent_name: str | None = None
    owner_payload: Mapping[str, Any] | None = None
    evidence: Mapping[str, Any] | None = None


def _installed_contracts() -> Any | None:
    try:
        from .business_agent_registry import agent_contracts

        return agent_contracts()
    except Exception:
        return None


def _doc_spec(record_type: str) -> Any | None:
    text = str(record_type or "").strip()
    if not text:
        return None
    try:
        from backend.kernel.runtime.public import document_catalog

        return document_catalog().spec_for(text)
    except Exception:
        return None


def review_field_labels(record_type: str) -> dict[str, str]:
    """该记录类型的字段中文名：单据目录登记优先，模块补充登记次之。"""

    labels: dict[str, str] = {}
    spec = _doc_spec(record_type)
    if spec is not None:
        labels.update(
            {
                str(key): str(value)
                for key, value in (spec.field_labels_zh or {}).items()
                if str(value or "").strip()
            }
        )
    contracts = _installed_contracts()
    if contracts is not None:
        labels.update(contracts.review_field_labels_zh.get(record_type) or {})
    return labels


def review_row_identity_fields(
    record_type: str,
    collection: str,
) -> tuple[str, ...]:
    spec = _doc_spec(record_type)
    if spec is not None:
        fields = (spec.review_row_identity_fields or {}).get(collection)
        if fields:
            return tuple(str(item) for item in fields)
    contracts = _installed_contracts()
    if contracts is not None:
        fields = (contracts.review_row_identity_fields).get(
            (record_type, collection)
        )
        if fields:
            return fields
    return ()


def review_value_labels(
    record_type: str,
    field: str,
) -> dict[str, str]:
    """模块登记的枚举值中文标签（如 worksheet_kind 的 today_work）。"""

    contracts = _installed_contracts()
    if contracts is None:
        return {}
    labels = contracts.review_value_labels_zh.get(
        (str(record_type or "").strip(), str(field or "").strip())
    )
    return dict(labels or {})


def _leaf_field(field: Any) -> str:
    value = str(field or "").strip()
    leaf = value.replace("[]", "").rsplit(".", 1)[-1]
    return re.sub(r"\[\d+\]$", "", leaf)


def _field_label_base(field: Any, *, record_type: str = "") -> str:
    leaf = _leaf_field(field)
    label = review_field_labels(record_type).get(leaf) if record_type else None
    if not label:
        label = GENERIC_FIELD_LABELS_ZH.get(leaf, UNKNOWN_FIELD_LABEL_ZH)
    return label


def field_label_zh(
    field: Any,
    *,
    record_type: str = "",
) -> str:
    """字段中文名（带“第 N 条”行号）；记录级问题返回“这条记录”，不出现英文。"""

    value = str(field or "").strip()
    if not value:
        return RECORD_SUBJECT_ZH
    label = _field_label_base(value, record_type=record_type)
    if label in RECORD_LEVEL_LABELS_ZH or label == UNKNOWN_FIELD_LABEL_ZH:
        return RECORD_SUBJECT_ZH
    indexed = INDEXED_FIELD_PATTERN.search(value)
    if indexed:
        return f"第{int(indexed.group(2)) + 1}条{label}"
    return label


def _row_and_leaf(field: Any) -> tuple[str, int | None, str]:
    value = str(field or "").strip()
    match = FIELD_PATH_PATTERN.match(value)
    if match is None:
        return "", None, value.replace("[]", "").rsplit(".", 1)[-1]
    return (
        match.group("collection") or "",
        int(match.group("index")) if match.group("index") is not None else None,
        match.group("leaf") or "",
    )


def _identity_text(value: Any) -> str | None:
    if isinstance(value, (str, int, float)) and str(value).strip():
        return str(value).strip()
    return None


def row_subject_zh(
    field: Any,
    *,
    record_type: str = "",
    owner_payload: Mapping[str, Any] | None = None,
    exclude_leaf: str | None = None,
) -> str:
    """“第 N 条 K20-237”式的行身份；没有行或没有身份时退回“第 N 条”。"""

    collection, index, _leaf = _row_and_leaf(field)
    if not collection or index is None:
        return ""
    row: Any = None
    payload_rows = (
        (owner_payload or {}).get(collection)
        if isinstance(owner_payload, Mapping)
        else None
    )
    if isinstance(payload_rows, list) and 0 <= index < len(payload_rows):
        row = payload_rows[index]
    ordinal = f"第{index + 1}条"
    if not isinstance(row, Mapping):
        return ordinal

    def collect(excluded: str | None) -> list[str]:
        parts: list[str] = []
        for name in review_row_identity_fields(record_type, collection):
            if name == excluded:
                continue
            value = row.get(name)
            if isinstance(value, list):
                numbers = [str(item) for item in value if _identity_text(item)]
                if numbers:
                    # 列表身份用登记的字段中文名领起（如“炉号 67、70”），通用层不写业务量词。
                    label = review_field_labels(record_type).get(name, "")
                    parts.append(f"{label} {'、'.join(numbers)}".strip())
                    continue
            text = _identity_text(value)
            if text and (parts or text != str(index + 1)):
                # 行号字段（如 PO 行号 1）与“第 N 条”同值时不再重复写一遍。
                parts.append(text)
            if len(parts) >= 2:
                break
        return parts

    # 先不用当前字段当身份（避免“晶体号 X 的晶体号”式重复）；行只剩它时再退回用它。
    identity_parts = collect(exclude_leaf) or collect(None)
    if not identity_parts:
        return ordinal
    return f"{ordinal} {' '.join(identity_parts)}"


@dataclass(frozen=True)
class ReviewSubject:
    """主句的主语：行身份 + 字段中文名，或记录级“这条记录”。"""

    subject: str  # “第5条 K20-237”或“这条记录”
    label: str  # 具体字段中文名；记录级为空
    head: str  # “第5条 K20-237的重量”/“重量”/“这条记录”
    has_field: bool


def review_subject(
    field: Any,
    *,
    record_type: str = "",
    owner_payload: Mapping[str, Any] | None = None,
) -> ReviewSubject:
    label_base = _field_label_base(field, record_type=record_type)
    record_level = (
        not str(field or "").strip()
        or label_base in RECORD_LEVEL_LABELS_ZH
        or label_base == UNKNOWN_FIELD_LABEL_ZH
    )
    if record_level:
        return ReviewSubject(
            subject=RECORD_SUBJECT_ZH, label="", head=RECORD_SUBJECT_ZH, has_field=False
        )
    subject = row_subject_zh(
        field,
        record_type=record_type,
        owner_payload=owner_payload,
        exclude_leaf=_leaf_field(field),
    )
    head = f"{subject}的{label_base}" if subject else label_base
    return ReviewSubject(
        subject=subject or "", label=label_base, head=head, has_field=True
    )


def plain_review_title_zh(code: str, subject: ReviewSubject) -> str:
    templates = PLAIN_REVIEW_TITLES_ZH.get(str(code or ""))
    if templates is None:
        return ""
    template = templates[0] if subject.has_field else templates[1]
    return template.format(head=subject.head)


def plain_review_action_zh(code: str, subject: ReviewSubject) -> str:
    templates = PLAIN_REVIEW_ACTIONS_ZH.get(str(code or ""))
    if templates is None:
        return ""
    template = templates[0] if subject.has_field else templates[1]
    return template.format(head=subject.head)


def _payload_value(
    owner_payload: Mapping[str, Any] | None,
    field: Any,
) -> Any:
    value: Any = owner_payload
    for part in str(field or "").split("."):
        match = re.fullmatch(r"([A-Za-z_]+)(?:\[(\d+)\])?", part)
        if value is None or match is None:
            return None
        if not isinstance(value, Mapping):
            return None
        value = value.get(match.group(1))
        index = match.group(2)
        if index is not None:
            if not isinstance(value, list) or int(index) >= len(value):
                return None
            value = value[int(index)]
    return value


def format_review_value(
    value: Any,
    *,
    record_type: str = "",
    field: str = "",
) -> str:
    """把结构化值翻成给人看的中文字符串。

    列表用“、”连接；字典用中文字段名拼短语；登记过的枚举值翻成中文；
    没登记的内部标识符（today_work 这类蛇形命名）返回空串，不显示原文。
    """

    if value is None:
        return ""
    if isinstance(value, bool):
        return "是" if value else "否"
    if isinstance(value, (list, tuple)):
        parts = [
            format_review_value(item, record_type=record_type, field=field)
            for item in value
        ]
        return "、".join(part for part in parts if part)
    if isinstance(value, Mapping):
        return _format_value_dict(value, record_type=record_type)
    if isinstance(value, float) and value.is_integer():
        text = str(int(value))
    else:
        text = str(value).strip()
    if not text:
        return ""
    if _INTERNAL_VALUE_RE.fullmatch(text):
        return review_value_labels(record_type, field).get(text, "")
    return text


def _format_value_dict(value: Mapping[str, Any], *, record_type: str) -> str:
    labels = review_field_labels(record_type) if record_type else {}
    keys = [key for key in _DICT_KEY_ORDER if key in value]
    keys.extend(key for key in value if key not in keys)
    parts: list[str] = []
    for key in keys:
        key_label = labels.get(key) or GENERIC_FIELD_LABELS_ZH.get(key)
        if not key_label:
            # 翻不出中文名的键（eligible 这类内部标记）整对跳过。
            continue
        item = format_review_value(
            value.get(key), record_type=record_type, field=key
        )
        if item:
            parts.append(f"{key_label} {item}")
    return "，".join(parts)


def _format_value(value: Any, *, record_type: str = "", field: str = "") -> str:
    text = format_review_value(value, record_type=record_type, field=field)
    return text or "未提供"


def _quoted(value: Any, *, record_type: str = "", field: str = "") -> str:
    return f"“{_format_value(value, record_type=record_type, field=field)}”"


def _field_matches(read_field: Any, field: Any) -> bool:
    left = str(read_field or "").strip()
    right = str(field or "").strip()
    if not left or not right:
        return False
    if left == right:
        return True
    left_parts = _row_and_leaf(left)
    right_parts = _row_and_leaf(right)
    return left_parts == right_parts


def _matching_blind_read(
    evidence: Mapping[str, Any] | None,
    field: Any,
) -> dict[str, Any] | None:
    visual = (
        evidence.get("visual_verification")
        if isinstance(evidence, Mapping)
        else None
    )
    reads = visual.get("blind_reads") if isinstance(visual, dict) else None
    if not isinstance(reads, list):
        return None
    for read in reads:
        if isinstance(read, dict) and _field_matches(read.get("field"), field):
            return read
    return None


def _matching_field_evidence(
    evidence: Mapping[str, Any] | None,
    field: Any,
) -> dict[str, Any] | None:
    rows = (
        evidence.get("field_evidence")
        if isinstance(evidence, Mapping)
        else None
    )
    if not isinstance(rows, list):
        return None
    for row in rows:
        if isinstance(row, dict) and _field_matches(row.get("field"), field):
            return row
    return None


def _blind_seen_text(read: Mapping[str, Any] | None) -> str | None:
    if read is None:
        return None
    reread = read.get("targeted_reread")
    for source in (
        reread if isinstance(reread, Mapping) else {},
        read,
    ):
        for key in ("visible_text", "read_value", "primary_raw_value", "raw_value"):
            text = _identity_text(source.get(key))
            if text:
                return text
    return None


def _evidence_seen_text(
    context: ReviewSentenceContext,
    field: Any,
) -> str | None:
    """该字段在原图/原消息上可见的文字（盲读与图面证据都算）。"""

    seen = _blind_seen_text(_matching_blind_read(context.evidence, field))
    if seen:
        return seen
    row = _matching_field_evidence(context.evidence, field)
    if row is not None:
        for key in ("visible_text", "raw_value", "read_value"):
            text = _identity_text(row.get(key))
            if text:
                return text
    return None


def _observed_scalar_texts(
    observed: Mapping[str, Any],
    *,
    record_type: str,
) -> list[str]:
    """observed 里能直接给人看的值（数字或中文，过滤 unknown 这类占位词）。"""

    texts: list[str] = []

    def collect(value: Any) -> None:
        if len(texts) >= 3:
            return
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            text = format_review_value(value, record_type=record_type)
            if text and re.search(r"[0-9一-鿿]", text):
                texts.append(text)
        elif isinstance(value, (list, tuple)):
            for item in value:
                collect(item)

    for value in observed.values():
        collect(value)
    return [
        text if len(text) <= 40 else text[:39] + "…" for text in texts[:3]
    ]


def _source_detail_clause(
    context: ReviewSentenceContext,
    field: Any,
    observed: Mapping[str, Any],
) -> str | None:
    """标题之外补的“原图/原消息上实际是什么”细节（证据原文或结构化值）。"""

    seen = _evidence_seen_text(context, field)
    if seen:
        shown = seen if len(seen) <= 40 else seen[:39] + "…"
        return f"原图/原消息上写的是“{shown}”"
    texts = _observed_scalar_texts(observed, record_type=context.record_type)
    if texts:
        return "原图/原消息里能看到：" + "；".join(texts)
    return None


def render_module_rule_presentation(
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
) -> ReviewRulePresentation | None:
    """Read the registered Owner intent; legacy wording preserves value edits."""

    contracts = _installed_contracts()
    if contracts is None:
        return None
    for renderer in contracts.review_rule_renderers_zh.values():
        rendered = renderer(dict(risk), context)
        if rendered is not None:
            if isinstance(rendered, ReviewRulePresentation):
                reason = str(rendered.reason or "").strip()
                action = str(rendered.action or "").strip()
                intent = rendered.question_intent
            else:
                reason = str(rendered[0] or "").strip()
                action = str(rendered[1] or "").strip() if len(rendered) > 1 else ""
                intent = "value_correction"
            if reason:
                return ReviewRulePresentation(reason, action, intent)
    return None


def render_module_rule_sentences(
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
) -> tuple[str, str] | None:
    """Keep the wording-only interface independent of answer semantics."""

    rendered = render_module_rule_presentation(risk, context)
    return (rendered.reason, rendered.action) if rendered is not None else None


def _owner_lifecycle_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    if "source_original" in observed and "expected_identity" in observed:
        allowed = observed.get("allowed_identity_candidates")
        expected = observed.get("expected_identity")
        reason = (
            f"{head}对不上：图上读到"
            f"{_quoted(observed.get('source_original'))}，"
            f"按系统里已有记录的顺序应是{_quoted(expected)}"
        )
        if isinstance(allowed, list) and allowed:
            joined = "、".join(
                _quoted(item, record_type=context.record_type) for item in allowed[:4]
            )
            reason += f"（当前还允许的编号有{joined}）"
        reason += "。"
        return reason, f"请确认{head}是哪个。"
    if (
        "source_original" in observed
        and "previous_formal_inbound" in observed
        and "expected_next_identity" in observed
    ):
        return (
            f"{head}对不上：图上读到"
            f"{_quoted(observed.get('source_original'))}；"
            f"这炉最近一次正式入库是"
            f"{_quoted(observed.get('previous_formal_inbound'))}，"
            f"按顺序下一编号应是"
            f"{_quoted(observed.get('expected_next_identity'))}。",
            f"请确认{head}是哪个。",
        )
    if "source_original" in observed and "formal_candidate" in observed:
        return (
            f"{head}对不上：图上读到"
            f"{_quoted(observed.get('source_original'))}，"
            f"同炉最近一次提炉记的是"
            f"{_quoted(observed.get('formal_candidate'))}。",
            f"请确认{head}是哪个。",
        )
    return None


def _format_candidates(
    candidates: Any,
    *,
    record_type: str,
) -> list[str]:
    listed = candidates if isinstance(candidates, list) else [candidates]
    rendered = []
    for item in listed:
        text = format_review_value(item, record_type=record_type)
        if text:
            rendered.append(text)
    return rendered


def _relation_not_found_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
) -> tuple[str, str] | None:
    """既没有结构化候选、也没有原图/原消息证据时的“查无对上记录”句式。

    生产者的关系查询无命中（如客户毛坯的原发货逐块关联）时不说“能对上
    好几条”，而说“找不到能对上的”；主句尽量带上该字段在 Owner payload
    里的值（observed_value 为空时唯一的具体值来源）。生产者写的一句中文
    判断依据（observed_value 是字符串时）作为原文放进引号。
    """

    if str(risk.get("code") or "") == "formal_relation_multiple_matches":
        return None
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    value_text = format_review_value(
        _payload_value(context.owner_payload, risk.get("field")),
        record_type=context.record_type,
        field=_leaf_field(risk.get("field")),
    )
    reason = f"{head}"
    if value_text:
        reason += f"“{value_text}”"
    reason += "在系统里找不到能对上的已有记录"
    raw_observed = risk.get("observed_value")
    if isinstance(raw_observed, str) and re.search(r"[0-9一-鿿]", raw_observed):
        shown = raw_observed.strip()
        shown = shown if len(shown) <= 60 else shown[:59] + "…"
        reason += f"；判断依据：“{shown}”"
    reason += "。"
    return (
        reason,
        f"请确认{head}对应哪一条已有记录；都不是的话，补上对应的单号或信息。",
    )


def _relation_ambiguous_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    if "source_original" not in observed:
        # 没有结构化候选时，至少把原图/原消息上实际看到的内容带出来。
        clause = _source_detail_clause(context, risk.get("field"), observed)
        if clause is not None:
            return (
                f"{head}定不了对应哪一条已有记录；{clause}。",
                f"请确认{head}对应哪一条已有记录。",
            )
        return _relation_not_found_sentence(risk=risk, context=context)
    original = observed.get("source_original")
    original_intro = (
        "原消息是" if not isinstance(original, Mapping) else "这次的信息是"
    )
    original_text = _quoted(original, record_type=context.record_type)
    if "formal_candidates" in observed:
        rendered = _format_candidates(
            observed.get("formal_candidates"), record_type=context.record_type
        )
        if not rendered:
            return (
                f"{head}在系统里找不到能对上的记录：{original_intro}{original_text}。",
                f"请确认{head}对应哪一条已有记录；都不是的话，补上对应的单号或信息。",
            )
        listed = "；".join(rendered[:3])
        suffix = f"等{len(rendered)}条" if len(rendered) > 3 else ""
        return (
            f"{head}能对上好几条已有记录，定不了是哪一条："
            f"{original_intro}{original_text}；对得上的有{suffix or ''}"
            f"{('：' + listed) if listed else ''}。",
            f"请确认{head}对应哪一条；都不是的话，补上正确的完整单号。",
        )
    if "current_candidate" in observed:
        return (
            f"{head}定不了对应哪一条已有记录：{original_intro}{original_text}，"
            f"系统当前先按"
            f"{_quoted(observed.get('current_candidate'), record_type=context.record_type)}。",
            f"请确认{head}的正确值；可以填其他完整单号。",
        )
    return None


def _source_conflict_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    if "source_original" in observed and "formal_candidates" in observed:
        rendered = _format_candidates(
            observed.get("formal_candidates"), record_type=context.record_type
        )
        original_text = _quoted(
            observed.get("source_original"), record_type=context.record_type, field=_leaf_field(risk.get("field"))
        )
        if rendered:
            listed = "；".join(rendered[:3])
            return (
                f"{head}前后说法不一致：原消息是{original_text}，"
                f"系统里另有相近记录：{listed}。",
                f"请确认{head}以哪个为准。",
            )
        return (
            f"{head}前后说法不一致：原消息是{original_text}。",
            f"请确认{head}以哪个为准。",
        )
    if "source_original" in observed and "current_candidate" in observed:
        return (
            f"{head}前后说法不一致：原消息是"
            f"{_quoted(observed.get('source_original'), record_type=context.record_type)}，"
            f"系统当前先按"
            f"{_quoted(observed.get('current_candidate'), record_type=context.record_type)}。",
            f"请确认{head}以哪个为准。",
        )
    if "source_original" in observed and "formal_candidate" in observed:
        return (
            f"{head}前后说法不一致：原消息是"
            f"{_quoted(observed.get('source_original'), record_type=context.record_type)}，"
            f"系统这边记的是"
            f"{_quoted(observed.get('formal_candidate'), record_type=context.record_type)}。",
            f"请确认{head}应采用哪个。",
        )
    if "source_original" in observed and "required_format" in observed:
        original = format_review_value(
            observed.get("source_original"), record_type=context.record_type
        )
        required = format_review_value(
            observed.get("required_format"), record_type=context.record_type
        )
        if not original:
            return (
                f"{head}没有值，要求的写法是“{required}”。",
                f"请补上{head}并按要求的写法填。",
            )
        return (
            f"{head}的写法不符合要求：原消息是“{original}”，"
            f"要求的写法是“{required}”。",
            f"请核对{head}原文；系统不能自动改成合规格式。",
        )
    seen = _evidence_seen_text(context, risk.get("field"))
    if seen:
        return (
            f"{head}前后说法不一致：原消息/原图写的是“{seen}”。",
            f"请对照原消息和原图，确认{head}以哪个说法为准。",
        )
    return None


def _notes_numeric_sentence(
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    fragment = _identity_text(observed.get("notes_fragment"))
    value = observed.get("numeric_value")
    if fragment is None or value in (None, ""):
        return None
    unit = _identity_text(observed.get("unit")) or ""
    segment = _identity_text(observed.get("notes_segment"))
    reason = (
        f"单据文字里写了 {_format_value(value)}{unit}"
        + (f"（原文：“{segment}”）" if segment else "")
        + "，但没有对应到任何一行明细。"
    )
    return reason, "请确认它属于哪一行明细或哪个字段，不要按 0 处理。"


def _master_data_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    original = observed.get("source_original")
    if original in (None, "", [], {}):
        original = _payload_value(context.owner_payload, risk.get("field"))
    original_text = format_review_value(
        original, record_type=context.record_type
    )
    reason = f"{head}"
    if original_text:
        reason += f"“{original_text}”"
    reason += "在系统里找不到唯一对应"
    required_format = format_review_value(
        observed.get("required_format"), record_type=context.record_type
    )
    if required_format:
        reason += f"（系统要求写成：{required_format}）"
    reason += "。"
    return (
        reason,
        "请从系统已有记录里选一个；确实是新的就确认新建。",
    )


# 邮件 Owner 必填事实缺失时写在 audit 摘要里的结构化前缀（后面跟逗号分隔的
# 字段名）；记录级风险用它说出缺的是哪几个字段。
_MAIL_REQUIRED_FACTS_PREFIX = "mail_owner_required_facts_missing:"


def _missing_fact_labels_zh(
    risk: Mapping[str, Any],
    *,
    record_type: str,
) -> list[str]:
    summary = str(risk_audit_summary(risk) or "").strip()
    if not summary.startswith(_MAIL_REQUIRED_FACTS_PREFIX):
        return []
    labels: list[str] = []
    for name in summary[len(_MAIL_REQUIRED_FACTS_PREFIX) :].split(","):
        label = field_label_zh(name.strip(), record_type=record_type)
        if label and label != RECORD_SUBJECT_ZH:
            labels.append(label)
    return labels


def _source_missing_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    numeric = _notes_numeric_sentence(observed)
    if numeric is not None:
        return numeric
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    clause = _source_detail_clause(context, risk.get("field"), observed)
    missing_labels = _missing_fact_labels_zh(risk, record_type=context.record_type)
    if not subject.has_field and not clause and not missing_labels:
        return None
    if subject.has_field:
        head = subject.head
        reason = f"{head}原消息里没写"
        if clause:
            reason += f"；{clause}"
        reason += "。"
        return reason, f"请补上{head}缺的值（看原消息或原图）。"
    # 整条记录级缺项：从 Owner 登记的必填事实里说出缺的是什么。
    detail = "、".join(missing_labels[:4])
    reason = "这条记录原消息里没写全"
    if detail:
        reason += f"：缺{detail}"
    if clause:
        reason += f"；{clause}"
    reason += "。"
    action = (
        f"请补上这条记录缺的{detail}（看原消息或原图）。"
        if detail
        else "请补上这条记录缺的内容。"
    )
    return reason, action


def _duplicate_identity_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    head = subject.head
    existing_id = format_review_value(
        observed.get("existing_crystal_id")
        or observed.get("existing_identity"),
        record_type=context.record_type,
    )
    if not existing_id:
        return None
    inbound_date = format_review_value(observed.get("existing_inbound_date"))
    stock_status = format_review_value(
        observed.get("existing_stock_status"),
        record_type=context.record_type,
        field="stock_status",
    )
    detail = f"{existing_id} 已于 {inbound_date} 正式入库" if inbound_date else existing_id
    if stock_status == "in_stock":
        detail += "，现在还在库"
    elif stock_status:
        detail += f"（{stock_status}）"
    return (
        f"{head}和已有记录重复但内容不一样：{detail}。",
        "",
    )


def _business_direction_sentence(
    *,
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
    observed: Mapping[str, Any],
) -> tuple[str, str] | None:
    """进/出（收/付）分不清时，把两方的名字带进主句。"""

    subject = review_subject(
        risk.get("field"),
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    seller = format_review_value(
        observed.get("seller_name"), record_type=context.record_type
    )
    buyer = format_review_value(
        observed.get("buyer_name"), record_type=context.record_type
    )
    if not seller and not buyer:
        return None
    head = subject.head if subject.has_field else RECORD_SUBJECT_ZH
    reason = f"{head}分不清是进还是出（收还是付）"
    if seller and buyer:
        reason += f"：销售方是“{seller}”，购买方是“{buyer}”"
    else:
        reason += f"：对方是“{seller or buyer}”"
    reason += "。"
    return reason, "请确认这条是进还是出（收还是付）。"


def render_owner_lifecycle_observed(
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
) -> tuple[str, str] | None:
    """Owner 生命周期类结构化 observed（expected_identity 等键）的公共句式。"""

    observed = risk.get("observed_value")
    observed = observed if isinstance(observed, Mapping) else {}
    return _owner_lifecycle_sentence(
        risk=risk,
        context=context,
        observed=observed,
    )


# 写入程序逐行"和已有记录对不上"的通用格式（全平台一份）：行里除原有机器键外带
# subject（哪一项）、document_value（这次写的）、formal_value（已有记录的）、
# formal_records（已有记录是哪几张，每张 {"text": 中文短句, 可带 kind/record_id/date/
# source_message_id/route 跳转}）；可选 risk_code（审核原因代码，代替按字眼归类）、
# why_zh（为什么停下）、choices（所属 Owner 声明的处理选项 label/value/consequence_zh/
# recommended）、recommend_reason_zh。Owner 层把整行原样放进
# ``risk.observed_value["formal_mismatches"]``，审核单、出题、值班台都只读这一份。
FORMAL_MISMATCHES_KEY = "formal_mismatches"


def formal_mismatch_rows(observed: Any) -> list[Mapping[str, Any]]:
    """observed_value 里能讲清"哪一项、这次写的、已有记录的"那几行。"""

    rows = observed.get(FORMAL_MISMATCHES_KEY) if isinstance(observed, Mapping) else None
    return [
        row
        for row in rows or []
        if isinstance(row, Mapping)
        and str(row.get("subject") or "").strip()
        and str(row.get("document_value") or "").strip()
        and str(row.get("formal_value") or "").strip()
    ]


def formal_mismatch_record_texts(row: Mapping[str, Any]) -> list[str]:
    return [
        str(item.get("text")).strip()
        for item in row.get("formal_records") or []
        if isinstance(item, Mapping) and str(item.get("text") or "").strip()
    ]


def formal_mismatch_sentence(row: Mapping[str, Any]) -> str:
    """一行对不上的大白话：哪一项、这次写的、已有记录的、已有记录是哪张。"""

    formal_value = str(row["formal_value"]).strip()
    text = (
        f"{str(row['subject']).strip()}这次写 {str(row['document_value']).strip()}，"
        f"已有记录是 {formal_value}"
    )
    records = "、".join(item for item in formal_mismatch_record_texts(row)[:3] if item not in formal_value)
    return f"{text}（{records}）" if records else text


def render_generic_sentences(
    risk: Mapping[str, Any],
    context: ReviewSentenceContext,
) -> tuple[str, str] | None:
    """平台层按原因代码与结构化事实生成的主句；没有结构化事实时返回 None。"""

    code = str(risk.get("code") or "")
    observed = risk.get("observed_value")
    observed = observed if isinstance(observed, Mapping) else {}
    field = risk.get("field")
    subject = review_subject(
        field,
        record_type=context.record_type,
        owner_payload=context.owner_payload,
    )
    label_base = subject.label
    filled = _payload_value(context.owner_payload, field)

    mismatches = formal_mismatch_rows(observed)
    if mismatches:
        return (
            "；".join(formal_mismatch_sentence(row) for row in mismatches[:3]) + "。",
            "请确认以哪边为准；都不对就直接写正确的。",
        )

    if code == "visual_value_unreadable":
        seen = _evidence_seen_text(context, field)
        head = (
            f"{subject.head}看不清" if subject.has_field else "这张图有内容看不清"
        )
        if seen:
            reason = f"{head}：原图上能看到的是“{seen}”"
        else:
            reason = head
        filled_text = format_review_value(
            filled, record_type=context.record_type
        )
        if filled_text:
            reason += f"；系统先按 {filled_text} 填好了。"
        else:
            reason += "；系统还没有填。"
        return reason, "请对照原图确认；对就直接保存，不对就改这一格。"

    if code == "visual_value_conflict":
        primary = observed.get("primary")
        blind = observed.get("blind")
        if primary in (None, "") and blind in (None, ""):
            read = _matching_blind_read(context.evidence, field)
            primary = (read or {}).get("primary_fact_value")
            blind = (read or {}).get("read_value")
        primary_text = format_review_value(
            primary, record_type=context.record_type, field=_leaf_field(field)
        )
        blind_text = format_review_value(
            blind, record_type=context.record_type, field=_leaf_field(field)
        )
        if not primary_text and not blind_text:
            return None
        head = (
            subject.head if subject.has_field else "这张图有内容"
        )
        kept = (
            format_review_value(filled, record_type=context.record_type)
            or primary_text
        )
        if primary_text and blind_text:
            reason = (
                f"{head}两次读得不一样：一次是“{primary_text}”，"
                f"一次是“{blind_text}”"
            )
        else:
            shown = primary_text or blind_text
            reason = f"{head}两次读得不一样，只读出一次是“{shown}”"
        if kept:
            reason += f"；系统先按 {kept} 填好了。"
        else:
            reason += "。"
        return reason, "请对照原图，选对的那个。"

    if code == "source_required_field_missing":
        return _source_missing_sentence(
            risk=risk, context=context, observed=observed
        )

    if code == "master_data_ambiguous":
        return _master_data_sentence(
            risk=risk, context=context, observed=observed
        )

    if code in {"formal_relation_ambiguous", "formal_relation_multiple_matches"}:
        return _relation_ambiguous_sentence(
            risk=risk, context=context, observed=observed
        )

    if code == "owner_lifecycle_conflict":
        return _owner_lifecycle_sentence(
            risk=risk, context=context, observed=observed
        )

    if code == "source_text_conflict":
        return _source_conflict_sentence(
            risk=risk, context=context, observed=observed
        )

    if code == "duplicate_identity_conflict":
        return _duplicate_identity_sentence(
            risk=risk, context=context, observed=observed
        )

    if code == "business_direction_conflict":
        return _business_direction_sentence(
            risk=risk, context=context, observed=observed
        )

    return None


def clean_chinese_note(text: Any) -> str | None:
    """只放行干净中文的系统说明；代码、JSON、路径一律不进人话。"""

    value = str(text or "").strip()
    if not value or not _CHINESE_NOTE_RE.search(value):
        return None
    if "{" in value or "[" in value or "]" in value or "}" in value:
        return None
    identifiers = _ENGLISH_IDENTIFIER_RE.findall(value)
    if identifiers:
        return None
    return value


def stored_concrete_action_zh(text: Any) -> str | None:
    """存量 risk 里带具体值的大白话动作（有编号/数字且无官话无英文）。"""

    value = str(text or "").strip()
    if not value or not re.search(r"[0-9]", value):
        return None
    return clean_chinese_note(value)


def risk_audit_summary(risk: Mapping[str, Any]) -> Any:
    """risk 的 audit 摘要原文（可能是结构化 JSON 字符串或散文）。"""

    audit = risk.get("audit")
    if isinstance(audit, Mapping):
        return audit.get("formal_context_summary")
    return risk.get("formal_context_summary")


def parse_structured_summary(text: Any) -> dict[str, Any] | None:
    """把 audit 摘要里的结构化 JSON 解出来；散文返回 None。"""

    value = str(text or "").strip()
    if not value.startswith("{") or not value.endswith("}"):
        return None
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None
