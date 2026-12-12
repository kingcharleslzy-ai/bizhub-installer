"""Scope machine credentials at the two HTTP entry points of the generic stack."""
from html import unescape
import json
import os
import re
import time
import secrets
from pathlib import Path

READABLE = ("Company", "Sales Invoice", "Sales Order", "Purchase Order", "Purchase Invoice",
            "Stock Entry", "Purchase Receipt", "Delivery Note", "Payment Entry", "Journal Entry")
SERVICE_FIELDS = {
    "ToDo": {"name", "status", "allocated_to", "description", "modified", "creation"},
    "Comment": {"name", "owner", "content", "comment_email", "creation", "reference_name", "reference_doctype", "comment_type"},
    "Communication": {"name", "bizhub_source_key", "subject", "sender_full_name", "content", "communication_date",
                      "creation", "message_id", "status", "modified", "bizhub_read_state", "bizhub_read_result",
                      "reference_doctype", "reference_name"},
}
LIST_METHOD = "/api/method/frappe.client.get_list"
COMMENT_METHOD = "frappe.desk.form.utils.add_comment"


def allowed_call(payload, tools):
    if not isinstance(payload, dict):
        return False
    if payload.get("method") in ("initialize", "notifications/initialized", "ping", "tools/list"):
        return True
    params = payload.get("params", {})
    if payload.get("method") != "tools/call" or not isinstance(params, dict) or params.get("name") not in tools:
        return False
    args = params.get("arguments", {})
    if not isinstance(args, dict):
        return False
    if params["name"] in ("trace_document_chain", "get_document", "list_documents", "count_documents"):
        return args.get("doctype") in READABLE and (
            args["doctype"] != "Company" or args.get("name") == os.environ["ERPNEXT_COMPANY"])
    return True


def service_list(frappe, request, kind, scope):
    """Support both native list transports. Never forward arbitrary query arguments."""
    from werkzeug.wrappers import Response

    args = frappe.form_dict
    try:
        fields = args.get("fields", ["name"])
        filters = args.get("filters") or []
        fields = json.loads(fields) if isinstance(fields, str) else fields
        filters = json.loads(filters) if isinstance(filters, str) else filters
        start = int(args.get("limit_start", 0))
        limit = int(args.get("limit_page_length", 0))
        order = args.get("order_by") or "creation asc"
        if (not isinstance(fields, list) or not fields or not set(fields) <= SERVICE_FIELDS[kind]
                or not isinstance(filters, list) or min(start, limit) < 0
                or not re.fullmatch(r"(?:creation|modified|name|communication_date|subject) (?:asc|desc)(?:, (?:name|creation) (?:asc|desc))?", order)):
            raise frappe.PermissionError
        for f in filters:
            if (not isinstance(f, list) or len(f) != 3 or f[0] not in SERVICE_FIELDS[kind]
                    or f[1] not in ("=", "!=", "in", "not in", "like", ">=", "<=", ">", "<")
                    or not all(isinstance(v, (str, int)) for v in (f[2] if isinstance(f[2], list) else [f[2]]))):
                raise frappe.PermissionError
    except (TypeError, ValueError):
        raise frappe.PermissionError from None
    rows = frappe.get_list(kind, filters=filters + scope, fields=fields, order_by=order,
                           limit_start=start, limit_page_length=limit) if scope else []
    key = "message" if request.path == LIST_METHOD else "data"
    return Response(frappe.as_json({key: rows}), mimetype="application/json")


def has_access(*, synthetic_read=False):
    try:
        lease = json.loads(Path("/run/bizhub/access.json").read_text())
        return time.time() < lease["expires"] or (synthetic_read and lease.get("synthetic") is True)
    except (OSError, ValueError, KeyError, TypeError):
        return False


