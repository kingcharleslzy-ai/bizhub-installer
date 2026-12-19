"""Fill missing identifiers on one submitted ERPNext sales delivery."""

from backend.kernel.runtime.public import is_preview_only
from backend.modules.inventory.public.erpnext import DELIVERY_LOGISTICS_PREFIX, delivery_instructions, waybill_numbers
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError, resolve_prior_name
from backend.schemas.source_trace import BusinessEditImpactOut

from .erpnext_ledger import Ledger

DOCTYPE = "Delivery Note"
LINE_DOCTYPE = "Delivery Note Item"
SHIPMENT_NO = "bizhub_customer_shipment_no"
REQUIREMENT = "logistics_requirement"
ORDER_LINES = "order_lines"
LABELS = {"po_no": "客户订单号", "lr_no": "运单号", SHIPMENT_NO: "明细行客户发货编号", REQUIREMENT: "物流要求",
          ORDER_LINES: "补挂订单行"}
FIELDS = dict.fromkeys(LABELS, "text")
# 自提、别家快递、免快递：发货单自带没有专门一栏，记在自带“说明”栏末尾一行“物流要求：自提”
# （通用默认不含具体快递公司名，企业可在结算策略里追加如“不走顺丰”及对应代码映射）。
DEFAULT_NO_WAYBILL_REQUIREMENTS = ("自提", "别家快递", "无需快递单号")
DEFAULT_REQUIREMENT_LABELS = {"pickup": "自提", "other_carrier": "别家快递"}


def _delivery_logistics_policy():
    from .policy import settlement_policy

    try:
        return settlement_policy()
    except Exception:
        return None


def no_waybill_requirements() -> tuple[str, ...]:
    policy = _delivery_logistics_policy()
    configured = tuple(getattr(policy, "no_waybill_requirements", ()) or ()) if policy is not None else ()
    return configured or DEFAULT_NO_WAYBILL_REQUIREMENTS


def requirement_labels() -> dict[str, str]:
    policy = _delivery_logistics_policy()
    configured = dict(getattr(policy, "no_waybill_requirement_labels", None) or {}) if policy is not None else {}
    return configured or dict(DEFAULT_REQUIREMENT_LABELS)


def delivery_logistics_requirement(instructions) -> str:
    """发货单说明栏里记的免运单物流要求；没记返回空。"""
    last_line = next((line for line in reversed(str(instructions or "").splitlines()) if line.strip()), "")
    requirement = last_line.removeprefix(DELIVERY_LOGISTICS_PREFIX)
    if requirement != last_line and requirement in no_waybill_requirements():
        return requirement
    return ""


def delivery_note_needs_no_waybill(note) -> bool:
    """这张发货单本来就不该有运单号：记了承运方（别家快递），或说明栏记了配置的免运单物流要求。"""
    return bool(note.get("transporter") or delivery_logistics_requirement(note.get("instructions")))


def normalize_logistics_requirement(value):
    text = str(value or "").strip()
    allowed = no_waybill_requirements()
    if text not in allowed:
        raise BusinessEditError("物流要求请填 " + "、".join(allowed))
    return text


def normalize_shipment_numbers(value):
    if not isinstance(value, dict) or not value or any(
        not isinstance(line, str) or not line.strip() or not isinstance(number, str) or not number.strip()
        for line, number in value.items()
    ):
        raise BusinessEditError("请逐行填写原发货明细行号和要补的客户发货编号")
    numbers = {line.strip(): number.strip() for line, number in value.items()}
    if len(numbers) != len(value):
        raise BusinessEditError("同一个发货明细行号只能填一次")
    return dict(sorted(numbers.items()))


def normalize_order_lines(value):
    if not isinstance(value, dict) or not value or any(
        not isinstance(line, str) or not line.strip() or not isinstance(detail, str) or not detail.strip()
        for line, detail in value.items()
    ):
        raise BusinessEditError("请逐行填写原发货明细行号和要补挂的订单明细行号")
    lines = {line.strip(): detail.strip() for line, detail in value.items()}
    if len(lines) != len(value):
        raise BusinessEditError("同一个发货明细行号只能填一次")
    return dict(sorted(lines.items()))


def normalize_waybill(value):
    if not isinstance(value, str) or not (numbers := waybill_numbers(value)):
        raise BusinessEditError("请填写要补的运单号")
    return ", ".join(numbers)


