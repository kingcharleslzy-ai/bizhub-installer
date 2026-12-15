"""Scope machine credentials at the two HTTP entry points of the generic stack."""
from html import unescape
from datetime import datetime
import hashlib
import json
import math
import os
import re
import time
import secrets
from pathlib import Path

READABLE = ("Company", "Sales Invoice", "Sales Order", "Purchase Order", "Purchase Invoice",
            "Stock Entry", "Purchase Receipt", "Delivery Note", "Payment Entry", "Journal Entry")
RESERVED_SERVICE_SLUGS = frozenset({
    "bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway",
})
SERVICE_FIELDS = {
    "ToDo": {"name", "status", "allocated_to", "description", "modified", "creation"},
    "Comment": {"name", "owner", "content", "comment_email", "creation", "reference_name", "reference_doctype", "comment_type"},
    "Communication": {"name", "bizhub_source_key", "subject", "sender_full_name", "content", "communication_date",
                      "creation", "message_id", "status", "modified", "bizhub_read_state", "bizhub_read_result",
                      "reference_doctype", "reference_name"},
}
LIST_METHOD = "/api/method/frappe.client.get_list"
PERMISSION_METHOD = "/api/method/frappe.client.has_permission"
COMMENT_METHOD = "frappe.desk.form.utils.add_comment"


def allowed_call(payload, tools):
    if not isinstance(payload, dict):
        return False
    if payload.get("method") in ("initialize", "notifications/initialized", "ping", "tools/list", "server/discover"):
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


def has_access(*, synthetic_read=False, direct=False, expected_expiry=None):
    try:
        lease = json.loads(Path("/run/bizhub/access.json").read_text())
        expires = lease["expires"]
        if type(expires) not in (float, int) or not math.isfinite(expires):
            return False
        if expected_expiry is not None:
            return expires == expected_expiry and time.time() < expires
        return time.time() < expires or (lease.get("synthetic") is True and (
            synthetic_read or (direct and lease.get("sample_direct") is True)))
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        return False


def _read_access_record():
    try:
        lease = json.loads(Path("/run/bizhub/access.json").read_text())
        return lease if isinstance(lease, dict) else None
    except (OSError, ValueError):
        return None


def public_backup_status():
    """Never expose a receipt or a cached positive result after expiry, freeze or restore."""
    lease = _read_access_record()
    try:
        record = json.loads(Path("/run/bizhub/backup.json").read_bytes())
        status = record["status"]
        point = record["recovery_point"]
        expiry = datetime.fromisoformat(point).timestamp() + 86400 if point else None
        if status in ("ok", "failed", "unverified", "recovered_paused"):
            verified = (status == "ok" and record.get("offsite_verified") is True and record.get("rehearsal") is False
                        and expiry is not None and has_access(expected_expiry=expiry))
            if status == "recovered_paused":
                stage = "recovered_paused"
            elif has_access():
                stage = "live"
            else:
                ever_live = (
                    lease is None
                    or lease.get("ever_live") is True
                    or record.get("offsite_verified") is True
                    or (type(lease.get("expires")) in (int, float) and math.isfinite(lease["expires"]) and lease["expires"] > 0)
                )
                stage = "backup_lease_expired" if ever_live else ("backup_pending_drill" if point else "new_install")
            return {"status": status, "gap": "since recovery_point" if status == "ok" else "unknown",
                    "recovery_point": point, "rehearsal": record.get("rehearsal") is True,
                    "offsite_verified": verified, "site_stage": stage}
    except (OSError, ValueError, KeyError, TypeError, OverflowError):
        pass
    return {"status": "unverified", "gap": "unknown", "recovery_point": None,
            "offsite_verified": False, "site_stage": "backup_lease_expired"}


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


DIRECT_INBOX = "bizhub:submissions"


