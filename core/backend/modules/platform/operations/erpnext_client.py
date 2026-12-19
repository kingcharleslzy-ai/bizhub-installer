"""ERPNext 各业务共用的标准连接、错误分类和来源键。"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import random
import re
from urllib.parse import unquote, urlencode
import weakref
from collections.abc import AsyncGenerator, Callable
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, Mapping

import httpx


_SITE_WRITE_REVISIONS: dict[tuple[str, str], object] = {}
_TRANSIENT_STATUS = frozenset({408, 429})
_DOCUMENT_LABELS = {
    "Production Run": "生产轮次",
    "Processing Task": "加工任务",
    "Workstation": "工作站",
    "Stock Entry": "库存单",
    "Stock Reconciliation": "盘点单",
    "Delivery Note": "销售发货单",
    "Sales Order": "销售订单",
    "Sales Invoice": "销售单",  # 页面和报错都叫销售单；“发票”只指真增值税发票（所有者）
    "Purchase Receipt": "采购收货单",
    "Purchase Order": "采购订单",
    "Purchase Invoice": "采购应付单",
    "Payment Entry": "收付款单",
    "VAT Invoice": "增值税发票",
    "Comment": "单据理由",
    # 查账时常碰到的 ERPNext 自带单据（手机问答“查了什么”那一行用；通用说法，不含企业名词）。
    "Bin": "库存结存",
    "Item": "货品",
    "Item Group": "货品分组",
    "Warehouse": "仓库",
    "Stock Ledger Entry": "库存流水",
    "Batch": "批次",
    "Customer": "客户",
    "Supplier": "供应商",
    "ToDo": "待办",
    "Communication": "往来记录",
    "Subcontracting Order": "委外订单",
    "Subcontracting Receipt": "委外收货",
    "Shipment": "运单",
}


def document_label(doctype: str) -> str:
    """ERPNext 单据类型的中文说法；没登记的照原名。"""

    return _DOCUMENT_LABELS.get(doctype, doctype)
_NATIVE_DOCUMENT_WRITES = frozenset({
    "frappe.client.save", "frappe.client.submit", "frappe.client.cancel", "frappe.client.rename_doc",
})
_METHOD_WRITE_TARGETS = {
    "bizhub_erp.files": "附件分类",
    "bizhub_erp.sales_money": "销售单据",
    "bizhub_erp.procurement_money": "采购单据",
    "bizhub_erp.subcontracting": "委外单据",
    "bizhub_erp.ledger_apply": "批量单据",
}


class LedgerUnavailable(RuntimeError):
    """账本没配置或连不上：写不进去，调用方原样报出来，不当成功。

    读单按“外部账本暂时连不上”这一类等它恢复后自动接着办（和模型暂时出错同一套重试）。"""

    category = "external_ledger_unavailable"
    retryable = True


# 哪个助手在调 ERPNext：读单员工、总监各用自己的账号（11-26 第 4 件建的），没标的（值班台、页面）照旧用原来那把。
# “是哪个助手”由内核的当前助手标记给（读单处理一窗、总监跑读数工具时设）。
_AGENT_TOKENS = {
    "reader_agent": ("erpnext_reader_agent_api_token", "ERPNEXT_READER_AGENT_API_TOKEN", "读单"),
    "director_agent": ("erpnext_director_agent_api_token", "ERPNEXT_DIRECTOR_AGENT_API_TOKEN", "总监"),
}


class AgentLedgerKeyMissing(RuntimeError):
    """读单、总监的钥匙没配：照“账本暂时连不上”重试，但故意不是 ``LedgerUnavailable``——
    好几处把 ``LedgerUnavailable`` 当“这套部署没配 ERPNext、走老库”，钥匙没配绝不能被当成那种情况悄悄写老库。"""

    category = "external_ledger_unavailable"
    retryable = True


def _person_headers() -> dict[str, str] | None:
    """通用档案里替网页上的人办事时，这个人自己的 ERPNext 凭证；别的情况回 None（用程序钥匙）。

    为什么只在通用档案：安装器给通用站后端的程序钥匙只核对“这是谁”，读写账本一律 403（所有者 12-12 首日真机：
    要你办、早报、规则地图读不到，三处接口 500）；页面读写按本人权限走才是对的，不借服务身份、不提权，
    权限全由 ERPNext 判。企业站后端照旧用自己的服务账号，这里不改它。
    读单、总监、值班台等助手（标了当前助手的）各用各的钥匙，不借页面上那个人的。"""
    from backend.config import settings
    from backend.kernel.runtime.public import current_acting_agent

    if not settings.generic_runtime or current_acting_agent():
        return None
    from backend.routers.auth import current_person_erpnext_headers

    return current_person_erpnext_headers()


def erpnext_token(default: str | None = None) -> str:
    """当前助手的 ERPNext 钥匙。读单、总监的钥匙没配就报错，不退回去用值班台那把。

    没标助手时用 ``default``（销售应收另配了一把），不给就用原来那把。"""
    from backend.config import settings

    from backend.kernel.runtime.public import current_acting_agent

    identity = current_acting_agent()
    if identity not in _AGENT_TOKENS:
        return str(settings.erpnext_api_token if default is None else default).strip()
    field, env, label = _AGENT_TOKENS[identity]
    token = str(getattr(settings, field) or "").strip()
    if not token:
        raise AgentLedgerKeyMissing(f"ERPNext {label}账号的钥匙没配置：{env}")
    return token


class PrivateNoteOwnershipError(ValueError):
    pass


class LedgerError(RuntimeError):
    """它那边拒绝了这次写入（校验、权限、状态）：重试也一样，转人处理。"""

    category = "external_ledger_rejected"
    retryable = False

    def __init__(self, *args: object, status_code: int | None = None) -> None:
        super().__init__(*args)
        self.status_code = status_code


class LedgerCancellationPermissionDenied(LedgerError):
    """ERPNext returned 403 for an atomic batch that includes a cancellation."""


class LedgerBusinessRuleRejected(LedgerError):
    """扩展包业务规则拒绝写入（回话带单据、工序和原因），按业务待核转值班台，不当技术错误。"""

    risk_code = "owner_lifecycle_conflict"


class LedgerFutureNegative(LedgerError):
    """补记（倒填）的这一笔会让后面某个时点结存变负——后面已经有单子把货用掉了。按 ERPNext 原生报错认（报错里带
    “某日某时、被哪张单”），不是“等入库就好”，交值班台人工办（总管 11-18）；“现在就不够”的照旧是 ``LedgerStockShortage``。"""


class LedgerStockShortage(RuntimeError):
    """数量暂缺，走现有读单等待队列；入库唤醒，等待窗口到点（见 source_journal 的等库存规则）转值班台。

    故意不继承 ``LedgerUnavailable``（同 ``AgentLedgerKeyMissing``）：
    发货、采购、退货、贵金属、库存适配等多处业务写口会捕获 ``LedgerUnavailable`` 转成失败字典或业务错，
    导致读单共用预览入口误判成不可重试的 ``owner_preview_unclassified_error``（#4072）。
    独立继承 ``RuntimeError`` 后，缺货异常在所有共用/定制写口原样透传，保留
    ``category="external_inventory_shortage"``、``retryable=True`` 与 ``detail["inventory_keys"]`` 走等入库重试链。"""

    category = "external_inventory_shortage"
    retryable = True


_SHARED_HTTP: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str, str], tuple[httpx.AsyncClient, AsyncGenerator[None, None]]],
] = weakref.WeakKeyDictionary()


def _shared_http(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    """同一事件循环里同一站点共用一个连接池（每新建一个要装一遍证书，约 60 毫秒；连接也能复用）。

    池子跟着事件循环走：循环结束（``asyncio.run`` 收尾时的 ``shutdown_asyncgens``）就关掉它。不少入口每次调用
    新起一个循环（值班台工具服务、读单读来源等），以前循环结束池子没人关，对端关掉的连接一直挂成 CLOSE-WAIT，
    11-26 12:00 读单进程因此把文件数上限 1,024 用满。长期运行的主循环只在进程退出时关，照旧复用。"""

    pools = _SHARED_HTTP.setdefault(asyncio.get_running_loop(), {})
    key = (base_url, headers.get("Host", ""), headers["Authorization"])
    pool = pools.get(key)
    if pool is not None and not pool[0].is_closed:
        return pool[0]

    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120, trust_env=False)

    async def close_on_loop_shutdown():
        try:
            yield
        finally:
            current = pools.get(key)
            if current is not None and current[0] is client:
                del pools[key]
            await client.aclose()

    cleanup = close_on_loop_shutdown()
    # 在当前循环里推进到第一个 yield：循环由此登记这个异步生成器，收尾时会关它；强引用留在池表里直到那时。
    next(anext(cleanup).__await__(), None)
    pools[key] = (client, cleanup)
    return client


# 本人凭证（通用档案页面请求，见 ``ErpClient.from_settings``）的连接池：同一循环最多留这么多，最久没用的先关。
# 凭证在请求开头核过才会进来，但会话每次登录都换，不设上限池子会越攒越多；和程序钥匙的池子分开，互不挤占。
_PERSON_POOL_LIMIT = 16
_PERSON_HTTP: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, dict[tuple[str, ...], httpx.AsyncClient]] = (
    weakref.WeakKeyDictionary())


def _person_http(base_url: str, headers: dict[str, str]) -> httpx.AsyncClient:
    pools = _PERSON_HTTP.setdefault(asyncio.get_running_loop(), {})
    key = (base_url, *(f"{name}={headers[name]}" for name in sorted(headers)))
    client = pools.pop(key, None)
    if client is None or client.is_closed:
        while len(pools) >= _PERSON_POOL_LIMIT:
            stale = pools.pop(next(iter(pools)))
            asyncio.ensure_future(stale.aclose())
        client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=120, trust_env=False)
    pools[key] = client  # 最近用过的排到最后
    return client


_APPLY_PATH = "/api/method/bizhub_erp.ledger_apply.apply"
_APPLY_TIMEOUT_SECONDS = 600
# 网址里查询串超过这个长度就改用请求正文传条件（常见代理上限约 8KB，留出余量）。
_MAX_QUERY_CHARS = 4000


def clock_text(value: Any) -> str:
    """ERPNext 返回的时刻不补零（如 ``2:34:44``）：统一补成 ``HH:MM:SS``（有小数秒照留），拼日期解析和按字符串排先后都对。"""
    text = str(value or "").strip()
    if not text:
        return text
    main, dot, fraction = text.partition(".")
    parts = main.split(":")
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return text
    return ":".join(part.zfill(2) for part in parts) + (dot + fraction if dot else "")


def _clock_rows(rows: Any) -> Any:
    """读回的单据、列表行里的过账时刻统一补零（读 ERPNext 过账时刻只经这一处）。"""
    for row in rows if isinstance(rows, list) else [rows]:
        if isinstance(row, dict) and row.get("posting_time") is not None:
            row["posting_time"] = clock_text(row["posting_time"])
    return rows


# 同一个开关选全量历史站：库存账和主档都按它。
logger = logging.getLogger(__name__)


async def native_history_from(erp: ErpClient) -> str | None:
    """判站：全量历史站返回起点，确认没有这一栏或没设返回 None。

    读不到（没权限、超时、账本一时不通）上抛 ``LedgerUnavailable``，不当没设：当没设就会把全量站当老站，
    老库历史拼进库存页、跳过老来源重交核查（#2851）。读和写都用这一个判法。"""
    try:
        return await erp.native_history_from()
    except LedgerUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001 - 判站读不到一律停下报错
        raise LedgerUnavailable("库存设置“原生库存账起点”读不到，暂时分不清是不是全量历史站，请稍后重试") from exc


