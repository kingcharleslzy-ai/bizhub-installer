"""Management authentication: ERPNext decides who is calling.

认人只认 ERPNext（拿掉老库第 4 块，所有者 11-29）：浏览器带来的 ERPNext 登录凭证（同网址下的 ``sid`` 小饼干）
或 ERPNext 自带格式的钥匙（``Authorization: token 钥匙:密文``），原样转问 ERPNext 自带的
``frappe.auth.get_logged_user`` 是谁，再用后端程序钥匙读这个账号的角色，按 ``_ERPNEXT_ROLE_GRANTS`` 这张小表
换成我们的管理权限。结果按凭证在进程里最多记 60 秒，所以在 ERPNext 退出、停用账号后最多一分钟在这里生效；
凭证本身不记日志、不落盘，只留它的摘要。

共用访问密码登录和管理端老登录凭证已删（电视换成 ERPNext 只读账号、桌面客户端 0.1.31 只登 ERPNext 以后，
所有者 11-29）；员工端随后退役（所有者 11-30，系统只有所有者一个人用），我们自己签的登录凭证（JWT）、
作废表和改密码表的读写一并删掉，这里不再签发或认任何自签凭证。
"""

import asyncio
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import re
from threading import Lock
import time
from typing import Any, Mapping

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel
from pydantic import ConfigDict

from ..config import settings
from backend.modules.platform.operations.desktop_workspace_directory_service import (
    WorkspaceDirectoryConfigurationError,
    find_erpnext_login_user,
    resolve_account_workspaces,
)

router = APIRouter(prefix="/api/auth", tags=["auth"])
security = HTTPBearer(auto_error=False)

_SUBJECT = "dashboard-operator"
MANAGEMENT_ACCESS_PROFILE_VERSION = 1
MANAGEMENT_PERMISSIONS = (
    "growth.read",
    "growth.write",
    "processing.read",
    "processing.write",
    "sales.read",
    "sales.write",
    "procurement.read",
    "procurement.write",
    "inventory.read",
    "inventory.write",
    "messages.review",
    "operations.read",
    "operations.write",
    "alerts.read",
    "alerts.write",
    "dashboard.read",
    "dashboard.write",
)
_SAFE_MANAGEMENT_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
# 员工手动录入（事项 #220，所有者 12-13 拍板）：第三类“录单”账号只有这一项权限。不进 MANAGEMENT_PERMISSIONS：
# 那张表是“全部管理权限”，只读账号、整套核对都按它算，录单不该被当成一项管理权限。
ENTRY_PERMISSION = "entry.write"
KNOWN_PERMISSIONS = (*MANAGEMENT_PERMISSIONS, ENTRY_PERMISSION)
# 三套录单角色（开箱流程开通，权限行见 platform/operations/opening_setup.py 的 ENTRY_ROLE_PERMISSIONS）。
ENTRY_ROLES = ("BizHub 销售录单", "BizHub 仓管录单", "BizHub 采购录单")
# 录单账号默认全拒、只放行这几处（方案 1.3）。为什么：投单、规则地图、总管这些口子按“登录即可”或老板级权限设计，
# 规则地图还用服务器钥匙读全公司厂规和定价规则；录单账号一律挡在外面，只开录入要用的口子。
_ENTRY_ALLOWED_EXACT = frozenset({("GET", "/api/auth/me"), ("POST", "/api/auth/logout")})
_ENTRY_ALLOWED_PREFIX = "/api/entry/"

# ERPNext 认人（同网址下浏览器自带 ERPNext 的 sid；程序和合成检查用 ERPNext 自带格式的钥匙）。
ERPNEXT_SESSION_COOKIE_NAME = "sid"
ERPNEXT_CSRF_HEADER = "X-Frappe-CSRF-Token"
ERPNEXT_VIEWER_ROLE = "BizHub 只读查看"
# 仅拥有专属大屏查看角色（BizHub 只读查看）的只读账号额外携带 screen_viewer，供前端启用大屏落脚、小眼睛与闲置重锁；
# 只读查询类账号（BizHub 只读查询）保留 viewer 只读放行，不触发大屏重定向或隐私遮挡。
SCREEN_VIEWER_ROLE = "screen_viewer"
ERPNEXT_VIEWER_ROLES = frozenset({ERPNEXT_VIEWER_ROLE, "BizHub 只读查询"})
# 安装器和系统建的程序账号：账号名 bizhub-xxx@站点，或挂着下面这些程序角色。它们都靠接口钥匙干活，不让真人改密码、
# 不让团队页改（改密码、改名、启停都会整单保存 User，搬迁直写的钥匙密文会被清掉，11-26 掉钥匙断连就是这么来的）。
MACHINE_ACCOUNT_PATTERN = re.compile(r"^bizhub-[a-z0-9-]+@.+")
MACHINE_ROLES = frozenset({
    "BizHub Ledger Writer", "BizHub 值班台", "BizHub 任务服务", "BizHub 直投收件", "BizHub 收件服务", "BizHub 身份核验",
})
DESK_ROLES = ("System Manager", "Accounts Manager")
COST_ROLES = (*DESK_ROLES, "Stock Manager", "Item Manager", "Sales Manager", "Purchase Manager")


def cost_restricted_role(role: str) -> bool:
    return role.startswith("BizHub 只读") or (role.startswith("BizHub ") and role.endswith("录单"))


RESERVED_ERPNEXT_USERS = frozenset({"Administrator", "Guest"})
_VIEWER_SUBJECT = "dashboard-viewer"
_ERPNEXT_IDENTITY_TTL_SECONDS = 60
_ERPNEXT_IDENTITY_CACHE_LIMIT = 1024
# 只读账号（大屏电视、合成检查、总监读正式只读口）：所有模块的查看权限；“消息审核”读写同名，
# 所以只读账号另外按“只放行查看类请求”来限，不只靠权限名。
READ_ONLY_PERMISSIONS = tuple(
    permission for permission in MANAGEMENT_PERMISSIONS
    if permission.endswith(".read") or permission == "messages.review"
)
# 用 POST 送参数、但本身只查不改的操作：新版总管 AG-UI 问答、清空会话、页面性能上报。
# 只读账号（大屏电视）也放行，各自仍按查看权限把关；按接口函数名认，路由权限表和 require_auth 共用这一份。
READ_ONLY_POST_OPERATIONS = frozenset({
    "post_bot_cluster_agui",
    "post_bot_cluster_mcp",
    "post_bot_cluster_session_reset",
    "record_client_performance",
})


