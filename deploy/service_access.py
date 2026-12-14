"""Scope machine credentials at the two HTTP entry points of the generic stack."""
from html import unescape
from datetime import datetime
import fcntl
import hashlib
import json
import math
import os
import re
import time
import secrets
from pathlib import Path
from urllib.parse import unquote

READABLE = ("Company", "Sales Invoice", "Sales Order", "Purchase Order", "Purchase Invoice",
            "Stock Entry", "Purchase Receipt", "Delivery Note", "Payment Entry", "Journal Entry")
AI_MAINTENANCE_ROLE = "BizHub AI 维护"
AI_READONLY_MCP_TOOLS = frozenset({
    "get_document", "list_documents", "count_documents", "get_doctype_schema", "search_doctypes",
})
AI_ALL_NATIVE_MCP_TOOLS = AI_READONLY_MCP_TOOLS | frozenset({
    "search_methods", "get_method_schema", "list_document_methods",
    "create_document", "update_document", "delete_document", "call_method", "call_document_method",
})
COST_LOCK_FIELDS = {
    "Item": ("valuation_rate", "last_purchase_rate", "standard_rate"),
    "Sales Order Item": ("valuation_rate", "gross_profit"),
    "Delivery Note Item": ("incoming_rate",),
}
COST_LOCK_PARENTS = ("Item", "Sales Order", "Delivery Note")
ENTRY_ROLE_NAMES = ("BizHub 销售录单", "BizHub 仓管录单", "BizHub 采购录单")
NO_WORKFLOW_DOCTYPES = ("Sales Order", "Purchase Order", "Delivery Note", "Purchase Receipt")
RESERVED_SERVICE_SLUGS = frozenset({
    "bizhub-readonly", "bizhub-task", "bizhub-ingress", "bizhub-direct", "bizhub-gateway", "bizhub-ai",
})
AI_FORBIDDEN_TARGET_DOCTYPES = frozenset({
    "User", "Role", "Has Role", "Role Profile", "User Permission", "Custom DocPerm", "DocPerm",
    "System Settings", "Server Script", "Scheduled Job Type", "Sessions", "Transaction Deletion Record",
    "OAuth Bearer Token", "OAuth Client", "OAuth Authorization Code",
})
LIVE_BOOK_VOUCHERS = (
    "Sales Order", "Purchase Order", "Delivery Note", "Purchase Receipt",
    "Sales Invoice", "Purchase Invoice", "Payment Entry", "Stock Entry",
    "Stock Reconciliation", "Journal Entry",
)


def _compute_container_boot_id():
    parts = []
    for candidate in ("/proc/sys/kernel/random/boot_id", "/etc/hostname"):
        try:
            parts.append(Path(candidate).read_text(encoding="utf-8").strip())
        except OSError:
            pass
    try:
        stat_line = Path("/proc/1/stat").read_text(encoding="utf-8")
        after_comm = stat_line.rsplit(")", 1)[1].split()
        parts.append(after_comm[19])
    except (OSError, IndexError):
        pass
    if parts:
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:32]
    return secrets.token_hex(16)


_CONTAINER_BOOT_ID = _compute_container_boot_id()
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


def _current_authority_epoch():
    lease = _read_access_record()
    epoch = lease.get("authority_epoch", 1) if lease else 1
    return epoch if type(epoch) is int and epoch >= 1 else 1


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
                if ever_live:
                    stage = "backup_lease_expired"
                elif point:
                    stage = "backup_pending_drill"
                else:
                    stage = "new_install"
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


class _CtlLockBusyError(RuntimeError):
    pass


class _HoldSharedCtlLock:
    def __init__(self):
        self._handle = None

    def __enter__(self):
        lock_path = Path("/run/bizhub/ctl.lock")
        if not lock_path.is_file():
            return self
        try:
            handle = lock_path.open("rb")
        except OSError as exc:
            raise _CtlLockBusyError("ctl.lock unavailable") from exc
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_SH | fcntl.LOCK_NB)
        except (BlockingIOError, OSError) as exc:
            handle.close()
            raise _CtlLockBusyError("ctl.lock busy") from exc
        self._handle = handle
        return self

    def __exit__(self, exc_type, exc, tb):
        if self._handle is not None:
            try:
                fcntl.flock(self._handle.fileno(), fcntl.LOCK_UN)
            finally:
                self._handle.close()
                self._handle = None


def _window_cache_ping(cache):
    ping = getattr(cache, "ping", None)
    if callable(ping):
        ping()


def _is_reserved_service_user(user, site=None):
    text = str(user or "").strip().lower()
    if "@" not in text:
        return text in RESERVED_SERVICE_SLUGS
    slug, domain = text.split("@", 1)
    if site and domain != str(site).strip().lower():
        return slug in RESERVED_SERVICE_SLUGS
    return slug in RESERVED_SERVICE_SLUGS


