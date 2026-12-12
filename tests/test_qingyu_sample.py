from __future__ import annotations

import hashlib
import importlib.machinery
import importlib.util
import json
import shutil
import struct
import subprocess
import sys
import zlib
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples/qingyu-trading"


def load_cli():
    loader = importlib.machinery.SourceFileLoader("bizhubctl_sample_module", str(ROOT / "bizhubctl"))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def cli():
    return load_cli()


@pytest.fixture(scope="module")
def verified(cli):
    return cli.verify_sample_pack(PACK)


def copy_pack(tmp_path: Path) -> Path:
    target = tmp_path / "pack"
    shutil.copytree(PACK, target)
    return target


def rewrite(pack: Path, relative: str, content: bytes) -> None:
    """Change one pack file and re-pin its manifest entry, so only content checks can reject it."""
    (pack / relative).write_bytes(content)
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    for entry in manifest["files"]:
        if entry["path"] == relative:
            entry["sha256"] = hashlib.sha256(content).hexdigest()
            entry["bytes"] = len(content)
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


def edit_manifest(pack: Path, change) -> None:
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    change(manifest)
    (pack / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")


# ------------------------------------------------------------------ block A
def test_pack_replays_thirty_days_against_hand_calculated_controls(verified):
    report, pack, month = verified
    assert report["status"] == "verified"
    assert report["days_checked"] == 30
    assert report["second_pass"] == "zero_change"
    controls = report["controls"]
    assert controls["bank"] == "10161.00" and controls["wechat"] == "0.00" and controls["alipay"] == "113.00"
    assert controls["funds_total"] == "10274.00" and controls["funds_increase"] == "274.00"
    assert controls["receivable"] == "39.00" and controls["payable"] == "400.00"
    assert controls["sales_tax_invoices_net"] == "678.00" and controls["purchase_tax_invoices"] == "904.00"
    assert controls["unallocated_tax_invoices"] == "0.00"
    assert controls["stock_value"] == "960.00"
    assert (controls["sales_net"], controls["cost_of_sales"], controls["gross_profit"]) == ("600.00", "240.00", "360.00")
    assert (controls["office_expense"], controls["bank_charges"], controls["net_result"]) == ("60.00", "1.00", "299.00")
    assert controls["assets_side"] == controls["liabilities_equity_side"] == "11377.00"
    assert controls["cash_bridge"] == "274.00"
    final = month["final"]
    assert (final["account_transactions"], final["open_reviews"], final["open_attention"]) == (10, 2, 1)
    assert [step["amount"] for step in report["customer_trace"]["steps"]] == [
        "904.00", "-226.00", "-300.00", "-226.00", "-113.00"]
    assert report["variant_partial_receipt"] == {"events": 5, "final_qty_a": 25, "blocked": 1}


def test_expected_controls_are_independent_and_cover_every_day(cli):
    daily = json.loads((PACK / "expected/daily.json").read_text(encoding="utf-8"))
    assert daily["method"].startswith("hand_calculated")
    assert [row[0] for row in daily["rows"]] == list(range(1, 31))
    period = json.loads((PACK / "expected/period-end.json").read_text(encoding="utf-8"))
    for name, control in period["controls"].items():
        cli.sample_terms(control, name)
    events = [json.loads(line) for line in (PACK / "events/events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert sorted({event["day"] for event in events}) == list(range(1, 31))
    variant = (PACK / "variants/partial-receipt-25/events.jsonl").read_text(encoding="utf-8")
    assert "PO-QYV-0001" in variant and "PO-QYV-0001" not in (PACK / "events/events.jsonl").read_text(encoding="utf-8")


def test_manifest_pins_every_file_and_marks_synthetic(verified):
    _, pack, _ = verified
    manifest = pack["manifest"]
    assert manifest["synthetic"] is True and manifest["label"] == "虚构样本，不可报销"
    assert manifest["anchors"]["timezone"] == "Asia/Shanghai" and manifest["anchors"]["currency"] == "CNY"
    assert {entry["path"] for entry in manifest["files"]} == {
        path.relative_to(PACK).as_posix() for path in PACK.rglob("*") if path.is_file() and path.name != "manifest.json"}
    suffixes = {Path(entry["path"]).suffix for entry in manifest["files"]}
    assert {".jpg", ".png", ".pdf", ".xml", ".ofd", ".xlsx", ".csv", ".wav", ".eml"} <= suffixes


def test_bad_row_opening_copy_resumes_without_doubling(cli, verified):
    _, pack, _ = verified
    ledger = cli.SampleLedger(pack)
    ledger.import_masters()
    ledger.import_opening_base()
    assert ledger.import_opening_invoices("opening/opening-invoices-bad-row.csv") == (1, 1, 0)
    assert ledger.import_opening_invoices("opening/opening-invoices.csv") == (1, 0, 1)
    assert ledger.import_opening_invoices("opening/opening-invoices.csv") == (0, 0, 2)
    assert (ledger.bal("receivable"), -ledger.bal("payable"), ledger.bal("temporary_opening")) == (500, 300, 0)


@pytest.mark.parametrize("relative, content, reason", [
    ("events/events.jsonl", None, "executable expression"),
    ("masters/customer.csv", "Customer Name,Customer Type,Customer Group,Territory,Default Currency\n"
     "=cmd|' /C calc'!A0,Company,g,t,CNY\n", "formula"),
    ("evidence/d06-invoice-in.xml", '<?xml version="1.0"?><!DOCTYPE x [<!ENTITY e "boom">]><x>&e;</x>',
     "XML entity"),
    ("evidence/d25-daily-report.txt", "联系 13912345678\n", "mobile phone"),
    ("evidence/d25-daily-report.txt", "税号 91310000MA1FL0AB2C\n", "tax identification"),
    ("evidence/d25-daily-report.txt", "邮件 someone@example.com\n", "deliverable email"),
    ("evidence/d25-daily-report.txt", "见 https://example.com/x\n", "external URL"),
])
def test_content_with_payloads_or_real_contacts_is_rejected(cli, tmp_path, relative, content, reason):
    pack = copy_pack(tmp_path)
    if content is None:
        lines = (pack / relative).read_text(encoding="utf-8").splitlines()
        event = json.loads(lines[4])
        event["facts"]["party"] = "{{ __import__('os').system('id') }}"
        lines[4] = json.dumps(event, ensure_ascii=False)
        content = "\n".join(lines) + "\n"
    rewrite(pack, relative, content.encode())
    with pytest.raises(ValueError, match=reason):
        cli.load_sample_pack(pack)


def test_active_pdf_is_rejected(cli, tmp_path):
    pack = copy_pack(tmp_path)
    raw = (pack / "evidence/d13-settlement.pdf").read_bytes().replace(b"/Type /Catalog", b"/Type /Catalog /OpenAction 9 0 R")
    rewrite(pack, "evidence/d13-settlement.pdf", raw)
    with pytest.raises(ValueError, match="active or opaque"):
        cli.load_sample_pack(pack)


def test_unpinned_extra_symlinked_or_changed_files_are_rejected(cli, tmp_path):
    pack = copy_pack(tmp_path)
    with (pack / "evidence/d12-signoff.jpg").open("ab") as handle:
        handle.write(b"x")
    with pytest.raises(ValueError, match="SHA-256"):
        cli.load_sample_pack(pack)
    pack = copy_pack(tmp_path / "b")
    (pack / "evidence/extra.png").write_bytes(b"\x89PNG")
    with pytest.raises(ValueError, match="differ from manifest"):
        cli.load_sample_pack(pack)
    pack = copy_pack(tmp_path / "c")
    (pack / "evidence/d25-daily-report.txt").unlink()
    (pack / "evidence/d25-daily-report.txt").symlink_to("/etc/hosts")
    with pytest.raises(ValueError, match="symlink"):
        cli.load_sample_pack(pack)


@pytest.mark.parametrize("change, reason", [
    (lambda m: m.update(run_on_load="python -c 1"), "allowed schema"),
    (lambda m: m.update(content_seed="https://example.com/seed"), "external URL"),
    (lambda m: m.update(synthetic=False), "synthetic"),
    (lambda m: m["files"][0].update(path="../escape.csv"), "path is invalid"),
    (lambda m: m["files"][0].update(hook="x"), "fields are invalid"),
])
def test_manifest_with_illegal_fields_is_rejected(cli, tmp_path, change, reason):
    pack = copy_pack(tmp_path)
    edit_manifest(pack, change)
    with pytest.raises(ValueError, match=reason):
        cli.load_sample_pack(pack)


def test_replay_rejects_controls_that_do_not_match(cli, tmp_path):
    pack = copy_pack(tmp_path)
    daily = json.loads((pack / "expected/daily.json").read_text(encoding="utf-8"))
    daily["rows"][16][1] = "9997.00"  # day 17 bank
    rewrite(pack, "expected/daily.json", json.dumps(daily, ensure_ascii=False).encode())
    with pytest.raises(ValueError, match="day 17 differs"):
        cli.verify_sample_pack(pack)
    pack = copy_pack(tmp_path / "b")
    period = json.loads((pack / "expected/period-end.json").read_text(encoding="utf-8"))
    period["controls"]["cash_bridge"]["terms"][-1] = "-25.00"
    rewrite(pack, "expected/period-end.json", json.dumps(period, ensure_ascii=False).encode())
    with pytest.raises(ValueError, match="cash_bridge does not add up"):
        cli.verify_sample_pack(pack)


def test_replay_blocks_double_receipt_and_changed_resend(cli, tmp_path):
    pack = copy_pack(tmp_path)
    lines = (pack / "variants/partial-receipt-25/events.jsonl").read_text(encoding="utf-8").splitlines()
    second = json.loads(lines[3])
    second["facts"]["lines"][0]["qty"] = 6
    lines[3] = json.dumps(second, ensure_ascii=False)
    rewrite(pack, "variants/partial-receipt-25/events.jsonl", ("\n".join(lines) + "\n").encode())
    with pytest.raises(ValueError, match="exceeds the order"):
        cli.verify_sample_pack(pack)
    loaded = cli.load_sample_pack(PACK)
    ledger = cli.SampleLedger(loaded)
    events = cli.sample_events(loaded, "events/events.jsonl")
    for event in events[:6]:
        ledger.apply(event)
    changed = json.loads(json.dumps(events[5]))
    changed["facts"]["lines"][0]["qty"] = 21
    with pytest.raises(ValueError, match="different content"):
        ledger.apply(changed)


# ------------------------------------------------------------------ block B
def init_args(tmp_path: Path, **overrides) -> Namespace:
    values = {"pack": PACK, "sample_root": str(tmp_path / "sample"), "port": 18080, "output": None,
              "approve": None, "volume": None, "module": None, "channel": None, "merge_company": None,
              "secrets_from": None}
    values.update(overrides)
    return Namespace(**values)


def test_sample_plan_uses_only_pinned_images_and_fresh_isolation(cli, tmp_path):
    result = cli.sample_init(init_args(tmp_path))
    plan = result["plan"]
    assert result["status"] == "planned" and plan["plan_hash"] == cli.plan_hash(plan)
    assert plan["images"] == cli.PINNED_IMAGES and plan["image_bundles"] == cli.IMAGE_BUNDLES
    assert plan["compose_project"] == cli.sample_project_name((tmp_path / "sample").resolve())
    assert plan["compose_project"] != cli.COMPOSE_PROJECT
    assert (plan["worker"], plan["cloud_duty"], plan["channels"], plan["modules"]) == ("off", "off", [], [])
    assert plan["access"]["bind_address"] == "127.0.0.1"
    assert plan["company"]["legal_name"] == "青屿样板商贸（QY）"
    assert not (tmp_path / "sample").exists()


@pytest.mark.parametrize("override, reason", [
    ({"volume": ["customer_db:/var/lib/mysql"]}, "data volumes"),
    ({"module": ["private_customer_app"]}, "private modules"),
    ({"merge_company": "existing company"}, "existing company"),
    ({"secrets_from": "/etc/bizhub/secrets.env"}, "secrets"),
    ({"channel": ["wecom"]}, "real channels"),
    ({"channel": ["none", "feishu"]}, "real channels"),
    ({"channel": ["dingtalk"]}, "real channels"),
    ({"channel": ["email"]}, "real channels"),
    ({"sample_root": "relative/sample"}, "absolute"),
    ({"sample_root": "/"}, "active installation root"),
    ({"sample_root": "/etc"}, "system or installation"),
])
def test_sample_init_hard_rejects_unsafe_requests(cli, tmp_path, override, reason):
    with pytest.raises(RuntimeError, match=reason):
        cli.sample_init(init_args(tmp_path, **override))


def test_sample_init_rejects_existing_sites_and_foreign_directories(cli, tmp_path):
    occupied = tmp_path / "occupied"
    (occupied / "etc/bizhub").mkdir(parents=True)
    (occupied / "etc/bizhub/secrets.env").write_text("SECRET_KEY=copied\n")
    with pytest.raises(RuntimeError, match="non-sample project"):
        cli.sample_init(init_args(tmp_path, sample_root=str(occupied)))
    site = tmp_path / "site"
    (site / "var/lib/bizhub").mkdir(parents=True)
    project = cli.sample_project_name(site.resolve())
    (site / cli.SAMPLE_MARKER).write_text(json.dumps({"synthetic": True, "compose_project": project}))
    (site / "var/lib/bizhub/install-state.json").write_text(json.dumps(
        {"mode": "production", "company_profile": {"profile_id": "real-company"}}))
    with pytest.raises(RuntimeError, match="existing non-sample"):
        cli.sample_init(init_args(tmp_path, sample_root=str(site)))
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    (foreign / cli.SAMPLE_MARKER).write_text(json.dumps({"synthetic": True, "compose_project": "bizhub"}))
    with pytest.raises(RuntimeError, match="does not belong"):
        cli.sample_init(init_args(tmp_path, sample_root=str(foreign)))


def test_sample_init_rejects_root_inside_installation(cli, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "DATA", tmp_path / "var/lib/bizhub")
    with pytest.raises(RuntimeError, match="inside an installation"):
        cli.sample_init(init_args(tmp_path, sample_root=str(tmp_path / "var/lib/bizhub/sample")))


def test_sample_init_rejects_tampered_pack(cli, tmp_path):
    pack = copy_pack(tmp_path)
    with (pack / "events/events.jsonl").open("ab") as handle:
        handle.write(b'{"day": 30}\n')
    with pytest.raises(ValueError, match="SHA-256"):
        cli.sample_init(init_args(tmp_path, pack=pack))


def test_sample_apply_requires_matching_hash_root_and_disposable_host(cli, tmp_path, monkeypatch):
    planned = cli.sample_init(init_args(tmp_path))["plan_hash"]
    with pytest.raises(RuntimeError, match="approval did not match"):
        cli.sample_init(init_args(tmp_path, approve="0" * 64))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 1000)
    with pytest.raises(RuntimeError, match="root required"):
        cli.sample_init(init_args(tmp_path, approve=planned))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "run", lambda command, **_: SimpleNamespace(
        stdout="bizhub-db\nbizhub-runtime\n" if command[1] == "ps" else "", returncode=0))
    with pytest.raises(RuntimeError, match="disposable host"):
        cli.sample_init(init_args(tmp_path, approve=planned))
    assert not (tmp_path / "sample").exists()


@pytest.mark.parametrize("prepare", [None, "update", "restore"])
def test_sample_apply_delegates_to_isolated_install_with_scrubbed_env(cli, tmp_path, monkeypatch, prepare):
    root = (tmp_path / "sample").resolve()
    original = cli.sample_init(init_args(tmp_path))
    project = original["plan"]["compose_project"]
    marker_path = root / cli.SAMPLE_MARKER
    instance = dict(compose_project=project, worker="off", cloud_duty="off", access="loopback",
                    bind_address="127.0.0.1", port=18080)
    profile = dict(profile_id="qingyu-sample", **original["plan"]["company"])
    state = dict(mode="sample", status="installed", synthetic=True, plan_hash="a" * 64, instance=instance,
                 company_profile=profile, images=cli.PINNED_IMAGES, deployment=cli.deployment_id(ROOT / "deploy"))
    if prepare == "update":
        (root / "var/lib/bizhub").mkdir(parents=True)
        marker_path.write_text(json.dumps(dict(synthetic=True, compose_project=project, port=18080,
            inner_plan_hash=state["plan_hash"], pack_manifest_sha256=original["plan"]["pack"]["manifest_sha256"])))
        path = root / "var/lib/bizhub/install-state.json"
        path.write_text(json.dumps(state))
        with pytest.raises(RuntimeError, match="different program"):
            cli.sample_init(init_args(tmp_path, prepare=prepare))
        state["deployment"] = "0" * 64
        path.write_text(json.dumps(state))
    planned = cli.sample_init(init_args(tmp_path, prepare=prepare))
    stat = Path.stat
    monkeypatch.setattr(Path, "stat", lambda p, **kw: SimpleNamespace(st_uid=0, st_mode=stat(p).st_mode)
                        if p in (root, marker_path) else stat(p, **kw))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "sample_host_collisions", lambda project: [])
    monkeypatch.setattr(cli, "write_secure", lambda path, content: path.write_bytes(content))
    monkeypatch.setenv("DEEPSEEK_API_KEY", "host-secret")
    monkeypatch.setenv("WECHAT_GROUPS", "real-group")
    calls = []

    def fake_run(command, env=None, **kwargs):
        calls.append((command, env))
        if command[2] == "plan":
            output = Path(command[command.index("--output") + 1])
            inner = {"images": cli.PINNED_IMAGES, "company_profile": profile,
                     "target": {"fingerprint": cli.target_fingerprint()}, "instance": instance,
                     "administrator": {"username": "sample-operator"}, "plan_hash": "f" * 64}
            output.write_text(json.dumps(inner))
            return SimpleNamespace(stdout=json.dumps({"plan": {"plan_hash": "f" * 64}}))
        assert kwargs.get("stdout") == subprocess.PIPE and "stdin" not in kwargs
        return SimpleNamespace(stdout=json.dumps({"status": "installed"}))

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    result = cli.sample_init(init_args(tmp_path, prepare=prepare, approve=planned["plan_hash"]))
    if prepare:
        assert len(calls) == 1 and calls[0][0][2] == "plan" and result["status"] == "sample_prepared"
        inner = json.loads(Path(result["inner_plan"]).read_text())
        monkeypatch.setattr(cli, "ROOT", root)
        monkeypatch.setattr(cli, "installed", lambda: state)
        assert cli.isolated_sample_identity(inner, operation=prepare)
        for operation in ("install", "disaster"):
            with pytest.raises(RuntimeError):
                cli.isolated_sample_identity(inner, operation=operation)
        with pytest.raises(RuntimeError):
            cli.isolated_sample_identity({**inner, "plan_hash": "b" * 64}, operation=prepare)
        if prepare == "update":
            assert json.loads(marker_path.read_text())["inner_plan_hash"] == state["plan_hash"]
            state["mode"] = "live"
            with pytest.raises(RuntimeError, match="update source"):
                cli.isolated_sample_identity(inner, operation=prepare)
        else:
            assert not (root / "var/lib/bizhub").exists()
        return
    assert result["status"] == "sample_installed" and result["inner_plan_hash"] == "f" * 64
    assert result["inner_status"] == "installed"
    plan_command, plan_env = calls[0]
    assert plan_command[2:4] == ["plan", "--access"] and "--worker" in plan_command
    assert plan_command[plan_command.index("--worker") + 1] == "off"
    assert plan_command[plan_command.index("--profile-id") + 1] == "qingyu-sample"
    assert set(plan_env) <= {"PATH", "LANG", "BIZHUBCTL_ROOT", "BIZHUB_ALLOW_UNRELEASED_COMMIT"}
    assert plan_env["BIZHUBCTL_ROOT"] == str((tmp_path / "sample").resolve())
    assert calls[1][0][2:3] == ["install"] and calls[1][1] == plan_env
    marker = json.loads((tmp_path / "sample" / cli.SAMPLE_MARKER).read_text())
    assert marker["synthetic"] is True and marker["compose_project"] == planned["plan"]["compose_project"]
    assert marker["inner_plan_hash"] == "f" * 64
    assert planned["plan"]["target_fingerprint"] == cli.target_fingerprint()


