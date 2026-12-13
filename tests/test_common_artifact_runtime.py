from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import re
from pathlib import Path


from test_public_boundary import contains_private_marker


ROOT = Path(__file__).resolve().parents[1]
GHCR_DIGEST_RE = re.compile(r"^ghcr\.io/kingcharleslzy-ai/bizhub-[a-z0-9-]+@sha256:[0-9a-f]{64}$")
IMAGE_ID_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def load_cli():
    loader = importlib.machinery.SourceFileLoader("bizhubctl_module", str(ROOT / "bizhubctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_pinned_public_images_match_bootstrap_yaml_and_use_immutable_identities() -> None:
    cli = load_cli()
    bootstrap = (ROOT / "install/bootstrap.yaml").read_text(encoding="utf-8")
    erp = cli.PINNED_IMAGES["erp"]
    assert GHCR_DIGEST_RE.fullmatch(erp), erp
    assert f"  erp: {erp}" in bootstrap
    for key in ("mariadb", "redis"):
        ref = cli.PINNED_IMAGES[key]
        assert "@sha256:" in ref and len(ref.split("@sha256:", 1)[1]) == 64, ref
        assert f"  {key}: {ref}" in bootstrap

    manifest_raw = (ROOT / "install/manifest.json").read_bytes()
    assert cli.file_digest(ROOT / "install/manifest.json") == cli.REVIEWED_MANIFEST_SHA256
    assert f"  manifest_sha256: {cli.REVIEWED_MANIFEST_SHA256}" in bootstrap
    assert f"  core_source_commit: {cli.CORE_SOURCE_COMMIT}" in bootstrap
    manifest = json.loads(manifest_raw)
    cli.validate_manifest(manifest)
    assert cli.IMAGE_BUNDLES == {}
    for image in manifest["images"]:
        key = image["name"]
        assert image["transport"] == "registry" and cli.PINNED_IMAGES[key] == image["registry_ref"]
        assert GHCR_DIGEST_RE.fullmatch(image["registry_ref"]), image
        assert f"  {key}: {image['registry_ref']}" in bootstrap
        assert IMAGE_ID_RE.fullmatch(image["config_id"]) and f"  {key}_config_id: {image['config_id']}" in bootstrap


def test_compose_generic_has_zero_private_app_mounts_and_zero_target_builds() -> None:
    compose = (ROOT / "deploy/compose.generic.yml").read_text(encoding="utf-8")
    assert "BIZHUB_ERP_IMAGE" in compose
    assert "BIZHUB_RUNTIME_IMAGE" in compose
    assert "BIZHUB_EDGE_IMAGE" in compose
    assert "build:" not in compose
    assert "private_app" not in compose
    assert not contains_private_marker(compose, "profile")
    assert "BIZHUB_RUNTIME_PROFILE_ID: generic" in compose
    assert 'BIZHUB_LEGACY_SQLITE_ENABLED: "0"' in compose
