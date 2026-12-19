"""Single-customer, process-level read-only Agent Host assembly.

The Host (the application entrypoint that knows which customer this process
serves) assembles every customer-derived Agent contract exactly once from the
Registry it selected, then installs the finished assembly.  Platform modules
only build definitions on import; every customer-derived query — contracts,
record specs, compiler policy, identifier grammar, business labels and the
runtime fingerprints — reads this installed assembly. The process entrypoint
must install the Host explicitly before any customer-derived query.

The assembly is read-only: installing the same Host again is a no-op and
installing a different one is rejected, so a process never mixes contracts
from two customers.  It deliberately holds no DB session, candidate, queue or
transaction state.
"""

from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Mapping

from backend.kernel.runtime.public import (
    BusinessWriteOwner,
    BusinessWriteOwnership,
    DocumentCatalog,
    assemble_business_write_ownership,
    assemble_document_catalog,
    contributions_from_registry,
    get_business_write_owner as catalog_business_write_owner,
)

from .compiler_policy import CompilerPolicy, assemble_compiler_policy
from .contributions import AgentContracts, assemble_agent_contracts
from .record_contract import RuntimeRecordSpec, shared_record_specs
from .business_text_catalog import assemble_business_text_labels


@dataclass(frozen=True)
class AgentHostFingerprints:
    """The four fingerprints of one fully assembled Host."""

    inference: str
    visual: str
    deterministic: str
    runtime: str


@dataclass(frozen=True)
class AgentHostAssembly:
    """One customer's complete, immutable Agent contract set."""

    registry: Any
    contracts: AgentContracts
    record_specs: tuple[RuntimeRecordSpec, ...]
    record_spec_index: Mapping[str, RuntimeRecordSpec]
    compiler_policy: CompilerPolicy
    identifier_grammar: Any
    business_text_labels: Mapping[str, Mapping[str, str]]
    business_write_ownership: BusinessWriteOwnership
    document_catalog: DocumentCatalog
    fingerprints: AgentHostFingerprints
    formal_agent_names: tuple[str, ...]
    formal_relation_types_by_agent: Mapping[str, tuple[str, ...]]
    master_data_domains_by_agent: Mapping[str, tuple[str, ...]]


def assemble_agent_host(registry: Any) -> AgentHostAssembly:
    """Build every dependency locally; construction never publishes process state."""

    from backend.kernel.runtime.public import resolve_identifier_grammar

    ownership = assemble_business_write_ownership(registry.payload.get("modules", []))
    grammar = resolve_identifier_grammar(registry)
    catalog = assemble_document_catalog(contributions_from_registry(registry))
    from .business_agent_registry import (
        compute_deterministic_fingerprint,
        compute_inference_fingerprint,
        compute_runtime_fingerprint,
        compute_visual_fingerprint,
    )

    contracts = assemble_agent_contracts(registry, identifier_grammar=grammar)
    record_specs = tuple(sorted(
        (*contracts.records, *shared_record_specs(contracts.roles.values())),
        key=lambda spec: spec.record_type,
    ))
    for spec in record_specs:
        if spec.effect != "write":
            continue
        owner = catalog_business_write_owner(spec.owner_record_type or "", catalog=ownership)
        if owner is None or owner.canonical_writer != spec.owner:
            raise ValueError(f"agent_host_business_write_owner_mismatch:{spec.record_type}")
    policy = assemble_compiler_policy(registry)
    observation_roles = {
        name: role for name, role in contracts.roles.items() if role.observation_role
    }
    inference = compute_inference_fingerprint(contracts, record_specs)
    visual = compute_visual_fingerprint(contracts, record_specs)
    deterministic = compute_deterministic_fingerprint(contracts, record_specs, ownership)
    fingerprints = AgentHostFingerprints(
        inference=inference,
        visual=visual,
        deterministic=deterministic,
        runtime=compute_runtime_fingerprint(inference, visual, deterministic),
    )
    return AgentHostAssembly(
        registry=registry,
        contracts=contracts,
        record_specs=record_specs,
        record_spec_index=MappingProxyType({
            spec.record_type: spec for spec in record_specs
        }),
        compiler_policy=policy,
        identifier_grammar=grammar,
        business_text_labels=MappingProxyType({
            module_id: MappingProxyType(dict(labels))
            for module_id, labels in assemble_business_text_labels(registry).items()
        }),
        business_write_ownership=ownership,
        document_catalog=catalog,
        fingerprints=fingerprints,
        formal_agent_names=tuple(observation_roles),
        formal_relation_types_by_agent=MappingProxyType({
            name: role.relation_types for name, role in observation_roles.items()
        }),
        master_data_domains_by_agent=MappingProxyType({
            name: role.master_data_domains for name, role in contracts.roles.items()
        }),
    )


_INSTALLED: AgentHostAssembly | None = None


def install_agent_host(assembly: AgentHostAssembly) -> None:
    """Publish one complete assembly; same Host again is a no-op, another is rejected."""

    global _INSTALLED
    if _INSTALLED is not None:
        if _INSTALLED.registry == assembly.registry:
            return
        raise RuntimeError(
            "agent_host_already_installed:"
            "this process serves one customer; restart instead of switching Hosts"
        )
    from backend.kernel.runtime.public import (
        check_document_catalog_installation,
        check_identifier_grammar_installation,
        install_document_catalog,
        install_identifier_grammar,
    )
    from backend.modules.platform.agent_attention.public import (
        check_attention_registry_install,
        install_attention_registry,
    )

    check_identifier_grammar_installation(assembly.identifier_grammar)
    check_document_catalog_installation(assembly.document_catalog)
    check_attention_registry_install(assembly.registry)
    install_identifier_grammar(assembly.identifier_grammar)
    install_document_catalog(assembly.document_catalog)
    install_attention_registry(assembly.registry)
    _INSTALLED = assembly


def initialize_agent_host(registry: Any) -> AgentHostAssembly:
    """Construct and publish once, rejecting another Registry before construction."""

    if _INSTALLED is not None:
        if _INSTALLED.registry == registry:
            return _INSTALLED
        raise RuntimeError(
            "agent_host_already_installed:"
            "this process serves one customer; restart instead of switching Hosts"
        )
    assembly = assemble_agent_host(registry)
    install_agent_host(assembly)
    return assembly


def installed_agent_host() -> AgentHostAssembly:
    """Read the installed Host; queries never select or assemble a Profile."""

    if _INSTALLED is None:
        raise RuntimeError(
            "agent_host_not_installed:the process entrypoint must install its Host "
            "with initialize_runtime(profile_id) before querying it"
        )
    return _INSTALLED


def get_business_write_owner(record_type: str) -> BusinessWriteOwner | None:
    return catalog_business_write_owner(
        record_type, catalog=installed_agent_host().business_write_ownership,
    )


def list_business_write_owners() -> list[dict[str, Any]]:
    from backend.kernel.runtime.public import list_business_write_owners as query

    return query(catalog=installed_agent_host().business_write_ownership)


def summarize_business_write_ownership() -> dict[str, Any]:
    from backend.kernel.runtime.public import summarize_business_write_ownership as query

    return query(catalog=installed_agent_host().business_write_ownership)


def validate_business_write_ownership() -> list[str]:
    from backend.kernel.runtime.public import validate_business_write_ownership as query

    return query(catalog=installed_agent_host().business_write_ownership)
