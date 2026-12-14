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
import time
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
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=False,
        timeout=timeout,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"command {' '.join(args[:4])} failed: {detail[-2000:]}")


def clean_abbr(brand_mark: str) -> str:
    letters = re.sub(r"[^A-Za-z0-9]", "", brand_mark or "").upper()
    if len(letters) >= 2:
        return letters[:6]
    return "BZH"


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


# No dynamic SQL until the gateway can intersect live role metadata on a
# separate connection. Even this dormant account gets only public dimensions.
DIMENSIONS = ("tabCurrency", "tabUOM")


def verify_readonly_grants(grants, db_name, ro_user=READONLY_DB_USER):
    if not DB_NAME_RE.fullmatch(db_name) or not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid identifier")
    account = rf"[`']{ro_user}[`']@[`']%[`']"
    expected = {f"GRANT SELECT ON `{db_name}`.`{table}`" for table in DIMENSIONS}
    for line in grants:
        prefix, sep, suffix = line.strip().rstrip(";").partition(" TO ")
        if prefix == "GRANT USAGE ON *.*" and re.fullmatch(account + r"(?: IDENTIFIED (?:BY PASSWORD|VIA) .+)?", suffix):
            if " WITH " not in suffix and "GRANT OPTION" not in suffix:
                continue
        if not sep or not re.fullmatch(account, suffix) or prefix not in expected:
            raise RuntimeError("unexpected read-only grants")
        expected.remove(prefix)
    if expected:
        raise RuntimeError("missing dimension privilege")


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
    """Idempotently provision least-privilege dimension-only SELECT user bizhub_ai_ro@'%'.

    Never returns or prints the password; the host derives ERPNEXT_READONLY_DB_URL
    locally from its own password and the verified db_name returned here.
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
            host=db_host,
            port=int(db_port),
            user="root",
            password=db_root_password,
            charset="utf8mb4",
            connect_timeout=10,
            read_timeout=10,
            write_timeout=10,
            autocommit=True,
        )
        try:
            with root_conn.cursor() as cur:
                cur.execute("CREATE USER IF NOT EXISTS %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("ALTER USER %s@%s IDENTIFIED BY %s", (ro_user, "%", ro_password))
                cur.execute("REVOKE ALL PRIVILEGES, GRANT OPTION FROM %s@%s", (ro_user, "%"))
                for table in DIMENSIONS:
                    cur.execute(f"GRANT SELECT ON `{db_name}`.`{table}` TO %s@%s", (ro_user, "%"))
                cur.execute("FLUSH PRIVILEGES")
                cur.execute("SHOW GRANTS FOR %s@%s", (ro_user, "%"))
                grants = [str(row[0]) for row in cur.fetchall() if row]
        finally:
            root_conn.close()

        verify_readonly_grants(grants, db_name, ro_user)

        verify_readonly_connection(db_name, ro_password, db_host, db_port, ro_user)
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
    }


def verify_readonly_connection(
    db_name: str, ro_password: str, db_host: str = DB_HOST, db_port: int = DB_PORT, ro_user: str = READONLY_DB_USER,
) -> None:
    import pymysql

    ro_conn = pymysql.connect(
        host=db_host,
        port=int(db_port),
        user=ro_user,
        password=ro_password,
        database=db_name,
        charset="utf8mb4",
        connect_timeout=10,
        read_timeout=10,
        write_timeout=10,
        client_flag=0,
        autocommit=True,
    )
    try:
        with ro_conn.cursor() as cur:
            cur.execute("SELECT 1")
            row = cur.fetchone()
            if not row or int(row[0]) != 1:
                raise RuntimeError("read-only MariaDB ping check returned unexpected value")
            cur.execute("SELECT CURRENT_USER()")
            current_user = str((cur.fetchone() or [""])[0])
            cur.execute("SHOW GRANTS FOR CURRENT_USER()")
            effective_grants = [str(item[0]) for item in cur.fetchall() if item]
            cur.execute("SELECT PRIVILEGE_TYPE, IS_GRANTABLE FROM information_schema.USER_PRIVILEGES")
            user_privs = [(str(item[0]), str(item[1])) for item in cur.fetchall()]
            cur.execute(
                "SELECT TABLE_SCHEMA, PRIVILEGE_TYPE, IS_GRANTABLE FROM information_schema.SCHEMA_PRIVILEGES"
            )
            schema_privs = [(str(item[0]), str(item[1]), str(item[2])) for item in cur.fetchall()]
            cur.execute(
                "SELECT TABLE_SCHEMA, TABLE_NAME, PRIVILEGE_TYPE, IS_GRANTABLE FROM information_schema.TABLE_PRIVILEGES"
            )
            table_privs = set(cur.fetchall())
            if (current_user != f"{ro_user}@%" or schema_privs or set(user_privs) - {("USAGE", "NO")}
                    or table_privs != {(db_name, table, "SELECT", "NO") for table in DIMENSIONS}):
                raise RuntimeError("unexpected effective database access")
            verify_readonly_grants(effective_grants, db_name, ro_user)
            for table in ("tabUser", "tabVersion", "tabNote", "__Auth", "tabSingles", "tabFile", "tabComment"):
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
# Strictly excludes private/system tables (ToDo, Communication, Comment, User, File, Note, System Settings, etc.).
VIEWER_READABLE = (
    "Company",
    "Sales Order",
    "Delivery Note",
    "Sales Invoice",
    "Purchase Order",
    "Purchase Receipt",
    "Purchase Invoice",
    "Stock Entry",
    "Payment Entry",
    "Journal Entry",
    "Customer",
    "Supplier",
    "Item",
    "Item Group",
    "Warehouse",
    "UOM",
    "Batch",
    "Bin",
    "Account",
    "Bank Account",
    "Mode of Payment",
    "GL Entry",
    "Payment Ledger Entry",
    "Stock Ledger Entry",
    "Stock Reconciliation",
    "Serial and Batch Bundle",
    "Bank Transaction",
)

# Generic read-only viewer roles provisioned idempotently on install & upgrade:
# - "BizHub 只读查看" (TV/big-screen viewer): desk_access=0, allowed via bizhub_erp.api.desktop_boot whitelist.
# - "BizHub 只读查询" (desktop/mobile viewer, also held by bizhub-readonly): keeps desk_access=1 so
#   System User viewers pass bizhub_erp.api.desktop_boot without modifying erpnext_apps/.
READONLY_VIEWER_ROLES = (
    ("BizHub 只读查看", 0),
    ("BizHub 只读查询", 1),
)

AI_MAINTENANCE_ROLE = "BizHub AI 维护"
AI_MAINTENANCE_USER_ROLES = (
    "BizHub 只读查询",
    AI_MAINTENANCE_ROLE,
    "Sales Manager",
    "Purchase Manager",
    "Stock Manager",
    "Accounts Manager",
    "Item Manager",
    "Sales Master Manager",
    "Purchase Master Manager",
)
AI_MAINTENANCE_GRANTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("Custom Field", ("read", "write", "create", "delete", "export", "print")),
    ("Property Setter", ("read", "write", "create", "delete", "export", "print")),
    ("Print Format", ("read", "write", "create", "delete", "export", "print")),
    ("Workflow", ("read", "write", "create", "delete", "export")),
    ("Workflow State", ("read", "write", "create", "delete")),
    ("Workflow Action Master", ("read", "write", "create", "delete")),
    ("Translation", ("read", "write", "create", "delete", "export", "import")),
    ("Data Import", ("read", "write", "create", "delete", "export")),
    ("Data Import Log", ("read", "export")),
    ("Client Script", ("read", "write", "create", "delete", "export")),
    ("File", ("read", "write", "create", "delete")),
    ("Company", ("read", "write")),
    ("Selling Settings", ("read", "write")),
    ("Buying Settings", ("read", "write")),
    ("Stock Settings", ("read", "write")),
    ("Accounts Settings", ("read", "write")),
    ("Tax Category", ("read", "write", "create", "delete")),
    ("Sales Taxes and Charges Template", ("read", "write", "create", "delete")),
    ("Purchase Taxes and Charges Template", ("read", "write", "create", "delete")),
)
RESERVED_SERVICE_SLUGS = frozenset({
    "bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway", "bizhub-ai",
})
FORBIDDEN_PROFILE_KEYS = frozenset({
    "live_books", "bizhub_live_books", "bizhub_ai_window", "ai_window", "encryption_key",
    "backup_encryption_key", "db_name", "db_password", "db_user", "db_host", "db_port",
    "admin_password", "root_password", "api_key", "api_secret", "secret", "secrets",
    "secret_key", "password", "passwd", "token", "access_token", "refresh_token",
    "private_key", "cookie", "sid", "server_script_enabled", "maintenance_mode",
    "pause_scheduler", "mute_emails", "developer_mode",
})
FORBIDDEN_PROFILE_SUBSTRINGS = (
    "apikey", "apisecret", "secret", "password", "passwd", "token", "privatekey",
    "cookie", "encryptionkey", "livebooks", "aiwindow",
)
PROFILE_SECRET_PATTERNS = (
    re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"),
    re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{12,}\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"(?i)\b(?:bearer|token)\s+[A-Za-z0-9:._~+/=-]{8,}"),
    re.compile(r"(?i)\bsid=[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"https?://[^/\s:@]+:[^/\s@]+@"),
)


def validate_profile_pack(data: object, *, allow_null_patch: bool = False) -> dict[str, object]:
    if not isinstance(data, dict):
        raise ValueError("profile pack must be a JSON object")
    encoded = json.dumps(data, ensure_ascii=False)
    if len(encoded.encode("utf-8")) > 256 * 1024:
        raise ValueError("profile pack exceeds 256 KiB")

    def walk(node: object, path: str, depth: int) -> None:
        if depth > 12:
            raise ValueError(f"profile pack nesting too deep at {path}")
        if isinstance(node, dict):
            for raw_key, item in node.items():
                if not isinstance(raw_key, str) or not raw_key.strip() or len(raw_key) > 140:
                    raise ValueError(f"invalid profile pack key at {path}")
                snake_key = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", raw_key.strip())
                normalized = re.sub(r"[^a-z0-9]+", "_", snake_key.lower()).strip("_")
                collapsed = re.sub(r"[^a-z0-9]+", "", raw_key.strip().lower())
                if (
                    raw_key.strip().lower() in FORBIDDEN_PROFILE_KEYS
                    or normalized in FORBIDDEN_PROFILE_KEYS
                    or any(sub in collapsed for sub in FORBIDDEN_PROFILE_SUBSTRINGS)
                ):
                    raise ValueError(f"forbidden secret or internal state key in profile pack: {raw_key}")
                if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_key):
                    raise ValueError(f"control character in profile pack key at {path}")
                for pattern in PROFILE_SECRET_PATTERNS:
                    if pattern.search(raw_key):
                        raise ValueError(f"secret material rejected in profile pack at {path}")
                walk(item, f"{path}.{raw_key}", depth + 1)
        elif isinstance(node, list):
            if len(node) > 512:
                raise ValueError(f"profile pack list too long at {path}")
            for idx, item in enumerate(node):
                if item is None:
                    raise ValueError(f"null list item not allowed in profile pack at {path}[{idx}]")
                walk(item, f"{path}[{idx}]", depth + 1)
        elif isinstance(node, str):
            if any(ord(ch) < 32 and ch not in "\n\r\t" for ch in node):
                raise ValueError(f"control character in profile pack string at {path}")
            for pattern in PROFILE_SECRET_PATTERNS:
                if pattern.search(node):
                    raise ValueError(f"secret material rejected in profile pack at {path}")
        elif isinstance(node, bool) or isinstance(node, int):
            return
        elif isinstance(node, float):
            if not math.isfinite(node):
                raise ValueError(f"non-finite float in profile pack at {path}")
        elif node is None:
            if not allow_null_patch or depth < 1:
                raise ValueError(f"null value not allowed in profile pack at {path}")
        else:
            raise ValueError(f"unsupported profile pack type at {path}")

    walk(data, "profile_pack", 0)
    custom_fields = data.get("customFormFields")
    if custom_fields is not None:
        if not isinstance(custom_fields, dict):
            raise ValueError("customFormFields must be an object mapping DocType to field names")
        for dt, fields in custom_fields.items():
            if fields is None and allow_null_patch:
                continue
            if not isinstance(fields, list) or not all(
                isinstance(f, str) and re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,139}", f) for f in fields
            ):
                raise ValueError(f"invalid customFormFields entry for {dt}")
    glossary = data.get("customGlossary")
    if glossary is not None and not (allow_null_patch and glossary is None):
        if not isinstance(glossary, str) or len(glossary) > 4000:
            raise ValueError("customGlossary must be a string of at most 4000 characters")
    custom_views = data.get("customViews")
    if custom_views is not None and not (allow_null_patch and custom_views is None):
        _validate_custom_views(custom_views)
    return data


KNOWN_VIEW_PERMISSIONS = frozenset({
    "attention.read", "attention.write",
    "sales.read", "sales.write",
    "procurement.read", "procurement.write",
    "inventory.read", "inventory.write",
    "production.read", "production.write",
    "finance.read", "finance.write",
    "hr.read", "hr.write",
    "office.read", "office.write",
    "settings.read", "settings.write",
    "system.admin", "chat.use",
})
CUSTOM_VIEW_REQUIRED_KEYS = ("view_id", "title", "route_path", "nav", "permissions", "sources")
CUSTOM_VIEW_ALLOWED_KEYS = frozenset({
    "view_id", "title", "description", "route_path", "aliases", "permissions", "nav", "sources", "hints",
})


def _validate_custom_views(views: object) -> None:
    if not isinstance(views, list) or len(views) > 64:
        raise ValueError("customViews must be a list of at most 64 view definitions")
    seen_ids: set[str] = set()
    seen_routes: set[str] = set()
    for idx, entry in enumerate(views):
        if not isinstance(entry, dict):
            raise ValueError(f"customViews[{idx}] must be a JSON object")
        missing = [k for k in CUSTOM_VIEW_REQUIRED_KEYS if k not in entry]
        if missing:
            raise ValueError(f"customViews[{idx}] missing required keys: {', '.join(missing)}")
        unknown = sorted(set(entry) - CUSTOM_VIEW_ALLOWED_KEYS)
        if unknown:
            raise ValueError(f"customViews[{idx}] has unsupported keys: {', '.join(unknown)}")
        view_id = entry.get("view_id")
        if not isinstance(view_id, str) or not re.fullmatch(r"^[a-z][a-z0-9._-]{1,79}$", view_id):
            raise ValueError(f"customViews[{idx}] has invalid view_id")
        if view_id in seen_ids:
            raise ValueError(f"duplicate customViews view_id: {view_id}")
        seen_ids.add(view_id)
        title = entry.get("title")
        if not isinstance(title, str) or not title.strip() or len(title.strip()) > 80:
            raise ValueError(f"customViews[{idx}] requires a non-empty title <= 80 chars")
        route_path = entry.get("route_path")
        if (
            not isinstance(route_path, str)
            or ".." in route_path
            or "//" in route_path
            or not re.fullmatch(r"^/ext/[A-Za-z0-9][A-Za-z0-9_-]*(?:/[A-Za-z0-9][A-Za-z0-9_-]*){0,3}$", route_path)
        ):
            raise ValueError(f"customViews[{idx}] route_path must match /ext/<slug>")
        if route_path in seen_routes:
            raise ValueError(f"duplicate customViews route_path: {route_path}")
        seen_routes.add(route_path)
        nav = entry.get("nav")
        if not isinstance(nav, dict) or nav.get("group") not in {"日常", "业务", "系统"}:
            raise ValueError(f"customViews[{idx}] nav.group must be one of 日常 / 业务 / 系统")
        label = nav.get("label")
        if not isinstance(label, str) or not label.strip() or len(label.strip()) > 40:
            raise ValueError(f"customViews[{idx}] nav.label must be a non-empty string <= 40 chars")
        if "order" in nav and (isinstance(nav["order"], bool) or not isinstance(nav["order"], int)):
            raise ValueError(f"customViews[{idx}] nav.order must be an integer")
        if "match" in nav and nav["match"] not in {"exact", "prefix"}:
            raise ValueError(f"customViews[{idx}] nav.match must be exact or prefix")
        perms = entry.get("permissions")
        if (
            not isinstance(perms, list)
            or not perms
            or not all(isinstance(p, str) and p in KNOWN_VIEW_PERMISSIONS for p in perms)
        ):
            raise ValueError(f"customViews[{idx}] permissions must be a non-empty subset of known permissions")
        sources = entry.get("sources")
        if not isinstance(sources, list) or not (1 <= len(sources) <= 16):
            raise ValueError(f"customViews[{idx}] sources must contain 1..16 entries")
        for s_idx, src in enumerate(sources):
            if not isinstance(src, dict):
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] must be a JSON object")
            sid = src.get("id")
            stitle = src.get("title")
            skind = src.get("kind")
            if not isinstance(sid, str) or not re.fullmatch(r"^[A-Za-z0-9_.-]{1,64}$", sid):
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] has invalid id")
            if not isinstance(stitle, str) or not stitle.strip():
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] requires title")
            if skind not in {"report", "list"}:
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] kind must be report or list")
            if not isinstance(src.get("filters"), dict) or not isinstance(src.get("params"), list):
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] requires filters object and params list")
            if skind == "report" and (not isinstance(src.get("report_name"), str) or not src["report_name"].strip()):
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] report kind requires report_name")
            if skind == "list" and (not isinstance(src.get("doctype"), str) or not src["doctype"].strip()):
                raise ValueError(f"customViews[{idx}].sources[{s_idx}] list kind requires doctype")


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


def merge_profile_pack(existing: object, patch: dict[str, object]) -> dict[str, object]:
    validate_profile_pack(patch, allow_null_patch=True)
    base = dict(validate_profile_pack(existing)) if isinstance(existing, dict) else {}
    return validate_profile_pack(_merge_profile_dict(base, patch))


def _clear_ai_web_sessions_and_password(frappe, ai_email: str) -> None:
    from frappe.utils.password import remove_encrypted_password

    remove_encrypted_password("User", ai_email, fieldname="password")
    if not (hasattr(frappe, "db") and frappe.db.exists("Sessions", {"user": ai_email})):
        return
    try:
        from frappe.sessions import clear_sessions
    except ImportError:
        clear_sessions = None
    if callable(clear_sessions):
        clear_sessions(user=ai_email, force=True)
    elif callable(getattr(frappe.db, "sql", None)):
        frappe.db.sql("DELETE FROM `tabSessions` WHERE user = %s", (ai_email,))


def _delete_window_lease_strict(frappe, site: str) -> None:
    key = f"bizhub:ai_window:{site}"
    gen_key = f"bizhub:ai_window_gen:{site}"
    cache = getattr(frappe, "cache", None)
    if cache is None:
        return
    if callable(getattr(cache, "ping", None)):
        cache.ping()
    if callable(getattr(cache, "set_value", None)):
        cache.set_value(gen_key, secrets.token_hex(8))
    if callable(getattr(cache, "make_key", None)) and callable(getattr(cache, "delete", None)):
        cache.delete(cache.make_key(key))
    if callable(getattr(cache, "delete_value", None)):
        cache.delete_value(key)
    if callable(getattr(cache, "get_value", None)) and cache.get_value(key) is not None:
        raise RuntimeError("failed to clear AI maintenance window lease")


def _provision_ai_maintenance_account(frappe, site: str, company: str | None, *, action: str = "provision") -> None:
    """Provision bizhub-ai@<site> outside the zero-write service-account loop. Never grant System Manager."""
    from frappe.permissions import add_permission, update_permission_property
    from frappe.utils.password import remove_encrypted_password

    ai_email = f"bizhub-ai@{site}"
    if action == "rekey":
        # Preserve Has Role / User Permission / Custom DocPerm digests during recovery verification;
        # only clear any external AI API credentials, interactive sessions, and transient window lease.
        if frappe.db.exists("User", ai_email):
            roles = {row.role for row in frappe.get_doc("User", ai_email).roles}
            if "System Manager" in roles or "BizHub 所有者" in roles:
                raise RuntimeError("AI maintenance account must never hold owner or System Manager roles")
            frappe.db.set_value("User", ai_email, "api_key", None, update_modified=False)
            remove_encrypted_password("User", ai_email, fieldname="api_secret")
            _clear_ai_web_sessions_and_password(frappe, ai_email)
            frappe.clear_cache(user=ai_email)
        _delete_window_lease_strict(frappe, site)
        return

    if not company:
        raise RuntimeError("company is required to provision AI maintenance account")
    if not frappe.db.exists("Role", AI_MAINTENANCE_ROLE):
        frappe.get_doc({"doctype": "Role", "role_name": AI_MAINTENANCE_ROLE, "desk_access": 1}).insert()
    for table, ptypes in AI_MAINTENANCE_GRANTS:
        if not frappe.db.exists("DocType", table):
            continue
        if not frappe.db.exists("Custom DocPerm", {"parent": table, "role": AI_MAINTENANCE_ROLE, "permlevel": 0, "if_owner": 0}):
            add_permission(table, AI_MAINTENANCE_ROLE)
        for ptype in ptypes:
            if not frappe.db.get_value("Custom DocPerm", {"parent": table, "role": AI_MAINTENANCE_ROLE, "permlevel": 0, "if_owner": 0}, ptype):
                update_permission_property(table, AI_MAINTENANCE_ROLE, 0, ptype, 1)

    wanted_roles = [role for role in AI_MAINTENANCE_USER_ROLES if frappe.db.exists("Role", role)]
    if AI_MAINTENANCE_ROLE not in wanted_roles or "BizHub 只读查询" not in wanted_roles:
        raise RuntimeError("missing required AI maintenance or read-only viewer role")
    if not frappe.db.exists("User", ai_email):
        frappe.get_doc({
            "doctype": "User",
            "email": ai_email,
            "first_name": "bizhub-ai",
            "username": "bizhub-ai",
            "user_type": "System User",
            "enabled": 1,
            "send_welcome_email": 0,
            "roles": [{"role": role} for role in wanted_roles],
        }).insert()
    else:
        ai_doc = frappe.get_doc("User", ai_email)
        current_roles = {row.role for row in ai_doc.roles}
        if "System Manager" in current_roles or "BizHub 所有者" in current_roles:
            raise RuntimeError("reserved AI maintenance identity conflicts with an existing administrator account")
        if AI_MAINTENANCE_ROLE not in current_roles:
            raise RuntimeError("reserved AI maintenance identity conflicts with a pre-existing user account")
        if not ai_doc.enabled or current_roles != set(wanted_roles):
            ai_doc.enabled = 1
            ai_doc.user_type = "System User"
            ai_doc.set("roles", [{"role": role} for role in wanted_roles])
            ai_doc.save()
    _clear_ai_web_sessions_and_password(frappe, ai_email)

    if not frappe.db.exists("User Permission", {"user": ai_email, "allow": "Company", "for_value": company}):
        for stale in frappe.get_all("User Permission", filters={"user": ai_email, "allow": "Company"}, pluck="name"):
            frappe.delete_doc("User Permission", stale, force=True)
        frappe.get_doc({
            "doctype": "User Permission",
            "user": ai_email,
            "allow": "Company",
            "for_value": company,
            "apply_to_all_doctypes": 1,
        }).insert()
    frappe.clear_cache(user=ai_email)

    verified = frappe.get_doc("User", ai_email)
    verified_roles = {row.role for row in verified.roles}
    if not verified.enabled or "System Manager" in verified_roles or verified_roles != set(wanted_roles):
        raise RuntimeError("AI maintenance role boundary check failed")
    permitted = frappe.get_all("User Permission", filters={"user": ai_email, "allow": "Company"},
                               fields=["for_value", "apply_to_all_doctypes"])
    if len(permitted) != 1 or not permitted[0].apply_to_all_doctypes or permitted[0].for_value != company:
        raise RuntimeError("missing exclusive company restriction for AI maintenance account")
    if (
        frappe.has_permission("User", "create", user=ai_email)
        or frappe.has_permission("User", "write", user=ai_email, ignore_share_permissions=True)
        or frappe.has_permission("System Settings", "write", user=ai_email)
    ):
        raise RuntimeError("AI maintenance account unexpectedly gained system administration write access")


def service_accounts(spec, *, provision):
    import frappe
    from frappe.core.doctype.user.user import generate_keys
    from frappe.permissions import add_permission, update_permission_property
    from frappe.utils.password import get_decrypted_password, set_encrypted_password
    from service_access import READABLE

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
            ("bizhub-readonly", "BizHub 只读查询", READABLE, "reader_api_token"),
            ("bizhub-task", "BizHub 任务服务", ("ToDo", "Comment"), "task_api_token"),
            ("bizhub-ingress", "BizHub 收件服务", ("Communication",), "ingress_api_token"),
            ("bizhub-direct", "BizHub 直投收件", ("Company", "Communication", "File"), "direct_api_token"),
            ("bizhub-gateway", "BizHub 身份核验", ("User",), "api_token"),
        )
        for slug, role, tables, key in identities:
            email = f"{slug}@{site}"
            if (spec.get("action") == "rekey" and key in {"ingress_api_token", "direct_api_token"}
                    and not frappe.db.exists("User", email)):
                # Restore must preserve the original role/permission rows. Provision
                # this new identity only after a verified recovery is promoted.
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
                        if key == "direct_api_token" and table == "File":
                            update_permission_property(table, role, 0, "create", 1)
                    if key == "task_api_token":
                        # Revoke both legacy grants on upgrades as well as clean installs.
                        for grant in ("create", "write"):
                            if frappe.db.get_value("Custom DocPerm", {"parent": table, "role": role}, grant):
                                update_permission_property(table, role, 0, grant, 0)
                if not frappe.db.exists("User", email):
                    frappe.get_doc({"doctype": "User", "email": email, "first_name": slug,
                                    "username": slug, "user_type": "System User", "enabled": 1,
                                    "send_welcome_email": 0, "roles": [{"role": role}]}).insert()
                if key in {"reader_api_token", "direct_api_token"}:
                    company = spec["legal_name"]
                    if not frappe.db.exists("User Permission", {"user": email, "allow": "Company", "for_value": company}):
                        frappe.get_doc({"doctype": "User Permission", "user": email, "allow": "Company",
                                        "for_value": company, "apply_to_all_doctypes": 1}).insert()
                frappe.clear_cache(user=email)
            doc = frappe.get_doc("User", email)
            if not doc.enabled or {row.role for row in doc.roles} != {role}:
                raise RuntimeError("service role mismatch, review grants")
            if key in {"reader_api_token", "direct_api_token"}:
                permitted = frappe.get_all("User Permission", filters={"user": email, "allow": "Company"},
                                           fields=["for_value", "apply_to_all_doctypes"])
                if len(permitted) != 1 or not permitted[0].apply_to_all_doctypes:
                    raise RuntimeError("missing exclusive company restriction")
                if spec.get("legal_name", permitted[0].for_value) != permitted[0].for_value:
                    raise RuntimeError("wrong service company")
            for table in tables:
                if not frappe.has_permission(table, "read", user=email):
                    raise RuntimeError("missing service access")
            for table in READABLE:
                if any(frappe.has_permission(table, action, user=email)
                       for action in ("create", "write", "delete", "submit", "cancel", "amend")):
                    raise RuntimeError("service account has business write authority")
            if provision and spec.get("action") == "rekey":
                # Saving User would also rewrite DocShare and role child rows.
                # Rotate only the encrypted field used by Frappe token auth.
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
            _provision_ai_maintenance_account(frappe, site, spec.get("legal_name"), action=spec.get("action") or "provision")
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
            # Includes original names, docstatus, draft contents and cancellations.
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
                    continue  # Pre-upgrade recovery point without this identity.
                if not get_decrypted_password("User", f"{slug}@{site}", fieldname="api_secret"):
                    raise RuntimeError("unreadable service credential")
        columns = frappe.db.sql("SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
                                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
                                "ORDER BY TABLE_NAME,ORDINAL_POSITION")
        if not columns:
            raise RuntimeError("cannot verify schema")
        coverage = {}
        if spec.get("whole_database"):
            # Covers masters, children, settings and auth rows too. Any unsupported
            # table or unknown checksum disqualifies an automatic database restore.
            tables = frappe.db.sql("SELECT TABLE_NAME FROM information_schema.TABLES "
                                   "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME")
            for (table,) in tables:
                escaped = table.replace(chr(96), chr(96) * 2)
                value = frappe.db.sql(f"CHECKSUM TABLE {chr(96)}{escaped}{chr(96)} EXTENDED")
                if len(value) != 1 or value[0][1] is None:
                    raise RuntimeError("incomplete database checksum")
                coverage[table] = int(value[0][1])
            if not {"tabCustomer", "tabItem", "tabCommunication", "tabFile", "tabSingles", "__Auth"} <= coverage.keys():
                raise RuntimeError("missing database tables")
            # bench restore rewrites System Settings' scheduler audit timestamp.
            # Keep the exact checksum above for eligibility AND a logical digest
            # for verifying all actual settings after the official restore.
            singles = frappe.db.sql("SELECT doctype,field,value FROM tabSingles "
                                    "WHERE NOT (doctype='System Settings' AND field IN ('modified','modified_by')) "
                                    "ORDER BY doctype,field,value")
            coverage["settings_digest"] = hashlib.sha256(json.dumps(singles, default=str).encode()).hexdigest()
        return {"coverage": coverage, "site": site, "currency": spec["currency"], "rows": rows, "files": files,
                "schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest(),
                "apps": sorted(frappe.get_installed_apps()), "framework": frappe.__version__}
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
        columns = frappe.db.sql(
            "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
            "ORDER BY TABLE_NAME,ORDINAL_POSITION"
        )
        if not columns:
            raise RuntimeError("cannot verify schema")
        return {"site": site, "schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest()}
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
    credentials.pop("bizhub_ai_window", None)
    credentials.pop("bizhub_profile_pack", None)
    credentials.pop("installed_apps", None)
    credentials.update(saved)
    if saved.get("bizhub_live_books") is True or credentials.get("bizhub_live_books") is True:
        credentials["bizhub_live_books"] = True
    else:
        credentials.pop("bizhub_live_books", None)
    credentials.update(maintenance_mode=1, server_script_enabled=0)
    if spec["disaster"]:
        credentials.update(mute_emails=1, pause_scheduler=1)
    config.write_text(json.dumps(credentials))
    frappe.init(site=site)
    try:
        if profile_pack is not None:
            update_site_config("bizhub_profile_pack", profile_pack, site_config_path=str(config))
        frappe.connect()
        _delete_window_lease_strict(frappe, site)
    finally:
        frappe.destroy()
    return {"status": "ok"}


def manage_ai_access(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.utils.password import get_decrypted_password, remove_encrypted_password, set_encrypted_password
    from service_access import _current_authority_epoch, has_access

    site = str(spec["site"])
    action = spec["action"]
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        ai_email = f"bizhub-ai@{site}"
        if action == "ai_access_issue":
            _provision_ai_maintenance_account(frappe, site, str(spec["legal_name"]), action="provision")
            api_key = str(frappe.db.get_value("User", ai_email, "api_key") or "").strip()
            if not api_key:
                api_key = frappe.generate_hash(length=15)
                frappe.db.set_value("User", ai_email, "api_key", api_key, update_modified=False)
            api_secret = secrets.token_hex(24)
            set_encrypted_password("User", ai_email, api_secret, fieldname="api_secret")
            frappe.clear_cache(user=ai_email)
            frappe.db.commit()
            return {"status": "ok", "user": ai_email, "ai_api_token": f"{api_key}:{api_secret}"}
        if action == "ai_access_revoke":
            if frappe.db.exists("User", ai_email):
                frappe.db.set_value("User", ai_email, "api_key", None, update_modified=False)
                remove_encrypted_password("User", ai_email, fieldname="api_secret")
                _clear_ai_web_sessions_and_password(frappe, ai_email)
                frappe.clear_cache(user=ai_email)
            _delete_window_lease_strict(frappe, site)
            frappe.db.commit()
            return {"status": "revoked", "user": ai_email}
        if action == "ai_access_status":
            exists = bool(frappe.db.exists("User", ai_email))
            api_key = str(frappe.db.get_value("User", ai_email, "api_key") or "").strip() if exists else ""
            has_secret = bool(api_key and get_decrypted_password("User", ai_email, fieldname="api_secret", raise_exception=False))
            lease = frappe.cache.get_value(f"bizhub:ai_window:{site}")
            gen_now = frappe.cache.get_value(f"bizhub:ai_window_gen:{site}") or 0
            expires_at = lease.get("expires_at") if isinstance(lease, dict) else None
            expected_boot_id = spec.get("expected_boot_id")
            boot_ok = (
                expected_boot_id is None
                or (expected_boot_id != "__stopped__" and isinstance(lease, dict)
                    and lease.get("container_boot_id") == expected_boot_id)
            )
            window_open = bool(
                has_access()
                and boot_ok
                and isinstance(lease, dict)
                and lease.get("site") == site
                and lease.get("authority_epoch") == _current_authority_epoch()
                and lease.get("gen", 0) == gen_now
                and type(expires_at) in (int, float)
                and math.isfinite(expires_at)
                and time.time() < expires_at
            )
            return {
                "status": "ok",
                "user": ai_email,
                "account_present": exists,
                "has_api_key": has_secret,
                "window_open": window_open,
                "window_expires_at": expires_at if window_open else None,
                "live_books": bool(frappe.conf.get("bizhub_live_books")),
            }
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
        live_before = before.get("bizhub_live_books")
        patch = spec.get("patch")
        if not isinstance(patch, dict):
            raise ValueError("profile patch must be a JSON object")
        merged = merge_profile_pack(before.get("bizhub_profile_pack"), patch)
        update_site_config("bizhub_profile_pack", merged, site_config_path=str(config_path))
        after = json.loads(config_path.read_text(encoding="utf-8"))
        if live_before is True and after.get("bizhub_live_books") is not True:
            update_site_config("bizhub_live_books", True, site_config_path=str(config_path))
            after = json.loads(config_path.read_text(encoding="utf-8"))
        if after.get("bizhub_live_books") != live_before or after.get("bizhub_profile_pack") != merged:
            raise RuntimeError("profile pack writeback verification failed")
        frappe.connect()
        frappe.clear_cache()
    finally:
        frappe.destroy()
    digest = hashlib.sha256(
        json.dumps(merged, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {"status": "updated", "site": site, "keys": sorted(merged.keys()), "profile_sha256": digest}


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
        input=json.dumps({
            "site": site,
            "db_root_password": db_root_password,
            "admin_password": admin_password,
        }),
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

    # Run official ERPNext setup wizard once if the target company does not yet exist.
    # ERPNext v16 install_fixtures reads setup arguments via attribute access (frappe._dict).
    if not frappe.db.exists("Company", payload["legal_name"]):
        from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
        from erpnext.setup.setup_wizard.setup_wizard import setup_complete
        from frappe.desk.page.setup_wizard.install_fixtures import update_genders
        # ERPNext's programmatic company setup skips Frappe's Gender fixtures.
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

    # Enable standard ERPNext username login and persist the planned IANA timezone
    frappe.db.set_single_value("System Settings", "allow_login_using_user_name", 1)
    frappe.db.set_single_value("System Settings", "time_zone", payload["timezone"])
    frappe.cache.delete_value("time_zone")

    # Ensure Administrator password matches the TTY-provided password
    update_password("Administrator", payload["admin_password"])

    # Ensure BizHub roles exist
    for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
        if not frappe.db.exists("Role", role_name):
            frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)

    # Ensure custom admin username (e.g. 'admin') can log in via /api/method/login
    admin_user = payload["admin_username"]
    if admin_user.split("@", 1)[0].strip().lower() in {"bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway", "bizhub-ai"}:
        raise RuntimeError("administrator username cannot use a reserved service identity")
    if admin_user.lower() != "administrator":
        admin_email = admin_user if "@" in admin_user else f"{admin_user}@{site}"
        desired_roles = (
            "System Manager",
            "HR Manager",
            "HR User",
            "Item Manager",
            "Accounts Manager",
            "Accounts User",
            "Stock Manager",
            "Stock User",
            "Purchase Manager",
            "Purchase Master Manager",
            "Purchase User",
            "Sales Manager",
            "Sales Master Manager",
            "Sales User",
            "Manufacturing Manager",
            "Manufacturing User",
            "BizHub 所有者",
            # bizhub_erp fixture role for owner page actions; never for service or staff accounts.
            "BizHub 页面写账",
        )
        if not frappe.db.exists("User", admin_email):
            user_doc = frappe.get_doc({
                "doctype": "User",
                "email": admin_email,
                "first_name": admin_user,
                "username": admin_user,
                "enabled": 1,
                "user_type": "System User",
                "send_welcome_email": 0,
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
    # Data Import checks the site setting even when bench schedule is running.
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
        "status": "ok",
        "site": site,
        "company": payload["legal_name"],
        "abbr": payload["abbr"],
        "installed_apps": installed_apps,
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""
    inner_payload = json.dumps({
        "site": site,
        "legal_name": legal_name,
        "abbr": abbr,
        "sample_tax_id": spec.get("sample_tax_id") if created_site else None,
        "country": country,
        "timezone": timezone_name,
        "currency": currency,
        "year": year,
        "admin_username": admin_username,
        "admin_password": admin_password,
    })
    proc = subprocess.run(
        [BENCH_PY, "-c", inner_script],
        input=inner_payload,
        text=True,
        capture_output=True,
        check=False,
    )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()
        raise RuntimeError(f"site setup failed: {detail[-3000:]}")
    lines = [line for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    if not lines:
        raise RuntimeError(f"site setup returned no JSON payload: {proc.stdout[-1000:]}")
    result = json.loads(lines[-1])
    result["created_site"] = created_site
    result.update(service_accounts(spec, provision=True))
    ro_password = spec.get("ro_password") or "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(36)
    )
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
    "valuation_rate", "incoming_rate", "last_purchase_rate", "standard_rate",
    "gross_profit", "gross_profit_percent", "buying_amount",
})


def pre_custom_apply_check(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.utils.background_jobs import is_job_enqueued

    operation = str(spec.get("operation") or "custom")
    op_desc = "running update" if operation == "update" else "applying or rolling back a customer pack"
    status_info = manage_ai_access({
        "action": "ai_access_status",
        "site": spec["site"],
        "expected_boot_id": spec.get("expected_boot_id"),
    })
    if status_info.get("window_open"):
        raise RuntimeError(f"close the active AI maintenance window before {op_desc}")

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    cfg_raw = json.loads(config_path.read_text(encoding="utf-8"))
    raw_pack = cfg_raw.get("bizhub_profile_pack")
    current_pack = validate_profile_pack(raw_pack) if raw_pack is not None else None
    frappe.init(site=site)
    frappe.connect()
    try:
        candidates = frappe.get_all(
            "Data Import",
            filters={"status": ["in", ["Pending", "In Progress"]]},
            fields=["name", "reference_doctype", "status"],
        ) or []
        in_flight = [
            row for row in candidates
            if row.get("status") == "In Progress" or is_job_enqueued(f"data_import||{row.get('name')}")
        ]
        if in_flight:
            raise RuntimeError(f"in-flight Data Import jobs must complete before {op_desc}")
        columns = frappe.db.sql(
            "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
            "ORDER BY TABLE_NAME,ORDINAL_POSITION"
        )
        if not columns:
            raise RuntimeError("cannot verify schema")
        pending_schema_sync = _has_pending_schema_sync(frappe, columns)
        installed_apps = list(frappe.get_installed_apps())
        pack_modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
        custom_doctypes = (
            frappe.get_all("DocType", filters={"module": ["in", pack_modules]}, pluck="name") or []
            if pack_modules else []
        )
        return {
            "status": "ok",
            "site": site,
            "schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest(),
            "installed_apps": installed_apps,
            "custom_doctypes": sorted(custom_doctypes),
            "profile_pack": current_pack,
            "pending_schema_sync": pending_schema_sync,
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
        cf_rows = frappe.get_all(
            "Custom Field",
            fields=list(CUSTOM_FIELD_EXPORT_KEYS),
            order_by="idx asc, creation asc",
        ) or []
        ps_rows = frappe.get_all(
            "Property Setter",
            fields=list(PROPERTY_SETTER_EXPORT_KEYS),
            order_by="creation asc",
        ) or []
        clean_cf = [
            {k: row.get(k) for k in CUSTOM_FIELD_EXPORT_KEYS if row.get(k) is not None}
            for row in cf_rows
        ]
        clean_ps = [
            {k: row.get(k) for k in PROPERTY_SETTER_EXPORT_KEYS if row.get(k) is not None}
            for row in ps_rows
        ]
        custom_dt_rows = frappe.get_all(
            "DocType",
            filters={"custom": 1},
            fields=["name", "istable"],
            order_by="istable desc, creation asc",
        ) or []
        strip_meta = {"creation", "modified", "modified_by", "owner", "docstatus", "idx", "parent", "parentfield", "parenttype"}
        custom_dt_defs: list[dict[str, object]] = []
        for dt_row in custom_dt_rows:
            dt_name = str(dt_row.get("name") or "").strip()
            if not dt_name:
                continue
            raw_doc = frappe.get_doc("DocType", dt_name).as_dict(no_nulls=True)
            cleaned_doc: dict[str, object] = {}
            for k, v in raw_doc.items():
                if k in strip_meta:
                    continue
                if isinstance(v, list):
                    cleaned_doc[k] = [
                        {ck: cv for ck, cv in item.items() if ck not in (strip_meta - {"idx"})}
                        if isinstance(item, dict) else item
                        for item in v
                    ]
                else:
                    cleaned_doc[k] = v
            custom_dt_defs.append(cleaned_doc)
        return {
            "status": "ok",
            "site": site,
            "custom_fields": clean_cf,
            "property_setters": clean_ps,
            "custom_doctypes_defs": custom_dt_defs,
        }
    finally:
        frappe.destroy()


def apply_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    import frappe
    from frappe.installer import update_site_config
    from service_access import _verify_post_window_locks

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    apps_txt = SITES_DIR / "apps.txt"
    if not apps_txt.is_file() or "customer_pack" not in apps_txt.read_text(encoding="utf-8").splitlines():
        raise RuntimeError("customer_pack is missing from sites/apps.txt; run erp-configurator first")
    raw_pack = spec.get("profile_pack")
    validated_pack = validate_profile_pack(raw_pack if raw_pack is not None else {})

    check_proc = subprocess.run(
        [
            BENCH_PY, "-c",
            "import json, os, sys, frappe; os.chdir('/home/frappe/frappe-bench/sites'); "
            "frappe.init(site=sys.argv[1]); frappe.connect(); "
            "print(json.dumps(list(frappe.get_installed_apps()))); frappe.destroy()",
            site,
        ],
        cwd=str(BENCH_DIR),
        text=True,
        capture_output=True,
        check=False,
        timeout=120,
    )
    if check_proc.returncode != 0:
        raise RuntimeError(f"failed to inspect installed apps: {(check_proc.stderr or check_proc.stdout).strip()[-1000:]}")
    installed_before = json.loads(check_proc.stdout.strip().splitlines()[-1])
    if "customer_pack" not in installed_before:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    run_bench(["bench", "--site", site, "migrate"])

    sync_script = r"""
