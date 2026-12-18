#!/usr/bin/env python3
"""End-to-end clean Ubuntu 24.04 rehearsal for BizHub ERPNext + Generic BOS installer."""

from __future__ import annotations

import argparse
import base64
import csv
import re
import tempfile
import time
from contextlib import contextmanager
from unittest.mock import patch
from importlib.machinery import SourceFileLoader
from importlib.util import module_from_spec, spec_from_loader
import hashlib
import http.cookiejar
import json
import os
import pty
import secrets
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import HTTPCookieProcessor, Request, build_opener


PRIVATE_MARKER_KEYS = ("repository", "domain", "profile", "materialA", "materialB", "nameB", "provider")


def load_private_markers(repo: Path) -> dict:
    return json.loads((repo / "desktop/test/support/private-markers.json").read_text(encoding="utf-8"))


def assert_zero_private_terms(repo: Path, label: str, text: str) -> None:
    markers = load_private_markers(repo)
    lowered = text.casefold()
    for key in PRIVATE_MARKER_KEYS:
        marker = markers.get(key)
        if not marker:
            continue
        end = marker["length"]
        offset = lowered.find(marker["prefix"])
        while offset >= 0:
            candidate = lowered[offset:offset + end]
            # Same rule as the other scanners: a whole_word marker only counts when no ASCII letter or digit touches it.
            touching = lowered[offset - 1:offset] + lowered[offset + end:offset + end + 1]
            if hashlib.sha256(candidate.encode("utf-8")).hexdigest() == marker["sha256"] and not (
                    marker.get("whole_word") and any(ch.isascii() and ch.isalnum() for ch in touching)):
                raise AssertionError(f"{label} leaked private marker {key!r}")
            offset = lowered.find(marker["prefix"], offset + 1)