@asynccontextmanager
async def full_history_reader(*, strict=False):
    """Lend the configured client to a read on the full-history site."""
    try:
        erp = ErpClient.from_settings()
    except LedgerUnavailable:
        yield None
        return
    try:
        start = await erp.native_history_from() if strict else await native_history_from(erp)
        yield erp if start else None
    finally:
        await erp.close()


@asynccontextmanager
async def full_history_writer():
    """写入口判站（严格）：没配 ERPNext 的部署只有老库，借出 None；配了就必须读到开关，
    读不到（没权限、账本不通、值不是日期）一律上抛，不许把全量历史站当正式站去写老库。
    全量历史站借出客户端，正式站借出 None。"""
    try:
        erp = ErpClient.from_settings()
    except LedgerUnavailable:
        yield None
        return
    try:
        yield erp if await erp.native_history_from() else None
    finally:
        await erp.close()


async def read_numbered_todos(*, fields, filters, or_filters, order_by, live=False):
    try:
        ledger = ErpClient.from_settings()
        try:
            return await ledger.list("ToDo", fields=fields, filters=filters, or_filters=or_filters,
                                     order_by=order_by, live=live)
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable):
        return None


async def apply_numbered_todo_resolution(action):
    try:
        ledger = ErpClient.from_settings()
        try:
            await ledger.apply([action], preview=True)
            await ledger.apply([action])
        finally:
            await ledger.close()
    except (LedgerError, LedgerUnavailable) as exc:
        raise ValueError("待办未能更新，请刷新后核对") from exc


_NATIVE_HISTORY_FIELD = "bizhub_native_history_from"
_NATIVE_HISTORY_FIELD_PRESENT: dict[str, bool] = {}