import json, os, sys
from pathlib import Path
import frappe
from frappe.model.sync import sync_for

site = sys.argv[1]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    frappe.set_user("Administrator")
    # Force-sync customer_pack standard definitions (e.g. Report roles) regardless of DB modified timestamp.
    sync_for("customer_pack", force=True, reset_permissions=True)
    app_path = Path(frappe.get_app_path("customer_pack"))
    modules = frappe.get_all("Module Def", filters={"app_name": "customer_pack"}, pluck="name") or []
    for mod in modules:
        mod_dir = app_path / frappe.scrub(mod) / "report"
        db_reports = frappe.get_all("Report", filters={"module": mod, "is_standard": "Yes"}, pluck="name") or []
        for rep in db_reports:
            rep_json = mod_dir / frappe.scrub(rep) / f"{frappe.scrub(rep)}.json"
            if not rep_json.is_file():
                frappe.delete_doc("Report", rep, ignore_permissions=True, force=True)
    frappe.db.commit()
    frappe.clear_cache()
finally:
    frappe.destroy()
"""
    sync_proc = subprocess.run(
        [BENCH_PY, "-c", sync_script, site],
        cwd=str(BENCH_DIR),
        text=True,
        capture_output=True,
        check=False,
        timeout=180,
    )
    if sync_proc.returncode != 0:
        raise RuntimeError(f"failed to force-sync customer_pack definitions: {(sync_proc.stderr or sync_proc.stdout).strip()[-1000:]}")

    os.chdir(SITES_DIR)
    config_path = SITES_DIR / site / "site_config.json"
    frappe.init(site=site)
    try:
        before_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        live_before = before_cfg.get("bizhub_live_books")
        update_site_config("bizhub_profile_pack", validated_pack, site_config_path=str(config_path))
        after_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if live_before is True and after_cfg.get("bizhub_live_books") is not True:
            update_site_config("bizhub_live_books", True, site_config_path=str(config_path))
            after_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if after_cfg.get("bizhub_live_books") != live_before or after_cfg.get("bizhub_profile_pack") != validated_pack:
            raise RuntimeError("profile pack writeback verification failed during custom apply")
        frappe.connect()
        _sync_custom_field_target_tables(frappe)
        _delete_window_lease_strict(frappe, site)
        frappe.clear_cache()
        frappe.db.commit()
        cost_issues, blocked_workflows = _verify_post_window_locks(frappe)
        if cost_issues or blocked_workflows:
            raise RuntimeError("post-apply cost or workflow lock verification failed")
        columns = frappe.db.sql(
            "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
            "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
            "ORDER BY TABLE_NAME,ORDINAL_POSITION"
        )
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" not in installed_after:
        raise RuntimeError("customer_pack missing from installed_apps after apply")
    profile_sha = hashlib.sha256(
        json.dumps(validated_pack, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    return {
        "status": "ok",
        "site": site,
        "installed_apps": installed_after,
        "schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest(),
        "profile_sha256": profile_sha,
    }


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
        live_before = before_cfg.get("bizhub_live_books")
        if validated_restore is not None:
            update_site_config("bizhub_profile_pack", validated_restore, site_config_path=str(config_path))
        elif "bizhub_profile_pack" in before_cfg:
            cleaned_cfg = dict(before_cfg)
            cleaned_cfg.pop("bizhub_profile_pack", None)
            config_path.write_text(json.dumps(cleaned_cfg, indent=1, sort_keys=True) + "\n", encoding="utf-8")
        after_cfg = json.loads(config_path.read_text(encoding="utf-8"))
        if live_before is True and after_cfg.get("bizhub_live_books") is not True:
            update_site_config("bizhub_live_books", True, site_config_path=str(config_path))
        _delete_window_lease_strict(frappe, site)
        frappe.clear_cache()
        frappe.db.commit()
        installed_after = list(frappe.get_installed_apps())
    finally:
        frappe.destroy()
    if "customer_pack" in installed_after:
        raise RuntimeError("customer_pack still present in installed_apps after detach")
    return {"status": "ok", "site": site, "installed_apps": installed_after}


def _normalize_sql_col_type(raw_type: str) -> str:
    base = str(raw_type or "").strip().lower().split()[0] if str(raw_type or "").strip() else ""
    if base == "json":
        return "longtext"
    return re.sub(r"^(tiny|small|medium|big)?int\(\d+\)$", lambda m: f"{m.group(1) or ''}int", base)


def _has_pending_schema_sync(frappe, columns: object) -> bool:
    try:
        from frappe.model import no_value_fields, table_fields
    except ImportError:
        no_value_fields = ("Section Break", "Column Break", "Tab Break", "HTML", "Button", "Image", "Fold", "Heading")
        table_fields = ("Table", "Table MultiSelect")
    try:
        from frappe.database.schema import get_definition as frappe_col_def
    except ImportError:
        frappe_col_def = None
    non_col_types = set(no_value_fields) | set(table_fields)
    col_types_by_table: dict[str, dict[str, str]] = {}
    for col_row in (columns or []):
        col_types_by_table.setdefault(str(col_row[0]), {})[str(col_row[1])] = str(col_row[2] or "")
    dt_cache: dict[str, tuple[bool, bool, bool]] = {}
    for cf in frappe.get_all(
        "Custom Field",
        fields=["dt", "fieldname", "fieldtype", "options", "is_virtual", "length", "precision"],
    ) or []:
        dt, fname = str(cf.get("dt") or "").strip(), str(cf.get("fieldname") or "").strip()
        ftype, opts = str(cf.get("fieldtype") or "").strip(), str(cf.get("options") or "").strip()
        if not dt or not fname:
            continue
        if dt not in dt_cache:
            vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) if frappe.db.exists("DocType", dt) else None
            dt_cache[dt] = (vals is not None, bool((vals or {}).get("issingle")), bool((vals or {}).get("is_virtual")))
        exists_dt, is_single, is_virtual_dt = dt_cache[dt]
        if not exists_dt:
            return True
        if ftype in ("Link", "Table", "Table MultiSelect") and opts and not frappe.db.exists("DocType", opts):
            return True
        if is_single or is_virtual_dt or bool(cf.get("is_virtual")) or ftype in non_col_types:
            continue
        live_type = (col_types_by_table.get(f"tab{dt}") or {}).get(fname)
        if live_type is None:
            return True
        if frappe_col_def is not None:
            eff_ftype, eff_prec, eff_len, eff_opts = ftype, cf.get("precision"), cf.get("length"), opts
            if callable(getattr(frappe, "get_meta", None)):
                try:
                    eff_df = frappe.get_meta(dt, cached=False).get_field(fname)
                except Exception:
                    eff_df = None
                if eff_df is not None:
                    if getattr(eff_df, "is_virtual", 0):
                        continue
                    eff_ftype = str(getattr(eff_df, "fieldtype", None) or eff_ftype)
                    eff_prec = getattr(eff_df, "precision", eff_prec)
                    eff_len = getattr(eff_df, "length", eff_len)
                    eff_opts = str(getattr(eff_df, "options", None) or eff_opts)
            try:
                expected_def = frappe_col_def(eff_ftype, precision=eff_prec, length=eff_len, options=eff_opts)
            except TypeError:
                expected_def = frappe_col_def(eff_ftype, precision=eff_prec, length=eff_len)
            if expected_def and _normalize_sql_col_type(live_type) != _normalize_sql_col_type(expected_def):
                return True
    return False


MIGRATE_MUTABLE_DOCTYPES = frozenset({
    "DocType", "DocField", "DocPerm", "DocType Action", "DocType Link", "DocType State",
    "Custom Field", "Property Setter", "Customize Form", "Customize Form Field",
    "Client Script", "Server Script", "Module Def", "Patch Log", "Installed Application",
    "Package", "Package Release", "Package Import", "Workspace", "Workspace Link",
    "Workspace Shortcut", "Workspace Chart", "Workspace Number Card", "Workspace Quick List",
    "Workspace Custom Block", "Number Card", "Number Card Link", "Dashboard", "Dashboard Chart",
    "Dashboard Chart Field", "Dashboard Chart Link", "Dashboard Chart Source", "Custom HTML Block",
    "Report", "Report Column", "Report Filter", "Page", "Print Format", "Print Style",
    "Web Form", "Web Form Field", "WebFormListColumn", "Web Template", "Web Template Field",
    "Portal Menu Item", "Navbar Item", "Onboarding Step", "Onboarding Step Map",
    "Module Onboarding", "Tour", "Form Tour", "Form Tour Step", "Kanban Board",
    "Kanban Board Column", "List Filter", "List View Settings", "Desktop Icon",
    "Role", "Role Profile", "Has Role", "Custom Role", "Custom DocPerm", "DocShare",
    "User Permission", "User", "User Type", "User Social Login", "User Email",
    "DefaultValue", "Singles", "Sessions", "OAuth Client", "OAuth Bearer Token",
    "OAuth Authorization Code", "Scheduled Job Type", "Scheduled Job Log", "Error Log",
    "Activity Log", "Access Log", "Route History", "Console Log", "View Log",
    "Energy Point Log", "Notification Settings", "Notification Subscribed Document",
    "Version", "Deleted Document", "Prepared Report", "RQ Job",
    "Language", "Translation", "Gender", "Salutation", "Country", "Currency",
    "Domain", "Active Domain", "Has Domain", "Portal Settings",
})
MIGRATE_MUTABLE_RAW_TABLES = frozenset(f"tab{dt}" for dt in MIGRATE_MUTABLE_DOCTYPES)


def _collect_protected_raw_tables(frappe) -> set[str]:
    rows = frappe.db.sql(
        "SELECT TABLE_NAME FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA=DATABASE() AND TABLE_TYPE='BASE TABLE' ORDER BY TABLE_NAME"
    )
    out: set[str] = set()
    for (raw_name,) in (rows or []):
        t = str(raw_name or "")
        if (
            not t
            or t.startswith("__")
            or t in MIGRATE_MUTABLE_RAW_TABLES
            or any(ord(c) < 32 for c in t)
            or chr(96) in t
        ):
            continue
        out.add(t)
    return out


MIGRATE_MUTABLE_SINGLES = frozenset({
    "System Settings", "Installed Applications", "Portal Settings", "Website Settings",
    "Navbar Settings", "Log Settings", "Global Search Settings",
})


def _business_singles_digest(frappe) -> str:
    placeholders = ", ".join(["%s"] * len(MIGRATE_MUTABLE_SINGLES))
    rows = frappe.db.sql(
        f"SELECT doctype, field, value FROM `tabSingles` "
        f"WHERE doctype NOT IN ({placeholders}) "
        f"AND field NOT IN ('modified', 'modified_by') "
        f"ORDER BY doctype, field, value",
        tuple(sorted(MIGRATE_MUTABLE_SINGLES)),
    )
    return hashlib.sha256(json.dumps(rows, default=str).encode("utf-8")).hexdigest()


def business_projection_digest(spec: dict[str, object]) -> dict[str, object]:
    import frappe

    site = str(spec["site"])
    read_site_db_name(site, sites_dir=SITES_DIR)
    baseline = spec.get("baseline") if isinstance(spec.get("baseline"), dict) else None
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        files: dict[str, str] = {}
        for tree in ("public/files", "private/files"):
            root = SITES_DIR / site / tree
            for path in sorted(root.rglob("*")):
                if path.is_symlink():
                    raise RuntimeError("linked attachment")
                if path.is_file():
                    with path.open("rb") as handle:
                        files[str(path.relative_to(SITES_DIR / site))] = hashlib.file_digest(handle, "sha256").hexdigest()
        singles_digest = _business_singles_digest(frappe)
        col_rows = frappe.db.sql(
            "SELECT TABLE_NAME, COLUMN_NAME, DATA_TYPE FROM information_schema.COLUMNS "
            "WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME, ORDINAL_POSITION"
        )
        cols_by_raw_table: dict[str, list[str]] = {}
        col_dtypes: dict[tuple[str, str], str] = {}
        for raw_t, raw_c, raw_dt in col_rows:
            t_str, c_str = str(raw_t), str(raw_c)
            if any(ord(ch) < 32 for ch in c_str) or chr(96) in c_str:
                raise RuntimeError("invalid column identifier")
            cols_by_raw_table.setdefault(t_str, []).append(c_str)
            col_dtypes[(t_str, c_str)] = str(raw_dt or "").lower()

        def _hash_projected_raw_table(raw_table: str, proj_cols: list[str]) -> list[object]:
            if not proj_cols:
                raise RuntimeError(f"missing projection columns for {raw_table}")
            q = chr(96)
            select_exprs = [
                f"CAST({q}{c}{q} AS CHAR) AS {q}{c}{q}"
                if col_dtypes.get((raw_table, c)) in ("decimal", "numeric", "newdecimal", "double", "float")
                else f"{q}{c}{q}"
                for c in proj_cols
            ]
            select_list = ", ".join(select_exprs)
            order_cols = ", ".join(f"{q}{c}{q}" for c in proj_cols)
            order_clause = f"{q}name{q}" if "name" in proj_cols else order_cols
            digest = hashlib.sha256()
            count = 0
            submitted = 0
            for row in frappe.db.sql(
                f"SELECT {select_list} FROM {q}{raw_table}{q} ORDER BY {order_clause}",
                as_dict=True,
                as_iterator=True,
            ):
                digest.update(json.dumps(row, default=str, sort_keys=True).encode() + b"\n")
                count += 1
                submitted += int(str(row.get("docstatus")) == "1" or row.get("docstatus") == 1)
            return [count, submitted, digest.hexdigest()]

        current_tables = _collect_protected_raw_tables(frappe)
        if baseline is None:
            captured: dict[str, dict[str, object]] = {}
            for raw_table in sorted(current_tables):
                t_cols = cols_by_raw_table.get(raw_table) or []
                if not t_cols:
                    continue
                captured[raw_table] = {
                    "columns": t_cols,
                    "stats": _hash_projected_raw_table(raw_table, t_cols),
                }
            return {"site": site, "files": files, "singles_digest": singles_digest, "tables": captured}

        if (
            baseline.get("site") != site
            or baseline.get("files") != files
            or baseline.get("singles_digest") != singles_digest
        ):
            return {"unchanged": False, "mismatch": "files_or_singles"}
        base_tables = baseline.get("tables")
        if not isinstance(base_tables, dict) or not base_tables:
            return {"unchanged": False, "mismatch": "baseline"}
        for raw_table, entry in sorted(base_tables.items()):
            if any(ord(ch) < 32 for ch in raw_table) or chr(96) in raw_table:
                return {"unchanged": False, "mismatch": raw_table}
            proj_cols = entry.get("columns") if isinstance(entry, dict) else None
            exp_stats = entry.get("stats") if isinstance(entry, dict) else None
            live_cols = set(cols_by_raw_table.get(raw_table) or [])
            if not isinstance(proj_cols, list) or not proj_cols or not set(proj_cols) <= live_cols:
                return {"unchanged": False, "mismatch": raw_table}
            if _hash_projected_raw_table(raw_table, [str(c) for c in proj_cols]) != exp_stats:
                return {"unchanged": False, "mismatch": raw_table}
        q = chr(96)
        for extra_table in sorted(current_tables - set(base_tables.keys())):
            cnt_row = frappe.db.sql(f"SELECT COUNT(*) FROM {q}{extra_table}{q}")
            if not cnt_row or int(cnt_row[0][0]) != 0:
                return {"unchanged": False, "mismatch": extra_table}
        return {"unchanged": True}
    finally:
        frappe.destroy()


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


def _sync_custom_field_target_tables(frappe) -> None:
    for dt in sorted({
        str(r.get("dt") or "").strip()
        for r in (frappe.get_all("Custom Field", fields=["dt"]) or [])
        if str(r.get("dt") or "").strip()
    }):
        if frappe.db.exists("DocType", dt):
            dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
            if not dt_vals.get("issingle") and not dt_vals.get("is_virtual"):
                frappe.clear_cache(doctype=dt)
                frappe.db.updatedb(dt)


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
        _delete_window_lease_strict(frappe, site)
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
    from service_access import _verify_post_window_locks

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
        company_doc = frappe.get_doc("Company", spec["legal_name"])
        if company_doc.default_currency != spec["currency"]:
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
        cost_issues, blocked_workflows = _verify_post_window_locks(frappe)
        if cost_issues or blocked_workflows:
            raise RuntimeError(f"pre-traffic cost or workflow lock check failed: {cost_issues or blocked_workflows}")
        columns = frappe.db.sql("SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
                                "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() ORDER BY TABLE_NAME,ORDINAL_POSITION")
        if not columns:
            raise RuntimeError("cannot verify schema before traffic release")
        if _has_pending_schema_sync(frappe, columns):
            raise RuntimeError("pending Custom Field schema sync remained incomplete before traffic release")
        return {"status": "ok", "site": site, "installed_apps": installed_apps,
                "schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest()}
    finally:
        frappe.destroy()


def smoke_test_custom_pack(spec: dict[str, object]) -> dict[str, object]:
    site = str(spec.get("site") or "test.bizhub.local")
    phase = str(spec.get("phase") or "all")
    if phase not in ("all", "prepare", "migrate_and_verify"):
        raise ValueError(f"unsupported rehearsal phase: {phase!r}")
    require_customer_pack = bool(spec.get("require_customer_pack", True))
    install_pack_in_prepare = bool(spec.get("install_pack_in_prepare", False))
    pack_already_installed = bool(spec.get("pack_already_installed", False))
    db_root_password = str(spec.get("db_root_password") or "")
    if phase in ("all", "prepare") and not db_root_password:
        raise RuntimeError("missing ephemeral MariaDB root password")
    apps_txt = SITES_DIR / "apps.txt"
    if phase in ("all", "migrate_and_verify") and require_customer_pack and (
        not apps_txt.is_file() or "customer_pack" not in apps_txt.read_text(encoding="utf-8").splitlines()
    ):
        raise RuntimeError("customer_pack is missing from ephemeral sites/apps.txt")
    if phase == "prepare" and install_pack_in_prepare and (
        not apps_txt.is_file() or "customer_pack" not in apps_txt.read_text(encoding="utf-8").splitlines()
    ):
        raise RuntimeError("customer_pack is missing from baseline ephemeral sites/apps.txt")
    validated_pack = validate_profile_pack(spec.get("profile_pack") or {})
    currency = str(spec.get("currency") or "CNY").upper()
    country = CURRENCY_COUNTRIES.get(currency, "China")
    timezone_name = str(spec.get("timezone") or "Asia/Shanghai")

    if phase in ("all", "prepare"):
        admin_password = secrets.token_urlsafe(24)
        create_site_in_process(site, db_root_password, admin_password)
        run_bench(["bench", "--site", site, "install-app", "erpnext"])
        run_bench(["bench", "--site", site, "install-app", "bizhub_erp"])
        if install_pack_in_prepare:
            run_bench(["bench", "--site", site, "install-app", "customer_pack"])

        prep_script = r"""
