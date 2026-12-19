"""Public evidence router providers."""

from importlib import import_module

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.evidence"


def office_classification_prompt_source():
    from . import office_archive_classification
    return office_archive_classification.__file__


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    return ()




_EDIT_LINKAGE_EXPORTS = frozenset({
    "BusinessEditLinkageContext",
    "BusinessEditLinkageAdapter",
    "EditLinkageContribution",
    "assemble_edit_linkage_adapters",
    "edit_linkage_adapters",
    "_impact",
    "_jsonable",
    "_loads_json",
    "_dump_json",
    "_values_equal",
    "_to_int_or_none",
})


_EDIT_SERVICE_EXPORTS = frozenset({
    "BusinessEditError",
    "OWNER_AGENT_EDITOR_PREFIX",
    "DatasetSpec",
    "DerivedAmount",
    "EditDatasetContribution",
    "NativeDocument",
    "RecentEditSource",
    "RecentEditSourceContribution",
    "apply_business_edit",
    "apply_business_overrides",
    "assemble_edit_datasets",
    "assemble_recent_edit_sources",
    "create_only_dataset",
    "edit_dataset_specs",
    "edit_field_validators",
    "owner_relay_identity",
    "preview_business_edit",
    "recent_business_edit_records",
    "relay_attribution",
    "relay_owner_business_create",
    "relay_owner_business_edit",
    "relay_owner_business_replace",
    "run_owner_correction_relay",
    "reset_recent_edit_sources_cache",
    "row_key_for",
})

_KNOWLEDGE_AUTHORITY_EXPORTS = frozenset({
    "canonical_contract_paths",
    "historical_evidence_paths",
})


def __getattr__(name: str):
    if name in {"DEFAULT_STIGNORE_TEMPLATE", "FolderInboxTransport", "OfficeArchiveProfile", "OfficeArchiveSourceSpec",
                "SourceOffline", "is_ignored_sync_temp_file", "run_office_archive_sync", "verify_external_volume_uuid"}:
        from . import office_archive_sync

        return getattr(office_archive_sync, name)
    if name in {"OFFICE_SYNC_ATTENTION_ROWS", "OFFICE_SYNC_SCOPE", "office_sync_attention_behavior", "office_sync_duty_resolved"}:
        from . import office_archive_classification

        return getattr(office_archive_classification, name)
    if name in {"MediaInspectionError", "inspect_existing_media_bytes"}:
        from . import live_media_resolver

        return getattr(live_media_resolver, name)
    if name in _KNOWLEDGE_AUTHORITY_EXPORTS:
        # knowledge_authority_service is an on-demand (no-restart) source: keep
        # it out of the static import graph, like the lazy submodule exports
        # elsewhere, so resident roots never pull it in via this public surface.
        module = import_module(f"{__name__.rsplit('.', 1)[0]}.knowledge_authority_service")
        return getattr(module, name)
    if name in _EDIT_LINKAGE_EXPORTS:
        from . import business_edit_linkage_adapters as _business_edit_linkage

        return getattr(_business_edit_linkage, name)
    if name in _EDIT_SERVICE_EXPORTS:
        from . import business_edit_service as _business_edit_service

        return getattr(_business_edit_service, name)
    if name in {"normalize_managed_sales_storage_key", "resolve_managed_sales_storage_key", "media_delivery_policy",
                "BusinessEvidenceMediaError", "resolve_managed_business_evidence_asset",
                "read_evidence_file", "attached_originals", "archived_originals", "read_archived_source", "match_message_original", "document_original_files", "evidence_file_reader"}:
        from . import business_evidence_media_service as _business_evidence_media

        return getattr(_business_evidence_media, name)
    if name in {"business_edit_write_permissions", "preview_business_edit_create"}:
        from backend.routers import business_edit as _business_edit_router

        return getattr(_business_edit_router, name)
    if name == "SourceTraceResolver":
        from .source_trace_service import SourceTraceResolver as _SourceTraceResolver

        return _SourceTraceResolver
    if name in {"read_source_file", "read_mail_body", "SourceFileReadError", "IMAGE_EXTENSIONS", "DOCUMENT_EXTENSIONS", "SUPPORTED_EXTENSIONS"}:
        from . import source_file_service
        return getattr(source_file_service, name)
    if name == "MAX_WORKBOOK_BYTES":
        from . import workbook_preview_service as _workbook_preview

        return _workbook_preview.MAX_WORKBOOK_BYTES
    if name == "resolve_live_media_path":
        from . import live_media_resolver as _live_media_resolver

        return _live_media_resolver.resolve_live_media_path
    if name in {"resolve_mail_attachment_path", "find_mail_attachment_files", "find_mail_attachment_file",
                "verify_mail_attachment_content"}:
        from . import mail_attachment_paths

        return getattr(mail_attachment_paths, name)
    if name == "resolve_live_media_path_async":
        from . import live_media_resolver as _live_media_resolver

        return _live_media_resolver.resolve_live_media_path_async
    if name in {
        "browser_image_media_type",
        "load_cached_preview",
        "prepare_browser_preview",
        "store_cached_preview",
    }:
        from . import image_preview_cache_service as _image_preview_cache

        return getattr(_image_preview_cache, name)
    if name in {"build_workbook_preview", "load_workbook_sheets"}:
        from . import workbook_preview_service as _workbook_preview

        return getattr(_workbook_preview, name)
    raise AttributeError(name)