class ErpClient:
    """它自带的标准接口（/api/resource、/api/method），按站点名发请求。

    只读范围里（网页查看请求、后台快照重算，见内核 ``read_request_scope``）列表、单张单和报表走进程内的
    账本只读副本（``erpnext_replica``），销售、采购共用；任何写入先让副本作废这一请求、下次读之前先跟上。"""

    def __init__(self, config: Any = None, client: httpx.AsyncClient | None = None, *,
                 base_url: str = "", site: str = "", token: str = ""):
        if config is None:
            config = SimpleNamespace(base_url=base_url, site=site, token=token)
        headers = {"Authorization": f"token {config.token}", "Accept": "application/json"}
        if config.site:
            headers["Host"] = config.site
        self._base_url = str(config.base_url)
        self._site = str(config.site or "")
        self._revision_key = (self._base_url.rstrip("/"), self._site)
        self._shared = client is None
        self._client = client or _shared_http(config.base_url, headers)
        # 只读副本按“谁在读”分开：本人凭证读到的只给同一凭证用，程序钥匙那份照旧共用（见 erpnext_replica）。
        self.replica_identity = ""

    @classmethod
    def from_settings(cls) -> ErpClient:
        from backend.config import settings

        base_url = str(settings.erpnext_base_url or "").strip().rstrip("/")
        site = str(settings.erpnext_site or "").strip()
        person = _person_headers() if base_url else None
        if person:
            return cls._for_person(base_url, site, person)
        token = erpnext_token()
        if not (base_url and token):
            raise LedgerUnavailable("ERPNext 账本没配置：ERPNEXT_BASE_URL／ERPNEXT_API_TOKEN")
        return cls(base_url=base_url, site=site, token=token)

    @classmethod
    def _for_person(cls, base_url: str, site: str, credential: dict[str, str]) -> ErpClient:
        headers = {"Accept": "application/json", **credential}
        if site:
            headers["Host"] = site
        client = cls(base_url=base_url, site=site, token="", client=_person_http(base_url, headers))
        client._shared = True  # 池子归 _person_http 管，调用方的 close() 不关它
        client.replica_identity = digest(credential, length=32)
        return client

    async def close(self) -> None:
        if not self._shared:
            await self._client.aclose()

    @property
    def site_identity(self) -> str:
        return digest({"url": self._base_url, "site": self._site})

    @property
    def write_revision(self) -> object | None:
        """本进程同站最近一次已结束、可能落账的写入。"""
        return _SITE_WRITE_REVISIONS.get(self._revision_key)

    async def _write(self, method: str, path: str, **kwargs: Any) -> Any:
        from .erpnext_replica import note_write

        note_write(self)
        changed = True
        try:
            response = await self._send(method, path, **kwargs)
            if path == _APPLY_PATH and isinstance(response, dict):
                message = response.get("message")
                if isinstance(message, dict) and message.get("status") in ("preview", "already_done"):
                    changed = False
            return response
        except (LedgerError, LedgerStockShortage):
            changed = False  # 服务明确拒收，事务未提交。
            raise
        finally:
            if changed:
                # 成功、超时或取消等待都可能已落账。其他处理在写入期间读到的旧值从这里起失效。
                _SITE_WRITE_REVISIONS[self._revision_key] = object()
                note_write(self)

    async def _read(self, method: str, path: str, **kwargs: Any) -> Any:
        """只读的请求：握着写锁时同一把锁里一模一样的读只问一次（见 ``database.write_lock_read_memo``），交出去的是副本；
        没握锁照常直接问。出错不记，下次照常再问。"""

        from copy import deepcopy

        from backend.database import write_lock_read_memo

        lock_reads = write_lock_read_memo()
        if lock_reads is None:
            return await self._send(method, path, **kwargs)
        revision = self.write_revision
        cached = lock_reads.get(self._revision_key)
        if cached is None or cached[0] is not revision:
            lock_reads[self._revision_key] = cached = (revision, {})
        memo = cached[1]
        # 同站不同服务账号不可共用事务内读缓存。
        identity = digest({"auth": self._client.headers.get("Authorization", ""),
                           "cookie": self._client.headers.get("Cookie", "")}, length=64)
        key = json.dumps([identity, method, path, kwargs.get("params"), kwargs.get("json")],
                         sort_keys=True, ensure_ascii=False, default=str)
        if key not in memo:
            memo[key] = await self._send(method, path, **kwargs)
        return deepcopy(memo[key])

    async def _send(self, method: str, path: str, *, write_target: str = "", binary: bool = False, **kwargs: Any) -> Any:
        from backend.database import note_external_call_in_write_lock

        unavailable = f"{write_target}暂时写不进 ERPNext" if write_target else "ERPNext 账本暂时不可用"
        note_external_call_in_write_lock("erpnext", f"{method} {path}")
        try:
            response = await self._client.request(method, path, **kwargs)
        except httpx.HTTPError as exc:
            # 读超时等异常本身常不带文字：写明是哪类错误、哪个请求，免得只看到一句空的“连不上”。
            raise LedgerUnavailable(f"{unavailable}：{type(exc).__name__}（{method} {path}）{exc}") from exc
        if response.status_code >= 400:
            try:
                error_type = response.json().get('exc_type')
            except ValueError:
                error_type = None
            if error_type in {'NegativeStockError', 'InsufficientStockError', 'BatchNegativeStockError'}:
                raise _stock_refusal(response)
            if response.status_code == 417 and error_type == "BusinessRuleRejected":
                raise LedgerBusinessRuleRejected(_server_message(response))
        if response.status_code >= 500 or response.status_code in _TRANSIENT_STATUS:
            # 网关错误、它在重启、请求太多：算暂时连不上，等它好了自动重来。504 时它可能其实已办完——
            # 重来时先读它那边的现状、按来源键认回，不会记两次。
            raise LedgerUnavailable(f"{unavailable}：{method} {path} → {response.status_code}{_server_failure(response)}")
        if response.status_code >= 400:
            try:
                error_type = response.json().get('exc_type')
            except ValueError:
                error_type = None
            if error_type in {'NegativeStockError', 'InsufficientStockError'}:
                raise _stock_refusal(response)
            raise LedgerError(f"{method} {path} → {response.status_code}：{_server_message(response)}",
                              status_code=response.status_code)
        if binary:
            return response.content
        return response.json() if response.content else {}

    @staticmethod
    def _list_params(fields: list[str], filters: list | None, or_filters: list | None, order_by: str | None) -> dict[str, str]:
        params = {"fields": json.dumps(fields), "limit_page_length": "0"}
        if filters:
            params["filters"] = json.dumps(filters)
        if or_filters:
            params["or_filters"] = json.dumps(or_filters)
        if order_by:
            params["order_by"] = order_by
        return params

    async def list(self, doctype: str, *, fields: list[str], filters: list | None = None,
                   or_filters: list | None = None, order_by: str | None = None,
                   live: bool = False, parent: str | None = None,
                   limit_page_length: int | None = None) -> list[dict[str, Any]]:
        from .erpnext_replica import read_list

        if parent:
            # Frappe checks child-list permissions against the parent DocType.
            rows = await self.read_method(
                "frappe.client.get_list", doctype=doctype, parent=parent, fields=fields,
                filters=filters, or_filters=or_filters, order_by=order_by, limit_page_length=limit_page_length or 0,
            )
            if not isinstance(rows, list):
                raise LedgerUnavailable(f"账本返回不完整：{parent}.{doctype} 子表")
            return _clock_rows(rows)
        params = self._list_params(fields, filters, or_filters, order_by)
        if limit_page_length is not None:
            params["limit_page_length"] = str(limit_page_length)
        # 实时列表直接带筛选批量读，省掉在前面查副本的修改水位。
        cached = None if live else await read_list(self, doctype, params, lambda query: self._list_direct(doctype, query))
        return cached if cached is not None else await self._list_direct(doctype, params)

    async def list_pages(self, doctype: str, *, fields: list[str], filters: list, order_by: str,
                         or_filters: list | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        """需读齐筛选结果的实时队列，按稳定顺序翻页；指定上限时只取所需条数。"""
        if "name " not in order_by:
            order_by += ", name asc"
        params = self._list_params(fields, filters, or_filters, order_by)
        rows = []
        while True:
            size = min(200, limit - len(rows)) if limit else 200
            params.update(limit_start=str(len(rows)), limit_page_length=str(size))
            page = await self._list_direct(doctype, params)
            rows.extend(page)
            if len(page) < size or (limit and len(rows) >= limit):
                return rows

    async def latest_modification(self, doctype: str) -> str | None:
        rows = await self._list_direct(doctype, {"fields": '["modified"]', "order_by": "modified desc",
                                                 "limit_page_length": "1"})
        return str(rows[0]["modified"]) if rows else None

    async def read_index(self, doctype: str, *, fields: list[str], filters: list | None = None,
                         key: Any, name: str) -> dict[Any, list[dict[str, Any]]] | None:
        """只读范围里：这个查询的结果按 ``key`` 分好组（只读，不许改）；不在只读范围返回 None，调用方照旧逐个问。"""
        from .erpnext_replica import read_index

        params = self._list_params(fields, filters, None, None)
        return await read_index(self, doctype, params, lambda: self._list_direct(doctype, params), key, name)

    async def _list_direct(self, doctype: str, params: dict[str, str]) -> list[dict[str, Any]]:
        if len(urlencode(params)) > _MAX_QUERY_CHARS:
            # 条件里带一长串号码时网址会超出代理上限（414）：改用 ERPNext 自带的列表查询，条件放进请求正文。
            payload = await self._read("POST", "/api/method/frappe.client.get_list", json={"doctype": doctype, **params})
            rows = payload.get("message") if isinstance(payload, dict) else None
            if not isinstance(rows, list):
                raise LedgerUnavailable(f"账本返回不完整：{doctype} 列表")
            return _clock_rows(rows)
        payload = await self._read("GET", f"/api/resource/{doctype}", params=params)
        if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
            # 成功却缺内容（如中间代理回了空正文）当失败，不当成“没有这张单”。
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 列表")
        return _clock_rows(payload["data"])

    async def get(self, doctype: str, name: str, *, live: bool = False) -> dict[str, Any]:
        from .erpnext_replica import read_doc

        async def load() -> dict[str, Any]:
            payload = await self._read("GET", f"/api/resource/{doctype}/{name}")
            if not isinstance(payload, dict) or not isinstance(payload.get('data'), dict):
                raise LedgerUnavailable(f'账本返回不完整：{doctype} 单据')
            return _clock_rows(payload['data'])

        if live or name == doctype:
            # 单例（销售设置、库存设置这类，单号就是类型名）没有表，只读副本按列表问改动会报错（#2834 上线 500）：
            # 一律直接问账本，不走副本。
            return await load()
        cached = await read_doc(self, doctype, name, load)
        return cached if cached is not None else await load()

    async def _todo_recipient(self, *, user="", roles=()):
        # 与账本 active_role_recipients 一样只取启用的账号。不能把空角色交给账本，
        # 它会在找不到人时退成不分派，通用值班账号就领不到。
        filters = [["enabled", "=", 1], ["name", "not in", ["Administrator", "Guest"]]]
        if user:
            filters.append(["name", "=", user])
        elif roles:
            filters.append(["Has Role", "role", "in", list(roles)])
        else:
            raise LedgerError("待办没有指定经办人或角色")
        rows = await self.read_method("frappe.client.get_list", doctype="User", fields=["name"],
                                      filters=filters, order_by="name asc", limit_page_length=1)
        if not rows or not rows[0].get("name"):
            raise LedgerError("待办没有可用的经办人，请核对账号和角色")
        return rows[0]["name"]

    @staticmethod
    def _todo_key(key, scope=None):
        # 兼容短编号（范围:对象）和含冒号的业务对象，不按说明猜编号。
        if (not isinstance(key, str) or len(key) > 140 or key.strip() != key
                or not re.fullmatch(r"[\w-]+:[^:\s].*", key) or key.endswith(":")
                or (scope is not None and key.partition(":")[0] != scope)):
            raise LedgerError("待办须有可追溯的范围和业务编号")

    async def _todo_doc(self, doc, *, existing=False):
        from backend.config import settings

        if doc.get("status") in ("Closed", "Cancelled"):
            return doc
        self._todo_key(doc.get("bizhub_todo_key"))
        # 分类只由账本 tag_todo 按编号和企业登记打，避免预填 _user_tags 跳过原生标签关联。
        # 已有分类只随整单保存，不许调用方用新建或清空标签覆盖它。
        if "_user_tags" in doc and (not existing or sum(
                tag.strip() in ("异常", "关注", "待审") for tag in str(doc["_user_tags"] or "").split(",")) != 1):
            raise LedgerError("待办分类由账本按编号统一登记")
        user = str(doc.get("allocated_to") or "").strip()
        if not user:
            user = settings.erpnext_duty_task_user.strip()
        role = settings.erpnext_duty_desk_role.strip()
        recipient = await self._todo_recipient(user=user, roles=[role] if role else [])
        return {**doc, "allocated_to": recipient}

    async def _todo_actions(self, actions):
        prepared, checked = [], set()
        for action in actions:
            op = action.get("op")
            if op == "remind":
                raise LedgerError("未编号提醒不能新建待办，请使用编号待办入口")
            if action.get("doctype") == "ToDo" and op in ("master_insert", "submit", "ensure"):
                action = {**action, "doc": await self._todo_doc(action["doc"])}
            if op == "sync_todos":
                for item in action.get("items") or ():
                    if item.get("status", "Open") != "Open":
                        continue
                    self._todo_key(item.get("key"), action.get("scope"))
                    roles = action.get("roles", action.get("role"))
                    if isinstance(roles, str):
                        roles = [roles]
                    if not roles or any(not isinstance(role, str) or not role.strip() for role in roles):
                        raise LedgerError("待办须指定有效的经办角色")
                    group = tuple(sorted(set(roles)))
                    if group not in checked:
                        await self._todo_recipient(roles=group)
                        checked.add(group)
            prepared.append(action)
        return prepared

    async def insert(self, doctype: str, doc: Mapping[str, Any]) -> dict[str, Any]:
        if doctype == "ToDo":
            doc = await self._todo_doc(doc)
        return (await self._write("POST", f"/api/resource/{doctype}", json=dict(doc),
                                 write_target=_DOCUMENT_LABELS.get(doctype, doctype)))["data"]

    async def update(self, doctype: str, name: str, values: Mapping[str, Any]) -> None:
        if doctype == "ToDo" and (values.get("status") == "Open" or
                                  {"allocated_to", "bizhub_todo_key", "_user_tags"} & values.keys()):
            current = await self.get(doctype, name, live=True)
            # 未提交标签时由原生保存事件按编号打标，旧单的空标签不是本次主动清空。
            current.pop("_user_tags", None)
            checked = await self._todo_doc({**current, **values}, existing=True)
            if checked.get("status") == "Open":
                values = {**values, "allocated_to": checked["allocated_to"]}
        await self._write("PUT", f"/api/resource/{doctype}/{name}", json=dict(values),
                         write_target=_DOCUMENT_LABELS.get(doctype, doctype))

    async def delete(self, doctype: str, name: str) -> None:
        await self._write("DELETE", f"/api/resource/{doctype}/{name}",
                         write_target=_DOCUMENT_LABELS.get(doctype, doctype))

    async def read_method(self, method: str, **kwargs: Any) -> Any:
        """只读地调一个白名单方法：直接问账本，不走只读副本，也不当写入（不作废副本）。"""
        return (await self._read("POST", f"/api/method/{method}", json=kwargs)).get("message")

    async def read_method_get(self, method: str, **params: Any) -> Any:
        """只读地用 GET 调一个白名单方法。带浏览器会话（sid）转问时用它：ERPNext 只核写入类请求的防伪令牌。"""
        return (await self._read("GET", f"/api/method/{method}", params=params or None)).get("message")

    async def lookup_legacy_reference(self, **identity: Any) -> list[dict[str, Any]]:
        """Read the full-migration site's permission-checked native document targets."""
        result = await self.read_method("bizhub_erp.legacy_refs.lookup", **identity)
        if not isinstance(result, dict) or not isinstance(result.get("targets"), list):
            raise LedgerUnavailable("老编号查单没有返回正式单据引用")
        return result["targets"]

    async def doctype_meta(self, doctype: str) -> dict[str, Any]:
        """读单据类型的字段定义（只读，桌面用户可用的那个口，不要求文档类型的读权限）。"""
        return (await self.doctype_meta_bundle(doctype))[0]

    async def doctype_meta_bundle(self, doctype: str) -> list[dict[str, Any]]:
        """单据类型和它各明细表的字段定义（Frappe ``getdoctype`` 原样带回的那一组），本单据排第一。"""
        payload = await self._read("GET", "/api/method/frappe.desk.form.load.getdoctype", params={"doctype": doctype})
        docs = payload.get("docs") if isinstance(payload, dict) else None
        meta = next((doc for doc in docs or [] if isinstance(doc, dict) and doc.get("name") == doctype), None)
        if not isinstance(meta, dict) or not isinstance(meta.get("fields"), list):
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 字段定义")
        return [meta, *(doc for doc in docs if isinstance(doc, dict) and doc is not meta)]

    async def native_history_from(self, *, refresh_field: bool = False) -> Any:
        """直读库存设置并上抛读错。get_single_value 会把空日期时间读成零日期。"""
        from datetime import datetime

        doctype = "Stock Settings"
        key = self.site_identity
        # 只长记“有这一栏”：同一地址换上全量站后，先前记下的“没有”不能一直沿用（#2851）。
        if refresh_field or not _NATIVE_HISTORY_FIELD_PRESENT.get(key):
            meta = await self.doctype_meta(doctype)
            if not any(field.get("fieldname") == _NATIVE_HISTORY_FIELD for field in meta["fields"]):
                return None
            _NATIVE_HISTORY_FIELD_PRESENT[key] = True
        value = await self.read_method(
            "frappe.client.get_single_value", doctype=doctype, field=_NATIVE_HISTORY_FIELD,
        )
        if value is None or value == "":
            return None
        date_text = str(value)
        if date_text.startswith("0000-00-00"):
            # 用可解析的早年日期校验零日期后面可能附带的时间。
            date_text = "0001-01-01" + date_text[10:]
        try:
            parsed = datetime.fromisoformat(date_text)
        except ValueError as exc:
            raise LedgerUnavailable("库存设置“原生库存账起点”读出的值不是日期") from exc
        return None if parsed.year < 1900 else value

    async def document_comments(self, doctype: str, name: str) -> list[str]:
        """Use the native document timeline and its permissions to read comments.

        返回人在时间线上看到的字：时间线按 markdown 排好返回 HTML，这里去掉排版标签（换行标签当换行）再还原转义字符；
        共用写口存评论时已把 markdown 格式字符转义，所以写进去的原文和这里读回的一致。"""
        import re
        from html import unescape

        payload = await self._read("GET", "/api/method/frappe.desk.form.load.get_docinfo",
                                   params={"doctype": doctype, "name": name})
        comments = ((payload or {}).get("docinfo") or {}).get("comments")
        if not isinstance(comments, list):
            raise LedgerUnavailable(f"账本返回不完整：{doctype} 单据时间线")
        return [unescape(re.sub(r"<[^>]+>", "", re.sub(r"<br\s*/?>", "\n", str(row.get("content") or "")))).strip()
                for row in comments]

    async def _call_method(self, method: str, kwargs: dict[str, Any], *, preview: bool = False) -> Any:
        if method == "bizhub_erp.ledger_apply.apply":
            body = json.loads(kwargs["payload"])
            body["actions"] = await self._todo_actions(body["actions"])
            kwargs = {**kwargs, "payload": json.dumps(body, ensure_ascii=False, default=str)}
        if method in ("frappe.client.insert", "frappe.client.save", "frappe.client.submit"):
            doc = kwargs.get("doc")
            if isinstance(doc, str):
                doc = json.loads(doc)
            if isinstance(doc, Mapping) and doc.get("doctype") == "ToDo":
                existing = method != "frappe.client.insert" and bool(doc.get("name")) and not doc.get("__islocal")
                kwargs = {**kwargs, "doc": await self._todo_doc(doc, existing=existing)}
        read_only = preview or method == "bizhub_erp.procurement_money.purchase_receipt_candidates"
        target = "" if read_only else _METHOD_WRITE_TARGETS.get(method.rpartition(".")[0], "")
        if method in _NATIVE_DOCUMENT_WRITES:
            doc = kwargs.get("doc")
            doctype = kwargs.get("doctype") or (doc.get("doctype", "") if isinstance(doc, Mapping) else "")
            target = _DOCUMENT_LABELS.get(doctype, doctype)
        send = self._send if read_only else self._write
        return (await send("POST", f"/api/method/{method}", json=kwargs, write_target=target)).get("message")

    async def call(self, method: str, *, live: bool = False, **kwargs: Any) -> Any:
        from .erpnext_replica import READ_METHODS, read_report

        if method in READ_METHODS:  # 报表、批号余量这类只读方法：只读范围里走副本，不当写入
            async def read() -> Any:
                return (await self._read("POST", f"/api/method/{method}", json=kwargs)).get("message")

            cached = None if live else await read_report(self, method, kwargs, read)
            return cached if cached is not None else await read()
        return await self._call_method(method, kwargs)

    async def cancel(self, doctype: str, name: str) -> None:
        await self.call("frappe.client.cancel", doctype=doctype, name=name)

    async def submit(self, doctype: str, name: str) -> None:
        """提交一张草稿（Frappe 自带 ``frappe.client.submit``，带上它现在的样子，原生照常核“是不是最新”）。"""
        await self.call("frappe.client.submit", doc=await self.get(doctype, name))

    async def save(self, doc: Mapping[str, Any]) -> None:
        """原生保存（``frappe.client.save``）：已提交的单只改“提交后可改”的栏（如增值税发票的分配行）。"""
        await self.call("frappe.client.save", doc=dict(doc))

    async def private_note_state(self, key: str, title: str, change=None) -> dict:
        def change_dict(state):
            change(state)
            return state, True

        return await self._private_note(key, title, dict, change_dict if change is not None else None)

    async def private_note_list(self, key: str, title: str, change=None):
        """List edits return their result and whether the snapshot needs saving."""
        return await self._private_note(key, title, list, change)

    async def _private_note(self, key, title, state_type, change):
        """读取私有 Note；修改按原生版本保存，竞争时对最新内容重算。"""
        from backend.kernel.runtime.public import is_preview_only

        owner = await self.read_method_get("frappe.auth.get_logged_user")
        filters = [["bizhub_source_key", "=", key]]
        if state_type is list:
            filters.extend([["owner", "=", owner], ["public", "=", 0]])

        async def read():
            rows = await self.list("Note", fields=["name"], filters=filters, live=True)
            if not rows:
                return {"doctype": "Note", "title": title, "public": 0, "bizhub_source_key": key}
            doc = await self.get("Note", rows[0]["name"], live=True)
            if len(rows) != 1 or doc["public"] or doc["owner"] != owner or doc["bizhub_source_key"] != key:
                raise PrivateNoteOwnershipError("私有笔记来源或所有者不一致")
            return doc

        doc = await read()
        for attempt in range(4):
            state = json.loads(base64.b64decode(doc["content"], validate=True)) if "name" in doc else state_type()
            if not isinstance(state, state_type):
                raise ValueError("私有笔记内容格式不正确")
            if change is None:
                return state
            result, changed = change(state)
            if not changed:
                return result
            encoded = base64.b64encode(json.dumps(state, ensure_ascii=False, sort_keys=state_type is dict,
                                                  separators=(",", ":"), allow_nan=state_type is list).encode()).decode()
            if doc.get("content") == encoded or is_preview_only() or ("name" not in doc and not state):
                return result
            doc["content"] = encoded
            try:
                if "name" in doc:
                    await self.save(doc)
                else:
                    await self.insert("Note", doc)
                return result
            except LedgerError:
                if attempt == 3:
                    raise
                await asyncio.sleep(random.uniform(0.01, 0.03) * 2**attempt)
                fresh = await read()
                if fresh.get("modified") == doc.get("modified"):
                    raise
                doc = fresh

    async def read_file_bundle(self, names):
        """Download named Files through Frappe's permission-checked, in-memory ZIP response."""
        return await self._send("GET", "/api/method/frappe.core.api.file.zip_files", binary=True,
                                params={"files": json.dumps(names)})

    async def read_private_file(self, file_url: str) -> bytes | None:
        """只读：按 ERPNext 自带的私有文件下载口（``/private/files/…``，照附件所挂单据的读权限放行）取一份私有附件的内容，
        不落盘；文件不在返回 None。用来核原件指纹。"""
        from urllib.parse import quote

        from backend.database import note_external_call_in_write_lock

        if not isinstance(file_url, str) or not file_url.startswith("/private/files/"):
            raise ValueError(f"不是私有附件地址：{file_url}")
        path = quote(file_url, safe="/")
        note_external_call_in_write_lock("erpnext", f"GET {path}")
        try:
            response = await self._client.get(path, headers={"Accept": "*/*"})
        except httpx.HTTPError as exc:
            raise LedgerUnavailable(f"ERPNext 账本暂时不可用：{type(exc).__name__}（GET {path}）{exc}") from exc
        if response.status_code == 404:
            return None
        if response.status_code >= 500 or response.status_code in _TRANSIENT_STATUS:
            raise LedgerUnavailable(f"ERPNext 账本暂时不可用：GET {path} → {response.status_code}")
        if response.status_code >= 400:
            raise LedgerError(f"GET {path} → {response.status_code}", status_code=response.status_code)
        return response.content

    async def upload_private_file(self, doctype: str, name: str, file_name: str, content: bytes, *,
                                  classify: bool = True) -> str | None:
        from .erpnext_attachments import classify_document_attachments

        response = await self._write(
            "POST", "/api/method/upload_file", data={"doctype": doctype, "docname": name, "is_private": "1"},
            files={"file": (file_name, content)}, write_target=f"{_DOCUMENT_LABELS.get(doctype, doctype)}的原图")
        if classify:
            await classify_document_attachments(self, {doctype: {name}})
        uploaded = response.get("message") if isinstance(response, dict) else None
        return uploaded.get("name") if isinstance(uploaded, dict) else None

    async def apply_production(self, actions: list[dict[str, Any]], *, preview: bool = False,
                               cancellations=()) -> dict[str, Any]:
        """Apply the Owners' production plan through Frappe's document APIs."""
        from .erpnext_attachments import (PRODUCTION_DOCUMENTS, acting_message_ids, attach_production_sources,
                                          link_source_messages, message_ids, production_sources, source_texts)

        result = {"status": "already_done", "created": {}, "inserted": [], "set": [], "linked": [], "cancelled": []}
        sourced: list[tuple[str, str, list[int]]] = []
        remaining = [action for action in actions if action["doctype"] not in PRODUCTION_DOCUMENTS]
        # 生产单据的“note”由下面记成更正理由评论；别的单据（如批次）改值带 note 时同样在时间线记一句，
        # 更正入口按这句认“已经改过”。
        masters = [part for action in remaining for part in (
            (action, {"op": "comment", "doctype": action["doctype"], "name": action["name"], "note": action["note"]})
            if action["op"] == "set" and action.get("note") else (action,))]

        async def ledger_batch(batch):
            if batch:
                response = await self.apply(batch, preview=preview)
                if response["status"] != "already_done":
                    result["status"] = response["status"]
                result["created"].update(response.get("created", {}))
                result["set"].extend(response.get("set", ()))
                result["cancelled"].extend(response.get("cancelled", ()))

        await ledger_batch(masters)
        for action in actions:
            doctype = action["doctype"]
            if doctype not in PRODUCTION_DOCUMENTS:
                continue
            # Preserve the old request's wire representation for dates and exact numeric values.
            patch = json.loads(json.dumps(action.get("values", {}), default=str))
            if action["op"] == "ensure":
                values = json.loads(json.dumps(action["doc"], default=str))
                key = values["bizhub_source_key"]
                ref = action.get("ref") or key
                current = await self.production_by_source(doctype, key)
                if current is None:
                    current = {"doctype": doctype, **values}
                    result["status"] = "preview" if preview else "applied"
                    if not preview:
                        current = await self.insert(doctype, current)
                    result["inserted"].append(current.get("name") or key)
            elif action["op"] == "set":
                ref = action.get("ref")
                current = await self.get(doctype, action["name"])
                key = current["bizhub_source_key"]
                if action.get("bizhub_source_key", key) != key:
                    raise LedgerError("生产单号与来源键不一致，请重新预览")
            else:
                raise LedgerError("无效的生产写入动作")
            name = current.get("name")
            updated = _production_patch(current, patch)
            pending = updated != current
            if pending:
                if int(current.get("docstatus") or 0) != 0:
                    raise LedgerError("生产单已提交或作废，请重新预览")
                expected = action.get("expected_modified")
                if expected and current["modified"] != expected:
                    raise LedgerError("这张生产单已变化，请重新预览")
            if ref:
                result["created"][ref] = name or key
            if pending:
                if not preview:
                    await self.save(updated)
                result["set"].append(name)
                result["status"] = "preview" if preview else "applied"
            # Save first. A replay can fill missing evidence even when the source stage is already present.
            if name and int(current.get("docstatus") or 0) != 2:
                attached = await attach_production_sources(
                    self, updated, sources=action.get("sources", ()), preview=preview,
                )
                note = action.get("note") or (action.get("doc") or patch).get("remarks")
                commented = await self.production_reason(doctype, name, note, preview=preview)
                if attached or commented:
                    result["linked"].append(name)
                    result["status"] = "preview" if preview else "applied"
                numbers = message_ids(source_texts(key, action.get("sources") or production_sources(updated)))
                numbers += [number for number in acting_message_ids() if number not in numbers]
                if numbers:
                    sourced.append((name, doctype, numbers))

        for action in cancellations:
            name = action.get("name") or result["created"].get(action["ref"])
            if action.get("ref") and name in (None, action["ref"]):
                current = await self.production_by_source("Production Run", action["ref"])
            else:
                current = await self.get("Production Run", name)
            if current is None and preview:
                result["status"] = "preview"
                continue
            if current is None or current.get("status") != "计划":
                raise LedgerError("计划已变化，请重新预览")
            name = current["name"]
            status = int(current["docstatus"])
            reason = action["reason"]
            if status == 2:
                continue
            if status == 0 and action.get("modified") and current["modified"] != action["modified"]:
                raise LedgerError("计划已变化，请重新预览")
            if status == 1 and current.get("remarks") != reason:
                raise LedgerError("计划已变化，请重新预览")
            if not preview:
                if status == 0:
                    await self.call("frappe.client.submit", doc={**current, "remarks": reason})
                await self.production_reason("Production Run", name, reason, preview=False)
                await self.cancel("Production Run", name)
            result["cancelled"].append(name)
            result["status"] = "preview" if preview else "applied"
        if sourced and not preview:
            # 生产单（炉次、加工任务）同样挂回来源消息。
            await link_source_messages(sourced, {name: name for name, _doctype, _numbers in sourced})
        return result

    async def production_by_source(self, doctype: str, key: str) -> dict[str, Any] | None:
        if not key.strip():
            raise LedgerError("要建的生产单必须带来源键")
        matches = await self.list(doctype, fields=["name"], filters=[["bizhub_source_key", "=", key]])
        return await self.get(doctype, matches[0]["name"]) if matches else None

    async def production_reason(self, doctype: str, name: str, note: str | None, *, preview: bool) -> bool:
        note = (note or "").strip()
        if not note or note in await self.document_comments(doctype, name):
            return False
        if not preview:
            from html import escape

            await self.insert("Comment", {"reference_doctype": doctype, "reference_name": name,
                                          "comment_type": "Comment", "content": escape(note, quote=False)})
        return True

    async def run_doc_method(self, doc: Mapping[str, Any], method: str,
                             args: Any = None) -> tuple[dict[str, Any], Any]:
        """单据自带的白名单方法（Frappe 自带 ``run_doc_method``，表单上的按钮走的就是它，如付款对账的“取未挂”“分配”“对账”）：
        返回（方法跑完后的单据, 方法的返回值）。"""
        body: dict[str, Any] = {"method": method, "docs": json.dumps(dict(doc), ensure_ascii=False, default=str)}
        if args is not None:
            body["args"] = json.dumps(args, ensure_ascii=False, default=str)
        doctype = doc.get("doctype", "")
        payload = await self._write("POST", "/api/method/run_doc_method", json=body,
                                   write_target=_DOCUMENT_LABELS.get(doctype, doctype))
        docs = payload.get("docs") if isinstance(payload, dict) else None
        return (dict(docs[0]) if docs else dict(doc)), (payload or {}).get("message")

    @classmethod
    async def apply_configured(cls, actions: list[dict[str, Any]]) -> dict[str, Any]:
        """Run a deferred batch through the same configured write-account entry."""
        client = cls.from_settings()
        try:
            return await client.apply(actions)
        finally:
            await client.close()

    async def apply(self, actions: list[dict[str, Any]], *, preview: bool = False,
                    files: dict[str, Any] | None = None) -> dict[str, Any]:
        """一次请求在它里面把一串动作做完（扩展包的白名单方法 ``bizhub_erp.ledger_apply.apply``）：要么全成、要么全不成；
        同样的请求重放认作“已办过”；``preview`` 只算不存。

        真写时每张新提交的单随同一个请求带上它的来源原图（``erpnext_attachments`` 按来源键找），扩展包在同一事务里
        建成私有附件；``files`` 是补挂附件（``attach`` 动作）用的现成文件。"""

        from .erpnext_attachments import (classify_document_attachments, finish_source_attachments, link_source_messages,
                                          source_message_documents, with_source_attachments, with_source_messages,
                                          without_declared_sources)

        from backend.config import settings
        if settings.generic_runtime and not preview:
            from backend.routers.auth import has_verified_edit
            # 本人用自己的凭证给自己看得到的编号待办结案、转关注（工作台卡片先预览再带指纹执行）：只改待办状态，
            # 不碰单据和钱，ERPNext 照本人权限核（扩展包 _resolve_todo 要求本人读得到这件待办），不当批量写账拦。
            own_todo_decision = bool(self.replica_identity) and bool(actions) and all(
                action.get("op") == "resolve_todo" for action in actions)
            if not (has_verified_edit() or own_todo_decision):
                raise LedgerError("通用预览没有本人确认及可核实的提交回执，禁止批量写账", status_code=403)
        actions = with_source_messages(await self._todo_actions(actions))
        sourced = [] if preview else source_message_documents(actions)
        plan = None
        if not preview and files is None:
            actions, files, plan = await with_source_attachments(actions, erp=self)
        else:
            actions = without_declared_sources(actions)
        body: dict[str, Any] = {"actions": actions, "preview": preview}
        if files:
            body["files"] = files
        doctypes = dict.fromkeys(action["doctype"] for action in actions if action.get("doctype"))
        write_target = "、".join(_DOCUMENT_LABELS.get(doctype, doctype) for doctype in doctypes)
        try:
            # 一次办完的口子可能一次交上千行（切换当天那张重新包装单），等得比普通读取久；只放宽这一个请求。
            send = self._send if preview else self._write
            response = await send(
                "POST", _APPLY_PATH, timeout=_APPLY_TIMEOUT_SECONDS,
                write_target="" if preview else write_target, json={"payload": json.dumps(body, ensure_ascii=False, default=str)},
            )
            message = response.get("message")
        except LedgerStockShortage as exc:
            exc.detail = {'inventory_keys': sorted({json.dumps([row['item_code'], row.get('batch_no') or ''])
                for action in actions for row in (action.get('doc') or {}).get('items') or []})}
            raise
        except LedgerError as exc:
            if exc.status_code == 403 and any(action.get("op") == "cancel" for action in actions):
                raise LedgerCancellationPermissionDenied(str(exc), status_code=exc.status_code) from exc
            raise
        if not isinstance(message, dict) or message.get("status") not in {"applied", "already_done", "preview"}:
            raise LedgerUnavailable("账本返回不完整：一次办完的口子")
        if plan is not None:
            # 没随请求挂上的图紧接着补上；账本暂时连不上照样报出去，这笔记账整笔重来（单据认作已办过，只补缺的图）。
            await finish_source_attachments(self, plan, message)
        if sourced and message["status"] != "preview":
            # 记成的单挂回来源消息（消息页“已入账”和“挂了哪些单”读它）；挂不上同样整笔重来。
            await link_source_messages(sourced, message.get("created") or {})
        if not preview:
            documents: dict[str, set[str]] = {}
            created = message.get("created") or {}
            for ref, kind, _files, _inline in (plan.entries if plan else ()):
                if name := created.get(ref):
                    documents.setdefault(kind, set()).add(name)
            for action in actions:
                op = action.get("op")
                if op in {"sync_communication", "attach", "office_sync"} or action.get("attachments"):
                    ref = action.get("ref") or (action.get("doc") or {}).get("bizhub_source_key")
                    name = created.get(ref) or action.get("name")
                    if name and not name.startswith("$"):
                        documents.setdefault(action["doctype"], set()).add(name)
            await classify_document_attachments(self, documents)
        return message


    @staticmethod
    def office_readback_sync(readback):
        """Use the async client from synchronous Owner preview adapters."""
        from concurrent.futures import ThreadPoolExecutor

        with ThreadPoolExecutor(max_workers=1) as worker:
            return worker.submit(asyncio.run, readback).result()

    async def office_sync(self, actions: list[dict[str, Any]], *, apply: bool, files=None) -> dict[str, Any]:
        """Preview and apply the very same Office Owner batch through the ledger."""
        if not actions:
            return {"status": "already_done", "created": {}}
        refs = {action["ref"] for action in actions}
        if len(refs) != len(actions):
            raise LedgerError("同一批办公单据含重复来源，请先核对")
        result = await self.apply(actions, preview=True, files=files)
        if apply:
            result = await self.apply(actions, files=files)
            if set(result.get("created", {})) != refs:
                raise LedgerUnavailable("ERPNext 办公单据回读不完整")
        return result


def _production_patch(current: dict[str, Any], values: Mapping[str, Any]) -> dict[str, Any]:
    """Merge only the approved fields and stage keys, preserving native child row names."""
    def patch(before, wanted):
        return {**before, **{key: value for key, value in wanted.items()
                            if not _same_production_value(key, before.get(key), value)}}

    updated = patch(current, {key: value for key, value in values.items() if key != "stages"})
    if "stages" in values:
        stages = {row["bizhub_line_key"]: row for row in current.get("stages", ())}
        seen = set()
        for row in values["stages"]:
            key = row.get("bizhub_line_key")
            if not key or key in seen:
                raise LedgerError("同一轮的阶段来源行键不能为空或重复")
            seen.add(key)
            stages[key] = patch(stages[key], row) if key in stages else dict(row)
        updated["stages"] = list(stages.values())
    return updated


def _same_production_value(key, current, desired):
    if key in {"human_confirmed", "voided", "crystal_weight_g", "seed_quantity", "target_thickness_mm"}:
        return float(current or 0) == float(desired or 0)
    return str(current or "") == str(desired or "")


# 原生“将来某时点变负”的报错：……needed in 仓库 on 2026-11-15 10:00:00 for <a href="/desk/stock-entry/MAT-STE-…">…</a>；
# “现在就不够”的没有 “on … for …” 这一段。
_FUTURE_NEGATIVE = re.compile(r'needed in .*? on (\d{4}-\d{2}-\d{2}(?: [\d:.]+)?) for <a href="/(?:desk|app)/([a-z-]+)/([^"]+)"')


def _stock_refusal(response: httpx.Response) -> RuntimeError:
    """原生库存拒收分两种，按原生报错认：后面某个时点变负（倒填冲突，交值班台）、现在就不够（等入库重试）。"""
    message = _server_message(response)
    hit = _FUTURE_NEGATIVE.search(message)
    if not hit:
        return LedgerStockShortage(message)
    text = re.sub(r"<[^>]+>", "", message)
    voucher = unquote(hit.group(3))
    exc = LedgerFutureNegative(f"补记这一笔会让后面的结存变负：从 {hit.group(1)} 起，后面的 {voucher} 已经用掉了这批货。{text}")
    exc.detail = {"negative_from": hit.group(1), "voucher": voucher, "voucher_type": hit.group(2), "message": text}
    return exc


def _server_failure(response: httpx.Response) -> str:
    """ERPNext 自己抛的 500（程序出错，不是网关、重启）带上它的报错原文，否则只剩一个状态码查不出原因
    （12-10 副本试写合并老单 2 组都只报“→ 500”，副本拆了就再也看不到，#4030）。网关、重启这类没有 JSON 的不带。"""
    try:
        payload = response.json()
    except ValueError:
        return ""
    if not isinstance(payload, dict) or not any(payload.get(key) for key in ("exc_type", "exception", "exc", "_server_messages")):
        return ""
    # 先取异常本身：同一响应里常先带几条橙色提示（如原生“某行零单价”的提醒），不是出错原因（12-10 副本第二次只看到提示）。
    exception = str(payload.get("exception") or "").strip()
    if not exception and payload.get("exc"):
        try:
            frames = json.loads(payload["exc"])
            lines = [line for line in str(frames[-1] if isinstance(frames, list) and frames else frames).splitlines() if line.strip()]
            exception = lines[-1].strip() if lines else ""
        except (TypeError, ValueError):
            exception = ""
    if exception:
        return "：" + exception[:500]
    return "：" + (str(payload.get("exc_type") or "") or _server_message(response))


def _server_message(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    messages = payload.get("_server_messages")
    if messages:
        try:
            parsed = [json.loads(item) for item in json.loads(messages)]
        except (TypeError, ValueError):
            parsed = []
        if parsed:
            # 同一个响应里常先有几条普通提示（如“超额开票已忽略，因为你有某角色”，原生 msgprint、橙色、只是提示），
            # 后面才是真正拒收的那条（原生 throw：带 raise_exception、红色）。报错只说拒收的那条，提示不当成报错。
            chosen = ([item for item in parsed if item.get("raise_exception")]
                      or [item for item in parsed if item.get("indicator") == "red"]
                      or [item for item in parsed if not item.get("alert")] or parsed)
            return "；".join(str(item.get("message", "")) for item in chosen)[:500]
    return str(payload.get("exception") or payload.get("exc_type") or payload)[:500]


def digest(content: Mapping[str, Any], *, length: int = 12) -> str:
    return hashlib.sha256(json.dumps(content, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:length]


def base_key(source_key: str) -> str:
    return str(source_key or "").split("~", 1)[0]


# 付款方式：本地代码 ↔ ERPNext 付款方式（Mode of Payment）名，销售、采购只认这一张（总管 11-18 定）。本地代码照旧当稳定身份用；
# 加一种付款方式：ERPNext 里开一个，这里加一行。认的时候还要它在 ERPNext 里开着（:func:`require_enabled_payment_mode`）。
PAYMENT_MODE_NAMES = {"bank_transfer": "转账", "cash": "现金", "bank_acceptance": "承兑", "other": "其他"}
PAYMENT_METHOD_CODES = frozenset({*PAYMENT_MODE_NAMES, "unknown"})   # unknown＝没说，账本上留空


def payment_mode_name(code: str | None) -> str:
    """本地代码 → ERPNext 付款方式名；没说（unknown、空）或不在表里的给空，账本上留空。"""

    return PAYMENT_MODE_NAMES.get(str(code or ""), "")


def payment_mode_code(name: str | None, default: str | None = "unknown") -> str | None:
    """ERPNext 付款方式名 → 本地代码；空或不在表里的给 ``default``（读回时当“没说”，认页面输入时传 None 好拦下）。"""

    return next((code for code, mode in PAYMENT_MODE_NAMES.items() if mode == str(name or "").strip()), default)


async def require_enabled_payment_mode(erp: Any, code: str | None) -> str:
    """写账前认付款方式：对到 ERPNext 名，再看它在 ERPNext 里开着没有，停用了就拒；没说的给空（留空）。"""

    name = payment_mode_name(code)
    if not name:
        return ""
    rows = await erp.list("Mode of Payment", fields=["name", "enabled"], filters=[["name", "=", name]])
    if not rows or not int(rows[0].get("enabled") or 0):
        raise LedgerError(f"付款方式“{name}”在 ERPNext 里没开，不能记；先在 ERPNext 里开上它")
    return name


class DistinctPaymentRequired(ValueError):
    """没流水号的这笔钱和账本里已有的几笔像是同一笔：先停下，交值班台判断（拿不准问所有者）。"""

    def __init__(self, candidates: list[str], identity: dict[str, Any]):
        super().__init__("payment_existing_relation_requires_confirmation:" + ",".join(candidates))
        self.occurrence_identity = identity

    @classmethod
    async def check_answer(cls, db, *, candidates, party_id, amount, day, record_type, source_message_id):
        """现场收款或付款已有候选时，只认绑在这件待审、这组候选上的原答复。"""
        if not candidates:
            return
        from decimal import Decimal
        from backend.kernel.runtime.public import canonical_decimal_text
        from backend.modules.platform.agent_runtime.public import confirmed_distinct_occurrence

        identity = {"party_id": int(party_id), "business_date": day.isoformat(),
                    "amount": canonical_decimal_text(Decimal(str(amount))), "candidate_ids": sorted(candidates)}
        if not await confirmed_distinct_occurrence(db, record_type=record_type, source_message_id=source_message_id,
                                                  identity=identity):
            raise cls(identity["candidate_ids"], identity)


async def require_distinct_payment(db: Any, erp: Any, *, payment_type: str, party_type: str, party: str, party_id: int,
                                   amount: Any, day: Any, window_days: int, own_source_messages: Any, record_type: str,
                                   source_message_id: int) -> None:
    """没有真实流水号的付款：摆出同往来方、同金额、日期窗口内的原单，再核对所有者的答复。"""
    from datetime import timedelta
    from decimal import Decimal

    from backend.config import settings

    # 通用模板没有真实流水号时只给候选。已有企业继续使用各自批准的防重窗口。
    scope = []
    if settings.generic_runtime:
        company = settings.erpnext_company
        if not company or payment_type not in {"Pay", "Receive"}:
            raise LedgerError("请核实款项方向和公司")
        currency = (await erp.get("Company", company, live=True)).get("default_currency")
        if not currency:
            raise LedgerError("请核实公司本币")
        scope = [["company", "=", company], ["paid_from_account_currency", "=", currency],
                 ["paid_to_account_currency", "=", currency]]
        window_days = 3
    window = timedelta(days=int(window_days))
    own = {str(value) for value in own_source_messages}
    rows = await erp.list("Payment Entry", fields=["name", "bizhub_source_message", "paid_amount"], filters=[
        *scope,
        ["docstatus", "=", 1], ["payment_type", "=", payment_type], ["party_type", "=", party_type], ["party", "=", party],
        ["posting_date", ">=", (day - window).isoformat()], ["posting_date", "<=", (day + window).isoformat()]], live=settings.generic_runtime)
    others = sorted(row["name"] for row in rows if Decimal(str(row.get("paid_amount") or 0)) == Decimal(str(amount))
                    and str(row.get("bizhub_source_message") or "") not in own)
    await DistinctPaymentRequired.check_answer(db, candidates=others, party_id=party_id, amount=amount, day=day,
                                              record_type=record_type, source_message_id=source_message_id)


def free_line_fields(rate: Any) -> dict[str, Any]:
    """往 ERPNext 写单价的地方共用：单价 0 的行（白送、零元单）原生当“没填单价”、按价目价补上；
    记成全额折扣（原生的白送写法）才保持 0。单价不为 0 回空。"""
    from decimal import Decimal, InvalidOperation

    try:
        zero = Decimal(str(rate if rate is not None else "")) == 0
    except InvalidOperation:
        return {}
    return {"discount_percentage": 100.0, "discount_amount": 0} if zero else {}


MIGRATION_KEY_PREFIX = "opening:"
# 整库搬迁衍生出的来源名（一张老行搬成应收、付款、红字、出货几张）：去掉这些尾巴就是老表名。
_MIGRATION_DERIVED_SUFFIXES = ("_receivable", "_payable", "_payment", "_credit", "_ship")


def identity_of(source_key: str) -> str:
    """来源键去掉内容摘要（和 ``~n``）＝ 单子的身份。

    整库搬迁写的来源键 ``opening:<老表>:<老行号>`` 最后一段是老行号，不是摘要：身份到老行号为止，
    不砍它（砍了同一类搬迁单据全并成一个身份）；更正时在它后面接的指纹照常去掉，修订单和原单同一个身份。
    没有老行号的搬迁键（``opening:sha256:<摘要>``）身份就是这三段。"""

    key = base_key(source_key)
    if key.startswith(MIGRATION_KEY_PREFIX):
        parts = key.split(":")
        end = next((index for index, part in enumerate(parts[2:], 2) if part.isdecimal()), 2)
        return ":".join(parts[: end + 1])
    return key.rsplit(":", 1)[0]


def source_key_patterns(identity: str) -> list[str]:
    """按身份模糊查来源键的式样（ERPNext ``like``，几个式样任一命中，放 ``or_filters``）：新写法是 ``<身份>:<摘要>``；
    身份是老行引用 ``bizhub:<老表>:<老行号>`` 时，另加整库搬迁写的 ``opening:…<老表>…:<老行号>``（含衍生名、
    更正后接的指纹）。模糊式样会多查到，查回来仍须按身份核对。"""
    from backend.kernel.runtime.public import parse_line_ref

    patterns = [f"{identity}:%"]
    try:
        ref = parse_line_ref(identity)
    except ValueError:
        ref = None
    if ref is not None and ref.legacy:
        migrated = f"{MIGRATION_KEY_PREFIX}%{ref.name}%:{ref.number}"
        patterns += [migrated, f"{migrated}:%"]
    return patterns


def legacy_row_of(source_key: str) -> tuple[str, int] | None:
    """整库搬迁写的来源键认回老行：``opening:<来源名>:<老行号>`` → （老表名, 老行号）；不是搬迁键回 None。

    来源名可以带衍生尾巴（``sales_orders_receivable`` → ``sales_orders``），也可以是两段
    （``tax_invoice_receivable:sales_invoices`` → ``sales_invoices``）：取最后一段去掉尾巴。
    认来源的地方都用这一个，不各自拆。"""

    key = identity_of(source_key)
    if not key.startswith(MIGRATION_KEY_PREFIX):
        return None
    namespace, _, row_id = key[len(MIGRATION_KEY_PREFIX):].rpartition(":")
    if not namespace or not row_id.isdecimal():
        return None
    table = namespace.rsplit(":", 1)[-1]
    for suffix in _MIGRATION_DERIVED_SUFFIXES:
        if table.endswith(suffix):
            table = table[: -len(suffix)]
            break
    return table, int(row_id)


UNSPECIFIED_ENTITY = "未指明主体"


def entity_dimension(entity: str | None) -> str:
    """写到单据上的我方主体：ERPNext 自带会计维度 ``payer_entity`` 的值；没指明就留空（会计维度空就是没指明）。"""

    value = str(entity or "").strip()
    return "" if value in ("", UNSPECIFIED_ENTITY) else value


def entity_of(doc: Mapping[str, Any]) -> str:
    """单据上的我方主体：读会计维度 ``payer_entity``。"""

    return str(doc.get("payer_entity") or UNSPECIFIED_ENTITY)


# 货品分组（原生 item_group 树）：分组名、层级和认法都是企业参数（``rules``），这里只按参数认、按参数建树，不写任何分组名。
# rules = {"tree": [{"name": 组名, "children": [子组名, ...]}, ...],
#          "by_kind": {库存品类: 组名},                       # 整个品类挂一个组（如毛坯、晶片）
#          "by_key_prefix": {库存品类: {大类前缀: 组名, "*": 组名}},  # 按货品身份的大类分（如专项器具）
#          "by_name": [[品名正则, 组名], ...],                  # 按品名认（采购货品、库存耗材），先到先得
#          "default": 组名}
def item_group_for(rules: Mapping[str, Any] | None, *, kind: str | None = None, key: str | None = None,
                   name: str | None = None, uom: str | None = None) -> str | None:
    """一个货品该挂的原生分组；企业没给分组参数就回 None（照 ERPNext 默认）。

    ``by_name`` 每条是 [名字规则, 分组] 或 [名字规则, 分组, {"uom": [库存单位…]}]：带单位的那条只认这几种库存单位的货品
    （同叫“废晶体”，按片记的是晶片、按克记的是毛坯）。"""

    import re

    if not rules:
        return None
    if kind and kind in (rules.get("by_key_prefix") or {}):
        prefixes = rules["by_key_prefix"][kind]
        head = str(key or "").split("|", 1)[0].split(":", 1)[0]
        return prefixes.get(head) or prefixes.get("*") or rules.get("default")
    if kind and kind in (rules.get("by_kind") or {}):
        return rules["by_kind"][kind]
    text = str(name or "")
    for pattern, group, *only in rules.get("by_name") or ():
        units = (only[0] if only else {}).get("uom")
        if units and str(uom or "") not in units:
            continue
        if re.search(pattern, text):
            return group
    return rules.get("default")


def item_group_tree_actions(rules: Mapping[str, Any] | None, root: str = "All Item Groups") -> list[dict[str, Any]]:
    """建分组树的动作（缺了就建，已有不动）：有子组的是组节点，子组和无子组的顶层组是可挂货品的叶子。"""

    actions = []
    for node in (rules or {}).get("tree") or ():
        children = list(node.get("children") or ())
        actions.append({"op": "ensure", "doctype": "Item Group", "name": node["name"], "doc": {
            "item_group_name": node["name"], "parent_item_group": root, "is_group": int(bool(children))}})
        actions.extend({"op": "ensure", "doctype": "Item Group", "name": child, "doc": {
            "item_group_name": child, "parent_item_group": node["name"], "is_group": 0}} for child in children)
    return actions


def expire_item_price_action(name: str, *, valid_upto: str, note: str) -> dict[str, Any]:
    """用 ERPNext 原生截止日停用一条价格，保留原单。"""
    return {"op": "set", "doctype": "Item Price", "name": name,
            "values": {"valid_upto": valid_upto, "note": note}}


async def call_ledger_method(open_ledger, method: str, payload: Mapping[str, Any], *,
                             preview: bool, db: Any = None) -> dict[str, Any]:
    """Send one ledger method request with the preview flag and any evidence images."""
    body = {**dict(payload), "preview": preview}
    message_ids = [int(value) for value in body.pop("evidence_message_ids", None) or ()]
    if message_ids and db is not None and not preview:
        from .erpnext_attachments import SourceRefs, load_files

        loaded = await load_files(db, SourceRefs(messages=message_ids))
        files = {f"f{index}": item.payload()
                 for index, item in enumerate(loaded)}
        if files:
            body["files"] = {**(body.get("files") or {}), **files}
            body["attachments"] = [*(body.get("attachments") or ()), *files]

    ledger = open_ledger()
    try:
        params = {"payload": json.dumps(body, ensure_ascii=False, default=str)}
        if preview:
            message = await ledger.erp._call_method(method, params, preview=True)
        else:
            message = await ledger.erp.call(method, **params)
    except LedgerError as exc:
        if type(exc) is not LedgerError:
            raise
        # 只留扩展包给的那句大白话（去掉“POST /api/method/… → 417：”这段请求说明）
        raise LedgerError(str(exc).split("：", 1)[-1]) from exc
    finally:
        await ledger.close()
    return dict(message or {})


# 整库换上后，换上前存下的正式站单号在新站可能换了号：接收程序把原单号记在“原正式站单号”栏。
PRIOR_NAME_FIELD = "bizhub_prior_name"
_PRIOR_NAME_FIELDS: dict[tuple[str, str], bool] = {}


async def _has_prior_name(erp: ErpClient, doctype: str) -> bool:
    key = (erp.site_identity, doctype)
    if key not in _PRIOR_NAME_FIELDS:
        meta = await erp.doctype_meta(doctype)
        _PRIOR_NAME_FIELDS[key] = any(field.get("fieldname") == PRIOR_NAME_FIELD for field in meta["fields"])
    return _PRIOR_NAME_FIELDS[key]


async def prior_name_target(erp: ErpClient, doctypes: tuple[str, ...], name: str) -> tuple[str, str] | None:
    """把存下的原正式站单号认成 (单据类型, 现单号)；在内核“现单号”标记里不翻，照原号用。

    原单号唯一命中就认它，多张同原单号交人工，没命中就返回 None、照原号用。
    例如旧站某张外发单已换号，新站的同名入库单是另一张单。
    单号没变但原单号唯一命中时也返回其类型，供跨类型查找的调用方锁定凭证。
    """

    from backend.kernel.runtime.public import is_current_names

    if is_current_names():
        return None
    found: list[tuple[str, str]] = []
    for doctype in doctypes:
        if not await _has_prior_name(erp, doctype):
            continue
        rows = await erp.list(doctype, fields=["name"], filters=[[PRIOR_NAME_FIELD, "=", name]], live=True)
        found.extend((doctype, row["name"]) for row in rows)
    if len(found) > 1:
        raise LedgerError(f"原正式站单号 {name} 在新站对不上唯一一张单，请人工核对")
    return found[0] if found else None


async def current_amendment(erp: ErpClient, doctypes: tuple[str, ...], name: str) -> tuple[str, str] | None:
    """作废＋修订过的单：顺着 ERPNext 自带修订链（``amended_from``）认到现在有效（已提交）的那一张，返回 (类型, 现单号)。

    单号不在这些类型里返回 None；本身就是有效单原样返回。链在某张作废单后面没有、或有不止一张修订单，
    末张不是已提交单（草稿），一律拦下交人工，不猜。"""

    for doctype in doctypes:
        rows = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]], live=True)
        if not rows:
            continue
        current, seen = rows[0], {str(name)}
        while int(current["docstatus"]) == 2:
            successors = await erp.list(doctype, fields=["name", "docstatus"], live=True, filters=[
                ["amended_from", "=", current["name"]], ["docstatus", "in", [1, 2]]])
            if len(successors) != 1 or successors[0]["name"] in seen:
                raise LedgerError(f"{doctype} {name} 已作废，顺着修订链找不到唯一一张现在有效的单，请人工核对")
            current = successors[0]
            seen.add(current["name"])
        if int(current["docstatus"]) != 1:
            raise LedgerError(f"{doctype} {name} 顺着修订链认到的 {current['name']} 还没提交，请人工核对")
        return doctype, str(current["name"])
    return None