def _clear_local_cache_key(frappe, key):
    local_cache = getattr(getattr(frappe, "local", None), "cache", None)
    if isinstance(local_cache, dict):
        local_cache.pop(key, None)
        local_cache.clear()


def _set_ai_window_lease_strict(frappe, site, lease, ttl_sec):
    cache = getattr(frappe, "cache", None)
    if cache is None or not callable(getattr(cache, "set_value", None)):
        raise RuntimeError("maintenance window cache unavailable")
    _window_cache_ping(cache)
    key = f"bizhub:ai_window:{site}"
    cache.set_value(key, lease, expires_in_sec=ttl_sec)
    # Clear Frappe's per-request thread-local cache so readback must hit Redis and cannot mask a swallowed ConnectionError.
    _clear_local_cache_key(frappe, key)
    if callable(getattr(cache, "make_key", None)) and callable(getattr(cache, "get", None)):
        if cache.get(cache.make_key(key)) is None:
            raise RuntimeError("failed to persist AI maintenance window lease in Redis")
    stored = cache.get_value(key) if callable(getattr(cache, "get_value", None)) else None
    if not isinstance(stored, dict) or stored != lease:
        raise RuntimeError("failed to persist AI maintenance window lease")


def _delete_ai_window_lease_strict(frappe, site):
    cache = getattr(frappe, "cache", None)
    if cache is None:
        raise RuntimeError("maintenance window cache unavailable")
    _window_cache_ping(cache)
    key = f"bizhub:ai_window:{site}"
    gen_key = f"bizhub:ai_window_gen:{site}"
    new_gen = secrets.token_hex(8)
    if callable(getattr(cache, "set_value", None)):
        cache.set_value(gen_key, new_gen)
        _clear_local_cache_key(frappe, gen_key)
        if callable(getattr(cache, "make_key", None)) and callable(getattr(cache, "get", None)):
            if cache.get(cache.make_key(gen_key)) is None:
                raise RuntimeError("failed to persist AI maintenance window generation in Redis")
        if callable(getattr(cache, "get_value", None)) and cache.get_value(gen_key) != new_gen:
            raise RuntimeError("failed to advance AI maintenance window generation")
    if callable(getattr(cache, "make_key", None)) and callable(getattr(cache, "delete", None)):
        cache.delete(cache.make_key(key))
    if callable(getattr(cache, "delete_value", None)):
        cache.delete_value(key)
    _clear_local_cache_key(frappe, key)
    if callable(getattr(cache, "get_value", None)) and cache.get_value(key) is not None:
        raise RuntimeError("failed to delete AI maintenance window lease")


def _has_recent_offsite_snapshot(max_age_sec=3600):
    try:
        record = json.loads(Path("/run/bizhub/backup.json").read_bytes())
        point = record.get("recovery_point")
        if (record.get("status") != "ok" or record.get("offsite_verified") is not True
                or record.get("rehearsal") is not False or not point):
            return False
        age = time.time() - datetime.fromisoformat(point).timestamp()
        return 0 <= age < max_age_sec
    except (OSError, ValueError, TypeError, OverflowError):
        return False


def _persist_live_books(frappe, site):
    site_cfg = Path("/home/frappe/frappe-bench/sites") / site / "site_config.json"
    if site_cfg.is_file():
        from frappe.installer import update_site_config

        update_site_config("bizhub_live_books", True, site_config_path=str(site_cfg))
    conf = getattr(frappe, "conf", None)
    if isinstance(conf, dict):
        conf["bizhub_live_books"] = True
    elif conf is not None:
        setattr(conf, "bizhub_live_books", True)


def _detect_live_books(frappe, site, *, persist=False):
    conf = getattr(frappe, "conf", None)
    if bool(conf.get("bizhub_live_books") if hasattr(conf, "get") else getattr(conf, "bizhub_live_books", False)):
        return True
    pack = conf.get("bizhub_profile_pack") if hasattr(conf, "get") else getattr(conf, "bizhub_profile_pack", None)
    has_books = bool(isinstance(pack, dict) and pack.get("openingZeroConfirmed"))
    db = getattr(frappe, "db", None)
    if not has_books and db is not None and hasattr(db, "exists"):
        has_books = bool(
            db.exists("GL Entry", {"is_cancelled": 0})
            or db.exists("Stock Ledger Entry", {"is_cancelled": 0})
            or any(db.exists(dt, {"docstatus": 1}) for dt in LIVE_BOOK_VOUCHERS)
        )
    if has_books and persist:
        _persist_live_books(frappe, site)
    return has_books


