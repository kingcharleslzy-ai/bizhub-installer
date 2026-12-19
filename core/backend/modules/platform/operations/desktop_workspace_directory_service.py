"""Signed, data-free Desktop Workspace discovery for one configured instance.

谁属于这家企业，只问这家企业的 ERPNext 账号（``User``），按 ERPNext 登录本身认账号的同一套规则
（邮箱；系统设置开了才认手机号、用户名）。部署配置只放这家企业的 Workspace 描述和签名钥匙。

为什么（12-09 所有者：“通用登录登不进定制系统修过好几次了，要找到根本原因”）：8-26 起目录认的是
服务器配置里手抄的一份账号哈希名单，和 ERPNext 账号是两份名单。11-29 登录全换成 ERPNext 后名单没跟着
换，App 里输 ERPNext 邮箱就回“没找到企业”；回包里的 ERPNext 账号又写死成所有者一人来对上名单。
找企业和登录认同一份账号，才不会再“登录认得、目录不认得”。
"""

from __future__ import annotations

import base64
from datetime import datetime, timedelta, timezone
import ipaddress
import json
from pathlib import Path
import re
import unicodedata
from urllib.parse import urlsplit

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey


CONFIG_SCHEMA = "bizhub.desktop-workspace-directory-config.v1"
ENVELOPE_SCHEMA = "bizhub.desktop-connection-envelope.v1"
RESPONSE_SCHEMA = "bizhub.desktop-workspace-directory-response.v1"
MAX_CONFIG_BYTES = 64 * 1024
MAX_WORKSPACES = 8

_ACCOUNT_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._@+-]{2,127}$")
_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9._-]{2,63}$")
_VERSION_PATTERN = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")


class WorkspaceDirectoryConfigurationError(RuntimeError):
    """The deployment-owned directory configuration is missing or invalid."""


class WorkspaceDirectoryAccountsUnavailable(WorkspaceDirectoryConfigurationError):
    """ERPNext 账号查不了（连不上、程序钥匙没配或读不到账号）：是技术故障，不能当“没这个账号”。"""


def normalize_account_id(value: str) -> str:
    normalized = unicodedata.normalize("NFKC", str(value or "")).strip().lower()
    if not _ACCOUNT_ID_PATTERN.fullmatch(normalized):
        raise ValueError("desktop_account_id_invalid")
    return normalized


def _exact_keys(value: object, expected: set[str], code: str) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) != expected:
        raise WorkspaceDirectoryConfigurationError(code)
    return value


def _parse_utc_timestamp(value: object, code: str) -> datetime:
    if not isinstance(value, str) or not value.endswith("Z"):
        raise WorkspaceDirectoryConfigurationError(code)
    try:
        parsed = datetime.fromisoformat(value[:-1] + "+00:00")
    except ValueError as exc:
        raise WorkspaceDirectoryConfigurationError(code) from exc
    if parsed.tzinfo is None:
        raise WorkspaceDirectoryConfigurationError(code)
    return parsed.astimezone(timezone.utc)


def _exact_https_origin(value: object) -> str:
    if not isinstance(value, str) or len(value) > 300:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid")
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError as exc:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid") from exc
    host = parsed.hostname
    if (
        parsed.scheme != "https"
        or not host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
        or (port is not None and not (1 <= port <= 65535))
    ):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid")
    # 对齐桌面/手机客户端 parseExactOrigin（new URL(v).origin === v）：小写 ASCII/punycode、禁止默认 :443（#53）。
    try:
        ip = ipaddress.ip_address(host)
        canonical_host = f"[{ip.compressed}]" if ip.version == 6 else ip.compressed
    except ValueError:
        try:
            canonical_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid") from exc
        last_label = canonical_host.rstrip(".").rsplit(".", 1)[-1]
        if (
            not canonical_host
            or any(ord(ch) <= 0x20 or ch in ":/?#@[]\\%" for ch in canonical_host)
            or last_label.isdigit()
            or last_label.startswith("0x")
        ):
            raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid")
    canonical = f"https://{canonical_host}" if port in (None, 443) else f"https://{canonical_host}:{port}"
    if canonical != value:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origin_invalid")
    return value