def run(command: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    proc = subprocess.run(command, cwd=cwd, check=False, text=True, capture_output=True, env=env)
    if proc.returncode != 0:
        stdout_preview = proc.stdout if len(proc.stdout) <= 4000 else f"{proc.stdout[:1500]}\n...<truncated>...\n{proc.stdout[-2500:]}"
        raise RuntimeError(
            f"command {command!r} failed with exit {proc.returncode}\n"
            f"--- stdout ---\n{stdout_preview}\n"
            f"--- stderr ---\n{proc.stderr[-2000:]}"
        )
    return proc


def install_with_tty(repo: Path, plan: Path, plan_hash: str, password: str) -> str:
    pid, descriptor = pty.fork()
    if pid == 0:
        os.chdir(repo)
        os.execv(
            str(repo / "bizhubctl"),
            [str(repo / "bizhubctl"), "install", "--plan", str(plan), "--approve", plan_hash],
        )
    output = bytearray()
    sent_first = False
    sent_second = False
    while True:
        try:
            chunk = os.read(descriptor, 4096)
        except OSError:
            break
        if not chunk:
            break
        output.extend(chunk)
        rendered = output.decode(errors="replace")
        if "Administrator password:" in rendered and not sent_first:
            os.write(descriptor, (password + "\n").encode())
            sent_first = True
        if "Repeat administrator password:" in rendered and not sent_second:
            os.write(descriptor, (password + "\n").encode())
            sent_second = True
    _, status = os.waitpid(pid, 0)
    os.close(descriptor)
    text = output.decode(errors="replace")
    if password in text:
        raise RuntimeError("TTY unexpectedly echoed the administrator password")
    if os.waitstatus_to_exitcode(status) != 0:
        raise RuntimeError("interactive installation failed: " + text[-6000:])
    return text


class ErpApi:
    def __init__(self, base: str, username: str, password: str):
        self.base = base.rstrip("/")
        self.opener = build_opener(HTTPCookieProcessor(http.cookiejar.CookieJar()))
        self.csrf_token = ""
        self.login(username, password)

    def login(self, username: str, password: str) -> dict:
        result = self.call("/api/method/login", {"usr": username, "pwd": password})
        # Sessions on the reviewed generic ERP image require Frappe's CSRF token on
        # writes; take it from the image's own desktop boot, as the web client does.
        boot = self.call("/api/method/bizhub_erp.api.desktop_boot", expected=None)
        if isinstance(boot, dict) and isinstance(boot.get("message"), dict):
            self.csrf_token = boot["message"].get("csrf_token") or ""
        return result

    def get_text(self, path: str, expected: int = 200) -> str:
        req = Request(self.base + path, method="GET")
        try:
            with self.opener.open(req, timeout=20) as resp:
                status = resp.status
                text = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            status = exc.code
            text = exc.read().decode("utf-8", errors="replace")
        if status != expected:
            raise AssertionError(f"GET {path}: expected {expected}, got {status}: {text[:500]}")
        return text

    def call(
        self,
        path: str,
        payload: dict | None = None,
        *,
        method: str | None = None,
        expected: int | None = 200,
    ):
        body = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_method = method or ("POST" if body is not None else "GET")
        req = Request(self.base + path, data=body, method=req_method)
        req.add_header("Accept", "application/json")
        if body is not None:
            req.add_header("Content-Type", "application/json")
            req.add_header("X-BizHub-Request", "1")
        if self.csrf_token and req_method != "GET":
            req.add_header("X-Frappe-CSRF-Token", self.csrf_token)
        try:
            with self.opener.open(req, timeout=30) as resp:
                status = resp.status
                raw = resp.read().decode("utf-8", errors="replace")
        except HTTPError as exc:
            status = exc.code
            raw = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(raw)
        except ValueError:
            parsed = raw
        if expected is not None and status != expected:
            raise AssertionError(f"{req_method} {path}: expected {expected}, got {status}: {str(parsed)[:1500]}")
        return parsed if expected is not None or status == 200 else None

    def create_doc(self, doctype: str, data: dict) -> dict:
        return self.call(f"/api/resource/{quote(doctype, safe='')}", data)["data"]

    def get_doc(self, doctype: str, name: str) -> dict:
        return self.call(f"/api/resource/{quote(doctype, safe='')}/{quote(name, safe='')}")["data"]

    def list_docs(self, doctype: str, *, fields: list[str] | None = None, filters: dict | list | None = None, limit: int = 50) -> list[dict]:
        params = [f"limit_page_length={limit}"]
        if fields:
            params.append("fields=" + quote(json.dumps(fields)))
        if filters:
            params.append("filters=" + quote(json.dumps(filters)))
        return self.call(f"/api/resource/{quote(doctype, safe='')}?{'&'.join(params)}")["data"]


def query_ledger_and_stock(site: str, company: str) -> dict:
    py_script = r"""
import json, os, sys
import frappe

site, company = sys.argv[1], sys.argv[2]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    gl = frappe.db.sql(
        '''
        SELECT
            COUNT(*) AS cnt,
            COALESCE(ROUND(SUM(debit), 2), 0) AS total_debit,
            COALESCE(ROUND(SUM(credit), 2), 0) AS total_credit,
            COALESCE(ROUND(SUM(debit) - SUM(credit), 2), 0) AS diff
        FROM `tabGL Entry`
        WHERE is_cancelled = 0 AND company = %s
        ''',
        (company,),
        as_dict=True,
    )[0]
    vouchers = frappe.db.sql(
        '''
        SELECT
            voucher_type,
            voucher_no,
            COUNT(*) AS entries,
            COALESCE(ROUND(SUM(debit), 2), 0) AS total_debit,
            COALESCE(ROUND(SUM(credit), 2), 0) AS total_credit,
            COALESCE(ROUND(SUM(debit) - SUM(credit), 2), 0) AS diff
        FROM `tabGL Entry`
        WHERE is_cancelled = 0 AND company = %s
        GROUP BY voucher_type, voucher_no
        ORDER BY voucher_type, voucher_no
        ''',
        (company,),
        as_dict=True,
    )
    sle = frappe.db.sql(
        '''
        SELECT item_code, COALESCE(ROUND(SUM(actual_qty), 4), 0) AS qty
        FROM `tabStock Ledger Entry`
        WHERE is_cancelled = 0 AND company = %s
        GROUP BY item_code
        ORDER BY item_code
        ''',
        (company,),
        as_dict=True,
    )
    print(json.dumps({
        "gl": {
            "count": int(gl["cnt"]),
            "total_debit": f"{float(gl['total_debit']):.2f}",
            "total_credit": f"{float(gl['total_credit']):.2f}",
            "diff": f"{float(gl['diff']):.2f}",
        },
        "vouchers": [
            {
                "voucher_type": row["voucher_type"],
                "voucher_no": row["voucher_no"],
                "entries": int(row["entries"]),
                "total_debit": f"{float(row['total_debit']):.2f}",
                "total_credit": f"{float(row['total_credit']):.2f}",
                "diff": f"{float(row['diff']):.2f}",
            }
            for row in vouchers
        ],
        "stock": {row["item_code"]: float(row["qty"]) for row in sle},
    }))
finally:
    frappe.destroy()
"""
    proc = run([
        "docker", "exec", "bizhub-erp-backend",
        "/home/frappe/frappe-bench/env/bin/python", "-c", py_script, site, company,
    ])
    return json.loads(proc.stdout.strip().splitlines()[-1])


def verify_generic_surface(cli, repo: Path, api: ErpApi) -> dict:
    app_html = api.get_text("/app/")
    assert "<html" in app_html.lower()
    assert_zero_private_terms(repo, "/app/", app_html)

    version_json = api.call("/app/version.json")
    if cli.REVIEWED_MANIFEST_SHA256:
        # The new build emits version metadata without a profile. Bind the
        # served file to the exact edge image in the reviewed generic set.
        manifest = (repo / "install/manifest.json").read_bytes()
        assert hashlib.sha256(manifest).hexdigest() == cli.REVIEWED_MANIFEST_SHA256
        profile = json.loads(manifest)["profile_id"]
        edge = next(image for image in json.loads(manifest)["images"] if image["name"] == "edge")
        # The classic store records the config digest; the containerd store the manifest digest.
        assert cli.inspect_container(cli.EDGE_CONTAINER)["Image"] in (edge["config_id"], edge["oci_digest"])
        installed = run(["docker", "exec", cli.EDGE_CONTAINER, "cat", "/usr/share/nginx/html/app/version.json"])
        assert version_json == json.loads(installed.stdout)
        assert set(version_json) == {"app", "buildTime", "git"}
        assert isinstance(version_json["app"], str) and version_json["app"].strip()
        assert datetime.fromisoformat(version_json["buildTime"]).tzinfo is not None
        assert version_json["git"] == {"commit": None, "shortCommit": None, "branch": None, "dirty": False}
    else:
        profile = version_json.get("profile")
    assert profile == "generic"

    ping = api.call("/api/method/ping")
    assert ping.get("message") == "pong", ping

    health = api.call("/api/health")
    assert health.get("status") == "ok", health

    me = api.call("/api/auth/me")
    assert me.get("authenticated") is True or me.get("erpnext_user") or me.get("role"), me

    rule_map = api.call("/api/attention/rule-map")
    assert_zero_private_terms(repo, "/api/attention/rule-map", json.dumps(rule_map, ensure_ascii=False))
    private_code = cli.verify_generic_rule_map(rule_map)
    assert ("contract" in rule_map) == bool(cli.REVIEWED_MANIFEST_SHA256)

    bots = api.call("/api/bots/catalog")
    assert_zero_private_terms(repo, "/api/bots/catalog", json.dumps(bots, ensure_ascii=False))
    assert len(bots.get("bots") or []) >= 1, bots

    return {
        "rule_map_private_code": private_code,
        "bots_count": len(bots.get("bots") or []),
        "frontend_profile": profile,
    }


def verify_scheduler_import(api: ErpApi, company: str) -> None:
    settings = api.get_doc("System Settings", "System Settings")
    assert settings["enable_scheduler"] == 1 and settings["strip_exif_metadata_from_uploaded_images"] == 0
    with (Path(__file__).resolve().parents[1] / "examples/qingyu-trading/masters/employee.csv").open(encoding="utf-8-sig") as f:
        row = next(csv.DictReader(f))
    fields = dict(first_name=row["Employee Name"], company=company, status=row["Status"], gender=row["Gender"],
                  date_of_birth=row["Date of Birth"], date_of_joining=row["Date of Joining"])
    employee = api.create_doc("Employee", fields)
    saved = api.get_doc("Employee", employee["name"])
    assert all(saved[key] == value for key, value in fields.items())
    print("new site strip_exif=0, owner created Employee and read back sample fields", flush=True)
    source = api.create_doc("File", {
        "file_name": "brands.csv", "is_private": 1, "decode": 1,
        "content": base64.b64encode(b"Brand Name,Description\nSample Brand,Imported by worker\n").decode(),
    })
    job = api.create_doc("Data Import", {
        "reference_doctype": "Brand", "import_type": "Insert New Records", "import_file": source["file_url"],
    })
    result = api.call("/api/method/frappe.core.doctype.data_import.data_import.form_start_import",
                      {"data_import": job["name"]})
    assert result["message"]
    deadline = time.monotonic() + 90
    while (status := api.get_doc("Data Import", job["name"])["status"]) in ("Pending", "In Progress"):
        assert time.monotonic() < deadline, f"Data Import stuck in {status}"
        time.sleep(1)
    assert status == "Success", status
    assert api.get_doc("Brand", "Sample Brand")["description"] == "Imported by worker"
    print("new site scheduler enabled, Data Import succeeded and Brand read back", flush=True)


def run_nine_step_business_flow(api: ErpApi, site: str, company: str, abbr: str) -> dict:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    # Resolve default company warehouses and accounts created by official ERPNext setup_complete
    warehouses = api.list_docs(
        "Warehouse",
        fields=["name", "warehouse_name", "is_group"],
        filters={"company": company, "is_group": 0},
    )
    wh_by_name = {w["warehouse_name"]: w["name"] for w in warehouses}
    raw_wh = wh_by_name.get("Stores") or warehouses[0]["name"]
    fg_wh = wh_by_name.get("Finished Goods") or raw_wh

    company_doc = api.get_doc("Company", company)
    cash_account = company_doc.get("default_cash_account") or company_doc.get("default_bank_account")
    payable_account = company_doc.get("default_payable_account")
    receivable_account = company_doc.get("default_receivable_account")
    assert cash_account and payable_account and receivable_account, "company accounts missing"

    # Step 1: Master Data (Items, Supplier, Customer)
    item_groups = api.list_docs("Item Group", fields=["name"], filters={"is_group": 0}, limit=10)
    item_group = item_groups[0]["name"] if item_groups else "All Item Groups"
    uoms = api.list_docs("UOM", fields=["name"], filters={"name": "Nos"}, limit=5)
    uom = uoms[0]["name"] if uoms else api.list_docs("UOM", fields=["name"], limit=1)[0]["name"]

    api.create_doc("Item", {
        "item_code": "RAW-MAT-01",
        "item_name": "Generic Raw Material 01",
        "item_group": item_group,
        "stock_uom": uom,
        "is_stock_item": 1,
        "valuation_rate": 10.0,
    })
    api.create_doc("Item", {
        "item_code": "FIN-PROD-01",
        "item_name": "Generic Finished Product 01",
        "item_group": item_group,
        "stock_uom": uom,
        "is_stock_item": 1,
        "valuation_rate": 20.0,
    })

    supplier_groups = api.list_docs("Supplier Group", fields=["name"], filters={"is_group": 0}, limit=5)
    supplier_group = supplier_groups[0]["name"] if supplier_groups else "All Supplier Groups"
    supplier = api.create_doc("Supplier", {
        "supplier_name": "Generic E2E Supplier",
        "supplier_group": supplier_group,
        "supplier_type": "Company",
    })["name"]

    customer_groups = api.list_docs("Customer Group", fields=["name"], filters={"is_group": 0}, limit=5)
    customer_group = customer_groups[0]["name"] if customer_groups else "All Customer Groups"
    territories = api.list_docs("Territory", fields=["name"], filters={"is_group": 0}, limit=5)
    territory = territories[0]["name"] if territories else "All Territories"
    customer = api.create_doc("Customer", {
        "customer_name": "Generic E2E Customer",
        "customer_group": customer_group,
        "territory": territory,
        "customer_type": "Company",
    })["name"]

    # Step 2: Purchase Order (100 x 10.00 = 1000.00)
    po = api.create_doc("Purchase Order", {
        "supplier": supplier,
        "company": company,
        "transaction_date": today,
        "schedule_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "RAW-MAT-01",
            "qty": 100,
            "rate": 10.0,
            "schedule_date": today,
            "warehouse": raw_wh,
        }],
    })
    po_item_name = po["items"][0]["name"]

    # Step 3: Purchase Receipt (receive 100 RAW-MAT-01 into raw_wh)
    pr = api.create_doc("Purchase Receipt", {
        "supplier": supplier,
        "company": company,
        "posting_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "RAW-MAT-01",
            "qty": 100,
            "rate": 10.0,
            "warehouse": raw_wh,
            "purchase_order": po["name"],
            "purchase_order_item": po_item_name,
        }],
    })
    pr_item_name = pr["items"][0]["name"]

    # Step 4: Purchase Invoice (100 x 10.00 = 1000.00)
    pinv = api.create_doc("Purchase Invoice", {
        "supplier": supplier,
        "company": company,
        "posting_date": today,
        "bill_date": today,
        "due_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "RAW-MAT-01",
            "qty": 100,
            "rate": 10.0,
            "warehouse": raw_wh,
            "purchase_order": po["name"],
            "po_detail": po_item_name,
            "purchase_receipt": pr["name"],
            "pr_detail": pr_item_name,
        }],
    })

    # Step 5: Purchase Payment (pay 1000.00 against Purchase Invoice)
    pay_out = api.create_doc("Payment Entry", {
        "payment_type": "Pay",
        "company": company,
        "posting_date": today,
        "party_type": "Supplier",
        "party": supplier,
        "paid_from": cash_account,
        "paid_to": payable_account,
        "paid_amount": 1000.0,
        "received_amount": 1000.0,
        "reference_no": "E2E-PAY-OUT-001",
        "reference_date": today,
        "docstatus": 1,
        "references": [{
            "reference_doctype": "Purchase Invoice",
            "reference_name": pinv["name"],
            "allocated_amount": 1000.0,
        }],
    })
    pinv_after = api.get_doc("Purchase Invoice", pinv["name"])
    assert float(pinv_after["outstanding_amount"]) == 0.0, pinv_after

    # Step 6: Production / Conversion (Stock Entry Repack: consume 40 RAW-MAT-01 -> produce 20 FIN-PROD-01)
    se_prod = api.create_doc("Stock Entry", {
        "stock_entry_type": "Repack",
        "company": company,
        "posting_date": today,
        "docstatus": 1,
        "items": [
            {
                "item_code": "RAW-MAT-01",
                "s_warehouse": raw_wh,
                "qty": 40,
            },
            {
                "item_code": "FIN-PROD-01",
                "t_warehouse": fg_wh,
                "qty": 20,
                "basic_rate": 20.0,
                "is_finished_item": 1,
            },
        ],
    })

    # Step 7: Sales Order (12 x 50.00 = 600.00)
    so = api.create_doc("Sales Order", {
        "customer": customer,
        "company": company,
        "transaction_date": today,
        "delivery_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "FIN-PROD-01",
            "qty": 12,
            "rate": 50.0,
            "delivery_date": today,
            "warehouse": fg_wh,
        }],
    })
    so_item_name = so["items"][0]["name"]

    # Step 8: Delivery Note (ship 12 FIN-PROD-01 from fg_wh)
    dn = api.create_doc("Delivery Note", {
        "customer": customer,
        "company": company,
        "posting_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "FIN-PROD-01",
            "qty": 12,
            "rate": 50.0,
            "warehouse": fg_wh,
            "against_sales_order": so["name"],
            "so_detail": so_item_name,
        }],
    })
    dn_item_name = dn["items"][0]["name"]

    # Step 9: Sales Invoice + Payment Entry (600.00 settled to 0.00)
    sinv = api.create_doc("Sales Invoice", {
        "customer": customer,
        "company": company,
        "posting_date": today,
        "due_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "FIN-PROD-01",
            "qty": 12,
            "rate": 50.0,
            "warehouse": fg_wh,
            "sales_order": so["name"],
            "so_detail": so_item_name,
            "delivery_note": dn["name"],
            "dn_detail": dn_item_name,
        }],
    })
    pay_in = api.create_doc("Payment Entry", {
        "payment_type": "Receive",
        "company": company,
        "posting_date": today,
        "party_type": "Customer",
        "party": customer,
        "paid_from": receivable_account,
        "paid_to": cash_account,
        "paid_amount": 600.0,
        "received_amount": 600.0,
        "reference_no": "E2E-PAY-IN-001",
        "reference_date": today,
        "docstatus": 1,
        "references": [{
            "reference_doctype": "Sales Invoice",
            "reference_name": sinv["name"],
            "allocated_amount": 600.0,
        }],
    })
    sinv_after = api.get_doc("Sales Invoice", sinv["name"])
    assert float(sinv_after["outstanding_amount"]) == 0.0, sinv_after

    # Verify MariaDB tabGL Entry debit-credit == 0.00, per-voucher balance, and exact stock balances
    ledger = query_ledger_and_stock(site, company)
    assert ledger["gl"]["count"] >= 8, ledger
    assert float(ledger["gl"]["total_debit"]) > 0.0, ledger
    assert ledger["gl"]["diff"] == "0.00", f"GL imbalance: {ledger}"
    assert ledger["gl"]["total_debit"] == ledger["gl"]["total_credit"], ledger
    voucher_map = {(v["voucher_type"], v["voucher_no"]): v for v in ledger["vouchers"]}
    expected_gl_vouchers = [
        ("Purchase Invoice", pinv["name"]),
        ("Payment Entry", pay_out["name"]),
        ("Sales Invoice", sinv["name"]),
        ("Payment Entry", pay_in["name"]),
    ]
    for vt, vn in expected_gl_vouchers:
        assert (vt, vn) in voucher_map, f"missing GL entries for {(vt, vn)}: {voucher_map}"
        vrow = voucher_map[(vt, vn)]
        assert float(vrow["total_debit"]) > 0.0 and vrow["diff"] == "0.00", vrow
    assert ledger["stock"].get("RAW-MAT-01") == 60.0, ledger
    assert ledger["stock"].get("FIN-PROD-01") == 8.0, ledger

    return {
        "raw_warehouse": raw_wh,
        "fg_warehouse": fg_wh,
        "documents": {
            "purchase_order": po["name"],
            "purchase_receipt": pr["name"],
            "purchase_invoice": pinv["name"],
            "supplier_payment": pay_out["name"],
            "production_stock_entry": se_prod["name"],
            "sales_order": so["name"],
            "delivery_note": dn["name"],
            "sales_invoice": sinv["name"],
            "customer_payment": pay_in["name"],
        },
        "ledger": ledger,
    }


