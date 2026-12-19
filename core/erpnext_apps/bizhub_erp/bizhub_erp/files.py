"""Native attachment previews and classification."""

import json
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.parse import quote, unquote

import frappe
from frappe.utils import cint
from frappe.utils.image import Image, ImageOps
from werkzeug.exceptions import Forbidden, UnsupportedMediaType
from werkzeug.utils import send_file

from bizhub_erp.ledger_apply import PAGE_WRITER_ROLE, WRITER_ROLE, private_attachment_path, private_file_fingerprint


THUMBNAIL_METHOD = "/api/method/bizhub_erp.files.thumbnail"
ARCHIVE_PREFIX = "/private/files/legacy/media/"
ARCHIVE_CACHE = "private, max-age=31536000, immutable"
RASTER_EXTENSIONS = {".avif", ".bmp", ".gif", ".heic", ".heif", ".jpeg", ".jpg", ".png", ".tif", ".tiff", ".webp"}


def _folder_parts(path):
    parts = path.strip().split("/")
    if parts[0] == "Home":
        parts = parts[1:]
    if any(not part.strip() or part.strip() in {".", ".."} or "\\" in part for part in parts):
        frappe.throw("附件目录无效")
    return [part.strip() for part in parts]


def _ensure_folder(folder_path: str) -> str:
    parent = "Home"
    for part in _folder_parts(folder_path):
        name = f"{parent}/{part}"
        if not frappe.db.exists("File", name):
            frappe.get_doc({"doctype": "File", "file_name": part, "is_folder": 1, "folder": parent}).insert(
                ignore_permissions=True, ignore_if_duplicate=True,
            )
        if not frappe.db.get_value("File", name, "is_folder", for_update=True):
            frappe.throw("附件目录无效")
        parent = name
    return parent


def _tag_values(tags):
    if isinstance(tags, str):
        tags = json.loads(tags)
    if not isinstance(tags, list) or any(
        not isinstance(tag, str) or not tag.strip() or "," in tag or len(tag.strip()) > 140 for tag in tags
    ):
        frappe.throw("附件标签无效")
    return list(dict.fromkeys(tag.strip() for tag in tags))


def _set_file_tags(file_doc, tags: list[str]):
    filters = {"document_type": "File", "document_name": file_doc.name}
    links = frappe.get_all("Tag Link", filters=filters, fields=["name", "tag"], order_by="name")
    kept = set()
    for link in links:
        if link.tag in tags and link.tag not in kept:
            kept.add(link.tag)
        else:
            frappe.db.delete("Tag Link", {"name": link.name})
    for tag in tags:
        if not frappe.db.exists("Tag", tag):
            frappe.get_doc({"doctype": "Tag", "name": tag}).insert(ignore_permissions=True, ignore_if_duplicate=True)
        if tag not in kept:
            frappe.get_doc({
                "doctype": "Tag Link", **filters, "tag": tag, "title": file_doc.file_name,
            }).insert(ignore_permissions=True)
    joined = ",".join(tags)
    if file_doc.get("_user_tags") != joined:
        frappe.db.set_value("File", file_doc.name, "_user_tags", joined, update_modified=False)
    return joined


def _classify_file(doc, tags, folder, set_parent_image, *, keep_parent_image=False):
    if doc.is_folder or not doc.file_url:
        frappe.throw("请选择有效的附件")
    if folder is not None:
        folder = _ensure_folder(folder)
        if folder != doc.folder:
            frappe.db.set_value("File", doc.name, "folder", folder, update_modified=False)
    if set_parent_image and doc.attached_to_doctype and doc.attached_to_name:
        kind, name = doc.attached_to_doctype, doc.attached_to_name
        if frappe.get_meta(kind).has_field("image"):
            parent = frappe.db.get_value(kind, name, ["name", "image"], as_dict=True, for_update=True)
            if parent and (not keep_parent_image or not parent.image) and parent.image != doc.file_url:
                frappe.db.set_value(kind, name, "image", doc.file_url, update_modified=False)
    return {
        "name": doc.name,
        "_user_tags": _set_file_tags(doc, tags) if tags is not None else doc.get("_user_tags"),
        "folder": folder if folder is not None else doc.folder,
    }


