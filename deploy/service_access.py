"""Scope machine credentials and offsite backup lease at the two HTTP entry points of the generic stack."""
from datetime import datetime
from html import unescape
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import time
from urllib.parse import urlsplit

BACKUP_LEASE_SECONDS = 259200
BACKUP_WARN_SECONDS = 86400
RESERVED_SERVICE_SLUGS = frozenset({"bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway"})
READONLY_AUTH_METHODS = frozenset({"login", "logout"})
READONLY_AUTH_PATHS = frozenset({"/api/auth/login", "/api/auth/logout"})
READONLY_FRAPPE_METHODS = frozenset({
    "frappe.auth.get_logged_user", "frappe.client.get_list", "frappe.client.get_count", "frappe.client.get_value",
    "frappe.client.get", "frappe.client.get_single_value", "frappe.client.has_permission", "frappe.desk.query_report.run",
    "frappe.desk.query_report.get_script", "frappe.desk.reportview.get", "frappe.desk.reportview.get_count",
    "frappe.desk.form.load.getdoc", "frappe.desk.form.load.get_docinfo", "frappe.desk.form.load.getdoctype",
    "frappe.desk.form.linked_with.get", "frappe.desk.search.search_link",
})
READONLY_MCP_TOOLS = frozenset({"get_document", "list_documents", "count_documents", "get_doctype_schema",
                                "search_doctypes", "get_method_schema", "search_methods", "list_document_methods"})
HEARTBEAT_TODO_KEY = "duty:desk:consumer-heartbeat"
SERVICE_FIELDS = {
    "ToDo": {"name", "bizhub_todo_key", "status", "allocated_to", "description", "modified", "creation"},
    "Comment": {"name", "owner", "content", "comment_email", "creation", "reference_name", "reference_doctype", "comment_type"},
    "Communication": {"name", "bizhub_source_key", "subject", "sender_full_name", "content", "communication_date",
                      "creation", "message_id", "status", "modified", "bizhub_read_state", "bizhub_read_result",
                      "reference_doctype", "reference_name"},
}
LIST_METHOD = "/api/method/frappe.client.get_list"
COMMENT_METHOD = "frappe.desk.form.utils.add_comment"
DIRECT_INBOX = "bizhub:submissions"


def _normalized_method(path: str) -> str | None:
    clean = path.rstrip("/")
    for prefix in ("/api/method/", "/api/v2/method/"):
        if clean.startswith(prefix):
            return clean.removeprefix(prefix)
    return None


def _is_readonly_auth(path: str) -> bool:
    clean = path.rstrip("/")
    return clean in READONLY_AUTH_PATHS or _normalized_method(clean) in READONLY_AUTH_METHODS


def _is_readonly_rpc_post(method: str, path: str) -> bool:
    return method == "POST" and _normalized_method(path) in READONLY_FRAPPE_METHODS


def _is_readonly_mcp_payload(payload: object) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("method") in ("initialize", "notifications/initialized", "ping", "tools/list", "server/discover"):
        return True
    params = payload.get("params")
    if payload.get("method") != "tools/call" or not isinstance(params, dict):
        return False
    name = params.get("name")
    if name in READONLY_MCP_TOOLS:
        return True
    args = params.get("arguments")
    return name == "call_method" and isinstance(args, dict) and args.get("method") in READONLY_FRAPPE_METHODS


def service_list(frappe, request, kind, scope):
    """Support both native list transports. Never forward arbitrary query arguments."""
    from werkzeug.wrappers import Response

    args = frappe.form_dict
    try:
        fields = args.get("fields", ["name"])
        filters = args.get("filters") or []
        fields = json.loads(fields) if isinstance(fields, str) else fields
        filters = json.loads(filters) if isinstance(filters, str) else filters
        if isinstance(filters, dict):
            filters = [[k, v[0], v[1]] if isinstance(v, list) and len(v) == 2 else [k, "=", v] for k, v in filters.items()]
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


def _read_access_record():
    try:
        lease = json.loads(Path("/run/bizhub/access.json").read_text())
        return lease if isinstance(lease, dict) else None
    except (OSError, ValueError):
        return None


