"""数电票多载体安全解析（三方合议 6.1“数电票处理顺序”）：只读原件、不碰账本。

为什么这样排：同一张票常有 XML、PDF、OFD 几份，结构化税务 XML 最准，PDF 文字和版式只能辅证。
- XML 用 defusedxml 禁 DTD、实体和外部引用解析（防 XXE、实体膨胀）；只有票号、日期、双方税号、未税、税额、
  价税合计都在且“未税＋税额＝价税合计”的才算税务数据，普通版式 XML 不当发票。
- PDF 先看内嵌附件里的税务 XML，再读文字；文字只取票号、日期、金额和双方名称税号，标明来自版式。
- OFD 用标准库 zipfile 受限枚举：条目数、单件和总展开字节、压缩比都设上限，拒绝路径越界、重复条目和
  套娃压缩包（防 zip bomb、路径穿越）；按 OFD 清单找内嵌附件 XML，找不到就“需补件”，原件照留。
- 不装 Java、不渲染 OFD，不把二维码当官方验真；验签不做，一律视为“未验证”。
字段名对照表按税局数电票 XML 常见写法和拼音缩写列出，未拿到真实票样前不承诺每种版本都认得：认不得就补件。
"""

from __future__ import annotations

import hashlib
import io
import posixpath
import re
import zipfile
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal, InvalidOperation

from defusedxml import ElementTree as SafeET
from defusedxml.common import DefusedXmlException

# 上限按一张票的正常大小留足余量：数电票 XML 几十 KB，OFD/PDF 通常不过 1 MB。
MAX_FILE_BYTES = 20 * 1024 * 1024
MAX_XML_BYTES = 4 * 1024 * 1024
MAX_OFD_ENTRIES = 512
MAX_OFD_MEMBER_BYTES = 8 * 1024 * 1024
MAX_OFD_TOTAL_BYTES = 32 * 1024 * 1024
MAX_COMPRESSION_RATIO = 200
MAX_PDF_PAGES = 10
MAX_PDF_ATTACHMENTS = 8
MAX_PDF_CONTENT_BYTES = 2 * 1024 * 1024
_CENT = Decimal("0.01")
_STRUCTURED = ("xml", "ofd_attachment", "pdf_attachment")

# 本地名（去命名空间、转小写、去 - 和 _）→ 字段；同一字段按先后取第一个有值的。
_ALIASES = {
    "number": ("invoicenumber", "invoiceno", "einvoicenumber", "fphm"),
    "date": ("issuetime", "invoicedate", "issuedate", "kprq", "requesttime"),
    "seller_tax_id": ("selleridnum", "sellertaxid", "sellertaxno", "xsfnsrsbh", "xhfnsrsbh", "xhfsbh"),
    "seller_name": ("sellername", "xsfmc", "xhfmc"),
    "buyer_tax_id": ("buyeridnum", "buyertaxid", "buyertaxno", "gmfnsrsbh", "ghfnsrsbh", "ghfsbh"),
    "buyer_name": ("buyername", "gmfmc", "ghfmc"),
    "net": ("totalamwithouttax", "totalamountwithouttax", "hjje"),
    "tax": ("totaltaxam", "totaltaxamount", "hjse"),
    "total": ("totaltaxincludedamount", "totalamountwithtax", "jshj", "jshjxx"),
    "original_number": ("originalinvoicenumber", "blueinvoicenumber", "correspondingblueinvoiceno",
                        "redinvoiceoriginalno", "yfphm", "lzfphm", "dylzfphm"),
    "invoice_type": ("invoicetype", "einvoicetype", "fppz", "fplx"),
}
_NUMBER = re.compile(r"^\d{8,20}$")
_TAX_ID = re.compile(r"^[0-9A-Z]{15,20}$")


class CarrierRejected(ValueError):
    """原件不安全或超限：不解析，原样留档并说明原因。"""


@dataclass(frozen=True)
class InvoiceFace:
    number: str
    date: str
    seller_name: str
    seller_tax_id: str
    buyer_name: str
    buyer_tax_id: str
    net: Decimal
    tax: Decimal
    total: Decimal
    original_number: str = ""
    invoice_type: str = ""

    @property
    def is_red(self) -> bool:
        return self.total < 0

    def comparable(self) -> tuple:
        """多份载体核是否同一张票：票号、日期、金额、双方税号和原票号都要一致（双方顺序不论，版式文字分不清左右）。"""
        return (self.number, self.date, self.net, self.tax, self.total,
                frozenset({self.seller_tax_id, self.buyer_tax_id}), self.original_number)


