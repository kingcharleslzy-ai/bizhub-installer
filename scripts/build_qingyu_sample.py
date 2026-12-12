#!/usr/bin/env python3
"""Deterministically build the fictional QY (青屿样板商贸) 30-day sample pack.

Development-only. The output under examples/qingyu-trading/ is committed and
pinned by SHA-256 in its manifest; installers only verify those bytes and never
run this script. Every business name, number and document is fictional, every
image carries the visible label 虚构样本，不可报销, and nothing references a real
person, company, payment code, phone number, tax number or reachable address.

Text glyphs are rasterized once through scripts/rasterize_text.swift (macOS
CoreText) from an OFL-licensed font given by --font. Everything else uses the
Python standard library: PNG, baseline JPEG, PDF, OFD, XLSX, WAV and EML writers
are below. expected/ files are hand-written and are never produced here.
"""
from __future__ import annotations

import argparse
import base64
import csv
import hashlib
import io
import json
import math
import struct
import subprocess
import zipfile
import zlib
from datetime import date, timedelta
from email.message import EmailMessage
from email.policy import default as email_policy
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PACK = ROOT / "examples/qingyu-trading"
LABEL = "虚构样本，不可报销"
COMPANY = "青屿样板商贸（QY）"
CUSTOMER_A = "样板门店甲"
CUSTOMER_B = "样板门店乙"
SUPPLIER = "样板配件厂"
EMPLOYEE = "样板经办甲"
# Deliberately non-registrable identifiers, shared by masters and all carriers.
TAX_IDS = {COMPANY: "QYSAMPLE0000000001", SUPPLIER: "SPSAMPLE0000000002", CUSTOMER_A: "CASAMPLE0000000003"}
OPENING_DATE = date(2026, 3, 31)
INVOICE_IN, INVOICE_OUT, INVOICE_RED = "000004060001", "000004130001", "000004150001"


def day_date(day: int) -> str:
    return (OPENING_DATE + timedelta(days=day)).isoformat()


ZIP_TIME = (1980, 1, 1, 0, 0, 0)
DEFAULT_FONT = Path.home() / "Library/Fonts/IBMPlexSansSC-Regular.ttf"


# ---------------------------------------------------------------- raster text
class Glyphs:
    def __init__(self, font: Path):
        self.font = font
        self.cache: dict[tuple[str, int], tuple[int, int, bytes]] = {}

    def load(self, requests: set[tuple[str, int]]) -> None:
        items = sorted(requests - set(self.cache))
        if not items:
            return
        payload = json.dumps({"font": str(self.font), "items": [{"text": t, "size": s} for t, s in items]})
        out = subprocess.run(["swift", str(ROOT / "scripts/rasterize_text.swift")], input=payload.encode(),
                             capture_output=True, check=True).stdout
        for key, bitmap in zip(items, json.loads(out)):
            self.cache[key] = (bitmap["w"], bitmap["h"], base64.b64decode(bitmap["gray"]))


class Canvas:
    def __init__(self, width: int, height: int):
        self.w, self.h = width, height
        self.px = bytearray([250]) * (width * height)

    def rect(self, x0: int, y0: int, x1: int, y1: int, value: int = 40, fill: bool = False) -> None:
        for y in range(max(0, y0), min(self.h, y1)):
            for x in range(max(0, x0), min(self.w, x1)):
                if fill or y in (y0, y1 - 1) or x in (x0, x1 - 1):
                    self.px[y * self.w + x] = value

    def text(self, glyphs: Glyphs, x: int, y: int, value: str, size: int, ink: int = 20) -> None:
        w, h, gray = glyphs.cache[(value, size)]
        for row in range(h):
            src = row * w
            ty = y + row
            if not 0 <= ty < self.h:
                continue
            for col in range(w):
                alpha = gray[src + col]
                tx = x + col
                if alpha and 0 <= tx < self.w:
                    index = ty * self.w + tx
                    self.px[index] = (self.px[index] * (255 - alpha) + ink * alpha) // 255

    def blur(self, radius: int) -> None:
        for _ in range(2):
            src = bytes(self.px)
            for y in range(self.h):
                for x in range(self.w):
                    total = count = 0
                    for dx in range(-radius, radius + 1):
                        xx = x + dx
                        if 0 <= xx < self.w:
                            total += src[y * self.w + xx]
                            count += 1
                    self.px[y * self.w + x] = total // count
            src = bytes(self.px)
            for y in range(self.h):
                for x in range(self.w):
                    total = count = 0
                    for dy in range(-radius, radius + 1):
                        yy = y + dy
                        if 0 <= yy < self.h:
                            total += src[yy * self.w + x]
                            count += 1
                    self.px[y * self.w + x] = total // count

    def rotated90(self) -> "Canvas":
        out = Canvas(self.h, self.w)
        for y in range(self.h):
            for x in range(self.w):
                out.px[x * out.w + (self.h - 1 - y)] = self.px[y * self.w + x]
        return out


def document(glyphs: Glyphs, title: str, lines: list[str], *, width: int = 420) -> Canvas:
    height = 96 + 26 * len(lines) + 64
    canvas = Canvas(width, height)
    canvas.rect(6, 6, width - 6, height - 6, 90)
    canvas.rect(6, 6, width - 6, 52, 225, fill=True)
    canvas.text(glyphs, 18, 16, title, 22)
    y = 68
    for line in lines:
        canvas.text(glyphs, 20, y, line, 16)
        y += 26
    canvas.rect(16, height - 54, width - 16, height - 16, 60)
    canvas.text(glyphs, 26, height - 47, LABEL, 18, ink=10)
    return canvas


# ------------------------------------------------------------------ encoders
def png_bytes(canvas: Canvas, *, text_chunk: bool = True, compression: int = 9) -> bytes:
    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    raw = b"".join(b"\x00" + bytes(canvas.px[y * canvas.w:(y + 1) * canvas.w]) for y in range(canvas.h))
    out = b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", canvas.w, canvas.h, 8, 0, 0, 0, 0))
    if text_chunk:
        # Synthetic metadata the public exporter must strip.
        out += chunk(b"tEXt", b"Software\x00qingyu-sample-generator")
    return out + chunk(b"IDAT", zlib.compress(raw, compression)) + chunk(b"IEND", b"")


ZIGZAG = [0, 1, 8, 16, 9, 2, 3, 10, 17, 24, 32, 25, 18, 11, 4, 5, 12, 19, 26, 33, 40, 48, 41, 34, 27, 20, 13, 6, 7, 14,
          21, 28, 35, 42, 49, 56, 57, 50, 43, 36, 29, 22, 15, 23, 30, 37, 44, 51, 58, 59, 52, 45, 38, 31, 39, 46, 53, 60,
          61, 54, 47, 55, 62, 63]
LUMA_Q = [16, 11, 10, 16, 24, 40, 51, 61, 12, 12, 14, 19, 26, 58, 60, 55, 14, 13, 16, 24, 40, 57, 69, 56, 14, 17, 22,
          29, 51, 87, 80, 62, 18, 22, 37, 56, 68, 109, 103, 77, 24, 35, 55, 64, 81, 104, 113, 92, 49, 64, 78, 87, 103,
          121, 120, 101, 72, 92, 95, 98, 112, 100, 103, 99]
DC_BITS = [0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0]
DC_VALS = list(range(12))
AC_BITS = [0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7D]
AC_VALS = bytes.fromhex(
    "01020300041105122131410613516107227114328191a1082342b1c11552d1f0"
    "2433627282090a161718191a25262728292a3435363738393a43444546474849"
    "4a535455565758595a636465666768696a737475767778797a83848586878889"
    "8a92939495969798999aa2a3a4a5a6a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5"
    "c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa")