def _application_url(value: object) -> str:
    if not isinstance(value, str) or len(value) > 500:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_application_url_invalid")
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_application_url_invalid")
    return value


def _load_config(config_path: str) -> dict[str, object]:
    path = Path(str(config_path or ""))
    if not path.is_absolute() or not path.is_file():
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_directory_not_configured")
    try:
        size = path.stat().st_size
        if size < 2 or size > MAX_CONFIG_BYTES:
            raise WorkspaceDirectoryConfigurationError("desktop_workspace_directory_config_size_invalid")
        value = json.loads(path.read_text(encoding="utf-8"))
    except WorkspaceDirectoryConfigurationError:
        raise
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise WorkspaceDirectoryConfigurationError(
            "desktop_workspace_directory_config_unreadable"
        ) from exc
    common = {
        "schema_version",
        "key_id",
        "key_valid_until",
        "private_key_path",
        "descriptor_ttl_seconds",
    }
    if not isinstance(value, dict) or set(value) not in (common | {"workspaces"}, common | {"accounts"}):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_directory_config_shape_invalid")
    return value


def _configured_workspaces(config: dict[str, object]) -> list[dict[str, object]]:
    """这家企业的 Workspace 描述（每个 ERPNext 账号都拿这一份）。

    老配置（8-26 起）没有 ``workspaces``，只有按账号哈希分的 ``accounts``；那份哈希名单已不再用来认人，
    只从里面取出 Workspace 描述（各账号必须是同一份，否则报配置错）。退出条件：正式机配置改写成
    ``workspaces`` 后删掉这一支。"""

    if "workspaces" in config:
        raw = config["workspaces"]
    else:
        accounts = config["accounts"]
        if not isinstance(accounts, dict) or not accounts:
            raise WorkspaceDirectoryConfigurationError("desktop_workspace_accounts_invalid")
        distinct = {_canonical_json(item) for item in accounts.values()}
        if len(distinct) != 1:
            raise WorkspaceDirectoryConfigurationError("desktop_workspace_legacy_accounts_not_uniform")
        raw = next(iter(accounts.values()))
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_WORKSPACES:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_list_invalid")
    workspaces = [_validate_workspace(item) for item in raw]
    if len({str(item["connection_id"]) for item in workspaces}) != len(workspaces):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_connection_duplicate")
    return workspaces


async def find_erpnext_login_user(account_id: str) -> str | None:
    """这个账号标识在本企业 ERPNext 里是哪个已启用账号；没有回 None。

    认法照 Frappe 登录自己找账号的 ``User.find_by_credentials``（frappe/core/doctype/user/user.py，
    version-16）：默认按邮箱；系统设置开了 ``allow_login_using_mobile_number`` 才认手机号，开了
    ``allow_login_using_user_name`` 才认用户名。只认已启用账号：停用的人不该再被领进企业。"""

    from .erpnext_client import ErpClient, LedgerError, LedgerUnavailable

    normalized = normalize_account_id(account_id)
    try:
        erp = ErpClient.from_settings()
        system = await erp.get("System Settings", "System Settings", live=True)
        conditions: list[list[str]] = [["email", "=", normalized]]
        if int(system.get("allow_login_using_mobile_number") or 0):
            conditions.append(["mobile_no", "=", normalized])
        if int(system.get("allow_login_using_user_name") or 0):
            conditions.append(["username", "=", normalized])
        rows = await erp.list(
            "User",
            fields=["name"],
            filters=[["enabled", "=", 1], ["name", "not in", ["Administrator", "Guest"]]],
            or_filters=conditions,
            order_by="creation asc",
            live=True,
        )
    except (LedgerError, LedgerUnavailable) as exc:
        raise WorkspaceDirectoryAccountsUnavailable("desktop_workspace_accounts_unavailable") from exc
    names = [str(row.get("name") or "").strip() for row in rows if isinstance(row, dict)]
    names = [name for name in names if name]
    return names[0] if names else None


