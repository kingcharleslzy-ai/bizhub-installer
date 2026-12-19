"""Load the permanent formal Runtime manifests for build-time Profiles."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.architecture.profile_registry import registry_files


PLATFORM_FORMAL_MODULE_IDS = (
    "kernel.identity",
    "kernel.rule_governance",
    "kernel.runtime",
    "kernel.ui_shell",
    "platform.agent_attention",
    "platform.agent_interface",
    "platform.agent_runtime",
    "platform.business_edit",
    "platform.evidence",
    "platform.message_operations",
    "platform.notification",
    "platform.operations",
    "platform.source_ingress",
    "platform.workflow",
    "sales_settlement",
    "material_inventory",
    "procurement_settlement",
    "attendance",
    "electricity",
    "office_daily",
    "finance_evidence",
    "inventory_stocktake",
    "master_data_entry",
    "entry",
)
FORMAL_MANIFEST_DIRECTORY = Path("backend/architecture/formal_manifests")


def formal_module_ids(*, root: Path, profile_id: str | None) -> tuple[str, ...]:
    """The Profile Lock's modules that have a formal manifest, in Lock (dependency) order."""

    lock_path = root / registry_files(profile_id).profile_lock
    try:
        lock = json.loads(lock_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load Profile Lock {lock_path}: {exc}") from exc
    return tuple(
        module_id
        for module_id in (str(item.get("module_id") or "") for item in lock.get("modules") or [])
        if (root / FORMAL_MANIFEST_DIRECTORY / f"{module_id}.runtime-module-manifest.v1.json").is_file()
    )


def load_formal_runtime_manifests(
    *,
    root: Path,
    profile_id: str | None,
    module_ids: tuple[str, ...] | None = None,
) -> list[dict[str, Any]]:
    """Return a Profile's stable manifest templates in dependency order.

    ``module_ids`` names the templates directly, for a Profile generator that
    writes the Lock these ids would otherwise be read from.

    A template's ``source.commit`` is its last contract revision, not the
    current release head. Registry generation decides whether that revision
    changed and binds the release head only for contracts that actually did.
    """

    manifests: list[dict[str, Any]] = []
    for module_id in module_ids or formal_module_ids(root=root, profile_id=profile_id):
        relative_path = (
            FORMAL_MANIFEST_DIRECTORY
            / f"{module_id}.runtime-module-manifest.v1.json"
        )
        try:
            manifest = json.loads((root / relative_path).read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(
                f"cannot load formal platform manifest {relative_path}: {exc}"
            ) from exc
        if manifest.get("module_id") != module_id:
            raise ValueError(
                f"formal platform manifest identity mismatch: {relative_path}"
            )
        manifests.append(manifest)
    return manifests


WORKER_ROLE_REF_PREFIX = "worker-role|backend/worker_main.py|"


def worker_bindings(modules: list[dict[str, Any]], *, profile_id: str) -> list[dict[str, str]]:
    """Only enabled worker roles. The profile owns its API jobs and startup options.

    A worker role is a manifest ``surfaces.jobs`` entry whose ``runtime_ref`` is
    ``worker-role|backend/worker_main.py|<job_id>``; ``backend.worker_main`` reads exactly these
    bindings back from the Registry. One declaration per role, no second list to forget
    (11-14 #2226: the ingest process did not know ``erpnext_sales_shadow``)."""
    workers = [
        {
            "surface": "worker",
            "job_id": str(job["job_id"]),
            "factory": str(job["entrypoint"]),
            "runtime_source": "backend/worker_main.py",
            "runtime_target": str(job["job_id"]),
            "module_id": str(module["module_id"]),
        }
        for module in modules
        for job in (module.get("surfaces") or {}).get("jobs") or []
        if str(job.get("runtime_ref") or "") in {
            WORKER_ROLE_REF_PREFIX + str(job["job_id"]),
            WORKER_ROLE_REF_PREFIX + str(job["job_id"]) + f"|profile_scope={profile_id}",
        }
    ]
    roles = [item["job_id"] for item in workers]
    if len(roles) != len(set(roles)):
        raise SystemExit(f"worker role declared by more than one manifest job: {sorted(roles)}")
    for worker in workers:
        module, sep, symbol = worker["factory"].partition(":")
        if not sep or not module or not symbol.isidentifier() or not all(p.isidentifier() for p in module.split(".")):
            raise ValueError(f"invalid worker entrypoint: {worker['job_id']}")
    return workers


__all__ = [
    "worker_bindings",
    "FORMAL_MANIFEST_DIRECTORY",
    "PLATFORM_FORMAL_MODULE_IDS",
    "formal_module_ids",
    "load_formal_runtime_manifests",
]