# 子表行引用上游单据明细行时（如销售单行 dn_detail 指发货单行），上游单据一并作废＋修订后
# 明细行号会换成新单行号；按上游单据自身的 amended_from 修订链翻到新行号后再比，不猜、不放松校验。
_UPSTREAM_LINE_LINKS: dict[str, tuple[str, str]] = {
    "dn_detail": ("Delivery Note", "delivery_note"),
    "so_detail": ("Sales Order", "sales_order"),
    "pr_detail": ("Purchase Receipt", "purchase_receipt"),
    "po_detail": ("Purchase Order", "purchase_order"),
}
_DEFAULT_LINE_IDENTITIES: tuple[str, ...] = (
    "bizhub_line_key", "dn_detail", "so_detail", "po_detail", "pr_detail",
)


async def current_amendment_lines(
    erp: ErpClient,
    doctype: str,
    original: str,
    current: str,
    lines,
    identity_field: str | tuple[str, ...],
    *,
    old_doc: Mapping[str, Any] | None = None,
    current_doc: Mapping[str, Any] | None = None,
    deleted_lines: set[str] | frozenset[str] = frozenset(),
    _seen: frozenset[tuple[str, str]] = frozenset(),
) -> dict[str, str]:
    """原单的明细行号 → 现单的同一行（统一更正外层回读与跨修订链翻行的唯一共用入口）：
    1. 优先按登记的稳定行身份栏直接唯一匹配；
    2. 若该栏是指向上游单据明细的引用（dn_detail/so_detail/pr_detail/po_detail）且上游单据也作废＋修订过，
       顺上游单据的 amended_from 链翻出上游新行号后再精确匹配（解决销售单联动修订发货单时双双换行号）；
    3. 仅当原行无任何非空稳定身份栏且同一子表行数未变时，按同表原行序兜底（Frappe copy_doc 修订保序）；
    4. 删行允许在现单已消失；其余认不出唯一一行或匹配到多行一律拦下，绝不放松校验。"""

    def table_rows(doc: Mapping[str, Any]) -> dict[str, list[dict[str, Any]]]:
        tables: dict[str, list[dict[str, Any]]] = {}
        for key, value in doc.items():
            if isinstance(value, list):
                rows = [row for row in value if isinstance(row, dict) and row.get("name")]
                if rows:
                    tables[key] = rows
        return tables

    old_doc = old_doc if old_doc is not None else await erp.get(doctype, original, live=True)
    current_doc = current_doc if current_doc is not None else await erp.get(doctype, current, live=True)
    old_tables = table_rows(old_doc)
    new_tables = table_rows(current_doc)
    old_rows = {
        str(row["name"]): (table, idx, row)
        for table, rows in old_tables.items()
        for idx, row in enumerate(rows)
    }
    new_names = {str(row["name"]) for rows in new_tables.values() for row in rows}
    all_new_rows = [row for rows in new_tables.values() for row in rows]
    fields = (identity_field,) if isinstance(identity_field, str) else tuple(identity_field)
    seen = _seen | {(doctype, original)}
    upstream_cache: dict[tuple[str, str], tuple[str, dict[str, str]] | None] = {}

    async def upstream_line_id(field: str, old_row: Mapping[str, Any], table: str) -> str | None:
        link = _UPSTREAM_LINE_LINKS.get(field)
        if link is None:
            return None
        up_doctype, parent_field = link
        old_parent = str(old_row.get(parent_field) or "").strip()
        old_detail = str(old_row.get(field) or "").strip()
        if not old_parent or not old_detail or (up_doctype, old_parent) in seen:
            return None
        cache_key = (up_doctype, old_parent)
        if cache_key not in upstream_cache:
            try:
                up_found = await current_amendment(erp, (up_doctype,), old_parent)
            except LedgerError:
                up_found = None
            upstream_cache[cache_key] = (
                (up_found[1], {}) if up_found is not None and up_found[1] != old_parent else None
            )
        cached = upstream_cache[cache_key]
        if cached is None:
            return None
        up_current, up_map = cached
        if old_detail not in up_map:
            batch = [
                str(r.get(field))
                for r in old_tables.get(table, ())
                if str(r.get(parent_field) or "").strip() == old_parent and r.get(field)
            ]
            try:
                up_map.update(await current_amendment_lines(
                    erp, up_doctype, old_parent, up_current, batch, _DEFAULT_LINE_IDENTITIES, _seen=seen,
                ))
            except LedgerError:
                return None
        return up_map.get(old_detail)

    output: dict[str, str] = {}
    for line in dict.fromkeys(str(value) for value in lines if value):
        if line in new_names:
            output[line] = line
            continue
        entry = old_rows.get(line)
        if entry is None:
            if line in deleted_lines:
                continue
            raise LedgerError(
                f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 在现单里认不出唯一一行，"
                f"请按 {current} 的行号再提"
            )
        table, old_index, old_row = entry
        candidate_rows = new_tables.get(table) or all_new_rows
        has_identity = False
        matched: str | None = None
        for field in fields:
            identity = old_row.get(field)
            if identity in (None, ""):
                continue
            has_identity = True
            matches = [str(row["name"]) for row in candidate_rows if row.get(field) == identity]
            if len(matches) == 1:
                matched = matches[0]
                break
            if len(matches) > 1:
                raise LedgerError(
                    f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 按 {field}={identity} 在现单里匹配到多行，"
                    f"请按 {current} 的行号再提"
                )
            mapped_identity = await upstream_line_id(field, old_row, table)
            if mapped_identity and mapped_identity != str(identity):
                matches = [str(row["name"]) for row in candidate_rows if row.get(field) == mapped_identity]
                if len(matches) == 1:
                    matched = matches[0]
                    break
                if len(matches) > 1:
                    raise LedgerError(
                        f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 按修订后的 {field}={mapped_identity} 在现单里匹配到多行，"
                        f"请按 {current} 的行号再提"
                    )
        if matched is not None:
            output[line] = matched
            continue
        if not has_identity:
            old_tbl_rows = old_tables.get(table, ())
            new_tbl_rows = new_tables.get(table, ())
            if len(old_tbl_rows) == len(new_tbl_rows) and 0 <= old_index < len(new_tbl_rows):
                output[line] = str(new_tbl_rows[old_index]["name"])
                continue
        if line in deleted_lines:
            continue
        raise LedgerError(
            f"{doctype} {original} 已改过，现在有效的是 {current}；原来的行 {line} 在现单里认不出唯一一行，"
            f"请按 {current} 的行号再提"
        )
    return output


