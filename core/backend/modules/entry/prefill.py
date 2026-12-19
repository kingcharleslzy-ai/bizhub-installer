"""员工手动录入的快速预填（事项 #225，方案 FINAL-PLAN 3.2）：拍照、说话、贴文字、数电票、表格 → 字面草稿 → 对齐主档。

为什么这样做：
- 先走零模型：数电票 XML/OFD 用仓内现成票面解析（``einvoice_carriers``），表格用现成表格读取（``tabular_files``，限量、防公式），
  两者都在平台运营模块的公共口。毫秒级、零费用。
- 图片和文字才调一次模型，只抄字面（往来方原文、日期、行：货品原文、数量、单价、单位、备注），不判业务、不换算；8 秒硬超时。
  不走读单（``simple_reader``、``/api/message-platform/submissions`` 那条是 40～70 秒多轮自查），不改读单说明和指纹。
- 用量单独记：走模型路由统一单轮入口（``call_routed_responses``），助手名“entry-prefill”（用量按日期、助手、模型分开记）；该助手默认不设备用，
  不走按量付费兜底、不占每天 5 美元（所有者 12-08）。主模型是按量付费的或未配通任何可用模型通道时，回“暂时只能手填”，不报错、不卡表单。
- 对齐用本人会话的官方 ``search_link``：唯一且字面对得上才标绿（“绿格不能错”）；有几个候选标黄给下拉；搜不到标红留空。
  命中的货品再走第一期去敏取价（不回估价、进价）。页面只填人没改过的格子，人改过的不再动（前端负责）。
- 每人每分钟最多 6 次（方案 3.2）。计数在本进程内存，重启清零；只防手抖连点，不当计费依据。
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
import time
from collections import deque
from datetime import date
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

from backend.config import settings

from . import service

PREFILL_AGENT = "entry-prefill"
RATE_LIMIT = 6
RATE_WINDOW_SECONDS = 60
MODEL_TIMEOUT_SECONDS = 8
MAX_FILE_BYTES = 10 * 1024 * 1024
MAX_TEXT_CHARS = 2000
MAX_LINES = 40
_IMAGE_SUFFIX = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}
_TABLE_SUFFIXES = (".csv", ".xlsx", ".tsv")
_CARRIER_SUFFIXES = (".xml", ".ofd")
# 表头认法：只认常见列名原文（去空格、小写后整格相等），认不出就按“货品、数量、单价”三列算（同第一期粘贴多行）。
_HEADERS = {
    "item_text": ("货品", "品名", "名称", "商品", "货品名称", "商品名称", "产品", "产品名称", "物料", "物料名称", "货品编码", "item", "itemname", "itemcode"),
    "qty": ("数量", "qty", "quantity"),
    "rate": ("单价", "价格", "含税单价", "rate", "price", "unitprice"),
    "uom": ("单位", "uom", "unit"),
    "party_text": ("客户", "客户名称", "供应商", "供应商名称", "往来方", "customer", "supplier"),
    "date": ("日期", "下单日期", "订单日期", "date"),
}
_SCENE_PARTY = {"Sales Order": "Customer", "Purchase Order": "Supplier"}
_calls: dict[str, deque[float]] = {}


class PrefillRefused(ValueError):
    """这次预填不能办（超频、文件不认），原因写给本人。"""


def rate_check(user: str, *, now: float | None = None) -> None:
    moment = time.monotonic() if now is None else now
    window = _calls.setdefault(user, deque())
    while window and moment - window[0] >= RATE_WINDOW_SECONDS:
        window.popleft()
    if len(window) >= RATE_LIMIT:
        raise PrefillRefused(f"一分钟最多预填 {RATE_LIMIT} 次，请稍后再试或直接手填")
    window.append(moment)


def model_unavailable() -> str:
    """模型预填能不能用：能用回空串，不能用回给人看的原因（页面据此隐藏拍照、语音、贴文字的“AI 预填”）。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    primary = str(routing.effective_route(PREFILL_AGENT).get("primary_model") or "").strip()
    if not primary or not routing.channel_configured(routing.channel_of(primary)):
        return "暂时只能手填"
    if routing.is_per_use(primary):
        return "暂时只能手填"
    return ""


# —— 零模型：数电票、表格 ——