async def _delivery_note(ledger, ref):
    name = await resolve_prior_name(ledger.erp, DOCTYPE, str(ref))
    try:
        doc = await ledger.erp.get(DOCTYPE, name, live=True)
    except LedgerError as exc:
        if exc.status_code == 404:
            return None
        raise
    if (doc.get("name") == name and doc.get("doctype") == DOCTYPE and doc.get("docstatus") == 1
            and not doc.get("is_return") and doc.get("company") == ledger.config.company):
        return doc
    return None


def _values(doc):
    return {"po_no": str(doc.get("po_no") or "").strip(),
            "lr_no": ", ".join(waybill_numbers(doc.get("lr_no"))),
            SHIPMENT_NO: {line["name"]: str(line.get(SHIPMENT_NO) or "").strip() for line in doc.get("items", ())},
            REQUIREMENT: delivery_logistics_requirement(doc.get("instructions")),
            ORDER_LINES: {line["name"]: str(line.get("so_detail") or "").strip() for line in doc.get("items", ())}}


class DeliveryNoteReader:
    header_model = None
    table = "erp_delivery_note"

    async def __call__(self, db, ref, *, fresh=False):
        ledger = Ledger.open()
        try:
            doc = await _delivery_note(ledger, ref)
            return _values(doc) if doc is not None else None
        finally:
            await ledger.close()


def _needs_fill(current, wanted, label):
    if not wanted:
        raise BusinessEditError(f"请填写要补的{label}")
    if current and current != wanted:
        raise BusinessEditError(f"{label}已记为 {current}，和这次的 {wanted} 不同，请交人核对",
                                code="delivery_note_identifier_conflict")
    return not current


def _changes(doc, patch):
    current = _values(doc)
    headers = {}
    lines = {}
    for field, wanted in patch.items():
        if field == ORDER_LINES:
            continue  # 补挂订单行由扩展包在同一事务里核对和执行，见 _link_order_lines
        if field == REQUIREMENT:
            wanted = normalize_logistics_requirement(wanted)
            if wanted == "无需快递单号" and current["lr_no"]:
                raise BusinessEditError("原发货单已有快递单号，请核对交付方式")
            if _needs_fill(current[field], wanted, LABELS[field]):
                headers["instructions"] = delivery_instructions(doc.get("instructions"), wanted)
            continue
        if field != SHIPMENT_NO:
            if _needs_fill(current[field], wanted, LABELS[field]):
                headers[field] = wanted
            continue
        if not wanted:
            raise BusinessEditError("请填写要补的明细行客户发货编号")
        for line, number in wanted.items():
            if line not in current[SHIPMENT_NO]:
                raise BusinessEditError(f"发货单 {doc['name']} 找不到明细行 {line}，请核对原单和行号",
                                        code="delivery_note_line_missing")
            if _needs_fill(current[SHIPMENT_NO][line], number, f"明细行 {line} 的客户发货编号"):
                lines[line] = number
    return headers, lines


def _order_lines_at_target(doc, patch):
    current = _values(doc)[ORDER_LINES]
    return all(current.get(line) == detail for line, detail in normalize_order_lines(patch[ORDER_LINES]).items())


def _at_target(doc, patch):
    try:
        return not any(_changes(doc, patch)) and (ORDER_LINES not in patch or _order_lines_at_target(doc, patch))
    except BusinessEditError:
        return False


async def _link_order_lines(ledger, doc, patch, *, reason, actor):
    """已提交发货单（含已开销售单的）补挂原订单行：扩展包只补关联栏，再按原生办法重算订单已发、已开票和状态。

    为什么：读单漏挂订单行时，原生只能把下游销售单和发货单都作废重开（库存流水、收款和税票挂接全部重做），
    现有更正又不收订单行，值班台每轮核清了也办不了、只能反复交开发（所有者 12-07 催办）。
    """
    lines = normalize_order_lines(patch[ORDER_LINES])
    missing = set(lines) - {line["name"] for line in doc.get("items", ())}
    if missing:
        raise BusinessEditError(f"发货单 {doc['name']} 找不到明细行 {'、'.join(sorted(missing))}，请核对原单和行号",
                                code="delivery_note_line_missing")
    try:
        await ledger._run([{"op": "link_order_lines", "doctype": DOCTYPE, "name": doc["name"],
                            "customer": doc["customer"], "lines": lines, "note": f"{actor}：{reason}"}])
    except LedgerError as exc:
        raise BusinessEditError(str(exc), code="delivery_order_link_rejected") from exc


