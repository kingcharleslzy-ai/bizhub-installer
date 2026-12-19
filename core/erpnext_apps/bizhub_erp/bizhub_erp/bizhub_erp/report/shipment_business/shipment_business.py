"""运单对应业务单据：每张运单认到的销售、退货、采购、委外、库存单据，以及由此得出的方向、业务种类和对方。

页面和总管读同一份（页面取数合同，所有者 12-12）：配对算法只在 bizhub_erp.shipment_business 一处，不另写在网页里。
带 shipment 筛选时回这一张运单认到的原单；不带时回全部运单各一行。只回当前用户有权看的运单和原单。
"""

from bizhub_erp.shipment_business import shipment_documents, shipment_rows

ROW_COLUMNS = [
    {"fieldname": field, "label": label, "fieldtype": kind, "width": 130}
    for field, label, kind in (
        ("name", "运单", "Data"), ("awb_number", "运单号", "Data"), ("carrier", "承运商", "Data"),
        ("direction", "方向", "Data"), ("business_kind", "业务种类", "Data"), ("counterparty_name", "对方", "Data"),
        ("product_summary", "货品", "Data"), ("bizhub_logistics_order_time", "下单时间", "Datetime"),
        ("bizhub_logistics_signed_time", "签收时间", "Datetime"), ("bizhub_logistics_latest_event", "最新轨迹", "Data"),
        ("shipment_amount", "运费", "Currency"),
    )
]
DOCUMENT_COLUMNS = [
    {"fieldname": field, "label": label, "fieldtype": "Data", "width": 160}
    for field, label in (("doctype", "单据类型"), ("name", "单号"), ("date", "日期"), ("party", "对方或库存单种类"))
]


def execute(filters=None):
    shipment = (filters or {}).get("shipment")
    if shipment:
        return DOCUMENT_COLUMNS, shipment_documents(shipment)
    return ROW_COLUMNS, shipment_rows()