import hashlib, json, os, sys
import frappe
from erpnext.accounts.doctype.account.chart_of_accounts.chart_of_accounts import get_charts_for_country
from erpnext.setup.setup_wizard.setup_wizard import setup_complete
from frappe.desk.page.setup_wizard.install_fixtures import update_genders

payload = json.loads(sys.stdin.read())
site = payload["site"]
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    frappe.set_user("Administrator")
    company = "Smoke Test Co"
    if not frappe.db.exists("Company", company):
        update_genders()
        charts = get_charts_for_country(payload["country"]) or ["Standard"]
        chart_name = "Standard" if "Standard" in charts else charts[0]
        setup_complete(frappe._dict({
            "language": "en",
            "country": payload["country"],
            "timezone": payload["timezone"],
            "currency": payload["currency"],
            "company_name": company,
            "company_abbr": "STC",
            "chart_of_accounts": chart_name,
            "fy_start_date": "2026-01-01",
            "fy_end_date": "2026-12-31",
            "full_name": "Smoke Admin",
            "email": "smoke-admin@example.invalid",
            "password": payload["admin_password"],
            "setup_demo": 0,
        }))
    for role_name, desk_access in (("BizHub 所有者", 1), ("BizHub 只读查询", 1), ("BizHub 只读查看", 0)):
        if not frappe.db.exists("Role", role_name):
            frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": desk_access}).insert(ignore_permissions=True)

    deferred_dt_fields = []
    deferred_dt_props = []
    for dt_def in payload.get("custom_doctypes_defs") or []:
        dt_name = dt_def.get("name") if isinstance(dt_def, dict) else None
        if dt_name and not frappe.db.exists("DocType", dt_name):
            mod_name = dt_def.get("module")
            if mod_name and not frappe.db.exists("Module Def", mod_name):
                frappe.get_doc({"doctype": "Module Def", "module_name": mod_name, "custom": 1}).insert(ignore_permissions=True)
            for perm_row in dt_def.get("permissions") or []:
                r_name = perm_row.get("role") if isinstance(perm_row, dict) else None
                if r_name and not frappe.db.exists("Role", r_name):
                    frappe.get_doc({"doctype": "Role", "role_name": r_name}).insert(ignore_permissions=True)
            ready_fields = []
            had_deferred = False
            for f_item in dt_def.get("fields") or []:
                if (
                    isinstance(f_item, dict)
                    and f_item.get("fieldtype") in ("Link", "Table", "Table MultiSelect")
                    and f_item.get("options")
                    and f_item.get("options") != dt_name
                    and not frappe.db.exists("DocType", f_item["options"])
                ):
                    deferred_dt_fields.append((dt_name, f_item))
                    had_deferred = True
                else:
                    ready_fields.append(f_item)
            insert_def = {**dt_def, "doctype": "DocType", "custom": 1, "fields": ready_fields}
            if had_deferred:
                saved_props = {}
                for p_key in ("title_field", "image_field", "timeline_field", "nsm_parent_field", "default_print_format"):
                    if insert_def.get(p_key):
                        saved_props[p_key] = insert_def.pop(p_key)
                if saved_props:
                    deferred_dt_props.append((dt_name, saved_props))
            frappe.get_doc(insert_def).insert(ignore_permissions=True)
    for dt_name, f_item in deferred_dt_fields:
        if f_item.get("options") and frappe.db.exists("DocType", f_item["options"]):
            dt_doc = frappe.get_doc("DocType", dt_name)
            dt_doc.append("fields", f_item)
            dt_doc.save(ignore_permissions=True)
    for dt_name, saved_props in deferred_dt_props:
        dt_doc = frappe.get_doc("DocType", dt_name)
        dt_doc.update(saved_props)
        dt_doc.save(ignore_permissions=True)

    deferred_cf = []
    for cf in payload.get("custom_fields") or []:
        dt = cf.get("dt")
        fieldname = cf.get("fieldname")
        if not dt or not fieldname or not frappe.db.exists("DocType", dt):
            deferred_cf.append(cf)
            continue
        if cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect") and cf.get("options") and not frappe.db.exists("DocType", cf["options"]):
            deferred_cf.append(cf)
            continue
        if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fieldname}):
            doc_data = {"doctype": "Custom Field", **cf}
            insert_after = doc_data.get("insert_after")
            if insert_after and insert_after not in ("", "append"):
                meta = frappe.get_meta(dt)
                if not meta.has_field(insert_after):
                    doc_data.pop("insert_after", None)
            frappe.get_doc(doc_data).insert(ignore_permissions=True)

    for ps in payload.get("property_setters") or []:
        dt = ps.get("doc_type")
        prop = ps.get("property")
        if not dt or not prop or not frappe.db.exists("DocType", dt):
            continue
        if not frappe.db.exists("Property Setter", {"doc_type": dt, "field_name": ps.get("field_name"), "property": prop}):
            frappe.get_doc({"doctype": "Property Setter", **ps}).insert(ignore_permissions=True)

    frappe.db.commit()
    frappe.clear_cache()
    columns = frappe.db.sql(
        "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "ORDER BY TABLE_NAME,ORDINAL_POSITION"
    )
    print(json.dumps({
        "status": "prepared",
        "pre_schema": hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest(),
        "deferred_cf": deferred_cf,
    }))