@dataclass(frozen=True)
class Carrier:
    file_name: str
    sha256: str
    container: str                 # xml / pdf / ofd / unknown
    status: str                    # parsed / needs_supplement / rejected
    source: str = ""               # xml / pdf_attachment / pdf_text / ofd_attachment
    face: InvoiceFace | None = None
    reason: str = ""
    verified: bool = False         # 永远 False：不验签、不把二维码当验真

    def summary(self) -> dict:
        out = {"file_name": self.file_name, "sha256": self.sha256, "container": self.container,
               "status": self.status, "source": self.source, "reason": self.reason, "verified": False}
        if self.face:
            out["face"] = face_dict(self.face)
        return out


def face_dict(face: InvoiceFace) -> dict:
    return {"number": face.number, "date": face.date, "seller_name": face.seller_name,
            "seller_tax_id": face.seller_tax_id, "buyer_name": face.buyer_name, "buyer_tax_id": face.buyer_tax_id,
            "net": str(face.net), "tax": str(face.tax), "total": str(face.total),
            "original_number": face.original_number, "invoice_type": face.invoice_type, "is_red": face.is_red}


def _local(tag: object) -> str:
    text = str(tag)
    return re.sub(r"[-_]", "", text.rsplit("}", 1)[-1].rsplit(":", 1)[-1]).lower()


def _amount(text: str) -> Decimal | None:
    cleaned = re.sub(r"[¥￥,\s元]", "", str(text or ""))
    try:
        value = Decimal(cleaned)
    except (InvalidOperation, ValueError):
        return None
    return value.quantize(_CENT) if value.is_finite() else None


def _date(text: str) -> str:
    raw = str(text or "").strip()
    match = re.match(r"(\d{4})\D?(\d{1,2})\D?(\d{1,2})", raw)
    if not match:
        return ""
    try:
        return date(*(int(part) for part in match.groups())).isoformat()
    except ValueError:
        return ""


def _face_from_values(values: dict[str, str]) -> InvoiceFace | None:
    """要素齐、格式对、金额算得平才算税务数据；差一样都不当发票。"""
    number = re.sub(r"\s", "", values.get("number", ""))
    seller, buyer = (re.sub(r"\s", "", values.get(key, "")).upper() for key in ("seller_tax_id", "buyer_tax_id"))
    net, tax, total = (_amount(values.get(key, "")) for key in ("net", "tax", "total"))
    when = _date(values.get("date", ""))
    if not (_NUMBER.match(number) and _TAX_ID.match(seller) and _TAX_ID.match(buyer) and when
            and None not in (net, tax, total)):
        return None
    if abs(net + tax - total) > _CENT / 2:
        return None
    original = re.sub(r"\s", "", values.get("original_number", ""))
    return InvoiceFace(number, when, values.get("seller_name", "").strip(), seller,
                       values.get("buyer_name", "").strip(), buyer, net, tax, total,
                       original if _NUMBER.match(original) else "", values.get("invoice_type", "").strip())


