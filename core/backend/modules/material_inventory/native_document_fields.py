"""通用的 ERPNext 原生单据栏位更正：按单号（和明细行号）读写一张原生单据的几栏，走统一更正入口。

任何企业都能用：哪张单据、哪几栏、允许填哪些值由调用方（企业模块）给参数，这里不含任何企业的规矩。
写入走原生保存（``apply_production``：生产单据、批次等），理由记在单据时间线上，更正入口按这句认“已经改过”。
"""

import inspect
from contextvars import ContextVar

from backend.kernel.runtime.public import is_preview_only
from backend.modules.inventory.public.erpnext import InventoryLedger
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import LedgerError, digest


class NativeDocumentRows:
    """Native document or child row addressed by ERPNext names."""

    header_model = None

    def __init__(self, table, doctype, fields, *, children=None, parent_field=None, read_fields=None):
        self.table = table
        self.doctype = doctype
        self.fields = fields
        self.children = children
        self.parent_field = parent_field
        self.read_fields = {**fields, **(read_fields or {})}
        self._preview = ContextVar(f"{table}_edit_preview", default=None)

    def field_kind(self, name):
        return self.read_fields[name]

    async def load_document(self, ledger, name):
        matches = await ledger.erp.list(self.doctype, fields=["name"], filters=[["name", "=", name]])
        if not matches:
            return None
        return await ledger.erp.get(self.doctype, name)

    async def load(self, ledger, ref):
        name, sep, child = str(ref).partition("/")
        if self.children and (not sep or not child):
            return None, None
        doc = await self.load_document(ledger, name)
        if doc is None:
            return None, None
        row = next((row for row in doc[self.children] if row["name"] == child), None) if self.children else doc
        return doc, row

    async def __call__(self, db, ref, *, fresh=False):
        preview = self._preview.get() or {}
        if is_preview_only() and ref in preview:
            return preview[ref]
        ledger = InventoryLedger()
        try:
            doc, row = await self.load(ledger, ref)
            return self.values(row, document=doc)
        finally:
            await ledger.close()

    def values(self, row, *, document=None):
        if not row or row.get("voided"):
            return None
        found = {key: row.get(key) for key in self.read_fields}
        if self.parent_field and document is not None:
            found[self.parent_field] = document.get("name")
        return found

    async def is_voided(self, db, ref):
        ledger = InventoryLedger()
        try:
            _, row = await self.load(ledger, ref)
            return bool(row and row.get("voided"))
        finally:
            await ledger.close()

    def dataset(self, *, key, label, permission, hint, make_values=None, make_create=None,
                create_fields=None, create_required=None, field_labels=None):
        def matches_value(row, field, value):
            current = row.get(field)
            if self.fields[field] in {"number", "int"}:
                return float(current or 0) == float(value or 0)
            return str(current or "") == str(value or "")

        def edit_note(ref, patch, actor, reason, *, verb=None):
            action = verb or ("申请作废" if patch is None else "申请更正")
            source = digest({"ref": ref, "patch": patch, "actor": actor, "reason": reason})
            return f"{actor} {action} {ref}：{reason}（来源 {source}）"

        async def replay(db, ref, patch, *, reason, actor):
            ledger = InventoryLedger()
            try:
                document, row = await self.load(ledger, ref)
                if not row:
                    return False
                matches = bool(row.get("voided")) if patch is None else (
                    not row.get("voided") and all(matches_value(row, field, value) for field, value in patch.items())
                )
                return matches and edit_note(ref, patch, actor, reason) in await ledger.erp.document_comments(
                    self.doctype, document["name"],
                )
            finally:
                await ledger.close()

        async def edit(db, ref, patch=None, *, reason, actor):
            ledger = InventoryLedger()
            try:
                document, row = await self.load(ledger, ref)
                if not row or row.get("voided"):
                    raise BusinessEditError("找不到这条有效的生产记录")
                different = patch is None or any(not matches_value(row, field, value) for field, value in patch.items())
                if not different:
                    return
                if patch is None and make_values is None:
                    raise BusinessEditError("这里只更正资料，不作废单据")
                values = make_values(document, row, patch) if make_values else patch
                if inspect.isawaitable(values):
                    # 要读别的资料才能算出整张单的派生栏（如按更正后的工序重算预计日）的，传异步的 make_values。
                    values = await values
                preview = is_preview_only()
                result = await ledger.erp.apply_production([
                    {"op": "set", "doctype": self.doctype, "name": document["name"], "values": values,
                     "expected_modified": document.get("modified"), "note": edit_note(ref, patch, actor, reason)},
                ], preview=preview)
                if result.get("status") not in ({"preview", "already_done"} if preview else {"applied", "already_done"}):
                    raise BusinessEditError("ERPNext 没有确认这次更正")
                if preview:
                    projected = self.values({**row, **patch}, document=document) if patch is not None else None
                    self._preview.set({**(self._preview.get() or {}), ref: projected})
            except LedgerError as exc:
                raise BusinessEditError(str(exc)) from exc
            finally:
                await ledger.close()

        async def create(db, values, *, reason, actor):
            ledger = InventoryLedger()
            try:
                parent_name = str(values.get(self.parent_field) or "").strip() if self.parent_field else ""
                if not parent_name:
                    raise BusinessEditError(f"补加明细行必须指定 {self.doctype} 单号")
                document = await self.load_document(ledger, parent_name)
                if document is None or int(document.get("docstatus") or 0) == 2:
                    raise BusinessEditError(f"找不到这张有效的 {self.doctype} {parent_name}")
                plan = make_create(document, values)
                if inspect.isawaitable(plan):
                    plan = await plan
                if plan.get("existing_row_name"):
                    return f"{document['name']}/{plan['existing_row_name']}"
                line_key = plan["line_key"]
                action = {
                    "op": "set", "doctype": self.doctype, "name": document["name"],
                    "values": plan["values"], "expected_modified": document.get("modified"),
                    "note": edit_note(f"{document['name']}/+{line_key}", values, actor, reason, verb="申请补记"),
                    **({"sources": list(plan["sources"])} if plan.get("sources") else {}),
                }
                preview = is_preview_only()
                result = await ledger.erp.apply_production([action], preview=preview)
                if result.get("status") not in ({"preview", "already_done"} if preview else {"applied", "already_done"}):
                    raise BusinessEditError("ERPNext 没有确认这次补加明细行")
                if preview:
                    ref = f"{document['name']}/preview:{line_key}"
                    self._preview.set({**(self._preview.get() or {}), ref: self.values(plan["projected_row"], document=document)})
                    return ref
                saved = await ledger.erp.get(self.doctype, document["name"])
                matched = next(
                    (item for item in saved.get(self.children or "", ())
                     if item.get("bizhub_line_key") == line_key and not item.get("voided")),
                    None,
                )
                if not matched or not matched.get("name"):
                    raise BusinessEditError("补加明细行写后回读未找到新行")
                return f"{saved['name']}/{matched['name']}"
            except LedgerError as exc:
                raise BusinessEditError(str(exc)) from exc
            finally:
                await ledger.close()

        create_kinds = dict(create_fields or {})
        return DatasetSpec(key=key, rows=self, row_prefix=self.table, ref_rows=True,
                           allowed_fields=frozenset(self.fields),
                           create_fields=frozenset(create_kinds),
                           create_required_fields=frozenset(create_required or ()),
                           field_kinds={**self.fields, **create_kinds},
                           write_permissions=(permission,), label_zh=label, owner_edit=edit,
                           owner_void=edit if make_values else None,
                           owner_create=create if make_create else None,
                           field_labels_zh=dict(field_labels or {}),
                           owner_replay=replay, row_is_voided=self.is_voided,
                           agent_hint=hint, risk_label="在 ERPNext 按指定单号和明细更正，保留原有来源。")