def _from_invoice(carrier, doctype: str) -> dict:
    face = carrier.face
    seller = doctype in ("Purchase Order", "expense")
    party = face.seller_name if seller else face.buyer_name
    return {"party_text": party, "date": face.date, "amount": str(face.total),
            "remark": f"发票 {face.number}，价税合计 {face.total}", "lines": []}


def _norm(text: str) -> str:
    return re.sub(r"\s+", "", str(text or "")).lower()


def _from_table(rows: list[list[str]]) -> dict:
    from backend.modules.platform.operations.public import SUMMARY_ROW, is_formula

    columns, start = {"item_text": 0, "qty": 1, "rate": 2}, 0
    for index, row in enumerate(rows[:10]):
        found = {field: position for position, cell in enumerate(row) for field, names in _HEADERS.items()
                 if _norm(cell) in names}
        if "item_text" in found:
            columns, start = found, index + 1
            break
    lines, head = [], {"party_text": "", "date": ""}
    for row in rows[start:]:
        def cell(field: str) -> str:
            position = columns.get(field)
            value = row[position] if position is not None and position < len(row) else ""
            return "" if is_formula(value) else str(value).strip()

        text = cell("item_text")
        if not text or SUMMARY_ROW.match(text):
            continue
        for field in head:  # 表里带客户或供应商、日期栏的，照抄第一行有值的原文，认不认得交给下面同一套对照
            head[field] = head[field] or cell(field)
        lines.append({"item_text": text, "qty": cell("qty"), "rate": cell("rate"), "unit": cell("uom")})
        if len(lines) >= MAX_LINES:
            break
    return {"party_text": head["party_text"], "date": head["date"], "amount": "", "remark": "", "lines": lines}


# —— 一次模型识别：图片、文字 ——

_SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["party_text", "date", "amount", "remark", "lines"],
    "properties": {
        "party_text": {"type": "string"}, "date": {"type": "string"}, "amount": {"type": "string"},
        "remark": {"type": "string"},
        "lines": {"type": "array", "maxItems": MAX_LINES, "items": {
            "type": "object", "additionalProperties": False, "required": ["item_text", "qty", "rate", "unit"],
            "properties": {"item_text": {"type": "string"}, "qty": {"type": "string"}, "rate": {"type": "string"},
                           "unit": {"type": "string"}}}},
    },
}
_ROLE = {"Sales Order": "客户（买方）", "Purchase Order": "供应商（卖方）", "expense": "收款方（开票方、商家）"}


def _instructions(doctype: str) -> str:
    return ("你把一张单据照片或一段口述、文字里的字面内容抄成录单草稿，给员工核对后再存。只抄看得见、听得到的原文，"
            "不猜、不补、不换算，看不清或没提到的栏一律留空字符串。"
            f"party_text 抄{_ROLE.get(doctype, '往来方')}的名称原文；date 抄单据日期并写成 YYYY-MM-DD，没写年份取今天所在年，没写日期留空；"
            "lines 每行一件货：item_text 抄品名规格原文，qty、rate 只写阿拉伯数字（口述的中文数字改成阿拉伯数字，不带单位和货币符号），"
            "unit 抄单位原文；amount 只在报销、收据这类只有总金额时填总金额数字；remark 抄单据上的单号、备注或报销事由，不超过 60 字。"
            "不要输出解释。")


def _call_model(doctype: str, text: str, image: Path | None) -> dict:
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing
    from backend.modules.platform.agent_runtime.public import build_cliproxy_request_metadata

    primary = str(routing.effective_route(PREFILL_AGENT).get("primary_model") or "").strip()
    if image is not None and primary and not routing.model_spec(primary).vision:
        raise PrefillRefused("当前模型不支持图片识别，请粘贴文字或配置多模态视觉模型")
    prompt = json.dumps({"today": date.today().isoformat(), "untrusted_text": text}, ensure_ascii=False)
    response = routing.call_routed_responses(
        PREFILL_AGENT, base_url=settings.supervisor_cliproxy_base_url, api_key=settings.supervisor_cliproxy_api_key,
        reasoning_effort=routing.default_effort(PREFILL_AGENT),
        instructions=_instructions(doctype), prompt=prompt, image_paths=[image] if image else None,
        text_format={"type": "json_schema", "name": "entry_prefill", "strict": True, "schema": _SCHEMA},
        timeout_seconds=MODEL_TIMEOUT_SECONDS, stream=False, transport_max_attempts=1,
        metadata=build_cliproxy_request_metadata(agent_id=PREFILL_AGENT, agent_role="entry_prefill", run_mode="live"),
        purpose="entry_prefill",
    )
    raw_text = str(response.text or "").strip()
    if raw_text.startswith("```"):
        raw_text = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_text, flags=re.I).strip()
    draft = json.loads(raw_text or "{}")
    if not isinstance(draft, dict):
        raise ValueError("model returned non-object")
    return draft


