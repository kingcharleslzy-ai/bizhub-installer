from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SKIP_PARTS = {
    ".git",
    ".runtime-venv",
    ".venv",
    "__pycache__",
    "dist",
    "node_modules",
    "out",
    "runtime-build",
    "runtime-dist",
    "static",
}


MARKERS = json.loads((ROOT / "desktop/test/support/private-markers.json").read_text())


def ascii_word(char: str) -> bool:
    return char.isascii() and char.isalnum()


def contains_private_marker(text: str, key: str, marker: dict | None = None) -> bool:
    """Substring match, except that a whole_word marker only counts when no ASCII letter or digit touches it."""
    marker = marker or MARKERS[key]
    text = text.casefold()
    end = marker["length"]
    offset = text.find(marker["prefix"])
    while offset >= 0:
        candidate = text[offset:offset + end]
        if hashlib.sha256(candidate.encode()).hexdigest() == marker["sha256"] and not (
                marker.get("whole_word") and (ascii_word(text[offset - 1:offset]) or ascii_word(text[offset + end:offset + end + 1]))):
            return True
        offset = text.find(marker["prefix"], offset + 1)
    return False


def test_whole_word_markers_ignore_ascii_words_that_merely_contain_them():
    word = {"prefix": "qz", "length": 3, "sha256": hashlib.sha256(b"qzx").hexdigest(), "whole_word": True}
    assert all(contains_private_marker(text, "", word) for text in ("QZX", "a qzx.", "qzx-1", "x_qzx", "qzx货"))
    assert not any(contains_private_marker(text, "", word) for text in ("mailqzxbox", "fullQzx", "qzx9", "1qzx"))
    assert contains_private_marker("mailqzxbox", "", {**word, "whole_word": False})
    assert {key for key, marker in MARKERS.items() if marker.get("whole_word")} == {"materialA", "materialB"}


def public_files():
    for path in ROOT.rglob("*"):
        if path.is_file() and path.name != "package-lock.json" and not any(part in SKIP_PARTS for part in path.parts):
            yield path


IMAGE_MANIFEST = ROOT / "install/manifest.json"
BUILD_WORKFLOW = ".github/workflows/erpnext-image.yml@refs/heads/main"


def scanned_text(path: Path, text: str) -> str:
    """The maintainer allows one exception: the reviewed image manifest's
    workflow_ref may name the private build repository, and nothing else."""
    if path != IMAGE_MANIFEST:
        return text
    data = json.loads(text)
    owner, name, workflow = data["workflow_ref"].split("/", 2)
    if (owner == "kingcharleslzy-ai" and workflow == BUILD_WORKFLOW
            and len(name) == MARKERS["repository"]["length"] and contains_private_marker(name, "repository")):
        data["workflow_ref"] = ""
    return json.dumps(data, ensure_ascii=False)


def test_private_company_terms_are_absent():
    forbidden = ["repository", "domain", "materialA", "materialB", "nameB", "provider"]
    findings = []
    for path in public_files():
        try:
            text = scanned_text(path, path.read_text(encoding="utf-8"))
        except UnicodeDecodeError:
            continue
        for value in forbidden:
            if contains_private_marker(text, value):
                findings.append(f"{path.relative_to(ROOT)}:{value}")
    assert findings == []


def test_no_likely_secret_material_is_committed():
    patterns = [
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
        re.compile(r"gh[pousr]_[A-Za-z0-9]{30,}"),
        re.compile(r"AKIA[0-9A-Z]{16}"),
    ]
    findings = []
    for path in public_files():
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if any(pattern.search(text) for pattern in patterns):
            findings.append(str(path.relative_to(ROOT)))
    assert findings == []


def test_public_core_does_not_import_from_private_paths():
    import_roots = [ROOT / "deploy", ROOT / "bizhubctl", ROOT / "plugins"]
    text = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for root in import_roots
        for path in ([root] if root.is_file() else root.rglob("*"))
        if path.is_file() and not any(part in SKIP_PARTS for part in path.parts)
    )
    assert "PYTHONPATH" not in text
    assert "master_data_service" not in text
    assert "schema_migrations" not in text
    assert not (ROOT / "erpnext_apps").exists()