def test_sample_apply_refuses_inner_plan_that_escapes_isolation(cli, tmp_path, monkeypatch):
    planned = cli.sample_init(init_args(tmp_path))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli, "sample_host_collisions", lambda project: [])
    monkeypatch.setattr(cli, "write_secure", lambda path, content: path.write_bytes(content))

    def fake_run(command, env=None, **kwargs):
        if command[2] == "install":
            raise AssertionError("install must not run")
        output = Path(command[command.index("--output") + 1])
        output.write_text(json.dumps({"images": cli.PINNED_IMAGES, "instance": {
            "compose_project": "bizhub", "worker": "off", "cloud_duty": "off"}}))
        return SimpleNamespace(stdout=json.dumps({"plan": {"plan_hash": "e" * 64}}))

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    with pytest.raises(RuntimeError, match="escaped"):
        cli.sample_init(init_args(tmp_path, approve=planned["plan_hash"]))


def test_cli_refuses_real_channel_with_failed_status(tmp_path):
    result = subprocess.run(
        [sys.executable, str(ROOT / "bizhubctl"), "sample", "init", "--pack", str(PACK),
         "--sample-root", str(tmp_path / "s"), "--channel", "wecom"], capture_output=True, text=True)
    assert result.returncode == 2
    assert json.loads(result.stdout)["status"] == "failed" and "real channels" in result.stdout