def has_access(*, synthetic_read=False, direct=False, expected_expiry=None):
    try:
        lease = _read_access_record()
        if not lease or lease.get("frozen") is True:
            return False
        expires = lease["expires"]
        if type(expires) not in (float, int) or not math.isfinite(expires):
            return False
        if expected_expiry is not None:
            return expires == expected_expiry and time.time() < expires
        return time.time() < expires or (lease.get("synthetic") is True and (
            synthetic_read or (direct and lease.get("sample_direct") is True)))
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def has_readonly_grace() -> bool:
    lease = _read_access_record()
    exp = lease.get("expires") if lease and lease.get("frozen") is not True else None
    return bool(lease and lease.get("ever_live") is True and type(exp) in (int, float) and math.isfinite(exp) and exp > 0)


def public_backup_status():
    """Never expose a receipt or a cached positive result after expiry, freeze or restore."""
    lease = _read_access_record()
    try:
        record = json.loads(Path("/run/bizhub/backup.json").read_bytes())
        status, point = record["status"], record["recovery_point"]
        point_ts = datetime.fromisoformat(point).timestamp() if point else None
        expiry = point_ts + BACKUP_LEASE_SECONDS if point_ts is not None else None
        if status in ("ok", "failed", "unverified", "recovered_paused"):
            verified = (status == "ok" and record.get("offsite_verified") is True and record.get("rehearsal") is False
                        and expiry is not None and has_access(expected_expiry=expiry))
            overdue_24h = bool(point_ts is not None and (time.time() - point_ts) >= BACKUP_WARN_SECONDS)
            ever_live = (lease is None or lease.get("ever_live") is True or record.get("offsite_verified") is True
                         or (type(lease.get("expires")) in (int, float) and math.isfinite(lease["expires"]) and lease["expires"] > 0))
            stage = ("recovered_paused" if status == "recovered_paused" else "live" if has_access()
                     else "backup_lease_expired" if ever_live else "backup_pending_drill" if point else "new_install")
            return {
                "status": "failed" if (status == "ok" and stage == "live" and overdue_24h) else status,
                "gap": "since recovery_point" if status == "ok" else "unknown", "recovery_point": point,
                "rehearsal": record.get("rehearsal") is True, "offsite_verified": verified, "site_stage": stage,
                "backup_overdue": bool(stage in ("live", "backup_lease_expired") and overdue_24h),
                "read_only_degraded": bool(stage == "backup_lease_expired" and has_readonly_grace()),
            }
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return {"status": "unverified", "gap": "unknown", "recovery_point": None,
            "offsite_verified": False, "site_stage": "backup_lease_expired",
            "backup_overdue": False, "read_only_degraded": False}


def _valid_duty_comment_html(content: str, expected_version: str | None) -> tuple[str, dict] | None:
    match = re.fullmatch(r'<p data-bizhub-duty-tag="(claim|release|note|ask|rerun|result|consumer_heartbeat|duty_control)" '
                         r'data-bizhub-duty="([^"<>]+)">(?:[^<>]|<br>)+</p>', content)
    if not match:
        return None
    try:
        meta = json.loads(unescape(match[2]))
    except ValueError:
        return None
    tag = match[1]
    if not isinstance(meta, dict) or meta.get("t") != tag:
        return None
    if expected_version is None:
        return (tag, meta) if tag in {"consumer_heartbeat", "duty_control"} else None
    base = {"id", "t", "at", "version"}
    allowed = {"claim": base, "release": base, "note": base, "ask": base | {"suggestions"},
               "rerun": base | {"hint", "source_message_ids"}, "result": base | {"outcome"}}.get(tag)
    if (not allowed or not isinstance(meta.get("id"), str) or not isinstance(meta.get("at"), str)
            or meta.get("version") != expected_version or not set(meta) <= allowed):
        return None
    return tag, meta


