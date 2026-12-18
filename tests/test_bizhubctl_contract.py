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


def test_local_self_checks_never_use_a_host_proxy(monkeypatch):
    import http.server
    import threading

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            body = b'{"status": "ok"}'
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        for name in ("http_proxy", "HTTP_PROXY"):
            monkeypatch.setenv(name, "http://127.0.0.1:9")
        for name in ("no_proxy", "NO_PROXY"):
            monkeypatch.setenv(name, "10.0.0.0/8")
        cli = load_cli()
        url = f"http://127.0.0.1:{server.server_port}/api/health"
        assert cli.http_get_json(url, timeout=5) == (200, {"status": "ok"})
        assert cli.http_get_text(url, timeout=5) == (200, '{"status": "ok"}')
    finally:
        server.shutdown()


def test_sample_marker_scan_matches_whole_word_markers_only_as_words(monkeypatch):
    cli = load_cli()
    word = {"prefix": "qz", "length": 3, "sha256": hashlib.sha256(b"qzx").hexdigest(), "whole_word": True}
    monkeypatch.setattr(cli, "private_markers", lambda: {"materialA": word, "plain": {**word, "whole_word": False,
                                                                                   "sha256": hashlib.sha256(b"vyw").hexdigest(),
                                                                                   "prefix": "vy"}})
    for text in ("mailqzxbox", "fullQzx", "qzx9"):
        cli.sample_scan_markers(text, "sample")
    for text in ("QZX", "a qzx.", "x_qzx", "qzx货", "mailvywbox"):
        with pytest.raises(ValueError, match="private marker"):
            cli.sample_scan_markers(text, "sample")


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
    cli.validate_bind("private", "100.64.10.25", "")
    cli.validate_bind("private", "100.127.255.254", "")
    cli.validate_bind("private", "fd00::10", "")
    cli.validate_bind("domain", "127.0.0.1", "bizhub.example.com")
    for values in [
        ("loopback", "0.0.0.0", ""),
        ("loopback", "127.0.0.1", "bizhub.example.com"),
        ("private", "0.0.0.0", ""),
        ("private", "::", ""),
        ("private", "::1", ""),
        ("private", "8.8.8.8", ""),
        ("private", "100.128.0.1", ""),
        ("private", "2001:4860:4860::8888", ""),
        ("domain", "192.168.1.5", "bizhub.example.com"),
        ("cloudflare", "127.0.0.1", ""),
    ]:
        with pytest.raises(ValueError):
            cli.validate_bind(*values)