# ------------------------------------------------------------------ block C
def test_export_is_whitelisted_small_and_traces_the_39(cli, tmp_path):
    output = tmp_path / "try"
    result = cli.export_try_bundle(Namespace(pack=PACK, output=output))
    assert result["status"] == "exported"
    assert result["data_gzip_bytes"] <= 250 * 1024 and result["first_screen_gzip_bytes"] <= 350 * 1024
    data = json.loads((output / "try-data.json").read_text(encoding="utf-8"))
    assert data["badge"] == "样板回放" and data["trace"]["title"] == "看这 39 元怎么来的"
    assert [step["amount"] for step in data["trace"]["steps"]] == ["904.00", "-226.00", "-300.00", "-226.00", "-113.00"]
    assert data["trace"]["result"] == "39.00"
    by_id = {step["id"]: step for step in data["trace"]["steps"]}
    distinct = {item["step"]: item["label"] for item in data["distinguish"]}
    assert by_id["s2"]["amount"] == by_id["s4"]["amount"] == "-226.00"
    assert "退货" in distinct["s2"] and "微信" in distinct["s4"]
    assert by_id["s5"]["image"] is None and by_id["s5"]["missing_image_reason"]
    assert len(data["review_sample"]["options"]) == 2 and "只影响本页" in data["review_sample"]["effect"]
    assert {n["value"] for n in data["numbers"]} == {"10274.00", "39.00", "400.00", "960.00", "600.00"}
    for image in data["images"]:
        raw = (output / image["file"]).read_bytes()
        assert cli.image_metadata_free(raw)
        assert b"Exif" not in raw and b"tEXt" not in raw and b"qingyu-sample" not in raw
    text = (output / "try-data.json").read_text(encoding="utf-8")
    assert "<" not in text and "http" not in text


