"""The receiving attribution field uses the carrier import's plan and write path."""

from contextvars import ContextVar

from backend.kernel.runtime.public import fold_waybill_text, is_preview_only
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError

from .policy import logistics_policy
from .receiving_attribution import LogisticsAttributionError, ReceivingAttribution

_PREVIEW: ContextVar[dict | None] = ContextVar("logistics_receiving_attribution_preview", default=None)


class ReceivingAttributionReader:
    header_model = None
    table = "logistics_receiving"
    fields = {"business_summary": "text"}

    def __init__(self, owner: ReceivingAttribution):
        self.owner = owner

    def field_kind(self, name):
        return self.fields[name]

    async def shipment(self, db, ref):
        waybill = fold_waybill_text(ref)
        return await self.owner.shipment(db, waybill_no=waybill) if waybill else (None, None)

    async def __call__(self, db, ref, *, fresh=False):
        preview = _PREVIEW.get() or {}
        if is_preview_only() and ref in preview:
            return preview[ref]
        shipment, doc = await self.shipment(db, ref)
        if shipment is None:
            return None
        summary = await self.owner.summary(db, fold_waybill_text(shipment.waybill_no), doc)
        return {"business_summary": summary or ""}

    async def edit(self, db, ref, patch=None, *, reason, actor):
        if patch is None:
            raise BusinessEditError("收件归属不能在这里作废")
        choices = logistics_policy().manual_rules
        rule = choices.get(patch.get("business_summary")) if isinstance(patch.get("business_summary"), str) else None
        if rule is None or set(patch) != {"business_summary"}:
            raise BusinessEditError(_choice_hint(choices), code="field_not_allowed")
        shipment, _ = await self.shipment(db, ref)
        if shipment is None:
            raise BusinessEditError("物流里找不到这票顺丰运单")
        try:
            plan = await self.owner.plan(db, rule, shipment_id=shipment.id, reviewer=actor, reason=reason)
        except LogisticsAttributionError as exc:
            messages = {
                "logistics_shipment_is_not_receiving": "这票不是收件",
                rule.signature_incomplete: "这票的寄收件信息不全，不能按签名认",
                rule.signature_not_formal: f"寄收件签名和已登记的“{rule.business_summary}”运单对不上，或登记次数不够",
                "shipment_already_classified_non_business": "这票已标成个人件",
                rule.waybill_occupied: "这个运单已记在别的回库凭证上",
            }
            raise BusinessEditError(messages.get(str(exc), str(exc))) from exc
        preview = plan["preview"]
        if preview["status"] == "conflict":
            raise BusinessEditError(f"这票已归到“{preview['readback']['business_product_summary']}”，请先核对那一笔")
        if preview["status"] == "duplicate":
            return
        if is_preview_only():
            _PREVIEW.set({**(_PREVIEW.get() or {}), ref: dict(patch)})
            return
        try:
            result = await self.owner.apply(db, rule, plan)
            if result["status"] == "conflict":
                raise BusinessEditError(result["readback"].get("reason") or "收件归属已变化，请重新预览")
        except (LogisticsAttributionError, LedgerError) as exc:
            if str(exc) == "logistics_attribution_target_changed":
                raise BusinessEditError("回库凭证或运单号已变化，请重新核对收件归属") from exc
            raise BusinessEditError(f"归属没写成：{exc}") from exc

    async def replay(self, db, ref, patch, *, reason, actor):
        if not patch or set(patch) != {"business_summary"} or not isinstance(patch["business_summary"], str):
            return False
        if patch["business_summary"] not in logistics_policy().manual_rules:
            return False
        current = await self(db, ref)
        return bool(current and current.get("business_summary") == patch["business_summary"])


def _choice_hint(choices):
    labels = "、".join(f"“{summary}”" for summary in choices)
    return f"现在只能把收件归为{labels}" if labels else "当前没有可人工选择的收件归属"


def receiving_attribution_dataset(owner):
    reader = ReceivingAttributionReader(owner)
    return DatasetSpec(
        key="logistics.receiving_attribution", rows=reader, row_prefix=reader.table, ref_rows=True,
        allowed_fields=frozenset(reader.fields), required_fields=frozenset(reader.fields),
        field_kinds=reader.fields, field_labels_zh={"business_summary": "收件归属"},
        write_permissions=("inventory.write",), label_zh="收件业务归属（物流）",
        owner_edit=reader.edit, owner_replay=reader.replay,
        risk_label="唯一匹配回库时补凭证的运单号，否则只记收件归属。不编批次、不改库存数量。",
        agent_hint=f"行号填顺丰运单号。{_choice_hint(logistics_policy().manual_rules)}，寄收件签名须与正式历史相符。",
    )