finally:
    frappe.destroy()
"""
        prep_proc = subprocess.run(
            [BENCH_PY, "-c", prep_script],
            cwd=str(BENCH_DIR),
            input=json.dumps({
                "site": site,
                "admin_password": admin_password,
                "country": country,
                "timezone": timezone_name,
                "currency": currency,
                "custom_fields": spec.get("custom_fields") or [],
                "property_setters": spec.get("property_setters") or [],
                "custom_doctypes_defs": spec.get("custom_doctypes_defs") or [],
            }),
            text=True,
            capture_output=True,
            check=False,
            timeout=300,
        )
        if prep_proc.returncode != 0:
            detail = (prep_proc.stderr or prep_proc.stdout or f"exit {prep_proc.returncode}").strip()
            raise RuntimeError(f"smoke test site preparation failed: {detail[-3000:]}")
        prep_info = json.loads([ln for ln in prep_proc.stdout.splitlines() if ln.strip().startswith("{")][-1])
        if phase == "prepare":
            return prep_info
    else:
        prep_info = {
            "pre_schema": str(spec["pre_schema"]),
            "deferred_cf": list(spec.get("deferred_cf") or []),
        }

    if require_customer_pack and not pack_already_installed:
        run_bench(["bench", "--site", site, "install-app", "customer_pack"])
    run_bench(["bench", "--site", site, "migrate"])

    verify_script = r"""