def task_request(frappe, request, user):
    from frappe.desk.form.utils import add_comment
    from werkzeug.wrappers import Response

    if not has_access():
        raise frappe.PermissionError

    def assigned(name):
        if not isinstance(name, str) or not name:
            raise frappe.PermissionError
        doc = frappe.get_doc("ToDo", name, for_update=True)
        if doc.allocated_to != user or doc.status != "Open" or not doc.has_permission("read"):
            raise frappe.PermissionError
        return doc

    def heartbeat_todo(name):
        if not isinstance(name, str) or not name:
            raise frappe.PermissionError
        doc = frappe.get_doc("ToDo", name)
        if doc.allocated_to != user or getattr(doc, "bizhub_todo_key", None) != HEARTBEAT_TODO_KEY:
            raise frappe.PermissionError
        return doc

    args, open_scope = frappe.form_dict, [["allocated_to", "=", user], ["status", "=", "Open"]]
    if request.method == "POST" and _normalized_method(request.path) == COMMENT_METHOD:
        if (set(args) != {"reference_doctype", "reference_name", "content", "comment_email", "comment_by"}
                or args.reference_doctype != "ToDo" or args.comment_email != user or args.comment_by != user
                or not isinstance(args.content, str) or not args.content.strip() or len(args.content) > 16384):
            raise frappe.PermissionError
        parent = assigned(args.reference_name)
        if ("<" in args.content or ">" in args.content) and not _valid_duty_comment_html(args.content, str(parent.modified)):
            raise frappe.PermissionError
        doc = add_comment("ToDo", parent.name, args.content, user, user)
        return Response(frappe.as_json({"message": {"name": doc.name, "content": doc.content}}), mimetype="application/json")
    if request.method == "POST" and request.path == "/api/resource/ToDo":
        req_fields = ("allocated_to", "bizhub_todo_key", "status", "description")
        if (set(args) - {"cmd"} != set(req_fields) or args.get("allocated_to") != user
                or args.get("bizhub_todo_key") != HEARTBEAT_TODO_KEY or args.get("status") != "Closed"
                or args.get("description") != "后台任务心跳"):
            raise frappe.PermissionError
        doc = frappe.get_doc({"doctype": "ToDo", **{k: args[k] for k in req_fields}}).insert(ignore_permissions=True)
        return Response(frappe.as_json({"data": {"name": doc.name, "status": doc.status}}), mimetype="application/json")
    if request.method == "PUT" and (match := re.fullmatch(r"/api/resource/ToDo/([^/]+)", request.path)):
        if set(args) - {"cmd", "doctype", "name"} != {"status"} or args.get("status") != "Closed":
            raise frappe.PermissionError
        parent = assigned(match[1])
        latest = frappe.get_list("Comment", filters=[["reference_doctype", "=", "ToDo"], ["reference_name", "=", parent.name],
                                 ["comment_type", "=", "Comment"], ["owner", "=", user]],
                                 fields=["content"], order_by="creation desc", limit_page_length=1)
        parsed = _valid_duty_comment_html(str(latest[0].get("content") or ""), str(parent.modified)) if latest else None
        if not parsed or parsed[0] != "result" or parsed[1].get("outcome") in {"handoff_dev", "waiting_owner"}:
            raise frappe.PermissionError
        parent.status = "Closed"
        parent.save(ignore_permissions=True)
        return Response(frappe.as_json({"data": {"name": parent.name, "status": parent.status}}), mimetype="application/json")
    if request.method == "POST" and request.path == "/api/resource/Comment":
        if (set(args) - {"cmd"} != {"reference_doctype", "reference_name", "comment_type", "content"}
                or args.get("reference_doctype") != "ToDo" or args.get("comment_type") != "Comment"
                or not isinstance(args.get("content"), str) or not _valid_duty_comment_html(args["content"], None)):
            raise frappe.PermissionError
        hb = heartbeat_todo(args.get("reference_name"))
        doc = frappe.get_doc({"doctype": "Comment", "reference_doctype": "ToDo", "reference_name": hb.name,
                              "comment_type": "Comment", "content": args["content"]}).insert(ignore_permissions=True)
        return Response(frappe.as_json({"data": {"name": doc.name, "content": doc.content}}), mimetype="application/json")
    if request.method == "PUT" and (match := re.fullmatch(r"/api/resource/Comment/([^/]+)", request.path)):
        if (set(args) - {"cmd", "doctype", "name"} != {"content"}
                or not isinstance(args.get("content"), str) or not _valid_duty_comment_html(args["content"], None)):
            raise frappe.PermissionError
        doc = frappe.get_doc("Comment", match[1], for_update=True)
        if doc.owner != user or doc.reference_doctype != "ToDo" or doc.comment_type != "Comment":
            raise frappe.PermissionError
        heartbeat_todo(doc.reference_name)
        doc.content = args["content"]
        doc.save(ignore_permissions=True)
        return Response(frappe.as_json({"data": {"name": doc.name, "content": doc.content}}), mimetype="application/json")
    if request.method == "POST" and _normalized_method(request.path) == "frappe.client.get_list":
        kind = args.get("doctype")
    elif request.method == "GET" and (match := re.fullmatch(r"/api/resource/(ToDo|Comment)(?:/([^/]+))?", request.path)):
        kind, name = match.groups()
        if name:
            if kind != "ToDo":
                raise frappe.PermissionError
            doc = assigned(name)
            return Response(frappe.as_json({"data": {f: doc.get(f) for f in SERVICE_FIELDS[kind]}}), mimetype="application/json")
    else:
        raise frappe.PermissionError
    scope = list(open_scope)
    if kind == "ToDo":
        raw = args.get("filters") or []
        parsed = (json.loads(raw) if isinstance(raw, str) else raw) if raw else []
        if (isinstance(parsed, dict) and parsed.get("bizhub_todo_key") == HEARTBEAT_TODO_KEY) or (
            isinstance(parsed, list) and any(isinstance(f, list) and len(f) == 3 and (
                f[:3] == ["bizhub_todo_key", "=", HEARTBEAT_TODO_KEY] or f[:3] == ["status", "=", "Closed"]) for f in parsed)):
            scope = [["allocated_to", "=", user]]
    elif kind == "Comment":
        names = (frappe.get_list("ToDo", filters=open_scope, pluck="name", limit_page_length=0)
                 + frappe.get_list("ToDo", filters=[["allocated_to", "=", user], ["bizhub_todo_key", "=", HEARTBEAT_TODO_KEY]], pluck="name", limit_page_length=0))
        scope = [["reference_doctype", "=", "ToDo"], ["reference_name", "in", names], ["comment_type", "=", "Comment"]] if names else []
    else:
        raise frappe.PermissionError
    return service_list(frappe, request, kind, scope)


