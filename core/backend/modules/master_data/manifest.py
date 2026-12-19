"""Authoritative runtime manifest for the minimal master-data facade."""

from __future__ import annotations

from typing import Any
from dataclasses import asdict

from .name_types import NAME_TYPES


MODULE_ID = "master_data"
MODULE_VERSION = "0.1.0-cp3"
OWNER_REF = f"{MODULE_ID}:catalog-owner"


_NOT_FOUND = {
    "reason": "No live evidence was fetched by this tool; read the listed ERPNext document through its read-only API.",
    "next_steps": [
        "Confirm the module_id and evidence ref/type.",
        "Read the ERPNext ToDo by bizhub_todo_key / bizhub_source_key with the read-only API account.",
        "Then read the document the ToDo references (reference_type / reference_name).",
    ],
}
# 全量历史站上主档在 ERPNext：待确认名称、待确认主档写入都是一张原生待办，证据就是这张待办和它挂的那张原生主档。
_PENDING_TODO = {
    "schema_version": "module_evidence_ref.v1",
    "ref": "master_data:pending_todo",
    "type": "business_record",
    "evidence_type": "business_record",
    "description": "待确认名称／待确认主档写入的原生待办（ERPNext ToDo）：正文写着对象、原因、建议主档、来源；开着＝待确认，关了＝驳回。",
    "source": "ERPNext ToDo",
    "locator": {"kind": "api", "value": "/api/resource/ToDo"},
    "read_api": "/api/resource/ToDo",
    "access_method": "ERPNext read-only API: ToDo filtered by bizhub_todo_key or bizhub_source_key (bos:master:candidate:<fingerprint>)",
    "fields": ["name", "status", "description", "reference_type", "reference_name", "bizhub_todo_key",
               "bizhub_source_key", "creation", "modified"],
    "tables": ["ToDo"],
    "owner": "backend/modules/master_data/erpnext_commands.py:NativeMasterWriter.propose_candidate",
    "legacy_type": "master_data_alias_candidates",
    "not_found": _NOT_FOUND,
}
_TARGET_RECORD = {
    "schema_version": "module_evidence_ref.v1",
    "ref": "master_data:todo_target_record",
    "type": "business_record",
    "evidence_type": "business_record",
    "description": "待办挂的那张原生主档（客户、供应商、单位、货品、货品组、词表单据）：它的叫法子表、老主档编号子表就是现在认到的样子。",
    "source": "ERPNext master document",
    "locator": {"kind": "api", "value": "/api/resource/{reference_type}/{reference_name}"},
    "read_api": "/api/resource/{reference_type}/{reference_name}",
    "access_method": "ERPNext read-only API: the document named by the ToDo's reference_type / reference_name",
    "fields": ["name", "bizhub_party_id", "bizhub_unit_id", "bizhub_aliases", "bizhub_master_refs", "disabled"],
    "tables": ["Customer", "Supplier", "UOM", "Item", "Item Group", "BizHub Vocabulary"],
    "owner": "backend/modules/master_data/erpnext_source.py:ErpnextNativeSource",
    "legacy_type": None,
    "not_found": _NOT_FOUND,
}
_PENDING_KINDS = (("alias_candidate_pending", "待确认名称（叫法）", "确认＝给建议主档记叫法并关待办；驳回＝关待办（以后不再提）"),
                  ("write_intent_pending", "待确认主档写入", "经主档写入意图预览→执行→回读，再关待办"))


