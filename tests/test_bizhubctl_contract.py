from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import subprocess
import sys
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
        "restore", "update", "rollback", "restart", "uninstall",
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
    monkeypatch.setattr(cli, "current_state", lambda: None)
    monkeypatch.setattr(cli, "read_env_file", lambda path: {})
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
        cloud_duty=None,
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
    assert plan["instance"]["cloud_duty"] == "off"
    args.cloud_duty = "acp_cli"
    enabled = cli.make_plan(args)
    assert enabled["instance"]["cloud_duty"] == "acp_cli"
    assert enabled["instance"]["cloud_duty_acp"]["command"] == "codex-acp"
    with pytest.raises(RuntimeError, match="arguments changed"):
        cli.check_duty_config(enabled["instance"], {"BIZHUB_CLOUD_DUTY_ACP_ARGS": "--new"})
    assert cli.plan_hash({**enabled, "instance": plan["instance"]}) != enabled["plan_hash"]
    monkeypatch.setattr(cli, "current_state", lambda: {**enabled, "status": "installed"})
    args.cloud_duty = None
    assert cli.make_plan(args)["instance"]["cloud_duty"] == "acp_cli"
    args.cloud_duty = "off"
    assert cli.make_plan(args)["instance"]["cloud_duty"] == "off"


@pytest.fixture
def duty_site(monkeypatch, tmp_path):
    cli = load_cli()
    monkeypatch.setattr(cli, "ETC", tmp_path)
    plan = {
        "instance": {
            "resource_limits": cli.resource_limits(1024, 512, 1000, 256),
            "erpnext_site": "example.bizhub.local", "bind_address": "127.0.0.1", "port": 8080,
        },
        "images": cli.PINNED_IMAGES,
        "company_profile": {"legal_name": "Example Company", "display_name": "Example"},
        "status": "installed", "plan_hash": "a" * 64,
    }
    values = cli.ensure_secrets_env()
    values.update({
        "ERPNEXT_READER_AGENT_API_TOKEN": "reader:synthetic",
        "ERPNEXT_READONLY_DB_URL": cli._build_readonly_db_url("example", "synthetic"),
        "DEEPSEEK_API_KEY": "synthetic",
        "SUPERVISOR_CLIPROXY_BASE_URL": "${SECRET_KEY}",
    })
    cli.write_secure(tmp_path / "secrets.env", cli.format_env_file(values))
    return cli, plan


def test_duty_render_and_health(duty_site, monkeypatch, tmp_path):
    cli, plan = duty_site
    monkeypatch.setenv("COMPOSE_PROFILES", "cloud-duty")
    monkeypatch.setenv("BIZHUB_CLOUD_DUTY_DESK_ENABLED", "1")
    monkeypatch.setenv("ERPNEXT_READONLY_DB_URL", "wrong")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "wrong")

    def render(*options):
        cli.write_compose_env(plan)
        return json.loads(cli.run(cli.compose_cmd(*options, "config", "--format", "json")).stdout)["services"]

    default = render()
    assert "cloud-duty" not in default and "ports" not in default["db"]
    assert default["bizhub-runtime"]["environment"]["BIZHUB_CLOUD_DUTY_DESK_ENABLED"] == "0"
    for track in ("acp_cli", "agno_api"):
        plan["instance"]["cloud_duty"] = track
        services = render("--profile", "cloud-duty")
        worker, runtime = services["cloud-duty"], services["bizhub-runtime"]
        assert worker["image"] == runtime["image"]
        assert worker["command"] == ["python", "-m", "backend.worker_main", "--role", "cloud_duty_desk"]
        assert "ports" not in worker and "ports" not in services["db"]
        assert worker["read_only"] and worker["cap_drop"] == ["ALL"] and worker["user"] == "10001:10001"
        assert set(worker["networks"]) == {"bizhub_net"}
        assert {v["source"] for v in worker["volumes"]} == {"cloud-duty-sandbox", "cloud-duty-state"}
        assert all(v["type"] == "volume" for v in worker["volumes"])
        assert any(v["source"] == "cloud-duty-state" and v["read_only"] for v in runtime["volumes"])
        env = worker["environment"]
        assert env["BIZHUB_CLOUD_DUTY_DESK_ENABLED"] == "1" and env["BIZHUB_DUTY_DESK_TRACK"] == track
        assert env["BIZHUB_CLOUD_DUTY_INTERVAL_SECONDS"] == "120"
        assert env["BIZHUB_CLOUD_DUTY_WORKSPACE_DIR"] == "/tmp/bizhub-cloud-duty-sandbox"
        assert env["BIZHUB_CLOUD_DUTY_ACP_COMMAND"] == "codex-acp"
        assert env["BIZHUB_CLOUD_DUTY_LEVEL2_AUTO_FIX_ENABLED"] == "0"
        assert env["DEEPSEEK_API_KEY"] == ("synthetic" if track == "agno_api" else "")
        assert env["ERPNEXT_API_TOKEN"] == "reader:synthetic"
        assert env["ERPNEXT_READONLY_DB_URL"] == cli._build_readonly_db_url("example", "synthetic")
        assert env["SECRET_KEY"] != runtime["environment"]["SECRET_KEY"]
        assert not any("ROOT_PASSWORD" in k for k in env)
        assert runtime["environment"]["SECRET_KEY"] not in json.dumps(worker)
        assert services["db"]["environment"]["MYSQL_ROOT_PASSWORD"] not in json.dumps(worker)

    path = tmp_path / "probe.json"
    env["BIZHUB_CLOUD_DUTY_STATUS_PATH"] = str(path)
    state = dict(enabled=True, track="agno_api", auth_expired=False, consecutive_failures=0,
                 status="idle", last_probe_at=cli.now(), last_error="private detail")
    for change in ({}, {"auth_expired": True}, {"consecutive_failures": 1}, {"last_probe_at": "2020-01-01T00:00:00Z"}):
        path.write_text(json.dumps({**state, **change}))
        proc = subprocess.run([sys.executable, "-c", worker["healthcheck"]["test"][-1]],
                              env=env, text=True, capture_output=True)
        assert proc.returncode == (1 if change else 0)
        assert "private detail" not in proc.stdout + proc.stderr
        docker_state = {"Running": True, "StartedAt": state["last_probe_at"], "Health": {
            "Status": "healthy", "Log": [{"Output": proc.stdout, "ExitCode": proc.returncode}],
        }}
        monkeypatch.setattr(cli, "run", lambda *a, **kw: SimpleNamespace(returncode=0, stdout=json.dumps(docker_state)))
        summary = cli.cloud_duty_status(plan["instance"])
        assert summary["status"] == ("unhealthy" if change else "healthy")
        assert summary["auth_expired"] == bool(change.get("auth_expired"))
        docker_state["Paused"] = True
        assert cli.cloud_duty_status(plan["instance"])["status"] == "paused"


