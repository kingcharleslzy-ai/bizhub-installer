"""Resolve legacy identities to readable ERPNext documents and child rows."""

import json
import re
from functools import cached_property

import frappe

from .document_source import identity_text, stored_source_key
from .document_source import line_key as make_line_key
from .document_source import source_key as make_source_key

SOURCE_FIELD = "bizhub_source_key"
LINE_FIELD = "bizhub_line_key"
MESSAGE_TABLES = {"wechat": "wechat_messages", "mail": "mail_messages"}
MASTER_TYPES = {
    "business_parties": ("Customer", "Supplier"),
    "business_contacts": ("Contact",),
    "product_specs": ("Item",),
    "products": (),
    "measurement_units": ("UOM",),
    **dict.fromkeys(MESSAGE_TABLES.values(), ("Communication",)),
}
DERIVED_KEYS = {
    "procurements": (("Purchase Invoice", "procurements_payable"),),
    "sales_orders": (("Sales Invoice", "sales_orders_receivable"),),
}
ORIGINAL_FILE_TABLES = frozenset({"mail_attachments", "business_evidence_assets", "office_archive_files"})


def _readable(doctype, name):
    if not isinstance(doctype, str) or not doctype or not isinstance(name, str) or not name:
        return None
    try:
        doc = frappe.get_doc(doctype, name)
    except frappe.DoesNotExistError:
        return None
    if not doc.meta.istable and frappe.has_permission(doctype, ptype="read", doc=doc):
        return doc
    return None


def _doctype_fields(fieldname):
    # Native app doctypes use DocField, extensions of ERPNext doctypes use Custom Field.
    filters = {"fieldname": fieldname}
    return set(frappe.get_all("Custom Field", filters=filters, pluck="dt")) | set(
        frappe.get_all("DocField", filters=filters, pluck="parent")
    )


def _archive_payload(doc, key):
    if not doc.is_private or doc.is_remote_file or doc.is_folder:
        return {}
    try:
        data = json.loads(doc.get_content())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) and data.get("key") == key else {}


def return_case_archive(name):
    """Read the case's existing private migration evidence, under the original permissions."""
    todo = _readable("ToDo", name)
    if not todo or not re.fullmatch(
        r"sales-return-case:[1-9][0-9]*", todo.get("bizhub_todo_key") or "",
    ):
        return {}
    case_id = int(todo.bizhub_todo_key.split(":")[1])
    # The task points at the business document; migration evidence keeps its own source identity.
    key = make_source_key("sales_return_cases", case_id)
    names = frappe.get_all("File", filters={SOURCE_FIELD: key, "is_private": 1}, pluck="name", limit_page_length=2)
    archive = _readable("File", names[0]) if len(names) == 1 else None
    if not archive:
        return {}
    payload = _archive_payload(archive, key)
    metadata = payload.get("archive_metadata") or {}
    result = {"origin_items": metadata.get("items", [])}
    allowed = {
        "sales_return_cases", "sales_return_case_items", "sales_return_case_events",
        "sales_return_case_order_links", "sales_return_case_sources",
    }
    linked = frappe.get_all("File", filters={
        "attached_to_doctype": "File", "attached_to_name": archive.name, "is_private": 1,
    }, fields=["name", SOURCE_FIELD])
    # Some original item files are attached directly to their posted return.
    item_keys = [f"opening:{item['source']}" for item in result["origin_items"]
                 if re.fullmatch(r"sales_return_case_items:\d+", str(item.get("source") or ""))]
    if item_keys:
        linked.extend(frappe.get_all("File", filters={SOURCE_FIELD: ["in", item_keys], "is_private": 1},
                                     fields=["name", SOURCE_FIELD]))
    linked = {row.name: row for row in linked}.values()
    for file in (archive, *(row for row in linked if str(row.get(SOURCE_FIELD) or "").startswith(
        tuple(f"opening:{table}:" for table in allowed)
    ))):
        doc = archive if file.name == archive.name else _readable("File", file.name)
        if not doc:
            continue
        data = payload if doc is archive else _archive_payload(doc, doc.get(SOURCE_FIELD))
        for fact in data.get("sources", ()):
            table = str(fact.get("key") or "").split(":", 1)[0]
            row = fact.get("original")
            if table in allowed and isinstance(row, dict) and str(row.get(
                "id" if table == "sales_return_cases" else "sales_return_case_id"
            )) == str(case_id):
                result.setdefault(table, []).append(row)
    if item_keys:
        posted = frappe.get_list("Delivery Note", filters={SOURCE_FIELD: ["in", item_keys], "is_return": 1,
                                 "docstatus": 1}, fields=["name", SOURCE_FIELD], limit_page_length=0)
        for receipt in posted:
            source_key = receipt.get(SOURCE_FIELD)
            for f in frappe.get_all("File", filters={"attached_to_doctype": "Delivery Note",
                                    "attached_to_name": receipt.name, "is_private": 1,
                                    "file_name": "legacy-" + source_key.removeprefix("opening:").replace(":", "-") + ".json"},
                                    pluck="name"):
                doc = _readable("File", f)
                if doc:
                    for fact in _archive_payload(doc, source_key).get("sources", ()):
                        row = fact.get("original") or {}
                        if (fact.get("key") == source_key.removeprefix("opening:")
                                and str(row.get("sales_return_case_id")) == str(case_id)):
                            result.setdefault("sales_return_case_items", []).append(row)
    return result