def unique_company(frappe, company):
    rows = frappe.get_list("Company", fields=["name"], limit_page_length=2)
    if rows != [{"name": company}]:
        raise frappe.PermissionError
    return rows


def direct_request(frappe, request):
    """Only the web service can enter this inbox. No group, mail or ledger writes."""
    from werkzeug.wrappers import Response

    def reply(key, value):
        return Response(frappe.as_json({key: value}), mimetype="application/json")

    args = frappe.form_dict
    company = os.environ["ERPNEXT_COMPANY"]
    user = frappe.session.user
    if not company or not has_access(direct=True):
        raise frappe.PermissionError
    if request.method == "GET" and request.path == LIST_METHOD:
        if args != {"doctype": "Company", "fields": '["name"]', "limit_page_length": "2"}:
            raise frappe.PermissionError
        return reply("message", unique_company(frappe, company))

    fixed = {"communication_type": "Communication", "communication_medium": "Chat", "sent_or_received": "Received",
             "reference_doctype": "Company", "reference_name": company, "subject": DIRECT_INBOX}
    path = "/api/resource/Communication"
    listing = request.method == "POST" and request.path == LIST_METHOD
    if (listing and args.get("doctype") == "Communication") or (request.method == "GET" and request.path == path):
        if not args.get("filters"):
            raise frappe.PermissionError
        return service_list(frappe, request, "Communication", [
            ["owner", "=", user], ["message_id", "like", "bizhub:direct:%"],
            ["bizhub_source_key", "like", "opening:wechat_messages:%"], *[[k, "=", v] for k, v in fixed.items()]])

    def source_of(doc):
        try:
            result = json.loads(doc.bizhub_read_result)
            source = result["source"]
            identity = dict(channel="direct", tenant=company, connection=frappe.local.site, trust="evidence_only",
                            conversation=doc.sender_full_name, sender=doc.sender_full_name, external_id=source["external_id"])
            external = "bizhub:direct:" + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            if (not doc.sender_full_name or not re.fullmatch(r"[a-zA-Z0-9._-]{1,128}", source["external_id"])
                    or any(source[k] != v for k, v in identity.items()) or doc.message_id != external
                    or any(doc.get(k) != v for k, v in fixed.items())
                    or not re.fullmatch(r"opening:wechat_messages:[0-9]+", doc.bizhub_source_key)
                    or result.get("msg_type") != "submission" or not isinstance(source["media"], list)
                    or source["media_status"] not in {"pending", "ready", "recalled"} or len(source["media"]) > 10):
                raise frappe.PermissionError
            return source
        except (ValueError, KeyError, TypeError):
            raise frappe.PermissionError from None

    def parent(name, *, write=False):
        if not isinstance(name, str) or not name:
            raise frappe.PermissionError
        doc = frappe.get_doc("Communication", name, for_update=write)
        doc.check_permission("write" if write else "read")
        if doc.owner != user:
            raise frappe.PermissionError
        return doc, source_of(doc)

    def attachment(name, owner=None):
        if not isinstance(name, str) or not name:
            raise frappe.PermissionError
        file = frappe.get_doc("File", name)
        file.check_permission("read")
        if (file.owner != user or file.is_private != 1 or file.attached_to_doctype != "Communication"
                or not re.fullmatch(r"/private/files/[^/\\]+", file.file_url or "")
                or (owner and file.attached_to_name != owner)):
            raise frappe.PermissionError
        if not owner:
            parent(file.attached_to_name)
        return file

    if listing and args.get("doctype") == "File":
        fields = args.get("fields")
        filters = args.get("filters")
        limit = args.get("limit_page_length")
        if (set(args) != {"doctype", "fields", "filters", "limit_page_length"}
                or type(limit) is not int or not isinstance(filters, list) or len(filters) not in (3, 4)
                or any(not isinstance(f, list) or len(f) != 3 or f[:2] != [key, "="]
                       for f, key in zip(filters, ("attached_to_doctype", "attached_to_name", "is_private", "content_hash")))
                or filters[0][2] != "Communication" or type(filters[2][2]) is not int or filters[2][2] != 1):
            raise frappe.PermissionError
        if len(filters) == 3:
            if fields != ["name", "file_name", "content_hash"] or limit != 11:
                raise frappe.PermissionError
        elif (fields != ["name"] or limit != 1 or not isinstance(filters[3][2], str)
              or not re.fullmatch(r"[0-9a-f]{32}", filters[3][2])):
            raise frappe.PermissionError
        parent(filters[1][2])
        return reply("message", frappe.get_list("File", fields=fields, filters=[
            *filters, ["owner", "=", user]], limit_page_length=limit))
    if request.method == "POST" and request.path == "/api/method/upload_file":
        if (args != {"doctype": "Communication", "docname": args.get("docname"), "is_private": "1"}
                or len(request.files.getlist("file")) != 1 or set(request.files) != {"file"}):
            raise frappe.PermissionError
        doc, source = parent(args.docname, write=True)
        original = request.files["file"]
        raw = original.read(10 * 1024 * 1024 + 1)
        digest = hashlib.sha256(raw).hexdigest()
        if (source["media_status"] != "pending" or not 0 < len(raw) <= 10 * 1024 * 1024
                or len(original.filename or "") > 140
                or not re.fullmatch(r"[^/\\\x00-\x1f]+\.(?:bmp|gif|heic|jpe?g|png|tiff?|webp|pdf|xml|ofd|xlsx?|csv|wav)",
                                    original.filename or "", re.I)
                or not any(item["filename"] == original.filename and item["bytes"] == len(raw)
                           and item["sha256"] == digest for item in source["media"])):
            raise frappe.PermissionError
        from frappe.core.doctype.file.utils import get_content_hash, get_file_name

        target = dict(attached_to_doctype="Communication", attached_to_name=doc.name, is_private=1)
        names = [original.filename, get_file_name(original.filename, get_content_hash(raw)[-6:])]
        for row in frappe.get_list("File", fields=["name"], limit_page_length=0,
                                   filters={**target, "owner": user, "file_name": ["in", names]}):
            file = attachment(row["name"], doc.name)
            if file.file_name in names and hashlib.sha256(file.get_content(encodings=[])).hexdigest() == digest:
                return reply("message", {"name": file.name})
        inserted = frappe.get_doc(dict(doctype="File", **target, file_name=original.filename, content=raw)).insert()
        file = attachment(inserted.name, doc.name)
        if hashlib.sha256(file.get_content(encodings=[])).hexdigest() != digest:
            raise frappe.ValidationError("Stored attachment differs from the original upload")
        return reply("message", {"name": file.name})
    if request.method == "GET" and (match := re.fullmatch(r"/api/resource/File/([^/]+)", request.path)):
        file = attachment(match[1])
        return reply("data", {k: file.get(k) for k in (
            "name", "attached_to_doctype", "attached_to_name", "is_private", "file_url")})
    if request.method == "GET" and request.path.startswith("/private/files/"):
        rows = frappe.get_list("File", filters={"owner": user, "is_private": 1, "file_url": request.path,
                               "attached_to_doctype": "Communication"}, fields=["name"], limit_page_length=1)
        file = attachment(rows[0]["name"]) if rows else None
        if not file or file.file_url != request.path:
            raise frappe.PermissionError
        return Response(file.get_content(encodings=[]), mimetype="application/octet-stream",
                        headers={"Cache-Control": "no-store", "Content-Disposition": "attachment"})

    updates = {"status", "bizhub_read_state", "bizhub_read_result"}
    if request.method == "POST" and request.path == path and set(args) <= updates | set(fixed) | {
            "sender_full_name", "content", "communication_date", "message_id", "bizhub_source_key"}:
        doc = frappe.get_doc({"doctype": "Communication", **args})
        source = source_of(doc)
        result = json.loads(doc.bizhub_read_result)
        if (result.get("parsed_data_json") or result.get("parsed_type")
                or source["media_status"] not in ("pending", "recalled") or doc.bizhub_read_state != source["media_status"]
                or bool(source["media"]) != (source["media_status"] == "pending")
                or any(not isinstance(item, dict) or set(item) != {"index", "bytes", "filename", "sha256"}
                       for item in source["media"])):
            raise frappe.PermissionError
        doc.insert()
    elif request.method == "PUT" and (match := re.fullmatch(path + r"/([^/]+)", request.path)) and set(args) <= updates:
        doc, before = parent(match[1], write=True)
        prior = json.loads(doc.bizhub_read_result)
        doc.update(args)
        after = source_of(doc)
        changed = json.loads(doc.bizhub_read_result)
        if (changed.get("parsed_data_json") != prior.get("parsed_data_json")
                or changed.get("parsed_type") not in (prior.get("parsed_type"), "generic_reader")):
            raise frappe.PermissionError
        if after["media_status"] == "recalled" and doc.bizhub_read_state not in {"recalled", "recalled_review"}:
            raise frappe.PermissionError
        if before != after and after != {**before, "media_status": "recalled"}:
            if (before["media_status"] != "pending" or doc.bizhub_read_state != "agent_pending" or not before["media"]
                    or after != {**before, "media_status": "ready", "media": after["media"]}
                    or len(before["media"]) != len(after["media"])):
                raise frappe.PermissionError
            for item, saved in zip(before["media"], after["media"]):
                if not isinstance(saved, dict):
                    raise frappe.PermissionError
                file = attachment(saved.get("file"), doc.name)
                if (saved != {**item, "file": file.name}
                        or hashlib.sha256(file.get_content(encodings=[])).hexdigest() != item["sha256"]):
                    raise frappe.PermissionError
        doc.save()
    else:
        raise frappe.PermissionError
    return reply("data", {"name": doc.name, "status": doc.status})


