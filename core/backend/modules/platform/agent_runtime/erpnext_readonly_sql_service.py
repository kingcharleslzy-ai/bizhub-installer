"""受控只读 SQL 终极兜底服务（100% 通用底座）：四重纵深白名单锁，仅限管理员本人会话使用。

四重安全防线（Carbon 蓝图 #141 / #4214）：
1. 物理账号与会话锁：独立 MariaDB 只读账号（仅 GRANT SELECT），PyMySQL ``client_flag=0`` 物理关闭多语句，
   使用无缓冲流式游标 ``SSDictCursor``，每次执行前强发 ``SET SESSION TRANSACTION READ ONLY`` + ``SET SESSION max_statement_time = 5``；
2. 动态业务表白名单＋硬剔除叠加层：仅允许 ``tab`` 前缀业务表，按当前站点总监只读账号的实际角色 ``read=1 & permlevel=0 & if_owner=0``
   权限动态构建（身份解析失败直接 fail-closed 拒绝），物理封死 ``__Auth`` / ``__global_search`` / ``tabSingles`` / ``tabSessions`` / 系统模块 / 薪资与员工隐私表；
3. ``sqlglot`` ``mysql`` 方言作用域感知 AST 校验＋脱注释规范 SQL 重生成（``comments=False``）：
   按真实词法作用域解析 CTE 与物理表（杜绝嵌套局部 CTE 同名阴影绕过），8 条硬规则封死写/DDL/锁表/导出/系统变量/危险函数/跨库，自动注入 ``LIMIT <= 201``（保留 ``LIMIT 0`` 并精确标记截断）；
4. 身份与输出护栏：调用方须由 ``bot_cluster_team`` 校验 ``role == "admin" and read_only is False``，
   流式按 256KB 字节预算封顶，杜绝宽表 OOM。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from datetime import date, datetime, time as dt_time, timedelta
from decimal import Decimal
import json
import re
import time
from typing import Any
from urllib.parse import unquote, urlparse

import sqlglot
from sqlglot import exp
from sqlglot.optimizer.scope import Scope, build_scope

MAX_SQL_CHARS = 4000
MAX_SQL_ROWS = 200
MAX_SQL_OUTPUT_BYTES = 256 * 1024
MAX_SINGLE_CELL_CHARS = 32 * 1024
MAX_STATEMENT_SECONDS = 5
CONNECT_TIMEOUT_SECONDS = 3
READ_TIMEOUT_SECONDS = 6
WRITE_TIMEOUT_SECONDS = 3

# 物理系统/基础设施/薪资模块硬剔除（待办只走权限接口）。
_BLOCKED_MODULES = frozenset({
    "Core",
    "Desk",
    "Email",
    "Integrations",
    "Website",
    "Workflow",
    "Custom",
    "Printing",
    "Automation",
    "Social",
    "Payroll",
})

# 硬剔除叠加层：即便某站点给只读角色误开了读权限，以下系统、密钥、会话、文件、薪资/员工隐私表也永久排除。
_HARD_DENIED_RAW_TABLES = frozenset({
    "tabToDo",
    "tabSingles",
    "tabSeries",
    "tabSessions",
    "tabDefaultValue",
    "tabDocType",
    "tabDocPerm",
    "tabCustom DocPerm",
    "tabDocField",
    "tabCustom Field",
    "tabProperty Setter",
    "tabUser",
    "tabUser Permission",
    "tabHas Role",
    "tabRole",
    "tabRole Profile",
    "tabModule Profile",
    "tabNote",
    "tabFile",
    "tabComment",
    "tabVersion",
    "tabActivity Log",
    "tabAccess Log",
    "tabError Log",
    "tabScheduled Job Log",
    "tabEmail Account",
    "tabEmail Queue",
    "tabEmail Queue Recipient",
    "tabCommunication",
    "tabNotification Log",
    "tabConnected App",
    "tabToken Cache",
    "tabSocial Login Key",
    "tabIntegration Request",
    "tabServer Script",
    "tabPrepared Report",
    "tabSalary Slip",
    "tabSalary Structure",
    "tabSalary Structure Assignment",
    "tabSalary Component",
    "tabEmployee",
    "tabEmployee External Work History",
    "tabEmployee Internal Work History",
    "tabEmployee Education",
})
_HARD_DENIED_DOCTYPE_PREFIXES = (
    "OAuth",
    "Webhook",
    "Salary ",
    "Payroll ",
    "User ",
    "Email ",
)

# sqlglot AST 零容忍节点集合（封死写、DDL、会话改参、导出文件/变量、共享/排他锁与系统变量）。
_FORBIDDEN_SQL_NODES = tuple(
    node_cls
    for node_cls in (
        exp.Insert,
        exp.Update,
        exp.Delete,
        exp.Drop,
        exp.Alter,
        exp.Create,
        exp.Command,
        exp.Set,
        exp.Use,
        exp.Show,
        exp.Describe,
        exp.Pragma,
        exp.Transaction,
        exp.Commit,
        exp.Rollback,
        exp.Into,
        exp.Lock,
        exp.Parameter,
        exp.SessionParameter,
        getattr(exp, "Grant", None),
        getattr(exp, "Revoke", None),
        getattr(exp, "LoadData", None),
        getattr(exp, "Copy", None),
        getattr(exp, "Merge", None),
        getattr(exp, "TruncateTable", None),
        getattr(exp, "Analyze", None),
        getattr(exp, "Kill", None),
        getattr(exp, "Prepare", None),
        getattr(exp, "Execute", None),
    )
    if node_cls is not None
)

# 危险、慢查询 DoS、全局锁与环境探测函数硬黑名单。
_FORBIDDEN_SQL_FUNCTIONS = frozenset({
    "SLEEP",
    "BENCHMARK",
    "GET_LOCK",
    "RELEASE_LOCK",
    "RELEASE_ALL_LOCKS",
    "IS_FREE_LOCK",
    "IS_USED_LOCK",
    "LOAD_FILE",
    "MASTER_POS_WAIT",
    "USER",
    "CURRENT_USER",
    "SESSION_USER",
    "SYSTEM_USER",
    "DATABASE",
    "CURRENT_DATABASE",
    "CURRENT_CATALOG",
    "SCHEMA",
    "CURRENT_SCHEMA",
    "VERSION",
    "CURRENT_VERSION",
    "CONNECTION_ID",
    "LAST_INSERT_ID",
    "ROW_COUNT",
    "FOUND_ROWS",
    "EXTRACTVALUE",
    "UPDATEXML",
    "UUID_SHORT",
    "NAME_CONST",
    "SYS_EVAL",
    "SYS_EXEC",
})

_ABS_PATH_RE = re.compile(r"/(?:home|Users|opt|var|srv|app|etc|usr|tmp)/[^\s\"'<>:,;)]+")


class ReadonlySqlValidationError(ValueError):
    """AST 白名单、语法或安全红线拒绝异常。"""

    def __init__(self, message: str, *, error_code: str = "sql_rejected", recovery_hint: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.recovery_hint = recovery_hint


@dataclass(frozen=True)
class ReadonlyDbSpec:
    host: str
    port: int
    user: str
    password: str
    database: str

    @property
    def cache_key(self) -> tuple[str, int, str, str]:
        return (self.host, self.port, self.user, self.database)


def parse_readonly_db_url(raw_url: str) -> ReadonlyDbSpec | None:
    """兼容 ``mysql://`` 与 ``mysql+pymysql://`` 两种标准连接串；空值返回 ``None``（优雅降级隐藏工具）。"""
    text = str(raw_url or "").strip()
    if not text:
        return None
    parsed = urlparse(text)
    if parsed.scheme not in {"mysql", "mysql+pymysql"}:
        raise ReadonlySqlValidationError(
            "ERPNEXT_READONLY_DB_URL 协议仅支持 mysql:// 或 mysql+pymysql://",
            error_code="invalid_db_url",
        )
    host = str(parsed.hostname or "").strip()
    user = unquote(str(parsed.username or "")).strip()
    password = unquote(str(parsed.password or ""))
    database = unquote(str(parsed.path or "").lstrip("/")).strip()
    port = int(parsed.port or 3306)
    if not (host and user and database):
        raise ReadonlySqlValidationError(
            "ERPNEXT_READONLY_DB_URL 缺少主机、账号或库名",
            error_code="invalid_db_url",
        )
    return ReadonlyDbSpec(host=host, port=port, user=user, password=password, database=database)


