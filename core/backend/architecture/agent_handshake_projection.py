"""Project the existing Profile Registry into a read-only source handshake.

This module is deliberately a projection only.  It does not register
operations, expose MCP or HTTP endpoints, grant mutation scopes, or inspect a
running BizHub instance.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlsplit, urlunsplit

from backend.architecture.agent_protocol_contract import validate_agent_protocol_artifact
from backend.architecture.profile_registry import registry_files
from backend.kernel.profile_registry import (
    RegistryFiles,
    RuntimeRegistry,
    RuntimeRegistryError,
    digest_json,
)


PROTOCOL_VERSION = "1.0.0-draft.1"
DEFAULT_READ_SCOPES = ("docs.read", "module.read", "system.read")


class AgentHandshakeProjectionError(RuntimeError):
    """Fail-closed error raised before a trustworthy handshake exists."""

    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


@dataclass(frozen=True)
class SourceWorkspaceIdentity:
    repository: str
    branch: str
    head_commit: str
    working_tree_dirty: bool


def _git(repo_root: Path, *arguments: str, required: bool = True) -> str | None:
    try:
        completed = subprocess.run(
            ["git", "-C", str(repo_root), *arguments],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AgentHandshakeProjectionError("source_workspace_git_error", str(exc)) from exc
    if completed.returncode == 0:
        return completed.stdout.strip()
    if not required:
        return None
    detail = completed.stderr.strip() or completed.stdout.strip() or "git command failed"
    raise AgentHandshakeProjectionError("source_workspace_git_error", detail)


def inspect_source_workspace(repo_root: Path) -> SourceWorkspaceIdentity:
    root = repo_root.resolve()
    top_level = Path(str(_git(root, "rev-parse", "--show-toplevel"))).resolve()
    if top_level != root:
        raise AgentHandshakeProjectionError(
            "source_workspace_root_mismatch",
            f"expected repository root {root}, got {top_level}",
        )

    head_commit = str(_git(root, "rev-parse", "HEAD")).lower()
    branch = _git(root, "symbolic-ref", "--quiet", "--short", "HEAD", required=False) or "HEAD"
    repository = _public_repository_ref(
        _git(root, "remote", "get-url", "origin", required=False),
        repo_root=root,
    )
    dirty = bool(_git(root, "status", "--porcelain", "--untracked-files=normal"))
    return SourceWorkspaceIdentity(
        repository=repository,
        branch=branch,
        head_commit=head_commit,
        working_tree_dirty=dirty,
    )


def _public_repository_ref(value: str | None, *, repo_root: Path) -> str:
    """Return a portable repository identity without embedded credentials."""

    raw = str(value or "").strip()
    if not raw:
        return f"local://{repo_root.name}"

    parsed = urlsplit(raw)
    if parsed.scheme in {"http", "https", "ssh", "git"} and parsed.hostname:
        host = parsed.hostname
        if parsed.port is not None:
            host = f"{host}:{parsed.port}"
        return urlunsplit((parsed.scheme, host, parsed.path, "", ""))

    if parsed.scheme == "file" or Path(raw).is_absolute():
        return f"local://{repo_root.name}"

    scp_like = re.fullmatch(r"(?:[^@/:\s]+@)?([^:/\s]+):(.+)", raw)
    if scp_like:
        host, path = scp_like.groups()
        return f"ssh://{host}/{path.lstrip('/')}"
    return raw


def _registry_files(root: Path, profile_id: str) -> RegistryFiles:
    try:
        files = registry_files(profile_id)
    except RuntimeRegistryError:
        files = None
    if files is None or not (root / files.profile_lock).is_file():
        raise AgentHandshakeProjectionError(
            "source_workspace_profile_unknown",
            f"unknown profile {profile_id!r}: no backend/profiles/<profile>.lock.json",
        )
    return files


def _repo_resource(path: str, *, section: str, digest: str) -> str:
    return f"repo://{path}?sha256={digest}#/{section}"


def _freshness(value: datetime | None) -> str:
    moment = value or datetime.now(timezone.utc)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise AgentHandshakeProjectionError(
            "source_workspace_freshness_timezone_missing",
            "freshness_at must include a timezone",
        )
    return moment.isoformat(timespec="seconds")


def build_source_workspace_handshake(
    *,
    repo_root: Path,
    profile_id: str,
    session_id: str = "session.source-workspace.cli",
    freshness_at: datetime | None = None,
) -> dict[str, Any]:
    """Build and validate a read-only handshake from current repository facts."""

    root = repo_root.resolve()
    files = _registry_files(root, profile_id)
    workspace = inspect_source_workspace(root)

    # RuntimeRegistry.load is the existing fail-closed authority for the Profile
    # Lock, generated Registry, module manifests, and effective system map.
    registry = RuntimeRegistry.load(root, files=files)
    effective_system_map = registry.effective_system_map()
    effective_system_map_digest = digest_json(effective_system_map)
    module_manifest_digest = digest_json(list(registry.payload.get("modules") or []))
    from backend.architecture.agent_operation_registry import (
        PROFILE_WITHOUT_OPERATIONS,
        AgentOperationRegistryError,
        build_readonly_operation_registry,
    )

    missing_context = []
    operation_registry_ref = "unavailable://operation-registry"
    try:
        operation_registry = build_readonly_operation_registry(
            repo_root=root,
            profile_id=files.profile_id,
        )
    except AgentOperationRegistryError as exc:
        if exc.code != PROFILE_WITHOUT_OPERATIONS:
            raise
        missing_context.append("operation_registry")
    else:
        operation_registry_ref = (
            "bizhub://agent/operation-registry/"
            f"{files.profile_id}?sha256={digest_json(operation_registry)}"
        )
    handoff_supported = not missing_context

    handshake = {
        "schema_version": "bizhub.agent-handshake.v1",
        "protocol": {
            "name": "bizhub-agent-protocol",
            "version": PROTOCOL_VERSION,
            "minimum_compatible_version": PROTOCOL_VERSION,
        },
        "system": {
            "system_id": "bizhub",
            "context_kind": "source_workspace",
            "repository": workspace.repository,
            "branch": workspace.branch,
            "head_commit": workspace.head_commit,
            "working_tree_dirty": workspace.working_tree_dirty,
            "profile_target": files.profile_id,
        },
        "session": {
            "session_id": session_id,
            "role": "observer",
            "granted_scopes": list(DEFAULT_READ_SCOPES),
            "expires_at": None,
            "default_mode": "read_only",
        },
        "discovery": {
            "transports": ["cli"],
            "operation_registry": operation_registry_ref,
            "system_map": _repo_resource(
                files.registry,
                section="effective_system_map",
                digest=effective_system_map_digest,
            ),
            "module_registry": _repo_resource(
                files.registry,
                section="modules",
                digest=module_manifest_digest,
            ),
            "documentation_index": "repo://docs/current-contracts",
        },
        "safety": {
            "default_mutation_allowed": False,
            "runtime_direct_sql_allowed": False,
            "runtime_arbitrary_command_allowed": False,
            "production_self_modify_allowed": False,
            "owner_delegation_required": True,
            "scope_elevation": "explicit",
        },
        "handoff": {
            "supported": handoff_supported,
            "schema_version": "bizhub.agent-handoff.v1" if handoff_supported else None,
        },
        "diagnostics": {
            "freshness_at": _freshness(freshness_at),
            "missing_context": missing_context,
            "drift_flags": [],
        },
    }

    validation = validate_agent_protocol_artifact(handshake)
    if validation["status"] != "ok":
        raise AgentHandshakeProjectionError(
            "source_workspace_handshake_invalid",
            json.dumps(validation["violations"], ensure_ascii=False, sort_keys=True),
        )
    return handshake


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Print a read-only BizHub source workspace handshake as JSON.")
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--profile", required=True, help="Profile id: backend/profiles/<id>.lock.json")
    parser.add_argument("--session-id", default="session.source-workspace.cli")
    args = parser.parse_args(argv)

    try:
        handshake = build_source_workspace_handshake(
            repo_root=args.repo_root,
            profile_id=args.profile,
            session_id=args.session_id,
        )
    except (AgentHandshakeProjectionError, RuntimeRegistryError) as exc:
        error = {
            "status": "error",
            "code": getattr(exc, "code", "source_workspace_handshake_failed"),
            "message": getattr(exc, "message", str(exc)),
        }
        print(json.dumps(error, ensure_ascii=False, sort_keys=True), file=sys.stderr)
        return 2

    print(json.dumps(handshake, ensure_ascii=False, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