def test_export_refuses_non_empty_output(cli, tmp_path):
    (tmp_path / "keep.txt").write_text("x")
    with pytest.raises(RuntimeError, match="new or empty"):
        cli.export_try_bundle(Namespace(pack=PACK, output=tmp_path))


def valid_bundle(cli, verified):
    report, pack, month = verified
    data, _ = cli.build_try_bundle(report, pack, month)
    return json.loads(json.dumps(data))


@pytest.mark.parametrize("mutate, reason", [
    (lambda d: d.update(debug="x"), "unknown or missing"),
    (lambda d: d.update(session="abc"), "forbidden field"),
    (lambda d: d["trace"]["steps"][0].update(tool_calls=[]), "forbidden field"),
    (lambda d: d["replies"][0].update(text="打开 https://example.com 看看"), "external URL"),
    (lambda d: d["replies"][0].update(text="<script>alert(1)</script>"), "markup"),
    (lambda d: d["replies"][0].update(text="&lt;b&gt;粗体"), "markup"),
    (lambda d: d["trace"]["steps"][0].update(image="img-real-photo"), "unknown image"),
    (lambda d: d["trace"]["steps"][0].update(amount="905.00"), "does not add up"),
    (lambda d: d["images"][0].update(file="https://example.com/a.jpg"), "external URL"),
    (lambda d: d["images"][0].update(file="../../etc/passwd.png"), "image entry"),
])
def test_bundle_validator_rejects_unknown_fields_links_markup_and_drift(cli, verified, mutate, reason):
    data = valid_bundle(cli, verified)
    mutate(data)
    with pytest.raises(ValueError, match=reason):
        cli.validate_try_bundle(data)