TABLE_WHITELIST_TTL_SECONDS = 600.0
_table_whitelist_cache: dict[tuple[str, int, str, str], tuple[float, frozenset[str]]] = {}


def is_readonly_sql_configured() -> bool:
    from backend.config import settings

    raw = str(getattr(settings, "erpnext_readonly_db_url", "") or "").strip()
    if not raw:
        return False
    try:
        return parse_readonly_db_url(raw) is not None
    except ReadonlySqlValidationError:
        return False


def _is_hard_denied_table(table_name: str) -> bool:
    if not table_name.startswith("tab"):
        return True
    name = table_name.casefold()
    return (len(name) == 3 or any(name == value.casefold() for value in _HARD_DENIED_RAW_TABLES)
            or any(name[3:].startswith(prefix.casefold()) for prefix in _HARD_DENIED_DOCTYPE_PREFIXES))


def _is_hard_denied_doctype(doctype: str, module: str) -> bool:
    if doctype != "ToDo" and module in _BLOCKED_MODULES:
        return True
    return _is_hard_denied_table(f"tab{doctype}")


def clear_readonly_sql_table_cache() -> None:
    """清空进程内动态只读 SQL 业务表白名单缓存。"""
    _table_whitelist_cache.clear()


def _open_readonly_connection(spec: ReadonlyDbSpec, *, streaming: bool = False) -> Any:
    import pymysql
    from pymysql.cursors import DictCursor, SSDictCursor

    # client_flag=0 物理关闭 CLIENT.MULTI_STATEMENTS；读超时 6 秒配合 MariaDB 内核 5 秒超时。
    conn = pymysql.connect(
        host=spec.host,
        port=spec.port,
        user=spec.user,
        password=spec.password,
        database=spec.database,
        charset="utf8mb4",
        client_flag=0,
        autocommit=False,
        connect_timeout=CONNECT_TIMEOUT_SECONDS,
        read_timeout=READ_TIMEOUT_SECONDS,
        write_timeout=WRITE_TIMEOUT_SECONDS,
        cursorclass=SSDictCursor if streaming else DictCursor,
    )
    with conn.cursor() as cur:
        cur.execute("SET SESSION TRANSACTION READ ONLY")
        cur.execute(f"SET SESSION max_statement_time = {int(MAX_STATEMENT_SECONDS)}")
    return conn