def ingress_request(frappe, request):
    """Multi-channel intake & reader Communication/File operations; never a ledger operation."""
    from werkzeug.wrappers import Response

    company = os.environ.get("ERPNEXT_COMPANY", "").strip()
    if not company or not has_access():
        raise frappe.PermissionError
    args = frappe.form_dict
    if request.method in ("GET", "POST") and _normalized_method(request.path) == "frappe.core.doctype.user.user.get_current_user_roles":
        return frappe.api.handle(request)
    if request.method == "GET" and _normalized_method(request.path) == "frappe.client.get_list" and args.get("doctype") == "Company":
        return Response(frappe.as_json({"message": unique_company(frappe, company)}), mimetype="application/json")
    if request.method == "GET" and request.path.startswith("/private/files/"):
        rows = frappe.get_list("File", filters={"is_private": 1, "file_url": request.path,
                               "attached_to_doctype": "Communication"}, fields=["name"], limit_page_length=1)
        if not rows:
            raise frappe.PermissionError
        file = frappe.get_doc("File", rows[0]["name"])
        file.check_permission("read")
        return Response(file.get_content(encodings=[]), mimetype="application/octet-stream",
                        headers={"Cache-Control": "no-store", "Content-Disposition": "attachment"})
    if _normalized_method(request.path) == "frappe.client.get_list" and request.method in ("GET", "POST") and args.get("doctype") in ("Communication", "File"):
        return frappe.api.handle(request)
    if request.method == "POST" and _normalized_method(request.path) == "upload_file" and args.get("doctype") == "Communication":
        return frappe.api.handle(request)
    if request.method == "GET" and re.fullmatch(r"/api/(?:resource|v2/document)/(?:Communication|File)(?:/[^/]+)?/?", request.path):
        return frappe.api.handle(request)
    if request.method in ("POST", "PUT") and re.fullmatch(r"/api/(?:resource|v2/document)/Communication(?:/[^/]+)?/?", request.path):
        return frappe.api.handle(request)
    raise frappe.PermissionError