async def _require_after_submit(erp, doctype, fields):
    meta = await erp.doctype_meta(doctype)
    allowed = {field["fieldname"] for field in meta["fields"] if field.get("allow_on_submit") in (1, "1")}
    for field in fields:
        if field not in allowed:
            raise BusinessEditError(f"当前账本的{LABELS.get(field, '说明')}栏提交后不能补，请交人核对",
                                    code="delivery_note_field_locked")


async def _edit(db, ref, patch, *, reason, actor):
    ledger = Ledger.open()
    try:
        doc = await _delivery_note(ledger, ref)
        if doc is None:
            raise BusinessEditError("找不到这张有效的销售发货单，请核对单号和单据状态")
        if ORDER_LINES in patch:
            await _link_order_lines(ledger, doc, patch, reason=reason, actor=actor)
            if is_preview_only():
                return BusinessEditImpactOut(
                    level="info", code="delivery_order_link",
                    message="将给 " + "、".join(f"发货行 {line} 挂订单行 {detail}" for line, detail
                                              in normalize_order_lines(patch[ORDER_LINES]).items())
                            + "；已开的销售单同行一起补挂，订单已发和开票进度按原生重算",
                )
            current = await _delivery_note(ledger, ref)
            if current is None or not _order_lines_at_target(current, patch):
                raise BusinessEditError("补挂订单行后回读对不上，请核对发货单现值", code="delivery_note_readback_mismatch")
            # 为什么：“发货挂不上订单行”的复核待办只在这里重核才会关（以前只有所有者点“处理”时顺带核一次），
            # 补挂完不重核，值班台交结果时来源还开着，又只能交开发。
            from backend.modules.inventory.public.erpnext import sync_inventory_review_todos

            await sync_inventory_review_todos(db, module="sales")
            if set(patch) == {ORDER_LINES}:
                return
            doc = current
        headers, lines = _changes(doc, patch)
        erp = ledger.erp
        if headers:
            await _require_after_submit(erp, DOCTYPE, headers)
        if lines:
            await _require_after_submit(erp, LINE_DOCTYPE, (SHIPMENT_NO,))
        if (headers or lines) and not doc.get("modified"):
            raise BusinessEditError("发货单缺少更新时间，请重新读取原单")
        if is_preview_only():
            planned = [f"物流要求 {normalize_logistics_requirement(patch[REQUIREMENT])}"
                       if field == "instructions"
                       else f"{LABELS[field]} {value}" for field, value in headers.items()]
            planned.extend(f"明细行 {line} 的客户发货编号 {value}" for line, value in lines.items())
            return BusinessEditImpactOut(
                level="info", code="delivery_note_number_fill",
                message="将补写 " + "、".join(planned) if planned else "这些编号已齐，无需补写",
            )
        if not headers and not lines:
            return
        # 原生保存按原单 modified 核对并发。明细仍随父单一起保存，保留全量原行及顺序。
        if lines:
            headers["items"] = [{**line, SHIPMENT_NO: lines[line["name"]]} if line["name"] in lines else line
                                for line in doc["items"]]
        await erp.update(DOCTYPE, doc["name"], {**headers, "modified": doc["modified"]})
        # 改前改后 ERPNext 保存时自己记修改记录；谁、为什么补的写进这张单的评论。
        await erp.production_reason(DOCTYPE, doc["name"], f"{actor} 补发货编号或物流要求：{reason}", preview=False)
        current = await _delivery_note(ledger, ref)
        if current is None or current["name"] != doc["name"] or not _at_target(current, patch):
            raise BusinessEditError("补号后回读对不上，请核对发货单现值", code="delivery_note_readback_mismatch")
    finally:
        await ledger.close()


async def _replay(db, ref, patch, *, reason, actor):
    ledger = Ledger.open()
    try:
        doc = await _delivery_note(ledger, ref)
        return doc is not None and bool(patch) and _at_target(doc, patch)
    finally:
        await ledger.close()


