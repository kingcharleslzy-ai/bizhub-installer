"""Fail-closed immutable-release gate for the four semantic Agent workers."""

from __future__ import annotations

from backend.config import settings
from dataclasses import dataclass
import os
from pathlib import Path
import subprocess
from typing import Callable

from backend.architecture.runtime_startup import declared_profile_id

from .business_agent_registry import runtime_fingerprint, stable_json
from .business_agent_semantic_contract import SEMANTIC_RUNTIME_VERSION


FORMAL_RUNTIME_ROLES = ("growth", "processing", "trade", "mail")
# The four formal roles run as loops of one ingest worker process and share its release pin.
FORMAL_RUNTIME_PIN_ROLE = "ingest"
# The live release tree; unset outside a deployment (site configuration deploy_root).
DEFAULT_BACKEND_ROOT = Path(settings.deploy_root) if settings.deploy_root else None
FingerprintProbe = Callable[[str, Path, Path], str]


class BusinessAgentSemanticFingerprintError(RuntimeError):
    """A formal worker must not claim sources under a mixed contract release."""


@dataclass(frozen=True)
class RuntimeRoleFingerprint:
    role: str
    release_commit: str
    repo_path: str
    python_path: str
    fingerprint: str

    def to_payload(self) -> dict[str, str]:
        return {
            "role": self.role,
            "release_commit": self.release_commit,
            "repo_path": self.repo_path,
            "python_path": self.python_path,
            "fingerprint": self.fingerprint,
        }


_PROBE_CACHE: dict[tuple[str, str], str] = {}


def semantic_runtime_fingerprint() -> str:
    return runtime_fingerprint()


def _read_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _is_full_commit(value: str) -> bool:
    return len(value) == 40 and all(
        character in "0123456789abcdef" for character in value.lower()
    )


def _default_probe(role: str, repo_path: Path, python_path: Path) -> str:
    del role
    key = (str(repo_path), str(python_path))
    cached = _PROBE_CACHE.get(key)
    if cached:
        return cached
    env = os.environ.copy()
    profile_id = declared_profile_id()
    if profile_id:
        env["BIZHUB_RUNTIME_PROFILE_ID"] = profile_id
    else:
        env.pop("BIZHUB_RUNTIME_PROFILE_ID", None)
    result = subprocess.run(
        [
            str(python_path),
            "-c",
            (
                "from backend.architecture.runtime_startup import declare_runtime_from_settings; "
                "declare_runtime_from_settings(); "
                "from backend.modules.platform.agent_runtime.business_agent_semantic_gate "
                "import semantic_runtime_fingerprint; "
                "print(semantic_runtime_fingerprint())"
            ),
        ],
        cwd=repo_path,
        check=False,
        capture_output=True,
        text=True,
        timeout=20,
        env=env,
    )
    fingerprint = result.stdout.strip()
    if result.returncode != 0 or len(fingerprint) != 64:
        detail = (result.stderr or result.stdout).strip()[-500:]
        raise BusinessAgentSemanticFingerprintError(
            "business_agent_semantic_fingerprint_probe_failed:"
            f"{repo_path}:{result.returncode}:{detail}"
        )
    _PROBE_CACHE[key] = fingerprint
    return fingerprint


def inspect_business_agent_semantic_fingerprints(
    *,
    backend_root: Path | None = None,
    probe: FingerprintProbe | None = None,
) -> dict[str, object]:
    configured_root = backend_root or os.environ.get("BIZHUB_BACKEND_ROOT") or DEFAULT_BACKEND_ROOT
    root = Path(configured_root).expanduser() if configured_root else None
    service_root = root / "service-releases" if root else None
    current_commit_path = root / "current-commit" if root else None
    if root is None or (not service_root.exists() and not current_commit_path.exists()):
        return {
            "schema_version": "business_agent_semantic_gate.v1",
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "enforced": False,
            "reason": "non_live_service_release_tree",
            "runtime_fingerprint": runtime_fingerprint(),
            "roles": [],
        }
    if not service_root.is_dir():
        raise BusinessAgentSemanticFingerprintError(
            f"business_agent_semantic_service_release_root_missing:{service_root}"
        )
    current_commit = _read_text(current_commit_path)
    if not _is_full_commit(current_commit):
        raise BusinessAgentSemanticFingerprintError(
            f"business_agent_semantic_current_commit_invalid:{current_commit_path}"
        )
    fingerprint_probe = probe or _default_probe
    pin_root = service_root / FORMAL_RUNTIME_PIN_ROLE
    try:
        repo_path = (pin_root / "repo").resolve(strict=True)
        python_path = pin_root / "venv" / "bin" / "python"
        if not python_path.is_file():
            raise FileNotFoundError(python_path)
    except OSError as exc:
        raise BusinessAgentSemanticFingerprintError(
            f"business_agent_semantic_pin_missing:{FORMAL_RUNTIME_PIN_ROLE}:{type(exc).__name__}"
        ) from exc
    marker = repo_path / ".git-archive-full-commit"
    cohort_commit = _read_text(marker)
    if not _is_full_commit(cohort_commit):
        raise BusinessAgentSemanticFingerprintError(
            f"business_agent_semantic_release_marker_invalid:{FORMAL_RUNTIME_PIN_ROLE}:{marker}"
        )
    roles = [
        RuntimeRoleFingerprint(
            role=role,
            release_commit=cohort_commit,
            repo_path=str(repo_path),
            python_path=str(python_path),
            fingerprint=fingerprint_probe(role, repo_path, python_path),
        )
        for role in FORMAL_RUNTIME_ROLES
    ]
    return {
        "schema_version": "business_agent_semantic_gate.v1",
        "runtime_version": SEMANTIC_RUNTIME_VERSION,
        "enforced": True,
        "backend_release_commit": current_commit,
        "cohort_release_commit": cohort_commit,
        "runtime_fingerprint": runtime_fingerprint(),
        "roles": [item.to_payload() for item in roles],
    }


def assert_business_agent_semantic_fingerprints(
    *,
    role: str,
    backend_root: Path | None = None,
    probe: FingerprintProbe | None = None,
) -> dict[str, object]:
    normalized_role = str(role or "").strip().lower()
    if normalized_role not in {*FORMAL_RUNTIME_ROLES, "all"}:
        return {
            "schema_version": "business_agent_semantic_gate.v1",
            "runtime_version": SEMANTIC_RUNTIME_VERSION,
            "enforced": False,
            "reason": "non_business_agent_role",
            "runtime_fingerprint": runtime_fingerprint(),
            "roles": [],
        }
    report = inspect_business_agent_semantic_fingerprints(
        backend_root=backend_root,
        probe=probe,
    )
    if not report.get("enforced"):
        return report
    mismatches = [
        item
        for item in report.get("roles") or []
        if isinstance(item, dict)
        and item.get("fingerprint") != runtime_fingerprint()
    ]
    if mismatches:
        details = ",".join(
            f"{item.get('role')}:{item.get('fingerprint')}" for item in mismatches
        )
        raise BusinessAgentSemanticFingerprintError(
            "business_agent_semantic_fingerprint_mismatch:"
            f"expected={runtime_fingerprint()}:{details}"
        )
    return report


def log_business_agent_semantic_fingerprints(*, role: str, logger) -> dict[str, object]:
    report = assert_business_agent_semantic_fingerprints(role=role)
    logger.info("Business Agent semantic fingerprint gate %s", stable_json(report))
    return report
