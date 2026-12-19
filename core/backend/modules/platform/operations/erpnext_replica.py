"""ERPNext 账本的进程内只读副本：页面读数（销售、采购……）共用，不再每次请求都整表问一遍。

- 只在只读范围里用（网页查看请求、后台快照重算这类，见内核 ``read_request_scope``）；写入和写之前的现场核对照旧直接问。
- 第一次读某个查询时整份取一次，之后原样复用；同一张单、同一个报表同理。
- 默认批量：查询里有一条“在这几个之中”（物料、批号……）的条件时，去掉这条整批取一次，之后各次只在本机挑，
  不再一组一组各问一遍；按单号挑的（“这几张单”）不整表取，每张单记一份、这次缺哪几张一次取齐。挑法和账本库一样
  （不分大小写、不计尾随空格）；认不准的（筛的那一列没取、带“或”条件、限条数、按单号挑又要排序）照旧单问。
  整批的那份和其它查询一样跟着修改记号作废。
- 跟得上：每次读之前，若本进程刚交过写入、库的提交记号变了（别的进程写过）、或离上次核对超过 ``_FLOOR_SECONDS``，
  按单据类型各问一次“上次之后改过哪些单”（它自带的 ``modified``），改过的那类单的查询和报表作废、下次重取；
  没改就不问第二遍。人在它自己页面直接改的单也这样跟上。
- 每天和它全量比一次：整份重取和副本逐项比，对不上的那类单作废、以重取的为准，记日志。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from copy import deepcopy
from datetime import datetime
from typing import Any, Callable

from backend.kernel.runtime.public import AsyncReadModelCache

logger = logging.getLogger(__name__)

_FLOOR_SECONDS = 30.0          # 没有任何写入信号时，最多这么久问一次它那边改过没有
_OVERLAP_SECONDS = 5           # 往回多看几秒，接住时间戳早、提交晚的单
_VERIFY_SECONDS = 86_000       # 每天和它全量比一次
_MARKER_SECONDS = 2.0          # 库的提交记号变了（别的进程写过）最多这么久跟一次
_REPORT_DOCTYPES = ("Sales Invoice", "Payment Entry", "Journal Entry", "Purchase Invoice")
_STOCK_DOCTYPES = ("Stock Entry", "Stock Reconciliation", "Stock Ledger Entry", "Batch")
# 只读的方法（不改它那边任何东西）→ 结果跟着哪几类单变：只读范围里走副本，这几类单改过就重取。
READ_METHODS = {
    "frappe.desk.query_report.run": _REPORT_DOCTYPES,
    "erpnext.stock.doctype.batch.batch.get_batch_qty": _STOCK_DOCTYPES,
    "bizhub_erp.subcontracting.coating_order_outstanding": (
        "Subcontracting Order", "Subcontracting Receipt", "Stock Entry", "Stock Ledger Entry", "Delivery Note",
    ),
    "bizhub_erp.office_attendance.attendance_rows": ("Attendance", "Employee", "Note"),
}
# 记账的单互相牵动：交一笔收付款，它会改应收应付单的未收未付却不一定改那张单的修改时间，所以这几类任一改了一起作废。
# 采购收货单同理：交一张会改应付单、采购订单的“到了多少”（per_received）。
_LINKED_GROUPS = (
    frozenset({"Sales Invoice", "Payment Entry", "Journal Entry", "Purchase Invoice", "Purchase Order", "Purchase Receipt"}),
    # 库存同理：交一张库存单或盘点单会改流水、余额、批号明细，后几类的修改时间不一定跟着变。
    frozenset({"Stock Entry", "Stock Reconciliation", "Stock Ledger Entry", "Bin", "Serial and Batch Bundle", "Batch"}),
)


class _Replica:
    def __init__(self, key: tuple[str, str]):
        self.key = key
        self.queries: dict[str, tuple[str, list[dict[str, Any]]]] = {}   # 查询签名 → (单据类型, 结果)
        self.indexes: dict[tuple[str, str], dict[Any, list[dict[str, Any]]]] = {}
        self.gets: dict[tuple[str, str], dict[str, Any]] = {}
        self.reports: dict[str, Any] = {}
        self.report_methods: set[str] = set()
        self.watermarks: dict[str, str] = {}          # 单据类型 → 见过的最晚 modified
        self.recent: dict[str, set[tuple[str, str]]] = {}
        self.dirty = True
        self.marker: Any = None
        self.checked_at = 0.0
        self.verified_at = time.monotonic()

    def doctypes(self) -> set[str]:
        types = {doctype for doctype, _rows in self.queries.values()} | {doctype for doctype, _name in self.gets}
        return types | {kind for method in self.report_methods for kind in READ_METHODS.get(method, _REPORT_DOCTYPES)}

    def drop(self, doctype: str) -> None:
        for signature in [sig for sig, (kind, _rows) in self.queries.items() if kind == doctype]:
            del self.queries[signature]
        for key in [key for key in self.indexes if self.queries.get(key[0]) is None]:
            del self.indexes[key]
        for key in [key for key in self.gets if key[0] == doctype]:
            del self.gets[key]
        self.reports.clear()


_REPLICAS: dict[tuple[str, str, int, str], _Replica] = {}
_PERSON_REPLICA_LIMIT = 16
_SWEEPS = AsyncReadModelCache(max_entries=8)  # 只用它的“同时来的只算一次”，不存结果
_MAX_QUERIES = 4000            # 副本里最多留这么多个不同查询（按单号记的每张单各算一个），多了先丢最早的


def _remember(replica: _Replica, signature: str, doctype: str, rows: list[dict[str, Any]]) -> None:
    while len(replica.queries) >= _MAX_QUERIES:
        oldest = next(iter(replica.queries))
        del replica.queries[oldest]
        for key in [key for key in replica.indexes if key[0] == oldest]:
            del replica.indexes[key]
    replica.queries[signature] = (doctype, rows)


def _replica_for(client: Any) -> _Replica:
    # 连接池和事件循环绑定：同一循环里共用一份副本（测试每个用例一个新循环，互不串）。
    # 通用档案按本人凭证读的（replica_identity 非空）各自一份：本人权限读到的不给别人用（见 ErpClient.from_settings）。
    key = (str(getattr(client, "_base_url", "")), str(getattr(client, "_site", "")), id(asyncio.get_running_loop()),
           str(getattr(client, "replica_identity", "") or ""))
    replica = _REPLICAS.get(key)
    if replica is None:
        for stale in [item for item in _REPLICAS if item[:2] == key[:2] and item[3] == key[3] and item[2] != key[2]]:
            _REPLICAS.pop(stale, None)
        if key[3]:
            # 会话每次登录都换：本人那几份最多留这么多，最早建的先丢。
            people = [item for item in _REPLICAS if item[3]]
            for stale in people[:max(0, len(people) - _PERSON_REPLICA_LIMIT + 1)]:
                _REPLICAS.pop(stale, None)
        replica = _REPLICAS[key] = _Replica(key[:2])
    return replica


def _scope() -> dict[str, Any] | None:
    from backend.kernel.runtime.public import read_request_cache

    cache = read_request_cache()
    if cache is None or cache.get("erpnext_replica_off"):
        return None
    return cache


def in_read_scope() -> bool:
    return _scope() is not None


def note_write(client: Any) -> None:
    """交出一次写入：本请求后面的读改为直接问；副本下次读之前先跟一次。"""

    from backend.kernel.runtime.public import read_request_cache

    cache = read_request_cache()
    if cache is not None:
        cache["erpnext_replica_off"] = True
    for (base, site, _loop, _who), replica in list(_REPLICAS.items()):
        if (base, site) == (str(getattr(client, "_base_url", "")), str(getattr(client, "_site", ""))):
            replica.dirty = True


def _signature(doctype: str, params: dict[str, Any]) -> str:
    return json.dumps([doctype, params], sort_keys=True, ensure_ascii=False, default=str)


async def _newest(client: Any, doctype: str, since: str | None) -> list[dict[str, Any]]:
    params: dict[str, Any] = {"fields": json.dumps(["name", "modified"]), "order_by": "modified desc"}
    if since:
        params["filters"] = json.dumps([["modified", ">=", since]])
        params["limit_page_length"] = "0"
    else:
        params["limit_page_length"] = "1"
    payload = await client._send("GET", f"/api/resource/{doctype}", params=params)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), list):
        from .erpnext_client import LedgerUnavailable

        raise LedgerUnavailable(f"账本返回不完整：{doctype} 改动")
    return payload["data"]


def _back(stamp: str) -> str:
    try:
        moment = datetime.fromisoformat(str(stamp))
    except ValueError:
        return str(stamp)
    from datetime import timedelta

    return (moment - timedelta(seconds=_OVERLAP_SECONDS)).isoformat(sep=" ")


async def _follow(client: Any, replica: _Replica, doctype: str) -> bool:
    """它那边这类单在上次之后改过没有；改过返回 True 并挪水位。"""

    mark = replica.watermarks.get(doctype)
    if mark is None:
        rows = await _newest(client, doctype, None)
        replica.watermarks[doctype] = str(rows[0]["modified"]) if rows else "1970-01-01 00:00:00"
        replica.recent[doctype] = {(str(row["name"]), str(row["modified"])) for row in rows}
        return False
    rows = await _newest(client, doctype, _back(mark))
    seen = {(str(row["name"]), str(row["modified"])) for row in rows}
    changed = bool(seen - replica.recent.get(doctype, set()))
    replica.recent[doctype] = seen
    if rows:
        replica.watermarks[doctype] = max(str(row["modified"]) for row in rows)
    return changed


async def _sweep(client: Any, replica: _Replica, kinds: set[str], marker: Any, now: float) -> None:
    """各类单同时问一遍改过没有（原来一类一类排着问，到家里那台一个来回约 0.1 秒，十几类就一两秒）。

    中途有写入会再把 ``dirty`` 置上，下一次读再跟；哪一类问失败了，问到的改动照样作废，这一轮不算跟上过。"""

    replica.dirty = False
    ordered = sorted(kinds)
    results = await asyncio.gather(*(_follow(client, replica, kind) for kind in ordered), return_exceptions=True)
    changed = {kind for kind, hit in zip(ordered, results) if hit is True}
    for group in _LINKED_GROUPS:
        if changed & group:
            changed |= kinds & group
    for kind in changed:
        replica.drop(kind)
    failure = next((result for result in results if isinstance(result, BaseException)), None)
    if failure is not None:
        replica.dirty = True
        raise failure
    replica.marker, replica.checked_at = marker, now


async def _ensure_fresh(client: Any, replica: _Replica, scope: dict[str, Any], doctype: str) -> None:
    from backend.kernel.runtime.public import business_data_cache_version

    checked = scope.setdefault("erpnext_replica_checked", set())
    followed = scope.setdefault("erpnext_replica_followed", set())
    if scope.get("follow_external_reads") and replica.key not in followed:
        # 调用方要求这次读不比账本此刻落后（内核只读范围的 follow_external）：这次第一次读之前先跟一次，不按间隔省掉。
        followed.add(replica.key)
        replica.dirty = True
        checked.clear()
    if (replica.key, doctype) in checked:
        return
    now = time.monotonic()
    marker = business_data_cache_version()
    since = now - replica.checked_at
    if replica.dirty or (marker != replica.marker and since >= _MARKER_SECONDS) or since >= _FLOOR_SECONDS:
        kinds = replica.doctypes() | {doctype}
        for group in _LINKED_GROUPS:
            if kinds & group:
                kinds |= group
        # 同一进程里同时打开的几个接口共用一轮：已有一轮在跑就等它；这一轮不借谁的会话，发起方走了也跑完。
        await _SWEEPS.singleflight((replica.key,), lambda: _sweep(client, replica, kinds, marker, now), detached=True)
        if doctype not in replica.watermarks:
            await _follow(client, replica, doctype)
        checked.clear()
    elif doctype not in replica.watermarks:
        await _follow(client, replica, doctype)
    checked.add((replica.key, doctype))
    if now - replica.verified_at >= _VERIFY_SECONDS:
        replica.verified_at = now
        try:
            await _verify(client, replica)
        except Exception:  # noqa: BLE001 - 每天比一次出错不耽误这次读；比不成就把副本整份作废、下次重取
            logger.exception("erpnext replica daily verify failed")
            for doctype in replica.doctypes():
                replica.drop(doctype)


_CHILD_FIELD = re.compile(r"^\s*`tab([^`]+)`\.`?(\w+)`?\s+as\s+`?(\w+)`?\s*$", re.IGNORECASE)


def _batch_column(fields: list[Any], field: str) -> str | None:
    """“在这几个之中”筛的那一列在结果里叫什么；没取这一列（本机没法挑）返回 None。"""

    if "." not in field:
        return field if field in fields else None
    _table_field, _dot, column = field.partition(".")
    children = [match for item in fields if isinstance(item, str) and (match := _CHILD_FIELD.match(item))]
    # 子表条件和取的子表列是同一次连表（账本库同一张子表只连一次）；只认取了唯一一张子表的查询。
    if len({match.group(1) for match in children}) != 1:
        return None
    return next((match.group(3) for match in children if match.group(2) == column), None)


def _batched(params: dict[str, Any]) -> tuple[list[Any], int, str, list[Any]] | None:
    """有且只有一条“在这几个之中”：返回全部条件、它在第几条、本机按哪一列挑、挑哪些值。"""

    if params.get("or_filters") or str(params.get("limit_page_length")) != "0":
        return None
    filters = json.loads(params.get("filters") or "[]")
    ops = [str(item[1]).strip().lower() if isinstance(item, list) and len(item) == 3 else "" for item in filters]
    picks = [index for index, op in enumerate(ops) if op == "in" and isinstance(filters[index][2], list) and filters[index][2]]
    if len(picks) != 1 or "not in" in ops:
        return None
    field, _op, values = filters[picks[0]]
    column = _batch_column(json.loads(params["fields"]), str(field))
    if column is None or (column == "name" and params.get("order_by")):
        return None
    return filters, picks[0], column, values


def _match_key(value: Any) -> str:
    # 账本库的比法：不分大小写、不计尾随空格（数字和文字按同一写法比）
    return str(value).rstrip().casefold()


def _with_filters(params: dict[str, Any], filters: list[Any]) -> dict[str, Any]:
    base = {key: value for key, value in params.items() if key != "filters"}
    if filters:
        base["filters"] = json.dumps(filters)
    return base


async def read_list(client: Any, doctype: str, params: dict[str, Any],
                    load: Callable[[dict[str, Any]], Any]) -> list[dict[str, Any]] | None:
    """只读范围里的列表查询走副本；不在范围里返回 None（调用方直接问）。"""

    scope = _scope()
    if scope is None:
        return None
    replica = _replica_for(client)
    await _ensure_fresh(client, replica, scope, doctype)
    batched = _batched(params)
    if batched is None:
        signature = _signature(doctype, params)
        if signature not in replica.queries:
            _remember(replica, signature, doctype, await load(params))
        return deepcopy(replica.queries[signature][1])
    filters, pick, column, values = batched
    rest = filters[:pick] + filters[pick + 1:]
    base = _with_filters(params, rest)
    wanted = list(dict.fromkeys(_match_key(value) for value in values if value is not None))
    if column == "name":
        # 按单号：每张单记一份，缺的一次取齐；不整表取（单张可能很大，如切换分配单）
        def doc_signature(name: str) -> str:
            return _signature(doctype, _with_filters(base, rest + [[filters[pick][0], "=", name]]))

        missing = [name for name in wanted if doc_signature(name) not in replica.queries]
        if missing:
            original = {_match_key(value): value for value in values if value is not None}
            fetched = await load(_with_filters(params, rest + [[filters[pick][0], "in", [original[name] for name in missing]]]))
            grouped: dict[str, list[dict[str, Any]]] = {name: [] for name in missing}
            for row in fetched:
                grouped.setdefault(_match_key(row.get("name")), []).append(row)
            for name in missing:
                _remember(replica, doc_signature(name), doctype, grouped[name])
        return deepcopy([row for name in wanted for row in replica.queries[doc_signature(name)][1]])
    signature = _signature(doctype, base)
    if signature not in replica.queries:
        _remember(replica, signature, doctype, await load(base))
    rows = replica.queries[signature][1]
    index_key = (signature, f"in:{column}")
    if index_key not in replica.indexes:
        positions: dict[str, list[int]] = {}
        for position, row in enumerate(rows):
            if row.get(column) is not None:
                positions.setdefault(_match_key(row[column]), []).append(position)
        replica.indexes[index_key] = positions
    chosen = sorted({position for name in wanted for position in replica.indexes[index_key].get(name, ())})
    return deepcopy([rows[position] for position in chosen])


async def read_index(client: Any, doctype: str, params: dict[str, Any], load: Callable[[], Any], key: Callable[[dict[str, Any]], Any],
                     name: str) -> dict[Any, list[dict[str, Any]]] | None:
    """同一个查询按调用方给的键分好组（例如按来源身份）；结果只读、不复制，调用方不许改。"""

    scope = _scope()
    if scope is None:
        return None
    replica = _replica_for(client)
    await _ensure_fresh(client, replica, scope, doctype)
    signature = _signature(doctype, params)
    if signature not in replica.queries:
        _remember(replica, signature, doctype, await load())
    index_key = (signature, name)
    if index_key not in replica.indexes:
        grouped: dict[Any, list[dict[str, Any]]] = {}
        for row in replica.queries[signature][1]:
            grouped.setdefault(key(row), []).append(row)
        replica.indexes[index_key] = grouped
    return replica.indexes[index_key]


async def read_doc(client: Any, doctype: str, name: str, load: Callable[[], Any]) -> dict[str, Any] | None:
    scope = _scope()
    if scope is None:
        return None
    replica = _replica_for(client)
    await _ensure_fresh(client, replica, scope, doctype)
    if (doctype, name) not in replica.gets:
        replica.gets[(doctype, name)] = await load()
    return deepcopy(replica.gets[(doctype, name)])


async def read_report(client: Any, method: str, kwargs: dict[str, Any], load: Callable[[], Any]) -> Any:
    scope = _scope()
    if scope is None:
        return None
    replica = _replica_for(client)
    for doctype in READ_METHODS.get(method, _REPORT_DOCTYPES):
        await _ensure_fresh(client, replica, scope, doctype)
    replica.report_methods.add(method)
    signature = _signature(method, kwargs)
    if signature not in replica.reports:
        replica.reports[signature] = await load()
    return deepcopy(replica.reports[signature])


# ------------------------------------------------------------------ 每天全量比一次


async def _verify(client: Any, replica: _Replica) -> None:
    """副本里每个查询和它此刻整份重取逐项比；对不上的那类单作废、以重取的为准，记一条日志。"""

    problems: list[dict[str, str]] = []
    for signature, (doctype, rows) in list(replica.queries.items()):
        if signature not in replica.queries:
            continue
        _kind, params = json.loads(signature)
        fresh = await client._list_direct(doctype, params)
        if json.dumps(fresh, sort_keys=True, default=str) != json.dumps(rows, sort_keys=True, default=str):
            ours = {str(row.get("name")) for row in rows}
            theirs = {str(row.get("name")) for row in fresh}
            problems.append({"doctype": doctype, "only_in_replica": ",".join(sorted(ours - theirs))[:300],
                             "only_in_ledger": ",".join(sorted(theirs - ours))[:300],
                             "rows": f"{len(rows)}→{len(fresh)}"})
            replica.drop(doctype)
    if problems:
        logger.warning("erpnext replica mismatch: %s", problems)


__all__ = ["READ_METHODS", "in_read_scope", "note_write", "read_doc", "read_index",
           "read_list", "read_report"]