@frappe.whitelist(methods=["POST"])
def set_attachment_classification(file: str, tags=None, folder: str | None = None,
                                  set_parent_image: int | bool = False) -> dict:
    roles = set(frappe.get_roles())
    if not roles.intersection({WRITER_ROLE, PAGE_WRITER_ROLE}):
        frappe.throw("没有附件分类权限", frappe.PermissionError)
    doc = frappe.get_doc("File", file, for_update=True)
    if WRITER_ROLE not in roles and not doc.is_downloadable():
        frappe.throw("没有读取该附件的权限", frappe.PermissionError)
    if cint(set_parent_image) and WRITER_ROLE not in roles:
        if doc.attached_to_doctype and doc.attached_to_name:
            frappe.get_doc(doc.attached_to_doctype, doc.attached_to_name).check_permission("write")
    return _classify_file(doc, _tag_values(tags) if tags is not None else None, folder, cint(set_parent_image))


def _has_other_attachment(doc, expected_doctype):
    if doc.is_folder or not doc.file_url or not expected_doctype or doc.attached_to_doctype != expected_doctype:
        return False
    other = frappe.qb.DocType("File")
    urls = (
        frappe.qb.from_(other).select(other.file_url).where(
            (other.is_folder == 0) & (other.name != doc.name) & (other.file_url == doc.file_url)
            & other.attached_to_doctype.notin(("", expected_doctype))
            & (other.attached_to_name != "")
        ).for_update().run(pluck=True)
    )
    return doc.file_url in urls


@frappe.whitelist(methods=["POST"])
def apply_attachment_classification_batch(payload: str | None = None) -> dict:
    if WRITER_ROLE not in frappe.get_roles():
        frappe.throw("没有批量附件分类权限", frappe.PermissionError)
    request = json.loads(payload or "{}")
    if not isinstance(request, dict) or type(request.get("preview")) is not bool or not isinstance(request.get("items"), list):
        frappe.throw("附件分类请求无效")
    preview = request["preview"]
    result = {"preview": preview, "classified": 0, "detached": 0, "skipped": []}
    try:
        for item in request["items"]:
            name, op = item["file"], item["op"]
            try:
                doc = frappe.get_doc("File", name, for_update=True)
            except frappe.DoesNotExistError:
                result["skipped"].append({"file": name, "reason": "missing_file"})
                continue
            if op == "fingerprint":
                if (not doc.is_private or doc.is_folder or not (doc.file_url or "").startswith("/private/files/legacy/")
                        or doc.file_url != item.get("file_url")):
                    result["skipped"].append({"file": name, "reason": "changed_attachment"})
                    continue
                if doc.content_hash:
                    continue
                try:
                    fingerprint = private_file_fingerprint(private_attachment_path(doc.file_url))
                except OSError:
                    result["skipped"].append({"file": name, "reason": "unreadable_file"})
                    continue
                if not preview and fingerprint["content_hash"] != item.get("expected_content_hash"):
                    result["skipped"].append({"file": name, "reason": "changed_content"})
                    continue
                if not preview:
                    frappe.db.set_value("File", name, fingerprint, update_modified=False)
                result.setdefault("fingerprints", []).append({"file": name, **fingerprint})
            elif op == "classify":
                if doc.is_folder or not doc.file_url:
                    result["skipped"].append({"file": name, "reason": "invalid_attachment"})
                    continue
                if "expected_tags" in item and (
                    (doc.get("_user_tags") or "") != item["expected_tags"] or doc.file_url != item["expected_url"]
                    or (doc.folder or "") != item["expected_folder"]
                ):
                    result["skipped"].append({"file": name, "reason": "changed_tags"})
                    continue
                if item.get("only_if_untagged") is True and doc.get("_user_tags"):
                    result["skipped"].append({"file": name, "reason": "already_tagged"})
                    continue
                tags, folder = item.get("tags"), item.get("folder")
                if tags is not None:
                    tags = _tag_values(tags)
                if preview and folder is not None:
                    _folder_parts(folder)
                if not preview:
                    _classify_file(doc, tags, folder, item.get("set_parent_image") is True, keep_parent_image=True)
                result["classified"] += 1
            elif op == "detach_duplicate":
                if not _has_other_attachment(doc, item.get("expected_doctype")):
                    result["skipped"].append({"file": name, "reason": "no_other_attachment"})
                    continue
                if not preview:
                    frappe.db.delete("Tag Link", {"document_type": "File", "document_name": name})
                    frappe.db.delete("File", {"name": name})
                result["detached"] += 1
            else:
                frappe.throw("附件分类操作无效")
    finally:
        if preview:
            frappe.db.rollback()
    return result


