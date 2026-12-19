"""X1 办公日报 ``office_daily_report`` 的单据 Owner（第四波 PR-3c，已切 ``kernel``）。

一条来源消息一张单据（旧写入口按来源消息 upsert）；不做跨来源合并（``match`` 为空）。
行 = 业务日期、月份、标题；图片路径等随来源消息，不进 digest。

新记的日报不再进单据内核：读单直接写 ERPNext 便笺（``office_daily_report_service``，来源键
``office-daily:msg:<消息号>``）。这里只留给内核里已有的老单据：回填、作废老单据时按来源消息作废便笺。
"""

from __future__ import annotations

from datetime import date, datetime
import json

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    RecordDocumentOwner,
    RecordShape,
    DocumentKernelError,
    LegacyRow,
    PAGE_LINES_KEY,
    ROW_REFS_KEY,
    SOURCE_ROW_KEY,
    message_source,
    record_canonical,
)
from backend.modules.platform.operations.public import ErpClient, LedgerUnavailable, legacy_row_of

MODULE_ID = "office_daily"
OFFICE_DAILY_REPORT = "office_daily_report"


class _OfficeDailyShape(RecordShape):
    # 老版本快照和行引用仍使用这个表名。页面更正已登记为原生 Note。
    table = "office_daily_reports"


async def office_daily_legacy_rows(db: AsyncSession, where=None):
    filters = [
        ["bizhub_source_key", "like", "opening:office_daily_reports:%"],
        ["bizhub_office_voided", "=", 0],
        *(where or ()),
    ]
    erp = ErpClient.from_settings()
    notes = await erp.list("Note", fields=[
        "name", "bizhub_source_key", "bizhub_office_date", "bizhub_office_title", "bizhub_office_message",
        "bizhub_office_group", "bizhub_office_sender",
    ], filters=filters)
    if not notes:
        return []
    # 回填摘要还包括原创建时间和来源字段，便笺的创建时间是搬迁时刻。
    files = await erp.list("File", fields=["attached_to_name", "file_name", "file_url"], filters=[
        ["attached_to_doctype", "=", "Note"], ["attached_to_name", "in", [note["name"] for note in notes]],
        ["is_private", "=", 1], ["file_name", "like", "legacy-office_daily_reports-%.json"],
    ])
    rows = []
    for note in notes:
        ref = legacy_row_of(note["bizhub_source_key"])
        source = message_source(note.get("bizhub_office_message"))
        if not ref or ref[0] != OFFICE_DAILY_SHAPE.table or not source:
            raise LedgerUnavailable("办公日报便笺缺少可核对的原行号或来源消息")
        day = date.fromisoformat(note["bizhub_office_date"])
        urls = {item["file_url"] for item in files if item["attached_to_name"] == note["name"]
                and item["file_name"] == f"legacy-office_daily_reports-{ref[1]}.json"}
        if len(urls) != 1:
            raise LedgerUnavailable("历史日报缺少唯一的迁移原行附件")
        archive = json.loads(await erp.read_private_file(urls.pop()) or "{}")
        key = f"{ref[0]}:{ref[1]}"
        originals = [item["original"] for item in archive.get("sources", []) if item.get("key") == key]
        if (archive.get("key") != f"opening:{key}" or len(originals) != 1 or originals[0].get("id") != ref[1]
                or message_source(originals[0].get("source_wechat_message_id")) != source):
            raise LedgerUnavailable("历史日报的原行、便笺或来源消息不符")
        values = {
            **originals[0],
            "id": ref[1], "business_date": day.isoformat(), "report_month": day.isoformat()[:7],
            "title": note["bizhub_office_title"], "source_wechat_message_id": int(source.ref),
            "source_group_name": note.get("bizhub_office_group"), "sender": note.get("bizhub_office_sender"),
        }
        for field in ("source_time", "created_at", "updated_at"):
            if values.get(field):
                values[field] = datetime.fromisoformat(values[field]).isoformat()
        rows.append(LegacyRow(ref[0], ref[1], values, source=source, business_date=day))
    return sorted(rows, key=lambda row: row.row_id)