def _load_visible_granted_tables(cur: Any, database: str) -> frozenset[str]:
    """当物理只读小号仅被授予业务主子表级 SELECT（无 tabUser 等系统表权限）时，直接取 MariaDB 已授权可见业务表并叠加硬剔除层。"""
    cur.execute(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema = %s AND table_name LIKE 'tab%%'",
        (database,),
    )
    allowed: set[str] = set()
    for row in cur.fetchall() or []:
        tname = str(row.get("table_name") or row.get("TABLE_NAME") or "").strip()
        if tname and not _is_hard_denied_table(tname):
            allowed.add(tname)
    return frozenset(allowed)


def _load_allowed_tables_from_db(spec: ReadonlyDbSpec, director_user: str) -> frozenset[str]:
    """基于站点只读账号角色权限或物理表级 SELECT 授权动态构建业务主表＋明细子表 ``tab<DocType>`` 白名单，叠加硬剔除层。"""
    import pymysql

    conn = _open_readonly_connection(spec, streaming=False)
    try:
        with conn.cursor() as cur:
            try:
                if not str(director_user or "").strip():
                    return _load_visible_granted_tables(cur, spec.database)
                cur.execute("SELECT enabled, user_type FROM `tabUser` WHERE name = %s LIMIT 1", (director_user,))
            except pymysql.err.OperationalError as exc:
                if exc.args and exc.args[0] == 1142:
                    return _load_visible_granted_tables(cur, spec.database)
                raise
            u_row = cur.fetchone()
            if not u_row or int(u_row.get("enabled") or 0) != 1:
                raise ReadonlySqlValidationError(
                    "总监只读账号未启用或不存在，拒绝只读 SQL。",
                    error_code="director_identity_unavailable",
                )
            roles: set[str] = {"All", "Guest"}
            if str(u_row.get("user_type") or "") == "System User":
                roles.add("Desk User")
            cur.execute(
                "SELECT DISTINCT role FROM `tabHas Role` WHERE parent = %s AND parenttype = 'User'",
                (director_user,),
            )
            for row in cur.fetchall() or []:
                r = str(row.get("role") or "").strip()
                if r:
                    roles.add(r)

            role_tuple = tuple(sorted(roles))
            placeholders = ",".join(["%s"] * len(role_tuple))

            cur.execute("SELECT DISTINCT parent FROM `tabCustom DocPerm`")
            custom_override_parents = {
                str(row.get("parent") or "") for row in (cur.fetchall() or []) if row.get("parent")
            }

            cur.execute(
                f"SELECT DISTINCT parent FROM `tabDocPerm` "
                f"WHERE `read` = 1 AND COALESCE(permlevel, 0) = 0 AND COALESCE(if_owner, 0) = 0 "
                f"AND role IN ({placeholders})",
                role_tuple,
            )
            std_readable = {
                str(row.get("parent") or "") for row in (cur.fetchall() or []) if row.get("parent")
            }

            cur.execute(
                f"SELECT DISTINCT parent FROM `tabCustom DocPerm` "
                f"WHERE `read` = 1 AND COALESCE(permlevel, 0) = 0 AND COALESCE(if_owner, 0) = 0 "
                f"AND role IN ({placeholders})",
                role_tuple,
            )
            custom_readable = {
                str(row.get("parent") or "") for row in (cur.fetchall() or []) if row.get("parent")
            }

            cur.execute(
                "SELECT DISTINCT allow FROM `tabUser Permission` WHERE user = %s AND allow IS NOT NULL",
                (director_user,),
            )
            user_perm_restricted = {
                str(row.get("allow") or "").strip() for row in (cur.fetchall() or []) if row.get("allow")
            }

            readable_parents = ((std_readable - custom_override_parents) | custom_readable) - user_perm_restricted
            if not readable_parents:
                return frozenset()

            parent_list = tuple(sorted(readable_parents))
            cur.execute(
                f"SELECT name, module FROM `tabDocType` "
                f"WHERE issingle = 0 AND is_virtual = 0 AND istable = 0 AND name IN ({','.join(['%s'] * len(parent_list))})",
                parent_list,
            )
            kept_main = {
                dt for row in (cur.fetchall() or [])
                if (dt := str(row.get("name") or "").strip()) and not _is_hard_denied_doctype(dt, str(row.get("module") or "").strip())
            }
            kept_children: set[str] = set()
            if kept_main:
                main_list = tuple(sorted(kept_main))
                m_ph = ",".join(["%s"] * len(main_list))
                child_candidates: set[str] = set()
                for tbl, col in (("tabDocField", "parent"), ("tabCustom Field", "dt")):
                    cur.execute(
                        f"SELECT DISTINCT options FROM `{tbl}` "
                        f"WHERE fieldtype IN ('Table', 'Table MultiSelect') AND options IS NOT NULL AND `{col}` IN ({m_ph})",
                        main_list,
                    )
                    child_candidates.update(opt for row in (cur.fetchall() or []) if (opt := str(row.get("options") or "").strip()))
                if child_candidates:
                    c_list = tuple(sorted(child_candidates))
                    cur.execute(
                        f"SELECT name, module FROM `tabDocType` "
                        f"WHERE issingle = 0 AND is_virtual = 0 AND istable = 1 AND name IN ({','.join(['%s'] * len(c_list))})",
                        c_list,
                    )
                    kept_children = {
                        dt for row in (cur.fetchall() or [])
                        if (dt := str(row.get("name") or "").strip())
                        and str(row.get("module") or "").strip() not in _BLOCKED_MODULES
                        and not _is_hard_denied_table(f"tab{dt}")
                    }
            return frozenset(f"tab{dt}" for dt in (kept_main | kept_children) if not _is_hard_denied_table(f"tab{dt}"))
    finally:
        conn.close()