def unique_company(frappe, company):
    # Never filter a second visible company out of the result.
    rows = frappe.get_list("Company", fields=["name"], limit_page_length=2)
    if rows != [{"name": company}]:
        raise frappe.PermissionError
    return rows


def readonly_method(frappe, request):
    """Serve only name lookups and native read checks. Never dispatch arbitrary RPC arguments."""
    from werkzeug.wrappers import Response

    args = frappe.form_dict
    kind = args.get("doctype")
    company = os.environ["ERPNEXT_COMPANY"]
    if (request.method != "GET" or kind not in READABLE or not company or request.get_data()
            or any(len(values) != 1 for _, values in request.args.lists())):
        raise frappe.PermissionError
    if request.path == LIST_METHOD:
        if (set(args) - {"doctype", "fields", "limit_page_length"}
                or args.get("fields", '["name"]') != '["name"]' or args.get("limit_page_length", "2") != "2"):
            raise frappe.PermissionError
        result = unique_company(frappe, company) if kind == "Company" else frappe.get_list(
            kind, fields=["name"], filters={"company": company}, limit_page_length=2)
    else:
        if (set(args) - {"doctype", "docname", "perm_type", "ptype"}
                or ("perm_type" in args) == ("ptype" in args)
                or args.get("perm_type", args.get("ptype")) != "read"):
            raise frappe.PermissionError
        name = args.get("docname", company if kind == "Company" else None)
        if kind == "Company":
            if name != company:
                raise frappe.PermissionError
        elif not name or not frappe.get_list(kind, filters={"name": name, "company": company},
                                             fields=["name"], limit_page_length=1):
            raise frappe.PermissionError
        if not frappe.has_permission(kind, "read", name):
            raise frappe.PermissionError
        result = {"has_permission": True}
    return Response(frappe.as_json({"message": result}), mimetype="application/json")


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
        # Fetch one past the ten-file batch cap, or look up one exact digest on older runtimes.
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
        # A just-inserted File can still return the incoming content from memory.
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
    """Only received chat records for the configured groups, never a ledger operation."""
    from werkzeug.wrappers import Response

    groups = [g.strip() for g in os.environ.get("WECHAT_GROUPS", "").split(",") if g.strip()]
    args = frappe.form_dict
    path = "/api/resource/Communication"
    if not groups or DIRECT_INBOX in {g.casefold() for g in groups} or not has_access():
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
        if isinstance(env, dict) and "HTTP_AUTHORIZATION" not in env and _is_reserved_service_user(sess_user, sess_site):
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
    identify = request.path == "/api/method/frappe.auth.get_logged_user"
    ai_access = request.path.rstrip("/") == "/api/method/bizhub_ai_access"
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
        elif user == f"bizhub-ingress@{site}" and roles == {"BizHub 收件服务"}:
            response = ingress_request(frappe, request)
        elif user == f"bizhub-gateway@{site}" and roles == {"BizHub 身份核验"} and request.method == "GET":
            match = re.fullmatch(r"/api/resource/User/([^/]+)", request.path)
            if not match or frappe.cache.get_value("bizhub:verified:" + match[1]) != match[1]:
                raise frappe.PermissionError
            profile = frappe.get_doc("User", match[1])
            profile.check_permission("read")
            # Expose only a boolean indicator of whether an API key exists; never return api_key or touch api_secret.
            data = {"name": profile.name, "enabled": profile.enabled, "full_name": profile.full_name,
                    "roles": [{"role": row.role} for row in profile.roles],
                    "has_api_key": bool(str(getattr(profile, "api_key", None) or "").strip())}
            response = Response(frappe.as_json({"data": data}), mimetype="application/json")
        elif roles == {"BizHub 只读查询"} and request.path in (LIST_METHOD, PERMISSION_METHOD):
            response = readonly_method(frappe, request)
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
        elif not _is_reserved_service_user(user, site):
            if not (has_access() or (not mcp and request.method in ("GET", "HEAD") and has_access(synthetic_read=True))):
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