def _is_local_image(file):
    prefix = "/private/files/" if file.is_private else "/files/"
    return (
        not file.is_folder
        and (file.file_url or "").startswith(prefix)
        and Path(file.file_name or "").suffix.lower() in RASTER_EXTENSIONS
    )


def _source_path(file):
    root = Path(frappe.get_site_path("private" if file.is_private else "public", "files")).resolve()
    prefix = "/private/files/" if file.is_private else "/files/"
    path = (root / unquote(file.file_url.removeprefix(prefix))).resolve()
    return path if path.is_relative_to(root) else None


def _thumbnail_path(file):
    key = sha256(f"{file.name}\0{file.file_url}\0{file.content_hash or ''}".encode()).hexdigest()
    return Path(frappe.get_site_path("private", "bizhub-thumbnails", key[:2], f"{key}.webp"))


def _ensure_thumbnail(file):
    path = _thumbnail_path(file)
    if not path.is_file():
        source = _source_path(file)
        if source is None:
            return None
        try:
            with Image.open(source) as image:
                if image.width * image.height > 48_000_000:
                    return None
                image.thumbnail((320, 320), Image.Resampling.LANCZOS)
                preview = ImageOps.exif_transpose(image)
                preview = preview.convert("RGBA" if "A" in preview.getbands() or "transparency" in preview.info else "RGB")
                preview.info.clear()
        except (OSError, Image.DecompressionBombError):
            return None

        # Readers can only see a complete image, even if a worker and a request generate it together.
        path.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            try:
                preview.save(output, format="WEBP", quality=72)
                output.close()
                temporary.replace(path)
            finally:
                temporary.unlink(missing_ok=True)

    url = f"{THUMBNAIL_METHOD}?file={quote(file.name, safe='')}"
    if file.thumbnail_url != url:
        file.db_set("thumbnail_url", url, update_modified=False)
        frappe.local.flags.commit = True
    return path


@frappe.whitelist(methods=["GET"])
def thumbnail(file: str):
    """Generate on first view and serve the persisted preview on subsequent requests."""
    doc = frappe.get_doc("File", file)
    # This is the same permission check used by Frappe's /private/files download.
    if frappe.session.user == "Guest" or not doc.is_downloadable():
        raise Forbidden()
    if not _is_local_image(doc):
        raise UnsupportedMediaType()
    path = _ensure_thumbnail(doc)
    if path is None:
        raise UnsupportedMediaType()
    response = send_file(
        path.absolute(), frappe.request.environ, mimetype="image/webp", conditional=True,
    )
    response.headers["Cache-Control"] = ARCHIVE_CACHE if doc.file_url.startswith(ARCHIVE_PREFIX) else "private, no-cache"
    response.vary.update(("Cookie", "Authorization"))
    return response


def _is_archive_request(request):
    return (
        request.method in ("GET", "HEAD")
        and request.path.startswith(ARCHIVE_PREFIX)
        and Path(request.path).suffix.lower() in RASTER_EXTENSIONS
    )


def keep_archive_cache_partition():
    # Nginx's internal X-Accel redirect copies Cache-Control but drops Vary.
    # Use Frappe's ordinary file response so the browser keeps accounts apart.
    request = frappe.request
    if _is_archive_request(request):
        request.environ.pop("HTTP_X_USE_X_ACCEL_REDIRECT", None)


def cache_archive_image(request, response):
    """Opt in to browser caching only after Frappe authorizes the immutable archive original."""
    if (
        _is_archive_request(request)
        and response is not None
        and response.status_code in (200, 304)
        and response.mimetype.startswith("image/")
    ):
        response.headers["Cache-Control"] = ARCHIVE_CACHE
        response.vary.update(("Cookie", "Authorization"))


def queue_thumbnail(file, method=None):
    if _is_local_image(file):
        frappe.enqueue("bizhub_erp.files.generate_thumbnail", file=file.name, enqueue_after_commit=True)


def remove_thumbnail(file, method=None):
    if _is_local_image(file):
        path = _thumbnail_path(file)
        frappe.db.after_commit.add(lambda: path.unlink(missing_ok=True))


def generate_thumbnail(file):
    if frappe.db.exists("File", file):
        doc = frappe.get_doc("File", file)
        if _is_local_image(doc):
            return _ensure_thumbnail(doc) is not None
    return False