def test_resource_limits_are_bounded_and_convert_to_docker_values():
    cli = load_cli()
    parsed_defaults = cli.parser().parse_args([
        "plan", "--access", "private", "--bind-address", "100.80.1.5",
        "--profile-id", "ex", "--legal-name", "Ex", "--display-name", "Ex",
        "--brand-mark", "EX", "--timezone", "Asia/Shanghai", "--admin-username", "admin",
    ])
    assert parsed_defaults.memory_mib == 2048 and parsed_defaults.cpu_millicores == 2000
    limits = cli.resource_limits(1024, 512, 1000, 256)
    assert limits == {"memory_mib": 1024, "swap_mib": 512, "cpu_millicores": 1000, "pids_limit": 256}
    assert cli.expected_docker_resources({"resource_limits": limits}) == {
        "memory_bytes": 1024 * 1024 * 1024,
        "memory_swap_total_bytes": 1536 * 1024 * 1024,
        "nano_cpus": 1_000_000_000,
        "pids_limit": 256,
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
    assert "generic_limits" not in plan["instance"] and "runtime_limits" not in plan["instance"]
    # Plain HTTP private LAN / Tailscale mesh automatically disables Secure cookie to prevent silent login drops.
    priv_args = SimpleNamespace(**{**vars(args), "access": "private", "bind_address": "100.80.1.10", "hostname": "", "allow_http_private": False})
    priv_plan = cli.make_plan(priv_args)
    assert priv_plan["instance"]["cookie_secure"] is False
    # Coexisting workers (--worker channel_intake,generic_reader --cloud-duty agno_api).
    co_args = SimpleNamespace(**{**vars(priv_args), "worker": "channel_intake,generic_reader", "cloud_duty": "agno_api"})
    co_plan = cli.make_plan(co_args)
    assert co_plan["instance"]["worker"] == "channel_intake,cloud_duty_desk,generic_reader"
    assert co_plan["instance"]["cloud_duty"] == "agno_api"
    assert cli.worker_services(co_plan["instance"]) == ("generic-worker", "cloud-duty")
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
    assert default["bizhub-runtime"]["environment"]["ERPNEXT_READONLY_DB_URL"].startswith("mysql://bizhub_ai_ro:")
    assert "BIZHUB_GENERIC_LIMITS" not in default["bizhub-runtime"]["environment"]
    for track in ("agno_api",):
        plan["instance"]["cloud_duty"] = track
        plan["instance"]["worker"] = "cloud_duty_desk"
        services = render("--profile", "cloud-duty")
        worker, runtime = services["cloud-duty"], services["bizhub-runtime"]
        assert worker["image"] == runtime["image"]
        assert worker["command"] == ["python", "-m", "backend.worker_main", "--role", "cloud_duty_desk"]
        assert not worker.get("entrypoint")
        assert "ports" not in worker and "ports" not in services["db"]
        assert worker["read_only"] and worker["cap_drop"] == ["ALL"] and worker["user"] == "10001:10001"
        assert set(worker["networks"]) == {"bizhub_net", "duty_egress"}
        assert {v["source"] for v in worker["volumes"] if v["type"] == "volume"} == {"cloud-duty-sandbox", "cloud-duty-state", "runtime-data"}
        assert any(v["target"] == "/var/lib/bizhub-runtime/data/agent-team" and
                   v["volume"]["subpath"] == "data/agent-team" for v in worker["volumes"])
        assert {v["target"] for v in worker["volumes"] if v["type"] == "bind" and v["read_only"]} == {"/run/bizhub"}
        assert any(v["source"] == "cloud-duty-state" and v["read_only"] for v in runtime["volumes"])
        env = worker["environment"]
        assert env["BIZHUB_CLOUD_DUTY_DESK_ENABLED"] == "1" and env["BIZHUB_DUTY_DESK_TRACK"] == track
        assert env["BIZHUB_CLOUD_DUTY_INTERVAL_SECONDS"] == "120"
        assert env["BIZHUB_CLOUD_DUTY_WORKSPACE_DIR"] == "/tmp/bizhub-cloud-duty-sandbox"
        assert not any("ACP" in k for k in env)
        assert env["BIZHUB_CLOUD_DUTY_LEVEL2_AUTO_FIX_ENABLED"] == "0"
        assert env["DEEPSEEK_API_KEY"] == "synthetic"
        assert "ERPNEXT_API_TOKEN" not in env and "ERPNEXT_INGRESS_API_TOKEN" not in env
        assert env["ERPNEXT_READER_AGENT_API_TOKEN"] == "reader:synthetic"
        assert env["ERPNEXT_DUTY_TASK_USER"] == "bizhub-task@example.bizhub.local"
        assert env["ERPNEXT_DUTY_TASK_API_TOKEN"] == "task:synthetic"
        assert "BIZHUB_GENERIC_LIMITS" not in env
        assert not any("DB_URL" in k for k in env)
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
    state["instance"].update(cloud_duty="agno_api", worker="channel_intake,cloud_duty_desk,generic_reader")
    cfg = cli.read_env_file(cli.ETC / "secrets.env")
    cfg["WECOM_INTAKE_ENABLED"] = "1"
    cli.write_secure(cli.ETC / "secrets.env", cli.format_env_file(cfg))
    cli.check_worker_support(state)
    cli.write_compose_env(state)
    cli.start_worker(state["instance"])
    assert calls[0] == ["verify_worker_access"]
    assert any("--profile" in c and "generic-worker" in c for c in calls)
    assert any("--profile" in c and "cloud-duty" in c for c in calls)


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
    instance = {"resource_limits": {"memory_mib": 2048, "swap_mib": 512, "cpu_millicores": 2000, "pids_limit": 256}}
    good = {"State": {"Pid": 1234}, "HostConfig": {"Memory": 2048 * 1024**2, "MemorySwap": 2560 * 1024**2, "NanoCpus": 2_000_000_000, "PidsLimit": 256}}
    bad = {"State": {"Pid": 1234}, "HostConfig": {"Memory": 1024 * 1024**2, "MemorySwap": 1536 * 1024**2, "NanoCpus": 1_000_000_000, "PidsLimit": 256}}
    monkeypatch.setattr(cli, "inspect_container", lambda _name=cli.RUNTIME_CONTAINER: good)
    assert cli.container_resource_status(instance)["status"] == "ok"
    monkeypatch.setattr(cli, "inspect_container", lambda _name=cli.RUNTIME_CONTAINER: bad)
    assert cli.container_resource_status(instance)["status"] == "drift"
    with pytest.raises(RuntimeError, match="differ from the approved plan"):
        cli.require_container_resources(instance)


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


def test_single_worker_profile_credentials_limits_and_legacy_refusal(duty_site, monkeypatch):
    cli, plan = duty_site
    config = cli.read_env_file(cli.ETC / "secrets.env")
    config["WECOM_INTAKE_ENABLED"] = "1"
    cli.write_secure(cli.ETC / "secrets.env", cli.format_env_file(config))
    monkeypatch.setenv("WECHAT_GROUPS", "unapproved")
    for role in ("all", "health,collector", "duty_board_service", "off,generic_reader"):
        with pytest.raises(ValueError):
            cli.worker_role({"worker": role})
    # generic_reader works with domestic model key and NO WECHAT_GROUPS required.
    no_wx = {k: v for k, v in config.items() if k != "WECHAT_GROUPS"}
    assert cli.group_digest("channel_intake,generic_reader", no_wx) is None
    for role in ("collector", "generic_reader", "channel_intake,generic_reader", "health", "cloud_duty_desk"):
        plan["instance"].update(worker=role, groups_sha256=cli.group_digest(role, config),
                                cloud_duty="agno_api" if "cloud_duty_desk" in role else "off")
        service = cli.worker_services(plan["instance"])[0]
        cli.write_compose_env(plan)
        services = json.loads(cli.run(cli.compose_cmd("--profile", service, "config", "--format", "json")).stdout)["services"]
        assert ("generic-worker" in services) != ("cloud-duty" in services)
        assert services[service]["command"] == ["python", "-m", "backend.worker_main", "--role", role]
        env = services[service]["environment"]
        assert env["BIZHUB_RUNTIME_PROFILE_ID"] == "generic" and env["BIZHUB_RUN_BACKGROUND_LOOPS"] == "0"
        assert "BIZHUB_GENERIC_LIMITS" not in env
        if any(r in ("channel_intake", "collector", "generic_reader") for r in role.split(",")):
            assert env["ERPNEXT_INGRESS_USER"] == "bizhub-ingress@example.bizhub.local"
            assert env["ERPNEXT_INGRESS_API_TOKEN"] == "ingress:synthetic"
            assert env["ERPNEXT_DUTY_TASK_USER"] == "bizhub-task@example.bizhub.local"
            assert env["ERPNEXT_DUTY_TASK_API_TOKEN"] == "task:synthetic"
            assert not env.get("ERPNEXT_API_TOKEN")
            assert bool(env.get("ERPNEXT_READER_AGENT_API_TOKEN")) == ("generic_reader" in role)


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
    public = cli.PUBLIC_REPOSITORY + "/.github/workflows/generic-images.yml@refs/"
    locks = {k: digest for k in ("generic.lock.json", "package-lock.json")}
    for change in (dict(source_sha="b" * 40), dict(github_run_attempt=0), dict(workflow_ref="unverified"),
                   dict(installer_min="v0.9.1-preview.1"), dict(workers=["health"]), dict(images=images[1:]),
                   dict(images=[dict(images[0], config_id="sha256:" + "a" * 64), *images[1:]]),
                   dict(workflow_ref=cli.PUBLIC_REPOSITORY + "/.github/workflows/erpnext-image.yml@refs/heads/main"),
                   dict(workflow_ref=public + "heads/dev"), dict(workflow_ref=public + "tags/latest"),
                   dict(workflow_ref="example/core/.github/workflows/generic-images.yml@refs/heads/main"),
                   dict(workflow_ref=None), dict(lock_digests=locks),
                   dict(lock_digests={**locks, **dict.fromkeys(cli.RUNTIME_LOCK_NAMES, digest)})):
        with pytest.raises(ValueError):
            cli.validate_manifest({**data, **change})
    # Both the reviewed legacy builder and this repository's public image workflow are accepted.
    for change in (dict(), dict(workflow_ref=public + "heads/main"), dict(workflow_ref=public + "tags/v0.10.0"),
                   dict(workflow_ref=public + "tags/v1.0.0-preview.2"),
                   dict(lock_digests={**locks, "requirements-runtime.lock": digest})):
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


def test_upgrade_preserves_paused_duty_status(duty_site, tmp_path, monkeypatch):
    cli, plan = duty_site
    monkeypatch.setattr(cli, "volume", lambda name: tmp_path / name)
    for name in cli.RUNTIME_VOLUMES:
        (tmp_path / name / "data/agent-team").mkdir(parents=True)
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
    web = SimpleNamespace(
        init_request=lambda req: None,
        validate_auth=lambda: None,
        sync_database=lambda: None,
        application=lambda env, start: (200, {"passthrough": env["request"].path}),
    )

    class FakeApiResp:
        def __init__(self, payload):
            self._payload = payload

        def __call__(self, env, start):
            return (200, self._payload)

    frappe = SimpleNamespace(
        app=web,
        api=SimpleNamespace(handle=lambda req: FakeApiResp({"handled": req.path, "method": req.method})),
        session=SimpleNamespace(user="bizhub-readonly@test"),
        local=SimpleNamespace(site="test", db=SimpleNamespace(rollback=lambda: None)),
        db=SimpleNamespace(rollback=lambda: None),
        get_doc=lambda *a: user,
        get_list=lambda *a, **kw: visible,
        PermissionError=PermissionError,
        as_json=json.dumps,
        destroy=lambda: None,
    )
    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", web)
    wrappers = SimpleNamespace(Request=lambda env: env["request"], Response=lambda body, status=200, **kw:
                               lambda env, start: (status, json.loads(body)))
    monkeypatch.setitem(sys.modules, "werkzeug.wrappers", wrappers)

    class Args(dict):
        cmd = None

        def lists(self):
            return [(key, [value]) for key, value in self.items()]

    def call(method, verb="GET", doctype="Company", mcp_payload=None, raw_path=None, **params):
        frappe.form_dict = Args(doctype=doctype, **params)
        path = raw_path or ("/api/method/frappe.client." + method)
        if method == "mcp":
            path = "/api/v2/mcp"
        payload = mcp_payload if mcp_payload is not None else {"method": "tools/call", "params": {"name": "update_document"}}
        req = SimpleNamespace(
            method=verb,
            path=path,
            get_data=lambda: b"",
            args=frappe.form_dict,
            get_json=lambda silent=False: payload,
        )
        return access.ledger({"HTTP_AUTHORIZATION": "test", "request": req}, None)

    return access, frappe, call, visible


def test_readonly_ledger_delegates_reads_reports_and_private_files_to_native_frappe(service_ledger):
    access, frappe, call, _ = service_ledger
    # Full native reads, arbitrary DocTypes/fields/page sizes, query_report.run, and /private/files/ pass through.
    assert call("get_list", "GET", doctype="Warehouse", fields='["name","company"]', limit_page_length="50")[0] == 200
    assert call("get_list", "POST", doctype="Report", fields=["name", "module"], limit_page_length=50)[0] == 200
    assert call("run", "POST", raw_path="/api/method/frappe.desk.query_report.run")[0] == 200
    assert call("file", "GET", raw_path="/private/files/invoice-001.pdf") == (200, {"passthrough": "/private/files/invoice-001.pdf"})
    assert call(
        "mcp", "POST",
        mcp_payload={"method": "tools/call", "params": {"name": "call_method", "arguments": {"method": "frappe.desk.query_report.run"}}},
    )[0] == 200
    for method in ("skills/list", "skills/get", "resources/list", "resources/read", "resources/directory/read"):
        assert call("mcp", "POST", mcp_payload={"method": method, "params": {"uri": "skill://bizhub_erp/x"}})[0] == 200
    # Mutations and non-read RPCs remain blocked 403.
    for verb in ("PUT", "DELETE", "PATCH"):
        assert call("doc", verb, raw_path="/api/resource/Stock%20Entry/SE-001")[0] == 403
    assert call("comment", "POST", raw_path="/api/resource/Comment")[0] == 403
    for method in ("insert", "set_value", "delete", "save", "mcp"):
        assert call(method, "POST")[0] == 403
    assert call(
        "mcp", "POST",
        mcp_payload={"method": "tools/call", "params": {"name": "call_method", "arguments": {"method": "frappe.client.delete"}}},
    )[0] == 403
    for method in ("resources/write", "skills/create", "prompts/get"):
        assert call("mcp", "POST", mcp_payload={"method": method})[0] == 403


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
        {"enabledBlocks": "hr"},
        {"enabledBlocks": []},
        {"enabledBlocks": ["hr", "hr"]},
        {"enabledBlocks": ["Sales Block"]},
        {"enabledBlocks": [1]},
        {"scanDirectSubmit": "yes"},
        {"scanDirectSubmit": 1},
    ):
        with pytest.raises(ValueError):
            cli.validate_profile_pack(bad)
    blocks = {"enabledBlocks": ["sales_settlement", "hr", "platform.operations"], "scanDirectSubmit": False}
    assert cli.validate_profile_pack(blocks) == blocks
    assert cli.validate_profile_pack({"enabledBlocks": None, "scanDirectSubmit": None}, allow_null_patch=True)
    assert not bootstrap.hr_block_enabled(valid) and not bootstrap.hr_block_enabled({"enabledBlocks": ["sales_settlement"]})
    assert bootstrap.hr_block_enabled(blocks)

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
        get_installed_apps=lambda: ["frappe", "erpnext", "bizhub_erp"],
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
        assert updated_pack["status"] == "updated" and updated_pack["hr_app_installed"] is False
        # Turning the hr block on installs the bundled HR app once; an image without it is refused before any write.
        benches = []
        monkeypatch.setattr(bootstrap, "run_bench", lambda args, **kw: benches.append(args))
        with pytest.raises(RuntimeError, match="hrms"):
            bootstrap.update_profile_pack({"site": "example.local", "patch": {"enabledBlocks": ["hr"]}})
        assert "enabledBlocks" not in json.loads(site_cfg.read_text())["bizhub_profile_pack"] and benches == []
        (sites / "apps.txt").write_text("frappe\nerpnext\nhrms\nbizhub_erp\n")
        hr_pack = bootstrap.update_profile_pack({"site": "example.local", "patch": {"enabledBlocks": ["hr"],
                                                                                   "scanDirectSubmit": True}})
        assert hr_pack["hr_app_installed"] is True
        assert benches == [["bench", "--site", "example.local", "install-app", "hrms"]]
        assert bootstrap.update_profile_pack({"site": "example.local", "patch": {"enabledBlocks": None}})["hr_app_installed"] is False
    finally:
        os.chdir(ROOT)
    written_cfg = json.loads(site_cfg.read_text())
    assert written_cfg["bizhub_profile_pack"]["customGlossary"] == "增量更新术语"
    assert written_cfg["bizhub_profile_pack"]["scanDirectSubmit"] is True and "enabledBlocks" not in written_cfg["bizhub_profile_pack"]
    assert written_cfg["bizhub_profile_pack"]["customFormFields"] == valid["customFormFields"]
    assert "bizhub_ai_window" not in written_cfg
    assert "bizhub_live_books" not in written_cfg