def _is_reserved_service_user(user, site=None):
    slug = str(user or "").strip().lower().split("@", 1)[0]
    return slug in RESERVED_SERVICE_SLUGS


def issue_developer_key(frappe, request, environ, user, site, roles):
    """Minimal browser-session helper calling native Frappe generate_keys for the logged-in admin/owner."""
    from frappe.core.doctype.user.user import generate_keys
    from werkzeug.wrappers import Response

    if (request.method != "POST" or "HTTP_AUTHORIZATION" in environ or not has_access()
            or _is_reserved_service_user(user, site)
            or not (user == "Administrator" or bool(roles & {"BizHub 所有者", "System Manager"}))):
        raise frappe.PermissionError
    headers = getattr(request, "headers", None)
    csrf = str(environ.get("HTTP_X_FRAPPE_CSRF_TOKEN")
               or (headers.get("X-Frappe-CSRF-Token") if hasattr(headers, "get") else "") or "").strip()
    sdata = getattr(frappe.session, "data", None)
    expected = str(getattr(sdata, "csrf_token", None)
                   or (sdata.get("csrf_token") if isinstance(sdata, dict) else "") or "").strip()
    if not csrf or not expected or not secrets.compare_digest(csrf, expected):
        raise frappe.PermissionError
    secret = generate_keys(user)["api_secret"]
    api_key = str(frappe.db.get_value("User", user, "api_key") or "").strip()
    if not api_key or not secret:
        raise RuntimeError("failed to generate native API key")
    payload = {"message": {"status": "token_issued", "user": user, "ai_token": f"{api_key}:{secret}"}}
    return Response(frappe.as_json(payload), 200, mimetype="application/json",
                    headers={"Cache-Control": "no-store"})