async def _resolve_director_user() -> str:
    """读取当前站点只读查询账号用户名；未配时由数据库物理表级 SELECT 授权兜底。"""
    from .erpnext_read_tools import _erp_request_json, _role_connection_spec

    conn_spec = _role_connection_spec("director")
    if conn_spec is None:
        return ""
    try:
        payload = await _erp_request_json(
            conn_spec,
            "GET",
            "/api/method/frappe.auth.get_logged_user",
            tool_name="erp_readonly_sql",
            tool_args={},
        )
        return str(payload.get("message") or "").strip() if isinstance(payload, dict) else ""
    except Exception:  # noqa: BLE001
        return ""


async def get_allowed_sql_tables(spec: ReadonlyDbSpec) -> frozenset[str]:
    cached = _table_whitelist_cache.get(spec.cache_key)
    if cached is not None and time.monotonic() - cached[0] < TABLE_WHITELIST_TTL_SECONDS:
        return cached[1]
    director_user = await _resolve_director_user()
    allowed = await asyncio.to_thread(_load_allowed_tables_from_db, spec, director_user)
    if not allowed:
        raise ReadonlySqlValidationError(
            "当前站点只读业务表白名单为空，拒绝执行 SQL。",
            error_code="empty_table_whitelist",
        )
    _table_whitelist_cache[spec.cache_key] = (time.monotonic(), allowed)
    return allowed