def task_request(frappe, request, user):
    from frappe.desk.form.utils import add_comment
    from werkzeug.wrappers import Response

    def assigned(name):
        if not isinstance(name, str) or not name:
            raise frappe.PermissionError
        doc = frappe.get_doc("ToDo", name, for_update=True)
        if doc.allocated_to != user or doc.status != "Open" or not doc.has_permission("read"):
            raise frappe.PermissionError
        return doc

    args = frappe.form_dict
    scope = [["allocated_to", "=", user], ["status", "=", "Open"]]
    if request.method == "POST" and request.path == "/api/method/" + COMMENT_METHOD:
        if (not has_access() or set(args) != {"reference_doctype", "reference_name", "content", "comment_email", "comment_by"}
                or args.reference_doctype != "ToDo" or args.comment_email != user or args.comment_by != user
                or not isinstance(args.content, str) or not args.content.strip() or len(args.content) > 8192):
            raise frappe.PermissionError
        parent = assigned(args.reference_name)
        # Only the three assignment actions, or escaped plain text from the pinned preview.
        if "<" in args.content or ">" in args.content:
            match = re.fullmatch(r'<p data-bizhub-duty-tag="(claim|ask|note)" data-bizhub-duty="([^"<>]+)">'
                                 r'(?:[^<>]|<br>)+</p>', args.content)
            if not match:
                raise frappe.PermissionError
            try:
                meta = json.loads(unescape(match[2]))
            except ValueError:
                raise frappe.PermissionError from None
            if (not isinstance(meta, dict) or set(meta) != {"id", "t", "at", "version"}
                    or meta["t"] != match[1] or meta["version"] != str(parent.modified)):
                raise frappe.PermissionError
        doc = add_comment("ToDo", parent.name, args.content, user, user)
        return Response(frappe.as_json({"message": {"name": doc.name, "content": doc.content}}),
                        mimetype="application/json")
    if request.method == "POST" and request.path == LIST_METHOD:
        kind = args.get("doctype")
    elif request.method == "GET" and (match := re.fullmatch(r"/api/resource/(ToDo|Comment)(?:/([^/]+))?", request.path)):
        kind, name = match.groups()
        if name:
            if kind != "ToDo":
                raise frappe.PermissionError
            doc = assigned(name)
            return Response(frappe.as_json({"data": {f: doc.get(f) for f in SERVICE_FIELDS[kind]}}),
                            mimetype="application/json")
    else:
        raise frappe.PermissionError
    if kind == "Comment":
        names = frappe.get_list("ToDo", filters=scope, pluck="name", limit_page_length=0)
        scope = [["reference_doctype", "=", "ToDo"], ["reference_name", "in", names],
                 ["comment_type", "=", "Comment"]] if names else []
    elif kind != "ToDo":
        raise frappe.PermissionError
    return service_list(frappe, request, kind, scope)


def ingress_request(frappe, request):
    """Only received chat records for the configured groups, never a ledger operation."""
    from werkzeug.wrappers import Response

    groups = [g.strip() for g in os.environ.get("WECHAT_GROUPS", "").split(",") if g.strip()]
    args = frappe.form_dict
    path = "/api/resource/Communication"
    if not groups or not has_access():
        raise frappe.PermissionError
    fixed = {"communication_type": "Communication", "communication_medium": "Chat", "sent_or_received": "Received"}
    if ((request.method == "GET" and request.path == path) or
            (request.method == "POST" and request.path == LIST_METHOD and args.get("doctype") == "Communication")):
        return service_list(frappe, request, "Communication", [
            ["subject", "in", groups], ["bizhub_source_key", "like", "opening:wechat_messages:%"],
            *[[k, "=", v] for k, v in fixed.items()]])
    updates = {"status", "bizhub_read_state", "bizhub_read_result"}
    if request.method == "POST" and request.path == path and set(args) <= updates | set(fixed) | {
            "subject", "sender_full_name", "content", "communication_date", "message_id", "bizhub_source_key"}:
        doc = frappe.get_doc({"doctype": "Communication", **args})
        new = True
    elif request.method == "PUT" and (match := re.fullmatch(path + r"/([^/]+)", request.path)) and set(args) <= updates:
        doc = frappe.get_doc("Communication", match[1], for_update=True)
        doc.update(args)
        new = False
    else:
        raise frappe.PermissionError
    if (doc.subject not in groups or any(doc.get(k) != v for k, v in fixed.items())
            or not re.fullmatch(r"opening:wechat_messages:[0-9]+", doc.get("bizhub_source_key") or "")):
        raise frappe.PermissionError
    if new:
        doc.insert()
    else:
        doc.save()
    return Response(frappe.as_json({"data": {"name": doc.name, "status": doc.status}}), mimetype="application/json")


