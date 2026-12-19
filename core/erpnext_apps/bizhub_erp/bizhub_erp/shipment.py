"""Keep carrier observations on native Shipment without scheduling a new pickup."""

from html import escape
import json


# Shipment's booking form requires details that historical and sparse carrier records may lack.
_BOOKING_REQUIRED_FIELDS = {
    "pickup_address_name", "delivery_address_name", "pickup_date",
    "pickup_from", "pickup_to", "value_of_goods", "description_of_content",
}


def observation_fields(detail, event):
    account = "".join(char for char in str(detail.get("monthly_account") or "") if char.isdigit())
    arrival = event.get("after") or {}
    return {
        "bizhub_logistics_weight_kg": str(weight) if (weight := detail.get("weight_kg")) not in (None, "") else None,
        "bizhub_logistics_customer_order_no": detail.get("customer_order_no"),
        "bizhub_logistics_billing_tail": account[-4:] or None,
        "bizhub_logistics_has_freight": int(bool(detail.get("has_freight"))),
        "bizhub_logistics_manual_received_on": arrival.get("delivered_at") if arrival.get("manual_delivered") else None,
    }


class CarrierObservation:
    def _get_missing_mandatory_fields(self):
        missing = super()._get_missing_mandatory_fields()
        if self.get("bizhub_logistics_source"):
            return [item for item in missing if item[0] not in _BOOKING_REQUIRED_FIELDS]
        return missing

    def validate(self):
        """承运方运单：不能清掉物流来源，只能由物流负责方保存，承运方、运单号、来源键必填，不提交预约。"""
        import frappe

        before = self.get_doc_before_save()
        if before and before.get("bizhub_logistics_source") and not self.get("bizhub_logistics_source"):
            frappe.throw("不能清除正式运单的物流来源")
        if self.get("bizhub_logistics_source"):
            if "BizHub Ledger Writer" not in frappe.get_roles() and frappe.session.user != "Administrator":
                frappe.throw("运单轨迹和人工确认须由物流负责方保存", frappe.PermissionError)
            if not self.awb_number or not self.carrier or not self.bizhub_source_key:
                frappe.throw("承运方、运单号和来源键是必填项")
            if self.docstatus != 0:
                frappe.throw("承运方轨迹单只记录已有运单，无须提交预约")
            # Native booking defaults (09:00–17:00) aren't an observed pickup window.
            self.pickup_from = self.pickup_to = None
            detail = json.loads(self.get("bizhub_logistics_detail") or "{}")
            event = json.loads(self.get("bizhub_manual_delivery_event") or "{}")
            values = observation_fields(detail, event)
            self.update(values)
        super().validate()

    def validate_pickup_time(self):
        if not self.get("bizhub_logistics_source"):
            super().validate_pickup_time()

    def validate_parties(self):
        import frappe

        if not self.get("bizhub_logistics_source"):
            return super().validate_parties()
        for side, party_type in (("pickup", self.pickup_from_type), ("delivery", self.delivery_to_type)):
            party = self.get(f"{side}_{frappe.scrub(party_type)}")
            if party:
                self.validate_party_links(side, party_type, party)
                self.set("pickup" if side == "pickup" else "delivery_to", party)


def record_manual_event(doc, method=None):
    import frappe

    event_json = doc.get("bizhub_manual_delivery_event")
    before = doc.get_doc_before_save()
    if not event_json or (before and event_json == before.get("bizhub_manual_delivery_event")):
        return
    if not doc.get("bizhub_logistics_source"):
        frappe.throw("只有承运方运单可以登记人工到货")
    event = json.loads(event_json)
    label = {"confirm": "人工确认已收到", "revoke": "撤销人工确认"}[event["action"]]
    doc.add_comment(
        "Comment", f"{label}<pre>{escape(json.dumps(event, ensure_ascii=False, indent=2))}</pre>",
    )
