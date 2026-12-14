from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load_cli():
    loader = importlib.machinery.SourceFileLoader("bizhubctl_module", str(ROOT / "bizhubctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


def four_sources_map():
    return {
        "contract": "rule_map.four_sources.v1",
        "sources": [
            {"key": "official", "name_zh": "账本自带设置", "count": 0, "unreadable": True},
            {"key": "guard", "name_zh": "账本事务防线", "count": 1, "unreadable": False},
            {"key": "skill", "name_zh": "AI 技能与阈值", "count": 1, "unreadable": False},
            {"key": "enterprise", "name_zh": "企业厂规与词典", "count": 0, "unreadable": True},
        ],
        "rules": [
            {"source": "guard", "id": "guard:Payment Entry:validate:bizhub_erp.money_common.check_duplicate_payment",
             "title": "检查重复付款", "tag": "通用扩展包", "value": "", "say": "", "doctype": "", "name": ""},
            {"source": "skill", "id": "skill:supervisor", "title": "总管", "tag": "岗位手册",
             "value": "", "say": "核对账本", "doctype": "", "name": ""},
        ],
    }


def test_generic_rule_map_checks_both_legacy_counts_and_rejects_unknown_shapes():
    verify = load_cli().verify_generic_rule_map
    cell = {"scope": "private_code", "count": 0}
    legacy = {"health_summary": {"private": 0}, "matrix": [cell]}
    assert verify(legacy) == 0
    for body in (None, [], {}, {"health_summary": {"private": 0}}, {"matrix": [cell]},
                 dict(legacy, contract="unknown"), dict(legacy, contract=None), dict(legacy, rules=[]),
                 dict(legacy, health_summary={"private": 1}), dict(legacy, health_summary={"private": False})):
        with pytest.raises(RuntimeError):
            verify(body)
    for matrix in ([], [{}], [dict(cell, scope="generic_base")], [dict(cell, count=1)],
                   [dict(cell, count=1), dict(cell, count=-1)], [dict(cell, count="0")], [cell, None]):
        with pytest.raises(RuntimeError):
            verify(dict(legacy, matrix=matrix))


def test_generic_rule_map_four_sources_requires_complete_public_rules():
    verify = load_cli().verify_generic_rule_map
    body = four_sources_map()
    assert verify(body) == 0
    restricted = four_sources_map()
    restricted["sources"][1]["count"] = 0
    restricted["rules"].pop(0)
    assert verify(restricted) == 0
    restricted["sources"][0].update(count=1, unreadable=False)
    restricted["rules"].append({"source": "official", "id": "official:Stock Settings:allow_negative_stock",
                                "title": "允许负库存", "tag": "库存设置", "value": "关", "say": "",
                                "doctype": "Stock Settings", "name": ""})
    assert verify(restricted) == 0
    sources, rules = body["sources"], body["rules"]
    for invalid in (dict(body, rules=[]), dict(body, sources={}), dict(body, sources=sources[:-1]),
                    dict(body, sources=sources + sources[:1]), dict(body, rules=[None]),
                    dict(body, contract="rule_map.four_sources.v2"), dict(body, private=1),
                    dict(body, health_summary={"private": 1})):
        with pytest.raises(RuntimeError):
            verify(invalid)
    for section, index, changes in [
        ("sources", 0, {"key": "private_code"}), ("sources", 3, {"count": 1, "unreadable": False}),
        ("sources", 1, {"unreadable": True}), ("sources", 2, {"count": True}),
        ("sources", 1, {"count": 2}), ("sources", 2, {"private_count": 1}),
        ("rules", 0, {"tag": "企业扩展包"}), ("rules", 0, {"source": "enterprise"}),
        ("rules", 0, {"id": "guard:Payment Entry:validate:other.module.check"}),
        ("rules", 1, {"source": "private_code"}), ("rules", 1, {"scope": "private_code"}),
        ("rules", 1, {"id": "threshold:custom_extensions:amount", "tag": "阈值"}),
        ("rules", 1, {"title": " "}), ("rules", 1, {"value": []}),
    ]:
        invalid = four_sources_map()
        invalid[section][index].update(changes)
        with pytest.raises(RuntimeError):
            verify(invalid)
    for section in ("sources", "rules"):
        for key in body[section][0]:
            invalid = four_sources_map()
            del invalid[section][0][key]
            with pytest.raises(RuntimeError):
                verify(invalid)


def test_generic_rule_map_rejects_private_terms_and_missing_markers(monkeypatch):
    cli = load_cli()
    body = four_sources_map()
    marker = "synthetic-only"
    monkeypatch.setattr(cli, "private_markers", lambda: {
        "test": {"prefix": marker[:2], "length": len(marker), "sha256": hashlib.sha256(marker.encode()).hexdigest()}
    })
    assert cli.verify_generic_rule_map(body) == 0
    body["rules"][1]["say"] = "业务说明 " + marker.upper()
    with pytest.raises(RuntimeError, match="private term"):
        cli.verify_generic_rule_map(body)
    monkeypatch.setattr(cli, "private_markers", lambda: {})
    with pytest.raises(RuntimeError, match="private term"):
        cli.verify_generic_rule_map(four_sources_map())


def test_cli_has_only_bounded_lifecycle_commands():
    cli = load_cli()
    choices = cli.parser()._subparsers._group_actions[0].choices
    assert set(choices) == {
        "preflight", "plan", "install", "verify", "status", "backup",
        "restore", "update", "rollback", "restart", "uninstall", "sample",
        "ai-access", "set-profile", "report-bug", "verify-offsite-drill", "custom",
    }
    assert "purge" not in choices
    custom_choices = choices["custom"]._subparsers._group_actions[0].choices
    assert set(custom_choices) == {"init", "test", "apply", "rollback"}
    assert "export-fixtures" not in custom_choices
    assert "build" not in custom_choices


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
    # Signature and manifest checks are covered by the signed-group tests.
    monkeypatch.setattr(cli, "release_manifest", lambda source: {"images": []})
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
    assert plan["source"]["manifest_sha256"] == cli.REVIEWED_MANIFEST_SHA256
    assert plan["external_steps"] == []
    assert plan["company_profile"]["data_authority_mode"] == "cloud"
    assert plan["plan_hash"] == cli.plan_hash(plan)
    assert plan["instance"]["cloud_duty"] == "off"
    args.cloud_duty = "acp_cli"
    with pytest.raises(ValueError, match="unsupported"):
        cli.make_plan(args)
    monkeypatch.setattr(cli, "current_state", lambda: {"instance": {"cloud_duty": "acp_cli"}})
    args.cloud_duty = "agno_api"
    with pytest.raises(ValueError, match="unchanged"):
        cli.make_plan(args)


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
        "ERPNEXT_TASK_API_TOKEN": "task:synthetic",
        "ERPNEXT_INGRESS_API_TOKEN": "ingress:synthetic",
        "WECHAT_GROUPS": "Example A,Example B",
        "ERPNEXT_READONLY_DB_URL": cli._build_readonly_db_url("example", "synthetic"),
        "DEEPSEEK_API_KEY": "synthetic",
        "SUPERVISOR_CLIPROXY_BASE_URL": "${SECRET_KEY}",
    })
    cli.write_secure(tmp_path / "secrets.env", cli.format_env_file(values))
    return cli, plan


def test_duty_render_and_health(duty_site, monkeypatch, tmp_path):
    cli, plan = duty_site
    plan["source"] = {"core_source_commit": cli.PREVIEW3_SOURCE}  # the preview.3 duty adapter
    monkeypatch.setenv("COMPOSE_PROFILES", "cloud-duty")
    monkeypatch.setenv("BIZHUB_CLOUD_DUTY_DESK_ENABLED", "1")
    monkeypatch.setenv("ERPNEXT_READONLY_DB_URL", "wrong")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "wrong")

    def render(*options):
        cli.write_compose_env(plan)
        return json.loads(cli.run(cli.compose_cmd(*options, "config", "--format", "json")).stdout)["services"]

    default = render()
    assert "generic-worker" not in default
    assert "cloud-duty" not in default and "ports" not in default["db"]
    assert default["redis-cache"]["command"] == ["redis-server", "--save", "", "--appendonly", "no"]
    assert default["bizhub-runtime"]["environment"]["BIZHUB_CLOUD_DUTY_DESK_ENABLED"] == "0"
    for track in ("agno_api",):
        plan["instance"]["cloud_duty"] = track
        services = render("--profile", "cloud-duty")
        worker, runtime = services["cloud-duty"], services["bizhub-runtime"]
        assert worker["image"] == runtime["image"]
        assert worker["command"] == ["python", "-m", "service_access", "--role", "cloud_duty_desk"]
        assert not worker.get("entrypoint")
        assert "ports" not in worker and "ports" not in services["db"]
        assert worker["read_only"] and worker["cap_drop"] == ["ALL"] and worker["user"] == "10001:10001"
        assert set(worker["networks"]) == {"bizhub_net", "duty_egress"}
        assert {v["source"] for v in worker["volumes"] if v["type"] == "volume"} == {"cloud-duty-sandbox", "cloud-duty-state", "runtime-data"}
        assert any(v["target"] == "/var/lib/bizhub-runtime/data/agent-team" and
                   v["volume"]["subpath"] == "data/agent-team" for v in worker["volumes"])
        assert {v["target"] for v in worker["volumes"] if v["type"] == "bind" and v["read_only"]} == {
            "/opt/bizhub/service_access.py", "/run/bizhub"}
        assert any(v["source"] == "cloud-duty-state" and v["read_only"] for v in runtime["volumes"])
        env = worker["environment"]
        assert env["BIZHUB_CLOUD_DUTY_DESK_ENABLED"] == "1" and env["BIZHUB_DUTY_DESK_TRACK"] == track
        assert env["BIZHUB_CLOUD_DUTY_INTERVAL_SECONDS"] == "120"
        assert env["BIZHUB_CLOUD_DUTY_WORKSPACE_DIR"] == "/tmp/bizhub-cloud-duty-sandbox"
        assert not any("ACP" in k for k in env)
        assert env["BIZHUB_CLOUD_DUTY_LEVEL2_AUTO_FIX_ENABLED"] == "0"
        assert env["DEEPSEEK_API_KEY"] == ("synthetic" if track == "agno_api" else "")
        assert "ERPNEXT_API_TOKEN" not in env and "ERPNEXT_INGRESS_API_TOKEN" not in env
        assert env["ERPNEXT_DUTY_TASK_USER"] == "bizhub-task@example.bizhub.local"
        assert env["ERPNEXT_DUTY_TASK_API_TOKEN"] == "task:synthetic"
        assert json.loads(env["BIZHUB_GENERIC_LIMITS"]) == cli.generic_limits("cloud_duty_desk")
        assert not any("DB_URL" in k or "AGENT_API_TOKEN" in k for k in env)
        assert env["SECRET_KEY"] != runtime["environment"]["SECRET_KEY"]
        assert not any("ROOT_PASSWORD" in k for k in env)
        assert runtime["environment"]["SECRET_KEY"] not in json.dumps(worker)
        assert "ROOT_PASSWORD" not in json.dumps(services)
        assert "server_script_enabled 1" not in json.dumps(services)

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
    monkeypatch.setattr(cli, "duty_paused", lambda: False)
    cli.start_worker(state["instance"])
    assert not calls
    state["instance"].update(cloud_duty="agno_api", worker="cloud_duty_desk")
    cli.write_compose_env(state)
    cli.start_worker(state["instance"])
    assert calls[0] == ["verify_worker_access"]
    assert "--profile" in calls[-1] and "--no-deps" in calls[-1]
    monkeypatch.setattr(cli, "run", lambda cmd, **kw: SimpleNamespace(returncode=1))
    state["source"] = {"core_source_commit": cli.PREVIEW3_SOURCE}
    with pytest.raises(RuntimeError, match="pinned runtime"):
        cli.check_worker_support(state)


def test_backup_archive_validation_detects_missing_or_tampered_manifest(tmp_path):
    cli = load_cli()
    state = {"instance": {"erpnext_site": "x"}, "company_profile": {"legal_name": "Sample", "profile_id": "x"},
             "images": cli.PINNED_IMAGES, "source": {"core_source_commit": cli.CORE_SOURCE_COMMIT}}
    erp = tmp_path / "erp"
    erp.mkdir()
    for filename in ("database-enc.sql.gz", "private-files-enc.tar", "files-enc.tar", "site_config_backup-enc.json"):
        (erp / ("a-" + filename)).write_text(json.dumps({"encryption_key": "test", "backup_encryption_key": "test"}))
    meta = {"schema": 3, "files": cli.fingerprints(tmp_path), "ledger": {"site": "x"},
            "company": state["company_profile"], "images": state["images"], "source": state["source"],
            "volumes": dict.fromkeys(cli.RUNTIME_VOLUMES, {})}
    (tmp_path / "manifest.json").write_bytes(cli.canonical(meta))
    assert cli.verify_set(tmp_path, state) == meta
    (erp / "a-files-enc.tar").unlink()
    with pytest.raises(RuntimeError, match="integrity"):
        cli.verify_set(tmp_path, state)
    with pytest.raises(RuntimeError, match="one matching"):
        cli.parts(erp)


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
    "https://github.com/kingcharleslzy-ai/bizhub-bos",
    "https://github.com/kingcharleslzy-ai/bizhub-bos.git",
    "git@github.com:kingcharleslzy-ai/bizhub-bos",
    "git@github.com:kingcharleslzy-ai/bizhub-bos.git",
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
        ("remote", "get-url", "origin"): "https://github.com/attacker/bizhub-bos.git",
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
    assert str(cli.UPDATE_SNAPSHOTS).endswith("/var/lib/bizhub/update-snapshots")
    assert str(cli.UPDATE_FENCE).endswith("/var/lib/bizhub/update-fence.json")


def test_single_worker_profile_credentials_limits_and_legacy_refusal(duty_site, monkeypatch):
    cli, plan = duty_site
    config = cli.read_env_file(cli.ETC / "secrets.env")
    monkeypatch.setenv("WECHAT_GROUPS", "unapproved")
    for role in ("all", "health,collector", "duty_board_service"):
        with pytest.raises(ValueError):
            cli.worker_role({"worker": role})
    for role in ("collector", "generic_reader", "health", "cloud_duty_desk"):
        plan["instance"].update(worker=role, groups_sha256=cli.group_digest(role, config),
                                cloud_duty="agno_api" if role == "cloud_duty_desk" else "off")
        service = cli.worker_service(plan["instance"])
        plan["source"] = {"core_source_commit": "a" * 40}
        cli.write_compose_env(plan)
        services = json.loads(cli.run(cli.compose_cmd("--profile", service, "config", "--format", "json")).stdout)["services"]
        assert ("generic-worker" in services) != ("cloud-duty" in services)
        assert services[service]["command"] == ["python", "-m", "backend.worker_main", "--role", role]
        env = services[service]["environment"]
        assert env["BIZHUB_RUNTIME_PROFILE_ID"] == "generic" and env["BIZHUB_RUN_BACKGROUND_LOOPS"] == "0"
        limits = json.loads(env["BIZHUB_GENERIC_LIMITS"])
        assert limits["sources"] == (["wechat"] if role in cli.INGRESS_ROLES else ["duty"] if role == "cloud_duty_desk" else [])
        assert type(limits["request_tokens"]) is int and limits["request_tokens"] > 0
        for scope in ("source", "sender", "company", "account"):
            assert set(limits[scope]) == {"items", "bytes", "requests", "parallel", "tokens"}
            assert all(type(v) is int and v > 0 for v in limits[scope].values())
        if role in cli.INGRESS_ROLES:
            assert env["ERPNEXT_INGRESS_USER"] == "bizhub-ingress@example.bizhub.local"
            assert env["ERPNEXT_INGRESS_API_TOKEN"] == "ingress:synthetic"
            assert env["WECHAT_GROUPS"] == config["WECHAT_GROUPS"]
            assert not env.get("ERPNEXT_API_TOKEN") and "task:synthetic" not in json.dumps(env)
            assert bool(env.get("ERPNEXT_READER_AGENT_API_TOKEN")) == (role == "generic_reader")
        if role != "cloud_duty_desk":
            plan["source"] = {"core_source_commit": cli.PREVIEW3_SOURCE}
            with pytest.raises(RuntimeError, match="pinned runtime|reader model gateway"):
                cli.check_worker_support(plan)