def native_field_dataset(*, key, label, doctype, field, choices, permission, hint, table=None,
                         field_label=None, extra_fields=None, field_labels=None):
    """一张原生单据的一栏、只能填这几个值的更正口子（只改不作废）。

    例：生长炉次的“这一轮大小”、毛坯批次的“晶体大小”；栏名和取值由企业给。"""
    reader = NativeDocumentRows(table or f"erp_{doctype.lower().replace(' ', '_')}_{field}", doctype, {field: "text", **(extra_fields or {})})
    allowed = tuple(choices)

    def values(document, row, patch):
        if patch is None:
            raise BusinessEditError(f"这里只改{label}，不作废单据")
        if field in patch and str(patch[field] or "") not in allowed:
            raise BusinessEditError(f"{label}只能填：" + "、".join(value or "（空）" for value in allowed))
        return patch

    return reader.dataset(key=key, label=label, permission=permission, make_values=values, hint=hint,
                          field_labels={field: field_label or label, **(field_labels or {})})


async def batch_attribute(batches, *, run_field, batch_field, strip_suffix=""):
    """批次 → 一个分组属性：先看挂这块的生产轮次（``Production Run.crystal_batch``）上的 ``run_field``，
    没挂轮次的看批次自己的 ``batch_field``（去掉 ``strip_suffix``）；都没有的不在结果里。桌面版批次库存页同一读法。"""
    wanted = sorted({str(batch) for batch in batches if batch})
    if not wanted:
        return {}
    ledger = InventoryLedger()
    try:
        rows = await ledger.erp.list("Batch", fields=["name", "reference_doctype", "reference_name", batch_field],
                                     filters=[["name", "in", wanted]])
        referenced = sorted({row["reference_name"] for row in rows
                             if row.get("reference_doctype") == "Production Run" and row.get("reference_name")})
        runs = await ledger.erp.list("Production Run", fields=["name", "crystal_batch", run_field], filters=[
            ["docstatus", "<", 2]], or_filters=[["crystal_batch", "in", wanted], ["name", "in", referenced or [""]]])
    finally:
        await ledger.close()
    by_batch = {run["crystal_batch"]: run[run_field] for run in runs if run.get("crystal_batch") and run.get(run_field)}
    by_name = {run["name"]: run[run_field] for run in runs if run.get(run_field)}
    found = {}
    for row in rows:
        value = (by_batch.get(row["name"]) or (by_name.get(row.get("reference_name"))
                 if row.get("reference_doctype") == "Production Run" else None)
                 or str(row.get(batch_field) or "").removesuffix(strip_suffix))
        if value:
            found[row["name"]] = value
    return found
