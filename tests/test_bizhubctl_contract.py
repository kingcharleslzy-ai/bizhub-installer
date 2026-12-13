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