COS = [[(math.sqrt(1 / 8) if u == 0 else math.sqrt(2 / 8)) * math.cos((2 * x + 1) * u * math.pi / 16)
        for x in range(8)] for u in range(8)]


def huffman(bits: list[int], vals) -> dict[int, tuple[int, int]]:
    table, code, k = {}, 0, 0
    for length in range(1, 17):
        for _ in range(bits[length - 1]):
            table[vals[k]] = (code, length)
            code += 1
            k += 1
        code <<= 1
    return table


DC_TABLE, AC_TABLE = huffman(DC_BITS, DC_VALS), huffman(AC_BITS, AC_VALS)


def jpeg_bytes(canvas: Canvas, *, quality: int = 80, exif: bool = True) -> bytes:
    scale = 5000 / quality if quality < 50 else 200 - 2 * quality
    q = [min(255, max(1, (v * scale + 50) // 100)) for v in LUMA_Q]
    q = [int(v) for v in q]
    bits = bitcount = 0
    data = bytearray()

    def put(code: int, length: int) -> None:
        nonlocal bits, bitcount
        bits = (bits << length) | code
        bitcount += length
        while bitcount >= 8:
            byte = (bits >> (bitcount - 8)) & 0xFF
            data.append(byte)
            if byte == 0xFF:
                data.append(0)
            bitcount -= 8
        bits &= (1 << bitcount) - 1

    def magnitude(value: int) -> tuple[int, int]:
        size = abs(value).bit_length()
        return (value if value >= 0 else value + (1 << size) - 1), size

    w8, h8 = (canvas.w + 7) // 8 * 8, (canvas.h + 7) // 8 * 8
    previous = 0
    for by in range(0, h8, 8):
        for bx in range(0, w8, 8):
            block = [[canvas.px[min(by + y, canvas.h - 1) * canvas.w + min(bx + x, canvas.w - 1)] - 128.0
                      for x in range(8)] for y in range(8)]
            rows = [[sum(COS[u][x] * block[y][x] for x in range(8)) for u in range(8)] for y in range(8)]
            coeffs = [0] * 64
            for v in range(8):
                for u in range(8):
                    value = sum(COS[v][y] * rows[y][u] for y in range(8))
                    coeffs[v * 8 + u] = int(round(value / q[v * 8 + u]))
            zz = [coeffs[i] for i in ZIGZAG]
            diff = zz[0] - previous
            previous = zz[0]
            value, size = magnitude(diff)
            put(*DC_TABLE[size])
            if size:
                put(value, size)
            run = 0
            last = max((i for i in range(1, 64) if zz[i]), default=0)
            for i in range(1, last + 1):
                if zz[i] == 0:
                    run += 1
                    continue
                while run > 15:
                    put(*AC_TABLE[0xF0])
                    run -= 16
                value, size = magnitude(zz[i])
                put(*AC_TABLE[(run << 4) | size])
                put(value, size)
                run = 0
            if last < 63:
                put(*AC_TABLE[0x00])
    if bitcount:
        put((1 << (8 - bitcount)) - 1, 8 - bitcount)

    def segment(marker: int, payload: bytes) -> bytes:
        return struct.pack(">HH", marker, len(payload) + 2) + payload

    out = b"\xff\xd8" + segment(0xFFE0, b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    if exif:
        software = b"qingyu-sample\x00"
        tiff = b"MM\x00\x2a" + struct.pack(">I", 8) + struct.pack(">H", 1)
        tiff += struct.pack(">HHII", 0x0131, 2, len(software), 26) + struct.pack(">I", 0) + software
        out += segment(0xFFE1, b"Exif\x00\x00" + tiff)
        out += segment(0xFFFE, b"synthetic sample comment")
    out += segment(0xFFDB, b"\x00" + bytes(q[i] for i in ZIGZAG))
    out += segment(0xFFC0, struct.pack(">BHHB", 8, canvas.h, canvas.w, 1) + b"\x01\x11\x00")
    out += segment(0xFFC4, b"\x00" + bytes(DC_BITS) + bytes(DC_VALS))
    out += segment(0xFFC4, b"\x10" + bytes(AC_BITS) + AC_VALS)
    out += segment(0xFFDA, b"\x01\x01\x00\x00\x3f\x00")
    return out + bytes(data) + b"\xff\xd9"


def pdf_bytes(title: str, lines: list[str]) -> bytes:
    def hexs(text: str) -> str:
        return "<" + text.encode("utf-16-be").hex().upper() + ">"

    ops = ["BT", "/F1 16 Tf", "40 790 Td", f"{hexs(title)} Tj", "/F1 12 Tf"]
    for line in [*lines, "", LABEL]:
        ops += ["0 -22 Td", f"{hexs(line)} Tj"]
    ops.append("ET")
    stream = "\n".join(ops).encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 420 842] /Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"\nendstream",
        b"<< /Type /Font /Subtype /Type0 /BaseFont /STSong-Light /Encoding /UniGB-UCS2-H /DescendantFonts [6 0 R] >>",
        b"<< /Type /Font /Subtype /CIDFontType0 /BaseFont /STSong-Light /CIDSystemInfo << /Registry (Adobe) "
        b"/Ordering (GB1) /Supplement 2 >> /FontDescriptor 7 0 R >>",
        b"<< /Type /FontDescriptor /FontName /STSong-Light /Flags 6 /FontBBox [-25 -254 1000 880] /ItalicAngle 0 "
        b"/Ascent 880 /Descent -120 /CapHeight 880 /StemV 93 >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    out += b"".join(f"{offset:010d} 00000 n \n".encode() for offset in offsets)
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    return bytes(out)


def esc(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def tax_invoice_xml(day: int, number: str, kind: str, seller: str, buyer: str, items: list[tuple[str, int, str, str]],
                    net: str, tax: str, total: str, original: str = "") -> bytes:
    rows = "".join(
        f"<IssuItemInformation><ItemName>{esc(name)}</ItemName><Quantity>{qty}</Quantity><UnPrice>{price}</UnPrice>"
        f"<Amount>{amount}</Amount><TaxRate>0.13</TaxRate></IssuItemInformation>" for name, qty, price, amount in items)
    red = f"<OriginalInvoiceNumber>{esc(original)}</OriginalInvoiceNumber>" if original else ""
    xml = (f'<?xml version="1.0" encoding="UTF-8"?>\n<EInvoice><Header><InvoiceNumber>{number}</InvoiceNumber><Synthetic>true</Synthetic>'
           f"<Notice>{LABEL}</Notice></Header><EInvoiceData><BasicInformation><InvoiceType>{kind}</InvoiceType>"
           f"<IssueDate>{day_date(day)}</IssueDate>{red}</BasicInformation><SellerInformation>"
           f"<SellerName>{esc(seller)}</SellerName><SellerIdNum>{TAX_IDS[seller]}</SellerIdNum></SellerInformation>"
           f"<BuyerInformation><BuyerName>{esc(buyer)}</BuyerName><BuyerIdNum>{TAX_IDS[buyer]}</BuyerIdNum>"
           f"</BuyerInformation>{rows}<TotalAmWithoutTax>{net}</TotalAmWithoutTax><TotalTaxAm>{tax}</TotalTaxAm>"
           f"<TotalTaxIncludedAmount>{total}</TotalTaxIncludedAmount></EInvoiceData>"
           f'<SignatureInformation status="unverified">未验证：虚构样本无税务签章</SignatureInformation></EInvoice>\n')
    return xml.encode()


def zip_bytes(members: list[tuple[str, bytes]]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, data in members:
            info = zipfile.ZipInfo(name, ZIP_TIME)
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            archive.writestr(info, data)
    return buffer.getvalue()


def ofd_bytes(title: str, lines: list[str], invoice_xml: bytes) -> bytes:
    ns = 'xmlns:ofd="http://www.ofdspec.org/2016"'
    text_objects = "".join(
        f'<ofd:TextObject ID="{10 + i}" Boundary="10 {10 + i * 8} 190 7" Font="1" Size="4">'
        f'<ofd:TextCode X="0" Y="5">{esc(line)}</ofd:TextCode></ofd:TextObject>'
        for i, line in enumerate([title, *lines, LABEL]))
    head = '<?xml version="1.0" encoding="UTF-8"?>\n'
    return zip_bytes([
        ("OFD.xml", (head + f'<ofd:OFD {ns} Version="1.0" DocType="OFD"><ofd:DocBody><ofd:DocInfo>'
                     f"<ofd:DocID>{hashlib.sha256(title.encode()).hexdigest()[:32]}</ofd:DocID>"
                     f"<ofd:Title>{esc(title)}</ofd:Title></ofd:DocInfo><ofd:DocRoot>Doc_0/Document.xml</ofd:DocRoot>"
                     "</ofd:DocBody></ofd:OFD>\n").encode()),
        ("Doc_0/Document.xml", (head + f"<ofd:Document {ns}><ofd:CommonData><ofd:MaxUnitID>99</ofd:MaxUnitID>"
                                '<ofd:PageArea><ofd:Physical' 'Box>0 0 210 140</ofd:Physical' 'Box></ofd:PageArea>'
                                "<ofd:PublicRes>PublicRes.xml</ofd:PublicRes></ofd:CommonData><ofd:Pages>"
                                '<ofd:Page ID="2" BaseLoc="Pages/Page_0/Content.xml"/></ofd:Pages>'
                                "<ofd:Attachments>Attachs/Attachments.xml</ofd:Attachments></ofd:Document>\n").encode()),
        ("Doc_0/PublicRes.xml", (head + f'<ofd:Res {ns} BaseLoc="Res"><ofd:Fonts><ofd:Font ID="1" '
                                 'FontName="SimSun" FamilyName="SimSun"/></ofd:Fonts></ofd:Res>\n').encode()),
        ("Doc_0/Pages/Page_0/Content.xml", (head + f'<ofd:Page {ns}><ofd:Content><ofd:Layer ID="3">'
                                            f"{text_objects}</ofd:Layer></ofd:Content></ofd:Page>\n").encode()),
        ("Doc_0/Attachs/Attachments.xml", (head + f'<ofd:Attachments {ns}><ofd:Attachment ID="90" '
                                           'Name="original_invoice" Format="xml" Visible="false">'
                                           "<ofd:FileLoc>original_invoice.xml</ofd:FileLoc></ofd:Attachment>"
                                           "</ofd:Attachments>\n").encode()),
        ("Doc_0/Attachs/original_invoice.xml", invoice_xml),
    ])


def xlsx_bytes(rows: list[list[object]]) -> bytes:
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    pkg = "http://schemas.openxmlformats.org/package/2006"

    def cell(ref: str, value: object) -> str:
        if isinstance(value, (int, float)):
            return f'<c r="{ref}"><v>{value}</v></c>'
        return f'<c r="{ref}" t="inlineStr"><is><t>{esc(str(value))}</t></is></c>'

    sheet_rows = "".join(
        f'<row r="{r}">' + "".join(cell(f"{chr(65 + c)}{r}", v) for c, v in enumerate(row)) + "</row>"
        for r, row in enumerate(rows, 1))
    head = '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
    return zip_bytes([
        ("[Content_Types].xml", (head + f'<Types xmlns="{pkg}/content-types"><Default Extension="rels" '
                                 'ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                                 '<Default Extension="xml" ContentType="application/xml"/><Override '
                                 'PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-'
                                 'officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/'
                                 'sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.'
                                 'spreadsheetml.worksheet+xml"/></Types>').encode()),
        ("_rels/.rels", (head + f'<Relationships xmlns="{pkg}/relationships"><Relationship Id="rId1" '
                         f'Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>').encode()),
        ("xl/workbook.xml", (head + f'<workbook xmlns="{main}" xmlns:r="{rel}"><sheets><sheet name="Sheet1" '
                             'sheetId="1" r:id="rId1"/></sheets></workbook>').encode()),
        ("xl/_rels/workbook.xml.rels", (head + f'<Relationships xmlns="{pkg}/relationships"><Relationship '
                                        f'Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/>'
                                        "</Relationships>").encode()),
        ("xl/worksheets/sheet1.xml", (head + f'<worksheet xmlns="{main}"><sheetData>{sheet_rows}</sheetData>'
                                      "</worksheet>").encode()),
    ])


def wav_bytes(seed: int, seconds: float = 1.6) -> bytes:
    """Synthetic tonal placeholder voice (no recorded or cloned human voice)."""
    rate = 16000
    frames = bytearray()
    for n in range(int(rate * seconds)):
        t = n / rate
        syllable = int(t * 5)
        base = 180 + ((seed * 37 + syllable * 53) % 90)
        envelope = math.sin(math.pi * ((t * 5) % 1)) ** 2
        value = envelope * (0.5 * math.sin(2 * math.pi * base * t) + 0.3 * math.sin(2 * math.pi * base * 2.7 * t)
                            + 0.2 * math.sin(2 * math.pi * base * 4.1 * t))
        frames += struct.pack("<h", int(value * 9000))
    header = b"RIFF" + struct.pack("<I", 36 + len(frames)) + b"WAVEfmt " + struct.pack("<IHHIIHH", 16, 1, 1, rate,
                                                                                         rate * 2, 2, 16)
    return header + b"data" + struct.pack("<I", len(frames)) + bytes(frames)


def eml_bytes(subject: str, body: str, attachment_name: str, attachment: bytes, day: int) -> bytes:
    message = EmailMessage(policy=email_policy)
    message["From"] = f"{SUPPLIER} <supplier@example.invalid>"
    message["To"] = "样板收件箱 <inbox@example.invalid>"
    message["Subject"] = subject
    message["Date"] = f"Sat, {day:02d} Apr 2026 09:00:00 +0800"
    message["Message-ID"] = f"<qy-sample-d{day:02d}@example.invalid>"
    message.set_content(body + "\n\n" + LABEL + "\n")
    message.add_attachment(attachment, maintype="application", subtype="pdf", filename=attachment_name)
    message.set_boundary("qy-sample-boundary-0001")
    return message.as_bytes(policy=email_policy.clone(linesep="\n"))


def csv_bytes(rows: list[list[object]]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\n")
    writer.writerows(rows)
    return buffer.getvalue().encode("utf-8")


# ---------------------------------------------------------------- pack data
MASTERS = {
    "masters/company.json": None,  # written separately
    "masters/customer.csv": [["customer_name", "customer_type", "customer_group", "territory", "default_currency", "tax_id"],
                             [CUSTOMER_A, "Company", "All Customer Groups", "All Territories", "CNY", TAX_IDS[CUSTOMER_A]],
                             [CUSTOMER_B, "Company", "All Customer Groups", "All Territories", "CNY", ""]],
    "masters/supplier.csv": [["supplier_name", "supplier_type", "supplier_group", "default_currency", "tax_id"],
                             [SUPPLIER, "Company", "All Supplier Groups", "CNY", TAX_IDS[SUPPLIER]]],
    "masters/uom.csv": [["uom_name", "must_be_whole_number"], ["个", 1], ["套", 1]],
    "masters/item.csv": [["item_code", "item_name", "item_group", "stock_uom", "is_stock_item"],
                         ["A", "A 主件", "Products", "个", 1],
                         ["B", "B 接头", "Products", "个", 1],
                         ["C", "C 套件", "Products", "套", 1]],
    "masters/item-price.csv": [["item_code", "price_list", "price_list_rate", "currency"],
                               ["A", "Standard Buying", "30.00", "CNY"], ["B", "Standard Buying", "5.00", "CNY"],
                               ["C", "Standard Selling", "100.00", "CNY"]],
    "masters/warehouse.csv": [["warehouse_name", "parent_warehouse"],
                              ["原料仓", "All Warehouses - QY"], ["成品仓", "All Warehouses - QY"]],
    "masters/bom.csv": [["Item", "Quantity", "Component", "Component Qty", "Operating Cost"],
                        ["C", 1, "A", 1, "0.00"], ["C", 1, "B", 2, "0.00"]],
    "masters/employee.csv": [["Employee Name", "Company", "Status"], [EMPLOYEE, COMPANY, "Active"]],
    "masters/accounts.csv": [["Key", "Account Name", "Account Type", "Root Type"],
                             ["bank", "样板银行存款 - QY", "Bank", "Asset"],
                             ["wechat", "微信钱包 - QY", "Bank", "Asset"],
                             ["alipay", "支付宝钱包 - QY", "Bank", "Asset"],
                             ["receivable", "应收账款 - QY", "Receivable", "Asset"],
                             ["payable", "应付账款 - QY", "Payable", "Liability"],
                             ["stock", "库存商品 - QY", "Stock", "Asset"],
                             ["received_not_billed", "收货暂估 - QY", "Stock Received But Not Billed", "Liability"],
                             ["input_tax", "进项税额 - QY", "Tax", "Asset"],
                             ["output_tax", "销项税额 - QY", "Tax", "Liability"],
                             ["equity", "期初权益 - QY", "Equity", "Equity"],
                             ["temporary_opening", "期初暂记 - QY", "Temporary", "Asset"],
                             ["sales", "主营业务收入 - QY", "Income Account", "Income"],
                             ["cost_of_sales", "主营业务成本 - QY", "Cost of Goods Sold", "Expense"],
                             ["office_expense", "办公费 - QY", "Expense Account", "Expense"],
                             ["bank_charges", "手续费 - QY", "Expense Account", "Expense"],
                             ["employee_payable", "员工往来 - QY", "Payable", "Liability"]],
    "masters/tax.csv": [["Title", "Account Key", "Rate", "Note"],
                        ["样板进项 13%", "input_tax", "13", "样板假设税率，不作税务建议"],
                        ["样板销项 13%", "output_tax", "13", "样板假设税率，不作税务建议"]],
}
COMPANY_SETTINGS = {
    "company_name": COMPANY, "tax_id": TAX_IDS[COMPANY], "abbr": "QY", "country": "China", "default_currency": "CNY",
    "timezone": "Asia/Shanghai", "chart_of_accounts": "Standard", "perpetual_inventory": True,
    "valuation_method": "Moving Average", "preset": "trading_light_assembly", "label": LABEL,
}
ACCOUNTS = {row[0]: row[1] for row in MASTERS["masters/accounts.csv"][1:]}
SALES_OPENING = "opening/opening-sales-invoices.csv"
INVOICE_COLUMNS = ["invoice_type", "party_type", "party", "invoice_number", "outstanding_amount", "posting_date", "due_date"]
OPENING = {
    "opening/stock-reconciliation.csv": [["item_code", "warehouse", "qty", "valuation_rate"],
                                         ["A", "原料仓 - QY", 10, "30.00"], ["B", "原料仓 - QY", 20, "5.00"]],
    SALES_OPENING: [INVOICE_COLUMNS, ["Sales", "Customer", CUSTOMER_B, "OPEN-AR-0001", "500.00", day_date(-10), day_date(-5)]],
    "opening/opening-invoices.csv": [
        INVOICE_COLUMNS, ["Purchase", "Supplier", SUPPLIER, "OPEN-AP-0001", "300.00", day_date(0), day_date(5)]],
    "opening/opening-invoices-bad-row.csv": [
        INVOICE_COLUMNS, ["Purchase", "Supplier", "样板配件厂（未建档）", "OPEN-AP-0001", "300.00", day_date(0), day_date(5)]],
    "opening/opening-balances.csv": [["account", "debit", "credit", "against"],
                                     [ACCOUNTS["bank"], "10000.00", "0.00", ACCOUNTS["temporary_opening"]],
                                     [ACCOUNTS["equity"], "0.00", "10600.00", ACCOUNTS["temporary_opening"]]],
    "opening/trial-balance.csv": [["account", "debit", "credit"],
                                  [ACCOUNTS["bank"], "10000.00", "0.00"], [ACCOUNTS["wechat"], "0.00", "0.00"],
                                  [ACCOUNTS["alipay"], "0.00", "0.00"], [ACCOUNTS["stock"], "400.00", "0.00"],
                                  [ACCOUNTS["receivable"], "500.00", "0.00"], [ACCOUNTS["payable"], "0.00", "300.00"],
                                  [ACCOUNTS["equity"], "0.00", "10600.00"], [ACCOUNTS["temporary_opening"], "0.00", "0.00"]],
}

BANK_ROWS = [  # account statement rows: (txn id, day, signed amount, balance, counterparty, memo)
    ("BK-0407-01", 7, "-300.00", "9700.00", SUPPLIER, "付期初货款"),
    ("BK-0408-01", 8, "500.00", "10200.00", CUSTOMER_B, "收期初货款"),
    ("BK-0409-01", 9, "-504.00", "9696.00", SUPPLIER, "付本期货款"),
    ("BK-0417-01", 17, "300.00", "9996.00", CUSTOMER_A, "收货款"),
    ("BK-0422-01", 22, "225.00", "10221.00", "微信钱包 - QY", "微信提现到账"),
    ("BK-0424-01", 24, "-60.00", "10161.00", EMPLOYEE, "办公费报销"),
]
WECHAT_ROWS = [("WX-0418-01", 18, "226.00", "成功", CUSTOMER_A, "商户收款"),
               ("WX-0421-01", 21, "-1.00", "成功", "样板支付服务", "手续费"),
               ("WX-0422-01", 22, "-225.00", "成功", "样板银行存款 - QY", "提现")]
WECHAT_PENDING = ("WX-0420-09", 20, "88.00", "处理中", CUSTOMER_A, "商户收款处理中")
ALIPAY_ROWS = [("ZFB-0419-01", 19, "113.00", "成功", CUSTOMER_A, "商户收款")]


def statement_rows(rows, header=("流水号", "日期", "金额", "状态", "对方户名", "摘要")):
    return [list(header), *[[ref, day_date(day), *values] for ref, day, *values in rows]]


def statement_csv(rows) -> bytes:
    return csv_bytes(statement_rows(rows))


def bank_csv(order: tuple[int, ...]) -> bytes:
    rows = statement_rows(BANK_ROWS, ["流水号", "日期", "金额", "余额", "对方户名", "摘要"])
    return csv_bytes([[row[i] for i in order] for row in rows])


def build_evidence(glyphs: Glyphs) -> dict[str, bytes]:
    docs: dict[str, tuple[str, str, list[str], dict]] = {
        # path: (format, title, lines, options)
        "evidence/d02-purchase-order.png": ("png", "采购订单 PO-QY-0001", [
            f"买方：{COMPANY}", f"供方：{SUPPLIER}", "日期：示例财年 4 月 2 日",
            "A 主件  数量 20  单价 30.00  金额 600.00", "B 接头  数量 40  单价 5.00  金额 200.00",
            "未税合计 800.00"], {}),
        "evidence/d03-delivery-p1.jpg": ("jpg", "送货单 第 1/2 页", [
            f"供方：{SUPPLIER}", f"收货：{COMPANY} 原料仓", "对应订单 PO-QY-0001", "A 主件  实送 20 个",
            "收货人签字：样板经办甲"], {}),
        "evidence/d03-delivery-p2.jpg": ("jpg", "送货单 第 2/2 页", [
            "对应订单 PO-QY-0001", "B 接头  实送 40 个", "本单合计两行", "拍照时手机横置（旋转页）"],
            {"rotate": True}),
        "evidence/d05-settlement.jpg": ("jpg", "供方结算单", [
            f"供方：{SUPPLIER}", "对应送货 PO-QY-0001 两行", "未税 800.00  税额 104.00", "应付合计 904.00"], {}),
        "evidence/d07-bank-payment.png": ("png", "银行付款回单（样板）", [
            "付款账户：样板银行存款 - QY", f"收款方：{SUPPLIER}", "金额 300.00  交易号 BK-0407-01",
            "用途：付期初货款 OPEN-AP-0001"], {}),
        "evidence/d08-customer-receipt.png": ("png", "到账截图（样板）", [
            "入账账户：样板银行存款 - QY", f"付款方：{CUSTOMER_B}", "金额 500.00  交易号 BK-0408-01",
            "用途：期初货款 OPEN-AR-0001"], {}),
        "evidence/d09-bank-payment.png": ("png", "银行付款回单（样板）", [
            "付款账户：样板银行存款 - QY", f"收款方：{SUPPLIER}", "金额 504.00  交易号 BK-0409-01",
            "用途：付 PI-QY-0001 部分货款"], {}),
        "evidence/d10-repack-count.jpg": ("jpg", "组装领料与成品计数单", [
            "领料：A 主件 12 个  B 接头 24 个（原料仓）", "完工：C 套件 12 套（成品仓）",
            "配比：每套 1 个 A + 2 个 B", "无人工费与制造费用"], {}),
        "evidence/d12-signoff.jpg": ("jpg", "客户签收单", [
            f"客户：{CUSTOMER_A}", "C 套件  签收 8 套", "对应订单 SO-QY-0001", "签收人：样板收货员"], {}),
        "evidence/d12-delivery-note.png": ("png", "发货单 DN-QY-0001", [
            "发货仓：成品仓", "C 套件 8 套", f"客户：{CUSTOMER_A}"], {}),
        "evidence/d12-waybill.png": ("png", "运单截图（样板）", [
            "运单号 SAMPLE-WAYBILL-0001", "货物：C 套件 8 套", "同批发货，不另扣库存"], {}),
        "evidence/d14-return.jpg": ("jpg", "客户退货照片说明", [
            f"客户：{CUSTOMER_A}", "原发货单 DN-QY-0001", "实退 C 套件 2 套", "退回成品仓"], {}),
        "evidence/d16-return-request.png": ("png", "退货申请（样板）", [
            f"客户：{CUSTOMER_A}", "原发货单 DN-QY-0001", "申请再退 C 套件 7 套", "原单剩余可退 6 套"], {}),
        "evidence/d17-bank-receipt.png": ("png", "银行到账回单（样板）", [
            f"付款方：{CUSTOMER_A}", "金额 300.00  交易号 BK-0417-01", "用途：SI-QY-0001 货款"], {}),
        "evidence/d18-wechat-receipt.png": ("png", "微信商户收款成功（样板）", [
            f"付款方：{CUSTOMER_A}", "金额 226.00  交易号 WX-0418-01", "状态：成功", "无有效收款码"], {"compression": 5}),
        "evidence/d20-pending-order.png": ("png", "微信订单处理中（样板）", [
            "交易号 WX-0420-09  金额 88.00", "状态：处理中，不入账"], {}),
        "evidence/d22-withdraw.png": ("png", "微信提现回执（样板）", [
            "提现金额 225.00  交易号 WX-0422-01", "到账账户：样板银行存款 - QY"], {}),
        "evidence/d22-bank-credit.png": ("png", "银行入账回执（样板）", [
            "入账 225.00  交易号 BK-0422-01", "来源：微信钱包 - QY 提现"], {}),
        "evidence/d23-office-receipt.jpg": ("jpg", "办公用品票据（样板）", [
            f"经办：{EMPLOYEE}", "办公用品一批  金额 60.00", "待审批报销"], {}),
        "evidence/d27-wrong-receipt.png": ("png", "回单（声称对应 17 日）", [
            f"付款方：{CUSTOMER_A}", "金额 301.00", "已记同笔 300.00，差 1.00 待核"], {}),
        "evidence/d29-blurry-purchase.jpg": ("jpg", "零件采购单（模糊）", [
            f"供方：{SUPPLIER}", "B 接头  数量 ?  金额 ?", "图片模糊，有两个同名候选"], {"blur": True}),
        "variants/partial-receipt-25/evidence/v-purchase-order.png": ("png", "采购订单 PO-QYV-0001", [
            f"供方：{SUPPLIER}", "单行：A 主件 25 个  单价 30.00", "分批收货变体，独立场景"], {}),
        "variants/partial-receipt-25/evidence/v-receipt-20.jpg": ("jpg", "收货单 第一批", [
            "对应 PO-QYV-0001", "A 主件 实收 20 个"], {}),
        "variants/partial-receipt-25/evidence/v-receipt-5.jpg": ("jpg", "收货单 第二批", [
            "对应 PO-QYV-0001", "A 主件 实收 5 个"], {}),
        "variants/partial-receipt-25/evidence/v-receipt-1.jpg": ("jpg", "收货单 第三批（超收）", [
            "对应 PO-QYV-0001", "A 主件 声称再收 1 个", "订单余量 0，应阻断"], {}),
    }
    requests = {(LABEL, 18)}
    for _, title, lines, _ in docs.values():
        requests.add((title, 22))
        requests.update((line, 16) for line in lines)
    glyphs.load(requests)
    out: dict[str, bytes] = {}
    for path, (fmt, title, lines, options) in docs.items():
        canvas = document(glyphs, title, lines)
        if options.get("blur"):
            canvas.blur(2)
        if options.get("rotate"):
            canvas = canvas.rotated90()
        out[path] = png_bytes(canvas, compression=options.get("compression", 9)) if fmt == "png" else jpeg_bytes(canvas)

    delivery_lines = [f"供方：{SUPPLIER}", "对应订单 PO-QY-0001", "A 主件 实送 20 个", "B 接头 实送 40 个"]
    out["evidence/d04-delivery.pdf"] = pdf_bytes("送货单（邮件 PDF 副本）", delivery_lines)
    out["evidence/d04-mail.eml"] = eml_bytes("送货单 PO-QY-0001", "附件为 3 日送货单 PDF 副本。", "d04-delivery.pdf",
                                             out["evidence/d04-delivery.pdf"], 4)
    out["evidence/d04-delivery-wrong.pdf"] = pdf_bytes("送货单（错数副本）", [
        f"供方：{SUPPLIER}", "对应订单 PO-QY-0001", "A 主件 实送 20 个", "B 接头 实送 45 个（与原件不符）"])
    out["evidence/d06-invoice-in.xml"] = tax_invoice_xml(
        6, INVOICE_IN, "数电票（样板）", SUPPLIER, COMPANY,
        [("A 主件", 20, "30.00", "600.00"), ("B 接头", 40, "5.00", "200.00")], "800.00", "104.00", "904.00")
    out["evidence/d06-invoice-in.pdf"] = pdf_bytes("进项数电票（样板）", [
        f"发票号码：{INVOICE_IN}", f"开票日期：{day_date(6)}",
        f"购买方名称：{COMPANY}", f"纳税人识别号：{TAX_IDS[COMPANY]}",
        f"销售方名称：{SUPPLIER}", f"纳税人识别号：{TAX_IDS[SUPPLIER]}",
        "合计 ￥800.00 ￥104.00", "价税合计（小写）￥904.00", "未验证"])
    out["evidence/d11-customer-order.xlsx"] = xlsx_bytes([
        ["客户", "货品", "数量", "单价", "备注"], [CUSTOMER_A, "C 套件", 8, 100, LABEL]])
    out["evidence/d13-settlement.pdf"] = pdf_bytes("销售结算单 SI-QY-0001", [
        f"客户：{CUSTOMER_A}", "C 套件 8 套  单价 100.00", "未税 800.00  税额 104.00  合计 904.00",
        "示例到期：4 月 20 日"])
    invoice_out = tax_invoice_xml(13, INVOICE_OUT, "数电票（样板）", COMPANY, CUSTOMER_A,
                                  [("C 套件", 8, "100.00", "800.00")], "800.00", "104.00", "904.00")
    out["evidence/d13-invoice-out.xml"] = invoice_out
    out["evidence/d13-invoice-out.ofd"] = ofd_bytes("销项数电票（样板）", [
        f"发票号码：{INVOICE_OUT}", f"开票日期：{day_date(13)}",
        f"购买方名称：{CUSTOMER_A}", f"纳税人识别号：{TAX_IDS[CUSTOMER_A]}",
        f"销售方名称：{COMPANY}", f"纳税人识别号：{TAX_IDS[COMPANY]}",
        "合计 ￥800.00 ￥104.00", "价税合计（小写）￥904.00", "未验证"], invoice_out)
    out["evidence/d15-credit-note.pdf"] = pdf_bytes("销售贷项 SI-QY-0002", [
        f"客户：{CUSTOMER_A}", "退货 C 套件 2 套  冲减未税 200.00", "冲减税额 26.00  合计 226.00",
        "冲原发票 SI-QY-0001"])
    out["evidence/d15-red-invoice.xml"] = tax_invoice_xml(
        15, INVOICE_RED, "红字数电票（样板）", COMPANY, CUSTOMER_A, [("C 套件", -2, "100.00", "-200.00")],
        "-200.00", "-26.00", "-226.00", original=INVOICE_OUT)
    out["evidence/d19-alipay-receipt.csv"] = statement_csv(ALIPAY_ROWS)
    out["evidence/d20-wechat-statement.csv"] = statement_csv([WECHAT_ROWS[0], WECHAT_PENDING])
    out["evidence/d20-alipay-statement.csv"] = statement_csv(ALIPAY_ROWS)
    out["evidence/d21-wechat-fee.csv"] = statement_csv([WECHAT_ROWS[1]])
    out["evidence/d23-voice.wav"] = wav_bytes(23)
    out["evidence/d25-daily-report.txt"] = ("工作日报（样板）\n今天整理了样板仓库货架，无金额事项。\n" + LABEL + "\n").encode()
    out["evidence/d26-bank-statement.csv"] = bank_csv((0, 1, 2, 3, 4, 5))
    out["evidence/d26-wechat-statement.xlsx"] = xlsx_bytes(statement_rows(WECHAT_ROWS))
    out["evidence/d26-alipay-statement.csv"] = statement_csv(ALIPAY_ROWS)
    out["evidence/d27-bank-statement-reordered.csv"] = bank_csv((2, 0, 5, 1, 4, 3))
    return out


def ev(day, eid, source, kind, parts=(), facts=None, expect=None, replay_of=None, links=()):
    row = {"day": day, "id": eid, "source": source, "kind": kind, "parts": list(parts), "links": list(links),
           "facts": facts or {}, "expect": expect or {}}
    if replay_of:
        row["replay_of"] = replay_of
    return row


MASTER_FILES = ["masters/company.json", "masters/customer.csv", "masters/supplier.csv", "masters/uom.csv",
                "masters/item.csv", "masters/item-price.csv", "masters/warehouse.csv", "masters/bom.csv",
                "masters/employee.csv", "masters/accounts.csv", "masters/tax.csv"]
OPENING_BASE = [SALES_OPENING, "opening/stock-reconciliation.csv", "opening/opening-balances.csv", "opening/trial-balance.csv"]


def events() -> list[dict]:
    e = "evidence/"
    return [
        ev(1, "e01", "web", "masters_import", MASTER_FILES, {}, {"doctype": "Data Import", "new_masters": 15}),
        ev(1, "e02", "web", "opening_import", [*OPENING_BASE, "opening/opening-invoices-bad-row.csv"],
           {"invoices": "opening/opening-invoices-bad-row.csv"},
           {"doctype": "Opening Invoice Creation Tool", "rows_ok": 1, "rows_failed": 1}),
        ev(1, "e03", "web", "opening_resume", [SALES_OPENING, "opening/opening-invoices.csv"],
           {"invoices": "opening/opening-invoices.csv"}, {"rows_new": 1, "rows_skipped_existing": 1}),
        ev(1, "e04", "web", "opening_resubmit", [*MASTER_FILES, *OPENING_BASE, "opening/opening-invoices.csv"], {},
           {"new_documents": 0}),
        ev(2, "e05", "mobile", "purchase_order", [e + "d02-purchase-order.png"],
           {"doc": "PO-QY-0001", "party": SUPPLIER,
            "lines": [{"item": "A", "qty": 20, "rate": "30.00"}, {"item": "B", "qty": 40, "rate": "5.00"}]},
           {"doctype": "Purchase Order", "net": "800.00", "stock_delta": "0"}),
        ev(3, "e06", "mobile", "purchase_receipt", [e + "d03-delivery-p1.jpg", e + "d03-delivery-p2.jpg"],
           {"doc": "PR-QY-0001", "against": "PO-QY-0001", "warehouse": "原料仓",
            "lines": [{"item": "A", "qty": 20, "rate": "30.00"}, {"item": "B", "qty": 40, "rate": "5.00"}]},
           {"doctype": "Purchase Receipt", "stock_value": "1200.00"}, links=["e05"]),
        ev(4, "e07", "email", "duplicate_evidence", [e + "d04-mail.eml", e + "d04-delivery.pdf"],
           {"duplicate_of": "e06"}, {"new_documents": 0}, links=["e06"]),
        ev(4, "e08", "email", "conflict_review", [e + "d04-delivery-wrong.pdf"],
           {"review": "R-01", "about": "e06", "field": "B qty", "claimed": "45", "recorded": "40"},
           {"open_reviews": 1, "stock_delta": "0"}, links=["e06"]),
        ev(5, "e09", "web", "review_close", [], {"review": "R-01", "decision": "reject_copy_after_original_check"},
           {"open_reviews": 0}),
        ev(5, "e10", "mobile", "purchase_invoice", [e + "d05-settlement.jpg"],
           {"doc": "PI-QY-0001", "against": "PR-QY-0001", "party": SUPPLIER, "net": "800.00", "tax": "104.00"},
           {"doctype": "Purchase Invoice", "payable": "1204.00", "update_stock": 0}, links=["e06"]),
        ev(6, "e11", "email", "tax_invoice", [e + "d06-invoice-in.xml", e + "d06-invoice-in.pdf"],
           {"number": INVOICE_IN, "direction": "in", "allocate_to": "PI-QY-0001", "net": "800.00",
            "tax": "104.00"}, {"unallocated": "0.00", "signature": "unverified"}, links=["e10"]),
        ev(7, "e12", "mobile", "payment",
           [e + "d07-bank-payment.png"], {"doc": "PE-QY-0001", "direction": "pay", "account": "bank",
                                          "party": SUPPLIER, "amount": "300.00", "against": "OPEN-AP-0001",
                                          "reference": "BK-0407-01"},
           {"doctype": "Payment Entry", "bank": "9700.00"}),
        ev(8, "e13", "mobile", "payment",
           [e + "d08-customer-receipt.png"], {"doc": "PE-QY-0002", "direction": "receive", "account": "bank",
                                              "party": CUSTOMER_B, "amount": "500.00", "against": "OPEN-AR-0001",
                                              "reference": "BK-0408-01"},
           {"doctype": "Payment Entry", "bank": "10200.00"}),
        ev(9, "e14", "mobile", "payment",
           [e + "d09-bank-payment.png"], {"doc": "PE-QY-0003", "direction": "pay", "account": "bank",
                                          "party": SUPPLIER, "amount": "504.00", "against": "PI-QY-0001",
                                          "reference": "BK-0409-01"},
           {"doctype": "Payment Entry", "payable": "400.00"}),
        ev(10, "e15", "mobile", "repack", [e + "d10-repack-count.jpg"],
           {"doc": "SE-QY-0001", "consume": [{"item": "A", "qty": 12, "warehouse": "原料仓"},
                                             {"item": "B", "qty": 24, "warehouse": "原料仓"}],
            "produce": {"item": "C", "qty": 12, "warehouse": "成品仓"}},
           {"doctype": "Stock Entry", "purpose": "Repack", "unit_cost": "40.00"}),
        ev(11, "e16", "email", "sales_order", [e + "d11-customer-order.xlsx"],
           {"doc": "SO-QY-0001", "party": CUSTOMER_A, "lines": [{"item": "C", "qty": 8, "rate": "100.00"}]},
           {"doctype": "Sales Order", "net": "800.00"}),
        ev(12, "e17", "mobile", "delivery_note",
           [e + "d12-signoff.jpg", e + "d12-delivery-note.png", e + "d12-waybill.png"],
           {"doc": "DN-QY-0001", "against": "SO-QY-0001", "warehouse": "成品仓", "lines": [{"item": "C", "qty": 8}]},
           {"doctype": "Delivery Note", "stock_delta": "-8", "cost": "320.00"}, links=["e16"]),
        ev(13, "e18", "web", "sales_invoice", [e + "d13-settlement.pdf"],
           {"doc": "SI-QY-0001", "against": "DN-QY-0001", "party": CUSTOMER_A, "net": "800.00", "tax": "104.00",
            "due_day": 20}, {"doctype": "Sales Invoice", "receivable": "904.00", "update_stock": 0}, links=["e17"]),
        ev(13, "e19", "email", "tax_invoice", [e + "d13-invoice-out.ofd", e + "d13-invoice-out.xml"],
           {"number": INVOICE_OUT, "direction": "out", "allocate_to": "SI-QY-0001", "net": "800.00",
            "tax": "104.00"}, {"unallocated": "0.00", "signature": "unverified"}, links=["e18"]),
        ev(14, "e20", "mobile", "delivery_return", [e + "d14-return.jpg"],
           {"doc": "DN-QY-0002", "return_against": "DN-QY-0001", "item": "C", "qty": 2, "warehouse": "成品仓"},
           {"doctype": "Delivery Note", "is_return": 1, "warehouse": "成品仓", "item": "C", "stock_delta": "2",
            "cash_delta": "0.00"}, links=["e17"]),
        ev(15, "e21", "web", "credit_note", [e + "d15-credit-note.pdf"],
           {"doc": "SI-QY-0002", "return_against": "SI-QY-0001", "net": "200.00", "tax": "26.00"},
           {"doctype": "Sales Invoice", "is_return": 1, "receivable": "678.00"}, links=["e18", "e20"]),
        ev(15, "e22", "email", "tax_invoice", [e + "d15-red-invoice.xml"],
           {"number": INVOICE_RED, "direction": "out", "allocate_to": "SI-QY-0002", "net": "-200.00",
            "tax": "-26.00"}, {"sales_tax_invoices_net": "678.00"}, links=["e21"]),
        ev(16, "e23", "mobile", "replay", [e + "d12-signoff.jpg"], {}, {"stock_delta": "0"}, replay_of="e17"),
        ev(16, "e24", "mobile", "return_blocked", [e + "d16-return-request.png"],
           {"review": "R-02", "return_against": "DN-QY-0001", "item": "C", "qty": 7},
           {"blocked": True, "returnable": 6}, links=["e17"]),
        ev(17, "e25", "web", "review_close", [], {"review": "R-02", "decision": "void_over_return"}, {}),
        ev(17, "e26", "mobile", "payment", [e + "d17-bank-receipt.png"],
           {"doc": "PE-QY-0004", "direction": "receive", "account": "bank", "party": CUSTOMER_A, "amount": "300.00",
            "against": "SI-QY-0001", "reference": "BK-0417-01"}, {"receivable": "378.00"}),
        ev(18, "e27", "mobile", "payment", [e + "d18-wechat-receipt.png"],
           {"doc": "PE-QY-0005", "direction": "receive", "account": "wechat", "party": CUSTOMER_A, "amount": "226.00",
            "against": "SI-QY-0001", "reference": "WX-0418-01"}, {"receivable": "152.00"}),
        ev(19, "e28", "web", "payment", [e + "d19-alipay-receipt.csv"],
           {"doc": "PE-QY-0006", "direction": "receive", "account": "alipay", "party": CUSTOMER_A, "amount": "113.00",
            "against": "SI-QY-0001", "reference": "ZFB-0419-01"}, {"receivable": "39.00"}),
        ev(20, "e29", "web", "statement_import", [e + "d20-wechat-statement.csv", e + "d20-pending-order.png"],
           {"account": "wechat", "file": e + "d20-wechat-statement.csv"},
           {"new_transactions": 1, "pending_skipped": 1, "new_income": "0.00"}),
        ev(20, "e30", "web", "statement_import", [e + "d20-alipay-statement.csv"],
           {"account": "alipay", "file": e + "d20-alipay-statement.csv"}, {"new_transactions": 1}),
        ev(21, "e31", "web", "bank_charge", [e + "d21-wechat-fee.csv"],
           {"doc": "JE-QY-0001", "account": "wechat", "amount": "1.00", "reference": "WX-0421-01"}, {"wechat": "225.00"}),
        ev(22, "e32", "mobile", "internal_transfer", [e + "d22-withdraw.png", e + "d22-bank-credit.png"],
           {"doc": "PE-QY-0007", "from": "wechat", "to": "bank", "amount": "225.00",
            "references": ["WX-0422-01", "BK-0422-01"]}, {"doctype": "Payment Entry", "payment_type": "Internal Transfer"}),
        ev(23, "e33", "chat", "expense_submitted", [e + "d23-office-receipt.jpg", e + "d23-voice.wav"],
           {"review": "R-03", "employee": EMPLOYEE, "amount": "60.00", "category": "office_expense",
            "transcript": "办公用品六十元，票据已交，请审批（合成语音占位，文字为样板）"}, {"cash_delta": "0.00"}),
        ev(24, "e34", "web", "expense_approved", [],
           {"review": "R-03", "journal": "JE-QY-0002", "payment": "PE-QY-0008", "amount": "60.00", "account": "bank",
            "reference": "BK-0424-01"}, {"office_expense": "60.00", "employee_payable": "0.00"}, links=["e33"]),
        ev(25, "e35", "chat", "replay", [e + "d23-voice.wav"], {}, {"new_payment": 0}, replay_of="e33"),
        ev(25, "e36", "chat", "work_note", [e + "d25-daily-report.txt"], {"visibility": "authorized_staff"},
           {"cash_delta": "0.00"}),
        ev(25, "e37", "chat", "chat_recalled", [], {"text": "（样板）发错群的消息已撤回"}, {"effect": "none"}),
        ev(26, "e38", "web", "statement_import", [e + "d26-bank-statement.csv"],
           {"account": "bank", "file": e + "d26-bank-statement.csv"}, {"new_transactions": 6}),
        ev(26, "e39", "web", "statement_import", [e + "d26-wechat-statement.xlsx"],
           {"account": "wechat", "file": e + "d26-wechat-statement.xlsx"}, {"new_transactions": 2}),
        ev(26, "e40", "web", "statement_import", [e + "d26-alipay-statement.csv"],
           {"account": "alipay", "file": e + "d26-alipay-statement.csv"}, {"new_transactions": 0}),
        ev(27, "e41", "web", "statement_import", [e + "d27-bank-statement-reordered.csv"],
           {"account": "bank", "file": e + "d27-bank-statement-reordered.csv"}, {"new_transactions": 0}),
        ev(27, "e42", "mobile", "receipt_mismatch", [e + "d27-wrong-receipt.png"],
           {"review": "R-04", "claims": "PE-QY-0004", "claimed": "301.00"}, {"open_reviews": 1}, links=["e26"]),
        ev(28, "e43", "system", "overdue_check", [], {"party": CUSTOMER_A, "threshold_days": 7}, {"attention": 1}),
        ev(28, "e44", "system", "replay", [], {}, {"attention": 1}, replay_of="e43"),
        ev(29, "e45", "mobile", "ambiguous_purchase", [e + "d29-blurry-purchase.jpg"],
           {"review": "R-05", "candidates": ["B 接头（PO-QY-0001 第 2 行）", "B 接头（新建采购候选）"]},
           {"open_reviews": 2, "stock_delta": "0"}),
        ev(29, "e46", "mobile", "replay", [e + "d29-blurry-purchase.jpg"], {}, {"open_reviews": 2},
           replay_of="e45"),
        ev(30, "e47", "system", "month_resend", [], {"scope": "all_previous_events"}, {"all_deltas": "0"}),
        ev(30, "e48", "web", "readback", [], {"views": ["business_home", "general_ledger", "stock_balance", "todo"]},
           {"open_reviews": 2, "open_attention": 1}),
    ]


def variant_events() -> list[dict]:
    e = "variants/partial-receipt-25/evidence/"
    po = {"doc": "PO-QYV-0001", "party": SUPPLIER, "lines": [{"item": "A", "qty": 25, "rate": "30.00"}]}
    return [
        ev(1, "v-01", "mobile", "purchase_order", [e + "v-purchase-order.png"], po, {"remaining": 25}),
        ev(2, "v-02", "mobile", "purchase_receipt", [e + "v-receipt-20.jpg"],
           {"doc": "PR-QYV-0001", "against": "PO-QYV-0001", "warehouse": "原料仓",
            "lines": [{"item": "A", "qty": 20, "rate": "30.00"}]}, {"remaining": 5}),
        ev(2, "v-03", "mobile", "replay", [e + "v-receipt-20.jpg"], {}, {"remaining": 5}, replay_of="v-02"),
        ev(3, "v-04", "mobile", "purchase_receipt", [e + "v-receipt-5.jpg"],
           {"doc": "PR-QYV-0002", "against": "PO-QYV-0001", "warehouse": "原料仓",
            "lines": [{"item": "A", "qty": 5, "rate": "30.00"}]}, {"remaining": 0}),
        ev(4, "v-05", "mobile", "over_receipt_blocked", [e + "v-receipt-1.jpg"],
           {"against": "PO-QYV-0001", "item": "A", "qty": 1}, {"blocked": True}),
    ]


def jsonl(rows: list[dict]) -> bytes:
    return "".join(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n" for row in rows).encode()


ROLES = (("masters/", "master"), ("opening/", "opening"), ("events/", "events"), ("evidence/", "evidence"),
         ("expected/", "expected"), ("variants/", "variant"))
MEDIA = {".csv": "text/csv", ".json": "application/json", ".jsonl": "application/jsonl", ".png": "image/png",
         ".jpg": "image/jpeg", ".pdf": "application/pdf", ".xml": "application/xml", ".ofd": "application/ofd",
         ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet", ".wav": "audio/wav",
         ".eml": "message/rfc822", ".txt": "text/plain"}
PUBLIC_IMAGES = ["evidence/d12-signoff.jpg", "evidence/d14-return.jpg",
                 "evidence/d17-bank-receipt.png", "evidence/d18-wechat-receipt.png", "evidence/d29-blurry-purchase.jpg"]


def manifest(files: dict[str, bytes]) -> dict:
    entries = []
    for path in sorted(files):
        role = next(role for prefix, role in ROLES if path.startswith(prefix))
        entry = {"path": path, "sha256": hashlib.sha256(files[path]).hexdigest(), "bytes": len(files[path]),
                 "role": role, "media_type": MEDIA[Path(path).suffix]}
        if path.endswith((".png", ".jpg")) and path.startswith("evidence/"):
            entry["public_image"] = path in PUBLIC_IMAGES
        entries.append(entry)
    return {
        "schema": "bizhub.sample-pack.v1",
        "pack_id": "qingyu-trading",
        "pack_version": "1.0.0",
        "synthetic": True,
        "label": LABEL,
        "company": COMPANY,
        "content_seed": "qy-2026-sample-1",
        "offline_decision_version": "qy-decisions-1",
        "requires": {"installer_min_version": "0.8.0-preview.3",
                     "core_source_commit": "3b94d5fce13c52c63245ce73523aaa94433a68ae",
                     "ledger": "ERPNext v16 official doctypes",
                     "capabilities": ["data_import", "stock_reconciliation_opening", "opening_invoice_tool",
                                      "purchase_receipt_partial", "stock_entry_repack", "delivery_note_return",
                                      "sales_invoice_return", "payment_entry_internal_transfer",
                                      "bank_statement_import", "journal_entry"]},
        "anchors": {"opening_date": day_date(0), "period_start": day_date(1), "period_end": day_date(30),
                    "timezone": "Asia/Shanghai", "currency": "CNY", "money_decimals": 2,
                    "shift": "whole_month_to_target_fiscal_year; opening and ageing shift together; "
                             "printed evidence dates are illustrative"},
        "config": {"preset": "trading_light_assembly", "perpetual_inventory": True,
                   "valuation_method": "Moving Average", "sample_tax_rate_percent": 13,
                   "tax_note": "sample assumption only, not tax advice"},
        "expected_enabled": ["selling", "buying", "stock", "accounts", "bank_reconciliation"],
        "expected_disabled": ["hrms", "cloud_duty", "external_channels"],
        "budgets": {"model_paid_calls": 0, "try_bundle_data_gzip_kib": 250, "try_first_screen_gzip_kib": 350},
        "forbidden_egress": ["wecom", "feishu", "dingtalk", "real_email_account", "payment_gateway", "public_url"],
        "files": entries,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--font", type=Path, default=DEFAULT_FONT, help="OFL-licensed CJK font for glyph rendering")
    args = parser.parse_args()
    files: dict[str, bytes] = {}
    for path, rows in MASTERS.items():
        if rows is not None:
            files[path] = csv_bytes(rows)
    files["masters/company.json"] = (json.dumps(COMPANY_SETTINGS, ensure_ascii=False, sort_keys=True, indent=2)
                                     + "\n").encode()
    files.update({path: csv_bytes(rows) for path, rows in OPENING.items()})
    files["events/events.jsonl"] = jsonl(events())
    files["variants/partial-receipt-25/events.jsonl"] = jsonl(variant_events())
    files.update(build_evidence(Glyphs(args.font)))
    for path, data in files.items():
        target = PACK / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    for path in ("expected/daily.json", "expected/period-end.json", "variants/partial-receipt-25/expected.json"):
        files[path] = (PACK / path).read_bytes()  # hand-written, only hashed here
    (PACK / "manifest.json").write_bytes(
        (json.dumps(manifest(files), ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode())
    print(f"wrote {len(files) + 1} files to {PACK.relative_to(ROOT)}")


if __name__ == "__main__":
    main()