def test_signed_group_binds_source_version_and_all_three_images(monkeypatch, tmp_path):
    cli = load_cli()
    digest = "sha256:" + "b" * 64
    images = [dict(name=n, archive=n + ".tar", archive_sha256="c" * 64, config_id=digest, oci_digest=digest)
              for n in ("erp", "runtime", "edge")]
    data = dict(source_sha="a" * 40, platform="linux/amd64", profile_id="generic",
                github_run_id=10, github_run_attempt=2, installer_min="v0.8.0-preview.3",
                workflow_ref="example/core/.github/workflows/erpnext-image.yml@refs/heads/main",
                registry_digest=digest, workers=list(cli.WORKERS), reader_roles=["generic-reader"], images=images,
                base_digests={k: "base@" + digest for k in ("EDGE_IMAGE", "ERP_BASE", "NODE_IMAGE", "PYTHON_IMAGE")},
                app_versions=dict(frappe="16", erpnext="16", bizhub_erp="1", hrms="16"),
                lock_digests={k: digest for k in ("generic.lock.json", "package-lock.json", "requirements-tencent-live.lock")})
    source = {"commit": "d" * 40, "release_tag": "v" + cli.VERSION}
    monkeypatch.setattr(cli, "repository_root", lambda: tmp_path)
    monkeypatch.setattr(cli, "REVIEWED_MANIFEST_SHA256", None)
    monkeypatch.setattr(cli, "CORE_SOURCE_COMMIT", data["source_sha"])
    with pytest.raises(RuntimeError, match="reviewed"):
        cli.release_manifest(source)
    monkeypatch.setattr(cli, "IMAGE_BUNDLES", {i["name"]: dict(i, image_id=digest, tag=cli.PINNED_IMAGES[i["name"]])
                                              for i in images})
    for change in (dict(source_sha="b" * 40), dict(github_run_attempt=0), dict(workflow_ref="unverified"),
                   dict(installer_min="v0.8.1-preview.1"), dict(workers=["health"]), dict(images=images[1:]),
                   dict(images=[dict(images[0], config_id="sha256:" + "a" * 64), *images[1:]])):
        with pytest.raises(ValueError):
            cli.validate_manifest({**data, **change})
    path = tmp_path / "install/manifest.json"
    path.parent.mkdir()
    path.write_bytes(cli.canonical(data))
    monkeypatch.setattr(cli, "REVIEWED_MANIFEST_SHA256", cli.file_digest(path))
    calls = []
    monkeypatch.setattr(cli, "run", lambda args: calls.append(args))
    assert cli.release_manifest(source) == data
    assert [Path(call[3]).name for call in calls[:2]] == ["CHECKSUMS.sha256", "manifest.json"]
    for cmd in calls[:2]:
        assert cmd[:3] == ["gh", "attestation", "verify"]
        assert cli.PUBLIC_REPOSITORY + "/.github/workflows/release-e2e.yml" in cmd
        assert "refs/tags/" + source["release_tag"] in cmd and source["commit"] in cmd
    path.write_bytes(cli.canonical(dict(data, github_run_id=11)))
    with pytest.raises(RuntimeError, match="reviewed build"):
        cli.release_manifest(source)


def registry_group(cli, monkeypatch, tmp_path):
    source_sha = "a" * 40
    images = [dict(name=n, transport="registry", oci_digest="sha256:" + c * 64, config_id="sha256:" + d * 64,
                   registry_ref=cli.REGISTRY_REPOSITORIES[n] + "@sha256:" + c * 64)
              for n, c, d in (("erp", "1", "4"), ("runtime", "2", "5"), ("edge", "3", "6"))]
    data = dict(source_sha=source_sha, platform="linux/amd64", profile_id="generic",
                github_run_id=10, github_run_attempt=2, installer_min="v0.8.0-preview.3",
                workflow_ref="example/core/.github/workflows/erpnext-image.yml@refs/heads/main",
                registry_digest="sha256:" + "b" * 64, workers=list(cli.WORKERS), reader_roles=["generic-reader"],
                images=images,
                base_digests={k: "base@sha256:" + "b" * 64 for k in ("EDGE_IMAGE", "ERP_BASE", "NODE_IMAGE", "PYTHON_IMAGE")},
                app_versions=dict(frappe="16", erpnext="16", bizhub_erp="1", hrms="16"),
                lock_digests={k: "sha256:" + "b" * 64 for k in ("generic.lock.json", "package-lock.json", "requirements-tencent-live.lock")})
    monkeypatch.setattr(cli, "CORE_SOURCE_COMMIT", source_sha)
    monkeypatch.setattr(cli, "IMAGE_BUNDLES", {})
    monkeypatch.setattr(cli, "PINNED_IMAGES", {**cli.PINNED_IMAGES, **{i["name"]: i["registry_ref"] for i in images}})
    monkeypatch.setattr(cli, "repository_root", lambda: tmp_path)
    path = tmp_path / "install/manifest.json"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(cli.canonical(data))
    monkeypatch.setattr(cli, "REVIEWED_MANIFEST_SHA256", cli.file_digest(path))
    (tmp_path / "install/SHA256SUMS").write_text(f"{cli.REVIEWED_MANIFEST_SHA256}  manifest.json\n")
    return data


def fake_registry_docker(cli, monkeypatch, data, inspected=None):
    calls = []
    by_ref = {i["registry_ref"]: i for i in data["images"]}

    def run(args, check=True):
        calls.append(args)
        if args[:3] == ["docker", "image", "inspect"]:
            image = by_ref[args[3]]
            labels = {} if image["name"] == "erp" else {
                "org.opencontainers.image.revision": data["source_sha"], "com.bizhub.layer": "generic-" + image["name"]}
            info = dict(Id=image["config_id"], RepoDigests=[image["registry_ref"]], Os="linux",
                        Architecture="amd64", Config={"Labels": labels})
            if inspected:
                info = inspected(image["name"], info)
            return SimpleNamespace(stdout=json.dumps([info]), returncode=0)
        if args[:2] == ["docker", "run"]:
            out = [data["lock_digests"]["generic.lock.json"], data["registry_digest"], data["workers"], data["reader_roles"]]
            return SimpleNamespace(stdout=json.dumps(out), returncode=0)
        return SimpleNamespace(stdout="", returncode=0)

    monkeypatch.setattr(cli, "run", run)
    return calls


def test_registry_group_pulls_fixed_digests_and_binds_every_identity(monkeypatch, tmp_path):
    cli = load_cli()
    data = registry_group(cli, monkeypatch, tmp_path)
    cli.validate_manifest(data)
    calls = fake_registry_docker(cli, monkeypatch, data)
    cli.load_manifest_images(data)
    refs = [i["registry_ref"] for i in data["images"]]
    assert [c[2] for c in calls if c[:2] == ["docker", "pull"]] == refs
    assert not any(c[0] == "curl" or c[:2] == ["docker", "load"] for c in calls)
    probe, = [c for c in calls if c[:2] == ["docker", "run"]]
    assert data["images"][1]["registry_ref"] in probe and "--pull" in probe
    # containerd image store reports the pulled manifest digest as Id.
    fake_registry_docker(cli, monkeypatch, data, lambda name, info: dict(info, Id=info["RepoDigests"][0].split("@")[1]))
    cli.load_manifest_images(data)
    # The plan path pulls each registry image once and records its local identity.
    monkeypatch.setattr(cli, "release_manifest", lambda source: data)
    fake_registry_docker(cli, monkeypatch, data)
    fake, pulls = cli.run, []

    def run(args, check=True):
        if args[:2] == ["docker", "pull"]:
            pulls.append(args[2])
        if args[:3] == ["docker", "image", "inspect"] and args[3] not in refs:
            digest = args[3].split("@")[1]
            return SimpleNamespace(stdout=json.dumps([dict(Id=digest, RepoDigests=[args[3]])]), returncode=0)
        return fake(args, check)

    monkeypatch.setattr(cli, "run", run)
    plan = {"images": dict(cli.PINNED_IMAGES), "image_bundles": {},
            "source": {"manifest_sha256": cli.REVIEWED_MANIFEST_SHA256}}
    ids = cli.prepare_images(plan)
    assert sorted(pulls) == sorted(refs + [cli.PINNED_IMAGES["mariadb"], cli.PINNED_IMAGES["redis"]])
    assert {k: ids[k] for k in ("erp", "runtime", "edge")} == {i["name"]: i["config_id"] for i in data["images"]}


def test_registry_group_rejects_unpinned_or_mismatched_images(monkeypatch, tmp_path):
    cli = load_cli()
    data = registry_group(cli, monkeypatch, tmp_path)
    erp = data["images"][0]
    other = "sha256:" + "9" * 64
    for item in (dict(erp, registry_ref="ghcr.io/someone-else/bizhub-erp@" + erp["oci_digest"]),
                 dict(erp, registry_ref=cli.REGISTRY_REPOSITORIES["runtime"] + "@" + erp["oci_digest"]),
                 dict(erp, registry_ref=cli.REGISTRY_REPOSITORIES["erp"] + ":latest"),
                 dict(erp, registry_ref=cli.REGISTRY_REPOSITORIES["erp"] + "@" + other),
                 dict(erp, oci_digest="sha256:" + "A" * 64), dict(erp, config_id="latest"),
                 dict(erp, extra="field"), {k: v for k, v in erp.items() if k != "config_id"},
                 dict(erp, transport=None, archive="erp.tar", archive_sha256="c" * 64)):
        with pytest.raises(ValueError):
            cli.validate_manifest(dict(data, images=[item, *data["images"][1:]]))
    monkeypatch.setattr(cli, "PINNED_IMAGES", dict(cli.PINNED_IMAGES, erp="ghcr.io/kingcharleslzy-ai/bizhub-erp@" + other))
    with pytest.raises(ValueError, match="erp"):
        cli.validate_manifest(data)
    data = registry_group(cli, monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "IMAGE_BUNDLES", {"runtime": {"tag": "t"}})
    with pytest.raises(ValueError, match="mixed"):
        cli.validate_manifest(data)
    monkeypatch.setattr(cli, "IMAGE_BUNDLES", {})
    cli.validate_manifest(data)
    for change in (lambda n, i: dict(i, Id=other), lambda n, i: dict(i, RepoDigests=[]),
                   lambda n, i: dict(i, RepoDigests=[i["RepoDigests"][0].replace("kingcharleslzy-ai", "mirror")]),
                   lambda n, i: dict(i, Architecture="arm64"), lambda n, i: dict(i, Os="windows")):
        fake_registry_docker(cli, monkeypatch, data, lambda n, i, change=change: change(n, i) if n == "erp" else i)
        with pytest.raises(RuntimeError, match="erp"):
            cli.load_manifest_images(data)
    for name, labels in (("runtime", {"org.opencontainers.image.revision": "b" * 40, "com.bizhub.layer": "generic-runtime"}),
                         ("edge", {"org.opencontainers.image.revision": data["source_sha"], "com.bizhub.layer": "generic-runtime"}),
                         ("edge", {"org.opencontainers.image.revision": data["source_sha"]})):
        fake_registry_docker(cli, monkeypatch, data,
                             lambda n, i, name=name, labels=labels: dict(i, Config={"Labels": labels}) if n == name else i)
        with pytest.raises(RuntimeError, match=name):
            cli.load_manifest_images(data)
    sums = tmp_path / "install/SHA256SUMS"
    line = f"{cli.REVIEWED_MANIFEST_SHA256}  manifest.json\n"
    for text in (line + "c" * 64 + "  erp.tar\n", "c" * 64 + "  manifest.json\n", line.replace("  ", " "),
                 line.replace("\n", "\r\n"), ""):
        sums.write_text(text, newline="")
        calls = fake_registry_docker(cli, monkeypatch, data)
        with pytest.raises(ValueError, match="SHA256SUMS"):
            cli.load_manifest_images(data)
        assert not calls


def test_upgrade_preserves_pause_and_never_overwrites_a_shared_ledger(duty_site, tmp_path, monkeypatch):
    cli, plan = duty_site
    monkeypatch.setattr(cli, "volume", lambda name: tmp_path / name)
    for name in cli.RUNTIME_VOLUMES:
        (tmp_path / name / "data/agent-team").mkdir(parents=True)
    old = tmp_path / "cloud-duty-sandbox/data/agent-team/model-usage.json"
    shared = tmp_path / "runtime-data/data/agent-team/model-usage.json"
    old.write_bytes(b'{"days":{"day":{"count":8}}}')
    monkeypatch.setattr(cli.os, "chown", lambda *args: None)
    cli.preserve_legacy_usage(copy=True)
    assert old.read_bytes() == shared.read_bytes()
    shared.write_bytes(b'{"days":{"day":{"count":10}}}')
    with pytest.raises(RuntimeError, match="two different"):
        cli.preserve_legacy_usage(copy=True)
    assert b"10" in shared.read_bytes() and b"8" in old.read_bytes()
    pause = tmp_path / "cloud-duty-state/cloud_duty_worker_status.json"
    plan["instance"].update(worker="cloud_duty_desk", cloud_duty="agno_api")
    monkeypatch.setattr(cli, "run", lambda *a, **kw: pytest.fail("paused worker must never launch"))
    for payload in (dict(status="blocked"), dict(status="error", auth_expired=True), dict(failure_category="task_permission")):
        pause.write_bytes(cli.canonical(payload))
        cli.start_worker(plan["instance"])
        assert pause.read_bytes() == cli.canonical(payload)


def test_unsigned_rehearsal_cannot_activate_or_sign_before_ubuntu():
    cli = load_cli()
    with pytest.raises(RuntimeError, match="cannot be activated"):
        cli.accept_drill({"source": {"rehearsal_only": True}}, "unused")
    workflow = (ROOT / ".github/workflows/release-e2e.yml").read_text()
    assert "attest-release:\n    needs: ubuntu-release" in workflow
    assert "uses: actions/attest@" in workflow
    assert "install/CHECKSUMS.sha256\n            install/manifest.json" in workflow


