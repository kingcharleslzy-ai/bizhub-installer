#!/usr/bin/env python3
"""Initialize a clean generic ERPNext + bizhub_erp site inside erp-backend.

Reads a JSON bootstrap specification from stdin (including passwords so secrets
never appear in process argv or shell history) and invokes Frappe site creation
in-process so passwords are never exposed via child-process argv.
"""

from __future__ import annotations

import json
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


def run_bench(args: list[str], *, cwd: Path = BENCH_DIR) -> None:
    proc = subprocess.run(
        args,
        cwd=str(cwd),
        text=True,
        capture_output=True,
        check=False,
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


def verify_readonly_grants(grants: list[str], db_name: str, ro_user: str = READONLY_DB_USER) -> None:
    if not DB_NAME_RE.fullmatch(db_name) or not DB_NAME_RE.fullmatch(ro_user):
        raise ValueError("invalid db_name or read-only user identifier")
    escaped_db = db_name.replace("_", r"\_")
    usage_re = re.compile(
        rf"^GRANT USAGE ON \*\.\* TO [`']{re.escape(ro_user)}[`']@[`']%[`']"
        r"(?:\s+IDENTIFIED\s+(?:BY\s+PASSWORD|VIA)\s+.+)?$",
        re.IGNORECASE,
    )
    select_re = re.compile(
        rf"^GRANT SELECT ON `{re.escape(escaped_db)}`\.\* TO [`']{re.escape(ro_user)}[`']@[`']%[`']$",
        re.IGNORECASE,
    )
    saw_select = False
    for raw_line in grants:
        line = raw_line.strip().rstrip(";")
        if not line:
            continue
        upper = line.upper()
        if "GRANT OPTION" in upper or " WITH " in upper:
            raise RuntimeError("read-only MariaDB user must not hold GRANT OPTION or WITH clauses")
        if select_re.fullmatch(line):
            saw_select = True
            continue
        if usage_re.fullmatch(line):
            continue
        raise RuntimeError("read-only MariaDB user holds unexpected non-SELECT privileges")
    if not saw_select:
        raise RuntimeError("read-only MariaDB user is missing the target database SELECT grant")


def verify_effective_readonly_privileges(
    current_user: str,
    grants: list[str],
    user_privileges: list[tuple[str, str]],
    schema_privileges: list[tuple[str, str, str]],
    table_privileges: list[tuple[str, str, str]],
    db_name: str,
    ro_user: str = READONLY_DB_USER,
) -> None:
    if current_user != f"{ro_user}@%":
        raise RuntimeError(f"read-only session authenticated as unexpected account: {current_user!r}")
    verify_readonly_grants(grants, db_name, ro_user)
    escaped_db = db_name.replace("_", r"\_")
    for priv_type, is_grantable in user_privileges:
        if str(priv_type).upper() != "USAGE" or str(is_grantable).upper() != "NO":
            raise RuntimeError("read-only session holds unexpected global privileges")
    saw_target_select = False
    for schema_name, priv_type, is_grantable in schema_privileges:
        if (
            str(schema_name) not in {db_name, escaped_db}
            or str(priv_type).upper() != "SELECT"
            or str(is_grantable).upper() != "NO"
        ):
            raise RuntimeError("read-only session holds unexpected schema privileges")
        saw_target_select = True
    if not saw_target_select:
        raise RuntimeError("read-only session is missing effective target database SELECT privilege")
    for schema_name, priv_type, is_grantable in table_privileges:
        if (
            str(schema_name) != db_name
            or str(priv_type).upper() != "SELECT"
            or str(is_grantable).upper() != "NO"
        ):
            raise RuntimeError("read-only session holds unexpected table privileges")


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
    """Idempotently provision least-privilege single-DB SELECT user bizhub_ai_ro@'%'.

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
    escaped_db = db_name.replace("_", r"\_")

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
                cur.execute(f"GRANT SELECT ON `{escaped_db}`.* TO %s@%s", (ro_user, "%"))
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
                "SELECT TABLE_SCHEMA, PRIVILEGE_TYPE, IS_GRANTABLE FROM information_schema.TABLE_PRIVILEGES"
            )
            table_privs = [(str(item[0]), str(item[1]), str(item[2])) for item in cur.fetchall()]
    finally:
        ro_conn.close()

    verify_effective_readonly_privileges(
        current_user,
        effective_grants,
        user_privs,
        schema_privs,
        table_privs,
        db_name,
        ro_user,
    )


def verify_duty_access(spec: dict) -> dict[str, str]:
    """Check the actual service identities without changing credentials or grants."""
    import frappe
    from frappe.utils.password import get_decrypted_password

    site = spec["site"]
    db_name = read_site_db_name(site)
    if db_name != spec["db_name"]:
        raise RuntimeError("cloud duty database does not match the site")
    verify_readonly_connection(db_name, spec["ro_password"])
    os.chdir(SITES_DIR)
    frappe.init(site=site)
    frappe.connect()
    try:
        reader = frappe.get_doc("User", f"bizhub-readonly@{site}")
        if not reader.enabled or {row.role for row in reader.roles} != {"BizHub 只读查询"}:
            raise RuntimeError("cloud duty requires the dedicated read-only role")
        secret = get_decrypted_password("User", reader.name, fieldname="api_secret")
        if not secret or not reader.api_key or not secrets.compare_digest(
            f"{reader.api_key}:{secret}", spec["reader_api_token"]
        ):
            raise RuntimeError("cloud duty reader identity mismatch")
    finally:
        frappe.destroy()
    return {"status": "ok"}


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
    db_root_password = spec.get("db_root_password") or os.environ.get("MYSQL_ROOT_PASSWORD") or ""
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
from frappe.utils.password import update_password
from frappe.core.doctype.user.user import generate_keys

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

    # Enable standard ERPNext username login and persist the planned IANA timezone
    frappe.db.set_single_value("System Settings", "allow_login_using_user_name", 1)
    frappe.db.set_single_value("System Settings", "time_zone", payload["timezone"])
    frappe.cache.delete_value("time_zone")

    # Ensure Administrator password matches the TTY-provided password
    update_password("Administrator", payload["admin_password"])

    # Ensure BizHub roles exist
    for role_name in ("BizHub 所有者", "BizHub 只读查询"):
        if not frappe.db.exists("Role", role_name):
            frappe.get_doc({"doctype": "Role", "role_name": role_name, "desk_access": 1}).insert(ignore_permissions=True)

    # Ensure custom admin username (e.g. 'admin') can log in via /api/method/login
    admin_user = payload["admin_username"]
    if admin_user.lower() != "administrator":
        admin_email = admin_user if "@" in admin_user else f"{admin_user}@{site}"
        desired_roles = (
            "System Manager",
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

    # Create a dedicated least-privilege read-only service user for AI reader/director agents
    # (never grants System Manager write authority).
    readonly_email = f"bizhub-readonly@{site}"
    if not frappe.db.exists("User", readonly_email):
        ro_doc = frappe.get_doc({
            "doctype": "User",
            "email": readonly_email,
            "first_name": "BizHub ReadOnly",
            "username": "bizhub-readonly",
            "enabled": 1,
            "user_type": "System User",
            "send_welcome_email": 0,
            "roles": [{"role": "BizHub 只读查询"}],
        })
        ro_doc.insert(ignore_permissions=True)
    else:
        ro_doc = frappe.get_doc("User", readonly_email)
        ro_doc.roles = []
        ro_doc.append("roles", {"role": "BizHub 只读查询"})
        ro_doc.enabled = 1
        ro_doc.save(ignore_permissions=True)

    # Generate distinct API keys: Administrator token for gateway User-role verification,
    # and least-privilege read-only token for reader/director agents.
    admin_keys = generate_keys("Administrator")
    admin_api_secret = admin_keys.get("api_secret")
    admin_api_key = frappe.db.get_value("User", "Administrator", "api_key")
    if not admin_api_key or not admin_api_secret:
        raise RuntimeError("failed to generate Administrator API token")

    ro_keys = generate_keys(readonly_email)
    ro_api_secret = ro_keys.get("api_secret")
    ro_api_key = frappe.db.get_value("User", readonly_email, "api_key")
    if not ro_api_key or not ro_api_secret:
        raise RuntimeError("failed to generate read-only agent API token")

    frappe.db.commit()
    print(json.dumps({
        "status": "ok",
        "site": site,
        "company": payload["legal_name"],
        "abbr": payload["abbr"],
        "installed_apps": installed_apps,
        "api_token": f"{admin_api_key}:{admin_api_secret}",
        "reader_api_token": f"{ro_api_key}:{ro_api_secret}",
    }, ensure_ascii=False))
finally:
    frappe.destroy()
"""
    inner_payload = json.dumps({
        "site": site,
        "legal_name": legal_name,
        "abbr": abbr,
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
    ro_password = spec.get("ro_password") or "".join(
        secrets.choice(string.ascii_letters + string.digits) for _ in range(36)
    )
    ro_info = ensure_readonly_db_user(site, db_root_password, ro_password)
    result["readonly_db_user"] = ro_info["readonly_db_user"]
    result["readonly_db_name"] = ro_info["readonly_db_name"]
    return result


def main() -> int:
    spec = json.loads(sys.stdin.read())
    if spec.get("action") == "verify_duty_access":
        result = verify_duty_access(spec)
    elif spec.get("action") == "ensure_readonly_db_user":
        db_root_password = spec.get("db_root_password") or os.environ.get("MYSQL_ROOT_PASSWORD") or ""
        result = ensure_readonly_db_user(
            spec["site"],
            db_root_password,
            spec.get("ro_password") or "",
        )
    else:
        result = bootstrap_site(spec)
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
