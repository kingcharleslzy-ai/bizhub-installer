from .attention_keys import NOTIFICATION_TODO_RULES as _NOTIFICATION_TODO_RULES

app_name = "bizhub_erp"
app_title = "BizHub ERP"
app_publisher = "BizHub"
app_description = "BizHub extensions for ERPNext"
app_license = "gpl-3.0"
required_apps = ["frappe/erpnext"]

# 页面读的慢报表。新增一张：由应用在这里登记，再在站点打开 prepared_report 开关（站点上的开关不随报表文件同步）。
bizhub_prepared_reports = [
    "Customer Totals Reconciliation",
    # ERPNext 自带报表，站点上本来就开着预先生成；桌面版库存页也读它，同样只留最新一份、不发铃铛。
    "Stock Balance",
]

bizhub_stock_crystal_size = ["bizhub_erp.production_attention.find_crystal_size"]
# 打印模板里可用的二维码：直接用 Frappe 自带的出码函数（打印格式编辑器的二维码块也是它），批次标签用它把批次号印成码。
jinja = {"methods": ["frappe.utils.print_format_generator.get_qr_code"]}

before_install = "bizhub_erp.production_permissions.prepare_fixtures"
after_install = "bizhub_erp.production_permissions.prepare_fixtures"
before_migrate = "bizhub_erp.production_permissions.prepare_fixtures"
after_migrate = [
    "bizhub_erp.production_permissions.sync_stocktake_check_permissions",
]