def with_amendments(resolve, doctypes: tuple[str, ...], lines: Mapping[str, tuple[str, Any]] | None = None):
    """统一更正入口的翻号（数据集的 ``resolve_refs``）外面再包一层：给的是作废＋修订过的原单号，就顺 ERPNext 自带修订链
    认到现在有效那张；``lines``（{补丁栏: (每行里指行号的键, 修订照抄的行身份栏)}）里逐行指的原单行号翻成现单行号。
    入口每条路最前面和转交更正的写后回读都过这一个口，所以按原单号改、改完回读都按现单。认不出唯一就拦（ValueError）。"""

    async def resolve_refs(db, ref, values):
        if resolve is not None:
            ref, values = await resolve(db, ref, values)
        if not ref:
            return ref, values
        try:
            erp = ErpClient.from_settings()
        except LedgerUnavailable:
            return ref, values
        try:
            found = await current_amendment(erp, doctypes, str(ref))
            if found is None or found[1] == str(ref):
                return ref, values
            doctype, current = found
            values = dict(values)
            for field, (key, identity) in (lines or {}).items():
                raw = values.get(field)
                rows = json.loads(raw) if isinstance(raw, str) and raw.strip()[:1] == "[" else raw
                if not isinstance(rows, list):
                    continue
                mapping = await current_amendment_lines(
                    erp, doctype, str(ref), current, [row.get(key) for row in rows if isinstance(row, Mapping)], identity)
                rows = [{**row, key: mapping.get(str(row[key]), row[key])}
                        if isinstance(row, Mapping) and row.get(key) else row for row in rows]
                values[field] = json.dumps(rows, ensure_ascii=False) if isinstance(raw, str) else rows
            return current, values
        except LedgerError as exc:
            raise ValueError(str(exc)) from exc
        finally:
            await erp.close()

    return resolve_refs


