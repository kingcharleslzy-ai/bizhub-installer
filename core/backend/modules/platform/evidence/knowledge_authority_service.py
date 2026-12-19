"""Canonical document surfaces for current truth, history, and navigation.

These surfaces are deliberately disjoint.  A current contract is not a
historical event, a brain map is not a business-rule authority, and an
archived execution plan is neither.
"""

from __future__ import annotations

from pathlib import Path


def canonical_contract_paths(repo_root: Path) -> list[Path]:
    candidates = [repo_root / "CURRENT_RULES.md"]
    candidates.extend(
        sorted((repo_root / "docs" / "current-contracts").glob("*.md"))
    )
    return [path for path in candidates if path.is_file()]


def historical_evidence_paths(repo_root: Path) -> list[Path]:
    candidates = [repo_root / "CHANGELOG.md"]
    candidates.extend(
        sorted((repo_root / "docs" / "history-snapshots").rglob("*.md"))
    )
    return [path for path in candidates if path.is_file()]


def historical_snapshot_paths(repo_root: Path) -> list[Path]:
    """Return history documents other than CHANGELOG's structured entries."""

    return [
        path
        for path in historical_evidence_paths(repo_root)
        if path.name != "CHANGELOG.md"
    ]


def navigation_paths(repo_root: Path) -> list[Path]:
    candidates = [repo_root / "README.md"]
    candidates.extend(
        sorted((repo_root / "公司数据库脑图" / "maps").glob("*.md"))
    )
    return [path for path in candidates if path.is_file()]