def test_bundle_dir_rejects_scripts_metadata_and_oversize(cli, tmp_path, monkeypatch):
    output = tmp_path / "try"
    cli.export_try_bundle(Namespace(pack=PACK, output=output))
    (output / "index.html").write_text("<script></script>")
    with pytest.raises(ValueError, match="unlisted file"):
        cli.validate_try_bundle_dir(output)
    (output / "index.html").unlink()
    image = next((output / "images").glob("*.png"))
    chunks = cli.png_chunks(image.read_bytes())
    tagged = b"\x89PNG\r\n\x1a\n" + b"".join(
        struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        for kind, data in [chunks[0], (b"tEXt", b"Comment\x00extra"), *chunks[1:]])
    original = image.read_bytes()
    image.write_bytes(tagged)
    with pytest.raises(ValueError, match="metadata"):
        cli.validate_try_bundle_dir(output)
    image.write_bytes(original)
    monkeypatch.setattr(cli, "TRY_DATA_GZIP_LIMIT", 100)
    with pytest.raises(ValueError, match="budget"):
        cli.validate_try_bundle_dir(output)


def test_export_only_uses_public_synthetic_images(cli, verified):
    report, pack, month = verified
    entries = {path: dict(entry) for path, entry in pack["entries"].items()}
    entries["evidence/d17-bank-receipt.png"]["public_image"] = False
    with pytest.raises(ValueError, match="not a public synthetic sample image"):
        cli.build_try_bundle(report, {**pack, "entries": entries}, month)