def _active_ai_window_lease(frappe, site):
    if not has_access():
        return None
    cache = getattr(frappe, "cache", None)
    if cache is None or not hasattr(cache, "get_value"):
        return None
    lease = cache.get_value(f"bizhub:ai_window:{site}")
    if not isinstance(lease, dict):
        return None
    gen_now = cache.get_value(f"bizhub:ai_window_gen:{site}") or 0
    expires_at = lease.get("expires_at")
    if (lease.get("site") != site
            or lease.get("container_boot_id") != _CONTAINER_BOOT_ID
            or lease.get("authority_epoch") != _current_authority_epoch()
            or lease.get("gen", 0) != gen_now
            or type(expires_at) not in (int, float)
            or not math.isfinite(expires_at)
            or time.time() >= expires_at):
        return None
    return lease


def _cost_restricted_role(role):
    return isinstance(role, str) and (
        role.startswith("BizHub 只读") or (role.startswith("BizHub ") and role.endswith("录单"))
    )


def _verify_post_window_locks(frappe):
    get_all = getattr(frappe, "get_all", None)
    if not callable(get_all):
        return [], []
    entry_enabled = bool(get_all("Role", filters={"name": ["in", list(ENTRY_ROLE_NAMES)]}, pluck="name"))
    setters = get_all(
        "Property Setter",
        filters=[["doc_type", "in", list(COST_LOCK_FIELDS)], ["property", "=", "permlevel"],
                 ["doctype_or_field", "=", "DocField"]],
        fields=["name", "doc_type", "field_name", "value", "property_type"],
    ) or []
    cost_issues = []
    for dt, fields in COST_LOCK_FIELDS.items():
        for fieldname in fields:
            matches = [r for r in setters if r.get("doc_type") == dt and r.get("field_name") == fieldname]
            if len(matches) > 1 or any(str(r.get("value")) != "1" or r.get("property_type") != "Int" for r in matches):
                cost_issues.append(f"{dt}.{fieldname}:permlevel_tampered")
            elif entry_enabled and not matches:
                cost_issues.append(f"{dt}.{fieldname}:permlevel_missing")
    level1_perms = get_all(
        "Custom DocPerm",
        filters=[["parent", "in", list(COST_LOCK_PARENTS)], ["permlevel", "=", 1], ["read", "=", 1]],
        fields=["parent", "role"],
    ) or []
    for row in level1_perms:
        if _cost_restricted_role(row.get("role")):
            cost_issues.append(f"{row.get('parent')}:{row.get('role')}:permlevel1_leak")
    blocked_workflows = get_all(
        "Workflow",
        filters={"document_type": ["in", list(NO_WORKFLOW_DOCTYPES)], "is_active": 1},
        fields=["name", "document_type"],
    ) or []
    return cost_issues, blocked_workflows


def _extract_request_payload(frappe, request):
    payload = dict(getattr(frappe, "form_dict", None) or {})
    get_json = getattr(request, "get_json", None)
    if callable(get_json):
        try:
            body = get_json(silent=True)
        except TypeError:
            try:
                body = get_json()
            except ValueError:
                body = None
        if isinstance(body, dict):
            payload.update(body)
    return payload


def _issue_ai_token_in_session(frappe, site):
    from frappe.utils.password import set_encrypted_password

    ai_email = f"bizhub-ai@{site}"
    if not frappe.db.exists("User", ai_email):
        raise frappe.PermissionError
    profile = frappe.get_doc("User", ai_email)
    profile_roles = {row.role for row in profile.roles}
    if not profile.enabled or AI_MAINTENANCE_ROLE not in profile_roles or "System Manager" in profile_roles:
        raise frappe.PermissionError
    api_key = str(getattr(profile, "api_key", None) or "").strip()
    if not api_key:
        api_key = frappe.generate_hash(length=15)
        frappe.db.set_value("User", ai_email, "api_key", api_key, update_modified=False)
    api_secret = secrets.token_hex(24)
    set_encrypted_password("User", ai_email, api_secret, fieldname="api_secret")
    frappe.clear_cache(user=ai_email)
    return f"{api_key}:{api_secret}"


def _revoke_ai_token_in_session(frappe, site):
    from frappe.utils.password import remove_encrypted_password

    ai_email = f"bizhub-ai@{site}"
    if frappe.db.exists("User", ai_email):
        frappe.db.set_value("User", ai_email, "api_key", None, update_modified=False)
        remove_encrypted_password("User", ai_email, fieldname="api_secret")
        remove_encrypted_password("User", ai_email, fieldname="password")
        try:
            from frappe.sessions import clear_sessions
        except ImportError:
            clear_sessions = None
        if callable(clear_sessions):
            clear_sessions(user=ai_email)
        frappe.clear_cache(user=ai_email)
    _delete_ai_window_lease_strict(frappe, site)


