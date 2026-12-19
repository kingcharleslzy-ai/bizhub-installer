#!/usr/bin/env python3
"""Initialize a clean generic ERPNext + bizhub_erp site inside erp-backend.

Reads a JSON bootstrap specification from stdin (including passwords so secrets
never appear in process argv or shell history) and invokes Frappe site creation
in-process so passwords are never exposed via child-process argv.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import secrets
import string
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path


BENCH_DIR = Path("/home/frappe/frappe-bench")
BENCH_PY = str(BENCH_DIR / "env/bin/python")
SITES_DIR = BENCH_DIR / "sites"
READONLY_DB_USER = "bizhub_ai_ro"
DB_HOST = "db"
DB_PORT = 3306
SITE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,252}$")
DB_NAME_RE = re.compile(r"^[A-Za-z0-9_]+$")

CURRENCY_COUNTRIES = {
    "CNY": "China",
    "USD": "United States",
    "EUR": "Germany",
    "GBP": "United Kingdom",
    "JPY": "Japan",
    "SGD": "Singapore",
    "HKD": "Hong Kong",
}


def run_bench(args: list[str], *, cwd: Path = BENCH_DIR, timeout: int = 600) -> None:
    proc = subprocess.run(args, cwd=str(cwd), text=True, capture_output=True, check=False, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"command {' '.join(args[:4])} failed: {detail[-2000:]}")


def clean_abbr(brand_mark: str) -> str:
    letters = re.sub(r"[^A-Za-z0-9]", "", brand_mark or "").upper()
    return letters[:6] if len(letters) >= 2 else "BZH"


def _redact_secrets(text: str, values: list[str]) -> str:
    redacted = text
    for secret in values:
        if secret:
            redacted = redacted.replace(secret, "***")
    return redacted


def read_site_db_name(site: str, *, sites_dir: Path = SITES_DIR) -> str:
    if not SITE_NAME_RE.fullmatch(site) or ".." in site:
        raise ValueError("invalid ERPNext site name")
    site_config = sites_dir / site / "site_config.json"
    if not site_config.is_file():
        raise RuntimeError(f"site_config.json is missing for site {site}")
    cfg = json.loads(site_config.read_text(encoding="utf-8"))
    db_name = str(cfg.get("db_name") or "").strip()
    if not DB_NAME_RE.fullmatch(db_name):
        raise ValueError("invalid ERPNext site db_name in site_config.json")
    return db_name


READONLY_SQL_BLOCKED_MODULES = frozenset({"Core", "Desk", "Email", "Integrations", "Website", "Workflow", "Custom", "Printing", "Automation", "Social", "Payroll"})
READONLY_SQL_DENIED_TABLES = frozenset({
    "__Auth", "__global_search", "__UserSettings", "tabToDo", "tabSingles", "tabSeries", "tabSessions", "tabDefaultValue",
    "tabDocType", "tabDocPerm", "tabCustom DocPerm", "tabDocField", "tabCustom Field", "tabProperty Setter", "tabUser",
    "tabUser Permission", "tabHas Role", "tabRole", "tabRole Profile", "tabModule Profile", "tabDocShare", "tabNote",
    "tabFile", "tabComment", "tabVersion", "tabActivity Log", "tabAccess Log", "tabError Log", "tabScheduled Job Log",
    "tabEmail Account", "tabEmail Queue", "tabEmail Queue Recipient", "tabCommunication", "tabNotification Log",
    "tabConnected App", "tabToken Cache", "tabSocial Login Key", "tabIntegration Request", "tabServer Script",
    "tabPrepared Report", "tabAPI Request Log", "tabSalary Slip", "tabSalary Structure", "tabSalary Structure Assignment",
    "tabSalary Component", "tabPayroll Entry", "tabPayroll Employee Detail", "tabAdditional Salary", "tabEmployee",
    "tabEmployee External Work History", "tabEmployee Internal Work History", "tabEmployee Education",
    "tabEmployee Benefit Application", "tabEmployee Benefit Claim", "tabEmployee Tax Exemption Declaration",
})
READONLY_SQL_DENIED_PREFIXES = ("oauth", "webhook", "salary ", "payroll ", "user ", "email ", "token ")
READONLY_SQL_DENIED_TABLES_LOWER = frozenset(t.lower() for t in READONLY_SQL_DENIED_TABLES)


def discover_readonly_sql_tables(cur, db_name: str) -> tuple[str, ...]:
    """Discover physical business main + child (istable=1) + custom business tables while excluding sensitive tables."""
    if not DB_NAME_RE.fullmatch(db_name):
        raise ValueError("invalid identifier")
    cur.execute("SELECT TABLE_NAME FROM information_schema.TABLES WHERE TABLE_SCHEMA = %s AND TABLE_TYPE = 'BASE TABLE' AND TABLE_NAME LIKE 'tab%%'", (db_name,))
    physical = {str(row[0]) for row in (cur.fetchall() or ()) if row and row[0]}
    cur.execute(f"SELECT name, IFNULL(module, '') FROM `{db_name}`.`tabDocType` WHERE IFNULL(issingle, 0) = 0 AND IFNULL(is_virtual, 0) = 0")
    allowed: list[str] = []
    for row in cur.fetchall() or ():
        dt_name, module = str(row[0] or "").strip(), str(row[1] or "").strip()
        dt_lower, tname = dt_name.lower(), f"tab{dt_name}"
        if (not dt_name or "`" in tname or any(ord(ch) < 32 or ord(ch) == 127 for ch in tname)
                or module in READONLY_SQL_BLOCKED_MODULES or dt_lower.startswith(READONLY_SQL_DENIED_PREFIXES)
                or bool(re.search(r"\b(?:token|secret|password|apikey|api_key)\b", dt_lower))
                or tname.lower() in READONLY_SQL_DENIED_TABLES_LOWER or tname not in physical):
            continue
        allowed.append(tname)
    unique_sorted = tuple(sorted(set(allowed)))
    if not unique_sorted:
        raise RuntimeError("no eligible business tables discovered for read-only SQL")
    return unique_sorted


def verify_readonly_grants(grants, db_name, allowed_tables, ro_user=READONLY_DB_USER):
    if not DB_NAME_RE.fullmatch(db_name) or not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid identifier")
    account = rf"[`']{ro_user}[`']@[`']%[`']"
    expected = {f"GRANT SELECT ON `{db_name}`.`{table}`" for table in allowed_tables}
    for line in grants:
        prefix, sep, suffix = line.strip().rstrip(";").partition(" TO ")
        if prefix == "GRANT USAGE ON *.*" and re.fullmatch(account + r"(?: IDENTIFIED (?:BY PASSWORD|VIA) .+)?", suffix):
            if " WITH " not in suffix and "GRANT OPTION" not in suffix:
                continue
        if not sep or not re.fullmatch(account, suffix) or prefix not in expected:
            raise RuntimeError("unexpected read-only grants")
        expected.remove(prefix)
    if expected:
        raise RuntimeError("missing business table read-only privilege")


def ensure_readonly_db_user(
    site: str,
    db_root_password: str,
    ro_password: str,
    *,
    db_host: str = DB_HOST,
    db_port: int = DB_PORT,
    ro_user: str = READONLY_DB_USER,
    sites_dir: Path = SITES_DIR,
) -> dict[str, object]:
    """Idempotently provision business-table-scoped SELECT user bizhub_ai_ro@'%'.

    Grants SELECT dynamically on business main, child (istable=1), and custom business tables
    while strictly excluding auth, session, token, system, and payroll tables.
    """
    if not db_root_password:
        raise RuntimeError("missing MariaDB root password")
    if not ro_password or len(ro_password) < 16 or any(ord(ch) < 32 or ord(ch) == 127 for ch in ro_password):
        raise ValueError("invalid read-only database password")
    if not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid read-only database username")
    db_name = read_site_db_name(site, sites_dir=sites_dir)

    import pymysql

    secrets_to_hide = [db_root_password, ro_password]
    try:
        root_conn = pymysql.connect(
            host=db_host, port=int(db_port), user="root", password=db_root_password,
            charset="utf8mb4", connect_timeout=10, read_timeout=30, write_timeout=30, autocommit=True,
        )
        try:
            with root_conn.cursor() as cur:
                allowed_tables = discover_readonly_sql_tables(cur, db_name)
                cur.execute("CREATE USER IF NOT EXISTS %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("ALTER USER %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("REVOKE ALL PRIVILEGES, GRANT OPTION FROM %s@%s", (ro_user, "%"))
                for table in allowed_tables:
                    cur.execute(f"GRANT SELECT ON `{db_name}`.`{table}` TO %s@%s", (ro_user, "%"))
                cur.execute("FLUSH PRIVILEGES")
                cur.execute("SHOW GRANTS FOR %s@%s", (ro_user, "%"))
                grants = [str(row[0]) for row in cur.fetchall() if row]
        finally:
            root_conn.close()
        verify_readonly_grants(grants, db_name, allowed_tables, ro_user)
        verify_readonly_connection(db_name, ro_password, allowed_tables, db_host, db_port, ro_user)
    except Exception as exc:
        raise RuntimeError(
            f"failed to ensure read-only MariaDB user: {_redact_secrets(str(exc), secrets_to_hide)}"
        ) from None

    return {
        "status": "ok",
        "site": site,
        "readonly_db_user": ro_user,
        "readonly_db_name": db_name,
        "readonly_db_host": db_host,
        "readonly_db_port": int(db_port),
        "readonly_table_count": len(allowed_tables),
    }


def verify_readonly_connection(db_name: str, ro_password: str, allowed_tables: tuple[str, ...],
                               db_host: str = DB_HOST, db_port: int = DB_PORT, ro_user: str = READONLY_DB_USER) -> None:
    import pymysql

    ro_conn = pymysql.connect(host=db_host, port=int(db_port), user=ro_user, password=ro_password, database=db_name,
                              charset="utf8mb4", connect_timeout=10, read_timeout=15, write_timeout=15, client_flag=0, autocommit=True)
    try:
        with ro_conn.cursor() as cur:
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            verify_readonly_grants([str(item[0]) for item in cur.fetchall() if item], db_name, allowed_tables, ro_user)
            for table in ("tabUser", "__Auth", "tabSingles", "tabSessions"):
                try:
                    cur.execute(f"SELECT 1 FROM `{table}` LIMIT 0")
                except pymysql.MySQLError as exc:
                    if exc.args[0] == 1142:
                        continue
                    raise
                raise RuntimeError("sensitive table is accessible")
    finally:
        ro_conn.close()


# Minimal standard ERPNext v16 DocTypes needed by generic read-only screens & drill-downs.
VIEWER_READABLE = (
    "Company", "Sales Order", "Delivery Note", "Sales Invoice", "Purchase Order", "Purchase Receipt",
    "Purchase Invoice", "Stock Entry", "Payment Entry", "Journal Entry", "Customer", "Supplier",
    "Item", "Item Group", "Warehouse", "UOM", "Batch", "Bin", "Account", "Bank Account",
    "Mode of Payment", "GL Entry", "Payment Ledger Entry", "Stock Ledger Entry",
    "Stock Reconciliation", "Serial and Batch Bundle", "Bank Transaction",
)
READER_SERVICE_DOCTYPES = (
    *VIEWER_READABLE, "Communication", "File", "Report", "Quotation", "Material Request",
    "BOM", "Work Order", "Cost Center", "Project", "Price List", "Item Price", "Address", "Contact",
)
READONLY_VIEWER_ROLES = (
    ("BizHub 只读查看", 0),
    ("BizHub 只读查询", 1),
)
RESERVED_SERVICE_SLUGS = frozenset({
    "bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway",
})
FORBIDDEN_PROFILE_TOKENS = (
    "apikey", "apisecret", "secret", "password", "passwd", "token", "privatekey",
    "cookie", "encryptionkey", "livebooks", "aiwindow",
    "serverscriptenabled", "maintenancemode", "pausescheduler", "muteemails", "developermode",
)
PROFILE_SECRET_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----|\bsk-[A-Za-z0-9_-]{8,}\b|"
    r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b|\bAKIA[0-9A-Z]{16}\b|"
    r"(?i:\b(?:bearer|token)\s+[A-Za-z0-9:._~+/=-]{8,})|(?i:\bsid=[A-Za-z0-9._~+/=-]{8,})|"
    r"https?://[^/\s:@]+:[^/\s@]+@"
)
KNOWN_VIEW_PERMISSIONS = frozenset({
    "attention.read", "attention.write", "sales.read", "sales.write", "procurement.read", "procurement.write",
    "inventory.read", "inventory.write", "production.read", "production.write", "finance.read", "finance.write",
    "hr.read", "hr.write", "office.read", "office.write", "settings.read", "settings.write",
    "system.admin", "chat.use",
})

# Business blocks a profile can switch on. Without enabledBlocks every block stays on, exactly as before.
BLOCK_NAME_RE = re.compile(r"[a-z][a-z0-9_.]{0,63}")
HR_BLOCK = "hr"


def validate_profile_pack(data: object, *, allow_null_patch: bool = False) -> dict[str, object]:
    """Concise pure-data check rejecting credentials and runtime control flags."""
    if not isinstance(data, dict) or len(json.dumps(data, ensure_ascii=False).encode("utf-8")) > 256 * 1024:
        raise ValueError("profile pack must be a JSON object <= 256 KiB")

    def check_node(node: object, depth: int) -> None:
        if depth > 12:
            raise ValueError("profile pack nesting too deep")
        if isinstance(node, dict):
            for key, val in node.items():
                if not isinstance(key, str) or not key.strip() or len(key) > 140 or any(ord(c) < 32 or ord(c) == 127 for c in key):
                    raise ValueError(f"invalid profile pack key: {key!r}")
                collapsed = re.sub(r"[^a-z0-9]+", "", key.lower())
                if collapsed in {"sid", "dbname", "dbuser", "dbhost", "dbport"} or any(tok in collapsed for tok in FORBIDDEN_PROFILE_TOKENS):
                    raise ValueError(f"forbidden secret or internal state key in profile pack: {key}")
                if PROFILE_SECRET_RE.search(key):
                    raise ValueError("secret material rejected in profile pack")
                if val is None and allow_null_patch:
                    continue
                check_node(val, depth + 1)
        elif isinstance(node, list):
            if len(node) > 512 or any(item is None for item in node):
                raise ValueError("invalid profile pack list")
            for item in node:
                check_node(item, depth + 1)
        elif isinstance(node, str):
            if any(ord(c) < 32 and c not in "\n\r\t" for c in node) or PROFILE_SECRET_RE.search(node):
                raise ValueError("secret or control character rejected in profile pack")
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError("non-finite float in profile pack")
        elif not isinstance(node, (bool, int)):
            raise ValueError("unsupported profile pack value")

    check_node(data, 0)
    custom_fields = data.get("customFormFields")
    if custom_fields is not None:
        if not isinstance(custom_fields, dict):
            raise ValueError("customFormFields must map DocType to field names")
        for dt, fields in custom_fields.items():
            if fields is None and allow_null_patch:
                continue
            if not isinstance(fields, list) or not all(isinstance(f, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,139}", f) for f in fields):
                raise ValueError(f"invalid customFormFields entry for {dt}")
    blocks = data.get("enabledBlocks")
    if blocks is not None and (not isinstance(blocks, list) or not 1 <= len(blocks) <= 64 or len(set(blocks)) != len(blocks)
                               or not all(isinstance(b, str) and BLOCK_NAME_RE.fullmatch(b) for b in blocks)):
        raise ValueError("enabledBlocks must list 1-64 unique block names (lowercase letters, digits, '_' or '.'); "
                         "omit it to keep every block on")
    scan_direct = data.get("scanDirectSubmit")
    if scan_direct is not None and not isinstance(scan_direct, bool):
        raise ValueError("scanDirectSubmit must be true or false")
    glossary = data.get("customGlossary")
    if glossary is not None and (not isinstance(glossary, str) or len(glossary) > 10000):
        raise ValueError("customGlossary must be a string <= 10000 characters")
    views = data.get("customViews")
    if views is not None:
        if not isinstance(views, list) or len(views) > 64:
            raise ValueError("customViews must be a list of <= 64 views")
        seen_ids, seen_routes = set(), set()
        req_keys = {"view_id", "title", "route_path", "nav", "permissions", "sources"}
        allowed_keys = req_keys | {"description", "aliases", "hints"}
        for entry in views:
            if not isinstance(entry, dict) or not (req_keys <= set(entry) <= allowed_keys):
                raise ValueError("invalid customViews entry keys")
            vid, route, title = entry["view_id"], entry["route_path"], entry["title"]
            nav, perms, sources = entry["nav"], entry["permissions"], entry["sources"]
            if (not isinstance(vid, str) or not re.fullmatch(r"^[a-z][a-z0-9._-]{1,79}$", vid) or vid in seen_ids
                    or not isinstance(title, str) or not (1 <= len(title.strip()) <= 80)
                    or not isinstance(route, str) or ".." in route or "//" in route or route in seen_routes
                    or not re.fullmatch(r"^/ext/[A-Za-z0-9][A-Za-z0-9_-]*(?:/[A-Za-z0-9][A-Za-z0-9_-]*){0,3}$", route)
                    or not isinstance(nav, dict) or nav.get("group") not in {"日常", "业务", "系统"}
                    or not isinstance(nav.get("label"), str) or not (1 <= len(nav["label"].strip()) <= 40)
                    or not isinstance(perms, list) or not perms or not set(perms) <= KNOWN_VIEW_PERMISSIONS
                    or not isinstance(sources, list) or not (1 <= len(sources) <= 16)):
                raise ValueError(f"invalid customViews definition: {vid!r}")
            for src in sources:
                if (not isinstance(src, dict) or src.get("kind") not in {"report", "list"}
                        or not isinstance(src.get("id"), str) or not isinstance(src.get("title"), str)
                        or not isinstance(src.get("filters"), dict) or not isinstance(src.get("params"), list)
                        or (src["kind"] == "report" and not str(src.get("report_name") or "").strip())
                        or (src["kind"] == "list" and not str(src.get("doctype") or "").strip())):
                    raise ValueError(f"invalid customViews source in {vid!r}")
            seen_ids.add(vid)
            seen_routes.add(route)
    return data


def _merge_profile_dict(base: dict[str, object], patch: dict[str, object]) -> dict[str, object]:
    merged = dict(base)
    for key, value in patch.items():
        if value is None:
            merged.pop(key, None)
        elif isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _merge_profile_dict(merged[key], value)  # type: ignore[arg-type]
        else:
            merged[key] = value
    return merged


def hr_block_enabled(pack: object) -> bool:
    """Only an explicit hr entry installs the HR app; a missing enabledBlocks never does."""
    blocks = pack.get("enabledBlocks") if isinstance(pack, dict) else None
    return isinstance(blocks, list) and HR_BLOCK in blocks


def require_hr_app_code() -> None:
    apps_txt = SITES_DIR / "apps.txt"
    if not apps_txt.is_file() or "hrms" not in apps_txt.read_text(encoding="utf-8").splitlines():
        raise RuntimeError("the hr block needs the hrms app, which this image does not ship")


def install_hr_app(site: str, pack: object, installed: object = ()) -> bool:
    """Install the bundled HR app once the profile enables the hr block. Never uninstalls it."""
    if not hr_block_enabled(pack) or "hrms" in installed:  # type: ignore[operator]
        return False
    require_hr_app_code()
    run_bench(["bench", "--site", site, "install-app", "hrms"])
    return True


def merge_profile_pack(existing: object, patch: dict[str, object]) -> dict[str, object]:
    validate_profile_pack(patch, allow_null_patch=True)
    base = dict(validate_profile_pack(existing)) if isinstance(existing, dict) else {}
    return validate_profile_pack(_merge_profile_dict(base, patch))


def _query_schema(frappe) -> tuple[list[tuple[object, ...]], str]:
    columns = frappe.db.sql(
        "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "ORDER BY TABLE_NAME,ORDINAL_POSITION"
    )
    if not columns:
        raise RuntimeError("cannot verify schema")
    return columns, hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest()


def service_accounts(spec, *, provision):
    import frappe
    from frappe.core.doctype.user.user import generate_keys
    from frappe.permissions import add_permission, update_permission_property
    from frappe.utils.password import get_decrypted_password, set_encrypted_password

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("review existing server scripts before upgrading")
        if spec.get("legacy_gateway"):
            from frappe.utils.password import remove_encrypted_password

            key = frappe.db.get_value("User", "Administrator", "api_key")
            if key:
                installed = get_decrypted_password("User", "Administrator", fieldname="api_secret")
                if not secrets.compare_digest(spec["legacy_gateway"], f"{key}:{installed}"):
                    raise RuntimeError("legacy maintenance key no longer matches")
                frappe.db.set_value("User", "Administrator", "api_key", None)
                remove_encrypted_password("User", "Administrator", fieldname="api_secret")
                frappe.clear_cache(user="Administrator")
            frappe.db.set_single_value("System Settings", "enable_mcp", 1)
        if not frappe.db.get_single_value("System Settings", "enable_mcp"):
            raise RuntimeError("native MCP disabled")
        result = {"status": "ok"}
        identities = (
            ("bizhub-readonly", "BizHub 只读查询", READER_SERVICE_DOCTYPES, "reader_api_token"),
            ("bizhub-task", "BizHub 任务服务", ("ToDo", "Comment"), "task_api_token"),
            ("bizhub-ingress", "BizHub 收件服务", ("Company", "Communication", "File"), "ingress_api_token"),
            ("bizhub-direct", "BizHub 直投收件", ("Company", "Communication", "File"), "direct_api_token"),
            ("bizhub-gateway", "BizHub 身份核验", ("User",), "api_token"),
        )
        for slug, role, raw_tables, key in identities:
            tables = tuple(t for t in raw_tables if frappe.db.exists("DocType", t))
            email = f"{slug}@{site}"
            if (spec.get("action") == "rekey" and key in {"ingress_api_token", "direct_api_token"}
                    and not frappe.db.exists("User", email)):
                result["legacy_identities" if key == "ingress_api_token" else "legacy_direct"] = True
                continue
            if provision and spec.get("action") != "rekey":
                if not frappe.db.exists("Role", role):
                    frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": 1}).insert()
                for table in tables:
                    if not frappe.db.exists("Custom DocPerm", {"parent": table, "role": role}):
                        add_permission(table, role)
                        if key in {"ingress_api_token", "direct_api_token"} and table == "Communication":
                            update_permission_property(table, role, 0, "write", 1)
                            update_permission_property(table, role, 0, "create", 1)
                        if key in {"ingress_api_token", "direct_api_token"} and table == "File":
                            update_permission_property(table, role, 0, "create", 1)
                    if key == "reader_api_token":
                        if not frappe.db.get_value("Custom DocPerm", {"parent": table, "role": role, "permlevel": 0, "if_owner": 0}, "report"):
                            update_permission_property(table, role, 0, "report", 1)
                    if key == "task_api_token":
                        for grant in ("create", "write"):
                            if frappe.db.get_value("Custom DocPerm", {"parent": table, "role": role}, grant):
                                update_permission_property(table, role, 0, grant, 0)
                if not frappe.db.exists("User", email):
                    frappe.get_doc({"doctype": "User", "email": email, "first_name": slug,
                                    "username": slug, "user_type": "System User", "enabled": 1,
                                    "send_welcome_email": 0, "roles": [{"role": role}]}).insert()
                if key in {"reader_api_token", "ingress_api_token", "direct_api_token"}:
                    company = spec["legal_name"]
                    if not frappe.db.exists("User Permission", {"user": email, "allow": "Company", "for_value": company}):
                        frappe.get_doc({"doctype": "User Permission", "user": email, "allow": "Company",
                                        "for_value": company, "apply_to_all_doctypes": 1}).insert()
                frappe.clear_cache(user=email)
            doc = frappe.get_doc("User", email)
            if key == "ingress_api_token" and spec.get("imap_intake_enabled") and frappe.db.exists("Role", "Super Email User"):
                if "Super Email User" not in {row.role for row in doc.roles}:
                    doc.append("roles", {"role": "Super Email User"})
                    doc.save(ignore_permissions=True)
                    frappe.db.commit()
                    frappe.clear_cache(user=email)
                    doc.reload()
            if key == "ingress_api_token":
                if not doc.enabled or {row.role for row in doc.roles} not in ({role}, {role, "Super Email User"}):
                    raise RuntimeError("service role mismatch, review grants")
            elif not doc.enabled or {row.role for row in doc.roles} != {role}:
                raise RuntimeError("service role mismatch, review grants")
            if key in {"reader_api_token", "ingress_api_token", "direct_api_token"}:
                permitted = frappe.get_all("User Permission", filters={"user": email, "allow": "Company"},
                                           fields=["for_value", "apply_to_all_doctypes"])
                if len(permitted) != 1 or not permitted[0].apply_to_all_doctypes:
                    raise RuntimeError("missing exclusive company restriction")
                if spec.get("legal_name", permitted[0].for_value) != permitted[0].for_value:
                    raise RuntimeError("wrong service company")
            for table in tables:
                if not frappe.has_permission(table, "read", user=email):
                    raise RuntimeError("missing service access")
            for table in VIEWER_READABLE:
                if any(frappe.has_permission(table, action, user=email)
                       for action in ("create", "write", "delete", "submit", "cancel", "amend")):
                    raise RuntimeError("service account has business write authority")
            if provision and spec.get("action") == "rekey":
                if not doc.api_key:
                    raise RuntimeError("missing source service key")
                set_encrypted_password("User", email, secrets.token_hex(24), fieldname="api_secret")
            elif provision and not doc.api_key:
                generate_keys(email)
                doc.reload()
            secret = get_decrypted_password("User", email, fieldname="api_secret")
            if not secret or not doc.api_key:
                raise RuntimeError("service credentials unavailable")
            token = f"{doc.api_key}:{secret}"
            if provision:
                result[key] = token
            elif key in spec and not secrets.compare_digest(token, spec[key]):
                raise RuntimeError("wrong service credentials")
        if provision and spec.get("action") != "rekey":
            write_actions = ("create", "write", "delete", "submit", "cancel", "amend")
            for role, desk_access in READONLY_VIEWER_ROLES:
                if not frappe.db.exists("Role", role):
                    frappe.get_doc({"doctype": "Role", "role_name": role, "desk_access": desk_access}).insert()
                if role == "BizHub 只读查看" and frappe.db.get_value("Role", role, "desk_access"):
                    frappe.db.set_value("Role", role, "desk_access", 0)
                    frappe.clear_document_cache("Role", role)
                for table in VIEWER_READABLE:
                    if not frappe.db.exists("Custom DocPerm", {"parent": table, "role": role, "permlevel": 0, "if_owner": 0}):
                        add_permission(table, role)
                    rows = frappe.get_all(
                        "Custom DocPerm",
                        filters={"parent": table, "role": role, "permlevel": 0, "if_owner": 0},
                        fields=["read", *write_actions],
                    )
                    if not rows or not all(row.get("read") for row in rows):
                        raise RuntimeError("missing read-only viewer access")
                    if any(row.get(action) for row in rows for action in write_actions):
                        raise RuntimeError("read-only viewer role has write authority")
            readonly_email = f"bizhub-readonly@{site}"
            frappe.clear_cache(user=readonly_email)
            for table in VIEWER_READABLE:
                if any(frappe.has_permission(table, action, user=readonly_email) for action in write_actions):
                    raise RuntimeError("service account has business write authority")
        if provision:
            frappe.db.commit()
        return result
    finally:
        frappe.destroy()


def evidence(spec):
    """Never use counts or a timestamp as proof of an unchanged ledger."""
    import frappe
    from frappe.utils.password import get_decrypted_password

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        if not frappe.db.exists("Company", spec["legal_name"]):
            raise RuntimeError("wrong company")
        if frappe.db.get_value("Company", spec["legal_name"], "default_currency") != spec["currency"]:
            raise RuntimeError("currency mismatch")
        if frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("active scripts require maintenance review")
        submittable = frappe.get_all("DocType", filters={"is_submittable": 1}, pluck="name")
        if not submittable:
            raise RuntimeError("missing submittable types")
        tables = set(submittable) | {"Communication", "ToDo", "Comment", "File", "GL Entry",
                                    "Stock Ledger Entry", "Company", "User Permission", "Has Role",
                                    "DocShare", "Custom DocPerm", "Account", "Warehouse"}
        rows = {}
        for table in sorted(tables):
            if any(ord(c) < 32 for c in table) or chr(96) in table:
                raise RuntimeError("invalid table")
            digest = hashlib.sha256()
            quote = chr(96)
            count = 0
            submitted = 0
            for row in frappe.db.sql(f"SELECT * FROM {quote}tab{table}{quote} ORDER BY name",
                                     as_dict=True, as_iterator=True):
                digest.update(json.dumps(row, default=str, sort_keys=True).encode() + b"\n")
                count += 1
                submitted += int(row.get("docstatus") == 1)
            rows[table] = [count, submitted, digest.hexdigest()]
        files = {}
        for tree in ("public/files", "private/files"):
            root = SITES_DIR / site / tree
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise RuntimeError("linked attachment")
                if path.is_file():
                    with path.open("rb") as f:
                        files[str(path.relative_to(SITES_DIR / site))] = hashlib.file_digest(f, "sha256").hexdigest()
        if spec.get("decrypt"):
            for slug in ("bizhub-task", "bizhub-readonly", "bizhub-gateway", "bizhub-ingress", "bizhub-direct"):
                if slug in {"bizhub-ingress", "bizhub-direct"} and not frappe.db.exists("User", f"{slug}@{site}"):
                    continue
                if not get_decrypted_password("User", f"{slug}@{site}", fieldname="api_secret"):
                    raise RuntimeError("unreadable service credential")
        _, schema_sha = _query_schema(frappe)
        coverage = {}
        if spec.get("whole_database"):
            tables_raw = frappe.db.sql("SELECT TABLE_NAME FROM information_schema.TABLES "
                                       "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME")
            for (table,) in tables_raw:
                escaped = table.replace(chr(96), chr(96) * 2)
                value = frappe.db.sql(f"CHECKSUM TABLE {chr(96)}{escaped}{chr(96)} EXTENDED")
                if len(value) != 1 or value[0][1] is None:
                    raise RuntimeError("incomplete database checksum")
                coverage[table] = int(value[0][1])
            if not {"tabCustomer", "tabItem", "tabCommunication", "tabFile", "tabSingles", "__Auth"} <= coverage.keys():
                raise RuntimeError("missing database tables")
            singles = frappe.db.sql("SELECT doctype,field,value FROM tabSingles "
                                    "WHERE NOT (doctype='System Settings' AND field IN ('modified','modified_by')) "
                                    "ORDER BY doctype,field,value")
            coverage["settings_digest"] = hashlib.sha256(json.dumps(singles, default=str).encode()).hexdigest()
        return {"coverage": coverage, "site": site, "currency": spec["currency"], "rows": rows, "files": files,
                "schema": schema_sha, "apps": sorted(frappe.get_installed_apps()), "framework": frappe.__version__}
    finally:
        frappe.destroy()


def schema_digest(spec: dict[str, object]) -> dict[str, str]:
    import frappe

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        _, digest = _query_schema(frappe)
        return {"site": site, "schema": digest}
    finally:
        frappe.destroy()


def recover(spec):
    import frappe
    from frappe.commands.site import restore
    from frappe.installer import update_site_config

    site = spec["site"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    config = SITES_DIR / site / "site_config.json"
    saved = json.loads(Path(spec["config"]).read_text())
    if not saved.get("encryption_key"):
        raise RuntimeError("missing site encryption key")
    profile_pack = None
    if spec.get("profile_pack"):
        pack_path = Path(spec["profile_pack"])
        if pack_path.is_symlink() or not pack_path.is_file():
            raise RuntimeError("invalid profile_pack recovery file")
        profile_pack = validate_profile_pack(json.loads(pack_path.read_text(encoding="utf-8")))
    args = [spec["db"], "--db-root-username", "root", "--db-root-password", spec["db_root_password"],
            "--with-public-files", spec["public"], "--with-private-files", spec["private"]]
    if spec["db"].endswith("-enc.sql.gz"):
        args.extend(["--encryption-key", saved["backup_encryption_key"]])
    restore.main(args=args, obj=frappe._dict(sites=[site], force=False, verbose=False, profile=False),
                 standalone_mode=False)
    credentials = json.loads(config.read_text())
    for stale_key in ("bizhub_ai_window", "bizhub_live_books", "bizhub_profile_pack", "installed_apps"):
        credentials.pop(stale_key, None)
        saved.pop(stale_key, None)
    credentials.update(saved)
    credentials.update(maintenance_mode=1, server_script_enabled=0)
    if spec["disaster"]:
        credentials.update(mute_emails=1, pause_scheduler=1)
    config.write_text(json.dumps(credentials))
    if profile_pack is not None:
        frappe.init(site=site)
        try:
            update_site_config("bizhub_profile_pack", profile_pack, site_config_path=str(config))
        finally:
            frappe.destroy()
    return {"status": "ok"}


def _resolve_target_erp_user(raw_user: object, site: str) -> str:
    user = str(raw_user or "Administrator").strip()
    if not user:
        user = "Administrator"
    elif user.lower() == "administrator":
        user = "Administrator"
    elif "@" not in user:
        user = f"{user}@{site}"
    slug = user.lower().split("@", 1)[0]
    if slug in {"guest", *RESERVED_SERVICE_SLUGS}:
        raise ValueError(f"cannot manage external AI API key on reserved identity: {user}")
    return user


def manage_ai_access(spec: dict[str, object]) -> dict[str, object]:
    """Issue, revoke, or inspect native ERPNext API keys on a standard administrator/developer/staff account."""
    import frappe
    from frappe.core.doctype.user.user import generate_keys
    from frappe.utils.password import get_decrypted_password, remove_encrypted_password

    site = str(spec["site"])
    action = spec["action"]
    target_user = _resolve_target_erp_user(spec.get("user"), site)
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        if action == "ai_access_issue":
            if not frappe.db.exists("User", target_user):
                raise RuntimeError(f"ERPNext user does not exist: {target_user}")
            doc = frappe.get_doc("User", target_user)
            if not doc.enabled:
                raise RuntimeError(f"ERPNext user is disabled: {target_user}")
            secret = generate_keys(target_user)["api_secret"]
            api_key = str(frappe.db.get_value("User", target_user, "api_key") or "").strip()
            if not api_key or not secret:
                raise RuntimeError("failed to generate native API key")
            frappe.clear_cache(user=target_user)
            frappe.db.commit()
            return {"status": "ok", "user": target_user, "ai_api_token": f"{api_key}:{secret}"}
        if action == "ai_access_revoke":
            if frappe.db.exists("User", target_user):
                frappe.db.set_value("User", target_user, "api_key", None, update_modified=False)
                remove_encrypted_password("User", target_user, fieldname="api_secret")
                frappe.clear_cache(user=target_user)
                frappe.db.commit()
            return {"status": "revoked", "user": target_user}
        if action == "ai_access_status":
            exists = bool(frappe.db.exists("User", target_user))
            api_key = str(frappe.db.get_value("User", target_user, "api_key") or "").strip() if exists else ""
            has_secret = bool(api_key and get_decrypted_password("User", target_user, fieldname="api_secret", raise_exception=False))
            return {"status": "ok", "user": target_user, "account_present": exists, "has_api_key": has_secret}
        raise ValueError(f"unsupported ai_access action: {action}")
    finally:
        frappe.destroy()


def update_profile_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import update_site_config

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    try:
        before = json.loads(config_path.read_text(encoding="utf-8"))
        patch = spec.get("patch")
        if not isinstance(patch, dict):
            raise ValueError("profile patch must be a JSON object")
        merged = merge_profile_pack(before.get("bizhub_profile_pack"), patch)
        if hr_block_enabled(merged):
            require_hr_app_code()
        update_site_config("bizhub_profile_pack", merged, site_config_path=str(config_path))
        if json.loads(config_path.read_text(encoding="utf-8")).get("bizhub_profile_pack") != merged:
            raise RuntimeError("profile pack writeback verification failed")
        frappe.connect()
        frappe.clear_cache()
        installed = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    hr_installed = install_hr_app(site, merged, installed)
    digest = hashlib.sha256(
        json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"status": "updated", "site": site, "keys": sorted(merged.keys()), "profile_sha256": digest,
            "hr_app_installed": hr_installed}


def raise_duty_alert(spec: dict[str, object]) -> dict[str, object]:
    """One open duty-desk ToDo per backup alert; never touches ledger documents."""
    import frappe

    site = str(spec["site"])
    message = str(spec.get("message") or "").strip()
    if not message or len(message) > 1000:
        raise ValueError("duty alert message required")
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        user = f"bizhub-task@{site}"
        description = "【备份提醒】" + message
        if frappe.db.exists("ToDo", {"allocated_to": user, "status": "Open", "description": description}):
            return {"status": "exists"}
        frappe.get_doc({"doctype": "ToDo", "allocated_to": user, "status": "Open", "priority": "High",
                        "description": description, "assigned_by": "Administrator"}).insert(ignore_permissions=True)
        frappe.db.commit()
        return {"status": "raised"}
    finally:
        frappe.destroy()


def create_site_in_process(site: str, db_root_password: str, admin_password: str) -> None:
    """Create the ERPNext site in-process via Click so passwords never appear in argv."""
    script = r"""
