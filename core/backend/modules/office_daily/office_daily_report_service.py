"""Office daily-report archive service.

The office daily-report table is only an original-image index. It deliberately
does not OCR or derive sales, logistics, procurement, or inventory facts.
"""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.office_daily.public import (
    require_office_daily_module_enabled,
)

from backend.modules.platform.source_ingress.public import SourceMessage

from .policy import office_daily_policy


def office_daily_report_group_name() -> str:
    """企业配置的日报原图来源群；没配置时为空，归档未启用，任何群都不收。"""
    policy = office_daily_policy()
    return policy.group_name if policy else ""


async def _message_write_date(db, payload, message):
    return await office_daily_policy().message_write_date(db, payload, message, "office_daily_report")


def _title_from_payload(payload: dict[str, Any]) -> str:
    title = str(payload.get("title") or payload.get("page_title") or "").strip()
    return title[:80] if title else "办公室日报"


def _office_daily_header(payload, message, *, source_kind="business_agent_semantic_v1"):
    """便笺上随来源消息的几栏（来源键 ``office-daily:msg:<消息号>``，同一条消息只有一张便笺）。"""
    return {
        "title": _title_from_payload(payload),
        "source_kind": str(source_kind or "trade_ledger_agent"),
        "source_message_id": message.source_message_id,
        "source_group_name": message.group_name,
        "sender": message.sender,
        "source_time": message.wechat_timestamp.isoformat() if message.wechat_timestamp is not None else None,
        "image_paths_json": message.image_paths_json,
    }



async def preview_office_daily_report_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
) -> dict[str, Any]:
    """Query-only preflight for the office image archive Owner."""

    expected_group = office_daily_report_group_name()
    if not expected_group or str(message.group_name or "").strip() != expected_group:
        return {
            "type": "office_daily_report",
            "created": 0,
            "error": "unsupported_group",
            "expected_group": expected_group,
        }
    business_date = await _message_write_date(db, payload, message)
    if business_date is None:
        return {
            "type": "office_daily_report",
            "created": 0,
            "error": "missing_business_date",
        }
    from .erpnext_records import list_reports, sync_report

    # 直接按便笺的来源键在 ERPNext 上试一遍：已是这个样子就是重送（零写入），否则新建或改原便笺。
    header = _office_daily_header(payload, message)
    status, _ = await sync_report(message.id, business_date, header["title"], header, apply=False, db=db)
    duplicate = status == "already_done"
    existing = bool(await list_reports([["bizhub_office_message", "=", str(int(message.id))]]))

    return {
        "type": "office_daily_report", "applied": not duplicate,
        "created": int(not duplicate and not existing), "updated": int(not duplicate and existing),
        "duplicate": duplicate, "source_wechat_message_id": int(message.id),
        "business_date": business_date.isoformat(), "title": _title_from_payload(payload),
        "dry_run": True,
    }


async def apply_office_daily_report_payload(
    *,
    payload: dict[str, Any],
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
) -> dict[str, Any]:
    """Upsert one office daily-report image archive row by source message id.

    直接写 ERPNext 便笺（不再经单据内核记账）：同一条消息重送，按便笺的来源键认出“已是这个样子”，零写入；
    内容变了改原便笺。写入和回读核对在扩展包同一次办理里做完，写不进去原样往上抛。
    """

    require_office_daily_module_enabled()

    expected_group = office_daily_report_group_name()
    if not expected_group or str(message.group_name or "").strip() != expected_group:
        return {
            "type": "office_daily_report",
            "created": 0,
            "error": "unsupported_group",
            "expected_group": expected_group,
        }

    business_date = await _message_write_date(db, payload, message)
    if business_date is None:
        return {"type": "office_daily_report", "created": 0, "error": "missing_business_date"}

    from .erpnext_records import list_reports, sync_report

    header = _office_daily_header(payload, message, source_kind=source_kind)
    existing = bool(await list_reports([["bizhub_office_message", "=", str(int(message.id))]]))
    status, erpnext_note = await sync_report(message.id, business_date, header["title"], header, apply=True, db=db)
    written = status != "already_done"
    return {
        "type": "office_daily_report",
        "created": int(written and not existing),
        "updated": int(written and existing),
        "erpnext_note": erpnext_note,
        "source_wechat_message_id": int(message.id),
        "business_date": business_date.isoformat(),
    }