def _validate_workspace(value: object) -> dict[str, object]:
    workspace = _exact_keys(
        value,
        {
            "allowed_origins",
            "application_url",
            "connection_id",
            "display_name",
            "profile_id",
            "shell_min_version",
        },
        "desktop_workspace_shape_invalid",
    )
    connection_id = str(workspace["connection_id"])
    profile_id = str(workspace["profile_id"])
    shell_min_version = str(workspace["shell_min_version"])
    display_name = str(workspace["display_name"])
    if not _ID_PATTERN.fullmatch(connection_id) or not _ID_PATTERN.fullmatch(profile_id):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_identity_invalid")
    if not _VERSION_PATTERN.fullmatch(shell_min_version):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_shell_version_invalid")
    if not display_name.strip() or len(display_name) > 100:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_display_name_invalid")
    origins_value = workspace["allowed_origins"]
    if not isinstance(origins_value, list) or not 1 <= len(origins_value) <= 8:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origins_invalid")
    origins = [_exact_https_origin(item) for item in origins_value]
    if len(set(origins)) != len(origins):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_origins_duplicate")
    application_url = _application_url(workspace["application_url"])
    if f"{urlsplit(application_url).scheme}://{urlsplit(application_url).netloc}" not in origins:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_application_origin_not_allowed")
    return {
        "allowed_origins": origins,
        "application_url": application_url,
        "connection_id": connection_id,
        "display_name": display_name.strip(),
        "profile_id": profile_id,
        "shell_min_version": shell_min_version,
    }


def _load_signing_key(path_value: object) -> Ed25519PrivateKey:
    path = Path(str(path_value or ""))
    if not path.is_absolute() or not path.is_file() or path.stat().st_size > 4096:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_signing_key_unavailable")
    try:
        key = serialization.load_pem_private_key(path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError) as exc:
        raise WorkspaceDirectoryConfigurationError(
            "desktop_workspace_signing_key_invalid"
        ) from exc
    if not isinstance(key, Ed25519PrivateKey):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_signing_key_invalid")
    return key


def _canonical_json(value: object) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")


def _signed_envelope(
    workspace: dict[str, object],
    *,
    key: Ed25519PrivateKey,
    key_id: str,
    expires_at: datetime,
) -> dict[str, object]:
    payload = {
        **workspace,
        "data_authority_mode": "cloud",
        "expires_at": expires_at.isoformat(timespec="seconds").replace("+00:00", "Z"),
        "runtime_mode": "cloud",
    }
    unsigned = {
        "schema_version": ENVELOPE_SCHEMA,
        "key_id": key_id,
        "payload": payload,
    }
    signature = base64.urlsafe_b64encode(key.sign(_canonical_json(unsigned))).decode("ascii").rstrip("=")
    return {**unsigned, "signature": signature}


def resolve_account_workspaces(
    erpnext_user: str,
    *,
    config_path: str,
    now: datetime | None = None,
) -> dict[str, object]:
    """给已在本企业 ERPNext 认出的账号签发 Workspace（认人见 ``find_erpnext_login_user``）。"""

    if not str(erpnext_user or "").strip():
        raise ValueError("desktop_account_id_invalid")
    config = _load_config(config_path)
    if config["schema_version"] != CONFIG_SCHEMA:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_directory_schema_invalid")
    key_id = str(config["key_id"])
    if not _ID_PATTERN.fullmatch(key_id):
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_signing_key_id_invalid")
    ttl = config["descriptor_ttl_seconds"]
    if not isinstance(ttl, int) or isinstance(ttl, bool) or not 60 <= ttl <= 3600:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_descriptor_ttl_invalid")
    key_valid_until = _parse_utc_timestamp(
        config["key_valid_until"],
        "desktop_workspace_signing_key_expiry_invalid",
    )
    workspaces = _configured_workspaces(config)
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    expires_at = current + timedelta(seconds=ttl)
    if expires_at >= key_valid_until:
        raise WorkspaceDirectoryConfigurationError("desktop_workspace_signing_key_near_expiry")
    key = _load_signing_key(config["private_key_path"])
    return {
        "schema_version": RESPONSE_SCHEMA,
        "workspaces": [
            _signed_envelope(item, key=key, key_id=key_id, expires_at=expires_at)
            for item in workspaces
        ],
    }