class _Lookup:
    def __init__(self):
        self.targets = {}
        self.documents = {}

    @cached_property
    def source_types(self):
        return _doctype_fields(SOURCE_FIELD)

    @cached_property
    def line_types(self):
        return {doctype for doctype in _doctype_fields(LINE_FIELD) if frappe.get_meta(doctype).istable}

    def document(self, doctype, name):
        key = (doctype, name)
        if key not in self.documents:
            self.documents[key] = _readable(doctype, name)
        return self.documents[key]

    def add(self, doctype, name, line=None, *, original_file=False):
        if (doctype == "File" and not original_file) or not (doc := self.document(doctype, name)):
            return
        identity = (doc.doctype, doc.name, line["name"] if line else "")
        if identity in self.targets:
            return
        target = {"doctype": doc.doctype, "name": doc.name, "docstatus": int(doc.docstatus)}
        if doc.meta.has_field("status") and (status := doc.get("status")) is not None:
            target["status"] = status
        if line:
            field = doc.meta.get_field(line["parentfield"])
            child = next((row for row in doc.get(line["parentfield"]) or () if row.name == line["name"]), None)
            if not field or field.fieldtype not in ("Table", "Table MultiSelect") or not child:
                return
            if child.doctype != field.options or child.doctype != line["doctype"] or child.get(LINE_FIELD) != line["key"]:
                return
            target["line"] = {field: line[field] for field in ("doctype", "name", "parentfield", "key")}
        self.targets[identity] = target
        if doctype == "Communication":
            self.add(doc.reference_doctype, doc.reference_name)

    def by_source(self, key, doctypes):
        stored_key = stored_source_key(key)
        for doctype in sorted(self.source_types.intersection(doctypes) - {"File"}):
            name = frappe.db.get_value(doctype, {SOURCE_FIELD: stored_key}, "name")
            if name:
                self.add(doctype, name)

    def by_line(self, key):
        for doctype in sorted(self.line_types):
            for row in frappe.get_all(doctype, filters={LINE_FIELD: key},
                                      fields=["name", "parent", "parenttype", "parentfield"]):
                self.add(row.parenttype, row.parent, {
                    "doctype": doctype, "name": row.name, "parentfield": row.parentfield, "key": key,
                })

    def add_archive_target(self, target, *, office_members=False):
        if not isinstance(target, dict):
            return
        fields = target.keys() - {"role"}
        head_fields = {"doctype", "name"}
        line_fields = head_fields | {"parent", "child_table", "line_key"}
        if fields not in (head_fields, line_fields) or not all(
            isinstance(target[field], str) and target[field] for field in fields
        ):
            return
        doctype, name = target["doctype"], target["name"]
        if fields == head_fields:
            if doctype == "File":
                if office_members and (member := self.document(doctype, name)) and member.is_private and str(
                    member.get(SOURCE_FIELD) or ""
                ).startswith("opening:office_archive_files:"):
                    self.add(doctype, name, original_file=True)
            else:
                self.add(doctype, name)
        elif doctype in self.line_types:
            parent, table, key = target["parent"], target["child_table"], target["line_key"]
            parent_type = frappe.db.get_value(doctype, {
                "name": name, "parent": parent, "parentfield": table, LINE_FIELD: key,
            }, "parenttype")
            if parent_type:
                self.add(parent_type, parent, {"doctype": doctype, "name": name, "parentfield": table, "key": key})

    def archive(self, key, *, include_originals=False):
        if "File" not in self.source_types:
            return
        name = frappe.db.get_value("File", {SOURCE_FIELD: stored_source_key(key)}, "name")
        if not name:
            return
        try:
            archive = frappe.get_doc("File", name)
        except frappe.DoesNotExistError:
            return
        data = _archive_payload(archive, key)
        if not data:
            return
        # Target visibility follows the target's read permission. Original files also require archive access.
        archive_readable = frappe.has_permission("File", ptype="read", doc=archive)
        office_members = key.startswith("opening:office_business_groups:") and archive_readable
        self.add(archive.attached_to_doctype, archive.attached_to_name)
        for target in data.get("also_attach_to") or ():
            self.add_archive_target(target, office_members=office_members)

        if include_originals and archive_readable:
            for original in frappe.get_all("File", filters={
                "attached_to_doctype": "File", "attached_to_name": archive.name, "is_folder": 0,
            }, pluck="name"):
                self.add("File", original, original_file=True)

    def by_legacy_id(self, table, identity):
        key = make_source_key(table, identity_text((identity,)))
        self.by_source(key, MASTER_TYPES.get(table, self.source_types))
        if table == "business_parties":
            for doctype in MASTER_TYPES[table]:
                self.by_source(make_source_key(f"{table}_{doctype.lower()}", identity), (doctype,))
        for doctype, namespace in DERIVED_KEYS.get(table, ()):
            self.by_source(make_source_key(namespace, identity), (doctype,))
        if table == "sales_orders" and "Delivery Note" in self.source_types:
            prefix = make_source_key("sales_orders_ship", identity) + ":"
            for row in frappe.get_all("Delivery Note", filters={SOURCE_FIELD: ["like", f"{prefix}%"]},
                                      fields=["name", SOURCE_FIELD]):
                if row.bizhub_source_key.startswith(prefix):
                    self.add("Delivery Note", row.name)
        self.archive(key, include_originals=table in ORIGINAL_FILE_TABLES)
        if not self.targets and table not in MASTER_TYPES:
            self.by_line(make_line_key(table, identity))

    def result(self, candidates=False):
        # A specific child row can stand in for the unqualified reference to its parent.
        parents = {(doctype, name) for doctype, name, line in self.targets if line}
        targets = [
            self.targets[doctype, name, line] for doctype, name, line in sorted(self.targets)
            if line or (doctype, name) not in parents
        ]
        return {"status": ("candidates" if candidates else "found") if targets else "not_found",
                "targets": targets}