__getattr__.__doc__ = "Lazy media-storage-key surface for customer modules."

__all__ = [
    "office_classification_prompt_source",
    "MediaInspectionError",
    "inspect_existing_media_bytes",
    "BusinessEditError",
    "OWNER_AGENT_EDITOR_PREFIX",
    "DatasetSpec",
    "DerivedAmount",
    "EditDatasetContribution",
    "NativeDocument",
    "RecentEditSource",
    "RecentEditSourceContribution",
    "apply_business_edit",
    "apply_business_overrides",
    "business_edit_write_permissions",
    "preview_business_edit_create",
    "assemble_edit_datasets",
    "assemble_recent_edit_sources",
    "create_only_dataset",
    "edit_dataset_specs",
    "edit_field_validators",
    "owner_relay_identity",
    "preview_business_edit",
    "relay_attribution",
    "recent_business_edit_records",
    "relay_owner_business_create",
    "relay_owner_business_edit",
    "relay_owner_business_replace",
    "run_owner_correction_relay",
    "reset_recent_edit_sources_cache",
    "row_key_for",
    "BusinessEditLinkageAdapter",
    "BusinessEditLinkageContext",
    "EditLinkageContribution",
    "assemble_edit_linkage_adapters",
    "edit_linkage_adapters",
    "canonical_contract_paths",
    "historical_evidence_paths",
    "build_workbook_preview",
    "read_source_file",
    "read_mail_body",
    "SourceFileReadError",
    "IMAGE_EXTENSIONS",
    "DOCUMENT_EXTENSIONS",
    "SUPPORTED_EXTENSIONS",
    "load_workbook_sheets",
    "MAX_WORKBOOK_BYTES",
    "browser_image_media_type",
    "prepare_browser_preview",
    "MODULE_ID",
    "SourceTraceResolver",
    "load_cached_preview",
    "module_is_enabled",
    "media_delivery_policy",
    "normalize_managed_sales_storage_key",
    "resolve_live_media_path",
    "resolve_live_media_path_async",
    "resolve_mail_attachment_path",
    "find_mail_attachment_files",
    "find_mail_attachment_file",
    "verify_mail_attachment_content",
    "resolve_managed_sales_storage_key",
    "resolve_managed_business_evidence_asset",
    "match_message_original",
    "archived_originals",
    "attached_originals",
    "read_archived_source",
    "document_original_files",
    "read_evidence_file",
    "evidence_file_reader",
    "BusinessEvidenceMediaError",
    "store_cached_preview",
    "OFFICE_SYNC_ATTENTION_ROWS",
    "OFFICE_SYNC_SCOPE",
    "office_sync_attention_behavior",
    "office_sync_duty_resolved",
    "DEFAULT_STIGNORE_TEMPLATE",
    "FolderInboxTransport",
    "is_ignored_sync_temp_file",
]


# Read-only symbols resolvable through "platform.evidence.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