def add_material_receipt(api: ErpApi, company: str, warehouse: str, qty: float) -> str:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    se = api.create_doc("Stock Entry", {
        "stock_entry_type": "Material Receipt",
        "company": company,
        "posting_date": today,
        "docstatus": 1,
        "items": [{
            "item_code": "RAW-MAT-01",
            "t_warehouse": warehouse,
            "qty": qty,
            "basic_rate": 10.0,
        }],
    })
    return se["name"]


def exercise_mcp(
    cli,
    repo: Path,
    instance_url: str,
    token_file: Path,
    *,
    public_url: str | None = None,
) -> None:
    clean_env = {
        k: v for k, v in os.environ.items()
        if k not in {"BIZHUB_ADMIN_USERNAME", "BIZHUB_ADMIN_PASSWORD_FILE"}
    }
    status_url = public_url or instance_url
    status_proc = subprocess.run(
        ["python3", str(repo / "plugins/bizhub-core/scripts/bizhub_mcp.py")],
        input="\n".join(json.dumps(item) for item in [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "bizhub_backup_status", "arguments": {}}},
        ]) + "\n",
        text=True,
        capture_output=True,
        check=True,
        env={**clean_env, "BIZHUB_INSTANCE_URL": status_url, "BIZHUB_AI_TOKEN_FILE": str(token_file)},
    )
    status_responses = [json.loads(line) for line in status_proc.stdout.splitlines()]
    backup_status = status_responses[1]["result"]["structuredContent"]
    assert backup_status.get("site_stage") in (
        "new_install", "backup_pending_drill", "backup_lease_expired", "recovered_paused", "live",
    ), backup_status

    messages = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "bizhub_instance_health", "arguments": {}}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "bizhub_resource_query", "arguments": {"resource": "rule_map"}}},
        {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "bizhub_resource_query", "arguments": {"resource": "bots"}}},
        {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "bizhub_resource_query", "arguments": {"resource": "inventory", "limit": 20}}},
    ]
    environment = {
        **clean_env,
        "BIZHUB_INSTANCE_URL": instance_url,
        "BIZHUB_AI_TOKEN_FILE": str(token_file),
    }
    process = subprocess.run(
        ["python3", str(repo / "plugins/bizhub-core/scripts/bizhub_mcp.py")],
        input="\n".join(json.dumps(item) for item in messages) + "\n",
        text=True,
        capture_output=True,
        check=True,
        env=environment,
    )
    responses = [json.loads(line) for line in process.stdout.splitlines()]
    assert responses[1]["result"]["structuredContent"]["status"] == "ok", responses[1]
    rule_map = responses[2]["result"]["structuredContent"]
    cli.verify_generic_rule_map(rule_map)
    assert ("contract" in rule_map) == bool(cli.REVIEWED_MANIFEST_SHA256)
    bots = responses[3]["result"]["structuredContent"]
    assert len(bots.get("bots") or []) >= 1, bots
    inv = responses[4]["result"]["structuredContent"]
    assert len(inv.get("data") or []) >= 3, inv


@contextmanager
def sample_edge():
    """Use the real image's loopback listener inside its isolated network namespace.
    No synthetic client can enable a live business lease on the host.
    """
    pid = run(["docker", "inspect", "-f", "{{.State.Pid}}", "bizhub-edge"]).stdout.strip()
    with open("/proc/self/ns/net", "rb", buffering=0) as original, open(f"/proc/{pid}/ns/net", "rb", buffering=0) as edge:
        os.setns(edge.fileno())
        try:
            yield "http://127.0.0.1:8080"
        finally:
            os.setns(original.fileno())


@contextmanager
def synthetic_task_backend(cli, site):
    """An unpublished backend with a test-only lease. The installed site remains restricted."""
    with tempfile.TemporaryDirectory() as tmp:
        status = Path(tmp)
        status.chmod(0o755)
        lease = status / "access.json"
        lease.write_text(json.dumps({"expires": time.time() + 180}))
        lease.chmod(0o644)
        name = "bizhub-e2e-tasks"
        run(cli.compose_cmd("run", "--rm", "-d", "--no-deps", "--name", name,
                            "-v", f"{status}:/run/bizhub:ro", "erp-backend"))
        try:
            address = cli.internal_url(name, 8000)
            for _ in range(60):
                try:
                    if cli.http_get_json(address + "/api/method/ping", headers={"Host": site}, timeout=2)[0] == 200:
                        break
                except OSError:
                    pass
                time.sleep(1)
            else:
                raise RuntimeError("synthetic task backend unavailable")
            yield address
        finally:
            run(["docker", "stop", name])