@frappe.whitelist(methods=["GET", "POST"])
def lookup(table=None, legacy_id=None, line_key=None, source_kind=None, source_id=None, source_key=None):
    """Look up a table/id pair, a full source or line key, or a wechat/mail source."""
    resolver = _Lookup()
    if source_key is not None:
        if any(value is not None for value in (table, legacy_id, line_key, source_kind, source_id)):
            return resolver.result()
        match = re.fullmatch(r"opening:([a-z][a-z0-9_]*):.+", str(source_key))
        if not match:
            return resolver.result()
        table = match[1]
        resolver.by_source(source_key, MASTER_TYPES.get(table, resolver.source_types))
        resolver.archive(source_key, include_originals=table in ORIGINAL_FILE_TABLES)
        return resolver.result(candidates=table == "products")
    if line_key is not None:
        if any(value is not None for value in (table, legacy_id, source_kind, source_id)):
            return resolver.result()
        if re.fullmatch(r"([a-z][a-z0-9_]*):.+", str(line_key)):
            table, _, identity = line_key.partition(":")
            resolver.archive(make_source_key(table, identity), include_originals=table in ORIGINAL_FILE_TABLES)
            resolver.by_line(line_key)
        return resolver.result()
    if source_kind is not None or source_id is not None:
        if table is not None or legacy_id is not None or str(source_kind) not in MESSAGE_TABLES:
            return resolver.result()
        table, legacy_id = MESSAGE_TABLES[str(source_kind)], source_id
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,100}", str(table)) or not re.fullmatch(r"[0-9]{1,20}", str(legacy_id)):
        return resolver.result()
    resolver.by_legacy_id(table, str(int(legacy_id)))
    return resolver.result(candidates=table == "products")


MAIL_COMMUNICATION_FIELDS = ("name", "bizhub_source_key", "status", "sender", "subject", "communication_date",
                             "reference_doctype", "reference_name", "creation", "modified")


@frappe.whitelist(methods=["GET", "POST"])
def mail_communications(keys=None):
    """按原邮件来源键读邮件往来记录，一张张按读权限核。
    自带往来记录列表对没有邮箱账号的普通用户滤掉全部邮件类往来（communication_medium='Email'）。
    核法照自带单据时间线：能读挂着的那张单据，就能看挂在它上面的邮件（自带 frappe.desk.form.load
    取单据往来也是只核单据本身）；没挂到能读的单据上的，只有往来记录本身读得到才回。"""
    keys = frappe.parse_json(keys) if isinstance(keys, str) else keys
    if not isinstance(keys, list) or len(keys) > 1000:
        frappe.throw("邮件来源键要给一个不超过 1000 个的列表")
    wanted = {stored_source_key(str(key)): str(key) for key in keys
              if re.fullmatch(r"opening:mail_messages:[0-9]{1,20}", str(key))}
    if not wanted:
        return []
    rows, readable = [], {}

    def can_read(doctype, name):
        if (doctype, name) not in readable:
            readable[doctype, name] = _readable(doctype, name) is not None
        return readable[doctype, name]

    for row in frappe.get_all("Communication", fields=["name", SOURCE_FIELD], filters={
            SOURCE_FIELD: ["in", sorted(wanted)], "communication_medium": "Email"}):
        doc = frappe.get_doc("Communication", row.name)
        targets = [(doc.reference_doctype, doc.reference_name),
                   *((link.link_doctype, link.link_name) for link in doc.timeline_links or ())]
        if not any(can_read(doctype, name) for doctype, name in targets) and not can_read("Communication", doc.name):
            continue
        rows.append({**{field: doc.get(field) for field in MAIL_COMMUNICATION_FIELDS},
                     SOURCE_FIELD: wanted[row.get(SOURCE_FIELD)],
                     "timeline_links": [{"link_doctype": link.link_doctype, "link_name": link.link_name}
                                        for link in doc.timeline_links or ()]})
    return rows