def parse_tax_xml(content: bytes) -> InvoiceFace | None:
    """独立或内嵌的税务 XML；不安全（DTD、实体、外部引用）直接拒，结构不符返回 None。"""
    if len(content) > MAX_XML_BYTES:
        raise CarrierRejected("XML 超过大小上限")
    try:
        root = SafeET.fromstring(content, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise CarrierRejected("XML 含 DTD、实体或外部引用，按不安全原件拒收") from exc
    except SafeET.ParseError:
        return None
    lookup = {alias: name for name, aliases in _ALIASES.items() for alias in aliases}
    values: dict[str, str] = {}
    for element in root.iter():
        name = lookup.get(_local(element.tag))
        text = (element.text or "").strip()
        if name and text and name not in values:
            values[name] = text
    return _face_from_values(values)


_PDF_PATTERNS = {
    "number": re.compile(r"发票号码[:：]?(\d{8,20})"),
    "date": re.compile(r"开票日期[:：]?(\d{4}年\d{1,2}月\d{1,2}日|\d{4}-\d{1,2}-\d{1,2})"),
    "total": re.compile(r"[（(]小写[)）][¥￥]?(-?[\d,]+\.\d{2})"),
    "original_number": re.compile(r"蓝字[^\d]{0,24}?(\d{20})"),
}
_PDF_SUM = re.compile(r"合计[¥￥]?(-?[\d,]+\.\d{2})[¥￥]?(-?[\d,]+\.\d{2})")
_PDF_PARTY = re.compile(r"名称[:：]([^:：]{2,60}?)(?:统一社会信用代码/纳税人识别号|纳税人识别号|统一社会信用代码)[:：]([0-9A-Z]{15,20})")


def parse_pdf_text(text: str) -> InvoiceFace | None:
    """版式文字：去掉空白后按票面标签取；双方按出现先后记为购买方、销售方（数电票版式左购右销），方向由本方税号再定。"""
    flat = re.sub(r"\s", "", text or "")
    values = {key: (pattern.search(flat).group(1) if pattern.search(flat) else "") for key, pattern in _PDF_PATTERNS.items()}
    if match := _PDF_SUM.search(flat):
        values["net"], values["tax"] = match.groups()
    parties = _PDF_PARTY.findall(flat)
    if len(parties) >= 2:
        (values["buyer_name"], values["buyer_tax_id"]), (values["seller_name"], values["seller_tax_id"]) = parties[:2]
    return _face_from_values(values)


def _safe_member_name(name: str) -> bool:
    if not name or "\\" in name or name.startswith("/") or re.match(r"^[A-Za-z]:", name):
        return False
    return ".." not in name.split("/")


def _ofd_members(content: bytes) -> dict[str, bytes]:
    """受限展开 OFD：先按目录核上限，再逐件限量读出（不信头部声明的大小）。"""
    try:
        archive = zipfile.ZipFile(io.BytesIO(content))
    except zipfile.BadZipFile as exc:
        raise CarrierRejected("OFD 不是有效的压缩包") from exc
    infos = archive.infolist()
    if len(infos) > MAX_OFD_ENTRIES:
        raise CarrierRejected("OFD 条目数超过上限")
    names = [info.filename for info in infos]
    if len(set(names)) != len(names):
        raise CarrierRejected("OFD 有重复条目")
    declared = 0
    for info in infos:
        if not _safe_member_name(info.filename):
            raise CarrierRejected("OFD 条目路径越界")
        if info.filename.lower().endswith((".zip", ".ofd", ".jar", ".rar", ".7z")):
            raise CarrierRejected("OFD 内含压缩包，按递归附件拒收")
        if info.file_size > MAX_OFD_MEMBER_BYTES:
            raise CarrierRejected("OFD 单个条目展开超限")
        if info.compress_size and info.file_size / info.compress_size > MAX_COMPRESSION_RATIO:
            raise CarrierRejected("OFD 压缩比过高，疑似压缩炸弹")
        declared += info.file_size
        if declared > MAX_OFD_TOTAL_BYTES:
            raise CarrierRejected("OFD 展开总量超限")
    members: dict[str, bytes] = {}
    total = 0
    for info in infos:
        if info.is_dir():
            continue
        with archive.open(info) as handle:
            data = handle.read(MAX_OFD_MEMBER_BYTES + 1)
        total += len(data)
        if len(data) > MAX_OFD_MEMBER_BYTES or len(data) > info.file_size or total > MAX_OFD_TOTAL_BYTES:
            raise CarrierRejected("OFD 实际展开量与目录不符或超限")
        members[info.filename] = data
    return members


def _xml_root(data: bytes):
    try:
        return SafeET.fromstring(data, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except DefusedXmlException as exc:
        raise CarrierRejected("OFD 清单含 DTD 或实体") from exc
    except SafeET.ParseError:
        return None


def _resolve(base_file: str, location: str) -> str:
    location = location.strip().lstrip("/") if location.strip().startswith("/") else posixpath.join(
        posixpath.dirname(base_file), location.strip())
    return posixpath.normpath(location)


def _ofd_attachment_paths(members: dict[str, bytes]) -> list[str]:
    """OFD.xml → DocRoot（Document.xml）→ Attachments 清单 → 各附件 FileLoc；清单缺失才退到 Attachs 目录下的 XML。"""
    found: list[str] = []
    root = _xml_root(members.get("OFD.xml", b""))
    documents = [] if root is None else [_resolve("OFD.xml", el.text or "") for el in root.iter()
                                         if _local(el.tag) == "docroot" and (el.text or "").strip()]
    for document in documents:
        doc_root = _xml_root(members.get(document, b""))
        if doc_root is None:
            continue
        for listing in (_resolve(document, el.text or "") for el in doc_root.iter()
                        if _local(el.tag) == "attachments" and (el.text or "").strip()):
            listing_root = _xml_root(members.get(listing, b""))
            if listing_root is None:
                continue
            for el in listing_root.iter():
                if _local(el.tag) == "fileloc" and (el.text or "").strip():
                    found.append(_resolve(listing, el.text))
    if not found:
        found = [name for name in members if "attachs" in name.lower().split("/")]
    return [name for name in dict.fromkeys(found) if name in members and name.lower().endswith(".xml")
            and _safe_member_name(name)]


def _pick(faces: list[InvoiceFace], source: str, carrier: Carrier) -> Carrier:
    distinct = {face.comparable() for face in faces}
    if len(distinct) > 1:
        return replace(carrier, status="needs_supplement", reason="同一原件内几份税务数据不一致，进待审")
    if faces:
        return replace(carrier, status="parsed", source=source, face=faces[0])
    return carrier


def read_carrier(file_name: str, content: bytes) -> Carrier:
    """按实际容器读一份原件；不安全的拒收，读不出税务数据的标“需补件”，原件由调用方原样存证。"""
    digest = hashlib.sha256(content).hexdigest()
    head = content[:8]
    container = ("pdf" if head.startswith(b"%PDF") else "ofd" if head.startswith(b"PK")
                 else "xml" if content.lstrip()[:1] == b"<" else "unknown")
    carrier = Carrier(file_name, digest, container, "needs_supplement",
                      reason="没有可用的结构化税务数据，请补同票 XML、PDF 或清晰图")
    try:
        if len(content) > MAX_FILE_BYTES:
            raise CarrierRejected("原件超过大小上限")
        if container == "xml":
            face = parse_tax_xml(content)
            return replace(carrier, status="parsed", source="xml", face=face) if face else replace(
                carrier, reason="这份 XML 不是税务发票数据（版式或其他结构），请补同票税务 XML")
        if container == "ofd":
            members = _ofd_members(content)
            faces = [face for path in _ofd_attachment_paths(members) if (face := parse_tax_xml(members[path]))]
            result = _pick(faces, "ofd_attachment", carrier)
            return result if result.face or result.reason != carrier.reason else replace(
                carrier, reason="OFD 只有版式、没有内嵌税务 XML，原件已留，请补同票 XML 或 PDF")
        if container == "pdf":
            return _read_pdf(content, carrier)
    except CarrierRejected as exc:
        return replace(carrier, status="rejected", reason=str(exc))
    return replace(carrier, reason="认不出文件类型，请补 XML、PDF 或 OFD")


def _stream_length(obj) -> int:
    """流解码前的原始字节数（pypdf 读入时去掉了 /Length，取它存的原始数据）；取不到按超限算（宁拒不放）。
    单个流解码另有 pypdf 自带的 75 MB 上限。"""
    obj = obj.get_object() if hasattr(obj, "get_object") else obj
    if isinstance(obj, list):
        return sum(_stream_length(item) for item in obj)
    raw = getattr(obj, "_data", None)
    return len(raw) if isinstance(raw, (bytes, bytearray)) else MAX_PDF_CONTENT_BYTES + 1


def _decoded_too_large(stream) -> bool:
    """解码前先按限额试展开：无压缩看原长；只认 FlateDecode 时用 zlib 限量解压，超了就拒；别的压缩方式一律拒。"""
    import zlib

    raw = getattr(stream, "_data", None)
    if not isinstance(raw, (bytes, bytearray)):
        return True
    filters = stream.get("/Filter")
    filters = [] if filters is None else [str(f) for f in filters] if isinstance(filters, list) else [str(filters)]
    if not filters:
        return len(raw) > MAX_XML_BYTES
    if filters != ["/FlateDecode"]:
        return True
    try:
        inflater = zlib.decompressobj()
        out = inflater.decompress(bytes(raw), MAX_XML_BYTES + 1)
        return len(out) > MAX_XML_BYTES or bool(inflater.unconsumed_tail)
    except zlib.error:
        return True


def _read_pdf(content: bytes, carrier: Carrier) -> Carrier:
    """内嵌件按附件对象逐个数、先看声明大小再解码；页面文字先核内容流总长。单个流解码另有 pypdf 自带上限。"""
    from pypdf import PdfReader
    from pypdf.errors import PdfReadError

    try:
        reader = PdfReader(io.BytesIO(content))
        if len(reader.pages) > MAX_PDF_PAGES:
            raise CarrierRejected("PDF 页数超过上限")
        faces: list[InvoiceFace] = []
        for index, attachment in enumerate(reader.attachment_list):
            if index >= MAX_PDF_ATTACHMENTS:
                raise CarrierRejected("PDF 内嵌附件过多")
            if not str(attachment.name or "").lower().endswith(".xml"):
                continue
            declared = attachment.size
            if (declared is not None and int(declared) > MAX_XML_BYTES) \
                    or _stream_length(attachment._embedded_file) > MAX_XML_BYTES \
                    or _decoded_too_large(attachment._embedded_file.get_object()):
                raise CarrierRejected("PDF 内嵌 XML 超过大小上限")
            blob = attachment.content
            if len(blob) > MAX_XML_BYTES:
                raise CarrierRejected("PDF 内嵌 XML 超过大小上限")
            if face := parse_tax_xml(blob):
                faces.append(face)
        picked = _pick(faces, "pdf_attachment", carrier)
        if picked.face or picked.reason != carrier.reason:
            return picked
        budget = sum(_stream_length(page.get("/Contents")) for page in reader.pages if page.get("/Contents") is not None)
        if budget > MAX_PDF_CONTENT_BYTES:
            raise CarrierRejected("PDF 页面内容过大")
        text = "\n".join(page.extract_text() or "" for page in reader.pages)
    except CarrierRejected:
        raise
    except (PdfReadError, ValueError, KeyError, TypeError, AttributeError):
        return replace(carrier, reason="PDF 读不出文字，请补同票 XML 或清晰图")
    face = parse_pdf_text(text)
    return replace(carrier, status="parsed", source="pdf_text", face=face) if face else carrier


@dataclass
class Ticket:
    """同一张票的全部载体：数电票号全国唯一，按票号归并；销方税号另核（不同销方同号进待审）。"""
    number: str
    direction: str                 # issued / received / unknown
    face: InvoiceFace
    carriers: list[Carrier] = field(default_factory=list)
    status: str = "ready"          # ready / conflict / subject_mismatch / layout_only
    reason: str = ""

    @property
    def structured(self) -> bool:
        return any(carrier.source in _STRUCTURED for carrier in self.carriers)


def group_tickets(carriers: list[Carrier], own_tax_id: str) -> tuple[list[Ticket], list[Carrier], list[Carrier]]:
    """归并同票多载体：返回（票、需补件或拒收的原件、重复上传的同一文件）。
    结构化载体优先作票面；几份载体要素不一致整张进待审，不挑一个覆盖（合议 6.1）。
    只有版式文字时双方按“左购右销”读，方向仍由本方税号定，标明未经结构化核对。"""
    own = str(own_tax_id or "").strip().upper()
    seen: set[str] = set()
    tickets: dict[str, Ticket] = {}
    leftovers, duplicates = [], []
    for carrier in carriers:
        if carrier.sha256 in seen:
            duplicates.append(carrier)
            continue
        seen.add(carrier.sha256)
        if carrier.face is None:
            leftovers.append(carrier)
            continue
        ticket = tickets.setdefault(carrier.face.number, Ticket(carrier.face.number, "unknown", carrier.face))
        ticket.carriers.append(carrier)
    for ticket in tickets.values():
        structured = [c for c in ticket.carriers if c.source in _STRUCTURED]
        ticket.face = (structured or ticket.carriers)[0].face
        if len({c.face.comparable() for c in ticket.carriers}) > 1 \
                or len({c.face.seller_tax_id for c in structured}) > 1:
            ticket.status, ticket.reason = "conflict", "同一张票的几份载体金额、日期或税号不一致，进待审"
            continue
        if own and own == ticket.face.seller_tax_id:
            ticket.direction = "issued"
        elif own and own == ticket.face.buyer_tax_id:
            ticket.direction = "received"
        else:
            ticket.status, ticket.reason = "subject_mismatch", "购销双方都不是本公司税号，不归本公司"
            continue
        if not structured:
            # 版式文字左右可能读反，方向和对方不能只凭它定：请本人确认或补同票 XML。
            ticket.status, ticket.reason = "layout_only", "只有版式文字，票面未经结构化税务数据核对，请确认或补同票 XML"
    return list(tickets.values()), leftovers, duplicates
