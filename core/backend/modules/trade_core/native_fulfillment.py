"""原单映射只生成内存中的候选。单据、价格、权限和库存最终均由原生提交事务核实。"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from .public import digest_json, quantity_decimal

Identifier = Annotated[str, Field(min_length=1, max_length=140, pattern=r"^[^/?#%\\\x00-\x1f]+$")]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=18, decimal_places=6, allow_inf_nan=False)]


class Line(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    line: Identifier
    qty: Decimal = Field(ge=0, max_digits=18, decimal_places=6)
    warehouse: Identifier | None = None
    rejected_qty: Decimal = Field(default=Decimal(0), ge=0, max_digits=18, decimal_places=6)
    rejected_warehouse: Identifier | None = None
    batch_no: Identifier | None = None
    serial_nos: list[Identifier] = Field(default_factory=list, max_length=500)
    allowance_rate: Quantity | None = None


class Movement(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)
    record_type: Identifier
    original: Identifier
    voucher: Identifier
    lines: list[Line] = Field(min_length=1, max_length=100)
    media_indices: list[Annotated[int, Field(strict=True, ge=1, le=10)]] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def unique_selection(self):
        if len({row.line for row in self.lines}) != len(self.lines):
            raise ValueError("请勿重复选择原单行")
        if len(set(self.media_indices)) != len(self.media_indices):
            raise ValueError("请勿重复选择原件")
        for row in self.lines:
            if row.qty + row.rejected_qty <= 0 or row.rejected_qty and self.record_type != "purchase_receipt":
                raise ValueError("请核对本次数量和拒收数量")
        return self

    def evidence(self, media):
        by_index = {entry["index"]: entry for entry in media}
        chosen = self.media_indices or ([1] if len(media) == 1 else [])
        if not chosen or len(by_index) != len(media) or not set(chosen) <= by_index.keys():
            raise ValueError("请逐单选择对应原件")
        return [by_index[i] for i in chosen]

    @field_validator("original", "voucher")
    @classmethod
    def check_reference(cls, value):
        if value in {".", ".."}:
            raise ValueError("请核对原单或凭证号")
        return value

    def canonical(self):
        data = self.model_dump(mode="json")
        data["media_indices"].sort()
        data["lines"].sort(key=lambda row: row["line"])
        for row in data["lines"]:
            for key in ("qty", "rejected_qty", "allowance_rate"):
                if row[key] is not None:
                    row[key] = format(Decimal(row[key]).normalize(), "f")
            row["serial_nos"].sort()
        return data


@dataclass(frozen=True)
class NativeAction:
    record_type: str
    source: str
    target: str
    mapper: str
    link: str
    progress: str = ""

    @property
    def is_return(self):
        return self.source == self.target

    @property
    def allowance(self):
        return self.target == "Sales Invoice"

    async def original(self, erp, request, company):
        doc = await erp.get(self.source, request.original, live=True)
        if (not company or doc.get("company") != company or doc.get("name") != request.original
                or doc.get("doctype") != self.source or not doc.get("modified")):
            raise PermissionError("原单、公司或版本不符")
        party = doc.get("supplier" if self.target == "Purchase Receipt" else "customer")
        if not party or request.record_type != self.record_type:
            raise ValueError("原单缺少往来方或动作不符")
        # 固定凭证身份不随渠道、请求号、行内容变化。改量或换行只能交更正。
        key = "bos:fulfillment:" + digest_json([company, self.record_type, party, request.voucher])
        return doc, key

    async def existing(self, erp, key, *, drafts=False):
        """按固定凭证键找已办的单。``drafts`` 只给员工录入口：恰好一张、键完全相等的草稿回这张草稿（docstatus=0），
        由录入口逐行比对后原地提交；读单、收件确认等其余调用方照旧把草稿当“须先核对”拦下，行为不变（第零期核对 3.3）。"""
        rows = await erp.read_method("frappe.client.get_list", doctype=self.target,
            fields=["name", "bizhub_source_key", "docstatus"],
            filters=[["bizhub_source_key", "like", key + "%"]], limit_page_length=2)
        if not isinstance(rows, list):
            raise ValueError("无法确认原凭证")
        if not rows:
            return None
        name = rows[0]["name"]
        draft = drafts and len(rows) == 1 and rows[0]["bizhub_source_key"] == key and rows[0]["docstatus"] == 0
        if not draft and (len(rows) != 1 or rows[0]["bizhub_source_key"] != key or rows[0]["docstatus"] != 1):
            raise ValueError(f"已有凭证 {name}，草稿、作废或修订状态须先核对")
        return await erp.get(self.target, name, live=True)

    def check_recorded(self, doc, key, request, company):
        if (doc.get("docstatus") != 1 or doc.get("bizhub_source_key") != key or doc.get("company") != company
                or doc.get("doctype") != self.target or bool(doc.get("is_return")) != self.is_return
                or self.is_return and not self.allowance and doc.get("return_against") != request.original
                or self.allowance and (doc.get("update_stock") or doc.get("return_against")
                                       or doc.get("remarks") != self.credit_reference(request))):
            raise ValueError("原凭证状态或公司不符，请核对原单")
        by_line = {row.get("description" if self.allowance else self.link): row for row in doc["items"]}
        same = (len(by_line) == len(doc["items"]) == len(request.lines)
                and by_line.keys() == {self.line_reference(row) for row in request.lines})
        for line in request.lines:
            row = by_line.get(self.line_reference(line), {})
            same = same and bool(row) and (
                Decimal(str(row["qty"])) == (-line.qty if self.is_return else line.qty)
                and Decimal(str(row.get("rejected_qty") or 0)) == line.rejected_qty
                and (not line.warehouse or line.warehouse == row.get("warehouse"))
                and (not line.rejected_warehouse or line.rejected_warehouse == row.get("rejected_warehouse"))
                and (not line.allowance_rate or line.allowance_rate == Decimal(str(row["rate"])))
                and (not line.batch_no or row.get("batch_no") == line.batch_no)
                and (not line.serial_nos or sorted(line.serial_nos) == sorted((row.get("serial_no") or "").splitlines()))
                and (self.is_return or row.get("purchase_order" if self.progress == "received_qty"
                                               else "against_sales_order") == request.original))
        if not same:
            raise ValueError(f"该凭证已记在 {doc['name']}，内容不同，请走更正")

    def line_reference(self, line):
        return f"价差折让，原发票行 {line.line}" if self.allowance else line.line

    @staticmethod
    def credit_reference(request):
        return f"仅折让，原发票 {request.original}，凭证 {request.voucher}"

    async def suggest(self, erp, request, company):
        """只读岗核原单和行。官方映射要目标创建权，只在本人预演时调用。"""
        original, _ = await self.original(erp, request, company)
        originals = self.available_lines(original, request)
        rows = []
        for line in request.lines:
            source = originals[line.line]
            row = dict(line=line.line, item_code=source["item_code"], uom=source["uom"], qty=str(line.qty))
            if self.progress:
                available = Decimal(str(source["qty"])) - Decimal(str(source.get(self.progress) or 0))
                if line.qty + line.rejected_qty > available:
                    raise ValueError(f"原单 {request.original} 行 {line.line} 余量 {available}，不能超量办理")
                row.update(available=str(available), remaining=str(available - line.qty - line.rejected_qty))
            rows.append(row)
        return dict(status="preview", original=request.original, lines=rows, requires_confirmation=True,
                    modified=original["modified"], doctype=self.target, affects_stock=not self.allowance)

    @staticmethod
    def available_lines(original, request):
        if (original.get("docstatus") != 1 or original.get("is_return")
                or original.get("status") in {"Cancelled", "Closed", "On Hold", "Stopped"}):
            raise ValueError(f"原单 {request.original} 已关闭、未提交或不能办理")
        originals = {row["name"]: row for row in original["items"]}
        for line in request.lines:
            if line.line not in originals:
                raise ValueError(f"原单 {request.original} 缺少所选行")
            source = originals[line.line]
            if source.get("rate") is None or (not source["rate"] and not source.get("is_free_item")):
                raise ValueError(f"原单 {request.original} 行 {line.line} 缺单价")
        return originals

    async def preview(self, erp, request: Movement, company: str, *, drafts=False):
        original, key = await self.original(erp, request, company)
        existing = await self.existing(erp, key, drafts=drafts)
        if existing and existing.get("docstatus") == 1:
            self.check_recorded(existing, key, request, company)
            return dict(status="recorded", document=existing["name"], doctype=self.target, key=key), None
        draft = existing  # 只在 drafts=True 时可能是本凭证的草稿；草稿不占原单余量，照常重新映射
        originals = self.available_lines(original, request)
        selected = {line.line: line for line in request.lines}
        args = {}
        if not self.is_return:
            args["args" if self.progress == "received_qty" else "kwargs"] = {"filtered_children": list(selected)}
        mapped = await erp.read_method(self.mapper, source_name=request.original, **args)
        if (not mapped or mapped.get("doctype") != self.target or mapped.get("company") != company
                or mapped.get("name") or mapped.get("docstatus") or bool(mapped.get("is_return")) != self.is_return
                or self.is_return and mapped.get("return_against") != request.original):
            raise ValueError(f"原单 {request.original} 映射结果不符")
        if mapped.get("packed_items") or mapped.get("discount_amount") or mapped.get("additional_discount_percentage"):
            raise ValueError("组合件或整单折扣请在原生单据核算")
        rows = [row for row in mapped["items"] if row.get(self.link) in selected]
        if len(rows) != len(selected) or {row[self.link] for row in rows} != selected.keys():
            raise ValueError(f"原单 {request.original} 行已办完或剩余明细不唯一")
        factor = quantity_decimal(mapped.get("conversion_rate"))
        settings = {}
        if not self.allowance:
            grant = await erp.read_method_get("frappe.client.has_permission", doctype="Stock Settings",
                                              docname="Stock Settings", perm_type="read")
            if grant and grant.get("has_permission"):
                settings = await erp.get("Stock Settings", "Stock Settings", live=True)
        summary = []
        for index, row in enumerate(rows, 1):
            name = row[self.link]
            source, line = originals[name], selected[name]
            if not self.is_return and row.get("purchase_order" if self.progress == "received_qty" else "against_sales_order") != request.original:
                raise ValueError(f"原单行 {name} 关联不符")
            if (row.get("item_code") != source.get("item_code") or row.get("uom") != source.get("uom")
                    or not row.get("item_code") or not row.get("uom")):
                raise ValueError(f"原单行 {name} 品项或单位变化")
            item = await erp.get("Item", row["item_code"], live=True)
            if item.get("disabled") or item.get("name") != row["item_code"]:
                raise ValueError(f"原单行 {name} 品项无效")
            # 本入口即使站点或品项放宽超收比例也不开超收。保留原设置供本人核对。
            allowance = item.get("over_delivery_receipt_allowance") or settings.get("over_delivery_receipt_allowance")
            conversion = quantity_decimal(source.get("conversion_factor"))
            if conversion != quantity_decimal(row.get("conversion_factor")):
                raise ValueError(f"原单行 {name} 换算率变化")
            ordered = quantity_decimal(source.get("qty"))
            available = Decimal(str(row["qty"])) * (-1 if self.is_return else 1)
            if self.progress:
                available = min(available, ordered - quantity_decimal(source.get(self.progress) or 0, allow_zero=True))
            if available > ordered or line.qty + line.rejected_qty > available:
                raise ValueError(f"原单 {request.original} 行 {name} 余量 {available}，不能超量办理")
            rate = quantity_decimal(source.get("rate"), allow_zero=bool(source.get("is_free_item")))
            if rate != quantity_decimal(row.get("rate"), allow_zero=True):
                raise ValueError(f"原单行 {name} 单价发生变化")
            qty = -line.qty if self.is_return else line.qty
            if self.allowance:
                if (not line.allowance_rate or line.allowance_rate > rate or line.warehouse
                        or line.serial_nos or line.batch_no or line.rejected_qty or line.rejected_warehouse):
                    raise ValueError("折让须核原发票行及每单位折让金额，不能带库存动作")
                rate = line.allowance_rate
                # 独立贷项仅冲价差。挂 return_against 或原明细会扣掉以后实际退货的数量。
                mapped.update(update_stock=0, is_pos=0, payments=[], paid_amount=0, return_against=None,
                              update_outstanding_for_self=1, ignore_pricing_rule=1)
                row.update(price_list_rate=float(rate), discount_amount=0, discount_percentage=0,
                           description=self.line_reference(line), sales_invoice_item=None, sales_order=None,
                           delivery_note=None, dn_detail=None, so_detail=None, warehouse=None,
                           serial_no=None, batch_no=None, serial_and_batch_bundle=None)
            else:
                if line.allowance_rate is not None:
                    raise ValueError("库存动作不能同时折让")
                warehouse = line.warehouse or row.get("warehouse")
                if not warehouse or (row.get("warehouse") and row["warehouse"] != warehouse):
                    raise ValueError(f"原单 {request.original} 行 {name} 仓库不符")
                for wh in filter(None, (warehouse, line.rejected_warehouse)):
                    location = await erp.get("Warehouse", wh, live=True)
                    if (location.get("company") != company or location.get("is_group") or location.get("disabled")):
                        raise ValueError(f"原单行 {name} 仓库不可用")
                if (bool(line.rejected_qty) != bool(line.rejected_warehouse) or line.rejected_warehouse == warehouse
                        or line.rejected_qty and self.target != "Purchase Receipt"):
                    raise ValueError("拒收数量和独立拒收仓须同时提供且仅限采购")
                if self.target == "Purchase Receipt":
                    row.update(received_qty=float(line.qty + line.rejected_qty), rejected_qty=float(line.rejected_qty),
                               rejected_warehouse=line.rejected_warehouse)
                if (bool(item.get("has_batch_no")) != bool(line.batch_no)
                        or source.get("batch_no") and source["batch_no"] != line.batch_no
                        or bool(item.get("has_serial_no")) != bool(line.serial_nos)
                        or line.serial_nos and (len(set(line.serial_nos)) != line.qty * conversion
                                               or len(set(line.serial_nos)) != len(line.serial_nos))):
                    raise ValueError(f"原单行 {name} 请核对批号和序列号")
                row.update(warehouse=warehouse, batch_no=line.batch_no, serial_no="\n".join(line.serial_nos),
                           use_serial_batch_fields=int(bool(line.batch_no or line.serial_nos)),
                           serial_and_batch_bundle=None)
            amount = rate * qty
            row.update(idx=index, qty=float(qty), stock_qty=float(qty * conversion), rate=float(rate),
                       net_amount=float(amount), base_net_amount=float(amount * factor),
                       amount=float(amount), base_amount=float(amount * factor))
            summary.append(dict(line=name, item_code=row["item_code"], uom=row["uom"], ordered=str(ordered),
                                available=str(available), remaining=str(available - line.qty - line.rejected_qty), qty=str(qty),
                                rejected_qty=str(line.rejected_qty), warehouse=None if self.allowance else row["warehouse"],
                                conversion=str(conversion), configured_allowance=None if allowance is None else str(allowance),
                                allowed_overage=0,
                                rate=str(rate), amount=str(amount)))
        mapped.update(items=rows, bizhub_source_key=key, remarks=f"凭证 {request.voucher}", __islocal=1)
        if self.target == "Purchase Receipt":
            mapped["supplier_delivery_note"] = request.voucher
        if self.allowance:
            mapped["remarks"] = self.credit_reference(request)
        # 原映射是整行余量。只展示能逐项核算的金额，提交仍由官方控制器重新计税。
        subtotal = sum(Decimal(line["amount"]) for line in summary)
        taxes = Decimal(0)
        for tax in mapped.get("taxes") or []:
            if (tax.get("charge_type") != "On Net Total" or tax.get("included_in_print_rate")
                    or tax.get("category") == "Valuation" or any(r.get("item_tax_template") for r in rows)):
                raise ValueError("含税价或特殊税率请在原生单据核算")
            value = subtotal * Decimal(str(tax["rate"])) / 100
            taxes += -value if tax.get("add_deduct_tax") == "Deduct" else value
            tax.update(tax_amount=float(value), base_tax_amount=float(value * factor), total=float(subtotal+taxes))
        mapped.update(total=float(subtotal), net_total=float(subtotal), total_taxes_and_charges=float(taxes),
                      grand_total=float(subtotal + taxes))
        result = dict(status="preview", doctype=self.target, original=request.original, modified=original["modified"],
                      company=company, party=original.get("supplier") or original.get("customer"), key=key,
                      currency=mapped["currency"], lines=summary, taxes=str(taxes), total=str(subtotal + taxes),
                      affects_stock=not self.allowance, separate_credit=self.allowance)
        if draft:
            result.update(draft=draft["name"], draft_modified=draft["modified"], draft_owner=draft.get("owner"))
        return result, mapped

    async def submit(self, erp, mapped, preview, request):
        """原生单次提交，响应丢失先按唯一键回查。已提交绝不另存一份草稿。"""
        if not mapped or preview["status"] != "preview" or mapped["bizhub_source_key"] != preview["key"]:
            raise ValueError("请重新预演")
        try:
            await erp.call("frappe.client.submit", doc=mapped)
        except Exception:
            if not (document := await self.existing(erp, preview["key"])):
                raise
        else:
            document = await self.existing(erp, preview["key"])
        if not document:
            raise ValueError("提交结果待核，请按原凭证号重新查询")
        return self.confirm_amounts(document, preview, request)

    def confirm_amounts(self, document, preview, request):
        """提交后回读：状态、凭证、行和预演一致，原生计价金额和确认时一致才算办成。"""
        self.check_recorded(document, preview["key"], request, preview["company"])
        expected = {row["line"]: row for row in preview["lines"]}
        actual = {row["description" if self.allowance else self.link]: row for row in document["items"]}
        if (document.get("currency") != preview["currency"]
                or document.get("grand_total") is None
                or Decimal(str(document["grand_total"])) != Decimal(preview["total"])
                or Decimal(str(document.get("total_taxes_and_charges") or 0)) != Decimal(preview["taxes"])
                or any(actual[self.line_reference(line)].get(field) is None
                       or Decimal(str(actual[self.line_reference(line)][field])) != Decimal(expected[line.line][field])
                       for line in request.lines for field in ("rate", "amount"))):
            raise ValueError(f"已提交 {document['name']}，原生计价与确认金额不同，请核对原单，勿重发")
        return document["name"]

    # —— 员工录入口：先存草稿，主管核对后原地提交这张草稿（第零期核对 3.3） ——
    # 为什么不新建第二张：凭证键有数据库唯一约束，草稿已占键；按单号提交会把员工后改的内容一并交上去，
    # 所以主管重新映射、逐行比对草稿，一致才整单带草稿版本（modified）提交，版本对不上 ERPNext 自己拒。

    async def save_draft(self, erp, mapped, preview):
        """把预演映射出的单存成同一凭证键的原生草稿（员工本人会话）。已有本凭证草稿就带版本更新那一张。"""
        if not mapped or preview["status"] != "preview" or mapped["bizhub_source_key"] != preview["key"]:
            raise ValueError("请重新预演")
        doc = {**mapped, "docstatus": 0}
        if self.target == "Delivery Note":
            # 发货单没有“备注”栏，映射里的“凭证 X”会被 ERPNext 丢掉，主管核对时还原不出凭证号（空白机实测）。
            # 只在员工录入的草稿上写进发货单自带的“说明”栏；读单链直接提交的单不经这里，不变。
            doc["instructions"] = mapped["remarks"]
        if preview.get("draft"):
            doc.pop("__islocal", None)
            doc.update(name=preview["draft"], modified=preview["draft_modified"])
            await erp.call("frappe.client.save", doc=doc)
        else:
            try:
                await erp.call("frappe.client.insert", doc=doc)
            except Exception:
                # 响应丢了或别人同时存了：按凭证键回查，同一凭证的草稿算存成，其余照原错报。
                if not await self.existing(erp, preview["key"], drafts=True):
                    raise
        draft = await self.existing(erp, preview["key"], drafts=True)
        if not draft or draft.get("docstatus") != 0:
            raise ValueError("草稿结果待核，请按原凭证号重新查询")
        return draft

    def draft_differences(self, draft, mapped):
        """草稿和主管这次重新映射的结果逐行比：往来方、公司、凭证键、行、品项、单位、数量、仓库、单价、批次、序列号。"""
        party = "supplier" if self.target == "Purchase Receipt" else "customer"
        problems = [f"表头{label}不同" for field, label in (("company", "公司"), (party, "往来方"),
                                                         ("bizhub_source_key", "凭证"), ("currency", "币种"))
                    if (draft.get(field) or "") != (mapped.get(field) or "")]
        drafted = {row.get(self.link): row for row in draft.get("items") or []}
        wanted = {row.get(self.link): row for row in mapped.get("items") or []}
        if len(drafted) != len(draft.get("items") or []) or drafted.keys() != wanted.keys():
            problems.append("明细行和原单所选行不同")
        for line, row in wanted.items():
            got = drafted.get(line)
            if not got:
                continue
            for field in ("item_code", "uom", "warehouse", "rejected_warehouse", "batch_no"):
                if (got.get(field) or "") != (row.get(field) or ""):
                    problems.append(f"原单行 {line} 的{field}不同")
            for field in ("qty", "rejected_qty", "rate"):
                if quantity_decimal(got.get(field) or 0, allow_zero=True) != quantity_decimal(row.get(field) or 0, allow_zero=True):
                    problems.append(f"原单行 {line} 的{field}不同")
            if sorted((got.get("serial_no") or "").split()) != sorted((row.get("serial_no") or "").split()):
                problems.append(f"原单行 {line} 的序列号不同")
        return problems

    async def submit_draft(self, erp, request: Movement, company: str, *, draft_name: str, expected_modified: str):
        """主管本人会话：重新映射 → 和草稿逐行比 → 整单带版本原地提交这张草稿 → 回读金额。"""
        preview, mapped = await self.preview(erp, request, company, drafts=True)
        if preview["status"] == "recorded":
            return preview["document"], preview
        if preview.get("draft") != draft_name:
            raise ValueError("这张草稿和原单、凭证号对不上，请重新核对")
        if str(preview["draft_modified"]) != str(expected_modified):
            raise PermissionError("草稿在预览之后被改过，请重新预览")
        draft = await erp.get(self.target, draft_name, live=True)
        if str(draft.get("modified")) != str(expected_modified) or draft.get("docstatus") != 0:
            raise PermissionError("草稿在预览之后被改过，请重新预览")
        problems = self.draft_differences(draft, mapped)
        if problems:
            raise ValueError("草稿和原单当前余量、单价不一致：" + "；".join(problems[:5]))
        await erp.call("frappe.client.submit", doc=draft)
        document = await self.existing(erp, preview["key"])
        if not document:
            raise ValueError("提交结果待核，请按原凭证号重新查询")
        return self.confirm_amounts(document, preview, request), preview
