"""Office Daily Owner writes a private native Note and reads it by source."""

from datetime import date, datetime, timezone

from backend.modules.platform.operations.public import ErpClient, LedgerUnavailable, SourceRefs, load_files
from backend.kernel.runtime.public import office_daily_content


NOTE_FIELDS = [
    "name", "title", "bizhub_office_date", "bizhub_office_title", "bizhub_office_group",
    "bizhub_office_sender", "bizhub_office_source_time", "bizhub_office_message",
]


async def sync_report(message_id, day, title, header, *, apply, db=None, voided=False):
    key = f"office-daily:msg:{message_id}"
    source_time = header.get("source_time")
    if source_time:
        source_time = datetime.fromisoformat(source_time).replace(tzinfo=None).isoformat(sep=" ")
    date_str = day.isoformat() if isinstance(day, date) else str(day)
    values = {
        "bizhub_source_key": key, "title": f"{date_str} {title}", "public": 1,
        "content": office_daily_content(date_str, header.get("source_group_name"), source_time),
        "bizhub_office_date": date_str, "bizhub_office_title": title, "bizhub_office_message": str(message_id),
        "bizhub_office_group": header.get("source_group_name"), "bizhub_office_sender": header.get("sender"),
        "bizhub_office_source_time": source_time, "bizhub_office_voided": int(voided),
    }
    action = {"op": "office_sync", "doctype": "Note", "ref": key, "doc": values,
              "sources": [f"msg:{message_id}"]}
    files = None
    if db is not None and header.get("image_paths_json") and not voided:
        issues = []
        originals = await load_files(db, SourceRefs(messages=[int(message_id)]), file_issues=issues)
        if not originals or issues:
            raise LedgerUnavailable("办公室日报原图暂时无法读取")
        files = {
            item.digest: item.payload()
            for item in originals
        }
        action["attachments"] = list(files)
    response = await ErpClient.from_settings().office_sync([action], apply=apply, files=files)
    return response["status"], response.get("created", {}).get(key)


async def list_reports(filters):
    rows = await ErpClient.from_settings().list("Note", fields=NOTE_FIELDS,
        filters=[["bizhub_office_date", "is", "set"], ["bizhub_office_voided", "=", 0], *filters],
        order_by="bizhub_office_date asc, bizhub_office_source_time asc, name asc")
    return [
        {
            "id": int(row["bizhub_office_message"]) if str(row.get("bizhub_office_message") or "").isdecimal() else row["name"],
            "erpnext_name": row["name"],
            "business_date": date.fromisoformat(row["bizhub_office_date"]),
            "title": row["bizhub_office_title"],
            "source_wechat_message_id": int(row["bizhub_office_message"]) if str(row.get("bizhub_office_message") or "").isdecimal() else None,
            "source_group_name": row.get("bizhub_office_group"), "sender": row.get("bizhub_office_sender"),
            "source_time": datetime.fromisoformat(row["bizhub_office_source_time"]).replace(tzinfo=timezone.utc)
            if row.get("bizhub_office_source_time") else None,
            "source_kind": "office_daily",
        }
        for row in rows
    ]