_AUTHENTICATED_ACTOR: ContextVar[str | None] = ContextVar(
    "bizhub_authenticated_actor",
    default=None,
)
_AUTHENTICATED_CLAIMS: ContextVar[dict[str, object] | None] = ContextVar(
    "bizhub_authenticated_claims", default=None,
)


class DesktopWorkspaceLookupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    schema_version: str
    account_id: str
    # 新桌面客户端要 ERPNext 账号名（直接登 ERPNext）时才带 true；老客户端 0.1.30 不带，回包和以前一字不差
    # （它不认多出来的顶层字段）。
    include_erpnext_user: bool = False


@dataclass(frozen=True)
class ManagementRoutePolicy:
    """Server-side permission contract for one management router."""

    read_permissions: tuple[str, ...]
    write_permissions: tuple[str, ...]
    read_only_operations: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        known = set(KNOWN_PERMISSIONS)
        permissions = set(self.read_permissions) | set(self.write_permissions)
        if not self.read_permissions or not self.write_permissions:
            raise ValueError("management route policy requires read and write permissions")
        unknown = permissions - known
        if unknown:
            raise ValueError(f"unknown management permissions: {sorted(unknown)}")


@dataclass(frozen=True)
class _ErpnextCredential:
    """浏览器的 ERPNext 会话（sid）或 ERPNext 自带格式的钥匙；值只用来转问 ERPNext，不记日志。"""

    kind: str  # "session" | "api_key"
    value: str = field(repr=False)

    @property
    def ref(self) -> str:
        return hashlib.sha256(f"{self.kind}\0{self.value}".encode("utf-8")).hexdigest()[:32]

    def headers(self) -> dict[str, str]:
        if self.kind == "api_key":
            return {"Authorization": f"token {self.value}"}
        return {"Cookie": f"{ERPNEXT_SESSION_COOKIE_NAME}={self.value}"}


def _erpnext_credential(headers: Mapping[str, str], cookies: Mapping[str, str]) -> _ErpnextCredential | None:
    scheme, _, value = str(headers.get("authorization") or "").strip().partition(" ")
    if scheme.lower() in {"token", "bearer"} and ":" in value.strip():
        return _ErpnextCredential("api_key", value.strip())
    sid = str(cookies.get(ERPNEXT_SESSION_COOKIE_NAME) or "").strip()
    if sid and sid.casefold() != "guest":
        return _ErpnextCredential("session", sid)
    return None


# 凭证摘要 → (权限内容或 None＝ERPNext 不认, 到期时刻)。None 也记：退出后同一张凭证在这里立即失效。
_ERPNEXT_IDENTITIES: dict[str, tuple[dict[str, object] | None, float]] = {}
# 语音长连接 (sid 摘要, csrf_token 摘要) → (sid 摘要, 账号名, 到期时刻)，60 秒有界内存缓存，免除每次按住说话同步 POST ERPNext。
_ERPNEXT_WS_CSRF_CACHE: dict[str, tuple[str, str, float]] = {}
_ERPNEXT_IDENTITIES_LOCK = Lock()

# ERPNext 角色 → 我们的权限（一张小表，不另建登记）：所有者角色给全部权限、能写；只读查看角色给全部查看权限、
# 只放行查看类请求；其它账号（读单、值班台、程序账号等）一律 403。
# 录单角色（开了员工手动录入才认）给 entry：只有录入一项权限，能写但只走录入口子（见 entry_request_allowed）。
# 先认所有者、再认录单、最后认只读：所有者本人兼录单角色仍是所有者；录单员不会被当成只读账号。
_ENTRY_SUBJECT = "entry-clerk"
_ERPNEXT_ROLE_GRANTS = (
    ("owner", _SUBJECT, "admin", MANAGEMENT_PERMISSIONS, False),
    ("entry", _ENTRY_SUBJECT, "entry", (ENTRY_PERMISSION,), False),
    ("viewer", _VIEWER_SUBJECT, "viewer", READ_ONLY_PERMISSIONS, True),
)
_ERPNEXT_SUBJECT_ROLES = {"admin": _SUBJECT, "entry": _ENTRY_SUBJECT, "viewer": _VIEWER_SUBJECT}


def _erpnext_grant_for_roles(roles: set[str]) -> tuple[str, str, tuple[str, ...], bool] | None:
    owner_roles = {"System Manager", str(settings.erpnext_owner_role or "").strip()} - {""}
    entry_on = settings.manual_entry_enabled
    for kind, subject, role, permissions, read_only in _ERPNEXT_ROLE_GRANTS:
        if kind == "owner" and roles & owner_roles:
            # 开了录入，所有者也能看录入页、预览入账（入账权仍由 ERPNext 判）；没开（企业档案默认）权限一项不多。
            return subject, role, (*permissions, ENTRY_PERMISSION) if entry_on else permissions, read_only
        if (kind == "entry" and entry_on and roles & set(ENTRY_ROLES)) or (kind == "viewer" and roles & ERPNEXT_VIEWER_ROLES):
            return subject, role, permissions, read_only
    return None


def entry_request_allowed(method: str, path: str) -> bool:
    """录单账号能进的口子：本人资料、退出、录入接口（方案 1.3 默认全拒白名单）。"""

    return (method.upper(), path) in _ENTRY_ALLOWED_EXACT or path.startswith(_ENTRY_ALLOWED_PREFIX)


def _erpnext_http(credential_headers: dict[str, str]) -> httpx.AsyncClient:
    headers = {"Accept": "application/json", **credential_headers}
    site = str(settings.erpnext_site or "").strip()
    if site:
        headers["Host"] = site
    # 每次单开一个连接、用完就关：凭证是外来的，不能按它进共用连接池（乱填的钥匙会把池子撑爆）。
    return httpx.AsyncClient(base_url=str(settings.erpnext_base_url or "").strip().rstrip("/"),
                             headers=headers, timeout=10, trust_env=False)