# 我们自己的栏位、角色、权限和会计维度都进版本库；装应用或 migrate 时载入，ERPNext 升级不丢。
fixtures = [
    # 包含销售单的 bizhub_no_vat_invoice（不开票）。
    # 来源键、来源行号、来源消息这类对账用的内部栏 report_hide=1：Frappe 报表和总监出的表都不出（#3994）。
    {"dt": "Custom Field", "filters": [["fieldname", "like", "bizhub%"], ["module", "=", "BizHub ERP"]]},
    # BizHub 页面写账：新前端写入页（补收款、改挂、撤挂）点得动按钮的角色，先只给所有者（角色名在 ledger_apply.PAGE_WRITER_ROLE，直写方法按它放行）。
    {"dt": "Role", "filters": [["name", "in", ["BizHub Ledger Writer", "BizHub 页面写账", "BizHub 库存结存报表只读", "BizHub 盘点员"]]]},
    {"dt": "Custom DocPerm", "or_filters": [
        ["name", "like", "bizhub-ledger-writer-%"],
        ["name", "like", "bizhub-stock-counter-%"],
        ["name", "=", "bizhub-stock-balance-report-stock_ledger_entry"],
    ]},
    {"dt": "Custom Role", "filters": [["name", "=", "bizhub-stock-balance-report"]]},
    {"dt": "Accounting Dimension", "filters": [["document_type", "=", "Payer Entity"]]},
    {"dt": "Notification", "filters": [["name", "in", list(_NOTIFICATION_TODO_RULES)]]},
    # 买卖两边带单价的明细行（报价、销售订单、发货单、销售单、POS、请购、供应商报价、采购订单、采购入库、采购发票），
    # 单价和价目单价一律 9 位：按原生“数量×单价”记，1000 元 3 件的单价要乘回 1000.00；按克含税、三位以上小数的单价也存得下。
    # 发货单的运单号、寄件日、承运方：原生提交后不能改，运单常比出货晚到，放开（不作废重开发货单）。
    # 发货单的说明栏同样放开：物流要求（不走顺丰、自提）记在这一栏的固定标记里，搬迁漏带的要补（总管 11-30）。
    # 批次原生最多挂 5 个附件；一个批次的原据（单据版本、加工片数等）常多于 5 份，放开不限。
    # 批次原生不许改名；批号写错又已出库开单时，用 ERPNext 自带改名把批次包、发货、销售、入库、生产轮次上的批号一次改对，
    # 数量金额不动（所有者 12-17 批，#4590、203 号炉 #4589）。老式流水和合并由批次改名钩子挡（stock_batch_rules.guard_batch_rename）。
    {"dt": "Property Setter", "filters": [["name", "in", [
        "Quotation Item-rate-precision", "Quotation Item-price_list_rate-precision",
        "Sales Order Item-rate-precision", "Sales Order Item-price_list_rate-precision",
        "Delivery Note Item-rate-precision", "Delivery Note Item-price_list_rate-precision",
        "Sales Invoice Item-rate-precision", "Sales Invoice Item-price_list_rate-precision",
        "POS Invoice Item-rate-precision", "POS Invoice Item-price_list_rate-precision",
        "Material Request Item-rate-precision", "Material Request Item-price_list_rate-precision",
        "Supplier Quotation Item-rate-precision", "Supplier Quotation Item-price_list_rate-precision",
        "Purchase Order Item-rate-precision", "Purchase Order Item-price_list_rate-precision",
        "Purchase Receipt Item-rate-precision", "Purchase Receipt Item-price_list_rate-precision",
        "Purchase Invoice Item-rate-precision", "Purchase Invoice Item-price_list_rate-precision",
        "Delivery Note-lr_no-allow_on_submit", "Delivery Note-lr_date-allow_on_submit",
        "Delivery Note-transporter-allow_on_submit", "Delivery Note-transporter_name-allow_on_submit",
        "Delivery Note-instructions-allow_on_submit",
        "VAT Invoice-naming_series-default", "VAT Invoice-naming_series-options",
        "Employee-date_of_birth-reqd", "Employee-gender-reqd", "Batch-main-max_attachments", "Batch-main-allow_rename",
        # 销售单明细数量留 9 位（同单价）：一块分几张税票开时折出的块数（如 0.2563… 块）照样存下，金额不差分。
        "Sales Invoice Item-qty-precision",
        # 销售单行的物料批次：原生提交后不能改；不开库存的销售单上批次只作追溯（从批次页能看到卖给谁），不动库存和钱。
        # 整库搬迁的销售单行没带上（发货单行带了），放开后照发货单行补上；长期放开，以后发现漏带也照这样补。
        "Sales Invoice Item-batch_no-allow_on_submit",
        # 增值税发票的不含税金额、税额，收付款的付款方式，销售单备注：原生提交后不能改；长期放开（总管 11-28 定，
        # 以后页面上要能改）。不进账、不改应收应付，改了不会重过账；补搬迁漏带的这几栏也走这里（migration_backfill 包）。
        "VAT Invoice-net_total-allow_on_submit", "VAT Invoice-tax_amount-allow_on_submit",
        "Payment Entry-mode_of_payment-allow_on_submit", "Sales Invoice-remarks-allow_on_submit",
        # 库存单（外协外发、回库、损耗）的加工方和备注：原生提交后不能改；加工方常在运单回来后才确认，读单漏带也要补，
        # 作废重开会让下游回库、损耗单挂着的批次变负被拦（总管 12-08：补漏带加工方及清理重复备注）。
        # 库存单总账不记往来方，加工方和备注不进账，改了不重过账；加工方名称随加工方一起带出，同样放开。
        "Stock Entry-supplier-allow_on_submit", "Stock Entry-supplier_name-allow_on_submit",
        "Stock Entry-remarks-allow_on_submit",
        # 链接栏显示名称（Frappe 自带“链接栏显示标题”）：货品号是内部编号（BH-M-…）、仓库名带公司缩写后缀，
        # ERPNext 桌面、总监出的表照 frappe.desk.link_title 显示货品名、仓库名（所有者 12-09 嫌总监表里有内部用语，#3994）。
        "Item-main-show_title_field_in_link",
        "Warehouse-main-title_field", "Warehouse-main-show_title_field_in_link"]]]},
]


scheduler_events = {
    "daily": [
        "bizhub_erp.ledger_apply.refresh_sales_delivery_todos",
        "bizhub_erp.ledger_apply.refresh_zero_amount_order_billing",
        "bizhub_erp.production_runs.expire_wechat_plans",
        "bizhub_erp.processing_attention.settle_seed_rough",
    ],
    "cron": {
        "*/5 * * * *": [
            "bizhub_erp.prepared_reports.refresh_recent",
        ],
    },
}