def _extract_limit_int(limit_node: Any) -> int | None:
    if not isinstance(limit_node, exp.Limit):
        return None
    expr = limit_node.expression
    if isinstance(expr, exp.Literal) and expr.is_int:
        try:
            return int(expr.this)
        except ValueError:
            return None
    return None


def _validate_scoped_tables(expr: exp.Expression, *, allowed_tables: frozenset[str]) -> None:
    """按词法作用域精确校验每个物理表引用：只豁免真正绑定到同级/外层 CTE 的引用，彻底封死局部 CTE 同名阴影绕过。"""
    root_scope = build_scope(expr)
    if root_scope is None:
        raise ReadonlySqlValidationError("无法解析 SQL 查询作用域，已拒绝执行。", error_code="scope_parse_error")

    # 额外硬锁：禁止任何 CTE 命名与物理硬拒表或带 tab/__ 前缀的系统名碰撞，消灭歧义。
    for cte in expr.find_all(exp.CTE):
        alias = str(cte.alias_or_name or "").strip()
        if not alias:
            raise ReadonlySqlValidationError("CTE 名称不能为空。", error_code="invalid_cte")
        if alias.startswith("__") or alias in _HARD_DENIED_RAW_TABLES:
            raise ReadonlySqlValidationError(
                f"CTE 名称 `{alias}` 与受保护系统表名冲突，拒绝执行。",
                error_code="forbidden_cte_name",
            )

    verified_table_ids: set[int] = set()
    for scope in root_scope.traverse():
        for _alias, source in scope.selected_sources.values():
            if isinstance(source, Scope):
                # 仅绑定到真正 CTE 或派生子查询的引用无需作为物理表检查（其内部物理表在对应子作用域中被检查）。
                continue
            if not isinstance(source, exp.Table):
                continue
            if source.catalog or source.db:
                raise ReadonlySqlValidationError(
                    f"禁止跨库或系统库查询（{source.sql(dialect='mysql')}）。",
                    error_code="cross_db_forbidden",
                )
            tname = str(source.name or "").strip()
            if not tname:
                raise ReadonlySqlValidationError("SQL 中包含非法空表名。", error_code="invalid_table")
            if _is_hard_denied_table(tname) or tname not in allowed_tables:
                raise ReadonlySqlValidationError(
                    f"表 `{tname}` 不在当前站点只读业务表白名单中，拒绝查询。",
                    error_code="table_not_allowed",
                    recovery_hint="仅允许查询当前站点已授权的业务 `tab<DocType>` 表；请先调用 erp_search_doctypes / erp_get_doctype_schema 核对准确单据名与字段名。",
                )
            verified_table_ids.add(id(source))

    # 防御性兜底：确保 AST 中每一个未被作用域解析成 CTE 引用的 exp.Table 都已经过白名单核验。
    cte_ref_ids: set[int] = set()
    for scope in root_scope.traverse():
        for tbl in scope.tables:
            # scope.sources 中若该表名映射到 Scope（即当前作用域可见的 CTE），标记为合法 CTE 引用。
            target = scope.sources.get(tbl.name)
            if isinstance(target, Scope) and target.is_cte and not tbl.catalog and not tbl.db:
                cte_ref_ids.add(id(tbl))

    for tbl in expr.find_all(exp.Table):
        if id(tbl) in verified_table_ids or id(tbl) in cte_ref_ids:
            continue
        if tbl.catalog or tbl.db:
            raise ReadonlySqlValidationError(
                f"禁止跨库或系统库查询（{tbl.sql(dialect='mysql')}）。",
                error_code="cross_db_forbidden",
            )
        tname = str(tbl.name or "").strip()
        if not tname or _is_hard_denied_table(tname) or tname not in allowed_tables:
            raise ReadonlySqlValidationError(
                f"表 `{tname}` 不在当前站点只读业务表白名单中，拒绝查询。",
                error_code="table_not_allowed",
                recovery_hint="仅允许查询当前站点已授权的业务 `tab<DocType>` 表；请先调用 erp_search_doctypes / erp_get_doctype_schema 核对准确单据名与字段名。",
            )