def handle_ai_window(frappe, request, environ, user, site, roles):
    from werkzeug.wrappers import Response

    def json_reply(payload, status=200):
        return Response(frappe.as_json(payload), status, mimetype="application/json",
                        headers={"Cache-Control": "no-store"})

    payload = _extract_request_payload(frappe, request)
    action = str(payload.get("action") or ("status" if request.method == "GET" else "")).strip()
    is_owner_browser = (
        "HTTP_AUTHORIZATION" not in environ
        and user != "Guest"
        and not _is_reserved_service_user(user, site)
        and bool(roles & {"BizHub 所有者", "System Manager"})
    )
    is_ai_token_status = (
        action == "status"
        and user == f"bizhub-ai@{site}"
        and AI_MAINTENANCE_ROLE in roles
        and "System Manager" not in roles
    )
    if action == "status" and request.method in ("GET", "POST"):
        if not (is_owner_browser or is_ai_token_status):
            raise frappe.PermissionError
        lease = _active_ai_window_lease(frappe, site)
        live_books = _detect_live_books(frappe, site, persist=False)
        ai_email = f"bizhub-ai@{site}"
        has_token = bool(
            hasattr(frappe, "db") and frappe.db.exists("User", ai_email)
            and str(frappe.db.get_value("User", ai_email, "api_key") or "").strip()
        )
        return json_reply({"message": {
            "status": "ok",
            "active": lease is not None,
            "window_open": lease is not None,
            "expires_at": lease["expires_at"] if lease else None,
            "live_books": live_books,
            "default_hours": 2 if live_books else 24,
            "max_hours": 2 if live_books else 72,
            "has_ai_token": has_token,
        }})

    if request.method != "POST" or not is_owner_browser or not has_access():
        raise frappe.PermissionError
    headers = getattr(request, "headers", None)
    csrf_header = str(
        environ.get("HTTP_X_FRAPPE_CSRF_TOKEN")
        or (headers.get("X-Frappe-CSRF-Token") if hasattr(headers, "get") else "")
        or ""
    ).strip()
    session_data = getattr(frappe.session, "data", None)
    expected_csrf = str(
        getattr(session_data, "csrf_token", None)
        or (session_data.get("csrf_token") if isinstance(session_data, dict) else "")
        or ""
    ).strip()
    if not csrf_header or not expected_csrf or not secrets.compare_digest(csrf_header, expected_csrf):
        raise frappe.PermissionError

    if action in ("issue_token", "reset_token"):
        token = _issue_ai_token_once(frappe, site)
        return json_reply({"message": {"status": "token_issued", "user": f"bizhub-ai@{site}", "ai_token": token}})
    if action == "revoke_token":
        try:
            _revoke_ai_token_in_session(frappe, site)
        except Exception:
            return json_reply({"error": "maintenance window state store unavailable"}, 503)
        return json_reply({"message": {"status": "token_revoked", "user": f"bizhub-ai@{site}", "active": False}})
    if action == "open":
        live_books = _detect_live_books(frappe, site, persist=True)
        default_hours = 2.0 if live_books else 24.0
        max_hours = 2.0 if live_books else 72.0
        raw_hours = payload.get("hours")
        try:
            hours = default_hours if raw_hours in (None, "") else float(raw_hours)
        except (TypeError, ValueError):
            return json_reply({"error": "invalid window hours"}, 400)
        if isinstance(raw_hours, bool) or not math.isfinite(hours) or hours <= 0 or hours > max_hours:
            return json_reply({"error": f"window hours must be between 0 and {int(max_hours)}"}, 400)
        try:
            with _HoldSharedCtlLock():
                _window_cache_ping(frappe.cache)
                gen_key = f"bizhub:ai_window_gen:{site}"
                gen_before = frappe.cache.get_value(gen_key) or 0
                backup_source = "clean_onboarding"
                backup_file = None
                if live_books:
                    if _has_recent_offsite_snapshot(3600):
                        backup_source = "recent_offsite_restic"
                    else:
                        from frappe.utils.backups import new_backup

                        odb = new_backup(force=True, ignore_conf=True, ignore_files=True)
                        raw_db_path = str(getattr(odb, "backup_path_db", "") or "")
                        db_path = Path(raw_db_path) if raw_db_path else Path()
                        if raw_db_path and not db_path.is_file() and not db_path.is_absolute():
                            alt = Path("/home/frappe/frappe-bench/sites") / raw_db_path
                            if alt.exists():
                                db_path = alt
                        if not raw_db_path or not db_path.is_file() or db_path.is_symlink() or db_path.stat().st_size <= 0:
                            raise RuntimeError("pre-window hot database backup missing or empty")
                        with db_path.open("rb") as handle:
                            if not handle.read(32):
                                raise RuntimeError("pre-window hot database backup unreadable")
                        backup_source = "hot_backup"
                        backup_file = db_path.name
                if not has_access():
                    raise frappe.PermissionError
                if (frappe.cache.get_value(gen_key) or 0) != gen_before:
                    return json_reply({"error": "maintenance window was closed concurrently during pre-window backup"}, 409)
                issued_token = _issue_ai_token_once(frappe, site) if payload.get("issue_token") is True else None
                ttl_sec = max(1, int(round(hours * 3600)))
                now_ts = time.time()
                expires_at = now_ts + ttl_sec
                lease = {
                    "site": site,
                    "container_boot_id": _CONTAINER_BOOT_ID,
                    "authority_epoch": _current_authority_epoch(),
                    "gen": gen_before,
                    "opened_by": user,
                    "opened_at": now_ts,
                    "expires_at": expires_at,
                    "live_books": live_books,
                    "backup_source": backup_source,
                    "backup_file": backup_file,
                }
                _set_ai_window_lease_strict(frappe, site, lease, ttl_sec)
        except _CtlLockBusyError:
            return json_reply({"error": "installer maintenance lock is active; retry after upgrade or backup finishes"}, 409)
        except frappe.PermissionError:
            raise
        except Exception as exc:
            if "backup" in str(exc):
                raise
            return json_reply({"error": "maintenance window state store unavailable"}, 503)
        result = {
            "status": "opened",
            "active": True,
            "window_open": True,
            "expires_at": expires_at,
            "hours": hours,
            "live_books": live_books,
            "backup_source": backup_source,
            "backup_file": backup_file,
        }
        if issued_token is not None:
            result["ai_token"] = issued_token
        return json_reply({"message": result})
    if action == "close":
        try:
            _delete_ai_window_lease_strict(frappe, site)
        except Exception:
            return json_reply({"error": "maintenance window state store unavailable"}, 503)
        if payload.get("complete_onboarding") is True:
            _persist_live_books(frappe, site)
        get_all = getattr(frappe, "get_all", None)
        in_flight = (
            get_all("Data Import", filters={"status": ["in", ["Pending", "In Progress"]]},
                    fields=["name", "reference_doctype", "status"])
            if callable(get_all) else []
        )
        cost_issues, blocked_workflows = _verify_post_window_locks(frappe)
        return json_reply({"message": {
            "status": "closed",
            "active": False,
            "window_open": False,
            "live_books": _detect_live_books(frappe, site, persist=False),
            "in_flight_imports": in_flight,
            "cost_locks_intact": not cost_issues,
            "cost_lock_issues": cost_issues,
            "workflow_guard_intact": not blocked_workflows,
            "blocked_workflows": blocked_workflows,
        }})
    raise frappe.PermissionError