has_permission = {
    "Prepared Report": "bizhub_erp.prepared_reports.has_permission",
}

permission_query_conditions = {
    "Prepared Report": "bizhub_erp.prepared_reports.list_conditions",
}

extend_doctype_class = {
    "Prepared Report": "bizhub_erp.prepared_reports.PreparedReportMixin",
    "Notification Log": "bizhub_erp.prepared_reports.PreparedReportNotificationMixin",
    "Shipment": ["bizhub_erp.shipment.CarrierObservation"],
}

before_request = ["bizhub_erp.files.keep_archive_cache_partition"]
after_request = ["bizhub_erp.files.cache_archive_image"]

doc_events = {
    "*": {"on_cancel": "bizhub_erp.native_attention.close_cancelled_document_todos"},
    "Payment Entry": {"validate": "bizhub_erp.money_common.check_duplicate_payment"},
    "File": {"after_insert": "bizhub_erp.files.queue_thumbnail",
             "on_trash": "bizhub_erp.files.remove_thumbnail"},
    "Shipment": {"on_update": "bizhub_erp.shipment.record_manual_event"},
    # 批次打开了改名（属性设置 Batch-main-allow_rename）：改名前挡合并和老式流水引用（#4590）。
    "Batch": {"before_rename": "bizhub_erp.stock_batch_rules.guard_batch_rename"},
    "Production Run": {
        "validate": [
            "bizhub_erp.production_runs.validate_production_run",
            "bizhub_erp.production_attention.validate_run",
        ],
        "on_update": "bizhub_erp.production_attention.on_run_changed",
        "on_cancel": "bizhub_erp.production_attention.on_run_changed",
    },
    "Processing Task": {
        "validate": [
            "bizhub_erp.bizhub_erp.doctype.production_run.production_run.set_manual_source_key",
            "bizhub_erp.stock_attention.validate_processing",
        ],
        "on_update": "bizhub_erp.processing_attention.reconcile_seed_rough",
    },
    "Sales Invoice": {
        "before_cancel": "bizhub_erp.ledger_apply.guard_invoice_cancel_vat_allocations",
    },
    "Purchase Invoice": {
        "before_submit": "bizhub_erp.subcontract_attention.validate_invoice",
        "before_cancel": "bizhub_erp.ledger_apply.guard_invoice_cancel_vat_allocations",
    },
    "Stock Entry": {
        "validate": "bizhub_erp.stock_attention.validate_receipt",
        "before_submit": [
            "bizhub_erp.ledger_apply.validate_stock_entry_opening",
            "bizhub_erp.production_attention.validate_secondary_receipt",
        ],
        "on_submit": "bizhub_erp.production_attention.on_receipt_changed",
        "on_cancel": "bizhub_erp.production_attention.on_receipt_changed",
        "on_update_after_submit": "bizhub_erp.production_attention.on_receipt_changed",
    },
    "Delivery Note": {
        "before_submit": "bizhub_erp.stock_attention.validate_delivery",
        "on_submit": "bizhub_erp.return_claims.delivery_changed",
        "on_cancel": "bizhub_erp.return_claims.delivery_changed",
        "on_update_after_submit": "bizhub_erp.return_claims.delivery_changed",
    },
    "Notification Log": {"after_insert": "bizhub_erp.ledger_apply.remind_from_notification"},
    # 发货单提交／作废、关闭、少发结清都经原生 set_status 落到订单 on_change：当场关掉已发完行的交期关注（所有者 12-07）。
    "Sales Order": {"on_change": "bizhub_erp.ledger_apply.sales_order_delivery_changed"},
    # on_update 同时覆盖插入和重开，在提交前核验编号、经办人和原生分类标签。
    "ToDo": {"on_update": "bizhub_erp.native_attention.tag_todo"},
}