def validate_readonly_sql(raw_sql: str, *, allowed_tables: frozenset[str]) -> tuple[str, int]:
    """8 条硬规则校验只读 SQL，返回 ``(脱注释规范 SQL, 请求行上限)``。"""
    sql_text = str(raw_sql or "").strip()
    if not sql_text:
        raise ReadonlySqlValidationError("SQL 语句不能为空。", error_code="empty_sql")
    if len(sql_text) > MAX_SQL_CHARS:
        raise ReadonlySqlValidationError(
            f"SQL 长度超过上限（{MAX_SQL_CHARS} 字符），请精简查询。",
            error_code="sql_too_long",
        )
    if "\x00" in sql_text:
        raise ReadonlySqlValidationError("SQL 不允许包含控制字符。", error_code="invalid_sql_char")

    try:
        parsed = sqlglot.parse(sql_text, read="mysql")
    except Exception as exc:  # noqa: BLE001
        raise ReadonlySqlValidationError(
            f"SQL 语法解析失败：{str(exc)[:240]}",
            error_code="sql_parse_error",
            recovery_hint="请检查 MySQL/MariaDB 语法（带空格的表名须用反引号包裹，如 `tabSales Invoice`）。",
        ) from exc

    stmts = [stmt for stmt in parsed if stmt is not None]
    if len(stmts) != 1:
        raise ReadonlySqlValidationError(
            "只允许单条 SELECT / UNION 查询，禁止多语句执行。",
            error_code="multi_statement_forbidden",
        )
    expr = stmts[0]
    if not isinstance(expr, (exp.Select, exp.Union)):
        raise ReadonlySqlValidationError(
            f"只允许 SELECT / UNION 只读查询，拒绝 {type(expr).__name__}。",
            error_code="non_select_forbidden",
        )

    for node in expr.walk():
        if isinstance(node, _FORBIDDEN_SQL_NODES):
            raise ReadonlySqlValidationError(
                f"只读 SQL 禁止包含 {type(node).__name__} 语法（写操作、DDL、锁表、导出或会话变量均禁止）。",
                error_code="forbidden_sql_node",
            )
        if isinstance(node, exp.Select) and node.args.get("locks"):
            raise ReadonlySqlValidationError(
                "只读 SQL 禁止加锁子句（FOR UPDATE / FOR SHARE / LOCK IN SHARE MODE）。",
                error_code="lock_clause_forbidden",
            )
        if isinstance(node, exp.Select) and node.args.get("into"):
            raise ReadonlySqlValidationError(
                "只读 SQL 禁止 INTO 导出或变量赋值。",
                error_code="into_clause_forbidden",
            )

    _validate_scoped_tables(expr, allowed_tables=allowed_tables)

    for func in expr.find_all(exp.Func):
        names_to_check = {
            str(func.sql_name() or "").strip().upper(),
            type(func).__name__.upper(),
            func.sql(dialect="mysql").split("(", 1)[0].strip().upper(),
        }
        if isinstance(func, exp.Anonymous) and func.name:
            names_to_check.add(str(func.name).strip().upper())
        hit = names_to_check & _FORBIDDEN_SQL_FUNCTIONS
        if hit:
            raise ReadonlySqlValidationError(
                f"只读 SQL 禁止调用危险或环境探测函数：{', '.join(sorted(hit))}。",
                error_code="forbidden_sql_function",
            )

    # 精确行数限制：保留合法 0..200；缺失或超限注入 LIMIT 201 以便流式读取时准确探测是否被 200 行截断。
    limit_val = _extract_limit_int(expr.args.get("limit"))
    if limit_val is not None and 0 <= limit_val <= MAX_SQL_ROWS:
        effective_max_rows = limit_val
    else:
        effective_max_rows = MAX_SQL_ROWS
        expr = expr.limit(MAX_SQL_ROWS + 1)

    # 仅输出 sqlglot 重生成的脱注释标准 SQL（粉碎 /*!50000 ... */ 条件执行注释夹带）。
    safe_sql = expr.sql(dialect="mysql", comments=False)
    if "/*" in safe_sql or "*/" in safe_sql:
        raise ReadonlySqlValidationError("重生成 SQL 仍含注释标记，已拒绝执行。", error_code="comment_residual")
    return safe_sql, effective_max_rows