def _issue_ai_token_once(frappe, site):
    return _issue_ai_token_in_session(frappe, site)


def _check_ai_company_target(doctype, docname, *, allow_mutation=True):
    if doctype in AI_FORBIDDEN_TARGET_DOCTYPES:
        return False
    company = os.environ.get("ERPNEXT_COMPANY", "")
    if doctype == "Company":
        if not allow_mutation or (docname is not None and docname != company):
            return False
    return True


def _is_truthy_private_flag(val):
    if isinstance(val, bool):
        return val is True
    if isinstance(val, int):
        return val == 1
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true")
    return False


def _enforce_private_file_flag(frappe, container):
    if not isinstance(container, dict):
        return
    raw_priv = container.get("is_private")
    if raw_priv is not None and not _is_truthy_private_flag(raw_priv):
        raise frappe.PermissionError
    container["is_private"] = 1


def _require_explicit_private_file_doc(frappe, doc_dict, *, is_create):
    if not isinstance(doc_dict, dict):
        raise frappe.PermissionError
    if is_create:
        if "is_private" not in doc_dict or not _is_truthy_private_flag(doc_dict.get("is_private")):
            raise frappe.PermissionError
    elif "is_private" in doc_dict and not _is_truthy_private_flag(doc_dict.get("is_private")):
        raise frappe.PermissionError