@pytest.fixture
def service_ledger(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import service_access as access

    monkeypatch.setenv("ERPNEXT_COMPANY", "Example")
    visible = [{"name": "Example"}]
    user = SimpleNamespace(roles=[SimpleNamespace(role="BizHub 只读查询")])
    web = SimpleNamespace(init_request=lambda req: None, validate_auth=lambda: None, sync_database=lambda: None)

    def get_list(kind, fields, limit_page_length, filters=None):
        assert fields == ["name"]
        if kind == "Company":
            assert filters is None and limit_page_length == 2
            return visible
        assert kind in access.READABLE and filters["company"] == "Example"
        return [{"name": "A"}] if filters.get("name", "A") == "A" else []

    frappe = SimpleNamespace(app=web, session=SimpleNamespace(user="bizhub-readonly@test"),
                             local=SimpleNamespace(site="test"), get_doc=lambda *a: user,
                             get_list=get_list, has_permission=lambda kind, perm, name: (
                                 kind in access.READABLE and perm == "read" and name in ("Example", "A")),
                             PermissionError=PermissionError, as_json=json.dumps, destroy=lambda: None)
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", web)
    wrappers = SimpleNamespace(Request=lambda env: env["request"], Response=lambda body, status=200, **kw:
                               lambda env, start: (status, json.loads(body)))
    monkeypatch.setitem(sys.modules, "werkzeug.wrappers", wrappers)

    class Args(dict):
        cmd = None

        def lists(self):
            return [(key, [value]) for key, value in self.items()]

    def call(method, verb="GET", doctype="Company", **params):
        frappe.form_dict = Args(doctype=doctype, **params)
        req = SimpleNamespace(method=verb, path="/api/method/frappe.client." + method, get_data=lambda: b"",
                              args=frappe.form_dict)
        if method == "mcp":
            req.path = "/api/v2/mcp"
            req.get_json = lambda: {"method": "tools/call", "params": {"name": "update_document"}}
        return access.ledger({"HTTP_AUTHORIZATION": "test", "request": req}, None)

    return access, frappe, call, visible


def test_readonly_ledger_company_methods(service_ledger):
    access, frappe, call, visible = service_ledger
    granted = (200, {"message": {"has_permission": True}})
    assert call("get_list") == call("get_list", fields='["name"]', limit_page_length="2") == (200, {"message": visible})
    assert call("has_permission", ptype="read") == call("has_permission", docname="Example", perm_type="read") == granted
    for kind in access.READABLE[1:]:
        assert call("get_list", doctype=kind) == (200, {"message": [{"name": "A"}]})
        assert call("has_permission", doctype=kind, docname="A", ptype="read") == granted
        assert call("has_permission", doctype=kind, docname="Other", ptype="read")[0] == 403
    for verb in ("POST", "PUT", "DELETE", "PATCH"):
        assert call("get_list", verb)[0] == call("has_permission", verb, ptype="read")[0] == 403
    for kind in ("User", "File", "Note", "__Auth", "User Permission"):
        assert call("get_list", doctype=kind)[0] == call("has_permission", doctype=kind, ptype="read")[0] == 403
    for perm in ("write", "create", "delete", "submit", "cancel", "amend"):
        assert call("has_permission", perm_type=perm)[0] == call("has_permission", ptype=perm)[0] == 403
    for method in ("insert", "set_value", "delete", "save", "mcp"):
        assert call(method, "POST")[0] == 403
    assert call("get_list", fields='["*"]')[0] == call("get_list", filters='{"name":"Other"}')[0] == 403
    assert call("has_permission", ptype="read", perm_type="write")[0] == call("has_permission")[0] == 403
    assert call("has_permission", docname="Other", perm_type="read")[0] == 403
    frappe.has_permission = lambda *a: False
    assert call("has_permission", ptype="read")[0] == 403
    visible.append({"name": "Other"})
    assert call("get_list")[0] == 403


def test_direct_private_file_list(service_ledger, monkeypatch):
    access, frappe, call, _ = service_ledger
    monkeypatch.setattr(access, "has_access", lambda *, direct: direct)
    frappe.session.user = "bizhub-direct@test"
    user = SimpleNamespace(roles=[SimpleNamespace(role="BizHub 直投收件")])
    identity = dict(channel="direct", tenant="Example", connection="test", trust="evidence_only",
                    conversation="Sample", sender="Sample", external_id="receipt")
    doc = SimpleNamespace(owner=frappe.session.user, sender_full_name="Sample", check_permission=lambda action: None,
                          communication_type="Communication", communication_medium="Chat", sent_or_received="Received",
                          reference_doctype="Company", reference_name="Example", subject=access.DIRECT_INBOX,
                          message_id="bizhub:direct:" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
                          bizhub_source_key="opening:wechat_messages:1", bizhub_read_result=json.dumps(
                              dict(msg_type="submission", source=dict(identity, media=[], media_status="ready"))))
    doc.get = vars(doc).get

    def get_doc(kind, name, **kwargs):
        if kind == "User":
            return user
        assert (kind, name, kwargs) == ("Communication", "receipt", {"for_update": False})
        return doc

    frappe.get_doc = get_doc
    queries = []
    frappe.get_list = lambda kind, **kw: queries.append((kind, kw)) or []
    filters = [["attached_to_doctype", "=", "Communication"], ["attached_to_name", "=", "receipt"], ["is_private", "=", 1]]
    current = dict(fields=["name", "file_name", "content_hash"], filters=filters, limit_page_length=11)
    legacy = dict(fields=["name"], filters=[*filters, ["content_hash", "=", "a" * 32]], limit_page_length=1)

    def query(params):
        return call("get_list", "POST", doctype="File", **params)

    for params in (current, legacy):
        assert query(params) == (200, {"message": []})
        assert queries.pop() == ("File", {**params, "filters": [*params["filters"], ["owner", "=", frappe.session.user]]})
    for extra in ({"fields": [*current["fields"], "file_url"]}, {"fields": ["*"]}, {"fields": ["content"]},
                  {"limit_page_length": 12}, {"limit_page_length": 11.0}, {"or_filters": []},
                  {"filters": legacy["filters"]}, {"filters": [*filters, ["owner", "=", "other"]]},
                  {"filters": [*filters[:2], ["is_private", "=", 0]]},
                  {"filters": [filters[0], ["attached_to_name", "like", "%"], filters[2]]},
                  {"filters": [filters[0], ["attached_to_name", "=", ["receipt"]], filters[2]]}):
        assert query({**current, **extra})[0] == 403
    for extra in ({"filters": filters}, {"limit_page_length": True}, {"filters": [*filters, ["content_hash", "=", "bad"]]}):
        assert query({**legacy, **extra})[0] == 403
    doc.owner = "other"
    assert query(current)[0] == query(legacy)[0] == 403
    assert not queries


def _site_setup_script():
    import ast

    tree = ast.parse((ROOT / "deploy/erpnext_bootstrap.py").read_text(encoding="utf-8"))
    func = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "bootstrap_site")
    return next(node.value.value for node in ast.walk(func) if isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "inner_script")


def _run_site_setup(monkeypatch, users, admin_username="owner"):
    import io
    import os

    class Doc(SimpleNamespace):
        def append(self, field, row):
            getattr(self, field).append(SimpleNamespace(**row))

        def insert(self, **kw):
            users[self.email] = self

        def save(self, **kw):
            users[self.name] = self

    def get_doc(kind, name=None):
        if isinstance(kind, dict):
            data = dict(kind)
            data["roles"] = [SimpleNamespace(**row) for row in data.get("roles", [])]
            return Doc(name=data.get("email"), **data)
        if kind == "User":
            return users[name]
        return Doc(name=name, tax_id=None)

    def exists(kind, name=None):
        return kind in ("Company", "Role") or (kind == "User" and name in users)

    users.setdefault("Administrator", Doc(name="Administrator", roles=[]))
    db = SimpleNamespace(exists=exists, set_single_value=lambda *a: None, get_single_value=lambda *a, **kw: 0,
                         commit=lambda: None)
    frappe = SimpleNamespace(init=lambda **kw: None, connect=lambda: None, set_user=lambda user: None,
                             get_installed_apps=lambda: ["frappe", "erpnext", "bizhub_erp"], db=db,
                             cache=SimpleNamespace(delete_value=lambda key: None), get_doc=get_doc,
                             conf=SimpleNamespace(pause_scheduler=True), clear_document_cache=lambda *a: None,
                             destroy=lambda: None)
    modules = {"frappe": frappe, "frappe.utils": SimpleNamespace(), "frappe.core": SimpleNamespace(),
               "frappe.core.doctype": SimpleNamespace(), "frappe.core.doctype.system_settings": SimpleNamespace(),
               "frappe.core.doctype.system_settings.system_settings": SimpleNamespace(
                   clear_system_settings_cache=lambda: None),
               "frappe.utils.password": SimpleNamespace(update_password=lambda *a: None),
               "frappe.utils.scheduler": SimpleNamespace(enable_scheduler=lambda: None,
                                                         is_scheduler_inactive=lambda: False)}
    for name, module in modules.items():
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setattr(os, "chdir", lambda path: None)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({
        "site": "example.test", "legal_name": "Example", "abbr": "EX", "sample_tax_id": None, "country": "China",
        "timezone": "Asia/Shanghai", "currency": "CNY", "year": 2026, "admin_username": admin_username,
        "admin_password": "unused"})))
    exec(compile(_site_setup_script(), "inner_script", "exec"), {"__name__": "inner_script"})
    return users


def test_site_setup_grants_page_writer_only_to_owner(monkeypatch):
    owner = "owner@example.test"
    roles = lambda users, name: [row.role for row in users[name].roles]
    users = _run_site_setup(monkeypatch, {})
    assert roles(users, owner).count("BizHub 页面写账") == 1 and "BizHub 所有者" in roles(users, owner)
    _run_site_setup(monkeypatch, users)
    assert roles(users, owner).count("BizHub 页面写账") == 1
    # Older generic sites gain the role once on the next bootstrap.
    users[owner].roles = [SimpleNamespace(role="BizHub 所有者")]
    _run_site_setup(monkeypatch, users)
    assert roles(users, owner).count("BizHub 页面写账") == 1 and roles(users, owner).count("BizHub 所有者") == 1
    assert "BizHub Ledger Writer" not in roles(users, owner) and roles(users, "Administrator") == ["BizHub 所有者"]


def test_service_and_readonly_accounts_never_get_ledger_write_roles():
    import ast

    source = (ROOT / "deploy/erpnext_bootstrap.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    func = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "service_accounts")
    rows = next(node.value.elts for node in ast.walk(func) if isinstance(node, ast.Assign)
                and getattr(node.targets[0], "id", "") == "identities")
    identities = dict(ast.literal_eval(ast.Tuple(row.elts[:2], ast.Load())) for row in rows)
    assert set(identities) == {"bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway"}
    assert not set(identities.values()) & {"BizHub 页面写账", "BizHub Ledger Writer"}
    # Each service account keeps exactly its one dedicated role, checked again at every verification.
    assert 'if not doc.enabled or {row.role for row in doc.roles} != {role}:' in source
    assert source.count("BizHub 页面写账") == 1 and "BizHub Ledger Writer" not in source
    assert "页面写账" not in (ROOT / "deploy/service_access.py").read_text(encoding="utf-8")


def test_rollback_prechecks_schema_and_images_before_freeze(monkeypatch):
    cli = load_cli()
    point = {
        "plan_hash": "1" * 64,
        "source": {"commit": "a" * 40, "core_source_commit": cli.CORE_SOURCE_COMMIT},
        "images": dict(cli.PINNED_IMAGES),
        "image_ids": {k: f"sha256:{i}" * 1 for i, k in enumerate(cli.PINNED_IMAGES, 1)},
        "image_bundles": {},
        "instance": {"erpnext_site": "example.test", "worker": "off", "cloud_duty": "off"},
        "deployment": "d" * 64,
        "schema": "schema-v1",
    }
    state = {
        "status": "installed",
        "plan_hash": "2" * 64,
        "images": dict(cli.PINNED_IMAGES),
        "image_ids": dict(point["image_ids"]),
        "image_bundles": {},
        "instance": dict(point["instance"]),
        "company_profile": {"legal_name": "Example", "currency": "CNY"},
        "rollback_point": point,
    }
    monkeypatch.setattr(cli, "installed", lambda: dict(state))
    monkeypatch.setattr(cli, "check_worker_support", lambda _plan: None)
    frozen = []
    monkeypatch.setattr(cli, "freeze", lambda _s: frozen.append(True))

    # 1) Evolved schema must abort BEFORE freeze (zero downtime, not restricted) via lightweight schema_digest.
    monkeypatch.setattr(
        cli,
        "run",
        lambda args, check=True, **kw: SimpleNamespace(
            returncode=0, stdout=json.dumps([{"Id": point["image_ids"][next(k for k, r in point["images"].items() if r == args[3])]}]),
        ),
    )
    evidence_calls = []
    monkeypatch.setattr(cli, "evidence", lambda _s, decrypt=True, **kw: evidence_calls.append(True) or {"schema": "schema-v2-custom-field"})
    monkeypatch.setattr(cli, "schema_digest", lambda _s: "schema-v2-custom-field")
    args = SimpleNamespace(approve=f"rollback:{state['plan_hash']}")
    with pytest.raises(RuntimeError, match="without downtime"):
        cli.rollback_instance(args)
    assert frozen == [] and evidence_calls == []

    # 2) Missing local Docker image must also abort BEFORE freeze.
    monkeypatch.setattr(cli, "run", lambda args, check=True, **kw: SimpleNamespace(returncode=1, stdout=""))
    with pytest.raises(RuntimeError, match="without downtime"):
        cli.rollback_instance(args)
    assert frozen == []


def test_profile_pack_validation_backup_and_recover_writeback(monkeypatch, tmp_path):
    cli = load_cli()
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import erpnext_bootstrap as bootstrap

    valid = {
        "customFormFields": {"Item": ["custom_drawing_no", "custom_finish"]},
        "customGlossary": "通用术语示例说明",
    }
    assert cli.validate_profile_pack(valid) == valid
    for bad in (
        {"live_books": True},
        {"liveBooks": True},
        {"bizhub_live_books": False},
        {"nested": {"api_secret": "x"}},
        {"nested": {"apiKey": "x"}},
        {"nested": {"apiSecret": "x"}},
        {"customGlossary": "token abcdefghijklmnop:1234567890abcdef"},
        {"customGlossary": "Cookie sid=1234567890abcdef"},
        {"customFormFields": {"Item": ["../bad"]}},
    ):
        with pytest.raises(ValueError):
            cli.validate_profile_pack(bad)

    merged = bootstrap.merge_profile_pack(
        {"customFormFields": {"Item": ["custom_a"]}, "production": {"settings": {"units": "kg", "precision": 2}}, "keepKey": 1},
        {"customFormFields": {"Sales Order Item": ["custom_a"]}, "production": {"settings": {"precision": 3}}, "customGlossary": "更新说明"},
    )
    assert merged == {
        "customFormFields": {"Item": ["custom_a"], "Sales Order Item": ["custom_a"]},
        "production": {"settings": {"units": "kg", "precision": 3}},
        "keepKey": 1,
        "customGlossary": "更新说明",
    }

    # Verify backup archive parts() & verify_set() accept and bind erp/profile_pack.json.
    state = {
        "instance": {"erpnext_site": "x"},
        "company_profile": {"legal_name": "Sample", "profile_id": "x"},
        "images": cli.PINNED_IMAGES,
        "source": {"core_source_commit": cli.CORE_SOURCE_COMMIT},
    }
    erp = tmp_path / "erp"
    erp.mkdir()
    for filename in ("database-enc.sql.gz", "private-files-enc.tar", "files-enc.tar", "site_config_backup-enc.json"):
        (erp / ("a-" + filename)).write_text(json.dumps({"encryption_key": "test", "backup_encryption_key": "test"}))
    (erp / "profile_pack.json").write_bytes(cli.canonical(valid))
    meta = {
        "schema": 3,
        "files": cli.fingerprints(tmp_path),
        "ledger": {"site": "x"},
        "company": state["company_profile"],
        "images": state["images"],
        "source": state["source"],
        "volumes": dict.fromkeys(cli.RUNTIME_VOLUMES, {}),
    }
    (tmp_path / "manifest.json").write_bytes(cli.canonical(meta))
    assert "erp/profile_pack.json" in meta["files"]
    assert cli.verify_set(tmp_path, state) == meta

    # Verify erpnext_bootstrap.recover writes back /recovery/profile_pack.json via update_site_config and clears window.
    sites = tmp_path / "sites"
    site_dir = sites / "example.local"
    site_dir.mkdir(parents=True)
    site_cfg = site_dir / "site_config.json"
    site_cfg.write_text(json.dumps({
        "db_name": "db_example",
        "bizhub_ai_window": {"stale": True},
        "bizhub_live_books": True,
    }))
    recovery_dir = tmp_path / "recovery"
    recovery_dir.mkdir()
    saved_cfg = recovery_dir / "saved_cfg.json"
    saved_cfg.write_text(json.dumps({"encryption_key": "enc-key"}))
    pack_path = recovery_dir / "profile_pack.json"
    pack_path.write_text(json.dumps(valid))

    cache_map: dict[str, Any] = {"bizhub:ai_window:example.local": {"stale": 1}}
    active_site: dict[str, str | None] = {"site": None}
    fake_frappe = SimpleNamespace(
        _dict=lambda **kw: SimpleNamespace(**kw),
        init=lambda site=None, **kw: active_site.__setitem__("site", site),
        connect=lambda: None,
        clear_cache=lambda **kw: None,
        cache=SimpleNamespace(
            ping=lambda: True,
            get_value=lambda k: cache_map.get(k),
            set_value=lambda k, v, **kw: cache_map.__setitem__(k, v),
            delete_value=lambda k: cache_map.pop(k, None),
        ),
        destroy=lambda: active_site.__setitem__("site", None),
    )

    def fake_update_site_config(key, value, site_config_path=None):
        assert active_site["site"] == "example.local", "update_site_config requires active frappe.init(site=...)"
        target = Path(site_config_path)
        current = json.loads(target.read_text())
        current[key] = value
        target.write_text(json.dumps(current))

    monkeypatch.chdir(ROOT)
    monkeypatch.setattr(bootstrap, "SITES_DIR", sites)
    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.setitem(sys.modules, "frappe.commands", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.commands.site", SimpleNamespace(
        restore=SimpleNamespace(main=lambda **kw: active_site.__setitem__("site", None)),
    ))
    monkeypatch.setitem(sys.modules, "frappe.installer", SimpleNamespace(update_site_config=fake_update_site_config))
    try:
        assert bootstrap.recover({
            "site": "example.local",
            "config": str(saved_cfg),
            "profile_pack": str(pack_path),
            "db": "/recovery/db.sql.gz",
            "db_root_password": "secret",
            "public": "/recovery/pub.tar",
            "private": "/recovery/priv.tar",
            "disaster": True,
        }) == {"status": "ok"}
        updated_pack = bootstrap.update_profile_pack({
            "site": "example.local",
            "patch": {"customGlossary": "增量更新术语"},
        })
        assert updated_pack["status"] == "updated"
    finally:
        os.chdir(ROOT)
    written_cfg = json.loads(site_cfg.read_text())
    assert written_cfg["bizhub_profile_pack"]["customGlossary"] == "增量更新术语"
    assert written_cfg["bizhub_profile_pack"]["customFormFields"] == valid["customFormFields"]
    assert "bizhub_ai_window" not in written_cfg
    assert written_cfg["bizhub_live_books"] is True
    assert "bizhub:ai_window:example.local" not in cache_map