def delivery_note_dataset():
    reader = DeliveryNoteReader()
    return DatasetSpec(
        key="sales_money.delivery_note", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset(FIELDS), field_kinds=FIELDS, field_labels_zh=LABELS,
        patch_mapping_fields=frozenset({SHIPMENT_NO, ORDER_LINES}), owner_edit=_edit, owner_replay=_replay,
        label_zh="已提交的销售发货单", write_permissions=("sales.write",),
        risk_label="只补原发货单的空号、物流要求和漏挂的订单行，已有不同的交人核对。物流按发货单运单号关联现有运单记录。"
                   "补挂订单行不动库存和金额，已开的销售单同行一起补挂，订单已发、开票进度和状态按原生重算。",
        agent_hint="行号填 ERPNext 发货单号。客户发货编号按当前账本的原发货单明细行号逐行填，只列要补的行。"
                   "物流要求可填 " + "、".join(no_waybill_requirements()) + "。"
                   "补挂订单行 order_lines 按“原发货明细行号: 订单明细行号”逐行填（都是 ERPNext 明细行 name），"
                   "只补没挂的；同客户、同货品、订单有效才挂，已开销售单的不用先作废。挂上后在客户少发容差内的少发，"
                   "再用 erpnext.document（Sales Order:<单号>）把订单行数量改成实发结清。",
    )


# A native draft can survive an unsuccessful submit from Desk. Its name and the
# two previewed document versions bind the correction to the reviewed shipment.
CONFIRMATION = "separate_delivery_confirmation"
RECEIPT_PREFIX = "独立发货确认 "


def normalize_delivery_confirmation(value):
    common = {"original", "original_modified", "draft_modified"}
    if (not isinstance(value, dict) or set(value) - common not in ({"po_no"}, {"lr_no"})
            or not common <= value.keys()
            or not all(isinstance(v, str) and v.strip() for v in value.values())):
        raise BusinessEditError("请填写原发货单、原单和草稿的更新时间，以及第二笔的客户订单号或运单号")
    return {k: v.strip() for k, v in value.items()}


class SeparateDeliveryReader:
    header_model = None
    table = "erp_separate_delivery"

    async def __call__(self, db, ref, *, fresh=False):
        import json

        ledger = Ledger.open()
        try:
            try:
                doc = await ledger.erp.get(DOCTYPE, ref, live=True)
            except LedgerError as exc:
                if exc.status_code == 404:
                    return None
                raise
            if doc.get("company") != ledger.config.company or doc.get("is_return") or doc["docstatus"] == 2:
                return None
            confirmation = None
            if doc["docstatus"] == 1:
                writer = await ledger.erp.read_method_get("frappe.auth.get_logged_user")
                comments = await ledger.erp.list("Comment", fields=["subject"], filters=[
                    ["reference_doctype", "=", DOCTYPE], ["reference_name", "=", ref],
                    ["owner", "=", writer], ["comment_type", "=", "Comment"],
                    ["subject", "like", RECEIPT_PREFIX + "%"],
                ], live=True)
                if len(comments) != 1:
                    return None
                confirmation = json.loads(comments[0]["subject"].removeprefix(RECEIPT_PREFIX))
            return {CONFIRMATION: confirmation, "modified": doc["modified"],
                    "po_no": doc.get("po_no"), "lr_no": doc.get("lr_no")}
        finally:
            await ledger.close()


async def _confirm_delivery(db, ref, patch, *, reason, actor):
    confirmation = normalize_delivery_confirmation(patch.get(CONFIRMATION))
    ledger = Ledger.open()
    try:
        await ledger._run([{"op": "confirm_separate_delivery", "doctype": DOCTYPE, "name": ref,
                            "company": ledger.config.company, "confirmation": confirmation,
                            "actor": actor, "reason": reason}])
    finally:
        await ledger.close()
    if not is_preview_only() and not await _confirmed_delivery(db, ref, patch, reason=reason, actor=actor):
        raise BusinessEditError("独立发货提交后，原单或确认依据回读不一致，请核对单据")


async def _confirmed_delivery(db, ref, patch, *, reason, actor):
    row = await SeparateDeliveryReader()(db, ref, fresh=True)
    return bool(row and row[CONFIRMATION] and row[CONFIRMATION] == patch.get(CONFIRMATION))


def separate_delivery_dataset():
    reader = SeparateDeliveryReader()
    return DatasetSpec(
        key="sales_money.separate_delivery", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset({CONFIRMATION}), field_kinds={CONFIRMATION: "text"},
        field_labels_zh={CONFIRMATION: "第二笔独立发货依据"}, owner_edit=_confirm_delivery,
        owner_replay=_confirmed_delivery, label_zh="确认同日同量的第二笔发货", write_permissions=("sales.write",),
        risk_label="确认后提交这张草稿并独立出库。",
        agent_hint="先从第二笔订单或运单保存原生发货草稿，行号填草稿单号。独立依据填 original 原发货单、"
                   "original_modified 和 draft_modified 两张单的更新时间，以及草稿的 po_no 客户订单号或 lr_no 运单号。",
    )