def check_scopes(cli, api, site, company, flow, public, *, recovered=False):
    # The second company exists only while its denials are checked: the generic
    # runtime serves one company per instance and refuses when it sees two.
    api.create_doc("Company", {"company_name": "Other Synthetic Company", "abbr": "OTH",
                               "country": "United States", "default_currency": "USD",
                               "create_chart_of_accounts_based_on": "Standard Template", "chart_of_accounts": "Standard"})
    assert api.get_doc("Company", "Other Synthetic Company")["name"] == "Other Synthetic Company"
    before = query_ledger_and_stock(site, company)
    name = flow["documents"]["production_stock_entry"]
    original = api.get_doc("Stock Entry", name)
    auth = cli.read_env_file(cli.ETC / "secrets.env")
    reader = auth["ERPNEXT_READER_AGENT_API_TOKEN"]
    task = auth["ERPNEXT_TASK_API_TOKEN"]
    ingress = auth["ERPNEXT_INGRESS_API_TOKEN"]
    assert len({t.split(":")[0] for t in (reader, task, ingress, auth["ERPNEXT_API_TOKEN"])}) == 4
    assert "ROOT_PASSWORD" not in json.dumps([cli.inspect_container(n)["Config"]["Env"]
                                             for n in ("bizhub-db", "bizhub-erp-backend", "bizhub-runtime")])

    task_base = None

    def request(path, data, token, method="POST"):
        outside = path.endswith("/mcp") and not recovered
        req = Request((public if outside else task_base or api.base) + path, data=json.dumps(data).encode() if data else None, method=method,
                      headers={**({"Host": site} if task_base else {}), "Authorization": "token " + token, "Content-Type": "application/json",
                               "Accept": "application/json, text/event-stream", "X-BizHub-Request": "1"})
        # The public listener is in the host network, separate from the internal fixture client.
        with open("/proc/self/ns/net", "rb", buffering=0) as edge, open("/proc/1/ns/net", "rb", buffering=0) as host:
            if outside:
                os.setns(host.fileno())
            try:
                return send(req)
            finally:
                os.setns(edge.fileno())

    def send(req):
        try:
            with build_opener().open(req, timeout=40) as response:
                raw = response.read().decode()
                if raw.startswith("event:"):
                    raw = next(line[6:] for line in raw.splitlines() if line.startswith("data: "))
                return response.status, json.loads(raw)
        except HTTPError as exc:
            return exc.code, json.loads(exc.read())

    target = {"doctype": "Stock Entry", "name": name}
    create = {k: original[k] for k in ("company", "stock_entry_type", "posting_date", "items")}
    denied = [("create_document", {"doctype": "Stock Entry", "data": create}),
              ("update_document", {**target, "data": {"remarks": "synthetic denied"}}),
              ("delete_document", target),
              ("call_document_method", {**target, "method": "cancel"}),
              ("call_document_method", {**target, "method": "submit"}),
              ("call_method", {"method": "frappe.client.delete", "args": target})]
    for endpoint, read in (("/api/v2/mcp", "get_document"), ("/api/bots/mcp", "trace_document_chain")):
        def call(tool, arguments):
            return request(endpoint, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                      "params": {"name": tool, "arguments": arguments}}, reader)
        code, payload = call(read, target)
        result = payload.get("result", {})
        assert code == 200 and result.get("isError") is False, (endpoint, code, payload)
        if read == "get_document":
            document = result["structuredContent"]
            assert document["name"] == name and document["doctype"] == "Stock Entry"
            assert document["stock_entry_type"] == original["stock_entry_type"]
            for tool, arguments in [(read, {"doctype": "Company", "name": "Other Synthetic Company"}), *denied]:
                code, payload = call(tool, arguments)
                if not ((code == 403 or (code == 200 and payload.get("result", {}).get("isError") is True))
                        and re.search("permission|not permitted|无权|权限", json.dumps(payload, ensure_ascii=False), re.I)):
                    run(cli.compose_cmd("stop", "bizhub-edge"))
                    raise AssertionError(f"{endpoint} did not deny {tool} on permission grounds ({code})")
        else:
            chain = json.loads(result["content"][0]["text"])
            assert chain["status"] in ("ok", "partial"), chain
            assert chain["target"]["doctype"] == "Stock Entry" and chain["target"]["name"] == name
            code, catalog = request(endpoint, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, reader)
            reader_tools = {tool["name"] for tool in catalog["result"]["tools"]}
            assert code == 200 and read in reader_tools and "erp_readonly_sql" not in reader_tools
            for denied_target in ({"doctype": "Company", "name": "Other Synthetic Company"}, {"doctype": "User", "name": "Administrator"}):
                d_code, d_payload = call(read, denied_target)
                denial = json.loads(d_payload["result"]["content"][0]["text"])
                assert d_code == 200 and denial.get("error_code") == "permission_denied", d_payload
            for tool, arguments in denied:
                w_code, w_payload = call(tool, arguments)
                assert w_code == 403 or (w_code == 200 and w_payload.get("result", {}).get("isError") is True), (tool, w_code, w_payload)
        print(f"{endpoint}: authenticated tool checks + company and six operation denials passed", flush=True)
    api.call("/api/resource/Company/" + quote("Other Synthetic Company", safe=""), method="DELETE", expected=None)
    assert [row["name"] for row in api.list_docs("Company")] == [company]
    assert api.get_doc("Stock Entry", name) == original
    assert query_ledger_and_stock(site, company) == before
    if recovered:
        return
    assigned = api.create_doc("ToDo", {"description": "Synthetic assigned", "allocated_to": "bizhub-task@" + site})
    other = api.create_doc("ToDo", {"description": "Synthetic private"})
    comment = {"reference_doctype": "ToDo", "reference_name": assigned["name"], "content": "task note"}
    assert request("/api/resource/Comment", comment, task)[0] == 403
    assert request("/api/resource/Stock%20Entry", create, ingress)[0] == 403
    assert request("/api/resource/Communication", None, ingress, "GET")[0] == 403
    user = "bizhub-task@" + site
    comment.update(comment_email=user, comment_by=user)
    add = "/api/method/frappe.desk.form.utils.add_comment"
    assert request(add, comment, task)[0] == 403
    with synthetic_task_backend(cli, site) as task_base:
        direct = auth["ERPNEXT_DIRECT_API_TOKEN"]
        photo = cli.repository_root() / "examples/qingyu-trading/variants/partial-receipt-25/evidence/v-receipt-20.jpg"
        raw = photo.read_bytes()
        assert b"Exif\x00\x00" in raw
        identity = dict(channel="direct", tenant=company, connection=site, trust="evidence_only",
                        sender="Sample", conversation="Sample", external_id="receipt-20")
        media = dict(index=0, bytes=len(raw), filename=photo.name, sha256=hashlib.sha256(raw).hexdigest())
        source = dict(**identity, media_status="pending", media=[media])
        code, message = request("/api/resource/Communication", dict(
            communication_type="Communication", communication_medium="Chat", sent_or_received="Received",
            subject="bizhub:submissions", reference_doctype="Company", reference_name=company,
            sender_full_name="Sample", content="Synthetic receipt", status="Open",
            message_id="bizhub:direct:" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest(),
            bizhub_source_key="opening:wechat_messages:200", bizhub_read_state="pending",
            bizhub_read_result=json.dumps(dict(msg_type="submission", source=source))), direct)
        assert code == 200, message
        parent = message["data"]["name"]
        listing = "/api/method/frappe.client.get_list"
        lookup = dict(doctype="File", fields=["name", "file_name", "content_hash"], limit_page_length=11,
                      filters=[["attached_to_doctype", "=", "Communication"], ["attached_to_name", "=", parent],
                               ["is_private", "=", 1]])
        assert request(listing, lookup, direct) == (200, {"message": []})
        boundary = secrets.token_hex(16)
        body = "".join(f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'
                       for k, v in dict(doctype="Communication", docname=parent, is_private=1).items())
        body += (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{photo.name}"\r\n'
                 'Content-Type: image/jpeg\r\n\r\n')
        headers = {"Host": site, "Authorization": "token " + direct}
        ids = []
        for _ in range(2):
            status, uploaded = send(Request(task_base + "/api/method/upload_file",
                data=body.encode() + raw + f"\r\n--{boundary}--\r\n".encode(),
                headers={**headers, "Content-Type": "multipart/form-data; boundary=" + boundary}))
            assert status == 200, uploaded
            ids.append(uploaded["message"]["name"])
        assert ids[0] == ids[1]
        digest = hashlib.md5(raw, usedforsecurity=False).hexdigest()
        assert request(listing, lookup, direct) == (200, {"message": [
            {"name": ids[0], "file_name": photo.name, "content_hash": digest}]})
        assert request(listing, {**lookup, "fields": [*lookup["fields"], "file_url"]}, direct)[0] == 403
        print("Direct File list (name, file_name, content_hash; limit 11): 0 before, 1 after, file_url denied 403", flush=True)
        files = api.list_docs("File", fields=["name", "content_hash", "file_url", "is_private"],
                              filters={"attached_to_doctype": "Communication", "attached_to_name": parent})
        assert len(files) == 1 and files[0]["name"] == ids[0] and files[0]["is_private"] == 1
        assert files[0]["content_hash"] == digest
        with build_opener().open(Request(task_base + files[0]["file_url"], headers=headers), timeout=40) as response:
            assert response.read() == raw
        print(f"EXIF JPEG retained all {len(raw)} bytes and MD5, two uploads returned one private File", flush=True)
        assert request(add, comment, task)[0] == 200
        assert request(add, {**comment, "reference_name": other["name"]}, task)[0] == 403
        code, payload = request(listing, {"doctype": "ToDo", "fields": ["name", "status", "modified"],
                                          "order_by": "creation asc, name asc", "limit_page_length": 20}, task)
        assert code == 200 and [t["name"] for t in payload["message"]] == [assigned["name"]]
        from html import escape, unescape
        version = payload["message"][0]["modified"]
        for action in ("claim", "ask", "note", "owner"):
            meta = dict(t=action, id=secrets.token_hex(16), at=datetime.now(timezone.utc).isoformat(), version=version)
            marker = escape(json.dumps(meta), quote=True)
            content = f'<p data-bizhub-duty-tag="{action}" data-bizhub-duty="{marker}">Synthetic {action}</p>'
            status, saved = request(add, {**comment, "content": content}, task)
            if action == "owner":
                assert status == 403
                continue
            assert status == 200
            code, payload = request(listing, {"doctype": "Comment", "fields": ["name", "content", "reference_name"],
                                              "filters": [["name", "=", saved["message"]["name"]]]}, task)
            assert code == 200 and len(payload["message"]) == 1
            row = payload["message"][0]
            assert row["reference_name"] == assigned["name"] and meta["id"] in unescape(row["content"])
        code, payload = request(listing, {"doctype": "Comment", "fields": ["owner", "content", "reference_name"],
                                          "filters": [["owner", "=", user]], "order_by": "creation desc",
                                          "limit_page_length": 1}, task)
        assert code == 200 and payload["message"][0]["reference_name"] == assigned["name"]
        envelope = {"actions": [{"op": "comment", "doctype": "ToDo", "name": assigned["name"],
                                 "note": "synthetic duty action"}], "preview": False}
        operation = "/api/method/bizhub_erp.ledger_apply.apply"
        assert request(operation, {"payload": json.dumps(envelope)}, task)[0] == 403
        envelope["actions"][0]["op"] = "submit"
        assert request(operation, {"payload": json.dumps(envelope)}, task)[0] == 403
        assert request("/api/resource/Comment", {**comment, "reference_name": other["name"]}, task)[0] == 403
        code, payload = request("/api/resource/Comment?fields=%5B%22content%22%5D", None, task, "GET")
        assert code == 200 and "task note" in json.dumps(payload) and "synthetic duty action" not in json.dumps(payload)
        assert request("/api/resource/ToDo/" + assigned["name"], {"status": "Closed"}, task, "PUT")[0] == 403
        closed = api.create_doc("ToDo", {"description": "Synthetic closed", "allocated_to": user})
        api.call("/api/resource/ToDo/" + closed["name"], {"status": "Closed"}, method="PUT")
        assert request(add, {**comment, "reference_name": closed["name"]}, task)[0] == 403
        assert request("/api/resource/ToDo/" + closed["name"], None, task, "GET")[0] == 403
        assert request("/api/resource/Stock%20Entry", create, task)[0] == 403
        assert request("/api/resource/Comment", comment, reader)[0] == 403
    return assigned["name"]