def test_metadata_stripping_removes_exif_and_text_chunks(cli):
    jpeg = (PACK / "evidence/d12-signoff.jpg").read_bytes()
    png = (PACK / "evidence/d17-bank-receipt.png").read_bytes()
    assert not cli.image_metadata_free(jpeg) and not cli.image_metadata_free(png)
    for raw in (jpeg, png):
        stripped = cli.strip_image_metadata(raw)
        assert cli.image_metadata_free(stripped)
        assert cli.image_size(stripped) == cli.image_size(raw)


# ------------------------------------------------------- review regressions
def test_forged_marker_with_preseeded_secrets_is_rejected(cli, tmp_path):
    root = tmp_path / "forged"
    (root / "etc/bizhub").mkdir(parents=True)
    (root / "etc/bizhub/secrets.env").write_text("SECRET_KEY=copied\n")
    project = cli.sample_project_name(root.resolve())
    (root / cli.SAMPLE_MARKER).write_text(json.dumps({"synthetic": True, "compose_project": project}))
    with pytest.raises(RuntimeError, match="unfinished site"):
        cli.sample_init(init_args(tmp_path, sample_root=str(root)))


def test_completed_sample_is_recognized_and_not_reinstalled(cli, tmp_path, monkeypatch):
    root = tmp_path / "done"
    (root / "var/lib/bizhub").mkdir(parents=True)
    project = cli.sample_project_name(root.resolve())
    manifest_sha = hashlib.sha256((PACK / "manifest.json").read_bytes()).hexdigest()
    marker = {"synthetic": True, "compose_project": project, "inner_plan_hash": "a" * 64,
              "pack_manifest_sha256": manifest_sha}
    (root / cli.SAMPLE_MARKER).write_text(json.dumps(marker))
    (root / "var/lib/bizhub/install-state.json").write_text(json.dumps({
        "mode": "sample", "status": "installed", "plan_hash": "a" * 64,
        "company_profile": {"profile_id": "qingyu-sample"}, "instance": {"compose_project": project}}))
    planned = cli.sample_init(init_args(tmp_path, sample_root=str(root)))
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setattr(cli.subprocess, "run", lambda *a, **k: pytest.fail("must not reinstall"))
    with pytest.raises(RuntimeError, match="different approved plan"):
        cli.sample_init(init_args(tmp_path, sample_root=str(root), approve=planned["plan_hash"]))
    (root / cli.SAMPLE_MARKER).write_text(json.dumps({**marker, "plan_hash": planned["plan_hash"]}))
    result = cli.sample_init(init_args(tmp_path, sample_root=str(root), approve=planned["plan_hash"]))
    assert result["status"] == "sample_already_installed"