def test_ai_maintenance_account_never_receives_system_manager_and_rekey_revokes_token(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import erpnext_bootstrap as bootstrap

    users: dict[str, Any] = {}
    perms: dict[tuple[str, str, str], int] = {}
    user_perms: list[dict[str, Any]] = []
    removed_secrets: list[tuple[str, str, str]] = []
    deleted_cache: list[str] = []

    class FakeUserDoc(SimpleNamespace):
        def insert(self):
            self.roles = [SimpleNamespace(**r) if isinstance(r, dict) else r for r in self.roles]
            users[self.email] = self

        def set(self, field, rows):
            setattr(self, field, [SimpleNamespace(**r) for r in rows])

        def save(self):
            users[self.email] = self

    def get_doc(arg1, arg2=None):
        if isinstance(arg1, dict):
            dt = arg1["doctype"]
            if dt == "User":
                return FakeUserDoc(**arg1)
            if dt == "User Permission":
                return SimpleNamespace(insert=lambda: user_perms.append(arg1))
            return SimpleNamespace(insert=lambda: None)
        if arg1 == "User":
            return users[arg2]
        raise AssertionError((arg1, arg2))

    db = SimpleNamespace(
        exists=lambda dt, flt=None: (
            (dt in ("Role", "DocType"))
            or (dt == "User" and flt in users)
            or (dt == "Custom DocPerm" and (flt["parent"], flt["role"], "read") in perms)
            or (dt == "User Permission" and any(
                p["user"] == flt["user"] and p["for_value"] == flt["for_value"] for p in user_perms
            ))
        ),
        get_value=lambda dt, flt, field=None: perms.get((flt["parent"], flt["role"], field), 0) if dt == "Custom DocPerm" else None,
        set_value=lambda dt, name, field, val, **kw: setattr(users[name], field, val),
    )
    fake_frappe = SimpleNamespace(
        db=db,
        get_doc=get_doc,
        get_all=lambda dt, filters=None, fields=None, pluck=None: [
            SimpleNamespace(for_value=p["for_value"], apply_to_all_doctypes=p["apply_to_all_doctypes"])
            for p in user_perms if p["user"] == filters["user"]
        ] if dt == "User Permission" and fields else [],
        delete_doc=lambda *a, **kw: None,
        clear_cache=lambda **kw: None,
        cache=SimpleNamespace(delete_value=lambda k: deleted_cache.append(k)),
        has_permission=lambda dt, ptype, user=None, **kw: False,
    )
    monkeypatch.setitem(sys.modules, "frappe.permissions", SimpleNamespace(
        add_permission=lambda table, role: perms.__setitem__((table, role, "read"), 1),
        update_permission_property=lambda table, role, level, ptype, val: perms.__setitem__((table, role, ptype), val),
    ))
    monkeypatch.setitem(sys.modules, "frappe.utils.password", SimpleNamespace(
        remove_encrypted_password=lambda dt, name, fieldname: removed_secrets.append((dt, name, fieldname)),
    ))
    bootstrap._provision_ai_maintenance_account(fake_frappe, "example.local", "Example Ltd.")
    created = users["bizhub-ai@example.local"]
    assigned_roles = {r.role for r in created.roles}
    assert "BizHub AI 维护" in assigned_roles and "BizHub 只读查询" in assigned_roles
    assert "System Manager" not in assigned_roles
    assert ("Custom Field", "BizHub AI 维护", "create") in perms
    assert ("Data Import", "BizHub AI 维护", "create") in perms and ("Translation", "BizHub AI 维护", "import") in perms
    assert ("Company", "BizHub AI 维护", "write") in perms and ("Company", "BizHub AI 维护", "create") not in perms

    created.api_key = "old_key"
    removed_secrets.clear()
    bootstrap._provision_ai_maintenance_account(fake_frappe, "example.local", None, action="rekey")
    assert created.api_key is None
    assert ("User", "bizhub-ai@example.local", "api_secret") in removed_secrets
    assert ("User", "bizhub-ai@example.local", "password") in removed_secrets
    assert deleted_cache == ["bizhub:ai_window:example.local"]

    # Refuse takeover if an administrator OR pre-existing non-service human account occupied bizhub-ai@<site>.
    users["bizhub-ai@example.local"].roles = [SimpleNamespace(role="Sales User")]
    with pytest.raises(RuntimeError, match="pre-existing"):
        bootstrap._provision_ai_maintenance_account(fake_frappe, "example.local", "Example Ltd.")
    users["bizhub-ai@example.local"].roles = [SimpleNamespace(role="System Manager")]
    with pytest.raises(RuntimeError, match="administrator|System Manager"):
        bootstrap._provision_ai_maintenance_account(fake_frappe, "example.local", "Example Ltd.")


def test_five_state_site_stage_and_ai_window_enforcement(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import service_access as access

    status_dir = tmp_path / "status"
    status_dir.mkdir()
    access_file = status_dir / "access.json"
    backup_file = status_dir / "backup.json"
    lock_file = status_dir / "ctl.lock"

    orig_path = access.Path
    monkeypatch.setattr(
        access,
        "Path",
        lambda p="": orig_path(str(p).replace("/run/bizhub", str(status_dir))) if str(p).startswith("/run/bizhub") else orig_path(p),
    )

    # Missing status files -> fail closed to backup_lease_expired (never new_install).
    assert access.public_backup_status()["site_stage"] == "backup_lease_expired"

    # 1) new_install
    access_file.write_text(json.dumps({"expires": 0, "ever_live": False, "synthetic": True, "authority_epoch": 1}))
    backup_file.write_text(json.dumps({"status": "unverified", "recovery_point": None}))
    assert access.public_backup_status()["site_stage"] == "new_install"

    # 2) backup_pending_drill
    now_iso = "2099-01-01T00:00:00+00:00"
    backup_file.write_text(json.dumps({"status": "ok", "recovery_point": now_iso, "rehearsal": False, "offsite_verified": False}))
    assert access.public_backup_status()["site_stage"] == "backup_pending_drill"

    # 3) recovered_paused
    backup_file.write_text(json.dumps({"status": "recovered_paused", "recovery_point": now_iso}))
    assert access.public_backup_status()["site_stage"] == "recovered_paused"

    # 4) live
    future_exp = access.datetime.fromisoformat(now_iso).timestamp() + 86400
    access_file.write_text(json.dumps({"expires": future_exp, "ever_live": True, "authority_epoch": 1}))
    backup_file.write_text(json.dumps({"status": "ok", "recovery_point": now_iso, "rehearsal": False, "offsite_verified": True}))
    assert access.public_backup_status()["site_stage"] == "live"

    # 5) backup_lease_expired
    access_file.write_text(json.dumps({"expires": 100.0, "ever_live": True, "authority_epoch": 1}))
    assert access.public_backup_status()["site_stage"] == "backup_lease_expired"

    # Exercise bizhub_ai_window + bizhub-ai@test in ledger()
    monkeypatch.setenv("ERPNEXT_COMPANY", "Example")
    cache_store: dict[str, Any] = {}
    conf_store: dict[str, Any] = {}
    hot_db = tmp_path / "hot-db.sql.gz"
    hot_db.write_bytes(b"hot-backup-bytes-verified-1234567890")
    backup_calls: list[dict[str, Any]] = []

    users = {
        "owner@test": SimpleNamespace(enabled=1, roles=[SimpleNamespace(role="BizHub 所有者")]),
        "staff@test": SimpleNamespace(enabled=1, roles=[SimpleNamespace(role="BizHub 销售录单")]),
        "bizhub-ai@test": SimpleNamespace(
            enabled=1,
            api_key="k1",
            roles=[SimpleNamespace(role="BizHub 只读查询"), SimpleNamespace(role="BizHub AI 维护")],
        ),
    }
    has_gl = False
    active_workflows: list[dict[str, Any]] = []
    tampered_setter = False

    def get_all(dt, filters=None, fields=None, pluck=None):
        if dt == "Data Import":
            return [{"name": "IMP-01", "reference_doctype": "Item", "status": "In Progress"}]
        if dt == "Role":
            return ["BizHub 销售录单"]
        if dt == "Property Setter":
            rows = [
                {"name": f"PS-{d}-{f}", "doc_type": d, "field_name": f, "value": "1", "property_type": "Int"}
                for d, flist in access.COST_LOCK_FIELDS.items() for f in flist
            ]
            if tampered_setter:
                rows[0]["value"] = "0"
            return rows
        if dt == "Custom DocPerm":
            return []
        if dt == "Workflow":
            return active_workflows
        if dt == "Company":
            return ["Example"]
        return []

    class FakeResp:
        def __init__(self, payload_obj):
            self.status_code = 200
            self.headers = {"Set-Cookie": "sid=should_strip"}
            self._payload = payload_obj

        def get_data(self, as_text=False):
            raw = json.dumps(self._payload)
            return raw if as_text else raw.encode()

        def __call__(self, env, start):
            return (200, self._payload)

    def handle_api(req):
        body = req.get_json(silent=True) or {}
        if req.path.rstrip("/") == "/api/v2/mcp" and body.get("method") in ("tools/list", "server/discover"):
            return FakeResp({"jsonrpc": "2.0", "id": 1, "result": {"tools": [
                {"name": name} for name in sorted(access.AI_ALL_NATIVE_MCP_TOOLS)
            ]}})
        return FakeResp({"handled": req.path, "method": req.method, "form": dict(frappe.form_dict)})

    def run_web_app(env, start):
        frappe.request = env["request"]
        web.validate_auth()
        return (999, "passthrough")

    web = SimpleNamespace(
        init_request=lambda req: setattr(frappe, "request", req),
        validate_auth=lambda: None,
        sync_database=lambda: None,
        application=run_web_app,
        handle_exception=lambda exc: (lambda env, start: (403, {"error": "Permission denied"}) if isinstance(exc, PermissionError) else (500, {"error": str(exc)})),
    )
    frappe = SimpleNamespace(
        app=web,
        api=SimpleNamespace(handle=handle_api),
        session=SimpleNamespace(user="owner@test", data={"csrf_token": "csrf-ok"}),
        local=SimpleNamespace(site="test", db=SimpleNamespace(rollback=lambda: None)),
        conf=conf_store,
        db=SimpleNamespace(
            exists=lambda dt, flt=None: (dt == "User" and flt in users) or (dt == "GL Entry" and has_gl),
            get_value=lambda dt, name, field=None: getattr(users[name], field, None) if dt == "User" else None,
            set_value=lambda dt, name, field, val, **kw: setattr(users[name], field, val),
            rollback=lambda: None,
        ),
        cache=SimpleNamespace(
            get_value=lambda k: cache_store.get(k),
            set_value=lambda k, v, expires_in_sec=None: cache_store.__setitem__(k, v),
            delete_value=lambda k: cache_store.pop(k, None),
        ),
        get_doc=lambda dt, name: users[name],
        get_all=get_all,
        generate_hash=lambda length=15: "k" * length,
        clear_cache=lambda **kw: None,
        PermissionError=PermissionError,
        as_json=json.dumps,
        destroy=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", web)
    monkeypatch.setitem(sys.modules, "frappe.utils", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.utils.backups", SimpleNamespace(
        new_backup=lambda **kw: backup_calls.append(kw) or SimpleNamespace(backup_path_db=str(hot_db)),
    ))
    monkeypatch.setitem(sys.modules, "frappe.utils.password", SimpleNamespace(
        set_encrypted_password=lambda *a, **kw: None,
        remove_encrypted_password=lambda *a, **kw: None,
    ))
    wrappers = SimpleNamespace(
        Request=lambda env: env["request"],
        Response=lambda body, status=200, **kw: (lambda env, start: (status, json.loads(body))),
    )
    monkeypatch.setitem(sys.modules, "werkzeug.wrappers", wrappers)

    class Args(dict):
        cmd = None

    def invoke(path, *, method="POST", user="owner@test", auth=False, csrf="csrf-ok", body=None, form=None):
        frappe.session.user = user
        frappe.form_dict = Args(**(form or {}))
        req = SimpleNamespace(
            method=method,
            path=path,
            headers={"X-Frappe-CSRF-Token": csrf} if csrf else {},
            get_json=lambda silent=False: body,
            get_data=lambda: b"",
        )
        env = {"request": req}
        req.environ = env
        if auth:
            env["HTTP_AUTHORIZATION"] = "token k1:s1"
        if csrf:
            env["HTTP_X_FRAPPE_CSRF_TOKEN"] = csrf
        return access.ledger(env, None)

    # Sample mode (no real lease): opening window or writing via bizhub-ai must fail 403.
    access_file.write_text(json.dumps({"expires": 0, "ever_live": False, "synthetic": True, "authority_epoch": 1}))
    assert invoke("/api/method/bizhub_ai_window", body={"action": "open"})[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "create_document", "arguments": {"doctype": "Item"}},
    })[0] == 403
    # Read-only MCP & GET still work in sample mode while window is closed; tools/list & server/discover filter to 5 tools.
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "get_doctype_schema", "arguments": {"doctype": "Item"}},
    })[0] == 200
    for disc_method in ("tools/list", "server/discover"):
        d_code, d_body = invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={"method": disc_method})
        assert d_code == 200 and {t["name"] for t in d_body["result"]["tools"]} == set(access.AI_READONLY_MCP_TOOLS)
    assert invoke("/api/resource/Stock%20Ledger%20Entry", method="GET", user="bizhub-ai@test", auth=True, csrf="")[0] == 200

    # Cookie/non-token session for bizhub-ai@test must ALWAYS be rejected even on normal web routes,
    # whereas a legacy human `bizhub-admin@test` cookie session passes through untouched.
    with pytest.raises(PermissionError):
        invoke("/api/resource/Item", method="POST", user="bizhub-ai@test", auth=False, csrf="")
    assert invoke("/api/resource/Item", method="POST", user="bizhub-admin@test", auth=False, csrf="") == (999, "passthrough")

    # Activate real backup lease.
    access_file.write_text(json.dumps({"expires": access.time.time() + 86400, "ever_live": True, "authority_epoch": 1}))
    backup_file.write_text(json.dumps({"status": "ok", "recovery_point": "2020-01-01T00:00:00+00:00",
                                       "rehearsal": False, "offsite_verified": True}))

    # Reject token self-open, missing CSRF, or non-owner user.
    assert invoke("/api/method/bizhub_ai_window", auth=True, body={"action": "open"})[0] == 403
    assert invoke("/api/method/bizhub_ai_window", csrf="wrong", body={"action": "open"})[0] == 403
    assert invoke("/api/method/bizhub_ai_window", user="staff@test", body={"action": "open"})[0] == 403

    # Clean onboarding site defaults to 24h (up to 72h) without forced hot backup.
    code, opened = invoke("/api/method/bizhub_ai_window", body={"action": "open", "issue_token": True})
    assert code == 200 and opened["message"]["hours"] == 24.0 and opened["message"]["live_books"] is False
    assert ":" in opened["message"]["ai_token"] and not backup_calls

    # While window is open + real lease, all 13 native MCP tools, REST v2, and upload_file pass;
    # upload_file forces is_private=1 and rejects is_private=0; Company / User / bizhub_ai_window mutations stay blocked.
    open_list_code, open_list_body = invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={"method": "tools/list"})
    assert open_list_code == 200 and len(open_list_body["result"]["tools"]) == 13
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "create_document", "arguments": {"doctype": "Custom Field"}},
    })[0] == 200
    assert invoke("/api/v2/document/Item", method="POST", user="bizhub-ai@test", auth=True, csrf="")[0] == 200
    up_code, up_body = invoke("/api/method/upload_file", method="POST", user="bizhub-ai@test", auth=True, csrf="")
    assert up_code == 200 and up_body["form"]["is_private"] == 1
    assert invoke("/api/method/upload_file", method="POST", user="bizhub-ai@test", auth=True, csrf="", form={"is_private": "0"})[0] == 403
    v2_up_code, v2_up_body = invoke("/api/v2/method/upload_file", method="POST", user="bizhub-ai@test", auth=True, csrf="")
    assert v2_up_code == 200 and v2_up_body["form"]["is_private"] == 1
    assert invoke("/api/v2/method/upload_file", method="POST", user="bizhub-ai@test", auth=True, csrf="", form={"is_private": "0"})[0] == 403
    # REST v1/v2 File POST without explicit is_private=1 or PUT with data='{"is_private": 0}' must fail closed 403.
    assert invoke("/api/resource/File", method="POST", user="bizhub-ai@test", auth=True, csrf="", body={"file_name": "a.csv"})[0] == 403
    assert invoke("/api/resource/File", method="POST", user="bizhub-ai@test", auth=True, csrf="", body={"file_name": "a.csv", "is_private": 1})[0] == 200
    assert invoke("/api/resource/File/f1", method="PUT", user="bizhub-ai@test", auth=True, csrf="", form={"data": '{"is_private": 0}'})[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "create_document", "arguments": {"doctype": "File", "data": {"file_name": "a.csv"}}},
    })[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "create_document", "arguments": {"doctype": "Company"}},
    })[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "create_document", "arguments": {
            "doctype": "Data Import", "data": {"reference_doctype": "Company"},
        }},
    })[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "call_method", "arguments": {
            "method": "frappe.client.insert", "args": {"doc": {"doctype": "Company", "company_name": "Second"}},
        }},
    })[0] == 403
    assert invoke("/api/v2/mcp", user="bizhub-ai@test", auth=True, csrf="", body={
        "method": "tools/call", "params": {"name": "call_method", "arguments": {"method": "bizhub_ai_window"}},
    })[0] == 403

    # Live-books site: enforces ctl.lock mutual exclusion, caps at 2h, and forces new_backup(force=True, ignore_conf=True, ignore_files=True).
    has_gl = True
    lock_file.write_text("")
    with lock_file.open("r+") as held:
        access.fcntl.flock(held.fileno(), access.fcntl.LOCK_EX | access.fcntl.LOCK_NB)
        assert invoke("/api/method/bizhub_ai_window", body={"action": "open"})[0] == 409
        access.fcntl.flock(held.fileno(), access.fcntl.LOCK_UN)
    assert invoke("/api/method/bizhub_ai_window", body={"action": "open", "hours": 24})[0] == 400
    code, live_opened = invoke("/api/method/bizhub_ai_window", body={"action": "open"})
    assert code == 200 and live_opened["message"]["hours"] == 2.0 and live_opened["message"]["live_books"] is True
    assert backup_calls == [{"force": True, "ignore_conf": True, "ignore_files": True}]
    assert live_opened["message"]["backup_file"] == hot_db.name

    # Closing window revokes write access immediately and reports in-flight imports, cost locks, and workflow guards.
    tampered_setter = True
    active_workflows.append({"name": "WF-SO", "document_type": "Sales Order"})
    code, closed = invoke("/api/method/bizhub_ai_window", body={"action": "close"})
    assert code == 200 and closed["message"]["active"] is False
    assert closed["message"]["in_flight_imports"][0]["name"] == "IMP-01"
    assert closed["message"]["cost_locks_intact"] is False and closed["message"]["workflow_guard_intact"] is False
    assert invoke("/api/method/upload_file", method="POST", user="bizhub-ai@test", auth=True, csrf="")[0] == 403