def _agent_context() -> dict[str, Any]:
    refs = [_PENDING_TODO["ref"], _TARGET_RECORD["ref"]]
    anomalies = [{
        "anomaly_id": code, "label": label, "severity": "warning", "source": "ERPNext ToDo",
        "read_api": "/api/resource/ToDo", "handling_entrypoint": "backend/modules/master_data/session_entry.py",
        "close_rule": close, "evidence_refs": refs,
        "business_impact": "读单认不到或认不准这个名称，挂着期间相关单据按候选人工核对。",
        "current_lookup": {"mode": "reuse_existing_source", "source": "ERPNext ToDo", "read_api": "/api/resource/ToDo",
                           "live_fetch_required": False},
    } for code, label, close in _PENDING_KINDS]
    return {
        "schema_version": "bizhub.agent-module-context.v1",
        "display_name": "主数据（往来方、货品、单位、叫法）",
        "category": "master_data",
        "summary": "往来方、产品类、规格、耗材、单位、名称词表和它们的叫法；全量历史站上都是 ERPNext 原生档，待确认名称是原生待办。",
        "entities": ["party", "product", "spec", "material", "unit", "alias", "alias_candidate", "name_value"],
        "data_sources": ["ERPNext Customer", "ERPNext Supplier", "ERPNext UOM", "ERPNext Item", "ERPNext Item Group",
                         "ERPNext BizHub Vocabulary", "ERPNext ToDo"],
        "health_sources": [],
        "attention_sources": ["ERPNext ToDo"],
        "evidence_types": ["business_record"],
        "evidence_refs": [_PENDING_TODO, _TARGET_RECORD],
        "contracts": [],
        "brainmaps": [],
        "metrics": [],
        "anomalies": anomalies,
        "anomaly_sources": [{key: item[key] for key in ("anomaly_id", "severity", "source", "read_api", "handling_entrypoint",
                                                       "evidence_refs", "business_impact")}
                            | {"attention_sources": ["ERPNext ToDo"], "rule_origin": "existing_module_source"}
                            for item in anomalies],
        "custom_rules": ["一个写法在同一类主档里只指向一个对象；认不准的先记待确认名称，由人确认或驳回。",
                         "主档写入只走预览→执行→回读，不直接写库。"],
        "productization": {"foundation_capabilities": ["往来方", "货品", "单位", "叫法", "待确认名称"],
                           "plugin_shape": "主数据模块", "bizhub_specific_rules": []},
        "read_api_effects": [],
        "business_facts": [{
            "fact_id": "master_data_alias_candidate",
            "title": "一条主档待确认名称的详情：写法、种类、建议主档、来源、办到哪了",
            "tool": "master_data_alias_candidate",
            "entrypoint": "backend.modules.master_data.session_entry:read_alias_candidate_fact",
            "requires_modules": ["master_data"],
            "params": {"allowed": ["ref"], "required": ["ref"], "example": {"ref": "2gvf4ja34r"}},
            "official_sources": ["ERPNext ToDo"],
            "page": None,
            "example_questions": ["待办 2gvf4ja34r 这条待确认名称建议挂哪一家、来源是哪条消息"],
            "notes": "ref 填待办单号、待确认名称编号或搬迁前的老编号都行。回写法 raw_text、种类 domain、建议主档 suggested"
                     "（种类:编号）和 suggested_name、来源 source_key（群消息或邮件的来源键）、办理结果 decision"
                     "（空＝还没办，确认／驳回／撤回）和确认后挂到哪 target。办理走统一更正入口 master_data_alias_candidates。",
        }],
    }


def master_data_module_manifest(
    source_commit: str,
    migrations: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    _ = migrations
    return {
        "schema_version": "bizhub.runtime-module-manifest.v1",
        "module_id": MODULE_ID,
        "module_version": MODULE_VERSION,
        "name_types": {key: {**asdict(value), "scope_dimensions": list(value.scope_dimensions),
                              "reference_fields": list(value.reference_fields)} for key, value in NAME_TYPES.items()},
        "source": {"kind": "generic", "commit": source_commit},
        "package": {
            "backend": "backend.modules.master_data",
            "public_api": "backend.modules.master_data.public:run_standard_read",
            "frontend_entry": None,
        },
        "dependencies": ["kernel.profile_registry", "kernel.runtime"],
        "capabilities": {
            "provides": ["master-data.identity", "master-data.location-catalog", "document.catalog.master_data"],
            "requires": ["kernel.profile-registry"],
        },
        "surfaces": {
            "routes": [],
            "ui_routes": [],
            "jobs": [],
            "mcp_tools": [],
            "actions": [],
            "migrations": [],
        },
        "ownership": {
            "record_types": [],
            "tables": [],
        },
        "activation": {"mode": "build-time", "retains_existing_data_when_disabled": True},
        "agent_context": _agent_context(),
    }