def test_leftover_sample_volumes_and_docker_errors_block_apply(cli, monkeypatch):
    monkeypatch.setattr(cli, "run", lambda command, **_: SimpleNamespace(
        stdout="bizhub-abc123abc123_db-data\n" if command[1] == "volume" else "", returncode=0))
    assert cli.sample_host_collisions("bizhub-abc123abc123") == ["bizhub-abc123abc123_db-data"]
    monkeypatch.setattr(cli, "run", lambda command, **_: SimpleNamespace(stdout="", returncode=1))
    with pytest.raises(RuntimeError, match="cannot list Docker"):
        cli.sample_host_collisions("bizhub-abc123abc123")


def test_unpinned_but_self_consistent_pack_cannot_be_installed_or_exported(cli, tmp_path):
    pack = copy_pack(tmp_path)
    raw = (pack / "evidence/d17-bank-receipt.png").read_bytes()
    rewrite(pack, "evidence/d17-bank-receipt.png", cli.strip_image_metadata(raw))
    report, _, _ = cli.verify_sample_pack(pack)
    assert report["pinned_by_release_checksums"] is False
    with pytest.raises(ValueError, match="pinned in install/CHECKSUMS"):
        cli.export_try_bundle(Namespace(pack=pack, output=tmp_path / "try"))
    with pytest.raises(ValueError, match="pinned in install/CHECKSUMS"):
        cli.sample_init(init_args(tmp_path, pack=pack))


def test_spreadsheet_formula_or_external_link_is_rejected(cli, tmp_path):
    pack = copy_pack(tmp_path)
    import io
    import zipfile
    source = zipfile.ZipFile(PACK / "evidence/d11-customer-order.xlsx")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "xl/worksheets/sheet1.xml":
                data = data.replace(b'<c r="C2"><v>8</v></c>', b'<c r="C2"><f>SUM(1,2)</f><v>3</v></c>')
                assert b"<f>" in data
            target.writestr(info, data)
    rewrite(pack, "evidence/d11-customer-order.xlsx", buffer.getvalue())
    with pytest.raises(ValueError, match="non-static structures|formula or external link"):
        cli.load_sample_pack(pack)