async def resolve_prior_name(erp: ErpClient, doctype: str, name: str) -> str:
    target = await prior_name_target(erp, (doctype,), name)
    return target[1] if target else name


async def prior_line_target(erp: ErpClient, doctype: str, parent: str, line: str,
                            *, doc: Mapping[str, Any] | None = None) -> str | None:
    """父单已认定后，优先认唯一的原正式站明细行名，即使父单里另有同名行。

    多行同原行名交人工，没换号或没命中就返回 None、照原行名用。
    """

    from backend.kernel.runtime.public import is_current_names

    if is_current_names():
        return None
    if doc is None:
        doc = await erp.get(doctype, parent, live=True)
    rows = [row for value in doc.values() if isinstance(value, list)
            for row in value if isinstance(row, dict) and row.get(PRIOR_NAME_FIELD) == line]
    if len(rows) > 1:
        raise LedgerError(f"原正式站明细 {line} 在 {doctype} {parent} 里对不上唯一一行，请人工核对")
    return rows[0]["name"] if rows and rows[0]["name"] != line else None


async def resolve_prior_reference(erp: ErpClient, reference: Mapping[str, Any]) -> dict[str, Any]:
    """Read a stored ERPNext document/line reference without modifying the saved value."""
    from backend.kernel.runtime.public import is_current_names

    doctype, name = reference["doctype"], reference["name"]
    line = reference.get("line")
    if isinstance(line, str) and line and not is_current_names() and await _has_prior_name(erp, doctype):
        # 引用的明细行就在现单号这张单里：这是从新站现读的引用，原样用。新站另一张单的“原正式站单号”
        # 恰好也是这个号时（换号后号码重排撞上），不能再翻过去，否则单号和明细行对不上。
        try:
            current = await erp.get(doctype, name, live=True)
        except LedgerError:
            current = None
        if current and any(isinstance(row, dict) and row.get("name") == line
                           for value in current.values() if isinstance(value, list) for row in value):
            return dict(reference)
    parent = await resolve_prior_name(erp, doctype, name)
    result = {**reference, "name": parent}
    if isinstance(line := reference.get("line"), str) and line and await _has_prior_name(erp, doctype):
        result["line"] = await prior_line_target(erp, doctype, parent, line) or line
    return result