def ledger(environ, start_response):
    """Use native Frappe authentication, permissions and MCP transport. No server scripts."""
    import frappe
    import frappe.app as web
    from werkzeug.wrappers import Request, Response

    request = Request(environ)
    mcp = request.path.rstrip("/") == "/api/v2/mcp"
    identify = request.path == "/api/method/frappe.auth.get_logged_user"
    if "HTTP_AUTHORIZATION" not in environ and not mcp and not identify:
        return web.application(environ, start_response)
    try:
        web.init_request(request)
        web.validate_auth()
        user = frappe.session.user
        site = frappe.local.site
        roles = {r.role for r in frappe.get_doc("User", user).roles}
        if frappe.form_dict.cmd or user == "Guest":
            raise frappe.PermissionError
        if identify and request.method in ("GET", "POST"):
            response = frappe.api.handle(request)
            frappe.cache.set_value("bizhub:verified:" + user, user, expires_in_sec=10)
        elif user == f"bizhub-task@{site}" and roles == {"BizHub 任务服务"}:
            response = task_request(frappe, request, user)
        elif user == f"bizhub-ingress@{site}" and roles == {"BizHub 收件服务"}:
            response = ingress_request(frappe, request)
        elif user == f"bizhub-gateway@{site}" and roles == {"BizHub 身份核验"} and request.method == "GET":
            match = re.fullmatch(r"/api/resource/User/([^/]+)", request.path)
            if not match or frappe.cache.get_value("bizhub:verified:" + match[1]) != match[1]:
                raise frappe.PermissionError
            profile = frappe.get_doc("User", match[1])
            profile.check_permission("read")
            data = {"name": profile.name, "enabled": profile.enabled, "full_name": profile.full_name,
                    "roles": [{"role": row.role} for row in profile.roles]}
            response = Response(frappe.as_json({"data": data}), mimetype="application/json")
        elif roles == {"BizHub 只读查询"}:
            if mcp:
                if not allowed_call(request.get_json(), {"get_document", "list_documents", "count_documents",
                                                        "get_doctype_schema", "search_doctypes"}):
                    raise frappe.PermissionError
            else:
                route = re.fullmatch(r"/api/(?:resource|v2/document)/([^/]+)(?:/([^/]+))?/?", request.path)
                if (request.method != "GET" or not route or route[1] not in READABLE
                        or "run_method" in frappe.form_dict or "method" in frappe.form_dict
                        or (route[1] == "Company" and route[2] != os.environ["ERPNEXT_COMPANY"])):
                    raise frappe.PermissionError
            response = frappe.api.handle(request)
        else:
            raise frappe.PermissionError
        web.sync_database()
    except frappe.PermissionError:
        if getattr(frappe.local, "db", None):
            frappe.db.rollback()
        response = Response('{"error":"Permission denied by service role"}', 403, mimetype="application/json")
    except Exception as exc:
        if getattr(frappe.local, "db", None):
            frappe.db.rollback()
        response = web.handle_exception(exc)
    finally:
        frappe.destroy()
    return response(environ, start_response)


def gateway():
    from backend.main import app
    from starlette.requests import Request
    from starlette.responses import Response

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"].rstrip("/")
            if path in ("/_access", "/_read_access"):
                active = has_access(synthetic_read=path == "/_read_access")
                return await Response(status_code=204 if active else 403)(scope, receive, send)
            if path == "/api/bots/mcp" and scope["method"] == "POST":
                req = Request(scope, receive)
                secret = os.environ.get("ERPNEXT_READER_AGENT_API_TOKEN")
                if not secret or not secrets.compare_digest(req.headers.get("authorization", "").encode(),
                                                            ("token " + secret).encode()):
                    return await Response(status_code=403)(scope, receive, send)
                body = await req.body()
                try:
                    payload = json.loads(body)
                except ValueError:
                    return await Response(status_code=400)(scope, receive, send)
                if not allowed_call(payload, {"trace_document_chain", "erp_search_reports", "erp_get_report_meta",
                                              "readonly_compute"}):
                    return await Response('{"error":"Permission denied by service role"}', 403,
                                          media_type="application/json")(scope, receive, send)
                original = receive

                async def replay():
                    nonlocal body
                    if body is None:
                        return await original()
                    data, body = body, None
                    return {"type": "http.request", "body": data, "more_body": False}

                receive = replay
        return await app(scope, receive, send)

    return guarded


async def record_note(erp, name, text):
    """Only plain-text comments. No action envelopes, task creation or owner replies."""
    from html import escape
    safe = escape(text.strip())[:8000]
    if not safe:
        raise ValueError("missing duty result")
    user = os.environ["ERPNEXT_DUTY_TASK_USER"]
    note = await erp.call(COMMENT_METHOD, reference_doctype="ToDo", reference_name=name, content=safe,
                          comment_email=user, comment_by=user)
    rows = await erp.list("Comment", fields=["name", "reference_name", "content"],
                          filters=[["name", "=", note["name"]]], live=True)
    if len(rows) != 1 or rows[0]["reference_name"] != name or rows[0]["content"] != note["content"]:
        raise RuntimeError("could not verify assigned task comment")


