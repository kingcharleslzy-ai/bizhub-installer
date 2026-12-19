"""Follow the authenticated Frappe list rooms and reconcile missed notifications."""

import asyncio
import json
import logging
from contextvars import Context
from time import monotonic
from urllib.parse import urlsplit

from backend.config import settings
from .erpnext_client import ErpClient

logger = logging.getLogger(__name__)
DOCUMENT_TYPES = ("ToDo", "Communication", "Comment", "Note", "Sales Invoice", "Delivery Note",
                  "Sales Order", "Item", "Item Group", "Payment Entry", "Purchase Invoice", "Stock Entry")
INTERVAL = 120
# 评论的推送只带单据类型，看不出挂在哪张单上：预生成报表每生成、删除一份，ERPNext 就记一条“附件／删除”评论，
# 夜里一阵就几十条，标记跟着一直变，冷快照和看板读口白白重算（12-05 正式站实测：41/42 条推送来自预生成报表）。
# 评论只按下面 120 秒对账里“挂在待办上的评论”的条数和最新一条算，不再听推送。
_RECONCILED_ONLY = frozenset({"Comment"})


async def _watermarks(erp):
    """各单据类型各自的水位，对账时只给真变了的类型记一次变动。"""
    comment_filter = [["reference_doctype", "=", "ToDo"]]

    async def count(kind, filters):
        return await erp.read_method_get("frappe.client.get_count", doctype=kind, filters=json.dumps(filters))

    kinds = [kind for kind in DOCUMENT_TYPES if kind != "Comment"]
    *latest, comment_latest, comment_count, open_todos = await asyncio.gather(
        *(erp.latest_modification(kind) for kind in kinds),
        erp.read_method("frappe.client.get_list", doctype="Comment", fields=["name", "creation"],
                        filters=comment_filter, order_by="creation desc, name desc", limit_page_length=1),
        count("Comment", comment_filter), count("ToDo", {"status": "Open"}),
    )
    marks = dict(zip(kinds, latest))
    marks["ToDo"] = (marks["ToDo"], open_todos)
    marks["Comment"] = (comment_latest, comment_count)
    return marks


class DocumentUpdates:
    def __init__(self):
        self.revision = 0
        self.connection = 0
        self.kinds = dict.fromkeys(DOCUMENT_TYPES, 0)
        self.checked_at = 0.0
        self.task = None
        self.ready = asyncio.Event()

    def version(self, kinds=()):
        """不给类型：任一类型变了就变；给了类型：只跟这几类。没连上或对账过期回 None。"""
        if not self.ready.is_set() or monotonic() - self.checked_at >= INTERVAL + 15:
            return None
        if not kinds:
            return self.revision
        return (self.connection, *(self.kinds[kind] for kind in kinds))

    def _changed(self, kind):
        self.revision += 1
        self.kinds[kind] += 1

    def start(self):
        if self.task is None or self.task.done():
            self.task = asyncio.create_task(self.follow(), context=Context())

    async def follow(self):
        from socketio import AsyncClient

        site = str(settings.erpnext_site or "").strip()
        url = str(settings.erpnext_base_url or "").rstrip("/")
        token = settings.erpnext_director_agent_api_token
        if not (url and site and token):
            return
        namespace = "/" + site
        while True:
            socket = AsyncClient(reconnection=False)
            gone = asyncio.Event()

            @socket.on("list_update", namespace=namespace)
            def changed(event):
                if (isinstance(event, dict) and event.get("doctype") in DOCUMENT_TYPES
                        and event["doctype"] not in _RECONCILED_ONLY):
                    self._changed(event["doctype"])

            @socket.on("disconnect", namespace=namespace)
            def disconnected(*_args):
                self.ready.clear()
                self.revision += 1
                gone.set()

            try:
                await socket.connect(url, headers={"Host": site, "Origin": f"{urlsplit(url).scheme}://{site}",
                                                   "Authorization": f"token {token}"},
                                     namespaces=[namespace], transports=["websocket"], wait_timeout=10)
                for kind in DOCUMENT_TYPES:
                    if kind not in _RECONCILED_ONLY:
                        await socket.emit("doctype_subscribe", kind, namespace=namespace)
                erp = ErpClient(base_url=url, site=site, token=token)
                previous = None
                while not gone.is_set():
                    current = await _watermarks(erp)
                    if gone.is_set():
                        break
                    if previous is None:
                        self.revision += 1
                    for kind in DOCUMENT_TYPES if previous is not None else ():
                        if current[kind] != previous[kind]:
                            self._changed(kind)
                    previous = current
                    self.checked_at = monotonic()
                    self.ready.set()
                    try:
                        await asyncio.wait_for(gone.wait(), timeout=INTERVAL)
                    except TimeoutError:
                        pass
            except Exception as exc:
                logger.warning("Control room realtime unavailable (%s)", type(exc).__name__)
            finally:
                self.ready.clear()
                self.revision += 1
                self.connection += 1
                await socket.shutdown()
            await asyncio.sleep(5)
