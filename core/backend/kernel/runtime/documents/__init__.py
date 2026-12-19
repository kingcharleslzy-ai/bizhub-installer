"""单据内核（统一单据生命周期 + 写入即过账的台账端口），由 ``kernel.runtime`` 公开。

本包只放通用机制：单据类型、物品类别、库位与数值全部来自启用模块经
``document.catalog.<module_id>`` 提供的目录，不出现任何公司字面值。跨模块调用方
一律经 ``backend.kernel.runtime.public`` 取下列名字（按需加载，避免与 ``Base`` 循环导入）。
"""

# 公开名 → (子模块, 属性)。生命周期动作以 ``document_`` 前缀公开。
DOCUMENT_KERNEL_EXPORTS: dict[str, tuple[str, str]] = {
    **{
        name: ("contracts", name)
        for name in (
            "CUTOVER_MODES",
            "DOCSTATUS_CANCELLED",
            "DOCSTATUS_SUBMITTED",
            "LINK_KINDS",
            "ROW_REFS_KEY",
            "DocumentCatalogContribution",
            "DocumentCommand",
            "DocumentKernelError",
            "DocumentOwner",
            "DocumentReadback",
            "DocumentRef",
            "DocumentRelation",
            "DocumentTypeSpec",
            "ErpnextMessageRetraction",
            "MigratedDocumentEffect",
            "DocumentVersion",
            "EditRowReader",
            "EditableRows",
            "LedgerAdapter",
            "LegacyDocument",
            "LegacyRelation",
            "LegacyRow",
            "LifecyclePreview",
            "LifecycleResult",
            "MoveLine",
            "NormalizedDocument",
            "PostedMove",
            "RequiredLink",
            "RowSet",
            "SourceKey",
            "Violation",
            "review_risk_code",
        )
    },
    **{
        name: ("line_refs", name)
        for name in ("LineRef", "document_line_ref", "document_ref", "legacy_row_ref", "parse_line_ref",
                     "source_document_ref", "source_line_ref")
    },
    **{
        name: ("preview", name)
        for name in ("current_names", "is_current_names", "is_preview_only", "own_read_request_scope", "preview_only",
                     "read_request_cache", "read_request_scope")
    },
    **{
        name: ("existing_document", name)
        for name in (
            "CONFLICT_RISK_CODE",
            "NEW_DOCUMENT",
            "ZERO_WRITE_OUTCOMES",
            "ExistingDocumentCatalog",
            "ExistingDocumentMatch",
            "ExistingDocumentRule",
            "FormalDocument",
            "decide_existing_document",
            "normalize_processor_input_observation",
            "validate_processor_input_observation",
            "formal_label",
            "hint_date_references",
            "identifier_variants",
            "normalized_identifier",
        )
    },
    **{
        name: ("catalog", name)
        for name in (
            "DocumentCatalog",
            "assemble_document_catalog",
            "contributions_from_registry",
            "check_document_catalog_installation",
            "install_document_catalog",
            "document_catalog",
        )
    },
    **{name: ("backfill", name) for name in ("legacy_source", "message_source", "ref_source")},
    "document_facts_tables": ("presentation", "document_facts_tables"),
    "item_lines_tables": ("presentation", "item_lines_tables"),
    "ItemDimension": ("contracts", "ItemDimension"),
    "ItemKindDisplay": ("contracts", "ItemKindDisplay"),
    "DocumentEditHistoryChange": ("edit_history", "DocumentEditHistoryChange"),
    "DocumentEditHistoryRecord": ("edit_history", "DocumentEditHistoryRecord"),
    "document_edit_history": ("edit_history", "document_edit_history"),
    "RecordDocumentOwner": ("record_owner", "RecordDocumentOwner"),
    "RecordShape": ("record_owner", "RecordShape"),
    "PAGE_LINES_KEY": ("record_owner", "PAGE_LINES_KEY"),
    "record_canonical": ("record_owner", "canonical"),
    "record_digest": ("record_owner", "record_digest"),
    "rows_of": ("lifecycle", "rows_of"),
    "snapshot_moves": ("lifecycle", "snapshot_moves"),
    "SOURCE_ROW_KEY": ("row_sync", "SOURCE_ROW_KEY"),
    "carried_row_ref": ("row_sync", "carried_row_ref"),
    "match_prior_rows": ("row_sync", "match_prior_rows"),
    "check_invariants": ("invariants", "check_invariants"),
    "document_body": ("lifecycle", "document_body"),
    "linked_document_refs": ("lifecycle", "linked_document_refs"),
    "row_refs": ("lifecycle", "row_refs"),
    "document_intake": ("lifecycle", "intake"),
    "document_for_row": ("lifecycle", "document_for_row"),
}
