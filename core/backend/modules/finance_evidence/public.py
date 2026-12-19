"""Public policies and activation gate for the generic finance-evidence module."""

from __future__ import annotations


from backend.architecture.enterprise_operations_public import PrivateOperationsModuleDisabledError
from backend.modules.platform.agent_runtime.public import (
    runtime_module_is_enabled as _module_is_enabled,
    require_runtime_module_enabled as require_module_enabled,
)

MODULE_ID = "finance_evidence"

from .policy import FinanceEvidencePolicy


def module_is_enabled(*, registry=None) -> bool:
    return _module_is_enabled(MODULE_ID, registry=registry)


def require_finance_evidence_module_enabled(*, registry=None) -> None:
    require_module_enabled(MODULE_ID, "finance_evidence_module_disabled", registry=registry)


__all__ = [
    "FinanceEvidencePolicy",
    "PrivateOperationsModuleDisabledError",
    "module_is_enabled",
    "require_finance_evidence_module_enabled",
]


def __getattr__(name: str):
    if name == "get_tax_invoice_detail":
        from .tax_invoice_service import get_tax_invoice_detail as _get_tax_invoice_detail

        return _get_tax_invoice_detail
    if name == "read_migrated_tax_invoice":
        from .tax_invoice_service import read_migrated_tax_invoice

        return read_migrated_tax_invoice
    if name == "exact_sales_invoice_rows":
        from .tax_invoice_service import _exact_sales_invoice_rows

        return _exact_sales_invoice_rows
    if name == "issued_tax_invoice_resolution_map":
        from .tax_invoice_service import _issued_tax_invoice_resolution_map

        return _issued_tax_invoice_resolution_map
    if name == "build_issued_tax_invoice_resolution_map":
        from .issued_invoice_resolution import build_issued_tax_invoice_resolution_map

        return build_issued_tax_invoice_resolution_map
    if name == "apply_tax_invoice_archive":
        # 开出、收到发票的唯一通用入口（owner-delegation）：各采集来源只把票交到这里。
        from .tax_invoice_service import apply_tax_invoice_archive as _apply_tax_invoice_archive

        return _apply_tax_invoice_archive
    if name == "TaxInvoiceArchiveError":
        from .tax_invoice_service import TaxInvoiceArchiveError as _TaxInvoiceArchiveError

        return _TaxInvoiceArchiveError
    if name == "OWNER_THRESHOLD_DEFAULTS":
        from .bank_payment_proof_attention import OWNER_THRESHOLD_DEFAULTS as _OWNER_THRESHOLD_DEFAULTS

        return _OWNER_THRESHOLD_DEFAULTS
    if name == "THRESHOLD_IMPACT_PREVIEWERS":
        from .bank_payment_proof_attention import THRESHOLD_IMPACT_PREVIEWERS as _THRESHOLD_IMPACT_PREVIEWERS

        return _THRESHOLD_IMPACT_PREVIEWERS
    if name == "native_funds":
        # 老板五数、逐笔来源分页、手续费分录与内部划转双边对账（本人账本会话，官方报表与对账工具）。
        from . import native_funds as _native_funds

        return _native_funds
    if name in {"einvoice_intake", "fund_statement_import", "expense_claims"}:
        # Wave 4：数电票多载体收件、资金明细导入防重、不装人事模块的费用报销（合议 6.1、6.4）。
        import importlib

        return importlib.import_module(f"{__name__.rsplit('.', 1)[0]}.{name}")
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__.append("get_tax_invoice_detail")
__all__.append("read_migrated_tax_invoice")
__all__.append("exact_sales_invoice_rows")
__all__.append("issued_tax_invoice_resolution_map")
__all__.append("build_issued_tax_invoice_resolution_map")
__all__.append("TaxInvoiceArchiveError")
__all__.append("apply_tax_invoice_archive")
__all__.append("OWNER_THRESHOLD_DEFAULTS")
__all__.append("THRESHOLD_IMPACT_PREVIEWERS")



def attention_policy_contribution():
    """Expose the module's on-duty attention policy slots to the platform chain."""
    from .attention_policy import attention_policy_contribution as provide

    return provide()


__all__.append("attention_policy_contribution")


# Read-only symbols resolvable through "finance_evidence.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = (
    "OWNER_THRESHOLD_DEFAULTS",
    "THRESHOLD_IMPACT_PREVIEWERS",
    "TaxInvoiceArchiveError",
    "get_tax_invoice_detail",
    "read_migrated_tax_invoice",
    "exact_sales_invoice_rows",
    "issued_tax_invoice_resolution_map",
    "build_issued_tax_invoice_resolution_map",
)


def document_catalog_contribution():
    """Expose this module's legacy-document enumerators to the document kernel (backfill pack)."""
    from .document_catalog import document_catalog_contribution as provide

    return provide()


__all__.append("document_catalog_contribution")
__all__.append("native_funds")
__all__.extend(["einvoice_intake", "fund_statement_import", "expense_claims"])