def _ensure_service_token_only_guard(frappe, web):
    if getattr(web, "_bizhub_service_cookie_guarded", False):
        return
    orig_validate_auth = getattr(web, "validate_auth", None)
    if not callable(orig_validate_auth):
        return

    def guarded_validate_auth(*args, **kwargs):
        result = orig_validate_auth(*args, **kwargs)
        req = getattr(frappe, "request", None) or getattr(getattr(frappe, "local", None), "request", None)
        env = getattr(req, "environ", None)
        sess_user = str(getattr(getattr(frappe, "session", None), "user", "") or "")
        sess_site = getattr(getattr(frappe, "local", None), "site", None)
        if isinstance(env, dict):
            if _is_reserved_service_user(sess_user, sess_site):
                auth_hdr = str(env.get("HTTP_AUTHORIZATION") or "").strip()
                tok_match = re.fullmatch(r"(?i)token\s+([^:\s]+):([^\s]+)", auth_hdr)
                get_val = getattr(getattr(frappe, "db", None), "get_value", None)
                user_key = str(get_val("User", sess_user, "api_key") or "").strip() if (tok_match and callable(get_val)) else ""
                if not tok_match or (callable(get_val) and (not user_key or not secrets.compare_digest(tok_match.group(1), user_key))):
                    raise frappe.PermissionError
            elif "HTTP_AUTHORIZATION" not in env and not has_access() and has_readonly_grace():
                path = str(getattr(req, "path", "") or env.get("PATH_INFO") or "")
                method = str(getattr(req, "method", "") or env.get("REQUEST_METHOD") or "GET").upper()
                fdict = getattr(frappe, "form_dict", None)
                cmd = str((fdict.get("cmd") if hasattr(fdict, "get") else getattr(fdict, "cmd", None)) or "").strip()
                allowed = (
                    (method in ("GET", "HEAD") and (not cmd or cmd in READONLY_FRAPPE_METHODS))
                    or (method == "POST" and _is_readonly_auth(path) and cmd in ("", "login", "logout"))
                    or (_is_readonly_rpc_post(method, path) and (not cmd or cmd in READONLY_FRAPPE_METHODS))
                )
                if not allowed:
                    raise frappe.PermissionError
        return result

    web.validate_auth = guarded_validate_auth
    try:
        import frappe.auth as fauth

        if getattr(fauth, "validate_auth", None) is orig_validate_auth:
            fauth.validate_auth = guarded_validate_auth
    except ImportError:
        pass
    web._bizhub_service_cookie_guarded = True


