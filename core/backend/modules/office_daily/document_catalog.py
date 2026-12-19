"""办公日报模块的单据目录片段（``document.catalog.office_daily``）。

X1 办公日报：一条来源消息一张单据，见 ``document_owner``。
"""

from __future__ import annotations

from backend.kernel.runtime.public import DocumentCatalogContribution, DocumentTypeSpec

from .document_owner import MODULE_ID, OfficeDailyReportOwner


async def _report_dates(db, source):
    from .erpnext_records import list_reports

    if source.kind != "msg":
        return []
    return [row["business_date"] for row in await list_reports([["bizhub_office_message", "=", source.ref]])]


def document_catalog_contribution() -> DocumentCatalogContribution:
    return DocumentCatalogContribution(
        module_id=MODULE_ID,
        specs=(
            DocumentTypeSpec(
                doc_type="office_daily_report",
                source_business_dates=_report_dates,
                owner_module=MODULE_ID,
                header_model="OfficeDailyReport",
                source_kinds=frozenset({"msg"}),
                cutover="kernel",
                owner=OfficeDailyReportOwner(),
                legacy_ledger=True,
                label_zh="办公日报",
                activity_tag_zh="日报",
                field_labels_zh={
                    "business_date": "日期",
                    "report_month": "月份",
                    "title": "标题",
                },
                display_fields=('business_date', 'report_month', 'title'),
                display_numeric_units={},
            ),
        ),
    )


__all__ = ["document_catalog_contribution"]