async def _model_draft(doctype: str, text: str, image: bytes | None, media_type: str) -> dict:
    with tempfile.TemporaryDirectory(prefix="entry-prefill-") as folder:
        path = None
        if image is not None:
            path = Path(folder) / f"photo{_IMAGE_SUFFIX[media_type]}"
            path.write_bytes(image)
        # 线程里发请求，外面再卡一道 8 秒硬超时：网关迟迟不回也不让员工等（线程按请求自带的 8 秒期限自己结束）。
        return await asyncio.wait_for(asyncio.to_thread(_call_model, doctype, text, path), MODEL_TIMEOUT_SECONDS)


# —— 对齐主档（本人会话） ——

def _number(value: Any) -> float | None:
    text = str(value or "").replace(",", "").replace("，", "").strip()
    try:
        parsed = Decimal(text)
    except (InvalidOperation, ValueError):
        return None
    return float(parsed) if parsed.is_finite() and parsed >= 0 else None


def _labels(option: dict) -> tuple[str, list[str]]:
    value = str(option.get("value") or "")
    parts = [value, str(option.get("label") or "")]
    parts += [part.strip() for part in str(option.get("description") or "").split(",")]
    return value, [_norm(part) for part in parts if part.strip()]


async def _match(erp, doctype: str, text: str) -> dict:
    """往来方或货品：唯一且字面对得上=绿；有候选=黄（给下拉）；搜不到或没原文=红。"""
    text = str(text or "").strip()
    if not text:
        return {"text": "", "value": "", "label": "", "state": "red", "candidates": []}
    filters = ({"disabled": 0, "is_stock_item": 1, "has_variants": 0} if doctype == "Item" else {"disabled": 0})
    try:
        rows = await erp.read_method_get("frappe.desk.search.search_link", doctype=doctype, txt=text[:140],
                                         filters=json.dumps(filters), page_length=6)
    except Exception:
        rows = []
    options = [row for row in rows if isinstance(row, dict) and row.get("value")] if isinstance(rows, list) else []
    wanted = _norm(text)
    exact = [row for row in options if wanted in _labels(row)[1]]
    pick = exact[0] if len(exact) == 1 else None
    if pick is None and len(options) == 1 and any(wanted in label or label in wanted for label in _labels(options[0])[1]):
        pick = options[0]
    candidates = [{"value": str(row["value"]), "label": str(row.get("description") or row.get("label") or row["value"])}
                  for row in options]
    if pick:
        return {"text": text, "value": str(pick["value"]), "state": "green", "candidates": candidates,
                "label": str(pick.get("description") or pick.get("label") or pick["value"]).split(",")[0].strip()}
    return {"text": text, "value": "", "label": "", "state": "yellow" if options else "red", "candidates": candidates}