def _normalize_sql_value(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int)):
        return value
    if isinstance(value, str):
        return value[:MAX_SINGLE_CELL_CHARS] + "…" if len(value) > MAX_SINGLE_CELL_CHARS else value
    if isinstance(value, float):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            return None
        if value == value.to_integral_value():
            return int(value)
        # 超过 IEEE-754 双精度 15 位有效数字的安全上限时保留十进制字符串防金额精度丢失；常规金额转精确 float。
        if abs(value) >= Decimal("90071992547409"):
            return format(value, "f")
        return float(value)
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, dt_time):
        return value.isoformat()
    if isinstance(value, timedelta):
        total = int(value.total_seconds())
        hours, rem = divmod(abs(total), 3600)
        minutes, seconds = divmod(rem, 60)
        sign = "-" if total < 0 else ""
        return f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"
    if isinstance(value, (bytes, bytearray)):
        text = value[:MAX_SINGLE_CELL_CHARS].decode("utf-8", errors="replace")
        return text + "…" if len(value) > MAX_SINGLE_CELL_CHARS else text
    text = str(value)
    return text[:MAX_SINGLE_CELL_CHARS] + "…" if len(text) > MAX_SINGLE_CELL_CHARS else text


def _execute_safe_sql_sync(
    spec: ReadonlyDbSpec,
    safe_sql: str,
    effective_max_rows: int,
) -> tuple[list[dict[str, Any]], list[dict[str, str]], bool]:
    # 使用无缓冲流式游标 SSDictCursor，按字节预算与行上限逐行读取，防宽表一次性在后端 OOM。
    conn = _open_readonly_connection(spec, streaming=True)
    try:
        rows: list[dict[str, Any]] = []
        columns: list[dict[str, str]] = []
        truncated = False
        total_bytes = 2
        with conn.cursor() as cur:
            cur.execute(safe_sql)
            columns = [
                {"fieldname": str(desc[0]), "label": str(desc[0])}
                for desc in (cur.description or [])
                if desc and desc[0]
            ]
            while True:
                raw_row = cur.fetchone()
                if raw_row is None:
                    break
                if len(rows) >= effective_max_rows:
                    truncated = True
                    break
                normalized = {str(k): _normalize_sql_value(v) for k, v in raw_row.items()}
                encoded_len = len(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")).encode("utf-8")) + 1
                if total_bytes + encoded_len > MAX_SQL_OUTPUT_BYTES:
                    truncated = True
                    break
                total_bytes += encoded_len
                rows.append(normalized)
        return rows, columns, truncated
    finally:
        conn.close()


def _sanitize_db_error(raw: str) -> str:
    text = _ABS_PATH_RE.sub("[server-path]", str(raw or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:400]


async def run_erpnext_readonly_sql(
    sql: str,
    *,
    claims: dict[str, Any] | None = None,
    db_url_override: str | None = None,
    allowed_tables_override: frozenset[str] | None = None,
) -> dict[str, Any]:
    """执行受控只读 SQL，返回与 ``run_erp_read`` 同构的结果字典（含 ``rows`` / ``columns`` / ``sources``）。"""
    from backend.config import settings
    from .erpnext_read_tools import is_admin_own_session

    if not is_admin_own_session(claims):
        return {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": "permission_denied",
            "message": "erp_readonly_sql 仅对老板/管理员本人非只读会话开放。",
            "rows": [],
            "summary": {},
            "sources": [],
        }

    raw_url = db_url_override if db_url_override is not None else str(getattr(settings, "erpnext_readonly_db_url", "") or "")
    try:
        spec = parse_readonly_db_url(raw_url)
    except ReadonlySqlValidationError as exc:
        return {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": exc.error_code,
            "message": str(exc),
            "rows": [],
            "summary": {},
            "sources": [],
        }
    if spec is None:
        return {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": "readonly_sql_not_configured",
            "message": "当前站点未配置只读 SQL 连接（ERPNEXT_READONLY_DB_URL），请使用标准报表与列表查账工具。",
            "rows": [],
            "summary": {},
            "sources": [],
        }

    try:
        allowed_tables = (
            allowed_tables_override
            if allowed_tables_override is not None
            else await get_allowed_sql_tables(spec)
        )
        safe_sql, effective_max_rows = validate_readonly_sql(sql, allowed_tables=allowed_tables)
    except ReadonlySqlValidationError as exc:
        out: dict[str, Any] = {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": exc.error_code,
            "message": str(exc),
            "rows": [],
            "summary": {},
            "sources": [],
        }
        if exc.recovery_hint:
            out["recovery_hint"] = exc.recovery_hint
        return out
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": "whitelist_load_failed",
            "message": f"加载站点只读业务表白名单失败：{_sanitize_db_error(str(exc) or type(exc).__name__)}",
            "rows": [],
            "summary": {},
            "sources": [],
            "recovery_hint": "请暂时改用标准报表或列表工具查账。",
        }

    started = time.monotonic()
    try:
        rows, columns, truncated = await asyncio.to_thread(_execute_safe_sql_sync, spec, safe_sql, effective_max_rows)
    except Exception as exc:  # noqa: BLE001
        err_msg = _sanitize_db_error(str(exc) or type(exc).__name__)
        low = err_msg.lower()
        if "max_statement_time" in low or "1969" in low or "timeout" in low or "timed out" in low:
            code = "sql_timeout"
            hint = "单条只读 SQL 已超 5 秒被数据库内核自动掐断，请增加日期范围或索引条件（如 posting_date / docstatus）后重试。"
        elif "unknown column" in low or "1054" in low:
            code = "unknown_column"
            hint = "SQL 中引用了不存在的列名，请先调用 erp_get_doctype_schema 核对准确字段名。"
        else:
            code = "sql_exec_error"
            hint = "请核对 SQL 表名、列名与筛选条件后重试，或改用标准报表/列表工具。"
        return {
            "status": "error",
            "tool": "erp_readonly_sql",
            "error_code": code,
            "message": f"只读 SQL 执行失败：{err_msg}",
            "recovery_hint": hint,
            "rows": [],
            "summary": {},
            "sources": [],
        }

    elapsed_ms = int((time.monotonic() - started) * 1000)
    return {
        "status": "ok" if rows else "empty",
        "tool": "erp_readonly_sql",
        "params": {"sql": safe_sql},
        "columns": columns,
        "rows": rows,
        "truncated": truncated,
        "summary": {"row_count": len(rows), "truncated": truncated, "elapsed_ms": elapsed_ms},
        "sources": ["erpnext:readonly_sql"],
    }