def interrupted_updates(cli, update_plan, approval, warehouse):
    # Fault injection is confined to this disposable host. The real backup,
    # guard, restore and restart paths are used in all five cases.
    previous = cli.installed()
    args = cli.parser().parse_args(["update", "--plan", str(update_plan), "--approve", approval])
    for case in ("clean", "submitted", "communication", "reopened", "query-error"):
        injected = False
        read = cli.evidence
        baseline = {}

        def readback(state, *args, **kwargs):
            if injected and case == "query-error":
                # The server and lock remain healthy. Only the actual read fails.
                script = """
import frappe, os, sys
os.chdir('/home/frappe/frappe-bench/sites')
frappe.init(site=sys.argv[1])
frappe.connect()
try:
    frappe.db.sql("SELECT missing_wave0_column FROM tabCommunication")
except Exception as exc:
    assert exc.args[0] == 1054
    print("expected query failure")
finally:
    frappe.destroy()
"""
                result = run(cli.compose_cmd("run", "--rm", "-T", "--no-deps", "--entrypoint",
                                             "/home/frappe/frappe-bench/env/bin/python", "erp-backend", "-c",
                                             script, previous["instance"]["erpnext_site"]))
                assert "expected query failure" in result.stdout
                raise RuntimeError("verified query failure")
            data = read(state, *args, **kwargs)
            if not injected:
                baseline.update(data["rows"])
            elif case == "submitted":
                assert data["rows"]["Stock Entry"][1] == baseline["Stock Entry"][1] + 1
            elif case == "communication":
                assert data["rows"]["Communication"][0] == baseline["Communication"][0] + 1
            return data

        def interrupt(plan):
            nonlocal injected
            if case == "reopened":
                cli.maintenance(previous, False)
                cli.maintenance(previous, True)
            elif case in ("submitted", "communication"):
                script = """
import frappe,os,sys
os.chdir('/home/frappe/frappe-bench/sites')
site, company, warehouse, case = sys.argv[1:]
frappe.init(site=site)
frappe.connect()
if case == 'submitted':
    frappe.get_doc(dict(doctype='Stock Entry', stock_entry_type='Material Receipt', company=company,
        items=[dict(item_code='RAW-MAT-01',t_warehouse=warehouse,qty=1,basic_rate=10)])).insert().submit()
else:
    frappe.get_doc(dict(doctype='Communication', communication_type='Communication', communication_medium='Other',
        subject='Synthetic interruption', content='Synthetic incoming message', sent_or_received='Received',
        sender='sample@example.com')).insert()
frappe.db.commit()
frappe.destroy()
"""
                run(cli.compose_cmd("run", "--rm", "-T", "--no-deps", "--entrypoint", "/home/frappe/frappe-bench/env/bin/python",
                                    "erp-backend", "-c", script, previous["instance"]["erpnext_site"],
                                    previous["company_profile"]["legal_name"], warehouse, case))
            injected = True
            raise RuntimeError("synthetic upgrade interruption")
        with patch.object(cli, "provision", interrupt), patch.object(cli, "evidence", readback), \
                patch.object(cli, "restore_data", wraps=cli.restore_data) as restore:
            try:
                cli.update_instance(args)
            except RuntimeError as exc:
                expected = {"clean": "synthetic upgrade interruption", "query-error": "verified query failure",
                            "reopened": "write isolation or snapshot changed"}.get(
                                case, "ledger, attachments or runtime state changed")
                assert injected and str(exc.__cause__) == expected, (case, str(exc), str(exc.__cause__))
            else:
                raise AssertionError("injected failure unexpectedly succeeded")
            assert restore.call_count == int(case == "clean")
            if case == "clean":
                assert cli.current_state()["status"] == "installed"
                print("automatic recovery verified settings_digest with scheduler enabled", flush=True)
        if case != "clean":
            assert cli.current_state()["status"] == "maintenance_interrupted" and not cli.container_running("bizhub-edge")
            assert cli.installed_or_interrupted()["status"] == "maintenance_interrupted"
            cli.resume(cli.installed_or_interrupted())
            assert cli.current_state()["status"] == "installed"
        print("upgrade interruption", case, "verified", flush=True)


