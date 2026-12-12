"""Scope machine credentials at the two HTTP entry points of the generic stack."""
import json
import os
import re
import time
import secrets
from pathlib import Path

READABLE = ("Company", "Sales Invoice", "Sales Order", "Purchase Order", "Purchase Invoice",
            "Stock Entry", "Purchase Receipt", "Delivery Note", "Payment Entry", "Journal Entry")
TASK_FIELDS = {
    "ToDo": {"name", "bizhub_todo_key", "status", "allocated_to", "description", "modified", "creation",
             "bizhub_attention_since", "bizhub_watch_reason", "reference_type", "reference_name"},
    "Comment": {"name", "content", "comment_email", "creation", "reference_name", "reference_doctype", "comment_type"},
}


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


def task_request(frappe, request, user):
    """Always constrain the parent row, even when reading a list of comments."""
    from werkzeug.wrappers import Response

    def deny():
        raise frappe.PermissionError

    def assigned(name):
        if not isinstance(name, str) or not name:
            deny()
        doc = frappe.get_doc("ToDo", name, for_update=True)
        if doc.allocated_to != user or not doc.has_permission("read"):
            deny()
        return doc

    # The pinned board serializes comments as actions. Decode only comments on
    # assigned tasks here. Never dispatch that envelope to the accounting RPC.
    if request.path == "/api/method/bizhub_erp.ledger_apply.apply" and request.method == "POST":
        envelope = json.loads(frappe.form_dict.payload)
        if set(envelope) != {"actions", "preview"} or envelope["preview"] is not False:
            deny()
        actions = envelope["actions"]
        if not isinstance(actions, list) or not 0 < len(actions) <= 20:
            deny()
        for action in actions:
            if (set(action) != {"op", "doctype", "name", "note"} or action["op"] != "comment"
                    or action["doctype"] != "ToDo" or not isinstance(action["note"], str)):
                deny()
            assigned(action["name"]).add_comment("Comment", text=action["note"])
        return Response('{"message":{"status":"applied"}}', mimetype="application/json")

    match = re.fullmatch(r"/api/resource/(ToDo|Comment)(?:/([^/]+))?", request.path)
    if not match:
        deny()
    kind, name = match.groups()
    args = frappe.form_dict
    if request.method == "GET" and not name:
        fields = json.loads(args.get("fields", '["name"]'))
        filters = json.loads(args.get("filters", "[]"))
        order = args.get("order_by", "creation asc")
        if not isinstance(fields, list) or not fields or not set(fields) <= TASK_FIELDS[kind]:
            deny()
        if not isinstance(filters, list) or any(not isinstance(f, list) or len(f) != 3 or f[0] not in TASK_FIELDS[kind]
                                               or f[1] not in ("=", "!=", "in", "like", ">=", "<=", ">", "<", "not like", "is") or (f[1] == "is" and f[2] != "set")
                                               for f in filters):
            deny()
        if not re.fullmatch(r"(?:creation|modified|name) (?:asc|desc)(?:, name (?:asc|desc))?", order):
            deny()
        if kind == "ToDo":
            filters.append(["allocated_to", "=", user])
        else:
            names = frappe.get_list("ToDo", filters={"allocated_to": user}, pluck="name", limit_page_length=0)
            if not names:
                return Response(json.dumps({"data": []}), mimetype="application/json")
            filters.extend([["reference_doctype", "=", "ToDo"], ["reference_name", "in", names]])
        rows = frappe.get_list(kind, filters=filters, fields=fields, order_by=order, limit_page_length=0)
        return Response(frappe.as_json({"data": rows}), mimetype="application/json")
    if kind == "ToDo" and name:
        doc = assigned(name)
        if request.method == "PUT" and set(args) == {"status"} and args.status in ("Open", "Closed"):
            doc.status = args.status
            doc.save()
        elif request.method != "GET":
            deny()
    elif kind == "Comment" and not name and request.method == "POST":
        if set(args) != {"reference_doctype", "reference_name", "content"} or args.reference_doctype != "ToDo":
            deny()
        parent = assigned(args.reference_name)
        if not isinstance(args.content, str) or not args.content.strip():
            deny()
        doc = parent.add_comment("Comment", text=args.content)
    else:
        deny()
    return Response(frappe.as_json({"data": {f: doc.get(f) for f in TASK_FIELDS[kind]}}), mimetype="application/json")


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
                try:
                    lease = json.loads(Path("/run/bizhub/access.json").read_text())
                    active = time.time() < lease["expires"] or (
                        path == "/_read_access" and lease.get("synthetic") is True)
                except (OSError, ValueError, KeyError, TypeError):
                    active = False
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