OFFICE_DAILY_SHAPE = _OfficeDailyShape(
    doc_type=OFFICE_DAILY_REPORT,
    model=None,
    fields={"business_date": "date", "report_month": "text", "title": "text"},
    legacy_rows=office_daily_legacy_rows,
    one_row=True,
    date_field="business_date",
)


class OfficeDailyReportOwner(RecordDocumentOwner):
    """payload：``business_date``（已按旧口径解析）、``title`` 与随来源消息的登记列。"""

    shape = OFFICE_DAILY_SHAPE
    editable_rows = ()  # 可编辑字段在本模块的原生便笺登记中。

    async def lines(self, db, payload, ctx):
        day = record_canonical("date", payload.get("business_date"))
        return [{"business_date": day, "report_month": day[:7] if day else None, "title": payload.get("title")}]

    def header(self, payload, ctx):
        header = {"message_id": int(ctx.source.ref) if ctx.source.kind == "msg" else None}
        for key in ("source_kind", "source_message_id", "source_group_name", "sender", "source_time", "image_paths_json"):
            if payload.get(key) not in (None, ""):
                header[key] = payload.get(key)
        return header

    async def page_payload(self, db, document_id, rows, row, patch):
        unknown = sorted(set(patch) - self.shape.fields.keys())
        if unknown:
            raise DocumentKernelError("field_not_in_document", ",".join(unknown))
        if tuple(row) in {tuple(ref) for ref in rows.get(ROW_REFS_KEY, ())} and row[0] == self.shape.table:
            matches = await self.shape.legacy_rows(db, [["bizhub_source_key", "=", f"opening:{row[0]}:{row[1]}"]])
            if len(matches) == 1:
                line = self.shape.canonical_line(matches[0].values)
                return {PAGE_LINES_KEY: [{**line, **patch, SOURCE_ROW_KEY: list(row)}]}
        raise DocumentKernelError("row_not_in_document", f"{row[0]}:{row[1]}")

    async def normalize(self, db, payload, ctx):
        from .policy import office_daily_policy

        await office_daily_policy().owner_write_date(db, payload, ctx, "business_date")
        return await super().normalize(db, payload, ctx)

    async def materialize(self, db, document_id, doc, prior_rows):
        from .erpnext_records import sync_report

        line = doc.lines[0]
        _, name = await sync_report(doc.header["message_id"], line["business_date"], line["title"],
                                    doc.header, apply=True, db=db)
        return {"header_id": None, "erpnext_note": name, "source_message": doc.header["message_id"],
                "erpnext_office_date": line["business_date"], "erpnext_office_title": line["title"],
                "erpnext_office_header": dict(doc.header)}

    async def dematerialize(self, db, document_id, rows):
        from .erpnext_records import sync_report

        if rows.get("erpnext_note"):
            await sync_report(rows["source_message"], rows["erpnext_office_date"], rows["erpnext_office_title"],
                              rows["erpnext_office_header"], apply=True, voided=True)
            return
        # 老业务单号经迁移关联解析到便笺；同一消息的作废仍走原办公入口。
        erp = ErpClient.from_settings()
        targets = await erp.lookup_legacy_reference(
            table="business_documents", legacy_id=int(document_id))
        names = {target["name"] for target in targets if target["doctype"] == "Note"}
        if len(names) != 1:
            raise LedgerUnavailable("无法把历史办公日报认到唯一一张便笺")
        note = await erp.get("Note", names.pop(), live=True)
        message = note.get("bizhub_office_message")
        if not message_source(message) or not note.get("bizhub_office_date") or note.get("public") != 1:
            raise LedgerUnavailable("历史办公日报便笺的来源或归属不符")
        if not note.get("bizhub_office_voided"):
            await sync_report(message, note["bizhub_office_date"], note["bizhub_office_title"],
                              {"source_group_name": note.get("bizhub_office_group"), "sender": note.get("bizhub_office_sender"),
                               "source_time": note.get("bizhub_office_source_time")}, apply=True, voided=True)

    async def downstream_refs(self, db, document_id):
        # 办公日报便笺在 ERPNext 上没有别的单据挂着它，作废不用查下游（不再查单据内核的关联）。
        return []


__all__ = [
    "OFFICE_DAILY_SHAPE",
    "OfficeDailyReportOwner",
    "office_daily_legacy_rows",
]