def test_jpeg_metadata_after_the_scan_is_found_and_stripped(cli):
    raw = (PACK / "evidence/d12-signoff.jpg").read_bytes()
    comment = b"\xff\xfe\x00\x0chidden-tag"
    smuggled = raw[:-2] + comment + b"\xff\xd9"
    assert not cli.image_metadata_free(cli.strip_image_metadata(raw)[:-2] + comment + b"\xff\xd9")
    stripped = cli.strip_image_metadata(smuggled)
    assert cli.image_metadata_free(stripped) and b"hidden-tag" not in stripped
    with pytest.raises(ValueError, match="trailing data"):
        cli.jpeg_segments(raw + b"junk")


def test_multi_line_receipt_cannot_exceed_one_order_line(cli, verified):
    _, pack, _ = verified
    ledger = cli.SampleLedger(pack)
    ledger.import_masters()
    ledger.on_purchase_order({}, {"doc": "PO-T", "party": "样板配件厂",
                                  "lines": [{"item": "A", "qty": 5, "rate": "30.00"}]})
    with pytest.raises(ValueError, match="exceeds the order"):
        ledger.on_purchase_receipt({}, {"doc": "PR-T", "against": "PO-T", "warehouse": "原料仓",
                                        "lines": [{"item": "A", "qty": 3, "rate": "30.00"},
                                                  {"item": "A", "qty": 3, "rate": "30.00"}]})


def test_variant_missing_the_blocked_step_fails(cli, tmp_path):
    pack = copy_pack(tmp_path)
    lines = (pack / "variants/partial-receipt-25/events.jsonl").read_text(encoding="utf-8").splitlines()[:-1]
    rewrite(pack, "variants/partial-receipt-25/events.jsonl", ("\n".join(lines) + "\n").encode())
    with pytest.raises(ValueError, match="expected step list"):
        cli.verify_sample_pack(pack)


def test_remote_docker_daemon_and_writable_empty_root_are_refused(cli, tmp_path, monkeypatch):
    planned = cli.sample_init(init_args(tmp_path))["plan_hash"]
    monkeypatch.setattr(cli.os, "geteuid", lambda: 0)
    monkeypatch.setenv("DOCKER_HOST", "tcp://10.0.0.9:2375")
    with pytest.raises(RuntimeError, match="local default Docker"):
        cli.sample_init(init_args(tmp_path, approve=planned))
    monkeypatch.delenv("DOCKER_HOST")
    (tmp_path / "sample").mkdir(mode=0o777)
    (tmp_path / "sample").chmod(0o777)
    monkeypatch.setattr(cli, "sample_host_collisions", lambda project: pytest.fail("must refuse first"))
    with pytest.raises(RuntimeError, match="root-owned"):
        cli.sample_init(init_args(tmp_path, approve=planned))


def test_jpeg_fill_bytes_cannot_hide_metadata(cli):
    raw = cli.strip_image_metadata((PACK / "evidence/d12-signoff.jpg").read_bytes())
    smuggled = raw[:2] + b"\xff" + b"\xff\xfe\x00\x0chidden-tag" + raw[2:]
    assert not cli.image_metadata_free(smuggled)
    assert b"hidden-tag" not in cli.strip_image_metadata(smuggled)
    with pytest.raises(ValueError, match="unsupported JPEG marker"):
        cli.jpeg_segments(raw[:2] + b"\xff\x02\x00\x02" + raw[2:])


def test_spreadsheet_with_defined_names_or_validation_is_rejected(cli, tmp_path):
    import io
    import zipfile
    pack = copy_pack(tmp_path)
    source = zipfile.ZipFile(PACK / "evidence/d11-customer-order.xlsx")
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as target:
        for info in source.infolist():
            data = source.read(info)
            if info.filename == "xl/workbook.xml":
                data = data.replace(b"</sheets>", b'</sheets><definedNames><definedName name="x">1+1</definedName>'
                                                  b"</definedNames>")
            target.writestr(info, data)
    rewrite(pack, "evidence/d11-customer-order.xlsx", buffer.getvalue())
    with pytest.raises(ValueError, match="non-static structures"):
        cli.load_sample_pack(pack)