import hashlib, json, os, re, sys
from pathlib import Path
import frappe
from frappe.desk import query_report
from frappe.installer import update_site_config
from frappe.utils import set_request
from frappe.website.page_renderers.template_page import TemplatePage

sys.path.insert(0, "/tmp")
from service_access import _verify_post_window_locks

payload = json.loads(sys.stdin.read())
site = payload["site"]
profile_pack = payload["profile_pack"]
protected_cost = set(payload["protected_cost"])
os.chdir("/home/frappe/frappe-bench/sites")
frappe.init(site=site)
frappe.connect()
try:
    frappe.set_user("Administrator")
    site_cfg_path = Path("/home/frappe/frappe-bench/sites") / site / "site_config.json"
    if profile_pack:
        update_site_config("bizhub_profile_pack", profile_pack, site_config_path=str(site_cfg_path))
    installed_apps = list(frappe.get_installed_apps())
    require_pack = bool(payload.get("require_customer_pack", True))
    if require_pack and "customer_pack" not in installed_apps:
        raise RuntimeError("customer_pack is missing from installed_apps after install-app")

    for cf in payload.get("deferred_cf") or []:
        dt, fieldname = cf.get("dt"), cf.get("fieldname")
        if not dt or not fieldname or not frappe.db.exists("DocType", dt):
            raise RuntimeError(f"Custom Field {dt}.{fieldname} targets missing DocType {dt!r}")
        if cf.get("fieldtype") in ("Link", "Table", "Table MultiSelect") and cf.get("options") and not frappe.db.exists("DocType", cf["options"]):
            raise RuntimeError(f"Custom Field {dt}.{fieldname} links to missing DocType {cf['options']!r}")
        if not frappe.db.exists("Custom Field", {"dt": dt, "fieldname": fieldname}):
            frappe.get_doc({"doctype": "Custom Field", **cf}).insert(ignore_permissions=True)
    for dt in sorted({
        str(r.get("dt") or "").strip()
        for r in (frappe.get_all("Custom Field", fields=["dt"]) or [])
        if str(r.get("dt") or "").strip()
    }):
        if frappe.db.exists("DocType", dt):
            dt_vals = frappe.db.get_value("DocType", dt, ["issingle", "is_virtual"], as_dict=True) or {}
            if not dt_vals.get("issingle") and not dt_vals.get("is_virtual"):
                frappe.clear_cache(doctype=dt)
                frappe.db.updatedb(dt)
    frappe.db.commit()
    frappe.clear_cache()

    company = "Smoke Test Co"
    custom_doctypes = []
    report_names = set()
    routes = set()
    if require_pack:
        smoke_user = "smoke-manager@example.invalid"
        wanted_roles = [
            r for r in (
                "Purchase Manager", "Purchase User", "Stock Manager", "Stock User",
                "Sales Manager", "Accounts Manager", "BizHub 只读查询", "BizHub 所有者",
            )
            if frappe.db.exists("Role", r)
        ]
        if not frappe.db.exists("User", smoke_user):
            frappe.get_doc({
                "doctype": "User",
                "email": smoke_user,
                "first_name": "Smoke",
                "user_type": "System User",
                "enabled": 1,
                "send_welcome_email": 0,
                "roles": [{"role": r} for r in wanted_roles],
            }).insert(ignore_permissions=True)
        if not frappe.db.exists("User Permission", {"user": smoke_user, "allow": "Company", "for_value": company}):
            frappe.get_doc({
                "doctype": "User Permission",
                "user": smoke_user,
                "allow": "Company",
                "for_value": company,
                "apply_to_all_doctypes": 1,
            }).insert(ignore_permissions=True)
        frappe.db.commit()

        app_path = Path(frappe.get_app_path("customer_pack"))
        modules = [m.strip() for m in (app_path / "modules.txt").read_text(encoding="utf-8").splitlines() if m.strip()]
        custom_doctypes = frappe.get_all("DocType", filters={"module": ["in", modules]}, pluck="name") if modules else []
        report_names = set(
            frappe.get_all("Report", filters={"module": ["in", modules], "disabled": 0}, pluck="name") or []
        ) if modules else set()
        for view in profile_pack.get("customViews") or []:
            for src in view.get("sources") or []:
                if src.get("kind") == "report":
                    rname = src["report_name"]
                    if not frappe.db.exists("Report", rname):
                        raise RuntimeError(f"customViews references missing Report: {rname}")
                    report_names.add(rname)

        for rname in sorted(report_names):
            frappe.set_user(smoke_user)
            report_out = query_report.run(
                rname,
                filters={"company": company},
                ignore_prepared_report=True,
                are_default_filters=False,
            )
            if not isinstance(report_out, dict) or "columns" not in report_out or "result" not in report_out:
                raise RuntimeError(f"custom report {rname} did not return columns and result synchronously")
            cols = report_out.get("columns") or []
            for col in cols:
                fname = col.get("fieldname") if isinstance(col, dict) else str(col).split(":", 1)[0]
                if fname in protected_cost:
                    raise RuntimeError(f"custom report {rname} exposes protected cost field: {fname}")
            frappe.set_user("Guest")
            guest_blocked = False
            try:
                query_report.run(
                    rname,
                    filters={"company": company},
                    ignore_prepared_report=True,
                    are_default_filters=False,
                )
            except frappe.PermissionError:
                guest_blocked = True
            if not guest_blocked:
                raise RuntimeError(f"custom report {rname} did not enforce PermissionError against Guest")

        www_ext = app_path / "www" / "ext"
        if www_ext.is_dir():
            for html_file in sorted(www_ext.rglob("*.html")):
                rel = html_file.relative_to(app_path / "www").with_suffix("").as_posix()
                if rel.endswith("/index"):
                    rel = rel[: -len("/index")]
                routes.add("/" + rel)
        for view in profile_pack.get("customViews") or []:
            routes.add(view["route_path"])

        inline_script_re = re.compile(r"<script(?![^>]*\bsrc=)[^>]*>", re.I)
        for route in sorted(routes):
            frappe.set_user(smoke_user)
            set_request(method="GET", path=route)
            renderer = TemplatePage(path=route.lstrip("/"))
            if not renderer.can_render():
                raise RuntimeError(f"extension route {route} has no renderable template under www/ext/")
            renderer.set_pymodule()
            if not renderer.pymodule_name:
                raise RuntimeError(f"extension route {route} is missing its underscore Python controller")
            pymod = frappe.get_module(renderer.pymodule_name)
            if getattr(pymod, "no_cache", 0) not in (1, True):
                raise RuntimeError(f"extension controller {renderer.pymodule_name} must set no_cache = 1")
            resp = renderer.render()
            if getattr(resp, "status_code", 200) != 200:
                raise RuntimeError(f"extension route {route} returned HTTP {resp.status_code}")
            html = resp.get_data(as_text=True)
            if "/app/" not in html:
                raise RuntimeError(f"extension route {route} must include a back link to /app/")
            if inline_script_re.search(html):
                raise RuntimeError(f"extension route {route} contains inline <script> incompatible with strict CSP")

            frappe.set_user("Guest")
            set_request(method="GET", path=route)
            guest_page_blocked = False
            try:
                TemplatePage(path=route.lstrip("/")).render()
            except frappe.PermissionError:
                guest_page_blocked = True
            if not guest_page_blocked:
                raise RuntimeError(f"extension route {route} did not enforce PermissionError against Guest")

    frappe.set_user("Administrator")
    if not frappe.db.exists("Company", company):
        raise RuntimeError("rehearsal company missing after migration")
    if frappe.conf.get("server_script_enabled") or frappe.db.exists("Server Script", {"disabled": 0}):
        raise RuntimeError("Server Script must remain disabled during custom pack smoke test")
    cost_issues, blocked_workflows = _verify_post_window_locks(frappe)
    if cost_issues or blocked_workflows:
        raise RuntimeError(f"cost or workflow locks violated in smoke test: {cost_issues or blocked_workflows}")

    columns = frappe.db.sql(
        "SELECT TABLE_NAME,COLUMN_NAME,COLUMN_TYPE,IS_NULLABLE,COLUMN_DEFAULT "
        "FROM information_schema.COLUMNS WHERE TABLE_SCHEMA=DATABASE() "
        "ORDER BY TABLE_NAME,ORDINAL_POSITION"
    )
    post_schema = hashlib.sha256(json.dumps(columns, default=str).encode()).hexdigest()
    print(json.dumps({
        "status": "ok",
        "site": site,
        "tested_reports": sorted(report_names),
        "tested_routes": sorted(routes),
        "custom_doctypes": sorted(custom_doctypes),
        "pre_schema": payload["pre_schema"],
        "post_schema": post_schema,
        "schema_changed": bool(post_schema != payload["pre_schema"] or custom_doctypes),
    }))