def test_root_env_tightening_and_offline_bug_draft(monkeypatch, tmp_path):
    cli = load_cli()
    real_geteuid = os.geteuid
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "ROOT", tmp_path / "untrusted")
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    with pytest.raises(RuntimeError, match="BIZHUBCTL_ROOT"):
        cli.enforce_root_env_boundary()

    monkeypatch.setattr(cli, "ROOT", Path("/"))
    monkeypatch.setenv("DOCKER_CONTEXT", "attacker-context")
    with pytest.raises(RuntimeError, match="local default Docker"):
        cli.enforce_root_env_boundary()
    monkeypatch.delenv("DOCKER_CONTEXT")

    # Root invoking `sample` command must NOT pre-populate DOCKER_HOST before sample_init checks it.
    monkeypatch.delenv("DOCKER_HOST", raising=False)
    cli.enforce_root_env_boundary("sample")
    assert "DOCKER_HOST" not in os.environ

    # Pinned dir_fd token write rejects symlinks in intermediate directories and writes 0600 regular file.
    monkeypatch.setattr(cli.os, "geteuid", real_geteuid)
    safe_home = tmp_path / "owner_home"
    safe_home.mkdir(mode=0o700)
    token_target = safe_home / ".config/bizhub/ai-token.secret"
    cli._write_user_token_file(token_target, "key1:secret1", os.geteuid(), os.getegid())
    assert token_target.read_text(encoding="utf-8").strip() == "key1:secret1"
    assert (token_target.stat().st_mode & 0o777) == 0o600
    assert cli._unlink_user_token_file(token_target, os.geteuid(), os.getegid()) is True
    assert not token_target.exists()

    evil_home = tmp_path / "evil_home"
    evil_home.mkdir(mode=0o700)
    (evil_home / ".config").symlink_to(safe_home)
    with pytest.raises(RuntimeError, match="symlink"):
        cli._write_user_token_file(evil_home / ".config/bizhub/ai-token.secret", "k:s", os.geteuid(), os.getegid())

    monkeypatch.setattr(cli, "DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "STATE", tmp_path / "data/install-state.json")
    report = cli.report_bug_command(SimpleNamespace(
        module="frontend.list",
        error_class="PaginationParamMismatch",
        location="frontend/src/erpnext/documents.ts:412",
        http_status=500,
    ))
    report2 = cli.report_bug_command(SimpleNamespace(
        module="frontend.list",
        error_class="PaginationParamMismatch",
        location="frontend/src/erpnext/documents.ts:412",
        http_status=500,
    ))
    assert report["status"] == "draft_created" and report["network_used"] is False
    assert report["path"] != report2["path"] and Path(report["path"]).is_file() and Path(report2["path"]).is_file()
    draft_text = Path(report["path"]).read_text(encoding="utf-8")
    assert "frontend/src/erpnext/documents.ts:412" in draft_text
    assert "PaginationParamMismatch" in draft_text

    with pytest.raises(ValueError):
        cli.report_bug_command(SimpleNamespace(
            module="frontend.list",
            error_class="Bad message with spaces and secret",
            location="frontend/src/erpnext/documents.ts:412",
            http_status=None,
        ))
    assert "session_cookie" in cli.report_bug_scrub_categories("Cookie: sid=abcdef1234567890")


def test_ephemeral_memory_guard_and_isolated_three_container_compose(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cli = load_cli()
    low_mem = tmp_path / "meminfo_low"
    low_mem.write_text("MemTotal:       4194304 kB\nMemAvailable:   2097152 kB\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="当前服务器空闲内存不足 2.5 GiB"):
        cli.require_ephemeral_memory(low_mem)

    ok_mem = tmp_path / "meminfo_ok"
    ok_mem.write_text("MemTotal:       8388608 kB\nMemAvailable:   3145728 kB\n", encoding="utf-8")
    assert cli.require_ephemeral_memory(ok_mem) == 3145728 * 1024

    monkeypatch.setattr(cli, "BACKUPS", tmp_path / "backups")
    (tmp_path / "backups").mkdir()
    recorded_cmds: list[tuple[list[str], int | None]] = []
    captured_compose = {"text": ""}

    def fake_run(cmd, *, check=True, input_text=None, env=None, timeout=None):
        recorded_cmds.append((list(cmd), timeout))
        if "-f" in cmd:
            f_idx = cmd.index("-f") + 1
            yml_path = Path(cmd[f_idx])
            if yml_path.is_file():
                captured_compose["text"] = yml_path.read_text(encoding="utf-8")
        if cmd[:3] in (["docker", "ps", "-aq"], ["docker", "volume", "ls"]):
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"status": "ok"}\n', stderr="")

    monkeypatch.setattr(cli, "run", fake_run)
    with pytest.raises(ValueError, match="boom"):
        with cli.ephemeral_erp_stack(
            "bizhub-erp-custom:111111111111-222222222222",
            cli.PINNED_IMAGES["mariadb"],
            cli.PINNED_IMAGES["redis"],
            meminfo_path=ok_mem,
        ) as stack:
            assert stack.project.startswith("bizhub-eph-")
            raise ValueError("boom")

    compose_text = captured_compose["text"]
    assert "container_name" not in compose_text
    assert "ports:" not in compose_text
    assert "internal: true" in compose_text
    assert "mem_limit: 768m" in compose_text
    assert "mem_limit: 128m" in compose_text
    assert "mem_limit: 1024m" in compose_text
    assert "bizhub-runtime" not in compose_text
    assert "bizhub-edge" not in compose_text
    assert all(timeout is not None and timeout > 0 for _, timeout in recorded_cmds)
    assert any("down" in c and "-v" in c and "--remove-orphans" in c for c, _ in recorded_cmds)

    # Teardown verification must fail closed if docker volume ls exits non-zero
    def failing_volume_check(cmd, *, check=True, input_text=None, env=None, timeout=None):
        if cmd[:3] == ["docker", "volume", "ls"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="daemon error")
        if cmd[:3] == ["docker", "ps", "-aq"]:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=0, stdout='{"status": "ok"}\n', stderr="")

    monkeypatch.setattr(cli, "run", failing_volume_check)
    with pytest.raises(RuntimeError, match="ephemeral stack teardown incomplete"):
        with cli.ephemeral_erp_stack(
            "bizhub-erp-custom:111111111111-222222222222",
            cli.PINNED_IMAGES["mariadb"],
            cli.PINNED_IMAGES["redis"],
            meminfo_path=ok_mem,
        ):
            pass


def test_same_host_isolated_drill_unlocks_accept_drill_but_never_promote_recovery(tmp_path, monkeypatch):
    cli = load_cli()
    monkeypatch.setattr(cli, "BACKUPS", tmp_path)
    origin = "a" * 64
    snap_id = "b" * 64
    plan_hash = "c" * 64
    repo_id = "d" * 64
    state = {"instance": {"erpnext_site": "erp.example.invalid"}}
    receipt_payload = {
        "origin": origin,
        "target": origin,
        "drill_mode": "same_host_isolated",
        "drill_scope_note": cli.SAME_HOST_DRILL_NOTE,
        "snapshot": snap_id,
        "site": "erp.example.invalid",
        "plan_hash": plan_hash,
        "repository": repo_id,
        "rehearsal": False,
    }

    def fake_fetch(env, proof_id, dst):
        (Path(dst) / "receipt.json").write_text(json.dumps(receipt_payload), encoding="utf-8")

    monkeypatch.setattr(cli, "fetch", fake_fetch)
    monkeypatch.setattr(cli, "remote_id", lambda env: repo_id)

    verified = cli.verify_drill({}, "e" * 64, state, snap_id, plan_hash, origin, allow_same_host_isolated=True)
    assert verified["drill_mode"] == "same_host_isolated"

    # Disaster promotion must strictly require a separate host (allow_same_host_isolated=False).
    with pytest.raises(RuntimeError, match="no matching independent restore drill"):
        cli.verify_drill({}, "e" * 64, state, snap_id, plan_hash, origin, allow_same_host_isolated=False)

    # Rehearsal receipts can never unlock live business access even in same_host_isolated mode.
    receipt_payload["rehearsal"] = True
    with pytest.raises(RuntimeError, match="no matching independent restore drill"):
        cli.verify_drill({}, "e" * 64, state, snap_id, plan_hash, origin, allow_same_host_isolated=True)


def test_effective_erp_image_unifies_all_six_checkpoints(tmp_path, monkeypatch):
    import gzip
    import shutil
    import tarfile
    from types import SimpleNamespace

    cli = load_cli()
    monkeypatch.setattr(cli, "ETC", tmp_path / "etc")
    monkeypatch.setattr(cli, "DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "STATE", tmp_path / "data/install-state.json")
    monkeypatch.setattr(cli, "CUSTOM_STATE", tmp_path / "data/custom-state.json")
    monkeypatch.setattr(cli, "CUSTOM_RELEASES", tmp_path / "data/custom-releases")
    monkeypatch.setattr(cli, "CUSTOM_PACK_ETC", tmp_path / "etc/customer-pack")
    (tmp_path / "etc").mkdir()
    (tmp_path / "data").mkdir()

    base_id = "sha256:" + "1" * 64
    derived_id = "sha256:" + "2" * 64
    other_id = "sha256:" + "3" * 64
    pack_info = cli.validate_customer_pack_dir(cli.repository_root() / "examples/customer-pack")
    pack_sha = pack_info["pack_sha"]
    release_id = f"{cli.CORE_SOURCE_COMMIT[:12]}-{pack_sha[:12]}"
    derived_tag = f"bizhub-erp-custom:{release_id}"
    rel_dir = cli.CUSTOM_RELEASES / release_id
    rel_dir.mkdir(parents=True)
    fake_archive = rel_dir / "image.tar.gz"
    fake_archive.write_bytes(b"synthetic-archive-bytes")
    archive_sha = cli.file_digest(fake_archive)
    cli._copy_clean_pack_tree(cli.repository_root() / "examples/customer-pack", rel_dir / "pack")

    plan = {
        "plan_hash": "f" * 64,
        "deployment": "e" * 64,
        "operator": "Administrator",
        "source": {"core_source_commit": cli.CORE_SOURCE_COMMIT, "manifest_sha256": cli.REVIEWED_MANIFEST_SHA256},
        "images": dict(cli.PINNED_IMAGES),
        "image_bundles": dict(cli.IMAGE_BUNDLES),
        "image_ids": {
            "erp": base_id,
            "runtime": other_id,
            "edge": other_id,
            "mariadb": other_id,
            "redis": other_id,
        },
        "instance": {
            "erpnext_site": "erp.example.invalid",
            "bind_address": "127.0.0.1",
            "port": 8080,
            "worker": "off",
            "resource_limits": cli.resource_limits(1024, 512, 1000, 256),
        },
        "company_profile": {
            "profile_id": "example-co",
            "legal_name": "Example Manufacturing Co",
            "display_name": "Example",
            "currency": "CNY",
            "authority_epoch": 1,
        },
    }
    custom_state = {
        "schema": 1,
        "active": True,
        "core_source_commit": cli.CORE_SOURCE_COMMIT,
        "base_erp_image": cli.PINNED_IMAGES["erp"],
        "base_erp_image_id": base_id,
        "pack_sha": pack_sha,
        "release_id": release_id,
        "derived_image_tag": derived_tag,
        "derived_image_id": derived_id,
        "image_archive_sha256": archive_sha,
        "profile_sha": pack_info["profile_sha"],
        "applied_at": "2026-12-14T00:00:00+00:00",
        "pre_apply_schema": "9" * 64,
        "pre_apply_profile_pack": None,
        "previous": None,
    }

    # Base vs custom resolution
    base_eff = cli.effective_erp_image(plan, None)
    assert base_eff["custom"] is False and base_eff["image_ref"] == cli.PINNED_IMAGES["erp"]
    cust_eff = cli.effective_erp_image(plan, custom_state)
    assert cust_eff["custom"] is True
    assert cust_eff["image_ref"] == derived_tag and cust_eff["image_id"] == derived_id
    assert plan["images"]["erp"] == cli.PINNED_IMAGES["erp"]  # vendor plan never mutated

    # Checkpoint 3: write_compose_env
    cli.write_custom_state(custom_state)
    env_file = cli.write_compose_env(plan)
    env_map = cli.read_env_file(env_file)
    assert env_map["BIZHUB_ERP_IMAGE"] == derived_tag

    # Checkpoint 2: check_running_ids accepts derived_id for erp-* services when custom_state is active
    monkeypatch.setattr(
        cli,
        "inspect_container",
        lambda name: {
            "Image": derived_id if "erp-" in name else other_id,
            "Config": {"Labels": {"com.docker.compose.project": cli.COMPOSE_PROJECT}},
        },
    )
    cli.check_running_ids(plan["image_ids"], plan=plan)

    # Checkpoint 1: prepare_images loads custom archive and returns derived_id for erp
    monkeypatch.setattr(cli, "release_manifest", lambda src: None)
    monkeypatch.setattr(cli, "ensure_bundled_images", lambda p: None)

    def fake_docker_run(cmd, *, check=True, input_text=None, env=None, timeout=None):
        if cmd[:3] == ["docker", "image", "inspect"]:
            ref = cmd[3]
            img_id = derived_id if ref == derived_tag else (base_id if ref == cli.PINNED_IMAGES["erp"] else other_id)
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps([{"Id": img_id, "RepoDigests": [ref], "Os": "linux", "Architecture": "amd64"}]),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr(cli, "run", fake_docker_run)
    prepared = cli.prepare_images(plan)
    assert prepared["erp"] == derived_id

    # Checkpoint 4 & 6: verify_set and _restore_custom_artifacts_from_stage
    stage = tmp_path / "stage"
    (stage / "erp").mkdir(parents=True)
    (stage / "erp/20261214-site_config_backup.json").write_text(json.dumps({"encryption_key": "k"}), encoding="utf-8")
    with gzip.open(stage / "erp/20261214-database.sql.gz", "wb") as gz:
        gz.write(b"-- sql\n")
    for part_name in ("20261214-files.tar", "20261214-private-files.tar"):
        with tarfile.open(stage / "erp" / part_name, "w"):
            pass
    (stage / "custom").mkdir()
    shutil.copyfile(fake_archive, stage / "custom/image.tar.gz")
    cli._copy_clean_pack_tree(rel_dir / "pack", stage / "custom/pack")
    custom_meta = {
        k: custom_state[k]
        for k in (
            "active", "core_source_commit", "base_erp_image", "base_erp_image_id",
            "pack_sha", "release_id", "derived_image_tag", "derived_image_id",
            "image_archive_sha256", "profile_sha",
        )
    }
    (stage / "custom/release.json").write_bytes(cli.canonical(custom_meta))
    meta = {
        "schema": 3,
        "ledger": {"site": "erp.example.invalid", "apps": ["bizhub_erp", "customer_pack", "erpnext", "frappe"], "schema": "9" * 64},
        "company": plan["company_profile"],
        "images": plan["images"],
        "source": plan["source"],
        "volumes": {v: {} for v in cli.RUNTIME_VOLUMES},
        "custom_pack": custom_meta,
    }
    meta["files"] = cli.fingerprints(stage)
    (stage / "manifest.json").write_bytes(cli.canonical(meta))
    verified_meta = cli.verify_set(stage, plan)
    assert verified_meta["custom_pack"]["derived_image_tag"] == derived_tag

    cli.clear_custom_state()
    shutil.rmtree(cli.CUSTOM_RELEASES)
    cli._restore_custom_artifacts_from_stage(stage, custom_meta, "9" * 64)
    assert cli.current_custom_state()["derived_image_id"] == derived_id
    assert (cli.CUSTOM_PACK_ETC / "profile_pack.json").is_file()

    # Checkpoint 5: rollback_instance pre-freeze compatibility check via effective_erp_image
    rb_state = {
        **plan,
        "status": "installed",
        "image_ids": {**plan["image_ids"], "erp": derived_id},
        "rollback_point": {
            "plan_hash": "a" * 64,
            "source": plan["source"],
            "images": plan["images"],
            "image_ids": {**plan["image_ids"], "erp": derived_id},
            "image_bundles": plan["image_bundles"],
            "instance": plan["instance"],
            "deployment": plan["deployment"],
            "schema": "9" * 64,
            "custom_state": custom_state,
        },
    }
    cli.write_state(rb_state)
    monkeypatch.setattr(cli, "schema_digest", lambda st: "8" * 64)
    freeze_called = []
    monkeypatch.setattr(cli, "freeze", lambda st: freeze_called.append(True))
    with pytest.raises(RuntimeError, match="rollback refused without downtime"):
        cli.rollback_instance(SimpleNamespace(approve="rollback:" + plan["plan_hash"]))
    assert freeze_called == []


def test_customer_pack_validation_skeleton_init_and_two_tier_rollback(tmp_path, monkeypatch):
    from types import SimpleNamespace

    cli = load_cli()
    example_dir = cli.repository_root() / "examples/customer-pack"
    valid_info = cli.validate_customer_pack_dir(example_dir)
    assert valid_info["modules"] == ["Customer Pack"]
    assert valid_info["profile_pack"]["customViews"][0]["route_path"] == "/ext/subcontract-schedule"

    # Reject fixtures/ directory
    bad_fixtures = tmp_path / "bad_fixtures"
    cli._copy_clean_pack_tree(example_dir, bad_fixtures)
    (bad_fixtures / "customer_pack/fixtures").mkdir()
    (bad_fixtures / "customer_pack/fixtures/custom_field.json").write_text("[]", encoding="utf-8")
    with pytest.raises(ValueError, match="must not contain fixtures"):
        cli.validate_customer_pack_dir(bad_fixtures)

    # Reject fixtures assignment in hooks.py
    bad_hooks = tmp_path / "bad_hooks"
    cli._copy_clean_pack_tree(example_dir, bad_hooks)
    with (bad_hooks / "customer_pack/hooks.py").open("a", encoding="utf-8") as fh:
        fh.write('\nfixtures = ["Custom Field"]\n')
    with pytest.raises(ValueError, match="must not declare fixtures"):
        cli.validate_customer_pack_dir(bad_hooks)

    # Reject missing underscore controller or inline <script>
    bad_page = tmp_path / "bad_page"
    cli._copy_clean_pack_tree(example_dir, bad_page)
    (bad_page / "customer_pack/www/ext/subcontract_schedule.py").unlink()
    with pytest.raises(ValueError, match="underscore controller"):
        cli.validate_customer_pack_dir(bad_page)

    # custom init preserves existing live bizhub_profile_pack
    monkeypatch.setattr(cli, "ETC", tmp_path / "etc")
    monkeypatch.setattr(cli, "DATA", tmp_path / "data")
    monkeypatch.setattr(cli, "STATE", tmp_path / "data/install-state.json")
    monkeypatch.setattr(cli, "CUSTOM_STATE", tmp_path / "data/custom-state.json")
    monkeypatch.setattr(cli, "CUSTOM_PACK_ETC", tmp_path / "etc/customer-pack")
    (tmp_path / "etc").mkdir()
    (tmp_path / "data").mkdir()
    live_cfg = tmp_path / "site_config.json"
    live_cfg.write_text(
        json.dumps({"bizhub_profile_pack": {"customFormFields": {"Item": ["custom_drawing_no"]}, "openingZeroConfirmed": True}}),
        encoding="utf-8",
    )
    fake_state = {
        "status": "installed",
        "plan_hash": "d" * 64,
        "images": dict(cli.PINNED_IMAGES),
        "image_ids": {k: "sha256:" + "1" * 64 for k in cli.PINNED_IMAGES},
        "source": {"core_source_commit": cli.CORE_SOURCE_COMMIT},
        "instance": {
            "erpnext_site": "erp.example.invalid",
            "bind_address": "127.0.0.1",
            "port": 8080,
            "worker": "off",
            "resource_limits": cli.resource_limits(1024, 512, 1000, 256),
        },
        "company_profile": {"legal_name": "Example Co", "display_name": "Example", "profile_id": "example"},
    }
    cli.write_state(fake_state)
    monkeypatch.setattr(cli, "site_config", lambda st: live_cfg)
    init_res = cli.custom_command(SimpleNamespace(custom_command="init", pack_dir=None, force=False))
    assert init_res["status"] == "initialized" and init_res["preserved_live_profile"] is True
    merged_profile = json.loads((cli.CUSTOM_PACK_ETC / "profile_pack.json").read_text(encoding="utf-8"))
    assert merged_profile["customFormFields"] == {"Item": ["custom_drawing_no"]}
    assert merged_profile["openingZeroConfirmed"] is True
    assert merged_profile["customViews"][0]["view_id"] == "ext.subcontract_schedule"

    # Reject <module>/custom/ JSON exports (Frappe sync_customizations) and standard Print Format/Custom Field JSONs
    bad_custom_json = tmp_path / "bad_custom_json"
    cli._copy_clean_pack_tree(example_dir, bad_custom_json)
    (bad_custom_json / "customer_pack/customer_pack/custom").mkdir()
    (bad_custom_json / "customer_pack/customer_pack/custom/item.json").write_text('{"custom_fields": []}', encoding="utf-8")
    with pytest.raises(ValueError, match="sole source of truth"):
        cli.validate_customer_pack_dir(bad_custom_json)

    bad_pf_json = tmp_path / "bad_pf_json"
    cli._copy_clean_pack_tree(example_dir, bad_pf_json)
    pf_dir = bad_pf_json / "customer_pack/customer_pack/print_format/custom_pf"
    pf_dir.mkdir(parents=True)
    (pf_dir / "custom_pf.json").write_text('{"doctype": "Print Format", "name": "Custom PF"}', encoding="utf-8")
    with pytest.raises(ValueError, match="Print Format JSON forbidden"):
        cli.validate_customer_pack_dir(bad_pf_json)

    # _window_matches_expected_apply_delta allows only installed_apps and bizhub_profile_pack changes
    base_win = ["st_sha", 100, "cfg_sha_1", "sec_sha", "comp_sha", "db_start", ("id1", "s1", "f1")]
    after_win = ["st_sha", 200, "cfg_sha_2", "sec_sha", "comp_sha", "db_start", ("id1", "s1", "f1")]
    base_cfg = {"db_name": "db1", "maintenance_mode": 1}
    assert cli._window_matches_expected_apply_delta(
        base_win, after_win, base_cfg,
        {"db_name": "db1", "maintenance_mode": 1, "installed_apps": ["customer_pack"], "bizhub_profile_pack": {}},
    ) is True
    assert cli._window_matches_expected_apply_delta(
        base_win, after_win, base_cfg,
        {"db_name": "db_tampered", "maintenance_mode": 1, "installed_apps": ["customer_pack"]},
    ) is False

    # Reject custom init --force on symlinks or unrelated non-empty host directories (never delete victim files!)
    unrelated_dir = tmp_path / "unrelated_host_dir"
    unrelated_dir.mkdir()
    victim = unrelated_dir / "keep.txt"
    victim.write_text("do-not-delete", encoding="utf-8")
    with pytest.raises(RuntimeError, match="unrecognized directory"):
        cli.custom_command(SimpleNamespace(custom_command="init", pack_dir=unrelated_dir, force=True))
    assert victim.read_text(encoding="utf-8") == "do-not-delete"

    symlink_pack = tmp_path / "symlink_pack"
    symlink_pack.symlink_to(unrelated_dir)
    with pytest.raises(ValueError, match="symlink"):
        cli.custom_command(SimpleNamespace(custom_command="init", pack_dir=symlink_pack, force=True))
    assert victim.read_text(encoding="utf-8") == "do-not-delete"

    # Tier 2 vs Tier 1 custom rollback
    pack_sha = valid_info["pack_sha"]
    rel_id = f"{cli.CORE_SOURCE_COMMIT[:12]}-{pack_sha[:12]}"
    cli.write_custom_state({
        "schema": 1,
        "active": True,
        "core_source_commit": cli.CORE_SOURCE_COMMIT,
        "base_erp_image": cli.PINNED_IMAGES["erp"],
        "base_erp_image_id": "sha256:" + "1" * 64,
        "pack_sha": pack_sha,
        "release_id": rel_id,
        "derived_image_tag": f"bizhub-erp-custom:{rel_id}",
        "derived_image_id": "sha256:" + "2" * 64,
        "image_archive_sha256": "3" * 64,
        "profile_sha": valid_info["profile_sha"],
        "applied_at": "2026-12-14T00:00:00+00:00",
        "pre_apply_schema": "a" * 64,
        "pre_apply_profile_pack": {"customFormFields": {"Item": ["custom_drawing_no"]}},
        "previous": None,
    })
    freeze_calls = []
    monkeypatch.setattr(cli, "freeze", lambda st: freeze_calls.append("freeze") or ["proof"])
    monkeypatch.setattr(cli, "_running_erp_boot_id", lambda: "boot-1")
    monkeypatch.setattr(
        cli,
        "_run_erpnext_bootstrap",
        lambda spec, **kw: {"schema": "b" * 64, "custom_doctypes": ["Custom Work Card"]},
    )
    with pytest.raises(RuntimeError, match="第二档回退拦截"):
        cli.custom_command(SimpleNamespace(custom_command="rollback", approve=None))
    assert freeze_calls == []  # 0 downtime on Tier-2 schema-changed refusal

    detached = []
    monkeypatch.setattr(
        cli,
        "_run_erpnext_bootstrap",
        lambda spec, **kw: (
            {"schema": "a" * 64, "custom_doctypes": []}
            if spec.get("action") in ("pre_custom_apply_check", "schema_digest")
            else (detached.append(spec) or {"status": "ok", "installed_apps": ["frappe", "erpnext", "bizhub_erp"]})
        ),
    )
    monkeypatch.setattr(
        cli,
        "run",
        lambda cmd, **kw: SimpleNamespace(
            returncode=0,
            stdout=json.dumps([{"Id": "sha256:" + "1" * 64}]),
            stderr="",
        ),
    )
    monkeypatch.setattr(cli, "_refresh_and_verify_apps_txt", lambda *, expect_customer_pack: ["bizhub_erp", "erpnext", "frappe"])
    monkeypatch.setattr(cli, "resume", lambda st, **kw: st.update(health={"status": "ok"}))
    rb_res = cli.custom_command(SimpleNamespace(custom_command="rollback", approve=None))
    assert rb_res["status"] == "rolled_back" and rb_res["tier"] == 1
    assert detached and detached[0]["action"] == "detach_custom_pack"
    assert detached[0]["restore_profile_pack"] == {"customFormFields": {"Item": ["custom_drawing_no"]}}
    assert cli.current_custom_state() is None


def test_phase5b_update_rehearsal_persistent_snapshots_closed_recovery_and_post_traffic_lock(tmp_path, monkeypatch):
    import gzip
    import tarfile

    cli = load_cli()
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import erpnext_bootstrap as bootstrap

    # 1) Verify pre_custom_apply_check pending_schema_sync ignores layout/table/single fields and detects missing physical columns or broken Link targets.
    sites_dir = tmp_path / "boot_sites"
    (sites_dir / "erp.example.invalid").mkdir(parents=True)
    (sites_dir / "erp.example.invalid/site_config.json").write_text(json.dumps({"db_name": "db_erp"}), encoding="utf-8")
    monkeypatch.setattr(bootstrap, "SITES_DIR", sites_dir)
    monkeypatch.setattr(bootstrap, "manage_ai_access", lambda spec: {"window_open": False})

    custom_fields_state: list[dict[str, Any]] = [
        {"dt": "Item", "fieldname": "custom_sec", "fieldtype": "Section Break", "options": ""},
        {"dt": "Selling Settings", "fieldname": "custom_single_flag", "fieldtype": "Check", "options": ""},
    ]
    fake_boot_frappe = SimpleNamespace(
        init=lambda site=None, **kw: None,
        connect=lambda: None,
        destroy=lambda: None,
        get_installed_apps=lambda: ["frappe", "erpnext", "bizhub_erp"],
        get_all=lambda dt, filters=None, fields=None, pluck=None: (
            list(custom_fields_state) if dt == "Custom Field" else []
        ),
        db=SimpleNamespace(
            sql=lambda q, *a, **kw: [("tabItem", "name", "varchar(140)", "NO", None), ("tabItem", "item_group", "varchar(140)", "YES", None)],
            exists=lambda dt, name=None: dt == "DocType" and name in ("Item", "Selling Settings", "UOM"),
            get_value=lambda dt, name, flds=None, as_dict=False: (
                {"issingle": 1 if name == "Selling Settings" else 0, "is_virtual": 0}
            ),
        ),
    )
    monkeypatch.setitem(sys.modules, "frappe", fake_boot_frappe)
    monkeypatch.setitem(sys.modules, "frappe.utils", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.utils.background_jobs", SimpleNamespace(is_job_enqueued=lambda jid: False))
    monkeypatch.setitem(sys.modules, "frappe.model", SimpleNamespace(
        no_value_fields=("Section Break", "Column Break", "Tab Break", "HTML", "Button", "Image", "Fold", "Heading"),
        table_fields=("Table", "Table MultiSelect"),
    ))
    try:
        chk_clean = bootstrap.pre_custom_apply_check({"site": "erp.example.invalid", "operation": "update"})
        assert chk_clean["pending_schema_sync"] is False
        custom_fields_state.append({"dt": "Item", "fieldname": "custom_virt_display", "fieldtype": "Data", "options": "", "is_virtual": 1})
        chk_virt = bootstrap.pre_custom_apply_check({"site": "erp.example.invalid", "operation": "update"})
        assert chk_virt["pending_schema_sync"] is False
        custom_fields_state.append({"dt": "Item", "fieldname": "custom_unsynced_col", "fieldtype": "Data", "options": ""})
        chk_unsynced = bootstrap.pre_custom_apply_check({"site": "erp.example.invalid", "operation": "update"})
        assert chk_unsynced["pending_schema_sync"] is True
        custom_fields_state.pop()
        custom_fields_state.append({"dt": "Item", "fieldname": "custom_broken_link", "fieldtype": "Link", "options": "MissingDocType"})
        chk_broken = bootstrap.pre_custom_apply_check({"site": "erp.example.invalid", "operation": "update"})
        assert chk_broken["pending_schema_sync"] is True
    finally:
        os.chdir(ROOT)

    # 2) Configure isolated host paths for full update_instance & rollback_instance contract testing.
    etc_dir = tmp_path / "etc"
    data_dir = tmp_path / "data"
    backups_dir = tmp_path / "backups"
    vols_dir = tmp_path / "volumes"
    for d in (etc_dir, data_dir, data_dir / "public-status", backups_dir, vols_dir):
        d.mkdir(parents=True, exist_ok=True)
    for vname in ("sites", *cli.RUNTIME_VOLUMES):
        (vols_dir / vname).mkdir(parents=True, exist_ok=True)
    site_dir = vols_dir / "sites/erp.example.invalid"
    site_dir.mkdir(parents=True)
    site_cfg_path = site_dir / "site_config.json"
    site_cfg_path.write_text(json.dumps({"db_name": "db_erp", "maintenance_mode": 0}), encoding="utf-8")

    monkeypatch.setattr(cli, "ETC", etc_dir)
    monkeypatch.setattr(cli, "DATA", data_dir)
    monkeypatch.setattr(cli, "BACKUPS", backups_dir)
    monkeypatch.setattr(cli, "STATE", data_dir / "install-state.json")
    monkeypatch.setattr(cli, "CUSTOM_STATE", data_dir / "custom-state.json")
    monkeypatch.setattr(cli, "CUSTOM_RELEASES", data_dir / "custom-releases")
    monkeypatch.setattr(cli, "CUSTOM_PACK_ETC", etc_dir / "customer-pack")
    monkeypatch.setattr(cli, "UPDATE_SNAPSHOTS", data_dir / "update-snapshots")
    monkeypatch.setattr(cli, "UPDATE_FENCE", data_dir / "update-fence.json")
    monkeypatch.setattr(cli, "volume", lambda name: vols_dir / name)
    monkeypatch.setattr(cli.os, "chown", lambda *a: None)

    company = {
        "profile_id": "example-co",
        "legal_name": "Example Manufacturing Co",
        "display_name": "Example",
        "brand_mark": "EX",
        "timezone": "Asia/Shanghai",
        "currency": "CNY",
        "erpnext_site": "erp.example.invalid",
        "authority_epoch": 1,
        "data_authority_mode": "cloud",
        "data_identity": "deployment:1",
        "writer_instance_id": "deployment-writer:1",
    }
    cli.write_secure(etc_dir / "company.json", cli.canonical(company) + b"\n")
    cli.ensure_secrets_env()
    img_ids = {k: f"sha256:{str(idx) * 64}" for idx, k in enumerate(cli.PINNED_IMAGES, 1)}
    real_deployment = cli.stage_programs()
    prev_state = {
        "contract": cli.PLAN_CONTRACT,
        "status": "installed",
        "mode": "sample",
        "operator": "Administrator",
        "deployment": real_deployment,
        "plan_hash": "1" * 64,
        "target": {"fingerprint": "host-fp-1"},
        "source": {"commit": "a" * 40, "core_source_commit": cli.CORE_SOURCE_COMMIT, "manifest_sha256": cli.REVIEWED_MANIFEST_SHA256},
        "images": dict(cli.PINNED_IMAGES),
        "image_ids": dict(img_ids),
        "image_bundles": {},
        "instance": {
            "erpnext_site": "erp.example.invalid",
            "bind_address": "127.0.0.1",
            "port": 8080,
            "access": "loopback",
            "hostname": "",
            "worker": "off",
            "cloud_duty": "off",
            "resource_limits": cli.resource_limits(1024, 512, 1000, 256),
        },
        "company_profile": company,
        "administrator": {"username": "Administrator"},
    }
    cli.write_state(prev_state)
    next_plan = {
        **prev_state,
        "instance": {**prev_state["instance"], "resource_limits": cli.resource_limits(2048, 512, 1000, 256)},
    }
    next_plan.pop("status", None)
    next_plan["plan_hash"] = cli.plan_hash(next_plan)
    plan_file = tmp_path / "next-plan.json"
    plan_file.write_bytes(cli.canonical(next_plan) + b"\n")

    monkeypatch.setattr(cli, "require_apply_environment", lambda plan, **kw: None)
    monkeypatch.setattr(cli, "preflight_result", lambda: {"status": "passed", "checks": {}})
    monkeypatch.setattr(cli, "target_fingerprint", lambda: "host-fp-1")
    monkeypatch.setattr(cli, "prepare_images", lambda plan, **kw: dict(img_ids))
    monkeypatch.setattr(cli, "check_worker_support", lambda plan: None)
    monkeypatch.setattr(cli, "check_running_ids", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "_running_erp_boot_id", lambda: "boot-1")
    monkeypatch.setattr(cli, "wait_db_healthy", lambda *a, **kw: None)
    monkeypatch.setattr(cli, "wait_healthy", lambda st, **kw: {"status": "ok"})
    monkeypatch.setattr(cli, "require_container_resources", lambda inst: {"status": "ok"})

    def write_synthetic_snapshot(state, stage, window, label, **kw):
        erp = stage / "erp"
        erp.mkdir(exist_ok=True)
        (erp / "20261214-site_config_backup.json").write_text(json.dumps({"encryption_key": "enc-k"}), encoding="utf-8")
        with gzip.open(erp / "20261214-database.sql.gz", "wb") as gz:
            gz.write(b"-- dump\n")
        for tname in ("20261214-files.tar", "20261214-private-files.tar"):
            with tarfile.open(erp / tname, "w"):
                pass
        meta = {
            "schema": 3,
            "label": label,
            "rehearsal": False,
            "created_at": "2026-12-14T00:00:00+00:00",
            "origin": "f" * 64,
            "operator": "Administrator",
            "ledger": {
                "site": "erp.example.invalid",
                "currency": "CNY",
                "schema": live_db["schema"],
                "apps": ["bizhub_erp", "erpnext", "frappe"],
                "files": {},
                "coverage": {"tabItem": 111, "settings_digest": "s1"},
                "rows": {
                    "File": [0, 0, "h0"],
                    "Comment": [0, 0, "h1"],
                    "Communication": list(live_db["comm"]),
                    "GL Entry": [4, 4, "h2"],
                    "Stock Ledger Entry": [2, 2, "h3"],
                    "Stock Entry": list(live_db["se"]),
                },
            },
            "volumes": {v: {} for v in cli.RUNTIME_VOLUMES},
            "company": company,
            "images": state["images"],
            "source": state["source"],
            "plan_hash": state["plan_hash"],
        }
        meta["files"] = cli.fingerprints(stage)
        cli.write_secure(stage / "manifest.json", cli.canonical(meta))
        return meta

    freeze_calls: list[str] = []
    restore_calls: list[Path] = []
    live_db: dict[str, Any] = {
        "schema": "schema-v1",
        "pending_sync": True,
        "comm": [1, 0, "comm-digest-1"],
        "se": [2, 2, "se-digest-1"],
    }

    def fake_freeze(state):
        freeze_calls.append("freeze")
        cli.publish("access", {"expires": 0, "ever_live": False, "authority_epoch": 1})
        cli.write_state({**state, "status": "restricted", "reason": "maintenance in progress", "operation": "op-123"})
        cli.maintenance(state, True)
        return fake_closed_window(state)

    def fake_closed_window(state):
        cfg = cli.site_config(state)
        if json.loads(cfg.read_bytes()).get("maintenance_mode") != 1:
            raise RuntimeError("maintenance interrupted")
        return [
            cli.file_digest(cli.STATE),
            cfg.stat().st_ctime_ns,
            cli.file_digest(cfg),
            cli.file_digest(cli.ETC / "secrets.env"),
            cli.file_digest(cli.ETC / "company.json"),
            "db-started-t0",
            ("writer-id", "s0", "f0"),
        ]

    monkeypatch.setattr(cli, "freeze", fake_freeze)
    monkeypatch.setattr(cli, "closed_window", fake_closed_window)
    monkeypatch.setattr(cli, "snapshot", write_synthetic_snapshot)
    id_by_ref = {ref: img_ids[key] for key, ref in cli.PINNED_IMAGES.items()}

    def fake_run(cmd, **kw):
        if "-c" in cmd:
            c_idx = cmd.index("-c")
            if c_idx > 0 and "python" in str(cmd[c_idx - 1]):
                compile(cmd[c_idx + 1], "<container-python-c>", "exec")
        return SimpleNamespace(
            returncode=0,
            stdout=json.dumps([{"Id": id_by_ref.get(cmd[3], img_ids["erp"])}]) if cmd[:3] == ["docker", "image", "inspect"] else "",
            stderr="",
        )

    monkeypatch.setattr(cli, "run", fake_run)

    def fake_refresh_apps(*, expect_customer_pack: bool):
        apps = ["bizhub_erp", "erpnext", "frappe"] + (["customer_pack"] if expect_customer_pack else [])
        (vols_dir / "sites/apps.txt").write_text("\n".join(apps) + "\n", encoding="utf-8")
        return apps

    monkeypatch.setattr(cli, "_refresh_and_verify_apps_txt", fake_refresh_apps)
    monkeypatch.setattr(cli, "provision", lambda cand, **kw: None)

    # 2A) Tier 1: Pre-freeze ephemeral_erp_stack rehearsal failure -> 0s downtime (freeze never called!).
    rehearsal_calls: list[bool] = []
    monkeypatch.setattr(
        cli,
        "_run_erpnext_bootstrap",
        lambda spec, **kw: {"schema": live_db["schema"], "pending_schema_sync": live_db["pending_sync"], "profile_pack": None},
    )
    monkeypatch.setattr(
        cli,
        "_rehearse_base_schema_update",
        lambda *a, **kw: rehearsal_calls.append(True) or (_ for _ in ()).throw(
            RuntimeError("ephemeral smoke_test_base_migration failed: LinkValidationError NonExistentDocType")
        ),
    )
    upd_args = SimpleNamespace(plan=plan_file, approve=next_plan["plan_hash"])
    with pytest.raises(RuntimeError, match="NonExistentDocType"):
        cli.update_instance(upd_args)
    assert rehearsal_calls == [True]
    assert freeze_calls == []
    assert cli.current_state()["status"] == "installed"
    assert not cli.UPDATE_FENCE.exists()

    # 2B) Tier 2: Closed-window bench migrate fails mid-DDL (mutating schema + site_config installed_apps)
    # -> deterministic restore from /var/lib/bizhub/update-snapshots/<id> while traffic was NEVER released!
    monkeypatch.setattr(cli, "_rehearse_base_schema_update", lambda *a, **kw: {"status": "ok"})

    def fake_restore_data(stage, state, *, disaster, window=None, restore_volumes=False, manual_quiesced=False):
        assert not disaster
        if manual_quiesced:
            assert restore_volumes is True
        else:
            assert window == cli.closed_window(state)
        restore_calls.append(Path(stage))
        live_db["schema"] = "schema-v1"
        live_db["se"] = [2, 2, "se-digest-1"]
        cfg = json.loads(site_cfg_path.read_text(encoding="utf-8"))
        cfg.pop("installed_apps", None)
        site_cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    monkeypatch.setattr(cli, "restore_data", fake_restore_data)
    monkeypatch.setattr(
        cli,
        "evidence",
        lambda st, decrypt=True, **kw: {
            "site": "erp.example.invalid",
            "currency": "CNY",
            "schema": live_db["schema"],
            "apps": ["bizhub_erp", "erpnext", "frappe"],
            "files": {},
            "coverage": {"tabItem": 111, "settings_digest": "s1"} if kw.get("whole_database") else {},
            "rows": {
                "File": [0, 0, "h0"],
                "Comment": [0, 0, "h1"],
                "Communication": list(live_db["comm"]),
                "GL Entry": [4, 4, "h2"],
                "Stock Ledger Entry": [2, 2, "h3"],
                "Stock Entry": list(live_db["se"]),
            },
        },
    )

    def fail_mid_migrate(spec, **kw):
        act = spec.get("action")
        if act == "pre_custom_apply_check":
            return {"schema": live_db["schema"], "pending_schema_sync": True, "profile_pack": None}
        if act == "business_projection_digest":
            if spec.get("baseline") is None:
                return {"site": "erp.example.invalid", "files": {}, "tables": {"Stock Entry": {"columns": ["name", "qty"], "stats": list(live_db["se_proj"])}}}
            return {"unchanged": live_db["se_proj"] == spec["baseline"]["tables"]["Stock Entry"]["stats"]}
        if act == "migrate_site_closed":
            assert cli.UPDATE_FENCE.is_file()
            assert json.loads(cli.UPDATE_FENCE.read_text(encoding="utf-8"))["traffic_released"] is False
            # Simulate partial DDL + new NULL column (projected baseline columns remain unchanged!) + installed_apps touch before crash
            live_db["schema"] = "schema-partial-broken"
            live_db["se"] = [2, 2, "se-digest-with-new-null-col"]
            cfg = json.loads(site_cfg_path.read_text(encoding="utf-8"))
            cfg["installed_apps"] = ["frappe", "erpnext", "bizhub_erp"]
            site_cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            raise RuntimeError("DDL patch crashed halfway")
        raise AssertionError(f"unexpected bootstrap action: {act}")

    live_db["se_proj"] = [2, 2, "se-proj-digest-1"]
    monkeypatch.setattr(cli, "_run_erpnext_bootstrap", fail_mid_migrate)
    with pytest.raises(RuntimeError, match="升级已中止并已确定性恢复至升级前快照") as exc_info:
        cli.update_instance(upd_args)
    assert str(exc_info.value.__cause__) == "DDL patch crashed halfway"
    assert len(restore_calls) == 1
    first_snap = restore_calls[0]
    assert first_snap.parent == cli.UPDATE_SNAPSHOTS and first_snap.is_dir()
    assert (first_snap.stat().st_mode & 0o777) == 0o700
    assert (cli.UPDATE_SNAPSHOTS.stat().st_mode & 0o777) == 0o700
    assert live_db["schema"] == "schema-v1"
    assert cli.current_state()["status"] == "installed" and cli.current_state()["plan_hash"] == prev_state["plan_hash"]
    assert not cli.UPDATE_FENCE.exists()

    # 2C) Snapshot retention keeps latest 2 COMPLETE verified snapshots and cleans incomplete/corrupt directories without evicting good ones.
    orphan = cli.UPDATE_SNAPSHOTS / "19990101T000000000000Z-orphan"
    orphan.mkdir(mode=0o700)
    corrupt_newer = cli.UPDATE_SNAPSHOTS / "29990101T000000000000Z-corrupt"
    corrupt_newer.mkdir(mode=0o700)
    (corrupt_newer / "manifest.json").write_text("{truncated", encoding="utf-8")
    for target_schema in ("schema-v2", "schema-v3"):
        current_ph = cli.current_state()["plan_hash"]
        cand_plan = {
            **next_plan,
            "instance": {
                **next_plan["instance"],
                "resource_limits": cli.resource_limits(1536 if target_schema == "schema-v2" else 2560, 512, 1000, 256),
            },
        }
        cand_plan["plan_hash"] = cli.plan_hash(cand_plan)
        assert cand_plan["plan_hash"] != current_ph
        plan_file.write_bytes(cli.canonical(cand_plan) + b"\n")

        def succeed_migrate(spec, _ts=target_schema, **kw):
            act = spec.get("action")
            if act == "pre_custom_apply_check":
                return {"schema": live_db["schema"], "pending_schema_sync": True, "profile_pack": None}
            if act == "business_projection_digest":
                if spec.get("baseline") is None:
                    return {"site": "erp.example.invalid", "files": {}, "tables": {"Stock Entry": {"columns": ["name", "qty"], "stats": list(live_db["se_proj"])}}}
                return {"unchanged": True}
            if act == "migrate_site_closed":
                live_db["schema"] = _ts
                return {"status": "migrated"}
            if act == "verify_closed_pre_traffic":
                return {"status": "ok", "schema": live_db["schema"], "installed_apps": ["frappe", "erpnext", "bizhub_erp"]}
            raise AssertionError(act)

        monkeypatch.setattr(cli, "_run_erpnext_bootstrap", succeed_migrate)
        res = cli.update_instance(SimpleNamespace(plan=plan_file, approve=cand_plan["plan_hash"]))
        assert res["status"] == "updated" and res["schema_migrated"] is True
        assert Path(res["snapshot_path"]).is_dir()
        assert not cli.UPDATE_FENCE.exists()

    retained = sorted(p for p in cli.UPDATE_SNAPSHOTS.iterdir())
    assert not orphan.exists()
    assert not corrupt_newer.exists()
    assert not first_snap.exists()
    assert len(retained) == 2
    assert all((p.stat().st_mode & 0o777) == 0o700 and cli._is_complete_snapshot_dir(p) for p in retained)

    # 2D) Tier 3: Once traffic has been released after a schema migration, rollback is strictly forbidden before freeze (0s downtime).
    freeze_calls.clear()
    settled_state = cli.current_state()
    assert settled_state["last_update_snapshot"]["traffic_released"] is True
    assert settled_state["rollback_point"]["schema_migrated"] is True
    with pytest.raises(RuntimeError, match="rollback refused without downtime"):
        cli.rollback_instance(SimpleNamespace(approve=f"rollback:{settled_state['plan_hash']}"))
    assert freeze_calls == []
    assert cli.current_state()["status"] == "installed"

    # 2E) If projected business row content mutates (even with identical row & submitted counts!) or maintenance is toggled,
    # automatic restore is refused -> site enters restricted state, and admin can explicitly recover via --in-place-update-snapshot.
    pre_fail_plan = {k: v for k, v in settled_state.items() if k in next_plan}
    pre_fail_plan_file = tmp_path / "pre-fail-plan.json"
    pre_fail_plan_file.write_bytes(cli.canonical(pre_fail_plan) + b"\n")

    fail_plan = {
        **next_plan,
        "instance": {**next_plan["instance"], "resource_limits": cli.resource_limits(3072, 512, 1000, 256)},
    }
    fail_plan["plan_hash"] = cli.plan_hash(fail_plan)
    plan_file.write_bytes(cli.canonical(fail_plan) + b"\n")

    def fail_with_row_content_mutation(spec, **kw):
        act = spec.get("action")
        if act == "pre_custom_apply_check":
            return {"schema": live_db["schema"], "pending_schema_sync": True, "profile_pack": None}
        if act == "business_projection_digest":
            if spec.get("baseline") is None:
                return {"site": "erp.example.invalid", "files": {}, "tables": {"Stock Entry": {"columns": ["name", "qty"], "stats": list(live_db["se_proj"])}}}
            return {"unchanged": live_db["se_proj"] == spec["baseline"]["tables"]["Stock Entry"]["stats"]}
        if act == "migrate_site_closed":
            # Keep exact same total count (2) & submitted count (2), but mutate projected business content digest!
            live_db["schema"] = "schema-v4-mutated"
            live_db["se_proj"] = [2, 2, "se-proj-digest-CONTENT-CHANGED"]
            raise RuntimeError("migration failed after business row content mutation")
        raise AssertionError(act)

    monkeypatch.setattr(cli, "_run_erpnext_bootstrap", fail_with_row_content_mutation)
    restore_calls.clear()
    with pytest.raises(RuntimeError, match="受限保护态") as restricted_exc:
        cli.update_instance(SimpleNamespace(plan=plan_file, approve=fail_plan["plan_hash"]))
    assert restore_calls == []
    restricted_state = cli.current_state()
    assert restricted_state["status"] == "restricted"
    assert "--in-place-update-snapshot" in str(restricted_exc.value)
    assert restricted_state["update_snapshot_path"] in str(restricted_exc.value)
    assert Path(restricted_state["update_snapshot_path"]).is_dir()

    # Admin explicitly approves in-place restore from the preserved persistent snapshot directory:
    snap_to_restore = restricted_state["update_snapshot_id"]
    restored_res = cli.restore_instance(
        SimpleNamespace(
            plan=pre_fail_plan_file,
            snapshot=snap_to_restore,
            rehearsal=False,
            in_place_update_snapshot=True,
            approve=f"restore-local:{pre_fail_plan['plan_hash']}:{snap_to_restore}",
        )
    )
    assert restored_res["status"] == "restored_in_place"
    assert len(restore_calls) == 1
    assert cli.current_state()["status"] == "installed"
    assert not cli.UPDATE_FENCE.exists()

    # 2F) Toggling maintenance(False) then maintenance(True) mid-migration permanently marks UPDATE_FENCE traffic_released=True
    # and _write_update_fence strictly refuses any attempt to overwrite traffic_released back to False.
    cli._write_update_fence({"operation": "op-x", "snapshot_id": "s1", "snapshot_path": "/tmp/s1", "traffic_released": False})
    site_cfg_path.write_text(json.dumps({"maintenance_mode": 1}), encoding="utf-8")
    cli.maintenance(cli.current_state(), False)
    cli.maintenance(cli.current_state(), True)
    assert json.loads(cli.UPDATE_FENCE.read_text(encoding="utf-8"))["traffic_released"] is True
    with pytest.raises(RuntimeError, match="write isolation or snapshot changed"):
        cli._write_update_fence({"operation": "op-x", "snapshot_id": "s1", "snapshot_path": "/tmp/s1", "traffic_released": False})
    with pytest.raises(RuntimeError, match="write isolation or snapshot changed"):
        cli._verify_unreleased_update_fence("op-x", "s1", Path("/tmp/s1"))
    cli._clear_update_fence()
    assert "tabItem Group" not in bootstrap.MIGRATE_MUTABLE_RAW_TABLES
    assert "tabCustomer Group" not in bootstrap.MIGRATE_MUTABLE_RAW_TABLES
    assert "Selling Settings" not in bootstrap.MIGRATE_MUTABLE_SINGLES
    assert bootstrap._normalize_sql_col_type("json") == "longtext"
    assert "is_virtual" in bootstrap.CUSTOM_FIELD_EXPORT_KEYS