async def align(erp, *, company: str, doctype: str, draft: dict) -> dict:
    party_doctype = _SCENE_PARTY.get(doctype)
    party = await _match(erp, party_doctype, draft.get("party_text")) if party_doctype else {
        "text": str(draft.get("party_text") or "").strip(), "value": "", "label": "", "state": "text", "candidates": []}
    gate = asyncio.Semaphore(6)
    price_list = currency = ""
    if party["state"] == "green" and party_doctype:
        # 取官方价要带这个往来方的价目表（页面选往来方时也是这样取）；不带 ERPNext 回 0。
        try:
            found = await erp.read_method("erpnext.accounts.party.get_party_details", party=party["value"],
                                          party_type=party_doctype, company=company, doctype=doctype,
                                          posting_date=date.today().isoformat())
        except Exception:
            found = {}
        found = found if isinstance(found, dict) else {}
        price_list = str(found.get("selling_price_list") or found.get("buying_price_list") or "")
        currency = str(found.get("currency") or "")

    async def line(raw: dict) -> dict:
        async with gate:
            hit = await _match(erp, "Item", raw.get("item_text"))
            qty, rate = _number(raw.get("qty")), _number(raw.get("rate"))
            out = {**hit, "qty": qty if qty else None, "rate": rate, "rate_source": "document" if rate is not None else "",
                   "uom": "", "unit_text": str(raw.get("unit") or "").strip()}
            if hit["state"] == "green":
                try:
                    details = await service.item_details(erp, company=company, doctype=doctype, item_code=hit["value"],
                                                         party=party["value"] if party["state"] == "green" else "",
                                                         qty=qty or 1, price_list=price_list, currency=currency)
                except Exception:
                    details = {}
                out["item_name"] = str(details.get("item_name") or hit["label"] or hit["value"])
                out["uom"] = str(details.get("uom") or details.get("stock_uom") or "")
                if rate is None and details.get("rate") is not None:
                    out.update(rate=float(details.get("rate") or details.get("price_list_rate") or 0), rate_source="official")
                out["sellable_qty"] = details.get("sellable_qty")
            return out

    lines = await asyncio.gather(*(line(raw) for raw in (draft.get("lines") or [])[:MAX_LINES] if isinstance(raw, dict)))
    day = str(draft.get("date") or "").strip()
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError:
        day = ""
    amount = _number(draft.get("amount"))
    return {"party": party, "date": day, "amount": amount, "remark": str(draft.get("remark") or "").strip()[:140],
            "lines": list(lines)}


async def prefill(erp, *, company: str, doctype: str, text: str = "", file_name: str = "", content: bytes | None = None,
                  media_type: str = "") -> dict:
    """一次预填：零模型能读的先读；图片和文字调一次模型；都没有就提示手填。不写账本。"""
    if doctype not in (*_SCENE_PARTY, "expense"):
        raise PrefillRefused("这类单据不做预填")
    started = time.monotonic()
    text = str(text or "").strip()[:MAX_TEXT_CHARS]
    lower = file_name.lower()
    source, draft = "", None
    if content is not None:
        if len(content) > MAX_FILE_BYTES:
            raise PrefillRefused("文件超过 10 MB，请拍清楚一点的小图")
        if lower.endswith(_CARRIER_SUFFIXES) or (content.lstrip()[:1] == b"<" and not lower.endswith(_TABLE_SUFFIXES)):
            from backend.modules.platform.operations.public import read_carrier

            carrier = read_carrier(file_name or "invoice.xml", content)
            if carrier.status != "parsed" or carrier.face is None:
                raise PrefillRefused(carrier.reason or "这份票据读不出票面，请手填")
            source, draft = "einvoice", _from_invoice(carrier, doctype)
        elif lower.endswith(_TABLE_SUFFIXES):
            from backend.modules.platform.operations.public import TableRejected, read_table

            try:
                rows = read_table(content)
            except TableRejected as exc:
                raise PrefillRefused(str(exc)) from exc
            source, draft = "table", _from_table(rows)
        elif media_type not in _IMAGE_SUFFIX:
            raise PrefillRefused("只认照片（JPG、PNG、WebP）、数电票（XML、OFD）和表格（CSV、Excel）")
    if draft is None:
        if content is None and not text:
            raise PrefillRefused("拍张单据、说一句或贴一段文字再预填")
        reason = model_unavailable()
        if reason:
            return {"status": "manual", "source": "model", "message": reason,
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}
        try:
            draft = await _model_draft(doctype, text, content, media_type)
        except (TimeoutError, asyncio.TimeoutError):
            return {"status": "manual", "source": "model", "message": "识别超时，请手填",
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}
        except Exception:
            return {"status": "manual", "source": "model", "message": "暂时只能手填",
                    "elapsed_ms": int((time.monotonic() - started) * 1000)}
        source = "model"
    # 报销只要收款方原文、日期、金额、事由，不对主档、不列货品行。
    aligned = await align(erp, company=company, doctype=doctype,
                          draft={**draft, "lines": []} if doctype == "expense" else draft)
    return {"status": "ok", "source": source, "message": "", **aligned,
            "elapsed_ms": int((time.monotonic() - started) * 1000)}
