from __future__ import annotations

import importlib.machinery
import importlib.util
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

    for key in ("runtime", "edge"):
        bundle = cli.IMAGE_BUNDLES[key]
        assert cli.PINNED_IMAGES[key] == bundle["tag"]
        assert IMAGE_ID_RE.fullmatch(bundle["image_id"]), bundle
        assert IMAGE_ID_RE.fullmatch(bundle["config_id"]) and "  " + key + "_config_id: " + bundle["config_id"] in bootstrap
        assert SHA256_RE.fullmatch(bundle["archive_sha256"]), bundle
        assert bundle["url"].startswith("https://github.com/kingcharleslzy-ai/bizhub-installer/releases/download/")
        assert f"  {key}_tag: {bundle['tag']}" in bootstrap
        assert f"  {key}_image_id: {bundle['image_id']}" in bootstrap
        assert f"  {key}_bundle_sha256: {bundle['archive_sha256']}" in bootstrap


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