import json, os, sys
import frappe
from frappe.commands.site import new_site

payload = json.loads(sys.stdin.read())
os.chdir("/home/frappe/frappe-bench/sites")
ctx_obj = frappe._dict(sites=[], force=True, verbose=False, profile=False)
new_site.main(
    args=[
        payload["site"],
        "--db-host", "db",
        "--db-port", "3306",
        "--db-root-username", "root",
        "--db-root-password", payload["db_root_password"],
        "--admin-password", payload["admin_password"],
        "--no-mariadb-socket",
        "--force",
    ],
    obj=ctx_obj,
    standalone_mode=False,
)
"""
    proc = subprocess.run(
        [BENCH_PY, "-c", script],
        cwd=str(BENCH_DIR),
        input=json.dumps({"site": site, "db_root_password": db_root_password, "admin_password": admin_password}),
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"in-process new-site failed: {detail[-3000:]}")


def bootstrap_site(spec: dict[str, str]) -> dict[str, object]:
    site = spec["site"]
    db_root_password = spec.get("db_root_password") or ""
    if not db_root_password:
        raise RuntimeError("missing MariaDB root password")
    admin_password = spec["admin_password"]
    admin_username = spec["admin_username"]
    legal_name = spec["legal_name"]
    brand_mark = spec["brand_mark"]
    timezone_name = spec["timezone"]
    currency = spec["currency"]

    site_config = SITES_DIR / site / "site_config.json"
    created_site = False
    if not site_config.is_file():
        create_site_in_process(site, db_root_password, admin_password)
        run_bench(["bench", "--site", site, "install-app", "erpnext"])
        run_bench(["bench", "--site", site, "install-app", "bizhub_erp"])
        install_hr_app(site, validate_profile_pack(spec.get("profile_pack") or {}))
        run_bench(["bench", "--site", site, "migrate"])
        created_site = True

    country = CURRENCY_COUNTRIES.get(currency.upper(), "United States")
    year = datetime.now(timezone.utc).year
    abbr = clean_abbr(brand_mark)

    inner_script = r"""
