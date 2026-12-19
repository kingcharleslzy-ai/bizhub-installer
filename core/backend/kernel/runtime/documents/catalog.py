"""单据目录装配：启用模块经 ``document.catalog.<module_id>`` 各自提供目录片段。

装配方式同 ``compiler_policy`` 的槽位机制：只收已启用模块，模块只能声明自己的
单据类型；同一单据类型、同一物品类别的台账端口各只能有一个提供者。
每个类型的切换模式（``legacy``/``kernel``）写在目录条目里，默认
``legacy``；回滚只改这一处，不回滚 schema。
"""

from __future__ import annotations

from dataclasses import dataclass, field
import inspect
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Iterable, Mapping

from .contracts import (
    CUTOVER_MODES,
    INVARIANT_MODES,
    DocumentCatalogContribution,
    DocumentKernelError,
    DocumentTypeSpec,
    ItemKindDisplay,
    LedgerAdapter,
    MigratedDocumentEffect,
)
from .existing_document import ExistingDocumentCatalog

CATALOG_CAPABILITY_PREFIX = "document.catalog."
CATALOG_SYMBOL = "document_catalog_contribution"


@dataclass(frozen=True)
class DocumentCatalog:
    specs: Mapping[str, DocumentTypeSpec] = field(default_factory=dict)
    adapters: Mapping[str, LedgerAdapter] = field(default_factory=dict)
    supplement_words: tuple[str, ...] = ()
    correction_words: tuple[str, ...] = ()
    source_identity_tokens: Callable[[Any], Iterable[str]] | None = None
    item_kinds: Mapping[str, ItemKindDisplay] = field(default_factory=dict)
    classify_item: Callable[[str, Mapping[str, Any]], str | None] | None = None
    migrated_document_resolver: Callable[..., Awaitable[MigratedDocumentEffect | None]] | None = None

    def item_kind_of(self, doc_type: str, row: Mapping[str, Any]) -> ItemKindDisplay | None:
        """这一行是哪种物品：单据只登记一种物品就是那种；登记多种（或不是单据行）时按
        客户配置的判别函数看结构化字段；判不出返回 ``None``。"""

        spec = self.spec_for(doc_type)
        declared = sorted(item for item in (spec.item_kinds if spec else ()) if item in self.item_kinds)
        if len(declared) == 1:
            return self.item_kinds[declared[0]]
        kind = self.classify_item(doc_type, row) if self.classify_item is not None else None
        if kind and declared and kind not in declared:
            return None
        return self.item_kinds.get(kind) if kind else None

    def spec_for(self, doc_type: str) -> DocumentTypeSpec | None:
        return self.specs.get(str(doc_type or ""))

    def spec(self, doc_type: str) -> DocumentTypeSpec:
        spec = self.spec_for(doc_type)
        if spec is None:
            raise DocumentKernelError("document_type_not_catalogued", str(doc_type))
        return spec

    def adapter(self, item_kind: str) -> LedgerAdapter:
        adapter = self.adapters.get(item_kind)
        if adapter is None:
            raise DocumentKernelError("ledger_adapter_missing", item_kind)
        return adapter

    def cutover(self, doc_type: str) -> str:
        """未登记的类型一律 ``legacy``（旧路径照常写）。"""

        spec = self.spec_for(doc_type)
        return spec.cutover if spec is not None else "legacy"

    def existing_document_catalog(self) -> ExistingDocumentCatalog:
        """已有单据匹配的口径；``match`` 每次现取，阈值表更新后下一次调用即生效。"""

        return ExistingDocumentCatalog(
            rules=tuple(spec.match() for spec in self.specs.values() if spec.match is not None),
            supplement_words=self.supplement_words,
            correction_words=self.correction_words,
            source_identity_tokens=self.source_identity_tokens,
        )


def _validate_spec(spec: DocumentTypeSpec, module_id: str) -> None:
    if spec.owner_module != module_id:
        raise ValueError(f"document_catalog_foreign_type:{spec.doc_type}:{module_id}")
    if (len(set(spec.display_fields)) != len(spec.display_fields)
            or any(not spec.field_labels_zh.get(key) for key in spec.display_fields)
            or set(spec.display_numeric_units) - set(spec.display_fields)):
        raise ValueError(f"document_catalog_display_invalid:{spec.doc_type}")
    if spec.cutover not in CUTOVER_MODES:
        raise ValueError(f"document_catalog_cutover_invalid:{spec.doc_type}:{spec.cutover}")
    if any(mode not in INVARIANT_MODES for mode in spec.invariant_modes.values()):
        raise ValueError(f"document_catalog_invariant_mode_invalid:{spec.doc_type}")
    if spec.cutover != "legacy" and spec.owner is None:
        raise ValueError(f"document_catalog_owner_missing:{spec.doc_type}")
    if not spec.source_kinds:
        raise ValueError(f"document_catalog_source_kinds_missing:{spec.doc_type}")