def _extract_rest_doc_payload(frappe, request, args):
    raw_wrapper = args.get("data")
    if raw_wrapper is not None:
        if isinstance(raw_wrapper, dict):
            return raw_wrapper
        if isinstance(raw_wrapper, str):
            try:
                parsed = json.loads(raw_wrapper)
            except ValueError:
                raise frappe.PermissionError from None
            if not isinstance(parsed, dict):
                raise frappe.PermissionError
            return parsed
        raise frappe.PermissionError
    raw_bytes = request.get_data() if callable(getattr(request, "get_data", None)) else b""
    if raw_bytes:
        raw_text = raw_bytes.decode("utf-8", errors="strict") if isinstance(raw_bytes, (bytes, bytearray)) else str(raw_bytes)
        if raw_text.strip():
            try:
                parsed = json.loads(raw_text)
            except ValueError:
                raise frappe.PermissionError from None
            if not isinstance(parsed, dict):
                raise frappe.PermissionError
            return parsed
    get_json = getattr(request, "get_json", None)
    if callable(get_json):
        try:
            body = get_json(silent=True)
        except TypeError:
            try:
                body = get_json()
            except ValueError:
                body = None
        if isinstance(body, dict):
            if "data" in body and isinstance(body["data"], str):
                try:
                    inner = json.loads(body["data"])
                except ValueError:
                    raise frappe.PermissionError from None
                if not isinstance(inner, dict):
                    raise frappe.PermissionError
                return inner
            if "data" in body and isinstance(body["data"], dict):
                return body["data"]
            return body
    return dict(args)


def _enforce_private_upload_request(frappe, args, extra_payload=None):
    _enforce_private_file_flag(frappe, args)
    local_fd = getattr(getattr(frappe, "local", None), "form_dict", None)
    if isinstance(local_fd, dict):
        _enforce_private_file_flag(frappe, local_fd)
    if isinstance(extra_payload, dict):
        _enforce_private_file_flag(frappe, extra_payload)


def _is_upload_method_name(method_name):
    lowered = str(method_name or "").strip().lower()
    return lowered in ("upload_file", "frappe.handler.upload_file") or lowered.endswith(".upload_file")


def _validate_ai_payload_targets(frappe, obj, *, method_name="", depth=0):
    if depth > 6 or obj is None:
        return
    company = os.environ.get("ERPNEXT_COMPANY", "")
    lowered_method = str(method_name or "").strip().lower()
    if lowered_method:
        forbidden_prefixes = (
            "login", "logout", "frappe.auth.", "frappe.sessions.", "frappe.twofactor.",
            "frappe.permissions.", "frappe.core.doctype.user.", "frappe.core.doctype.role.",
            "frappe.model.rename_doc", "frappe.client.rename_doc",
            "erpnext.setup.doctype.company.company.replace_abbr",
            "erpnext.setup.doctype.transaction_deletion_record.",
        )
        if "bizhub_ai_window" in lowered_method or lowered_method.startswith(forbidden_prefixes):
            raise frappe.PermissionError
    if isinstance(obj, str):
        stripped = obj.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]")):
            try:
                parsed = json.loads(stripped)
            except ValueError:
                return
            _validate_ai_payload_targets(frappe, parsed, method_name=lowered_method, depth=depth + 1)
        return
    if isinstance(obj, list):
        for item in obj[:64]:
            _validate_ai_payload_targets(frappe, item, method_name=lowered_method, depth=depth + 1)
        return
    if not isinstance(obj, dict):
        return
    if _is_upload_method_name(lowered_method):
        _enforce_private_file_flag(frappe, obj)
    for dt_key in ("doctype", "dt", "doc_type", "reference_doctype"):
        raw_dt = obj.get(dt_key)
        if isinstance(raw_dt, str) and raw_dt.strip():
            dt_val = raw_dt.strip()
            if dt_val in AI_FORBIDDEN_TARGET_DOCTYPES:
                raise frappe.PermissionError
            if dt_val == "File" and dt_key != "reference_doctype":
                is_insert_like = bool(obj.get("__islocal")) or any(
                    tok in lowered_method for tok in ("insert", "savedocs")
                )
                _require_explicit_private_file_doc(frappe, obj, is_create=is_insert_like)
            if dt_val == "Company":
                if dt_key == "reference_doctype" or obj.get("__islocal"):
                    raise frappe.PermissionError
                if any(tok in lowered_method for tok in ("insert", "delete", "rename", "remove")):
                    raise frappe.PermissionError
                target_name = obj.get("name") or obj.get("dn") or obj.get("company_name")
                if isinstance(target_name, str) and target_name.strip() and target_name.strip() != company:
                    raise frappe.PermissionError
    for val in obj.values():
        _validate_ai_payload_targets(frappe, val, method_name=lowered_method, depth=depth + 1)


def _filter_mcp_readonly_tools(frappe, response):
    from werkzeug.wrappers import Response

    if getattr(response, "status_code", 200) != 200 or not callable(getattr(response, "get_data", None)):
        return response
    try:
        body = json.loads(response.get_data(as_text=True))
    except ValueError:
        return response
    result = body.get("result") if isinstance(body, dict) else None
    if isinstance(result, dict) and isinstance(result.get("tools"), list):
        result["tools"] = [
            tool for tool in result["tools"]
            if isinstance(tool, dict) and tool.get("name") in AI_READONLY_MCP_TOOLS
        ]
        return Response(frappe.as_json(body), 200, mimetype="application/json")
    return response