import json, os, sys
import frappe
from frappe.core.doctype.system_settings.system_settings import clear_system_settings_cache
from frappe.utils.password import update_password
from frappe.utils.scheduler import enable_scheduler, is_scheduler_inactive

payload = json.loads(sys.stdin.read())
site = payload["site"]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    frappe.set_user("Administrator")
    installed_apps = frappe.get_installed_apps()

    if not frappe.db.exists("Company", payload["legal_name"]):
        from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
        from erpnext.setup.setup_wizard.setup_wizard import setup_complete
        from frappe.desk.page.setup_wizard.install_fixtures import update_genders
        update_genders()
        charts = get_charts_for_country(payload["country"]) or ["Standard"]
        chart_name = "Standard" if "Standard" in charts else charts[0]
        admin_email = f"{payload['admin_username']}@{site}" if "@" not in payload["admin_username"] else payload["admin_username"]
        setup_complete(frappe._dict({
            "language": "en",
            "country": payload["country"],
            "timezone": payload["timezone"],
            "currency": payload["currency"],
            "company_name": payload["legal_name"],
            "company_abbr": payload["abbr"],
            "chart_of_accounts": chart_name,
            "fy_start_date": f"{payload['year']}-01-01",
            "fy_end_date": f"{payload['year']}-12-31",
            "full_name": payload["admin_username"],
            "email": admin_email,
            "password": payload["admin_password"],
            "setup_demo": 0,
        }))
        frappe.db.commit()

    if payload.get("sample_tax_id"):
        company = frappe.get_doc("Company", payload["legal_name"])
        if company.tax_id and company.tax_id != payload["sample_tax_id"]:
            raise RuntimeError("sample company identity conflict")
        company.tax_id = payload["sample_tax_id"]
        company.save()

    frappe.db.set_single_value("System Settings", "allow_login_using_user_name", 1)
    frappe.db.set_single_value("System Settings", "time_zone", payload["timezone"])
    frappe.cache.delete_value("time_zone")
    update_password("Administrator", payload["admin_password"])

    for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
        if not frappe.db.exists("Role", role_name):
            frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)

    admin_user = payload["admin_username"]
    if admin_user.split("@", 1)[0].strip().lower() in {"bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway"}:
        raise RuntimeError("administrator username cannot use a reserved service identity")
    if admin_user.lower() != "administrator":
        admin_email = admin_user if "@" in admin_user else f"{admin_user}@{site}"
        desired_roles = (
            "System Manager", "HR Manager", "HR User", "Item Manager", "Accounts Manager", "Accounts User",
            "Stock Manager", "Stock User", "Purchase Manager", "Purchase Master Manager", "Purchase User",
            "Sales Manager", "Sales Master Manager", "Sales User", "Manufacturing Manager", "Manufacturing User",
            "BizHub 所有者", "BizHub 页面写账",
        )
        if not frappe.db.exists("User", admin_email):
            user_doc = frappe.get_doc({
                "doctype": "User", "email": admin_email, "first_name": admin_user, "username": admin_user,
                "enabled": 1, "user_type": "System User", "send_welcome_email": 0,
                "roles": [{"role": r} for r in desired_roles if frappe.db.exists("Role", r)],
            })
            user_doc.insert(ignore_permissions=True)
        else:
            user_doc = frappe.get_doc("User", admin_email)
            existing_roles = {r.role for r in user_doc.roles}
            for role in desired_roles:
                if role not in existing_roles and frappe.db.exists("Role", role):
                    user_doc.append("roles", {"role": role})
            user_doc.username = admin_user
            user_doc.enabled = 1
            user_doc.save(ignore_permissions=True)
        update_password(admin_email, payload["admin_password"])

    admin_doc = frappe.get_doc("User", "Administrator")
    if "BizHub 所有者" not in {r.role for r in admin_doc.roles}:
        admin_doc.append("roles", {"role": "BizHub 所有者"})
        admin_doc.save(ignore_permissions=True)

    frappe.db.set_single_value("System Settings", "enable_mcp", 1)
    frappe.db.set_single_value("System Settings", "strip_exif_metadata_from_uploaded_images", 0)
    if not frappe.conf.pause_scheduler:
        enable_scheduler()
    frappe.db.commit()
    frappe.clear_document_cache("System Settings", "System Settings")
    clear_system_settings_cache()
    if frappe.db.get_single_value("System Settings", "strip_exif_metadata_from_uploaded_images", cache=False) != 0:
        raise RuntimeError("uploaded image metadata stripping is not disabled after setup")
    if not frappe.conf.pause_scheduler and is_scheduler_inactive():
        raise RuntimeError("site scheduler is inactive after setup")
    print(json.dumps({
        "status": "ok", "site": site, "company": payload["legal_name"],
        "abbr": payload["abbr"], "installed_apps": installed_apps,
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""
    inner_payload = json.dumps({
        "site": site, "legal_name": legal_name, "abbr": abbr,
        "sample_tax_id": spec.get("sample_tax_id") if created_site else None,
        "country": country, "timezone": timezone_name, "currency": currency,
        "year": year, "admin_username": admin_username, "admin_password": admin_password,
    })
    proc = subprocess.run([BENCH_PY, "-c", inner_script], input=inner_payload, text=True, capture_output=True, check=False)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"site setup failed: {detail[-3000:]}")
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"site setup returned no JSON payload: {proc.stdout[-1000:]}")
    result = json.loads(lines[-1])
    result["created_site"] = created_site
    result.update(service_accounts(spec, provision=True))
    ro_password = spec.get("ro_password") or "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(36))
    ro_info = ensure_readonly_db_user(site, db_root_password, ro_password)
    result["readonly_db_user"] = ro_info["readonly_db_user"]
    result["readonly_db_name"] = ro_info["readonly_db_name"]
    return result


CUSTOM_FIELD_EXPORT_KEYS = (
    "dt", "fieldname", "label", "fieldtype", "options", "insert_after", "reqd",
    "read_only", "hidden", "in_list_view", "in_standard_filter", "default",
    "fetch_from", "fetch_if_empty", "permlevel", "precision", "length",
    "non_negative", "unique", "translatable", "allow_on_submit", "no_copy", "print_hide",
    "is_virtual",
)
PROPERTY_SETTER_EXPORT_KEYS = (
    "doctype_or_field", "doc_type", "field_name", "row_name",
    "property", "property_type", "value", "default_value",
)
PROTECTED_REPORT_COST_FIELDS = frozenset({
    "buying_amount", "cost", "gross_profit", "gross_profit_percent", "incoming_rate",
    "last_purchase_rate", "standard_rate", "total_cost", "valuation_rate",
})
COST_REPORT_ALLOWED_ROLES = frozenset({
    "System Manager", "Accounts Manager", "Accounts User", "BizHub 所有者",
    "Sales Manager", "Purchase Manager", "Stock Manager", "Manufacturing Manager",
    "BizHub 只读查询",
})


def validate_custom_report_cost_roles(report_name: str, columns: list[object], report_roles: list[str]) -> None:
    exposed = sorted({fname for col in (columns or []) if (fname := (str(col.get("fieldname") or "") if isinstance(col, dict) else str(col).split(":", 1)[0]).strip()) in PROTECTED_REPORT_COST_FIELDS})
    if not exposed:
        return
    cleaned = {str(r).strip() for r in (report_roles or []) if str(r).strip()}
    if not cleaned or (unauthorized := sorted(cleaned - COST_REPORT_ALLOWED_ROLES)):
        raise RuntimeError(f"custom report {report_name} exposes cost/margin fields ({', '.join(exposed)}) to non-finance/entry roles: {', '.join(unauthorized) if cleaned else '<unrestricted>'}")
NON_COLUMN_FIELDTYPES = frozenset({
    "Section Break", "Column Break", "Tab Break", "HTML", "Button", "Image", "Fold", "Heading",
    "Table", "Table MultiSelect",
})


def _has_pending_custom_fields(frappe, columns: list[tuple[object, ...]]) -> bool:
    cols_by_table: dict[str, set[str]] = {}
    for row in columns:
        cols_by_table.setdefault(str(row[0]), set()).add(str(row[1]))
    for cf in frappe.get_all("Custom Field", fields=["dt", "fieldname", "fieldtype", "options", "is_virtual"]) or []:
        dt, fname = str(cf.get("dt") or "").strip(), str(cf.get("fieldname") or "").strip()
        ftype, opts = str(cf.get("fieldtype") or "").strip(), str(cf.get("options") or "").strip()
        if not dt or not fname:
            continue
        if not frappe.db.exists("DocType", dt):
            return True
        if ftype in ("Link", "Table", "Table MultiSelect") and opts and not frappe.db.exists("DocType", opts):
            return True
        dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
        if dt_vals.get("issingle") or dt_vals.get("is_virtual") or cf.get("is_virtual") or ftype in NON_COLUMN_FIELDTYPES:
            continue
        if fname not in cols_by_table.get(f"tab{dt}", ()):
            return True
    return False


def pre_custom_apply_check(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.utils.background_jobs import is_job_enqueued

    op_desc = "running update" if spec.get("operation") == "update" else "applying or rolling back a customer pack"
    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    cfg_raw = json.loads((SITES_DIR / site / "site_config.json").read_text(encoding="utf-8"))
    raw_pack = cfg_raw.get("bizhub_profile_pack")
    current_pack = validate_profile_pack(raw_pack) if raw_pack is not None else None
    frappe.init(site=site)
    frappe.connect()
    try:
        candidates = frappe.get_all("Data Import", filters={"status": ["in", ["Pending", "In Progress"]]},
                                    fields=["name", "status"]) or []
        if any(r.get("status") == "In Progress" or is_job_enqueued(f"data_import||{r.get('name')}") for r in candidates):
            raise RuntimeError(f"in-flight Data Import jobs must complete before {op_desc}")
        columns, schema_sha = _query_schema(frappe)
        installed_apps = list(frappe.get_installed_apps())
        pack_modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
        custom_doctypes = (
            frappe.get_all("DocType", filters={"module": ["in", pack_modules]}, pluck="name") or []
            if pack_modules else []
        )
        return {
            "status": "ok",
            "site": site,
            "schema": schema_sha,
            "installed_apps": installed_apps,
            "custom_doctypes": sorted(custom_doctypes),
            "profile_pack": current_pack,
            "pending_schema_sync": _has_pending_custom_fields(frappe, columns),
        }
    finally:
        frappe.destroy()


def export_custom_schema(spec: dict[str, object]) -> dict[str, object]:
    import frappe

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        cf_rows = frappe.get_all("Custom Field", fields=list(CUSTOM_FIELD_EXPORT_KEYS), order_by="idx asc, creation asc") or []
        ps_rows = frappe.get_all("Property Setter", fields=list(PROPERTY_SETTER_EXPORT_KEYS), order_by="creation asc") or []
        strip_meta = {"creation", "modified", "modified_by", "owner", "docstatus", "idx", "parent", "parentfield", "parenttype"}
        custom_dt_defs = []
        for dt_row in frappe.get_all("DocType", filters={"custom": 1}, fields=["name"], order_by="istable desc, creation asc") or []:
            dt_name = str(dt_row.get("name") or "").strip()
            if not dt_name:
                continue
            raw_doc = frappe.get_doc("DocType", dt_name).as_dict(no_nulls=True)
            custom_dt_defs.append({
                k: ([{ck: cv for ck, cv in item.items() if ck not in (strip_meta - {"idx"})} if isinstance(item, dict) else item for item in v]
                    if isinstance(v, list) else v)
                for k, v in raw_doc.items() if k not in strip_meta
            })
        return {
            "status": "ok",
            "site": site,
            "custom_fields": [{k: r[k] for k in CUSTOM_FIELD_EXPORT_KEYS if r.get(k) is not None} for r in cf_rows],
            "property_setters": [{k: r[k] for k in PROPERTY_SETTER_EXPORT_KEYS if r.get(k) is not None} for r in ps_rows],
            "custom_doctypes_defs": custom_dt_defs,
        }
    finally:
        frappe.destroy()


def _sync_custom_field_target_tables(frappe) -> None:
    for dt in sorted({str(r.get("dt") or "").strip() for r in (frappe.get_all("Custom Field", fields=["dt"]) or []) if str(r.get("dt") or "").strip()}):
        if frappe.db.exists("DocType", dt):
            dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
            if not dt_vals.get("issingle") and not dt_vals.get("is_virtual"):
                frappe.clear_cache(doctype=dt)
                frappe.db.updatedb(dt)


def apply_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import update_site_config
    from frappe.model.sync import sync_for

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    apps_txt = SITES_DIR / "apps.txt"
    if not apps_txt.is_file() or "customer_pack" not in apps_txt.read_text(encoding="utf-8").splitlines():
        raise RuntimeError("customer_pack is missing from sites/apps.txt; run erp-configurator first")
    validated_pack = validate_profile_pack(spec.get("profile_pack") or {})

    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        installed = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    install_hr_app(site, validated_pack, installed)
    if "customer_pack" not in installed:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    run_bench(["bench", "--site", site, "migrate"])

    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        frappe.clear_cache()
        sync_for("customer_pack", force=True, reset_permissions=True)
        app_path = Path(frappe.get_app_path("customer_pack"))
        for mod in frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []:
            mod_dir = app_path / frappe.scrub(mod) / "report"
            for rep in frappe.get_all("Report", filters={"module": mod, "is_standard": "Yes"}, pluck="name") or []:
                if not (mod_dir / frappe.scrub(rep) / f"{frappe.scrub(rep)}.json").is_file():
                    frappe.delete_doc("Report", rep, ignore_permissions=True, force=True)
        update_site_config("bizhub_profile_pack", validated_pack, site_config_path=str(config_path))
        if json.loads(config_path.read_text(encoding="utf-8")).get("bizhub_profile_pack") != validated_pack:
            raise RuntimeError("profile pack writeback verification failed during custom apply")
        _sync_custom_field_target_tables(frappe)
        frappe.clear_cache()
        frappe.db.commit()
        _, schema_sha = _query_schema(frappe)
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" not in installed_after:
        raise RuntimeError("customer_pack missing from installed_apps after apply")
    if spec.get("db_root_password") and spec.get("ro_password"):
        ensure_readonly_db_user(site, str(spec["db_root_password"]), str(spec["ro_password"]))
    profile_sha = hashlib.sha256(
        json.dumps(validated_pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"status": "ok", "site": site, "installed_apps": installed_after, "schema": schema_sha, "profile_sha256": profile_sha}


def detach_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import remove_app, update_site_config

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    restore_pack = spec.get("restore_profile_pack")
    validated_restore = validate_profile_pack(restore_pack) if restore_pack is not None else None
    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        pack_modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
        if pack_modules and frappe.get_all("DocType", filters={"module": ["in", pack_modules]}, pluck="name"):
            raise RuntimeError("cannot detach customer_pack with custom DocTypes via Tier-1 rollback")
        if "customer_pack" in frappe.get_installed_apps():
            remove_app("customer_pack", yes=True, no_backup=True)
        before_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if validated_restore is not None:
            update_site_config("bizhub_profile_pack", validated_restore, site_config_path=str(config_path))
        elif "bizhub_profile_pack" in before_cfg:
            cleaned_cfg = {k: v for k, v in before_cfg.items() if k != "bizhub_profile_pack"}
            config_path.write_text(json.dumps(cleaned_cfg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        frappe.clear_cache()
        frappe.db.commit()
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" in installed_after:
        raise RuntimeError("customer_pack still present in installed_apps after detach")
    return {"status": "ok", "site": site, "installed_apps": installed_after}


def _assert_closed_site_and_apps(site: str, expect_pack: bool) -> Path:
    read_site_db_name(site, sites_dir=SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    if json.loads(config_path.read_text(encoding="utf-8")).get("maintenance_mode") != 1:
        raise RuntimeError("closed-window operation requires maintenance_mode=1")
    apps_txt = SITES_DIR / "apps.txt"
    apps = [ln.strip() for ln in apps_txt.read_text(encoding="utf-8").splitlines() if ln.strip()] if apps_txt.is_file() else []
    if not apps or ("customer_pack" in apps) != expect_pack:
        raise RuntimeError("sites/apps.txt customer_pack entry disagrees with target image overlay state")
    return config_path


def migrate_site_closed(spec: dict[str, object]) -> dict[str, object]:
    import frappe

    site = str(spec["site"])
    config_path = _assert_closed_site_and_apps(site, bool(spec.get("expect_customer_pack")))
    run_bench(["bench", "--site", site, "migrate"])
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    try:
        frappe.connect()
        _sync_custom_field_target_tables(frappe)
        frappe.clear_cache()
        frappe.db.commit()
    finally:
        frappe.destroy()
    if json.loads(config_path.read_text(encoding="utf-8")).get("maintenance_mode") != 1:
        raise RuntimeError("maintenance_mode changed unexpectedly during closed-window migration")
    return {"status": "migrated", "site": site}


def verify_closed_pre_traffic(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    import service_access

    site, expect_pack = str(spec["site"]), bool(spec.get("expect_customer_pack"))
    _assert_closed_site_and_apps(site, expect_pack)
    if not callable(getattr(service_access, "ledger", None)):
        raise RuntimeError("ERP service_access:ledger WSGI entrypoint missing")
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        probe = frappe.db.sql("SELECT 1")
        if not probe or int(probe[0][0]) != 1:
            raise RuntimeError("pre-traffic MariaDB probe failed")
        if not frappe.db.exists("Company", spec["legal_name"]):
            raise RuntimeError("company missing after closed-window migration")
        if frappe.db.get_value("Company", spec["legal_name"], "default_currency") != spec["currency"]:
            raise RuntimeError("company currency mismatch after closed-window migration")
        for core_dt in ("Company", "Item", "Sales Invoice", "Stock Entry"):
            if not frappe.get_meta(core_dt).fields:
                raise RuntimeError(f"pre-traffic metadata load failed for {core_dt}")
        installed_apps = list(frappe.get_installed_apps())
        if "erpnext" not in installed_apps or "bizhub_erp" not in installed_apps or ("customer_pack" in installed_apps) != expect_pack:
            raise RuntimeError("installed_apps state disagrees with target overlay")
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("Server Script must remain disabled before traffic release")
        if not frappe.db.get_single_value("System Settings", "enable_mcp"):
            raise RuntimeError("pre-traffic ERPNext MCP setting check failed")
        if callable(getattr(frappe.cache, "ping", None)):
            frappe.cache.ping()
        columns, schema_sha = _query_schema(frappe)
        if _has_pending_custom_fields(frappe, columns):
            raise RuntimeError("pending Custom Field schema sync remained incomplete before traffic release")
        return {"status": "ok", "site": site, "installed_apps": installed_apps, "schema": schema_sha}
    finally:
        frappe.destroy()


def smoke_test_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.desk import query_report
    from frappe.installer import update_site_config
    from frappe.utils import set_request
    from frappe.website.page_renderers.template_page import TemplatePage

    site = str(spec.get("site") or "test.bizhub.local")
    phase = str(spec.get("phase") or "all")
    if phase not in ("all", "prepare", "migrate_and_verify"):
        raise ValueError(f"unsupported rehearsal phase: {phase!r}")
    require_pack = bool(spec.get("require_customer_pack", True))
    install_in_prep = bool(spec.get("install_pack_in_prepare", False))
    pack_already_installed = bool(spec.get("pack_already_installed", False))
    db_root_password = str(spec.get("db_root_password") or "")
    if phase in ("all", "prepare") and not db_root_password:
        raise RuntimeError("missing ephemeral MariaDB root password")
    apps_txt = SITES_DIR / "apps.txt"
    has_pack_txt = apps_txt.is_file() and "customer_pack" in apps_txt.read_text(encoding="utf-8").splitlines()
    if (phase in ("all", "migrate_and_verify") and require_pack and not has_pack_txt) or (
        phase == "prepare" and install_in_prep and not has_pack_txt
    ):
        raise RuntimeError("customer_pack is missing from ephemeral sites/apps.txt")
    validated_pack = validate_profile_pack(spec.get("profile_pack") or {})
    currency = str(spec.get("currency") or "CNY").upper()
    country = CURRENCY_COUNTRIES.get(currency, "China")
    timezone_name = str(spec.get("timezone") or "Asia/Shanghai")
    company = "Smoke Test Co"

    if phase in ("all", "prepare"):
        admin_password = secrets.token_urlsafe(24)
        create_site_in_process(site, db_root_password, admin_password)
        run_bench(["bench", "--site", site, "install-app", "erpnext"])
        run_bench(["bench", "--site", site, "install-app", "bizhub_erp"])
        install_hr_app(site, validated_pack)
        if install_in_prep:
            run_bench(["bench", "--site", site, "install-app", "customer_pack"])
        os.chdir(SITES_DIR)
        frappe.init(site=site)
        frappe.connect()
        try:
            frappe.set_user("Administrator")
            if not frappe.db.exists("Company", company):
                from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
                from erpnext.setup.setup_wizard.setup_wizard import setup_complete
                from frappe.desk.page.setup_wizard.install_fixtures import update_genders
                update_genders()
                charts = get_charts_for_country(country) or ["Standard"]
                setup_complete(frappe._dict({
                    "language": "en", "country": country, "timezone": timezone_name, "currency": currency,
                    "company_name": company, "company_abbr": "STC",
                    "chart_of_accounts": "Standard" if "Standard" in charts else charts[0],
                    "fy_start_date": "2026-01-01", "fy_end_date": "2026-12-31",
                    "full_name": "Smoke Admin", "email": "smoke-admin@example.com",
                    "password": admin_password, "setup_demo": 0,
                }))
            for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
                if not frappe.db.exists("Role", role_name):
                    frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)
            for dt_def in spec.get("custom_doctypes_defs") or []:
                dt_name = dt_def.get("name") if isinstance(dt_def, dict) else None
                if dt_name and not frappe.db.exists("DocType", dt_name):
                    mod = dt_def.get("module")
                    if mod and not frappe.db.exists("Module Def", mod):
                        frappe.get_doc({"doctype": "Module Def", "module_name": mod, "custom": 1}).insert(ignore_permissions=True)
                    for perm in dt_def.get("permissions") or []:
                        r_name = perm.get("role") if isinstance(perm, dict) else None
                        if r_name and not frappe.db.exists("Role", r_name):
                            frappe.get_doc({"doctype": "Role", "role_name": r_name}).insert(ignore_permissions=True)
                    frappe.get_doc({**dt_def, "doctype": "DocType", "custom": 1}).insert(ignore_permissions=True)
            deferred_cf = []
            for cf in spec.get("custom_fields") or []:
                dt, fname = cf.get("dt"), cf.get("fieldname")
                if (not dt or not fname or not frappe.db.exists("DocType", dt)
                        or (cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect")
                            and cf.get("options") and not frappe.db.exists("DocType", cf["options"]))):
                    deferred_cf.append(cf)
                    continue
                if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fname}):
                    doc_data = {"doctype": "Custom Field", **cf}
                    ia = doc_data.get("insert_after")
                    if ia and ia not in ("", "append") and not frappe.get_meta(dt).has_field(ia):
                        doc_data.pop("insert_after", None)
                    frappe.get_doc(doc_data).insert(ignore_permissions=True)
            for ps in spec.get("property_setters") or []:
                dt, prop = ps.get("doc_type"), ps.get("property")
                if dt and prop and frappe.db.exists("DocType", dt):
                    if not frappe.db.exists("Property Setter", {"doc_type": dt, "field_name": ps.get("field_name"), "property": prop}):
                        frappe.get_doc({"doctype": "Property Setter", **ps}).insert(ignore_permissions=True)
            frappe.db.commit()
            frappe.clear_cache()
            _, pre_schema = _query_schema(frappe)
            prep_info = {"status": "prepared", "pre_schema": pre_schema, "deferred_cf": deferred_cf}
        finally:
            frappe.destroy()
        if phase == "prepare":
            return prep_info
    else:
        prep_info = {"pre_schema": str(spec["pre_schema"]), "deferred_cf": list(spec.get("deferred_cf") or [])}

    if require_pack and not pack_already_installed:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    run_bench(["bench", "--site", site, "migrate"])

    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        frappe.set_user("Administrator")
        frappe.clear_cache()
        if validated_pack:
            update_site_config("bizhub_profile_pack", validated_pack, site_config_path=str(SITES_DIR / site / "site_config.json"))
        installed_apps = list(frappe.get_installed_apps())
        if require_pack and "customer_pack" not in installed_apps:
            raise RuntimeError("customer_pack is missing from installed_apps after install-app")
        for cf in prep_info["deferred_cf"]:
            dt, fname = cf.get("dt"), cf.get("fieldname")
            if not dt or not fname or not frappe.db.exists("DocType", dt):
                raise RuntimeError(f"Custom Field {dt}.{fname} targets missing DocType {dt!r}")
            if cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect") and cf.get("options") and not frappe.db.exists("DocType", cf["options"]):
                raise RuntimeError(f"Custom Field {dt}.{fname} links to missing DocType {cf['options']!r}")
            if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fname}):
                frappe.get_doc({"doctype": "Custom Field", **cf}).insert(ignore_permissions=True)
        _sync_custom_field_target_tables(frappe)
        frappe.db.commit()
        frappe.clear_cache()

        custom_doctypes: list[str] = []
        report_names: set[str] = set()
        routes: set[str] = set()
        if require_pack:
            # Frappe 16.67 起普通账号不许用保留的 .invalid 邮箱，改用文档专用的 example.com（只在一次性烟测站里）。
            smoke_user = "smoke-manager@example.com"
            wanted_roles = [r for r in ("Purchase Manager", "Purchase User", "Stock Manager", "Stock User",
                                        "Sales Manager", "Accounts Manager", "BizHub 只读查询", "BizHub 所有者")
                            if frappe.db.exists("Role", r)]
            if not frappe.db.exists("User", smoke_user):
                frappe.get_doc({
                    "doctype": "User", "email": smoke_user, "first_name": "Smoke",
                    "user_type": "System User", "enabled": 1, "send_welcome_email": 0,
                    "roles": [{"role": r} for r in wanted_roles],
                }).insert(ignore_permissions=True)
            if not frappe.db.exists("User Permission", {"user": smoke_user, "allow": "Company", "for_value": company}):
                frappe.get_doc({
                    "doctype": "User Permission", "user": smoke_user, "allow": "Company",
                    "for_value": company, "apply_to_all_doctypes": 1,
                }).insert(ignore_permissions=True)
            frappe.db.commit()

            app_path = Path(frappe.get_app_path("customer_pack"))
            modules = [m.strip() for m in (app_path / "modules.txt").read_text(encoding="utf-8").splitlines() if m.strip()]
            custom_doctypes = frappe.get_all("DocType", filters={"module": ["in", modules]}, pluck="name") if modules else []
            report_names = set(frappe.get_all("Report", filters={"module": ["in", modules], "disabled": 0}, pluck="name") or []) if modules else set()
            for view in validated_pack.get("customViews") or []:  # type: ignore[attr-defined]
                for src in view.get("sources") or []:
                    if src.get("kind") == "report":
                        rname = src["report_name"]
                        if not frappe.db.exists("Report", rname):
                            raise RuntimeError(f"customViews references missing Report: {rname}")
                        report_names.add(rname)

            for rname in sorted(report_names):
                frappe.set_user(smoke_user)
                out = query_report.run(rname, filters={"company": company}, ignore_prepared_report=True, are_default_filters=False)
                if not isinstance(out, dict) or "columns" not in out or "result" not in out:
                    raise RuntimeError(f"custom report {rname} did not return columns and result synchronously")
                report_roles = [str(r.role) for r in (frappe.get_doc("Report", rname).roles or []) if getattr(r, "role", None)]
                validate_custom_report_cost_roles(rname, out.get("columns") or [], report_roles)
                frappe.set_user("Guest")
                try:
                    query_report.run(rname, filters={"company": company}, ignore_prepared_report=True, are_default_filters=False)
                except frappe.PermissionError:
                    pass
                else:
                    raise RuntimeError(f"custom report {rname} did not enforce PermissionError against Guest")

            www_ext = app_path / "www/ext"
            if www_ext.is_dir():
                for html_file in sorted(www_ext.rglob("*.html")):
                    rel = html_file.relative_to(app_path / "www").with_suffix("").as_posix()
                    routes.add("/" + (rel[: -len("/index")] if rel.endswith("/index") else rel))
            for view in validated_pack.get("customViews") or []:  # type: ignore[attr-defined]
                routes.add(view["route_path"])

            inline_script_re = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.I)
            for route in sorted(routes):
                frappe.set_user(smoke_user)
                set_request(method="GET", path=route)
                renderer = TemplatePage(path=route.lstrip("/"))
                if not renderer.can_render():
                    raise RuntimeError(f"extension route {route} has no renderable template under www/ext/")
                renderer.set_pymodule()
                if not renderer.pymodule_name or getattr(frappe.get_module(renderer.pymodule_name), "no_cache", 0) not in (1, True):
                    raise RuntimeError(f"extension route {route} requires underscore controller with no_cache = 1")
                resp = renderer.render()
                html = resp.get_data(as_text=True)
                if getattr(resp, "status_code", 200) != 200 or "/app/" not in html or inline_script_re.search(html):
                    raise RuntimeError(f"extension route {route} failed HTTP 200, /app/ back-link, or strict CSP check")
                frappe.set_user("Guest")
                set_request(method="GET", path=route)
                try:
                    TemplatePage(path=route.lstrip("/")).render()
                except frappe.PermissionError:
                    pass
                else:
                    raise RuntimeError(f"extension route {route} did not enforce PermissionError against Guest")

        frappe.set_user("Administrator")
        if not frappe.db.exists("Company", company):
            raise RuntimeError("rehearsal company missing after migration")
        if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
            raise RuntimeError("Server Script must remain disabled during custom pack smoke test")
        _, post_schema = _query_schema(frappe)
        return {
            "status": "ok",
            "site": site,
            "tested_reports": sorted(report_names),
            "tested_routes": sorted(routes),
            "custom_doctypes": sorted(custom_doctypes),
            "pre_schema": prep_info["pre_schema"],
            "post_schema": post_schema,
            "schema_changed": bool(post_schema != prep_info["pre_schema"] or custom_doctypes),
        }
    finally:
        frappe.destroy()


def main() -> int:
    spec = json.loads(sys.stdin.read())
    action = spec.get("action")
    if action == "verify_worker_access":
        result = service_accounts(spec, provision=False)
    elif action == "evidence":
        result = evidence(spec)
    elif action == "schema_digest":
        result = schema_digest(spec)
    elif action == "new_target":
        create_site_in_process(spec["site"], spec["db_root_password"], secrets.token_urlsafe(48))
        result = {"status": "ok"}
    elif action == "recover":
        result = recover(spec)
    elif action in ("ai_access_issue", "ai_access_revoke", "ai_access_status"):
        result = manage_ai_access(spec)
    elif action == "set_profile":
        result = update_profile_pack(spec)
    elif action == "duty_alert":
        result = raise_duty_alert(spec)
    elif action == "pre_custom_apply_check":
        result = pre_custom_apply_check(spec)
    elif action == "export_custom_schema":
        result = export_custom_schema(spec)
    elif action == "apply_custom_pack":
        result = apply_custom_pack(spec)
    elif action == "detach_custom_pack":
        result = detach_custom_pack(spec)
    elif action == "smoke_test_custom_pack":
        result = smoke_test_custom_pack(spec)
    elif action == "smoke_test_base_migration":
        result = smoke_test_custom_pack({**spec, "require_customer_pack": False})
    elif action == "migrate_site_closed":
        result = migrate_site_closed(spec)
    elif action == "verify_closed_pre_traffic":
        result = verify_closed_pre_traffic(spec)
    elif action in ("ensure_readonly_db_user", "provision", "rekey"):
        result = ensure_readonly_db_user(spec["site"], spec.get("db_root_password") or "", spec.get("ro_password") or "")
        if action != "ensure_readonly_db_user":
            result.update(service_accounts(spec, provision=True))
    elif action is None:
        result = bootstrap_site(spec)
    else:
        raise ValueError("unknown maintenance operation")
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