def test_manage_ai_access_issues_and_revokes_native_keys_on_standard_accounts(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import erpnext_bootstrap as bootstrap

    sites = tmp_path / "sites"
    (sites / "example.local").mkdir(parents=True)
    (sites / "example.local/site_config.json").write_text(json.dumps({"db_name": "db_example"}), encoding="utf-8")
    monkeypatch.setattr(bootstrap, "SITES_DIR", sites)

    users = {
        "Administrator": SimpleNamespace(enabled=1, api_key=None, password="keep-admin-login"),
        "staff@example.local": SimpleNamespace(enabled=1, api_key=None, password="keep-staff-login"),
        "disabled@example.local": SimpleNamespace(enabled=0, api_key=None),
    }
    secrets_store: dict[tuple[str, str], str] = {}

    fake_frappe = SimpleNamespace(
        init=lambda site=None, **kw: None,
        connect=lambda: None,
        destroy=lambda: None,
        set_user=lambda u: None,
        clear_cache=lambda **kw: None,
        get_doc=lambda dt, name: users[name],
        db=SimpleNamespace(
            exists=lambda dt, name=None: dt == "User" and name in users,
            get_value=lambda dt, name, field=None: getattr(users[name], field, None),
            set_value=lambda dt, name, field, val, **kw: setattr(users[name], field, val),
            commit=lambda: None,
        ),
    )

    def fake_generate_keys(user):
        users[user].api_key = f"key_{user.split('@')[0]}"
        sec = f"sec_{user.split('@')[0]}"
        secrets_store[(user, "api_secret")] = sec
        return {"api_secret": sec}

    monkeypatch.setitem(sys.modules, "frappe", fake_frappe)
    monkeypatch.setitem(sys.modules, "frappe.core", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype.user", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype.user.user", SimpleNamespace(generate_keys=fake_generate_keys))
    monkeypatch.setitem(sys.modules, "frappe.utils", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.utils.password", SimpleNamespace(
        get_decrypted_password=lambda dt, name, fieldname="password", raise_exception=True: secrets_store.get((name, fieldname)),
        remove_encrypted_password=lambda dt, name, fieldname="password": secrets_store.pop((name, fieldname), None),
    ))
    try:
        issued = bootstrap.manage_ai_access({"action": "ai_access_issue", "site": "example.local"})
        assert issued == {"status": "ok", "user": "Administrator", "ai_api_token": "key_Administrator:sec_Administrator"}
        assert users["Administrator"].password == "keep-admin-login"

        staff_issued = bootstrap.manage_ai_access({"action": "ai_access_issue", "site": "example.local", "user": "staff"})
        assert staff_issued["user"] == "staff@example.local" and staff_issued["ai_api_token"] == "key_staff:sec_staff"
        assert users["staff@example.local"].password == "keep-staff-login"

        status = bootstrap.manage_ai_access({"action": "ai_access_status", "site": "example.local", "user": "staff"})
        assert status == {"status": "ok", "user": "staff@example.local", "account_present": True, "has_api_key": True}

        revoked = bootstrap.manage_ai_access({"action": "ai_access_revoke", "site": "example.local", "user": "staff"})
        assert revoked == {"status": "revoked", "user": "staff@example.local"}
        assert users["staff@example.local"].api_key is None
        assert bootstrap.manage_ai_access({"action": "ai_access_status", "site": "example.local", "user": "staff"})["has_api_key"] is False

        for forbidden in ("Guest", "bizhub-readonly", "bizhub-task@example.local", "bizhub-gateway"):
            with pytest.raises(ValueError, match="reserved identity"):
                bootstrap.manage_ai_access({"action": "ai_access_issue", "site": "example.local", "user": forbidden})
        with pytest.raises(RuntimeError, match="disabled"):
            bootstrap.manage_ai_access({"action": "ai_access_issue", "site": "example.local", "user": "disabled@example.local"})
    finally:
        os.chdir(ROOT)