def assemble_document_catalog(contributions: Iterable[DocumentCatalogContribution]) -> DocumentCatalog:
    specs: dict[str, DocumentTypeSpec] = {}
    adapters: dict[str, LedgerAdapter] = {}
    supplement_words: list[str] = []
    correction_words: list[str] = []
    identity_tokens: list[Callable[[Any], Iterable[str]]] = []
    item_kinds: dict[str, ItemKindDisplay] = {}
    classifiers: list[Callable[[str, Mapping[str, Any]], str | None]] = []
    migrated_resolver = None
    for contribution in contributions:
        for spec in contribution.specs:
            _validate_spec(spec, contribution.module_id)
            if spec.doc_type in specs:
                raise ValueError(f"document_catalog_type_ambiguous:{spec.doc_type}")
            specs[spec.doc_type] = spec
        for adapter in contribution.ledger_adapters:
            if adapter.item_kind in adapters:
                raise ValueError(f"document_catalog_adapter_ambiguous:{adapter.item_kind}")
            adapters[adapter.item_kind] = adapter
        supplement_words.extend(contribution.supplement_words)
        correction_words.extend(contribution.correction_words)
        if contribution.source_identity_tokens is not None:
            identity_tokens.append(contribution.source_identity_tokens)
        for kind in contribution.item_kinds:
            if kind.item_kind in item_kinds:
                raise ValueError(f"document_catalog_item_kind_ambiguous:{kind.item_kind}")
            if not kind.dimensions or len({item.field for item in kind.dimensions}) != len(kind.dimensions):
                raise ValueError(f"document_catalog_item_kind_invalid:{kind.item_kind}")
            item_kinds[kind.item_kind] = kind
        if contribution.classify_item is not None:
            classifiers.append(contribution.classify_item)
        if contribution.migrated_document_resolver is not None:
            if migrated_resolver is not None:
                raise ValueError("migrated_document_resolver_ambiguous")
            migrated_resolver = contribution.migrated_document_resolver
    if len(identity_tokens) > 1:
        raise ValueError("document_catalog_source_identity_ambiguous")
    if len(classifiers) > 1:
        raise ValueError("document_catalog_item_classifier_ambiguous")
    for spec in specs.values():
        missing = sorted(kind for kind in spec.item_kinds if kind not in adapters)
        if spec.cutover != "legacy" and missing:
            raise ValueError(f"document_catalog_adapter_missing:{spec.doc_type}:{','.join(missing)}")
    return DocumentCatalog(
        specs=MappingProxyType(specs),
        adapters=MappingProxyType(adapters),
        supplement_words=tuple(dict.fromkeys(supplement_words)),
        correction_words=tuple(dict.fromkeys(correction_words)),
        source_identity_tokens=identity_tokens[0] if identity_tokens else None,
        item_kinds=MappingProxyType(item_kinds),
        classify_item=classifiers[0] if classifiers else None,
        migrated_document_resolver=migrated_resolver,
    )


def contributions_from_registry(registry: Any) -> list[DocumentCatalogContribution]:
    found: list[DocumentCatalogContribution] = []
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"{CATALOG_CAPABILITY_PREFIX}{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        provider = registry.resolve_capability(capability, CATALOG_SYMBOL)
        contribution = provider(registry) if inspect.signature(provider).parameters else provider()
        if (
            not isinstance(contribution, DocumentCatalogContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"document_catalog_provider_mismatch:{module_id}")
        found.append(contribution)
    return found


_CATALOG: DocumentCatalog | None = None


def check_document_catalog_installation(catalog: DocumentCatalog) -> None:
    """Reject a conflicting process catalog without publishing any state."""

    if _CATALOG is not None and _CATALOG is not catalog:
        raise RuntimeError(
            "document_catalog_already_installed:"
            "this process serves one Host; restart instead of switching"
        )


def install_document_catalog(catalog: DocumentCatalog) -> None:
    """Publish the completed catalog selected by the process Agent Host."""

    global _CATALOG
    check_document_catalog_installation(catalog)
    _CATALOG = catalog


def document_catalog() -> DocumentCatalog:
    """Read the catalog published with the process Agent Host."""

    if _CATALOG is None:
        raise RuntimeError(
            "document_catalog_not_installed:"
            "the process entrypoint must install the Agent Host before any "
            "document catalog is queried"
        )
    return _CATALOG
