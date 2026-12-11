from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_cli():
    loader = importlib.machinery.SourceFileLoader("bizhubctl_module", str(ROOT / "bizhubctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def test_cli_has_only_bounded_lifecycle_commands():
    cli = load_cli()
    choices = cli.parser()._subparsers._group_actions[0].choices
    assert set(choices) == {
        "preflight", "plan", "install", "verify", "status", "backup",
        "restore", "update", "rollback", "uninstall",
    }
    assert "purge" not in choices


def test_network_binding_rules_fail_closed():
    cli = load_cli()
    cli.validate_bind("loopback", "127.0.0.1", "")
    cli.validate_bind("private", "192.168.50.10", "")
    cli.validate_bind("domain", "127.0.0.1", "bizhub.example.com")
    for values in [
        ("loopback", "0.0.0.0", ""),
        ("loopback", "127.0.0.1", "bizhub.example.com"),
        ("private", "0.0.0.0", ""),
        ("private", "8.8.8.8", ""),
        ("domain", "192.168.1.5", "bizhub.example.com"),
        ("cloudflare", "127.0.0.1", ""),
    ]:
        with pytest.raises(ValueError):
            cli.validate_bind(*values)


def test_resource_limits_are_bounded_and_convert_to_docker_values():
    cli = load_cli()
    limits = cli.resource_limits(1024, 512, 1000, 256)
    assert limits == {"memory_mib": 1024, "swap_mib": 512, "cpu_millicores": 1000, "pids_limit": 256}
    assert cli.expected_docker_resources({"resource_limits": limits}) == {
        "memory_bytes": 1024 * 1024 * 1024,
        "memory_swap_total_bytes": 1536 * 1024 * 1024,
        "nano_cpus": 1_000_000_000,
        "pids_limit": 256,
    }
    assert cli.expected_cgroup_resources({"resource_limits": limits}) == {
        "memory_max_bytes": 1024 * 1024 * 1024,
        "memory_swap_max_bytes": 512 * 1024 * 1024,
        "cpu_millicores": 1000,
        "pids_max": 256,
    }
    for values in [(255, 512, 1000, 256), (1024, -1, 1000, 256), (1024, 512, 249, 256), (1024, 512, 1000, 63)]:
        with pytest.raises(ValueError):
            cli.resource_limits(*values)


def test_loopback_plan_binds_immutable_images_and_resource_limits(monkeypatch):
    cli = load_cli()
    monkeypatch.setattr(cli, "preflight_result", lambda: {"status": "passed"})
    monkeypatch.setattr(
        cli,
        "source_identity",
        lambda: {"repository": "canonical", "release_tag": f"v{cli.VERSION}", "commit": "a" * 40, "tree": "b" * 40},
    )
    monkeypatch.setattr(cli, "application_digest", lambda: "c" * 64)
    monkeypatch.setattr(cli, "target_fingerprint", lambda: "d" * 64)
    args = SimpleNamespace(
        access="loopback",
        bind_address="127.0.0.1",
        hostname="",
        allow_http_private=False,
        memory_mib=1024,
        swap_mib=512,
        cpu_millicores=1000,
        pids_limit=256,
        profile_id="example-company",
        legal_name="Example Company Ltd.",
        display_name="Example Company",
        brand_mark="EX",
        currency="CNY",
        admin_username="admin",
        timezone="Asia/Shanghai",
        port=18481,
    )
    plan = cli.make_plan(args)
    assert plan["contract"] == "bizhub.install-plan.v2"
    assert plan["instance"]["access"] == "loopback"
    assert plan["instance"]["target_host_frontend_build"] is False
    assert plan["instance"]["erpnext_site"] == "example-company.bizhub.local"
    assert plan["images"] == cli.PINNED_IMAGES
    assert plan["external_steps"] == []
    assert plan["company_profile"]["data_authority_mode"] == "cloud"
    assert plan["plan_hash"] == cli.plan_hash(plan)


def test_backup_archive_validation_detects_missing_or_tampered_manifest(monkeypatch, tmp_path):
    cli = load_cli()
    backups = tmp_path / "backups"
    backups.mkdir()
    archive = backups / "bizhub-20261211T000000Z-manual.tar.gz"
    archive.write_bytes(b"synthetic backup archive")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    manifest = Path(str(archive) + ".manifest.json")
    manifest.write_text(
        json.dumps({
            "schema_version": "bizhub.backup-manifest.v2",
            "archive_name": archive.name,
            "archive_sha256": digest,
            "site": "example.bizhub.local",
        }),
        encoding="utf-8",
    )
    monkeypatch.setattr(cli, "BACKUPS", backups)

    resolved, parsed = cli.validate_backup_archive(archive)
    assert resolved == archive.resolve()
    assert parsed["archive_sha256"] == digest

    archive.write_bytes(b"tampered backup archive")
    with pytest.raises(ValueError, match="checksum does not match"):
        cli.validate_backup_archive(archive)

    manifest.unlink()
    with pytest.raises(ValueError, match="manifest is missing"):
        cli.validate_backup_archive(archive)


def test_container_resource_readback_detects_drift(monkeypatch):
    cli = load_cli()
    instance = {"resource_limits": {"memory_mib": 1024, "swap_mib": 512, "cpu_millicores": 1000, "pids_limit": 256}}
    effective = {
        "cgroup_version": 2,
        "cgroup_path": "/system.slice/docker-test.scope",
        "memory_max_bytes": 1024 * 1024 * 1024,
        "memory_swap_max_bytes": 512 * 1024 * 1024,
        "cpu_quota": 100000,
        "cpu_period": 100000,
        "pids_max": 256,
        "raw": {
            "memory.max": str(1024 * 1024 * 1024),
            "memory.swap.max": str(512 * 1024 * 1024),
            "cpu.max": "100000 100000",
            "pids.max": "256",
        },
    }
    monkeypatch.setattr(cli, "effective_cgroup_resources", lambda _container: effective)
    monkeypatch.setattr(
        cli,
        "inspect_container",
        lambda _name=cli.RUNTIME_CONTAINER: {
            "State": {"Pid": 1234},
            "HostConfig": {
                "Memory": 1024 * 1024 * 1024,
                "MemorySwap": 1536 * 1024 * 1024,
                "NanoCpus": 1_000_000_000,
                "PidsLimit": 256,
            },
        },
    )
    assert cli.container_resource_status(instance)["status"] == "ok"

    monkeypatch.setattr(
        cli,
        "effective_cgroup_resources",
        lambda _container: (_ for _ in ()).throw(RuntimeError("effective cgroup value memory.swap.max is unlimited")),
    )
    result = cli.container_resource_status(instance)
    assert result["status"] == "drift"
    with pytest.raises(RuntimeError, match="differ from the approved plan"):
        cli.require_container_resources(instance)


def test_effective_cgroup_v2_values_are_read_from_the_kernel(monkeypatch, tmp_path):
    cli = load_cli()
    group = tmp_path / "system.slice" / "docker-test.scope"
    group.mkdir(parents=True)
    (group / "memory.max").write_text(str(1024 * 1024 * 1024), encoding="utf-8")
    (group / "memory.swap.max").write_text(str(512 * 1024 * 1024), encoding="utf-8")
    (group / "cpu.max").write_text("100000 100000", encoding="utf-8")
    (group / "pids.max").write_text("256", encoding="utf-8")
    monkeypatch.setattr(cli, "CGROUP_ROOT", tmp_path)
    monkeypatch.setattr(cli, "_bounded_cgroup_path", lambda _container: group)
    observed = cli.effective_cgroup_resources({"State": {"Pid": 42}})
    assert observed["memory_max_bytes"] == 1024 * 1024 * 1024
    assert observed["memory_swap_max_bytes"] == 512 * 1024 * 1024
    assert observed["cpu_quota"] == observed["cpu_period"] == 100000
    assert observed["pids_max"] == 256


def test_plan_hash_detects_any_change():
    cli = load_cli()
    plan = {"contract": cli.PLAN_CONTRACT, "source": {"commit": "a" * 40}, "plan_hash": "ignored"}
    first = cli.plan_hash(plan)
    plan["source"]["commit"] = "b" * 40
    assert cli.plan_hash(plan) != first


@pytest.mark.parametrize("remote", [
    "https://github.com/kingcharleslzy-ai/bizhub-installer",
    "https://github.com/kingcharleslzy-ai/bizhub-installer.git",
    "git@github.com:kingcharleslzy-ai/bizhub-installer",
    "git@github.com:kingcharleslzy-ai/bizhub-installer.git",
])
def test_source_identity_accepts_only_canonical_equivalent_remotes(monkeypatch, remote):
    cli = load_cli()

    def value(*args):
        if args == ("rev-parse", "HEAD"):
            return "a" * 40
        if args == ("status", "--porcelain"):
            return ""
        if args == ("tag", "--points-at", "HEAD"):
            return f"v{cli.VERSION}"
        if args == ("remote", "get-url", "origin"):
            return remote
        if args == ("rev-parse", "HEAD^{tree}"):
            return "b" * 40
        raise AssertionError(args)

    monkeypatch.setattr(cli, "git_value", value)
    assert cli.source_identity()["repository"] == remote


def test_source_identity_rejects_lookalike_repository(monkeypatch):
    cli = load_cli()
    monkeypatch.setattr(cli, "git_value", lambda *args: {
        ("rev-parse", "HEAD"): "a" * 40,
        ("status", "--porcelain"): "",
        ("tag", "--points-at", "HEAD"): f"v{cli.VERSION}",
        ("remote", "get-url", "origin"): "https://github.com/attacker/bizhub-installer.git",
    }[args])
    with pytest.raises(RuntimeError):
        cli.source_identity()


def test_fixed_paths_match_contract():
    cli = load_cli()
    assert str(cli.ETC).endswith("/etc/bizhub")
    assert str(cli.DATA).endswith("/var/lib/bizhub")
    assert str(cli.APP_DATA).endswith("/var/lib/bizhub/data")
    assert str(cli.BACKUPS).endswith("/var/backups/bizhub")
    assert str(cli.STATE).endswith("/var/lib/bizhub/install-state.json")