def exercise_phase5b_schema_migration_and_fault_injection(
    cli,
    repo: Path,
    base_plan: Path,
    base_plan_hash: str,
    update_plan: Path,
    update_hash: str,
    site: str,
    company: str,
    admin_user: str,
    password: str,
    flow: dict,
) -> None:
    baseline_ledger = query_ledger_and_stock(site, company)
    baseline_evidence = cli.evidence(cli.installed())
    edge_started_0 = cli.inspect_container("bizhub-edge")["State"]["StartedAt"]
    erp_started_0 = cli.inspect_container("bizhub-erp-backend")["State"]["StartedAt"]

    # 1) Tier 1: Pre-freeze ephemeral_erp_stack schema rehearsal failure -> 0s downtime on live site.
    stage1_prep = r"""
import os, sys, frappe
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=sys.argv[1]); frappe.connect()
try:
    if not frappe.db.exists("Custom Field", "Item-custom_bad_link_5b"):
        doc = frappe.new_doc("Custom Field")
        doc.update({
            "dt": "Item",
            "fieldname": "custom_bad_link_5b",
            "label": "Broken Rehearsal Link",
            "fieldtype": "Link",
            "options": "NonExistentTargetDocType5B",
            "insert_after": "item_group",
        })
        doc.name = "Item-custom_bad_link_5b"
        doc.db_insert()
        frappe.db.commit()
    frappe.clear_cache()
finally:
    frappe.destroy()
"""
    run(["docker", "exec", "bizhub-erp-backend", "/home/frappe/frappe-bench/env/bin/python", "-c", stage1_prep, site])
    try:
        rehearsal_fail = subprocess.run(
            [str(repo / "bizhubctl"), "update", "--plan", str(update_plan), "--approve", update_hash],
            cwd=repo,
            text=True,
            capture_output=True,
            check=False,
        )
        assert rehearsal_fail.returncode != 0, rehearsal_fail.stdout
        combined_err = rehearsal_fail.stdout + rehearsal_fail.stderr
        assert "NonExistentTargetDocType5B" in combined_err, combined_err[-2500:]
        assert cli.inspect_container("bizhub-edge")["State"]["StartedAt"] == edge_started_0
        assert cli.inspect_container("bizhub-erp-backend")["State"]["StartedAt"] == erp_started_0
        assert cli.current_state()["status"] == "installed"
        assert run(["docker", "ps", "-a", "--filter", "name=bizhub-eph-", "--format", "{{.Names}}"]).stdout.strip() == ""
    finally:
        stage1_clean = (
            "import os, sys, frappe; os.chdir('/home/frappe/frappe-bench/sites'); "
            "frappe.init(site=sys.argv[1]); frappe.connect(); "
            "frappe.db.delete('Custom Field', {'name': 'Item-custom_bad_link_5b'}); "
            "frappe.db.commit(); frappe.clear_cache(); frappe.destroy()"
        )
        run(["docker", "exec", "bizhub-erp-backend", "/home/frappe/frappe-bench/env/bin/python", "-c", stage1_clean, site])
    print("Phase 5B Tier-1: pre-freeze ephemeral schema rehearsal failure aborted with 0s live downtime", flush=True)

    # 2) Tier 2: Closed-window bench migrate mid-DDL crash -> deterministic snapshot restore from /var/lib/bizhub/update-snapshots/<id>.
    pending_cf_prep = r"""
import os, sys, frappe
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=sys.argv[1]); frappe.connect()
try:
    if not frappe.db.exists("Custom Field", "Item-custom_upgrade_spec_code"):
        doc = frappe.new_doc("Custom Field")
        doc.update({
            "dt": "Item",
            "fieldname": "custom_upgrade_spec_code",
            "label": "Upgrade Spec Code",
            "fieldtype": "Data",
            "insert_after": "item_group",
        })
        doc.name = "Item-custom_upgrade_spec_code"
        doc.db_insert()
    frappe.db.sql("UPDATE `tabDocType` SET modified = '2020-01-01 00:00:00' WHERE name = 'Item'")
    frappe.db.commit()
    frappe.clear_cache()
finally:
    frappe.destroy()
"""
    run(["docker", "exec", "bizhub-erp-backend", "/home/frappe/frappe-bench/env/bin/python", "-c", pending_cf_prep, site])
    assert cli.schema_digest(cli.installed()) == baseline_evidence["schema"]

    orig_bootstrap = cli._run_erpnext_bootstrap
    fault_state = {"injected": False, "partial_schema": "", "snapshot_dir": None}

    def fault_injecting_bootstrap(spec, **kwargs):
        if not fault_state["injected"] and spec.get("action") == "migrate_site_closed":
            fault_state["injected"] = True
            snaps = sorted(p for p in cli.UPDATE_SNAPSHOTS.iterdir() if p.is_dir())
            assert snaps, "missing persistent update snapshot before migrate_site_closed"
            fault_state["snapshot_dir"] = snaps[-1]
            ddl_script = (
                "import os, sys, frappe; os.chdir('/home/frappe/frappe-bench/sites'); "
                "frappe.init(site=sys.argv[1]); frappe.connect(); "
                "frappe.db.sql_ddl('ALTER TABLE `tabItem` ADD COLUMN `custom_fault_partial_col` varchar(140) DEFAULT NULL'); "
                "frappe.db.sql_ddl('CREATE TABLE `tabSynthetic Half Migrated` (name varchar(140) PRIMARY KEY)'); "
                "frappe.destroy()"
            )
            run(cli.compose_cmd(
                "run", "--rm", "-T", "--no-deps",
                "--entrypoint", "/home/frappe/frappe-bench/env/bin/python",
                "erp-backend", "-c", ddl_script, site,
            ))
            fault_state["partial_schema"] = orig_bootstrap({"action": "schema_digest", "site": site}, redact=[])["schema"]
            assert fault_state["partial_schema"] != baseline_evidence["schema"]
            raise RuntimeError("injected mid-migration DDL patch failure")
        return orig_bootstrap(spec, **kwargs)

    upd_parsed = cli.parser().parse_args(["update", "--plan", str(update_plan), "--approve", update_hash])
    with patch.object(cli, "_run_erpnext_bootstrap", fault_injecting_bootstrap), \
            patch.object(cli, "restore_data", wraps=cli.restore_data) as tracked_restore:
        try:
            cli.update_instance(upd_parsed)
        except RuntimeError as exc:
            assert fault_state["injected"] is True
            assert "升级已中止并已确定性恢复至升级前快照" in str(exc), exc
            assert str(exc.__cause__) == "injected mid-migration DDL patch failure", exc.__cause__
        else:
            raise AssertionError("mid-migration DDL fault unexpectedly succeeded")
        assert tracked_restore.call_count == 1

    snap_dir_t2 = fault_state["snapshot_dir"]
    assert snap_dir_t2 is not None and snap_dir_t2.is_dir()
    assert (snap_dir_t2.stat().st_mode & 0o777) == 0o700
    assert cli.verify_set(snap_dir_t2, cli.installed())["ledger"]["schema"] == baseline_evidence["schema"]
    assert cli.current_state()["status"] == "installed" and cli.current_state()["plan_hash"] == base_plan_hash
    assert cli.schema_digest(cli.installed()) == baseline_evidence["schema"]
    assert cli.evidence(cli.installed()) == baseline_evidence
    assert query_ledger_and_stock(site, company) == baseline_ledger
    print("Phase 5B Tier-2: closed-window mid-DDL failure deterministically restored persistent 0700 snapshot", flush=True)

    # 3) Positive cross-schema forward migration via bizhubctl update + Tier 3 post-traffic rollback refusal.
    migrated_update = json.loads(
        run([str(repo / "bizhubctl"), "update", "--plan", str(update_plan), "--approve", update_hash], cwd=repo).stdout
    )
    assert migrated_update["status"] == "updated" and migrated_update["schema_migrated"] is True, migrated_update
    assert run(["docker", "ps", "-a", "--filter", "name=bizhub-eph-", "--format", "{{.Names}}"]).stdout.strip() == ""
    evolved_schema = cli.schema_digest(cli.installed())
    assert evolved_schema != baseline_evidence["schema"]
    snap_entries = [p for p in cli.UPDATE_SNAPSHOTS.iterdir() if p.is_dir()]
    assert 1 <= len(snap_entries) <= 2, snap_entries
    assert all((p.stat().st_mode & 0o777) == 0o700 and (p / "manifest.json").is_file() for p in snap_entries)

    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        api.call("/api/resource/Item/RAW-MAT-01", {"custom_upgrade_spec_code": "SPEC-V2-OK"}, method="PUT")
        assert api.get_doc("Item", "RAW-MAT-01").get("custom_upgrade_spec_code") == "SPEC-V2-OK"
        post_migrate_receipt = add_material_receipt(api, company, flow["raw_warehouse"], 1.0)

    # Tier 3: After traffic release with evolved schema, rollback must abort BEFORE freeze with 0s downtime and keep post-upgrade vouchers.
    edge_started_t3 = cli.inspect_container("bizhub-edge")["State"]["StartedAt"]
    tier3_rb = subprocess.run(
        [str(repo / "bizhubctl"), "rollback", "--approve", f"rollback:{update_hash}"],
        cwd=repo,
        text=True,
        capture_output=True,
        check=False,
    )
    assert tier3_rb.returncode != 0, tier3_rb.stdout
    assert "rollback refused without downtime" in (tier3_rb.stdout + tier3_rb.stderr)
    assert cli.inspect_container("bizhub-edge")["State"]["StartedAt"] == edge_started_t3
    assert cli.current_state()["status"] == "installed"
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        assert api.get_doc("Stock Entry", post_migrate_receipt)["docstatus"] == 1
        assert api.get_doc("Item", "RAW-MAT-01").get("custom_upgrade_spec_code") == "SPEC-V2-OK"
    print("Phase 5B forward schema migration + Tier-3 post-traffic rollback refusal verified", flush=True)

    # Return cleanly to base_plan so subsequent retain-data uninstall & disaster recovery checks match base_plan_hash.
    realigned = json.loads(
        run([str(repo / "bizhubctl"), "update", "--plan", str(base_plan), "--approve", base_plan_hash], cwd=repo).stdout
    )
    assert realigned["status"] == "updated", realigned
    assert len([p for p in cli.UPDATE_SNAPSHOTS.iterdir() if p.is_dir()]) == 2


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--plan", type=Path, required=True)
    parser.add_argument("--plan-hash", required=True)
    parser.add_argument("--instance-url", required=True)
    args = parser.parse_args()

    original_plan = json.loads(args.plan.read_text(encoding="utf-8"))
    assert original_plan["instance"]["target_host_frontend_build"] is False
    site = original_plan["instance"]["erpnext_site"]
    company = original_plan["company_profile"]["legal_name"]
    abbr = original_plan["company_profile"]["brand_mark"]
    admin_user = original_plan["administrator"]["username"]

    password = secrets.token_urlsafe(24) + "!Aa1"
    output = install_with_tty(args.repo.resolve(), args.plan.resolve(), args.plan_hash, password)
    assert '"status": "installed"' in output, output[-2000:]

    run([str(args.repo / "bizhubctl"), "verify"], cwd=args.repo)

    loader = SourceFileLoader("bizhubctl", str(args.repo / "bizhubctl"))
    cli = module_from_spec(spec_from_loader(loader.name, loader))
    loader.exec_module(cli)
    assert cli.current_state()["mode"] == "sample"
    for rel in ("data", "runtime", "state", "data/agent-team"):
        directory = cli.volume("runtime-data") / rel
        assert (directory.stat().st_uid, directory.stat().st_gid) == (10001, 10001)
    env = dict(item.split("=", 1) for item in cli.inspect_container("bizhub-runtime")["Config"]["Env"])
    assert env["BIZHUB_RUNTIME_PROFILE_ID"] == "generic" and env["BIZHUB_RUN_BACKGROUND_LOOPS"] == "0"
    assert "BIZHUB_GENERIC_LIMITS" not in env
    assert env.get("ERPNEXT_READONLY_DB_URL", "").startswith("mysql://bizhub_ai_ro:")
    assert not cli.container_running("bizhub-generic-worker")
    try:
        ErpApi(args.instance_url, admin_user, password)
    except AssertionError as exc:
        assert "got 403" in str(exc)
    else:
        raise AssertionError("public writes reachable before backup drill")
    b_code, b_payload = cli.http_get_json(args.instance_url + "/backup-status.json")
    assert b_code == 200 and b_payload.get("site_stage") == "new_install", (b_code, b_payload)
    with build_opener().open(Request(args.instance_url + "/app/?status=overdue"), timeout=20) as app_qs_resp:
        assert app_qs_resp.status == 200 and "<html" in app_qs_resp.read().decode("utf-8").lower()
    with build_opener().open(Request(args.instance_url + "/api/health", method="HEAD"), timeout=20) as head_resp:
        assert head_resp.status == 200
    with build_opener().open(Request(args.instance_url + "/app/llms.txt"), timeout=20) as llms_resp:
        llms_text = llms_resp.read().decode("utf-8")
        assert llms_resp.status == 200 and "SKILL.md" in llms_text, llms_text
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        surface = verify_generic_surface(cli, args.repo.resolve(), api)
        verify_scheduler_import(api, company)
        flow = run_nine_step_business_flow(api, site, company, abbr)
        assigned = check_scopes(cli, api, site, company, flow, args.instance_url)
    with tempfile.TemporaryDirectory() as tmp:
        token_file = Path(tmp) / "ai-token.secret"
        issued = json.loads(
            run([str(args.repo / "bizhubctl"), "ai-access", "issue", "--output", str(token_file)], cwd=args.repo).stdout
        )
        assert issued["status"] == "issued" and (token_file.stat().st_mode & 0o777) == 0o600, issued
        with sample_edge() as base:
            exercise_mcp(cli, args.repo, base, token_file, public_url="http://127.0.0.1:8081")
            owner_tok = token_file.read_text(encoding="utf-8").strip()
            bot_headers = {
                "Authorization": "token " + owner_tok,
                "Content-Type": "application/json",
                "Accept": "application/json, text/event-stream",
            }
            with build_opener().open(
                Request(
                    "http://127.0.0.1:8081/api/bots/mcp",
                    data=json.dumps({
                        "jsonrpc": "2.0",
                        "id": 10,
                        "method": "tools/call",
                        "params": {
                            "name": "erp_readonly_sql",
                            "arguments": {"sql": "SELECT parent, item_code, qty FROM `tabSales Invoice Item` LIMIT 5"},
                        },
                    }).encode("utf-8"),
                    method="POST",
                    headers=bot_headers,
                ),
                timeout=30,
            ) as sql_resp:
                raw_sql = sql_resp.read().decode("utf-8")
                if raw_sql.startswith("event:"):
                    raw_sql = next(ln[6:] for ln in raw_sql.splitlines() if ln.startswith("data: "))
                sql_doc = json.loads(json.loads(raw_sql)["result"]["content"][0]["text"])
                assert sql_doc.get("status") == "ok" and any(r.get("item_code") == "FIN-PROD-01" for r in sql_doc.get("rows", [])), sql_doc
        revoked = json.loads(
            run([str(args.repo / "bizhubctl"), "ai-access", "revoke", "--output", str(token_file)], cwd=args.repo).stdout
        )
        assert revoked["status"] == "revoked" and not token_file.exists(), revoked
    print("login, task grants, stock and ledger verified", flush=True)

    comp = original_plan["company_profile"]
    update_plan = Path("/tmp/bizhub-update-plan.json")
    update_command = [
        str(args.repo / "bizhubctl"), "plan",
        "--access", original_plan["instance"]["access"],
        "--bind-address", original_plan["instance"]["bind_address"],
        "--profile-id", comp["profile_id"],
        "--legal-name", comp["legal_name"],
        "--display-name", comp["display_name"],
        "--brand-mark", comp["brand_mark"],
        "--timezone", comp["timezone"],
        "--currency", comp["currency"],
        "--admin-username", admin_user,
        "--port", str(original_plan["instance"]["port"]),
        "--memory-mib", "768",
        "--output", str(update_plan),
    ]
    if original_plan["instance"]["access"] == "private" and not original_plan["instance"]["cookie_secure"]:
        update_command.append("--allow-http-private")
    if original_plan["instance"]["hostname"]:
        update_command.extend(["--hostname", original_plan["instance"]["hostname"]])
    run(update_command, cwd=args.repo)
    update_hash = json.loads(update_plan.read_text(encoding="utf-8"))["plan_hash"]
    updated = json.loads(
        run([str(args.repo / "bizhubctl"), "update", "--plan", str(update_plan), "--approve", update_hash], cwd=args.repo).stdout
    )
    assert updated["status"] == "updated", updated

    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        receipt = add_material_receipt(api, company, flow["raw_warehouse"], 3.0)
        original = b"synthetic private attachment"
        attachment = api.create_doc("File", {"file_name": "sample.txt", "is_private": 1,
            "attached_to_doctype": "Stock Entry", "attached_to_name": receipt,
            "content": base64.b64encode(original).decode(), "decode": 1})
    new_ledger = query_ledger_and_stock(site, company)
    assert new_ledger["stock"]["RAW-MAT-01"] == 63.0
    before = cli.evidence(cli.installed())

    rolled_back = json.loads(
        run([str(args.repo / "bizhubctl"), "rollback", "--approve", f"rollback:{update_hash}"], cwd=args.repo).stdout
    )
    assert rolled_back["status"] == "rolled_back", rolled_back
    rolled_ledger = query_ledger_and_stock(site, company)
    assert rolled_ledger == new_ledger and cli.evidence(cli.installed()) == before
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        assert api.get_doc("Stock Entry", receipt)["docstatus"] == 1
        assert api.get_text(attachment["file_url"]).encode() == original
    print("program rollback kept receipt, private file, permissions, GL and 63 units", flush=True)

    # Idempotency checks
    no_op_install = json.loads(
        run([str(args.repo / "bizhubctl"), "install", "--plan", str(args.plan), "--approve", args.plan_hash], cwd=args.repo).stdout
    )
    assert no_op_install["status"] == "no_op", no_op_install
    no_op_update = json.loads(
        run([str(args.repo / "bizhubctl"), "update", "--plan", str(args.plan), "--approve", args.plan_hash], cwd=args.repo).stdout
    )
    assert no_op_update["status"] == "no_op", no_op_update

    interrupted_updates(cli, update_plan, update_hash, flow["raw_warehouse"])
    config = cli.ensure_secrets_env()
    config["DEEPSEEK_API_KEY"] = secrets.token_urlsafe(32)
    cli.write_secure(cli.ETC / "secrets.env", cli.format_env_file(config))
    duty_plan = update_plan.with_name("duty-plan.json")
    duty_command = [str(duty_plan) if arg == str(update_plan) else arg for arg in update_command] + ["--cloud-duty", "agno_api"]
    run(duty_command, cwd=args.repo)
    duty_hash = json.loads(duty_plan.read_text())["plan_hash"]
    duty_update = [str(args.repo / "bizhubctl"), "update", "--plan", str(duty_plan), "--approve", duty_hash]
    if cli.REVIEWED_MANIFEST_SHA256:
        # The native worker reads its pause switch with the task account, which the
        # ledger only serves after the offsite drill activates access. A sample never
        # activates, so the worker must stay blocked and never call a model.
        try:
            run(duty_update)
        except RuntimeError as exc:
            assert "cloud_duty_desk failed health verification" in str(exc), exc
        else:
            raise AssertionError("cloud duty reported healthy before access activation")
        status = json.loads((cli.volume("cloud-duty-state") / "cloud_duty_worker_status.json").read_bytes())
        assert (status["status"], status["failure_category"], status["model_invoked"]) == (
            "blocked", "control_unreadable", False), status
        assert cli.cloud_duty_status(cli.installed()["instance"])["status"] == "unhealthy"
    else:
        run(duty_update)
        assert cli.cloud_duty_status(cli.installed()["instance"])["status"] == "healthy"
    duty_env = cli.inspect_container("bizhub-cloud-duty")["Config"]["Env"]
    assert not any("DB_URL" in item or "ROOT_PASSWORD" in item or "ACP_" in item for item in duty_env)
    env = dict(item.split("=", 1) for item in duty_env)
    assert not {"ERPNEXT_API_TOKEN", "ERPNEXT_INGRESS_API_TOKEN", "BIZHUB_GENERIC_LIMITS"} & env.keys()
    assert env["ERPNEXT_READER_AGENT_API_TOKEN"] == config["ERPNEXT_READER_AGENT_API_TOKEN"]
    assert env["ERPNEXT_DUTY_TASK_USER"] == "bizhub-task@" + site
    assert env["ERPNEXT_DUTY_TASK_API_TOKEN"] == config["ERPNEXT_TASK_API_TOKEN"]
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        assigned = api.create_doc("ToDo", {"description": "Synthetic worker round trip",
                                            "allocated_to": "bizhub-task@" + site})["name"]
    with synthetic_task_backend(cli, site) as address:
        run(["docker", "exec", "-e", "ERPNEXT_BASE_URL=" + address, "bizhub-cloud-duty", "python", "-c", """
import asyncio, sys
from backend import worker_main as worker
async def exercise():
    worker.initialize_runtime()
    from backend.modules.platform.message_operations.duty_todo_store import assigned_task
    claim = await assigned_task("next", task_id=sys.argv[1])
    assert claim["status"] == "claimed"
    result = await assigned_task("note", task_id=sys.argv[1], claim_token=claim["claim_token"],
                                 note="Synthetic comment from the duty process")
    assert result["status"] == "recorded" and result["comment"]
asyncio.run(exercise())
""", assigned])
    print("API duty fail-closed before activation, assigned comment written and read back through a leased backend"
          if cli.REVIEWED_MANIFEST_SHA256 else
          "API duty healthy, assigned comment written and read back (no live provider call)", flush=True)
    run([str(args.repo / "bizhubctl"), "update", "--plan", str(args.plan), "--approve", args.plan_hash])
    run(["apt-get", "-qq", "update"])
    run(["apt-get", "-qq", "install", "-y", "restic"])
    recovery = Path(tempfile.mkdtemp(prefix="bizhub-dr-"))
    target = recovery / "target"
    (target / "etc/bizhub").mkdir(parents=True)
    key = recovery / "password"
    cli.write_secure(key, secrets.token_bytes(32).hex().encode())
    settings = f"RESTIC_PASSWORD_FILE={key}\nRESTIC_REPOSITORY={recovery / 'remote'}\n"
    cli.write_secure(cli.ETC / "restic.env", settings.encode())
    cli.write_secure(target / "etc/bizhub/restic.env", settings.encode())
    run(["restic", "init"], env=cli.restic_env(True))
    run(["docker", "exec", "bizhub-runtime", "python", "-c", """
import pathlib,sqlite3
root=pathlib.Path('/var/lib/bizhub-runtime/data')
(root/'agent-team').mkdir(exist_ok=True,parents=True)
(root/'agent-team/model-usage.json').write_text('{"synthetic":8}')
with sqlite3.connect(root/'supervisor_team.db') as db:
    db.execute("create table if not exists sample (body text)")
    db.execute("insert into sample values ('synthetic conversation')")
"""])
    with tempfile.TemporaryDirectory() as prof_tmp:
        prof_file = Path(prof_tmp) / "profile.json"
        prof_file.write_text(json.dumps({"customFormFields": {"Item": ["item_group"]}}), encoding="utf-8")
        prof_res = json.loads(
            run([str(args.repo / "bizhubctl"), "set-profile", str(prof_file)], cwd=args.repo).stdout
        )
        assert prof_res["status"] == "updated", prof_res

    # Phase 5 E2E: offline .pth customer-pack init (preserving live profile_pack), 3-container isolated SQL/page smoke test,
    # live apply + /ext/ & static asset & report verification, new voucher during custom overlay, and Tier-1 custom rollback.
    init_custom = json.loads(run([str(args.repo / "bizhubctl"), "custom", "init"], cwd=args.repo).stdout)
    assert init_custom["status"] == "initialized" and init_custom["preserved_live_profile"] is True, init_custom
    init_profile = json.loads(Path("/etc/bizhub/customer-pack/profile_pack.json").read_text(encoding="utf-8"))
    assert init_profile["customFormFields"] == {"Item": ["item_group"]}, init_profile

    tested_custom = json.loads(run([str(args.repo / "bizhubctl"), "custom", "test"], cwd=args.repo).stdout)
    assert tested_custom["status"] == "tested" and tested_custom["schema_changed"] is False, tested_custom
    assert "Subcontract Schedule" in tested_custom["tested_reports"], tested_custom
    assert "/ext/subcontract-schedule" in tested_custom["tested_routes"], tested_custom
    assert run(["docker", "ps", "-a", "--filter", "name=bizhub-eph-", "--format", "{{.Names}}"]).stdout.strip() == ""

    applied_custom = json.loads(run([str(args.repo / "bizhubctl"), "custom", "apply"], cwd=args.repo).stdout)
    assert applied_custom["status"] == "applied", applied_custom
    assert "customer_pack" in applied_custom["apps_txt"] and "customer_pack" in applied_custom["installed_apps"], applied_custom
    verify_after_custom = json.loads(run([str(args.repo / "bizhubctl"), "verify"], cwd=args.repo).stdout)
    assert verify_after_custom["status"] == "ok", verify_after_custom

    # Unactivated public listener (:8081) must still block /ext/ behind auth_request /_access (403).
    public_ext_status, _ = cli.http_get_text(args.instance_url + "/ext/subcontract-schedule")
    assert public_ext_status == 403, public_ext_status

    erp_front_base = cli.internal_url("bizhub-erp-frontend", 8080)
    guest_status, guest_body = cli.http_get_text(erp_front_base + "/ext/subcontract-schedule")
    assert guest_status in (401, 403) and "ext-schedule-table" not in guest_body, (guest_status, guest_body[:300])
    erp_direct_api = ErpApi(erp_front_base, admin_user, password)
    ext_html = erp_direct_api.get_text("/ext/subcontract-schedule")
    assert "返回工作台 /app/" in ext_html, ext_html[:400]
    report_run = erp_direct_api.call(
        "/api/method/frappe.desk.query_report.run",
        {"report_name": "Subcontract Schedule", "filters": {"company": company}},
    )
    assert isinstance(report_run.get("message"), dict) and "columns" in report_run["message"], report_run

    stock_before_custom = query_ledger_and_stock(site, company)["stock"]["RAW-MAT-01"]
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        # Verify static /assets/customer_pack/ serves through the bizhub-edge gateway proxy as well.
        edge_ext_css = api.get_text("/assets/customer_pack/ext/subcontract-schedule.css")
        assert ".ext-topbar" in edge_ext_css, edge_ext_css[:200]
        custom_window_receipt = add_material_receipt(api, company, flow["raw_warehouse"], 2.0)

    rolled_custom = json.loads(run([str(args.repo / "bizhubctl"), "custom", "rollback"], cwd=args.repo).stdout)
    assert rolled_custom["status"] == "rolled_back" and rolled_custom["tier"] == 1, rolled_custom
    assert "customer_pack" not in rolled_custom["apps_txt"], rolled_custom
    verify_after_rb = json.loads(run([str(args.repo / "bizhubctl"), "verify"], cwd=args.repo).stdout)
    assert verify_after_rb["status"] == "ok", verify_after_rb
    post_custom_rb_ledger = query_ledger_and_stock(site, company)
    assert post_custom_rb_ledger["stock"]["RAW-MAT-01"] == stock_before_custom + 2.0, post_custom_rb_ledger
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        assert api.get_doc("Stock Entry", custom_window_receipt)["docstatus"] == 1
    print("customer-pack offline .pth build, 3-container SQL/page smoke test, apply, and Tier-1 rollback preserved live receipt", flush=True)

    exercise_phase5b_schema_migration_and_fault_injection(
        cli,
        args.repo.resolve(),
        args.plan.resolve(),
        args.plan_hash,
        update_plan,
        update_hash,
        site,
        company,
        admin_user,
        password,
        flow,
    )

    volumes = cli.runtime_snapshot()
    ledger = query_ledger_and_stock(site, company)
    saved = json.loads(run([str(args.repo / "bizhubctl"), "backup", "--rehearsal", "--label", "before-update"]).stdout)
    assert saved["status"] == "ok" and cli.installed()["mode"] == "sample"
    b_code, b_payload = cli.http_get_json(args.instance_url + "/backup-status.json")
    # A backup never opens business: only the explicit approval does, and a rehearsal plan cannot be opened.
    assert b_code == 200 and b_payload.get("site_stage") == "new_install", (b_code, b_payload)
    assert b_payload["local_backup"]["status"] == "ok" and b_payload["alerts"] == [], b_payload

    same_host_drill = json.loads(
        run([str(args.repo / "bizhubctl"), "verify-offsite-drill", "--rehearsal"], cwd=args.repo).stdout
    )
    assert same_host_drill["status"] == "drill_verified" and same_host_drill["drill_mode"] == "same_host_isolated", same_host_drill
    assert same_host_drill["snapshot"] == saved["snapshot"] and len(same_host_drill["receipt"]) == 64, same_host_drill
    assert run(["docker", "ps", "-a", "--filter", "name=bizhub-eph-", "--format", "{{.Names}}"]).stdout.strip() == ""
    print("same-host isolated 3-container offsite restic drill verified and cleaned up", flush=True)
    # Retain source volumes. A new project gets only the repository and approved plan.
    removed = json.loads(
        run(
            [str(args.repo / "bizhubctl"), "uninstall", "--retain-data", "--approve", f"retain-data:{args.plan_hash}"],
            cwd=args.repo,
        ).stdout
    )
    assert removed["status"] == "uninstalled_data_retained", removed
    ps_out = run(["docker", "ps", "-a", "--filter", "name=bizhub-", "--format", "{{.Names}}"]).stdout.strip()
    assert ps_out == "", f"leftover containers after uninstall: {ps_out}"
    volumes_out = run(["docker", "volume", "ls", "--format", "{{.Name}}"]).stdout.splitlines()
    assert "bizhub_db-data" in volumes_out, volumes_out
    assert "bizhub_sites" in volumes_out, volumes_out
    assert Path("/etc/bizhub/company.json").is_file()
    assert Path("/var/lib/bizhub/install-state.json").is_file()
    env = {**os.environ, "BIZHUBCTL_ROOT": str(target)}
    run(update_command, cwd=args.repo, env=env)
    recovery_plan = json.loads(update_plan.read_bytes())
    assert recovery_plan["instance"]["compose_project"] != "bizhub"
    restored = json.loads(run([str(args.repo / "bizhubctl"), "restore", "--rehearsal", "--plan", str(update_plan),
        "--snapshot", saved["snapshot"], "--approve", "restore:" + recovery_plan["plan_hash"] + ":" + saved["snapshot"]],
        cwd=args.repo, env=env).stdout)
    assert restored["status"] == "recovered_paused"
    assert not cli.container_running("bizhub-cloud-duty") and not cli.container_running("bizhub-erp-worker")
    previous_tokens = cli.read_env_file(cli.ETC / "secrets.env")
    cli.ETC = target / "etc/bizhub"
    new_tokens = cli.read_env_file(cli.ETC / "secrets.env")
    for name in ("ERPNEXT_TASK_API_TOKEN", "ERPNEXT_READER_AGENT_API_TOKEN", "ERPNEXT_INGRESS_API_TOKEN", "ERPNEXT_API_TOKEN"):
        assert previous_tokens[name] != new_tokens[name]
    cli.COMPOSE_PROJECT = recovery_plan["instance"]["compose_project"]
    config = json.loads(cli.site_config(recovery_plan).read_bytes())
    assert config["pause_scheduler"] == config["mute_emails"] == 1
    assert config.get("bizhub_profile_pack") == {"customFormFields": {"Item": ["item_group"]}}, config.get("bizhub_profile_pack")
    assert not cli.container_running("bizhub-erp-scheduler")
    print("disaster recovery kept scheduler paused and emails muted", flush=True)
    assert cli.runtime_snapshot() == volumes
    assert query_ledger_and_stock(site, company) == ledger
    with sample_edge() as base:
        api = ErpApi(base, admin_user, password)
        assert api.get_doc("Stock Entry", receipt)["docstatus"] == 1
        assert api.get_text(attachment["file_url"]).encode() == original
        verify_generic_surface(cli, args.repo.resolve(), api)
        # Recheck both protocols on the isolated edge. Public access remains closed.
        check_scopes(cli, api, site, company, flow, args.instance_url, recovered=True)
    print("restic check, empty project restore, restart, login, original and runtime readback passed", flush=True)

    print(
        json.dumps(
            {
                "status": "passed",
                "release_commit": run(["git", "rev-parse", "HEAD"], cwd=args.repo).stdout.strip(),
                "surface": surface,
                "nine_step_flow": flow,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
