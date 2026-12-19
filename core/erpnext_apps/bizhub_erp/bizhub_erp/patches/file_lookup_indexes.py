"""Index the two File columns that every file save looks up."""

import frappe
from frappe.custom.doctype.property_setter.property_setter import make_property_setter

FIELDS = ("content_hash", "is_attachments_folder")


def execute():
    # 原生存文件时先按内容查同样的文件，挂附件时再找附件文件夹；两列都没索引，文件表越大越慢
    # （整库搬迁第 41 轮证明材料段从每秒 14 条掉到 3 条）。迁移同步表结构时会删掉字段定义里
    # 没声明的索引，所以照 Frappe 原生做法：先把这两列标成要索引，再按定义同步一次表结构。
    for field in FIELDS:
        filters = {"doc_type": "File", "field_name": field, "property": "search_index"}
        if name := frappe.db.get_value("Property Setter", filters):
            frappe.db.set_value("Property Setter", name, "value", "1")
        else:
            make_property_setter("File", field, "search_index", "1", "Check", validate_fields_for_doctype=False)
    frappe.clear_cache(doctype="File")
    frappe.db.updatedb("File")