def ledger(environ, start_response):
    """Use native Frappe authentication, permissions and MCP transport. No server scripts."""
    import frappe
    import frappe.app as web
    from werkzeug.wrappers import Request, Response

    _ensure_service_token_only_guard(frappe, web)
    request = Request(environ)
    mcp = request.path.rstrip("/") == "/api/v2/mcp"
    identify = _normalized_method(request.path) == "frappe.auth.get_logged_user"
    ai_access = _normalized_method(request.path) == "bizhub_ai_access"
    if "HTTP_AUTHORIZATION" not in environ and not mcp and not identify and not ai_access:
        return web.application(environ, start_response)
    delegated_web = False
    try:
        web.init_request(request)
        web.validate_auth()
        user = frappe.session.user
        site = frappe.local.site
        roles = {r.role for r in frappe.get_doc("User", user).roles}
        if frappe.form_dict.cmd or user == "Guest":
            raise frappe.PermissionError
        if _is_reserved_service_user(user, site) and "HTTP_AUTHORIZATION" not in environ:
            raise frappe.PermissionError
        if ai_access:
            response = issue_developer_key(frappe, request, environ, user, site, roles)
        elif identify and request.method in ("GET", "POST"):
            response = frappe.api.handle(request)
            frappe.cache.set_value("bizhub:verified:" + user, user, expires_in_sec=10)
        elif user == f"bizhub-task@{site}" and roles == {"BizHub 任务服务"}:
            response = task_request(frappe, request, user)
        elif user == f"bizhub-direct@{site}" and roles == {"BizHub 直投收件"}:
            response = direct_request(frappe, request)
        elif user == f"bizhub-ingress@{site}" and "BizHub 收件服务" in roles and roles <= {"BizHub 收件服务", "Super Email User"}:
            response = ingress_request(frappe, request)
        elif user == f"bizhub-gateway@{site}" and roles == {"BizHub 身份核验"} and request.method == "GET":
            match = re.fullmatch(r"/api/resource/User/([^/]+)", request.path)
            if not match or frappe.cache.get_value("bizhub:verified:" + match[1]) != match[1]:
                raise frappe.PermissionError
            profile = frappe.get_doc("User", match[1])
            profile.check_permission("read")
            data = {"name": profile.name, "enabled": profile.enabled, "full_name": profile.full_name,
                    "roles": [{"role": row.role} for row in profile.roles],
                    "has_api_key": bool(str(getattr(profile, "api_key", None) or "").strip())}
            response = Response(frappe.as_json({"data": data}), mimetype="application/json")
        elif roles == {"BizHub 只读查询"}:
            if mcp:
                if not _is_readonly_mcp_payload(request.get_json(silent=True)):
                    raise frappe.PermissionError
            elif request.method not in ("GET", "HEAD") and not _is_readonly_rpc_post(request.method, request.path):
                raise frappe.PermissionError
            if not request.path.startswith("/api/"):
                delegated_web = True
                frappe.destroy()
                return web.application(environ, start_response)
            response = frappe.api.handle(request)
        elif not _is_reserved_service_user(user, site):
            grace = has_readonly_grace()
            allowed = (
                has_access()
                or (not mcp and request.method in ("GET", "HEAD") and (has_access(synthetic_read=True) or grace))
                or (not mcp and grace and _is_readonly_rpc_post(request.method, request.path))
                or (mcp and grace and _is_readonly_mcp_payload(request.get_json(silent=True)))
            )
            if not allowed:
                raise frappe.PermissionError
            if not request.path.startswith("/api/"):
                delegated_web = True
                frappe.destroy()
                return web.application(environ, start_response)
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
        if not delegated_web:
            frappe.destroy()
    return response(environ, start_response)


def gateway():
    from backend.main import app
    from starlette.requests import Request
    from starlette.responses import Response

    async def guarded(scope, receive, send):
        if scope["type"] == "http":
            path = scope["path"].rstrip("/")
            if path == "/_backup_status" and scope["method"] in ("GET", "HEAD"):
                return await Response(json.dumps(public_backup_status()), media_type="application/json")(scope, receive, send)
            if path == "/_read_access":
                active = has_access(synthetic_read=True) or has_readonly_grace()
                return await Response(status_code=204 if active else 403)(scope, receive, send)
            if path == "/_access":
                req = Request(scope, receive)
                orig_method = (req.headers.get("x-original-method") or scope["method"]).upper()
                orig_path = urlsplit(req.headers.get("x-original-uri") or "").path.rstrip("/")
                active = has_access() or (has_readonly_grace() and (
                    orig_method in ("GET", "HEAD") or _is_readonly_auth(orig_path) or _is_readonly_rpc_post(orig_method, orig_path)))
                return await Response(status_code=204 if active else 403)(scope, receive, send)
        return await app(scope, receive, send)

    return guarded