finally:
    frappe.destroy()
"""
    verify_proc = subprocess.run(
        [BENCH_PY, "-c", verify_script],
        cwd=str(BENCH_DIR),
        input=json.dumps({
            "site": site,
            "require_customer_pack": require_customer_pack,
            "profile_pack": validated_pack,
            "protected_cost": sorted(PROTECTED_REPORT_COST_FIELDS),
            "pre_schema": prep_info["pre_schema"],
            "deferred_cf": prep_info["deferred_cf"],
        }),
        text=True,
        capture_output=True,
        check=False,
        timeout=300,
    )
    if verify_proc.returncode != 0:
        detail = (verify_proc.stderr or verify_proc.stdout or f"exit {verify_proc.returncode}").strip()
        raise RuntimeError(f"custom pack smoke test failed: {detail[-3500:]}")
    json_lines = [ln for ln in verify_proc.stdout.splitlines() if ln.strip().startswith("{")]
    if not json_lines:
        raise RuntimeError(f"custom pack smoke test produced no JSON summary: {verify_proc.stdout[-1000:]}")
    return json.loads(json_lines[-1])


def main() -> int:
    spec = json.loads(sys.stdin.read())
    if spec.get("action") == "verify_worker_access":
        result = service_accounts(spec, provision=False)
    elif spec.get("action") == "evidence":
        result = evidence(spec)
    elif spec.get("action") == "schema_digest":
        result = schema_digest(spec)
    elif spec.get("action") == "new_target":
        create_site_in_process(spec["site"], spec["db_root_password"], secrets.token_urlsafe(48))
        result = {"status": "ok"}
    elif spec.get("action") == "recover":
        result = recover(spec)
    elif spec.get("action") in ("ai_access_issue", "ai_access_revoke", "ai_access_status"):
        result = manage_ai_access(spec)
    elif spec.get("action") == "set_profile":
        result = update_profile_pack(spec)
    elif spec.get("action") == "pre_custom_apply_check":
        result = pre_custom_apply_check(spec)
    elif spec.get("action") == "export_custom_schema":
        result = export_custom_schema(spec)
    elif spec.get("action") == "apply_custom_pack":
        result = apply_custom_pack(spec)
    elif spec.get("action") == "detach_custom_pack":
        result = detach_custom_pack(spec)
    elif spec.get("action") == "smoke_test_custom_pack":
        result = smoke_test_custom_pack(spec)
    elif spec.get("action") == "smoke_test_base_migration":
        result = smoke_test_custom_pack({**spec, "require_customer_pack": False})
    elif spec.get("action") == "migrate_site_closed":
        result = migrate_site_closed(spec)
    elif spec.get("action") == "verify_closed_pre_traffic":
        result = verify_closed_pre_traffic(spec)
    elif spec.get("action") == "business_projection_digest":
        result = business_projection_digest(spec)
    elif spec.get("action") in ("ensure_readonly_db_user", "provision", "rekey"):
        db_root_password = spec.get("db_root_password") or ""
        result = ensure_readonly_db_user(
            spec["site"],
            db_root_password,
            spec.get("ro_password") or "",
        )
        if spec["action"] != "ensure_readonly_db_user":
            result.update(service_accounts(spec, provision=True))
    elif "action" not in spec:
        result = bootstrap_site(spec)
    else:
        raise ValueError("unknown maintenance operation")
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