async def duty_cycle(erp):
    """Bind the pinned API worker's existing hooks to the public, assignment-only board."""
    from backend.modules.platform.agent_runtime.cloud_duty_worker import run_cloud_duty_cycle_once
    from backend.architecture.profile_registry import get_runtime_registry

    async def assigned(_session, *, action, preview):
        nonlocal pending
        if action != "next" or not preview:
            raise PermissionError
        user = await erp.read_method("frappe.auth.get_logged_user")
        if user != os.environ["ERPNEXT_DUTY_TASK_USER"]:
            raise PermissionError
        tasks = await erp.list("ToDo", fields=["name", "description", "allocated_to", "modified"],
                               filters=[["status", "=", "Open"]], order_by="creation asc, name asc", live=True)
        comments = await erp.list("Comment", fields=["reference_name", "comment_email"],
                                  filters=[["comment_type", "=", "Comment"]], live=True)
        answered = {c["reference_name"] for c in comments if c["comment_email"] == user}
        pending = next((t for t in tasks if t["allocated_to"] == user and t["name"] not in answered), None)
        if not pending:
            return {"status": "empty"}
        if not has_access():
            raise PermissionError("no live duty lease")
        return {"status": "preview", "task_id": pending["name"]}

    async def advise(**_):
        # The image's default tools include accounting actions and private sources.
        # Do not expose them to the model or persist its response in the status file.
        import asyncio
        from agno.agent import Agent
        resolve = get_runtime_registry().resolve_capability
        module = "platform.agent_interface.composition"
        primary, fallback = resolve(module, "resolve_bot_route_configs")("duty-desk")
        model = resolve(module, "build_routed_agno_model")(
            agent_id="duty-desk", agent_label="云端值班台", primary_config=primary,
            fallback_config=fallback, track_activity=True)
        agent = Agent(name="cloud-duty-desk", model=model, tools=[], markdown=False,
                      instructions="只根据这张待办给出简短处理建议。资料不全请说明还缺什么。不能替人操作或授权。")
        reply = await asyncio.wait_for(agent.arun(str(pending["description"])[:8000]), timeout=600)
        if not isinstance(reply.content, str) or not reply.content.strip():
            raise ValueError("no duty note")
        current = await erp.list("ToDo", fields=["modified"], filters=[["name", "=", pending["name"]],
                                 ["status", "=", "Open"]], live=True)
        if len(current) != 1 or current[0]["modified"] != pending["modified"]:
            raise RuntimeError("assignment changed")
        await record_note(erp, pending["name"], reply.content)
        return "comment verified"

    async def report_failure(_session, **_):
        # The worker already stores the failure locally. There is no global heartbeat ToDo.
        return

    pending = None
    return await run_cloud_duty_cycle_once(track_override="agno_api", duty_board_fn=assigned,
                                           agno_runner_fn=advise, heartbeat_fn=report_failure)


async def duty():
    import asyncio
    from backend import worker_main as worker
    from backend.modules.platform.operations.erpnext_client import ErpClient

    # Only preview.3 uses this adapter. Never clear or run through a persisted pause.
    path = Path(os.environ["BIZHUB_CLOUD_DUTY_STATUS_PATH"])
    if path.exists():
        state = json.loads(path.read_bytes())
        if state.get("status") in {"blocked", "paused", "error"} or state.get("auth_expired"):
            raise RuntimeError("review the paused duty status before resuming")
    await worker.ensure_live_database_ready()
    worker.initialize_runtime()
    stop = asyncio.Event()
    worker.install_shutdown_signal_handlers(asyncio.get_running_loop(), stop.set)
    client = ErpClient(base_url=os.environ["ERPNEXT_BASE_URL"], site=os.environ["ERPNEXT_SITE"],
                       token=os.environ["ERPNEXT_DUTY_TASK_API_TOKEN"])
    try:
        while not stop.is_set():
            result = await duty_cycle(client)
            if result.get("status") == "error" and result.get("model_invoked"):
                # Keep the failed state visible. Do not repeatedly charge for the same task.
                await stop.wait()
                break
            try:
                await asyncio.wait_for(stop.wait(), timeout=120)
            except TimeoutError:
                pass
    finally:
        await client.close()
        await worker.dispose_live_database()


if __name__ == "__main__":
    import asyncio
    asyncio.run(duty())