async def _ask_erpnext_user(credential: _ErpnextCredential, *, csrf_token: str | None = None) -> str | None:
    """ERPNext 自带的“我是谁”：认得回账号名，不认（没登录、会话过期、钥匙不对）回 None，连不上报 503。

    带 ``csrf_token`` 时用 POST 问，由 ERPNext 自己核这张会话的防伪令牌（语音长连接用）；平常用 GET。"""
    from backend.modules.platform.operations.erpnext_client import ErpClient, LedgerError, LedgerUnavailable

    if not str(settings.erpnext_base_url or "").strip():
        return None
    headers = credential.headers()
    if csrf_token is not None:
        headers[ERPNEXT_CSRF_HEADER] = csrf_token
    http = _erpnext_http(headers)
    erp = ErpClient(client=http)
    try:
        if csrf_token is not None:
            user = await erp.read_method("frappe.auth.get_logged_user")
        else:
            user = await erp.read_method_get("frappe.auth.get_logged_user")
    except LedgerError:
        return None
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="ERPNext 暂时连不上，无法核对登录") from exc
    finally:
        await http.aclose()
    user = str(user or "").strip()
    return user if user and user.casefold() != "guest" else None


async def _read_erpnext_user(user: str) -> dict[str, Any] | None:
    """用后端程序钥匙读这个账号（启用、角色、姓名）；读不到这个账号回 None。"""
    from backend.modules.platform.operations.erpnext_client import ErpClient, LedgerError, LedgerUnavailable

    token = str(settings.erpnext_api_token or "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="ERPNext 程序钥匙没配置，无法核对登录")
    http = _erpnext_http({"Authorization": f"token {token}"})
    erp = ErpClient(client=http)
    try:
        return await erp.get("User", user, live=True)
    except LedgerError as exc:
        if exc.status_code == 404:
            return None
        # 程序钥匙读不了账号单据是配置问题，不当“没登录”（否则页面会被踢回登录页）。
        raise HTTPException(status_code=503, detail="读不到 ERPNext 账号的角色，无法核对登录") from exc
    except LedgerUnavailable as exc:
        raise HTTPException(status_code=503, detail="ERPNext 暂时连不上，无法核对登录") from exc
    finally:
        await http.aclose()


def _has_no_api_key_evidence(doc: Mapping[str, Any]) -> bool:
    """确有“这个账号没挂接口钥匙”的证据才回 True：企业站程序钥匙读到的 User 带 api_key 栏（权限级 1），
    通用站核身网关回的是 has_api_key 布尔。两样都没有（网关没升级、读不到权限级 1）就当不知道，回 False。"""
    if "api_key" in doc:
        return not doc.get("api_key")
    return "has_api_key" in doc and doc.get("has_api_key") is False


async def _read_own_user_with_session(credential: _ErpnextCredential, user: str) -> dict[str, Any]:
    """用本人会话读本人 User：只有系统管理员看得到权限级 1 的 api_key 栏；读不到一律回空，不放开改密。"""
    from backend.modules.platform.operations.erpnext_client import ErpClient

    http = _erpnext_http(credential.headers())
    try:
        return await ErpClient(client=http).get("User", user, live=True)
    except Exception:
        return {}
    finally:
        await http.aclose()


def self_password_change_allowed(credential_kind: str, user: str, roles: set[str], doc: Mapping[str, Any]) -> bool:
    """本人能不能自己改密码（FINAL-PLAN 3.3，五条全满足才放开，缺一条或核不了一律不放）。

    为什么在后端算：ERPNext 改密码（update_password → reset_user_data）会整单保存 User，搬迁时直写钥匙密文、
    安装器 rekey 轮换的程序账号一保存就掉钥匙（11-26 事故）；前端读不到普通员工的 api_key 栏，只能由这里拿证据。
    电视共用号（只读查看）也不放：一台电视改了密码，其余几台全掉线。"""
    return (credential_kind == "session"
            and _has_no_api_key_evidence(doc)
            and user not in RESERVED_ERPNEXT_USERS
            and not MACHINE_ACCOUNT_PATTERN.match(user)
            and not roles & (MACHINE_ROLES | {ERPNEXT_VIEWER_ROLE}))


def _desk_role(user: str, roles: set[str]) -> str:
    # 真人主管也可能兼有写账角色。服务账号名、专用程序角色和大屏仍不能进后台。
    if (user.lower().startswith("bizhub-") and "@" in user) or roles & (
            (MACHINE_ROLES - {"BizHub Ledger Writer"}) | {ERPNEXT_VIEWER_ROLE}):
        return ""
    return next((role for role in DESK_ROLES if role in roles), "")


async def _live_account(credential: _ErpnextCredential) -> tuple[str | None, dict[str, Any] | None, set[str]]:
    user = await _ask_erpnext_user(credential)
    doc = await _read_erpnext_user(user) if user else None
    roles = {str(row.get("role") or "").strip() for row in (doc or {}).get("roles") or [] if isinstance(row, dict)}
    return user, doc, roles


# 网关只问本站此刻的真实身份，不沿用客户端权限缓存。机器钥匙不能代真人进后台。
def _gateway_credential(request: Request) -> _ErpnextCredential | None:
    # 同名会话在不同服务的解析顺序可能不同，不能拿一个身份核权、用另一个身份读账本。
    cookies = ";".join(request.headers.getlist("cookie"))
    if len(re.findall(r"(?:^|;)\s*sid\s*=", cookies)) > 1:
        raise HTTPException(403)
    return _erpnext_credential(request.headers, request.cookies)


@router.get("/desk-access")
async def desk_access(request: Request):
    if request.headers.get("authorization"):
        raise HTTPException(403)
    credential = _gateway_credential(request)
    if not credential:
        raise HTTPException(401)
    user, doc, roles = await _live_account(credential)
    if not user:
        raise HTTPException(401)
    if not doc or int(doc.get("enabled") or 0) != 1 or not _desk_role(user, roles):
        raise HTTPException(403)
    return {"ok": True}


@router.get("/cost-rpc-access")
async def cost_rpc_access(request: Request):
    # 未带凭证交账本原生鉴权。混用钥匙和登录态时不能用另一身份替当前会话放行。
    credential = _gateway_credential(request)
    if request.headers.get("authorization") and not credential:
        raise HTTPException(403)
    if credential:
        if request.headers.get("authorization") and _erpnext_credential({}, request.cookies):
            raise HTTPException(403)
        user, doc, roles = await _live_account(credential)
        if not user or not doc or int(doc.get("enabled") or 0) != 1:
            raise HTTPException(403)
        if not roles.intersection(COST_ROLES) and any(map(cost_restricted_role, roles)):
            raise HTTPException(403)
    return {"ok": True}


async def _resolve_erpnext_identity(credential: _ErpnextCredential) -> dict[str, object] | None:
    user, doc, roles = await _live_account(credential)
    if not user or not doc or not int(doc.get("enabled") or 0):
        return None
    key_evidence = doc
    if (credential.kind == "session" and "api_key" not in doc and "has_api_key" not in doc
            and "System Manager" in roles):
        # 通用站核身网关的回包还没带 has_api_key 时，系统管理员本人会话读得到自己的 api_key 栏，拿它当证据。
        own = await _read_own_user_with_session(credential, user)
        key_evidence = {"api_key": own["api_key"]} if own.get("name") == user and "api_key" in own else {}
    now = int(time.time())
    claims: dict[str, object] = {
        "auth_source": "erpnext",
        "desk_role": _desk_role(user, roles) if credential.kind == "session" else "",
        "dashboard_only": roles == {ERPNEXT_VIEWER_ROLE},
        "credential_kind": credential.kind,
        "erpnext_user": user,
        "account_name": str(doc.get("full_name") or doc.get("first_name") or user).strip() or user,
        "access_profile_version": MANAGEMENT_ACCESS_PROFILE_VERSION,
        "iat": now,
        "exp": now + _ERPNEXT_IDENTITY_TTL_SECONDS,
        "jti": credential.ref,
        "sid": credential.ref,
        "self_password_change_allowed": self_password_change_allowed(credential.kind, user, roles, key_evidence),
    }
    grant = _erpnext_grant_for_roles(roles)
    if grant is None:
        # 认得是谁，但不是所有者也不是只读查看：没有管理权限，调用方回 403。
        return {**claims, "sub": "", "role": "", "roles": [], "permissions": [], "read_only": True}
    subject, role, permissions, read_only = grant
    granted_roles = [SCREEN_VIEWER_ROLE, role] if role == "viewer" and ERPNEXT_VIEWER_ROLE in roles else [role]
    return {**claims, "sub": subject, "role": role, "roles": granted_roles,
            "permissions": list(permissions), "read_only": read_only}


# 同一个 HTTP 请求（含单轮流式总管问答）生命周期内合并重复核身（第一期批 A，#4489 收口）：
# 结果只挂在本请求自己的 request.scope 上，请求结束随之销毁，绝不跨请求、绝不跨会话/跨用户共享；
# 同轮内调工具逐次核对凭证摘要未变且未退出作废（_erpnext_claims_revoked），下一问必重新向 ERPNext 核身。
_REQUEST_IDENTITY_SCOPE_KEY = "bizhub.request_identity_reuse"
_REQUEST_IDENTITY_MAX_SECONDS = 120.0


def _request_identity_memo(request: Request | None) -> dict[object, object] | None:
    scope = getattr(request, "scope", None)
    if not isinstance(scope, dict):
        return None
    memo = scope.get(_REQUEST_IDENTITY_SCOPE_KEY)
    if not isinstance(memo, dict):
        memo = {"opened": time.monotonic()}
        scope[_REQUEST_IDENTITY_SCOPE_KEY] = memo
    if time.monotonic() - float(memo.get("opened") or 0) > _REQUEST_IDENTITY_MAX_SECONDS:
        return None
    return memo


async def _request_once(request: Request | None, key: tuple[str, ...], factory):
    memo = _request_identity_memo(request)
    if memo is None:
        return await factory()
    task = memo.get(key)
    if task is None:
        # 存任务不存结果：同一请求里并发或同轮连续工具调用只问一次；出错（如 503）各自照样拿到同一个错。
        task = asyncio.ensure_future(factory())
        memo[key] = task
    return await task


async def _resolve_identity_in_request(request: Request | None,
                                       credential: _ErpnextCredential) -> dict[str, object] | None:
    claims = await _request_once(request, ("identity", credential.ref),
                                 lambda: _resolve_erpnext_identity(credential))
    return dict(claims) if claims is not None else None


async def _ask_csrf_user_in_request(request: Request | None, credential: _ErpnextCredential,
                                    csrf: str) -> str | None:
    key = ("csrf", credential.ref, hashlib.sha256(csrf.encode("utf-8")).hexdigest())
    return await _request_once(request, key, lambda: _ask_erpnext_user(credential, csrf_token=csrf))


def _remember_erpnext_identity(ref: str, claims: dict[str, object] | None) -> None:
    with _ERPNEXT_IDENTITIES_LOCK:
        now = time.monotonic()
        for key, (_claims, expires) in list(_ERPNEXT_IDENTITIES.items()):
            if expires <= now:
                _ERPNEXT_IDENTITIES.pop(key, None)
        overflow = len(_ERPNEXT_IDENTITIES) - _ERPNEXT_IDENTITY_CACHE_LIMIT + 1
        if overflow > 0:
            for key, _value in sorted(_ERPNEXT_IDENTITIES.items(), key=lambda item: item[1][1])[:overflow]:
                _ERPNEXT_IDENTITIES.pop(key, None)
        _ERPNEXT_IDENTITIES[ref] = (claims, now + _ERPNEXT_IDENTITY_TTL_SECONDS)


def _cached_erpnext_identity(ref: str) -> tuple[bool, dict[str, object] | None]:
    with _ERPNEXT_IDENTITIES_LOCK:
        entry = _ERPNEXT_IDENTITIES.get(ref)
        if entry is None or entry[1] <= time.monotonic():
            return False, None
        return True, entry[0]


async def _erpnext_claims(credential: _ErpnextCredential) -> dict[str, object] | None:
    """凭证 → 权限内容，最多记 60 秒。页面打开时先单独问一次 /api/auth/me，后面成批的请求都命中这里记住的。"""
    hit, claims = _cached_erpnext_identity(credential.ref)
    if not hit:
        claims = await _resolve_erpnext_identity(credential)
        _remember_erpnext_identity(credential.ref, claims)
    return dict(claims) if claims is not None else None


def forget_erpnext_session(headers: Mapping[str, str], cookies: Mapping[str, str]) -> None:
    """退出时调：这张 ERPNext 凭证在本进程立即作废（ERPNext 那边由它自己的退出作废）。"""
    credential = _erpnext_credential(headers, cookies)
    if credential is not None:
        _remember_erpnext_identity(credential.ref, None)
        with _ERPNEXT_IDENTITIES_LOCK:
            for key, (cred_ref, _user, _expires) in list(_ERPNEXT_WS_CSRF_CACHE.items()):
                if cred_ref == credential.ref:
                    _ERPNEXT_WS_CSRF_CACHE.pop(key, None)


def _ws_csrf_cache_key(credential_ref: str, csrf_token: str) -> str:
    return hashlib.sha256(f"{credential_ref}\0{csrf_token}".encode("utf-8")).hexdigest()[:32]


def _remember_ws_csrf_user(credential_ref: str, csrf_token: str, user: str) -> None:
    cache_key = _ws_csrf_cache_key(credential_ref, csrf_token)
    with _ERPNEXT_IDENTITIES_LOCK:
        now = time.monotonic()
        for key, (_cred_ref, _user, expires) in list(_ERPNEXT_WS_CSRF_CACHE.items()):
            if expires <= now:
                _ERPNEXT_WS_CSRF_CACHE.pop(key, None)
        overflow = len(_ERPNEXT_WS_CSRF_CACHE) - _ERPNEXT_IDENTITY_CACHE_LIMIT + 1
        if overflow > 0:
            for key, _value in sorted(_ERPNEXT_WS_CSRF_CACHE.items(), key=lambda item: item[1][2])[:overflow]:
                _ERPNEXT_WS_CSRF_CACHE.pop(key, None)
        _ERPNEXT_WS_CSRF_CACHE[cache_key] = (credential_ref, user, now + _ERPNEXT_IDENTITY_TTL_SECONDS)


def _cached_ws_csrf_user(credential_ref: str, csrf_token: str) -> str | None:
    cache_key = _ws_csrf_cache_key(credential_ref, csrf_token)
    with _ERPNEXT_IDENTITIES_LOCK:
        entry = _ERPNEXT_WS_CSRF_CACHE.get(cache_key)
        if entry is None or entry[2] <= time.monotonic():
            return None
        return entry[1]


def _erpnext_claims_revoked(claims: dict[str, object]) -> bool:
    hit, current = _cached_erpnext_identity(str(claims.get("jti") or ""))
    return hit and (current is None or current.get("erpnext_user") != claims.get("erpnext_user")
                    or current.get("sub") != claims.get("sub"))


_VERIFIED_EDIT: ContextVar[str | None] = ContextVar("verified_business_edit", default=None)


def has_verified_edit() -> bool:
    claims = _AUTHENTICATED_CLAIMS.get()
    request = _ACTIVE_REQUEST.get()
    return bool(claims and request and request.method == "POST"
                and _VERIFIED_EDIT.get() and claims.get("jti") == _VERIFIED_EDIT.get()
                and not _erpnext_claims_revoked(claims))


_ACTIVE_REQUEST: ContextVar[Request | None] = ContextVar("management_request", default=None)


def current_person_erpnext_headers() -> dict[str, str] | None:
    """本次网页请求本人带来的 ERPNext 凭证（浏览器会话或本人钥匙），原样转给 ERPNext，由它按本人权限判。

    为什么：通用档案（安装器）给后端的程序钥匙只能核对“这是谁”，读写账本一律被拒（所有者 12-12 首日真机：
    要你办、早报、规则地图读不到，三处接口 500）；页面替人办的事就该用这个人自己的权限，不借服务身份、不提权。
    只认请求开头已核过的那张凭证（摘要对得上、没被退出或换人）；没有本人请求时回 None，调用方照旧用程序钥匙。"""
    claims = _AUTHENTICATED_CLAIMS.get()
    request = _ACTIVE_REQUEST.get()
    if not claims or request is None or not claims.get("erpnext_user"):
        return None
    credential = _erpnext_credential(request.headers, request.cookies)
    if credential is None or credential.ref != claims.get("jti") or _erpnext_claims_revoked(claims):
        return None
    headers = credential.headers()
    csrf = str(request.headers.get(ERPNEXT_CSRF_HEADER) or "").strip()
    if csrf:
        # 写入类请求由 ERPNext 自己核这张会话的防伪令牌（页面写请求必带，见 authenticate_management_request）。
        headers[ERPNEXT_CSRF_HEADER] = csrf
    return headers


async def verified_session_client(claims: Mapping[str, object], *, read_only: bool = False,
                                  allow_roles: frozenset[str] = frozenset({"admin"}),
                                  allow_api_key: bool = False):
    """为当前已核实身份打开原站本人连接。长对话每次调敏感工具重验，绝不借服务身份。

    写入默认只认所有者（admin）浏览器会话（开箱接口显式 ``allow_api_key=True`` 时同时放行所有者/管理员角色的原生钥匙）；
    录入接口传 ``{"admin", "entry"}``，录单员用本人会话办自己的草稿，能不能建、改、提交仍由 ERPNext 按本人角色权限判（方案 1.3）。"""
    from backend.modules.platform.operations.erpnext_client import ErpClient
    request = _ACTIVE_REQUEST.get()
    allowed_kinds = ("session", "api_key") if (read_only or allow_api_key) else ("session",)
    if request is None or claims.get("dashboard_only") or (not read_only and (
            claims.get("credential_kind") not in allowed_kinds or claims.get("read_only") is not False)):
        raise PermissionError("需要本人登录")
    credential = _erpnext_credential(request.headers, request.cookies)
    csrf = str(request.headers.get(ERPNEXT_CSRF_HEADER) or "").strip()
    safe = request.method.upper() in _SAFE_MANAGEMENT_METHODS
    if (not credential or credential.ref != claims.get("jti") or _erpnext_claims_revoked(dict(claims))
            or (credential.kind == "session" and not safe and not csrf)):
        raise PermissionError("登录已失效")
    current = await _resolve_identity_in_request(request, credential)
    if (not current or current.get("erpnext_user") != claims.get("erpnext_user")
            or current.get("role") != claims.get("role") or current.get("dashboard_only")
            or (not read_only and (current.get("role") not in allow_roles or current.get("read_only") is not False))
            or current.get("permissions") != claims.get("permissions")
            or (credential.kind == "session" and not safe
                and await _ask_csrf_user_in_request(request, credential, csrf) != current["erpnext_user"])):
        raise PermissionError("登录权限已改变")
    headers = {**credential.headers(), **({ERPNEXT_CSRF_HEADER: csrf} if csrf else {})}
    return ErpClient(client=_erpnext_http(headers))


async def verified_document_change(claims, doctype, name, patch, *, create=False, void=False):
    """预演和确认共用同一次原生判权，修订已提交单还要有新建、撤销及重提权。"""
    if not doctype or (not create and not name):
        return False
    try:
        erp = await verified_session_client(claims)
        try:
            if not await permits_target(claims, doctype, name, "create" if create else "write"):
                return False
            actions = set()
            if create:
                if patch.get("submit") is not False and int((await erp.doctype_meta(doctype)).get("is_submittable") or 0):
                    actions.add("submit")
            else:
                current = await erp.get(doctype, name, live=True)
                status = int(current.get("docstatus") or 0)
                if status == 2:
                    return False
                if void:
                    actions.add("cancel" if status == 1 else "delete")
                elif status == 1:
                    actions.update(("cancel", "amend", "create", "submit"))
                elif str(patch.get("docstatus")) == "1":
                    actions.add("submit")
            for action in actions:
                grant = await erp.read_method_get("frappe.client.has_permission", doctype=doctype,
                                                  docname="" if action == "create" else name, perm_type=action)
                if not grant or not grant.get("has_permission"):
                    return False
            return True
        finally:
            await erp.close()
    except Exception:
        return False


async def permits_target(claims: Mapping[str, object], doctype: str, name: str, action: str) -> bool:
    """目标必须属于唯一已配置公司，并且此次请求仍有原生权限。"""
    company = str(settings.erpnext_company or "").strip()
    if not company or not doctype or (not name and action != "create"):
        return False
    try:
        erp = await verified_session_client(claims, read_only=action == "read")
        try:
            visible = await erp.read_method_get("frappe.client.get_list", doctype="Company",
                                                fields='["name"]', limit_page_length=2)
            if visible != [{"name": company}]:
                return False
            grant = await erp.read_method_get("frappe.client.has_permission", doctype=doctype, docname=name,
                                          perm_type=action)
            if not grant or not grant.get("has_permission"):
                return False
            if name and doctype not in {"Company", "System Settings"}:
                doc = await erp.get(doctype, name, live=True)
                return doc.get("name") == name and doc.get("company", company) == company
            return doctype != "Company" or name == company
        finally:
            await erp.close()
    except Exception:
        return False


async def authenticate_management_request(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = None,
) -> dict[str, object]:
    """所有管理接口认人的唯一入口：只认 ERPNext（会话或钥匙）。

    带 ERPNext 会话（小饼干）的写入类请求必须带 ``X-Frappe-CSRF-Token`` 头：别的网站发不出这个头，
    小饼干被跨站带上也写不进来。头里的值不在这里核（ERPNext 只在它自己的接口上核）。"""

    credential = _erpnext_credential(request.headers, request.cookies)
    if credential is not None:
        # 附件链接、工具与写请求不能沿用撤权前的权限缓存。
        sensitive = (request.method.upper() not in _SAFE_MANAGEMENT_METHODS
                     or request.url.path.startswith(("/api/bots/", "/api/business-edits/"))
                     or any(part in request.url.path for part in ("/media", "/attachment", "/source-file")))
        if sensitive:
            # 敏感请求不用跨请求的 60 秒记忆，每个请求都重新问 ERPNext；同一请求内各道门与单轮工具共用这一次核身。
            claims = await _resolve_identity_in_request(request, credential)
            _remember_erpnext_identity(credential.ref, claims)
        else:
            claims = await _erpnext_claims(credential)
        if claims is not None:
            # 单独的财务主管只需本人资料进入设置，不能凭此获得任何管理接口或长连接权限。
            if (request.url.path == "/api/auth/me" and not claims.get("role")
                    and claims.get("desk_role") == "Accounts Manager"):
                return {**claims, "roles": ["desk"], "permissions": ["desk.open"]}
            if not _valid_management_access_claims(claims):
                raise HTTPException(status_code=403, detail="这个 ERPNext 账号没有 BizHub 管理权限")
            if claims.get("role") == "entry" and not entry_request_allowed(request.method, request.url.path):
                raise HTTPException(status_code=403, detail="录单账号只能使用录入页")
            if (credential.kind == "session" and request.method.upper() not in _SAFE_MANAGEMENT_METHODS
                    and not str(request.headers.get(ERPNEXT_CSRF_HEADER) or "").strip()):
                raise HTTPException(status_code=403, detail="缺少防伪令牌，请刷新页面后重试")
            return claims
    if credential is not None:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    raise HTTPException(status_code=401, detail="未登录")


async def authenticate_erpnext_websocket(
    headers: Mapping[str, str], cookies: Mapping[str, str], csrf_token: str, *, allow_entry: bool = False,
) -> dict[str, object]:
    """长连接（总监／待办语音）用 ERPNext 同源会话认人：防伪令牌交 ERPNext 自己核（POST 问“我是谁”），
    核验通过的 ``(sid, csrf_token)`` 在进程内做 60 秒有界 TTL 缓存（退出立即作废），免除每次按住同步 POST ERPNext。

    录单账号默认挡在外面；只有录入页的“按住说”（语音转文字，事项 #225 方案 1.3）传 ``allow_entry=True``。
    """
    credential = _erpnext_credential(headers, cookies)
    cleaned_csrf = csrf_token.strip()
    if credential is None or credential.kind != "session" or not cleaned_csrf:
        raise HTTPException(status_code=401, detail="未登录")
    hit, cached_identity = _cached_erpnext_identity(credential.ref)
    if hit and cached_identity is None:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    user = _cached_ws_csrf_user(credential.ref, cleaned_csrf)
    if user is None:
        user = await _ask_erpnext_user(credential, csrf_token=cleaned_csrf)
        if user:
            _remember_ws_csrf_user(credential.ref, cleaned_csrf, user)
    claims = await _erpnext_claims(credential) if user else None
    if claims is None or claims.get("erpnext_user") != user:
        raise HTTPException(status_code=401, detail="登录已失效，请重新登录")
    if not _valid_management_access_claims(claims) or (claims.get("role") == "entry" and not allow_entry):
        raise HTTPException(status_code=403, detail="这个 ERPNext 账号没有 BizHub 管理权限")
    return claims


def _reject_read_only_write(claims: dict[str, object], *, is_read: bool) -> None:
    if claims.get("read_only") is True and not is_read:
        raise HTTPException(status_code=403, detail="只读账号只能查看，不能修改")


def authorize_management_permissions(
    claims: dict[str, object],
    *required_permissions: str,
) -> dict[str, object]:
    """Require at least one registered permission from validated claims."""

    required = tuple(dict.fromkeys(str(value).strip() for value in required_permissions if str(value).strip()))
    if not required:
        raise RuntimeError("management permission requirement cannot be empty")
    unknown = set(required) - set(KNOWN_PERMISSIONS)
    if unknown:
        raise RuntimeError(f"unknown management permission requirement: {sorted(unknown)}")
    granted = claims.get("permissions")
    granted_set = set(granted) if isinstance(granted, list) else set()
    if "*" in granted_set or granted_set.intersection(required):
        return claims
    raise HTTPException(
        status_code=403,
        # 给人看的话不露权限代号（如 entry.write，12-14 实拍录入页露出过）；要查是哪项权限看接口声明。
        detail="这个账号没有开通这项功能的权限，请找管理员开通。",
    )


# One policy per management router key (``management:<key>`` in the Profile's
# router bindings); the route catalog in the Runtime Registry is projected from it.
MANAGEMENT_ROUTER_POLICIES = {
    "growth": ManagementRoutePolicy(("growth.read",), ("growth.write",)),
    "processing": ManagementRoutePolicy(("processing.read",), ("processing.write",)),
    "procurement": ManagementRoutePolicy(("procurement.read",), ("procurement.write",)),
    "inventory": ManagementRoutePolicy(("inventory.read",), ("inventory.write",)),
    "materials": ManagementRoutePolicy(("inventory.read",), ("inventory.write",)),
    "master_data": ManagementRoutePolicy(("operations.read",), ("operations.write",)),
    "attendance": ManagementRoutePolicy(("operations.read",), ("operations.write",)),
    "sales": ManagementRoutePolicy(("sales.read",), ("sales.write",)),
    "messages": ManagementRoutePolicy(("messages.review",), ("messages.review",)),
    "office": ManagementRoutePolicy(("operations.read",), ("operations.write",)),
    "operations": ManagementRoutePolicy(("operations.read",), ("operations.write",), READ_ONLY_POST_OPERATIONS),
    "dashboard": ManagementRoutePolicy(("dashboard.read",), ("dashboard.write",)),
    "logistics": ManagementRoutePolicy(("operations.read",), ("operations.write",)),
    "supervisor": ManagementRoutePolicy(("alerts.read",), ("alerts.write",), READ_ONLY_POST_OPERATIONS),
    "entry": ManagementRoutePolicy((ENTRY_PERMISSION,), (ENTRY_PERMISSION,)),
}


def require_management_route_access(policy: ManagementRoutePolicy):
    """Build a dependency that enforces read/write access for a router."""

    async def dependency(
        request: Request,
        cred: HTTPAuthorizationCredentials | None = Depends(security),
    ):
        claims = await authenticate_management_request(request, cred)
        endpoint = request.scope.get("endpoint")
        operation_name = str(getattr(endpoint, "__name__", "") or "")
        is_read = request.method.upper() in _SAFE_MANAGEMENT_METHODS or operation_name in policy.read_only_operations
        _reject_read_only_write(claims, is_read=is_read)
        required = policy.read_permissions if is_read else policy.write_permissions
        authorize_management_permissions(claims, *required)
        actor_token = _AUTHENTICATED_ACTOR.set(_actor_from_dashboard_claims(claims))
        claims_token = _AUTHENTICATED_CLAIMS.set(claims)
        # 和 require_auth 一样记下本次请求：通用档案的账本读写按本人带来的凭证走（见 current_person_erpnext_headers）。
        request_token = _ACTIVE_REQUEST.set(request)
        try:
            yield claims
        finally:
            _ACTIVE_REQUEST.reset(request_token)
            _AUTHENTICATED_ACTOR.reset(actor_token)
            _AUTHENTICATED_CLAIMS.reset(claims_token)

    dependency.__name__ = "require_management_route_access"
    setattr(dependency, "management_route_policy", policy)
    return dependency


def _valid_management_access_claims(claims: dict[str, object]) -> bool:
    roles = claims.get("roles")
    permissions = claims.get("permissions")
    # 只认 ERPNext 认出来的：所有者（admin）、录单（entry）或只读查看（viewer），账号名必须在。
    if claims.get("auth_source") != "erpnext":
        return False
    role = str(claims.get("role") or "")
    expected_subject = _ERPNEXT_SUBJECT_ROLES.get(role)
    if (expected_subject is None or claims.get("sub") != expected_subject
            or not str(claims.get("erpnext_user") or "").strip()):
        return False
    if (
        claims.get("access_profile_version") != MANAGEMENT_ACCESS_PROFILE_VERSION
        or not isinstance(roles, list)
        or role not in roles
        or not isinstance(permissions, list)
        or not permissions
        or not all(isinstance(permission, str) and permission.strip() for permission in permissions)
    ):
        return False
    allowed = set(KNOWN_PERMISSIONS) | {"*"}
    return set(permissions).issubset(allowed)


def current_authenticated_actor() -> str | None:
    """Return the server-verified human actor for the active request."""

    return _AUTHENTICATED_ACTOR.get()


def current_request_is_personal_session() -> bool:
    """本次请求是不是本人登录会话（不是接口钥匙、不是只读账号）：“本人确认”的动作只认这个。"""

    claims = _AUTHENTICATED_CLAIMS.get()
    return bool(claims) and claims.get("credential_kind") == "session" and claims.get("read_only") is False


def current_management_authorization(*permissions: str) -> dict[str, object]:
    """Recheck the active Host grant; never accept a model-supplied token/ref."""
    claims = _AUTHENTICATED_CLAIMS.get()
    if claims is None or not _valid_management_access_claims(claims):
        raise HTTPException(status_code=401, detail="任务缺少有效登录授权")
    # 请求开头已问过 ERPNext；这里只看这张凭证后来有没有被退出或换了人（同步函数里不再转问）。
    if _erpnext_claims_revoked(claims):
        raise HTTPException(status_code=401, detail="任务登录授权已撤销")
    authorize_management_permissions(claims, *permissions)
    return {"actor_ref": _actor_from_dashboard_claims(claims), "subject_ref": str(claims["sub"]),
            "session_ref": str(claims["jti"]), "expires_at": claims["exp"],
            "dashboard_only": claims.get("dashboard_only") is True}


def current_management_permissions() -> frozenset[str]:
    """Recheck the active Host grant once and return every permission it holds.

    Callers sweeping many permissions use this instead of one full session
    recheck per permission.
    """
    current_management_authorization(*MANAGEMENT_PERMISSIONS)
    granted = set(_AUTHENTICATED_CLAIMS.get()["permissions"])
    return frozenset(MANAGEMENT_PERMISSIONS) if "*" in granted else frozenset(granted)


def _actor_from_dashboard_claims(claims: dict[str, object]) -> str:
    # 记在单据和日志上的“当前是谁”：ERPNext 账号名（前缀照旧，人工确认的识别靠它）。
    return f"management:{claims['erpnext_user']}"


async def require_media_auth_from_request(
    *,
    request: Request,
    cred: HTTPAuthorizationCredentials | None,
    required_permissions: tuple[str, ...] = (),
) -> dict[str, object]:
    # 图片、附件可能是 <img> 直接开的，只带小饼干：认 ERPNext 会话。
    claims = await authenticate_management_request(request, cred)
    _reject_read_only_write(claims, is_read=request.method.upper() in _SAFE_MANAGEMENT_METHODS)
    if required_permissions:
        authorize_management_permissions(claims, *required_permissions)
    return claims


@router.post("/desktop-workspaces/resolve")
async def resolve_desktop_workspaces(
    body: DesktopWorkspaceLookupRequest,
    request: Request,
):
    if request.headers.get("X-BizHub-Desktop-Directory") != "1":
        raise HTTPException(status_code=404, detail="Not Found")
    if body.schema_version != "bizhub.desktop-account-lookup.v1":
        raise HTTPException(status_code=400, detail="账号目录请求版本不受支持")
    try:
        # 认人只问本企业 ERPNext 账号，和登录同一套规则（来历见目录服务模块说明）。
        erpnext_user = await find_erpnext_login_user(body.account_id)
        if erpnext_user is None:
            raise HTTPException(status_code=404, detail="未找到企业工作区")
        result = resolve_account_workspaces(
            erpnext_user,
            config_path=settings.desktop_workspace_directory_config_path,
        )
    except ValueError:
        raise HTTPException(status_code=400, detail="账号标识格式无效") from None
    except WorkspaceDirectoryConfigurationError as exc:
        raise HTTPException(status_code=503, detail="账号目录暂不可用") from exc
    if body.include_erpnext_user:
        # 认出的这个人自己的 ERPNext 账号名（输手机号、用户名时客户端拿它登 ERPNext）。
        return {**result, "erpnext_user": erpnext_user}
    return result


@router.post("/logout")
async def logout(request: Request):
    # 网页退出时先调这里再调 ERPNext 自带退出：这张 ERPNext 凭证在本进程立即作废，不等 60 秒。
    forget_erpnext_session(request.headers, request.cookies)
    return {"ok": True}


async def require_auth(
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Dependency: reject requests without a valid ERPNext identity."""
    claims = await authenticate_management_request(request, cred)
    operation_name = str(getattr(request.scope.get("endpoint"), "__name__", "") or "")
    _reject_read_only_write(claims, is_read=request.method.upper() in _SAFE_MANAGEMENT_METHODS
                            or operation_name in READ_ONLY_POST_OPERATIONS)
    token = _AUTHENTICATED_ACTOR.set(_actor_from_dashboard_claims(claims))
    claims_token = _AUTHENTICATED_CLAIMS.set(claims)
    request_token = _ACTIVE_REQUEST.set(request)
    verified_edit = _VERIFIED_EDIT.set(None)
    try:
        yield claims
    finally:
        _VERIFIED_EDIT.reset(verified_edit)
        _ACTIVE_REQUEST.reset(request_token)
        _AUTHENTICATED_ACTOR.reset(token)
        _AUTHENTICATED_CLAIMS.reset(claims_token)


@router.get("/me")
async def current_account(claims: dict[str, object] = Depends(require_auth)):
    """页面启动时问“我是谁、有哪些权限”（电脑网页和大屏共用），替掉以前登录回包里的账号资料。"""
    return {
        "account_name": str(claims.get("account_name") or ""),
        "roles": list(claims.get("roles") or []),
        "desk_role": claims.get("desk_role", ""),
        "permissions": list(claims.get("permissions") or []),
        "access_profile_version": MANAGEMENT_ACCESS_PROFILE_VERSION,
        "auth_source": "erpnext",
        "erpnext_site": settings.erpnext_site,
        "generic_runtime": bool(settings.generic_runtime),
        "read_only": claims.get("read_only") is True,
        "erpnext_user": str(claims["erpnext_user"]),
        # 本人能不能自己改密码，由后端核过“没挂接口钥匙、不是程序号和电视共用号”才为 true（见 self_password_change_allowed）。
        "self_password_change_allowed": claims.get("self_password_change_allowed") is True,
    }