def _finalize_ai_response(frappe, response, invariants):
    if hasattr(response, "headers") and hasattr(response.headers, "pop"):
        response.headers.pop("Set-Cookie", None)
    if invariants is not None:
        companies_before, public_files_before = invariants
        if companies_before is not None and callable(getattr(frappe, "get_all", None)):
            companies_after = list(frappe.get_all("Company", pluck="name") or [])
            if companies_after != companies_before:
                raise frappe.PermissionError
        db_count = getattr(getattr(frappe, "db", None), "count", None)
        if public_files_before is not None and callable(db_count):
            if db_count("File", {"is_private": 0}) != public_files_before:
                raise frappe.PermissionError
    return response


def ai_maintenance_request(frappe, request, site, *, mcp):
    # First check the real verified backup lease so sample mode never leaks write tools.
    real_lease = has_access()
    if not real_lease and not has_access(synthetic_read=True):
        raise frappe.PermissionError
    window_open = real_lease and (_active_ai_window_lease(frappe, site) is not None)
    db_count = getattr(getattr(frappe, "db", None), "count", None)
    invariants = (
        (
            list(frappe.get_all("Company", pluck="name") or []) if callable(getattr(frappe, "get_all", None)) else None,
            db_count("File", {"is_private": 0}) if callable(db_count) else None,
        )
        if window_open else None
    )
    args = frappe.form_dict
    if mcp:
        payload = request.get_json()
        if not isinstance(payload, dict):
            raise frappe.PermissionError
        mcp_method = payload.get("method")
        if mcp_method in ("initialize", "notifications/initialized", "ping", "tools/list", "server/discover"):
            resp = frappe.api.handle(request)
            if not window_open and mcp_method in ("tools/list", "server/discover"):
                resp = _filter_mcp_readonly_tools(frappe, resp)
            return _finalize_ai_response(frappe, resp, invariants)
        params = payload.get("params", {})
        allowed_tools = AI_ALL_NATIVE_MCP_TOOLS if window_open else AI_READONLY_MCP_TOOLS
        if mcp_method != "tools/call" or not isinstance(params, dict) or params.get("name") not in allowed_tools:
            raise frappe.PermissionError
        tool_name = params["name"]
        tool_args = params.get("arguments", {})
        if not isinstance(tool_args, dict):
            raise frappe.PermissionError
        target_dt = tool_args.get("doctype")
        if target_dt in AI_FORBIDDEN_TARGET_DOCTYPES:
            raise frappe.PermissionError
        if target_dt == "Company":
            if tool_name in ("create_document", "delete_document"):
                raise frappe.PermissionError
            if tool_args.get("name") and tool_args["name"] != os.environ.get("ERPNEXT_COMPANY"):
                raise frappe.PermissionError
            if tool_name == "call_document_method" and str(tool_args.get("method") or "") in ("delete", "trash", "on_trash"):
                raise frappe.PermissionError
        if target_dt == "File" and tool_name in ("create_document", "update_document"):
            _require_explicit_private_file_doc(frappe, tool_args.get("data"), is_create=(tool_name == "create_document"))
        if tool_name == "call_method" and _is_upload_method_name(tool_args.get("method")):
            _enforce_private_upload_request(frappe, args, tool_args.get("args") if isinstance(tool_args.get("args"), dict) else tool_args)
        _validate_ai_payload_targets(
            frappe,
            tool_args,
            method_name=str(tool_args.get("method") or "") if tool_name in ("call_method", "call_document_method") else "",
        )
        return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)

    if not window_open:
        if request.method == "GET":
            if route := re.fullmatch(r"/api/(?:resource|v2/document)/([^/]+)(?:/([^/]+))?/?", request.path):
                dt = unquote(route[1])
                docname = unquote(route[2]) if route[2] else None
                if "run_method" in args or "method" in args or not _check_ai_company_target(dt, docname):
                    raise frappe.PermissionError
                return _finalize_ai_response(frappe, frappe.api.handle(request), None)
            if re.fullmatch(r"/api/v2/doctype/[^/]+/meta/?", request.path):
                return _finalize_ai_response(frappe, frappe.api.handle(request), None)
            if request.path in ("/api/method/bizhub_erp.api.desktop_boot", LIST_METHOD):
                if args.get("doctype") in AI_FORBIDDEN_TARGET_DOCTYPES:
                    raise frappe.PermissionError
                return _finalize_ai_response(frappe, frappe.api.handle(request), None)
            if request.path == PERMISSION_METHOD and args.get("perm_type", args.get("ptype")) == "read":
                return _finalize_ai_response(frappe, frappe.api.handle(request), None)
        elif request.method == "POST" and request.path == LIST_METHOD:
            allowed_list_keys = {"doctype", "fields", "filters", "or_filters", "order_by",
                                 "limit_start", "limit_page_length", "parent"}
            if set(args) <= allowed_list_keys and args.get("doctype") not in AI_FORBIDDEN_TARGET_DOCTYPES:
                return _finalize_ai_response(frappe, frappe.api.handle(request), None)
        raise frappe.PermissionError

    is_upload_route = request.path in ("/api/method/upload_file", "/api/v2/method/upload_file", "/api/v2/method/frappe.handler.upload_file")
    req_payload = _extract_request_payload(frappe, request) if not is_upload_route else dict(args)
    if route := re.fullmatch(r"/api/(?:resource|v2/document)/([^/]+)(?:/([^/]+))?/?", request.path):
        dt = unquote(route[1])
        docname = unquote(route[2]) if route[2] else None
        if dt in AI_FORBIDDEN_TARGET_DOCTYPES:
            raise frappe.PermissionError
        if dt == "Company" and (request.method in ("POST", "DELETE") or (docname and docname != os.environ.get("ERPNEXT_COMPANY"))):
            raise frappe.PermissionError
        if dt == "File" and request.method in ("POST", "PUT", "PATCH"):
            doc_body = _extract_rest_doc_payload(frappe, request, args)
            _require_explicit_private_file_doc(frappe, doc_body, is_create=(request.method == "POST"))
            _validate_ai_payload_targets(frappe, doc_body)
        _validate_ai_payload_targets(frappe, req_payload)
        if request.method in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    if doc_method := re.fullmatch(r"/api/v2/document/([^/]+)/([^/]+)/method/([^/]+)/?", request.path):
        dt, docname, mname = unquote(doc_method[1]), unquote(doc_method[2]), unquote(doc_method[3])
        if not _check_ai_company_target(dt, docname) or (dt == "Company" and mname in ("delete", "trash", "on_trash")):
            raise frappe.PermissionError
        _validate_ai_payload_targets(frappe, req_payload, method_name=mname)
        if request.method in ("GET", "POST"):
            return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    if re.fullmatch(r"/api/v2/doctype/[^/]+/meta/?", request.path):
        if request.method in ("GET", "POST"):
            return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    if is_upload_route and request.method == "POST":
        _enforce_private_upload_request(frappe, args, req_payload)
        _validate_ai_payload_targets(frappe, dict(args), method_name="upload_file")
        return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    if v2_method := re.fullmatch(r"/api/v2/method/(?!bizhub_ai_window(?:/|$))([^/]+)/?", request.path):
        mname = unquote(v2_method[1])
        if _is_upload_method_name(mname):
            if request.method != "POST":
                raise frappe.PermissionError
            _enforce_private_upload_request(frappe, args, req_payload)
        _validate_ai_payload_targets(frappe, req_payload, method_name=mname)
        if request.method in ("GET", "POST"):
            return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    if (request.path in (LIST_METHOD, PERMISSION_METHOD, "/api/method/bizhub_erp.api.desktop_boot")
            or request.path.startswith("/api/method/frappe.core.doctype.data_import.data_import.")):
        _validate_ai_payload_targets(frappe, req_payload, method_name=request.path.removeprefix("/api/method/"))
        if request.path.startswith("/api/method/frappe.core.doctype.data_import.data_import."):
            imp_name = req_payload.get("data_import") or req_payload.get("data_import_name")
            if isinstance(imp_name, str) and imp_name.strip() and hasattr(frappe, "db") and callable(getattr(frappe.db, "get_value", None)):
                ref_dt = frappe.db.get_value("Data Import", imp_name.strip(), "reference_doctype")
                if ref_dt in AI_FORBIDDEN_TARGET_DOCTYPES or ref_dt == "Company":
                    raise frappe.PermissionError
        if request.method in ("GET", "POST"):
            return _finalize_ai_response(frappe, frappe.api.handle(request), invariants)
    raise frappe.PermissionError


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
    ai_window = request.path.rstrip("/") == "/api/method/bizhub_ai_window"
    if "HTTP_AUTHORIZATION" not in environ and not mcp and not identify and not ai_window:
        return web.application(environ, start_response)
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
        if ai_window:
            response = handle_ai_window(frappe, request, environ, user, site, roles)
        elif identify and request.method in ("GET", "POST"):
            response = frappe.api.handle(request)
            frappe.cache.set_value("bizhub:verified:" + user, user, expires_in_sec=10)
        elif user == f"bizhub-ai@{site}" and AI_MAINTENANCE_ROLE in roles and "System Manager" not in roles:
            response = ai_maintenance_request(frappe, request, site, mcp=mcp)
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