def test_five_state_site_stage_and_native_account_passthrough(monkeypatch, tmp_path):
    monkeypatch.syspath_prepend(str(ROOT / "deploy"))
    import service_access as access

    status_dir = tmp_path / "status"
    status_dir.mkdir()
    access_file = status_dir / "access.json"
    backup_file = status_dir / "backup.json"

    orig_path = access.Path
    monkeypatch.setattr(
        access,
        "Path",
        lambda p="": orig_path(str(p).replace("/run/bizhub", str(status_dir))) if str(p).startswith("/run/bizhub") else orig_path(p),
    )

    # Missing status files -> fail closed to an unknown stage (never new_install).
    assert access.public_backup_status()["site_stage"] == "unknown"

    # 1) new_install: nothing opens before the explicit business approval.
    access_file.write_text(json.dumps({"expires": 0, "ever_live": False, "synthetic": True, "authority_epoch": 1}))
    backup_file.write_text(json.dumps({"status": "unverified", "recovery_point": None}))
    assert access.public_backup_status()["site_stage"] == "new_install"
    assert access.has_access() is False and access.service_open() is False

    # 2) an offsite backup alone does not open business; drills are no longer a stage.
    now_iso = "2099-01-01T00:00:00+00:00"
    backup_file.write_text(json.dumps({"status": "ok", "recovery_point": now_iso, "rehearsal": False, "offsite_verified": False}))
    assert access.public_backup_status()["site_stage"] == "new_install"

    # 3) recovered_paused: a paused disaster-recovery target also keeps intake and duty closed.
    backup_file.write_text(json.dumps({"status": "recovered_paused", "recovery_point": now_iso}))
    access_file.write_text(json.dumps({"expires": 0}))
    assert access.public_backup_status()["site_stage"] == "recovered_paused" and access.service_open() is False

    # 4) live, inside the 72h new-site grace: no offsite backup yet and still no alert.
    t = access.time.time()
    iso = lambda ts: access.datetime.fromtimestamp(ts, tz=access.datetime.fromisoformat(now_iso).tzinfo).isoformat()
    access_file.write_text(json.dumps({"expires": 253402300799, "ever_live": True, "authority_epoch": 1}))
    backup_file.write_text(json.dumps({"status": "unverified", "business_open": True, "grace_until": iso(t + 3600),
                                       "local_backup": {"status": "ok", "last_ok_at": iso(t - 600)}}))
    grace_status = access.public_backup_status()
    assert grace_status["site_stage"] == "live" and grace_status["in_grace"] is True and grace_status["alerts"] == []
    assert grace_status["local_backup"]["status"] == "ok" and grace_status["offsite_backup"]["status"] == "not_configured"
    assert grace_status["restore_drill"]["status"] == "never" and grace_status["status"] == "unverified"

    # 5) live with fresh local + offsite backups and a recorded drill: three facts shown separately, no alert.
    backup_file.write_text(json.dumps({
        "status": "ok", "recovery_point": iso(t - 3600), "rehearsal": False, "offsite_verified": True,
        "grace_until": iso(t - 1), "local_backup": {"status": "ok", "last_ok_at": iso(t - 3600)},
        "offsite_backup": {"status": "ok", "last_ok_at": iso(t - 3600)},
        "restore_drill": {"status": "verified", "at": iso(t - 7200), "mode": "same_host_isolated"}}))
    live_status = access.public_backup_status()
    assert live_status["site_stage"] == "live" and live_status["offsite_verified"] is True and live_status["backup_overdue"] is False
    assert live_status["restore_drill"]["status"] == "verified" and live_status["status"] == "ok"

    # 6) offsite silent for 72h after grace: red banner (status failed) and alert text, but writes stay open.
    backup_file.write_text(json.dumps({
        "status": "ok", "recovery_point": iso(t - 260000), "rehearsal": False, "offsite_verified": True,
        "grace_until": iso(t - 1), "local_backup": {"status": "ok", "last_ok_at": iso(t - 3600)},
        "offsite_backup": {"status": "failed", "last_ok_at": iso(t - 260000)}}))
    overdue = access.public_backup_status()
    assert overdue["site_stage"] == "live" and overdue["status"] == "failed" and overdue["backup_overdue"] is True
    assert overdue["alerts"] == ["offsite_backup_overdue"] and "记账照常可用" in overdue["alert_message"]
    assert overdue["offsite_verified"] is False and access.has_access() is True and access.service_open() is True

    # 7) a legacy live record whose old 72h lease ran out: intake and duty stay open even before the
    #    upgrade republishes it, and the read-only degrade no longer exists.
    access_file.write_text(json.dumps({"expires": 100.0, "ever_live": True, "authority_epoch": 1}))
    assert access.service_open() is True
    assert "read_only_degraded" not in overdue and not hasattr(access, "has_readonly_grace")
    access_file.write_text(json.dumps({"expires": 253402300799, "ever_live": True, "authority_epoch": 1}))

    monkeypatch.setenv("ERPNEXT_COMPANY", "Example")
    users = {
        "owner@test": SimpleNamespace(enabled=1, api_key=None, roles=[SimpleNamespace(role="BizHub 所有者"), SimpleNamespace(role="System Manager")]),
        "staff@test": SimpleNamespace(enabled=1, api_key="k_staff", roles=[SimpleNamespace(role="BizHub 销售录单")]),
        "bizhub-readonly@test": SimpleNamespace(enabled=1, api_key="k_ro", roles=[SimpleNamespace(role="BizHub 只读查询")]),
    }

    class FakeResp:
        def __init__(self, payload_obj):
            self.status_code = 200
            self._payload = payload_obj

        def __call__(self, env, start):
            return (200, self._payload)

    def handle_api(req):
        body = req.get_json(silent=True) or {}
        return FakeResp({"handled": req.path, "method": req.method, "user": frappe.session.user, "rpc": body.get("method")})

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
        cache=SimpleNamespace(get_value=lambda k: None, set_value=lambda *a, **kw: None),
        db=SimpleNamespace(
            get_value=lambda dt, name, field=None: getattr(users[name], field, None) if dt == "User" else None,
            rollback=lambda: None,
        ),
        get_doc=lambda dt, name: users[name],
        PermissionError=PermissionError,
        as_json=json.dumps,
        destroy=lambda: None,
    )

    def fake_generate_keys(user):
        users[user].api_key = "native_key"
        return {"api_secret": "native_secret"}

    monkeypatch.setitem(sys.modules, "frappe", frappe)
    monkeypatch.setitem(sys.modules, "frappe.app", web)
    monkeypatch.setitem(sys.modules, "frappe.core", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype.user", SimpleNamespace())
    monkeypatch.setitem(sys.modules, "frappe.core.doctype.user.user", SimpleNamespace(generate_keys=fake_generate_keys))
    monkeypatch.setitem(
        sys.modules,
        "werkzeug.wrappers",
        SimpleNamespace(
            Request=lambda env: env["request"],
            Response=lambda body, status=200, **kw: (lambda env, start: (status, json.loads(body))),
        ),
    )

    class Args(dict):
        cmd = None

    def invoke(path, *, method="POST", user="owner@test", auth=False, csrf="csrf-ok", body=None, form=None):
        frappe.session.user = user
        frappe.form_dict = Args(**(form or {}))
        req = SimpleNamespace(
            method=method, path=path,
            headers={"X-Frappe-CSRF-Token": csrf} if csrf else {},
            get_json=lambda silent=False: body,
        )
        env = {"request": req}
        req.environ = env
        if auth:
            env["HTTP_AUTHORIZATION"] = "token k1:s1"
        if csrf:
            env["HTTP_X_FRAPPE_CSRF_TOKEN"] = csrf
        return access.ledger(env, None)

    # Cookie session for reserved service user must always fail closed, whereas human accounts pass through once business is open.
    access_file.write_text(json.dumps({"expires": 253402300799, "ever_live": True, "authority_epoch": 1}))
    with pytest.raises(PermissionError):
        invoke("/api/resource/Item", method="POST", user="bizhub-readonly@test", auth=False, csrf="")
    assert invoke("/api/resource/Item", method="POST", user="owner@test", auth=False, csrf="") == (999, "passthrough")

    # Sample mode (no real lease): native MCP & write APIs fail closed 403; synthetic read-only GET passes.
    access_file.write_text(json.dumps({"expires": 0, "ever_live": False, "synthetic": True, "authority_epoch": 1}))
    assert invoke("/api/method/bizhub_ai_access")[0] == 403
    assert invoke("/api/v2/mcp", user="owner@test", auth=True, csrf="", body={"method": "tools/list"})[0] == 403
    assert invoke("/api/v2/document/Item", method="POST", user="owner@test", auth=True, csrf="")[0] == 403
    assert invoke("/api/resource/Stock%20Ledger%20Entry", method="GET", user="owner@test", auth=True, csrf="")[0] == 200

    # Business opened by explicit approval: browser owner can issue native key; admin and staff tokens pass straight through to Frappe native permissions.
    access_file.write_text(json.dumps({"expires": 253402300799, "ever_live": True, "authority_epoch": 1}))
    assert invoke("/api/method/bizhub_ai_access", auth=True)[0] == 403
    assert invoke("/api/method/bizhub_ai_access", csrf="wrong")[0] == 403
    assert invoke("/api/method/bizhub_ai_access", user="staff@test")[0] == 403
    key_code, key_body = invoke("/api/method/bizhub_ai_access")
    assert key_code == 200 and key_body["message"]["ai_token"] == "native_key:native_secret"

    for actor in ("owner@test", "staff@test"):
        mcp_code, mcp_body = invoke("/api/v2/mcp", user=actor, auth=True, csrf="", body={"method": "tools/call"})
        assert mcp_code == 200 and mcp_body["user"] == actor
        assert invoke("/api/v2/document/Item", method="POST", user=actor, auth=True, csrf="")[0] == 200
        assert invoke("/api/method/upload_file", method="POST", user=actor, auth=True, csrf="")[0] == 200
    assert invoke("/private/files/errored.csv", method="GET", user="owner@test", auth=True, csrf="") == (999, "passthrough")

    # A maintenance freeze is the only thing that closes an opened site; the read-only lease degrade is gone.
    access_file.write_text(json.dumps({"expires": 0, "ever_live": True, "frozen": True, "authority_epoch": 1}))
    assert invoke("/api/v2/document/Item", method="POST", user="owner@test", auth=True, csrf="")[0] == 403
    assert access.service_open() is False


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
        cli.publish("access", {"expires": 0, "ever_live": False, "frozen": True, "authority_epoch": 1})
        cli.write_state({**state, "status": "maintenance_interrupted", "reason": "maintenance in progress", "operation": "op-123"})
        cli.maintenance(state, True, allow_already=state.get("status") in cli.INTERRUPTED_STATUSES)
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

    # 2B) Tier 2: Closed-window bench migrate fails mid-DDL (mutating schema + site_config installed_apps)
    # -> deterministic restore from /var/lib/bizhub/update-snapshots/<id> while traffic was NEVER released!
    monkeypatch.setattr(cli, "_rehearse_base_schema_update", lambda *a, **kw: {"status": "ok"})

    def fake_restore_data(stage, state, *, disaster, window=None):
        assert not disaster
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
        if act == "migrate_site_closed":
            live_db["schema"] = "schema-partial-broken"
            live_db["se"] = [2, 2, "se-digest-with-new-null-col"]
            cfg = json.loads(site_cfg_path.read_text(encoding="utf-8"))
            cfg["installed_apps"] = ["frappe", "erpnext", "bizhub_erp"]
            site_cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
            raise RuntimeError("DDL patch crashed halfway")
        raise AssertionError(f"unexpected bootstrap action: {act}")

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

    # 2E) If runtime volume state drifts during closed migration, automatic restore is refused -> site enters restricted state preserving snapshot path.
    fail_plan = {
        **next_plan,
        "instance": {**next_plan["instance"], "resource_limits": cli.resource_limits(3072, 512, 1000, 256)},
    }
    fail_plan["plan_hash"] = cli.plan_hash(fail_plan)
    plan_file.write_bytes(cli.canonical(fail_plan) + b"\n")

    def fail_with_runtime_drift(spec, **kw):
        act = spec.get("action")
        if act == "pre_custom_apply_check":
            return {"schema": live_db["schema"], "pending_schema_sync": True, "profile_pack": None}
        if act == "migrate_site_closed":
            (vols_dir / "runtime-data/watermarks.json").write_text('{"drifted": true}', encoding="utf-8")
            raise RuntimeError("migration failed after runtime state drift")
        raise AssertionError(act)

    monkeypatch.setattr(cli, "_run_erpnext_bootstrap", fail_with_runtime_drift)
    restore_calls.clear()
    with pytest.raises(RuntimeError, match="受限保护态") as restricted_exc:
        cli.update_instance(SimpleNamespace(plan=plan_file, approve=fail_plan["plan_hash"]))
    assert restore_calls == []
    interrupted_state = cli.current_state()
    assert interrupted_state["status"] == "maintenance_interrupted"
    assert interrupted_state["update_snapshot_path"] in str(restricted_exc.value)
    assert Path(interrupted_state["update_snapshot_path"]).is_dir()
    # Self-healing check (R5): restart_instance accepts maintenance_interrupted and resets status to installed after health verification.
    assert cli.installed_or_interrupted()["status"] == "maintenance_interrupted"
    cli.restart_instance(SimpleNamespace(promote_recovery=False, accept_drill=None, approve=interrupted_state["plan_hash"]))
    assert cli.current_state()["status"] == "installed"
    assert "is_virtual" in bootstrap.CUSTOM_FIELD_EXPORT_KEYS
    # R4 dynamic business table discovery + Y1 cost report role isolation + R6 restic custom port checks.
    phys = [("tabSales Invoice",), ("tabSales Invoice Item",), ("tabCustom Schedule",), ("tabUser",), ("tabSalary Slip",), ("tabOAuth Bearer Token",), ("__Auth",)]
    dts = [("Sales Invoice", "Accounts"), ("Sales Invoice Item", "Accounts"), ("Custom Schedule", "Customer Pack"), ("User", "Core"), ("Salary Slip", "Payroll"), ("OAuth Bearer Token", "Integrations")]
    cur = SimpleNamespace(q="", execute=lambda sql, p=(): setattr(cur, "q", sql), fetchall=lambda: phys if "information_schema.TABLES" in cur.q else dts)
    assert bootstrap.discover_readonly_sql_tables(cur, "test_db") == ("tabCustom Schedule", "tabSales Invoice", "tabSales Invoice Item")
    bootstrap.validate_custom_report_cost_roles("Owner Margin", [{"fieldname": "gross_profit"}, {"fieldname": "valuation_rate"}], ["System Manager", "Accounts Manager", "BizHub 所有者"])
    with pytest.raises(RuntimeError, match="non-finance/entry roles"):
        bootstrap.validate_custom_report_cost_roles("Leaked Margin", [{"fieldname": "gross_profit"}], ["System Manager", "Sales User"])
    assert cli._parse_remote_restic_host("sftp://backup@nas.example.com:2222//vol1/bizhub") == "nas.example.com"
    assert cli._parse_remote_restic_host("rest:https://backup.example.com:8443/repo") == "backup.example.com"
    assert cli._parse_remote_restic_host("rclone:remote_s3:bizhub-backups") == ""