async def remap_prior_names(value: Any, *, names: Mapping[str, tuple[str, ...]],
                            references: frozenset[str] = frozenset(), erp: ErpClient | None = None) -> Any:
    """把指令里存下的正式站单号换成新站现单号（原样改在 ``value`` 里）。

    ``names``：哪个栏位存的是哪几类单的单号（字符串或单号列表）；``references``：存成
    ``{"doctype","name","line"}`` 的正式单引用栏位。换上前（新站没有原单号栏）什么都不改；
    没有这些栏位就不问账本。"""

    keys = set(names) | set(references)

    def mentions(node: Any) -> bool:
        if isinstance(node, list):
            return any(mentions(item) for item in node)
        return isinstance(node, dict) and any(key in keys or mentions(item) for key, item in node.items())

    if not mentions(value):
        return value
    own_client = erp is None
    if own_client:
        erp = ErpClient.from_settings()

    # 先把指令里提到的单号全收齐，每类单一次批量问“哪张新单的原单号是它”，再逐个换；
    # 不再每提到一个单号就问一次（一条指令几十个单号、整理几十遍，同样的问题会问上千次）。
    wanted: dict[str, set[str]] = {}

    def collect(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                collect(item)
        elif isinstance(node, dict):
            for key, item in node.items():
                if key in names and key not in references:
                    for entry in (item if isinstance(item, list) else [item]):
                        if isinstance(entry, str) and entry:
                            for doctype in names[key]:
                                wanted.setdefault(doctype, set()).add(entry)
                else:
                    collect(item)

    from backend.kernel.runtime.public import is_current_names

    targets: dict[str, list[tuple[str, str]]] = {}
    if not is_current_names():
        collect(value)
        for doctype, mentioned in sorted(wanted.items()):
            if not await _has_prior_name(erp, doctype):
                continue
            for row in await erp.list(doctype, fields=["name", PRIOR_NAME_FIELD],
                                      filters=[[PRIOR_NAME_FIELD, "in", sorted(mentioned)]], live=True):
                targets.setdefault(row[PRIOR_NAME_FIELD], []).append((doctype, row["name"]))

    async def one(doctypes: tuple[str, ...], name: Any) -> Any:
        if not isinstance(name, str) or not name:
            return name
        found = [hit for hit in targets.get(name, ()) if hit[0] in doctypes]
        if len(found) > 1:
            raise LedgerError(f"原正式站单号 {name} 在新站对不上唯一一张单，请人工核对")
        return found[0][1] if found else name

    async def reference(item: Any) -> Any:
        if (isinstance(item, dict) and isinstance(item.get("doctype"), str)
                and isinstance(item.get("name"), str) and item["name"]):
            return await resolve_prior_reference(erp, item)
        return item

    async def walk(node: Any) -> None:
        if isinstance(node, list):
            for item in node:
                await walk(item)
            return
        if not isinstance(node, dict):
            return
        for key, item in node.items():
            if key in references:
                node[key] = [await reference(entry) for entry in item] if isinstance(item, list) else await reference(item)
            elif key in names and isinstance(item, list):
                node[key] = [await one(names[key], entry) for entry in item]
            elif key in names:
                node[key] = await one(names[key], item)
            else:
                await walk(item)

    try:
        await walk(value)
    finally:
        if own_client:
            await erp.close()
    return value


# ---------------------------------------------------------------- 任意单据原生更正（作废＋修订／原单保存）

# 照 ERPNext 原生“修订”（Amend）复制原单：系统栏、子表的行号和父单栏不带，其余（含不复制栏）照抄，行的先后照旧。
_NATIVE_COPY_SKIP = frozenset({"name", "owner", "creation", "modified", "modified_by", "docstatus", "idx",
                               "parent", "parentfield", "parenttype", "amended_from"})
_NATIVE_BUNDLE_FIELDS = ("serial_and_batch_bundle", "rejected_serial_and_batch_bundle")


def native_copy(doc: Mapping[str, Any]) -> dict[str, Any]:
    """一张单（含子表）的原生修订底稿：去掉系统栏和以下划线开头的缓存栏，子表逐行同样处理、保持原先后。"""

    def child_rows(value: Any) -> bool:
        return isinstance(value, list) and bool(value) and all(isinstance(row, Mapping) for row in value)

    return {key: [native_copy(row) for row in value] if child_rows(value) else value
            for key, value in doc.items() if key not in _NATIVE_COPY_SKIP and not str(key).startswith("_")}


def native_revision_copy(doctype: str, after: Mapping[str, Any], *, clone_bundles: bool = True) -> dict[str, Any]:
    """改好的单据 → 修订单底稿（:func:`native_copy`）。

    ``clone_bundles=True``（默认，供 ``ledger_apply.revise`` / ``_amend_in_place`` 使用）：保留原行上的
    ``serial_and_batch_bundle`` / ``rejected_serial_and_batch_bundle`` 引用，由 Frappe 侧同一事务
    在原单作废后自动克隆新草稿批次包并挂入修订单（改了批号/序列号时 Frappe 侧自动切回批号栏）；
    ``clone_bundles=False``：仅当旧直写通道不走 ``_amend_in_place`` 时退回批号栏做法。"""

    new = native_copy(after)
    if clone_bundles:
        return new
    for table_rows in new.values():
        if not (isinstance(table_rows, list) and table_rows and all(isinstance(row, dict) for row in table_rows)):
            continue
        for index, row in enumerate(table_rows, 1):
            if not any(row.get(field) for field in _NATIVE_BUNDLE_FIELDS):
                continue
            if row.get("rejected_serial_and_batch_bundle") or not (row.get("batch_no") or row.get("serial_no")):
                raise LedgerError(f"{document_label(doctype)} {after.get('name')} 第 {index} 行用了批次包，请走通用更正 revise 通道自动克隆")
            for field in _NATIVE_BUNDLE_FIELDS:
                row.pop(field, None)
            row["use_serial_batch_fields"] = 1
    return new


def _native_same(current: Any, wanted: Any) -> bool:
    if current in (None, "") or wanted in (None, ""):
        return current in (None, "") and wanted in (None, "")
    try:
        from decimal import Decimal

        return Decimal(str(current).strip()) == Decimal(str(wanted).strip())
    except (ArithmeticError, ValueError):
        return str(current).strip() == str(wanted).strip()


def fingerprint(content):
    return digest(content, length=16)


def source_key(namespace, kind, identity, content):
    return f"{namespace}:{kind}:{identity}:{fingerprint(content)}"


def fresh_key(key, taken):
    candidate, number = key, 0
    while candidate in taken:
        number += 1
        candidate = f"{key}~{number}"
    taken.add(candidate)
    return candidate


async def _native_free_key(erp: ErpClient, doctype: str, base: str) -> str:
    """修订单的来源键：原单的键（去掉 ``~n``）没人占就用它，占了照扩展包 ``_fresh_key`` 的写法接 ``~n``。"""
    rows = await erp.list(doctype, fields=["bizhub_source_key"], filters=[["bizhub_source_key", "like", f"{base}%"]],
                          live=True)
    return fresh_key(base, {str(row.get("bizhub_source_key") or "") for row in rows})


def native_revision_actions(originals, submitted, *, note, require_active=False, check_modified=True):
    """原生作废、修订和留痕的一笔事务。单张同类型修订继承原单，多张重记按负责方提供的来源关联。"""
    actions = []
    for doctype, original in originals:
        cancel = {"op": "cancel", "doctype": doctype, "name": original["name"]}
        if require_active or check_modified:
            cancel["expected_modified"] = original["modified"]
        if require_active:
            cancel["require_active"] = True
        actions.append(cancel)
    for entry in submitted:
        doc = entry["doc"]
        if len(originals) == len(submitted) == 1 and originals[0][0] == entry["doctype"]:
            doc = {**doc, "amended_from": originals[0][1]["name"]}
        actions.append({**entry, "op": "submit", "doc": doc})
    if note:
        targets = ([(entry["doctype"], "$" + entry["ref"]) for entry in submitted]
                   + [(doctype, doc["name"]) for doctype, doc in originals])
        actions.extend({"op": "comment", "doctype": doctype, "name": name, "note": note}
                       for doctype, name in targets)
    return actions


async def native_amend_actions(erp: ErpClient, doctype: str, doc: Mapping[str, Any], *,
                               header: Mapping[str, Any], rows: Mapping[str, Mapping[str, Mapping[str, Any]]],
                               note: str | Callable[[dict], str], submittable: bool, amend_row_key: str = "",
                               ref: str = "amended") -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """把“这张单改这几栏、这几行”写成扩展包执行器（``ledger_apply``）一次办完的动作，返回 (动作, 改后的样子)。

    - 能提交的单（已提交）：同一事务里原生作废原单、按原单整份照抄改好再提交（``amended_from`` 指回原单，来源键、
      来源、来源消息照抄，键被作废原单占着由执行器接 ``~n``），再在新单时间线记一句 ``note``。
      ``amend_row_key`` 非空时改用执行器自带的 ``amend`` 动作（它另把收款、发票分配改指新单），行按这个键指原单行。
    - 不能提交的单：原单上原生保存这几栏（ERPNext 自己记修改记录），同一事务记 ``note``。
    ``rows``：{子表栏: {原单行号: {栏: 新值}}}。和原单一样就返回空动作。ERPNext 拦下（如下游有效单挂着）由执行器报原因。"""

    name = str(doc["name"])
    header = {key: value for key, value in header.items() if not _native_same(doc.get(key), value)}
    changes: dict[str, dict[str, dict[str, Any]]] = {}
    for table, table_rows in rows.items():
        have = {str(row.get("name")): row for row in doc.get(table) or ()}
        for line, fields in table_rows.items():
            if line not in have:
                raise LedgerError(f"{document_label(doctype)} {name} 里没有明细行 {line}")
            changed = {key: value for key, value in fields.items() if not _native_same(have[line].get(key), value)}
            if changed:
                changes.setdefault(table, {})[line] = changed
    after = {**dict(doc), **header,
             **{table: [{**row, **changes.get(table, {}).get(str(row.get("name")), {})} for row in doc.get(table) or ()]
                for table in changes}}
    if not header and not changes:
        return [], after
    note = note(after) if callable(note) else note
    comment = {"op": "comment", "doctype": doctype, "note": note}
    if not submittable:
        if changes:
            raise LedgerError(f"{document_label(doctype)}不能提交，这里只改表头栏位")
        return [{"op": "set", "doctype": doctype, "name": name, "values": header}, {**comment, "name": name}], after
    if int(doc.get("docstatus") or 0) != 1:
        raise LedgerError(f"{document_label(doctype)} {name} 不是已提交的单，不能作废后修订")
    if "bizhub_source_key" not in doc:
        raise LedgerError(f"{document_label(doctype)}没有来源键栏，执行器不能修订，请在 ERPNext 原单上修订")
    base = base_key(str(doc.get("bizhub_source_key") or "")) or f"bizhub:native_amend:{doctype}:{name}"
    if amend_row_key:
        if header or set(changes) - {"items"}:
            raise LedgerError(f"{document_label(doctype)}这里只改明细行")
        return [{"ref": ref, "op": "amend", "doctype": doctype, "name": name,
                 "items": [{amend_row_key: line, **fields} for line, fields in changes["items"].items()],
                 "doc": {"bizhub_source_key": await _native_free_key(erp, doctype, base)}},
                {**comment, "name": f"${ref}"}, {**comment, "name": name}], after
    new = native_revision_copy(doctype, after)
    new["bizhub_source_key"] = base
    submitted = [{"doctype": doctype, "doc": new, "ref": ref}]
    return native_revision_actions([(doctype, doc)], submitted, note=note), after