def test_duty_lifecycle(duty_site, monkeypatch):
    cli, state = duty_site
    calls = []
    monkeypatch.setattr(cli, "run", lambda cmd, **kw: calls.append(cmd) or SimpleNamespace(returncode=0))
    monkeypatch.setattr(cli, "current_state", lambda: state)
    monkeypatch.setattr(cli, "_run_erpnext_bootstrap", lambda spec, **kw: calls.append([spec["action"]]) or {"status": "ok"})
    monkeypatch.setattr(cli, "core_running", lambda: True)
    monkeypatch.setattr(cli, "container_running", lambda name: True)
    monkeypatch.setattr(cli, "wait_healthy", lambda plan: calls.append(["verified"]))
    monkeypatch.setattr(cli, "cloud_duty_status", lambda instance: {"status": "healthy"})
    args = cli.parser().parse_args(["restart", "--approve", state["plan_hash"]])
    cli.restart_instance(args)
    assert all("cloud-duty" not in call for call in calls)
    calls.clear()
    state["instance"]["cloud_duty"] = "agno_api"
    cli.restart_instance(args)
    assert calls[0][:2] == ["docker", "run"]
    assert calls[1][-4:] == ["rm", "--stop", "--force", "cloud-duty"]
    assert [call[-1] for call in calls[2:]] == [
        "bizhub-runtime", "bizhub-runtime", "erp-frontend", "bizhub-edge", "verified", "verify_duty_access", "cloud-duty",
    ]
    assert "--profile" in calls[-1] and "--no-deps" in calls[-1]
    calls.clear()
    monkeypatch.setattr(cli, "backup_instance", lambda label: (_ for _ in ()).throw(RuntimeError("snapshot failed")))
    with pytest.raises(RuntimeError, match="snapshot failed"):
        cli.maintenance_backup(state["instance"], "before-restore")
    assert "rm" in calls[0] and "up" in calls[-1]
    calls.clear()
    monkeypatch.setattr(cli, "container_running", lambda name: False)
    with pytest.raises(RuntimeError, match="snapshot failed"):
        cli.maintenance_backup(state["instance"], "before-restore")
    assert len(calls) == 1 and "rm" in calls[0]
    monkeypatch.setattr(cli, "run", lambda cmd, **kw: SimpleNamespace(returncode=1))
    with pytest.raises(RuntimeError, match="pinned runtime"):
        cli.check_duty_support(state)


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
