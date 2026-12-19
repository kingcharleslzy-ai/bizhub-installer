"""物流台账与异常列表的字段和数据集。"""
from scripts.architecture.column_dictionary import column_field as _f

COLUMN_FIELDS = (
    _f("business_time", "业务时间", "datetime"),
    _f("waybill_no", "运单号"),
    _f("shipment_direction", "方向", enum={"sending": "发货", "receiving": "收货", "pending": "待判断"}),
    _f("business_product", "业务"),
    _f("status_text", "物流状态"),
    _f("latest_time", "最新时间", "datetime"),
    _f("anomaly_object", "异常 / 对象"),
    _f("business_source", "业务来源"),
    _f("recipient_info", "收件信息"),
    _f("status_detail", "物流状态 / 处理要点"),
)

COLUMN_DATASETS = (
    {
        "dataset_id": "logistics.shipments",
        "title": "顺丰运单",
        "fields": ["waybill_no", "shipment_direction", "business_product", "status_text", "latest_time"],
        "overrides": {"waybill_no": {"label": "运单 / 业务归属"}, "status_text": {"label": "状态"}},
    },
    {
        "dataset_id": "logistics.anomalies.current",
        "title": "物流当前异常",
        "fields": [
            "severity", "anomaly_object", "business_time", "business_source", "recipient_info", "status_detail",
            "anomaly_type_label", "waybill_no",
        ],
        "overrides": {
            "severity": {"label": "状态", "enum": {"warning": "需处理", "info": "待补录", "critical": "紧急"}},
            "anomaly_type_label": {"hidden_by_default": True},
            "waybill_no": {"hidden_by_default": True},
        },
    },
)
