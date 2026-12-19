"""统一更正入口的通用“按 ERPNext 原生改任意单据”：各负责方用 :class:`NativeDocument` 登记单据类型和能改的栏，
读、改、回读都是这一份写法，不按单据类型分支。

- 已提交的单：经扩展包执行器同一事务原生作废原单、照抄改好再提交（``amended_from`` 指回原单），新单时间线记
  “谁（原因）：改了哪几栏”；登记了 ``amend_row_key`` 的用执行器自带 ``amend`` 动作（收款、发票分配跟着改指新单）。
- 不能提交的单：原单上原生保存这几栏（ERPNext 自己记修改记录），同一事务记同一句评论。
- ERPNext 拦下（下游有效单挂着、批次不对……）原样报它的大白话，不另找别的路写。
- 预览：同一串动作交执行器只预览（整体回滚），读回按要写的样子给。
- 行号是单号（也收“单据类型:单号”），改过的原单号顺 ERPNext 修订链认到现单，原单行号按登记的行身份栏认到现单行。
"""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Mapping

from backend.kernel.runtime.public import is_preview_only
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec, NativeDocument

from .erpnext_client import (
    ErpClient,
    LedgerError,
    current_amendment,
    native_amend_actions,
    prior_line_target,
    prior_name_target,
    with_amendments,
)


_PREVIEW: ContextVar[dict[tuple[str, str], dict[str, Any]] | None] = ContextVar("native_document_preview", default=None)
_ROW = "row"
_KINDS = frozenset({"text", "date", "number", "int", "bool"})
_SUBMITTABLE: dict[tuple[str, str], bool] = {}


def normalize_native_rows(value: Any) -> list[dict[str, Any]]:
    """子表补丁：只列要改的行，每行写原单行号 ``row`` 和要改的栏；可以是清单或它的 JSON 文本。"""

    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise BusinessEditError("明细要写成清单：每行原单行号 row 和要改的栏") from None
    if not isinstance(value, list) or not value or not all(
            isinstance(row, dict) and isinstance(row.get(_ROW), str) and row[_ROW].strip() for row in value):
        raise BusinessEditError("明细要写成清单：每行原单行号 row 和要改的栏")
    return [{**row, _ROW: row[_ROW].strip()} for row in value]


def _kind_value(label: str, kind: str, value: Any) -> Any:
    if value is None or value == "":
        return None
    if kind in {"number", "int"}:
        try:
            number = Decimal(str(value).strip())
        except (InvalidOperation, ValueError):
            raise BusinessEditError(f"{label}不是有效数字") from None
        if not number.is_finite() or kind == "int" and number != number.to_integral_value():
            raise BusinessEditError(f"{label}不是有效数字")
        return int(number) if kind == "int" else float(number)
    if kind == "date":
        try:
            return date.fromisoformat(str(value).strip()[:10]).isoformat()
        except ValueError:
            raise BusinessEditError(f"{label}不是有效日期") from None
    if kind == "bool":
        return 1 if str(value).strip().lower() in {"1", "true", "yes", "y"} else 0
    return str(value).strip()


def _shown(kind: str, value: Any) -> Any:
    if value is None or value == "":
        return None
    if kind == "date":
        return str(value)[:10]
    if kind == "bool":
        return bool(int(value))
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _values(native: NativeDocument, doc: Mapping[str, Any]) -> dict[str, Any]:
    if native.project_values:
        return native.project_values(doc)
    return {**{field: _shown(kind, doc.get(field)) for field, kind in native.fields.items()},
            **{table: [{_ROW: row.get("name"), **{field: _shown(kind, row.get(field)) for field, kind in columns.items()}}
                       for row in doc.get(table) or ()] for table, columns in native.tables.items()}}


def _own_name(native: NativeDocument, ref: Any) -> str:
    return str(ref or "").strip().removeprefix(f"{native.doctype}:").strip()


async def _submittable(erp: ErpClient, doctype: str) -> bool:
    key = (erp.site_identity, doctype)
    if key not in _SUBMITTABLE:
        _SUBMITTABLE[key] = bool(int((await erp.doctype_meta(doctype)).get("is_submittable") or 0))
    return _SUBMITTABLE[key]


async def _document(erp: ErpClient, native: NativeDocument, ref: Any) -> tuple[dict[str, Any], bool] | None:
    """这张单现在有效的样子（作废＋修订过的顺修订链认到现单）；不是这一种登记认的单（筛选、公司不符）返回 None。"""
    from backend.config import settings

    if native.load_document:
        doc = await native.load_document(erp, ref)
        return (doc, bool(doc["docstatus"])) if doc is not None else None
    submittable = await _submittable(erp, native.doctype)
    name = _own_name(native, ref)
    if not name:
        return None
    if submittable:
        try:
            found = await current_amendment(erp, (native.doctype,), name)
        except LedgerError as exc:
            raise BusinessEditError(str(exc)) from exc
        if found is None:
            return None
        name = found[1]
    rows = await erp.list(native.doctype, fields=["name", "docstatus"], live=True,
                          filters=[["name", "=", name], *[list(item) for item in native.filters]])
    if not rows or int(rows[0]["docstatus"]) != (1 if submittable else 0):
        return None
    doc = await erp.get(native.doctype, name, live=True)
    company = str(settings.erpnext_company or "").strip()
    if company and "company" in doc and doc.get("company") != company:
        return None
    return doc, submittable


class NativeDocumentReader:
    header_model = None

    def __init__(self, native: NativeDocument, table: str):
        self.native = native
        self.table = table
        self.external_ledger = True

    def field_kind(self, name: str) -> str:
        return self.native.fields.get(name) or "text"

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        name = _own_name(self.native, ref)
        shown = (_PREVIEW.get() or {}).get((self.native.name, name)) if is_preview_only() else None
        if shown is not None:
            return dict(shown)
        erp = ErpClient.from_settings()
        try:
            found = await _document(erp, self.native, name)
        finally:
            await erp.close()
        return _values(self.native, found[0]) if found else None


def _label(native: NativeDocument, field: str) -> str:
    return native.labels.get(field) or field


def _patch_parts(native: NativeDocument, doc: Mapping[str, Any], patch: Mapping[str, Any]):
    unknown = set(patch) - set(native.fields) - set(native.tables)
    if unknown:
        raise BusinessEditError(f"{native.label_zh}这里不能改：{'、'.join(_label(native, field) for field in sorted(unknown))}",
                                code="field_not_allowed")
    header = {field: _kind_value(_label(native, field), native.fields[field], patch[field])
              for field in native.fields if field in patch}
    rows: dict[str, dict[str, dict[str, Any]]] = {}
    for table, columns in native.tables.items():
        if table not in patch:
            continue
        have = {str(row.get("name")) for row in doc.get(table) or ()}
        wanted: dict[str, dict[str, Any]] = {}
        for row in normalize_native_rows(patch[table]):
            line, fields = row[_ROW], {key: value for key, value in row.items() if key != _ROW}
            if line not in have or line in wanted or not fields or set(fields) - set(columns):
                raise BusinessEditError(f"{_label(native, table)}：每行写原单行号 row（只列一次）和能改的栏："
                                        + "、".join(_label(native, field) for field in columns))
            wanted[line] = {field: _kind_value(_label(native, field), columns[field], value) for field, value in fields.items()}
        rows[table] = wanted
    return header, rows


def _changed_text(native: NativeDocument, doc: Mapping[str, Any], after: Mapping[str, Any]) -> str:
    parts = [_label(native, field) for field in native.fields if after.get(field) != doc.get(field)]
    for table, columns in native.tables.items():
        for index, (old, new) in enumerate(zip(doc.get(table) or (), after.get(table) or ()), 1):
            fields = [_label(native, field) for field in columns if new.get(field) != old.get(field)]
            if fields:
                parts.append(f"{_label(native, table)}第 {index} 行{'、'.join(fields)}")
    return "；".join(parts)


def plain_refusal(exc: LedgerError) -> str:
    # 只留 ERPNext 给的那句话（去掉“POST /api/method/… → 417：”这段请求说明和网页标记）。ERPNext 自带的拒绝常是英文，
    # 统一入口只放行带中文的原因，所以前面加一句中文、原话照留（如“已开销售单”的英文原话），不吞成一句通用话。
    text = re.sub(r"<[^>]+>", "", str(exc).split("：", 1)[-1]).strip()
    if not text:
        return "ERPNext 没有收下这次更正"
    return text if re.search(r"[一-鿿]", text) else f"ERPNext 没有收下这次更正，原话：{text}"


async def _plan(erp, native, doc, submittable, db, patch, reason, actor):
    if native.plan_actions:
        return await native.plan_actions(erp, doc, db, patch, reason=reason, actor=actor)
    header, rows = _patch_parts(native, doc, patch)
    return await native_amend_actions(
        erp, native.doctype, doc, header=header, rows=rows, submittable=submittable, amend_row_key=native.amend_row_key,
        note=lambda after: f"{actor}（{reason}）：改了 {_changed_text(native, doc, after)}")


def _owner_edit(native: NativeDocument):
    async def edit(db: Any, ref: Any, patch: dict[str, Any] | None = None, *, reason: str, actor: str) -> None:
        if patch is None and not native.allow_void:
            raise BusinessEditError(f"{native.label_zh}不支持作废")
        preview = is_preview_only()
        erp = ErpClient.from_settings()
        try:
            found = await _document(erp, native, ref)
            if found is None:
                raise BusinessEditError(f"找不到这张有效的{native.label_zh}")
            doc, submittable = found
            actions, after = await _plan(erp, native, doc, submittable, db, patch, reason, actor)
            if not actions:
                if preview:
                    key = (native.name, _own_name(native, ref))
                    _PREVIEW.set({**(_PREVIEW.get() or {}), key: _values(native, doc)})
                return
            if not submittable:
                # 原单保存前再核一次它没被别人改过（读单到写入之间）。
                latest = await erp.list(native.doctype, fields=["modified"], filters=[["name", "=", doc["name"]]], live=True)
                if not latest or str(latest[0].get("modified")) != str(doc.get("modified")):
                    raise BusinessEditError(f"{native.label_zh}刚被改过，请重新预览后再改", code="original_stale")
            if native.apply_actions:
                await native.apply_actions(erp, actions, preview=preview)
            else:
                await erp.apply(actions, preview=preview)
            if preview and patch is not None:
                key = (native.name, _own_name(native, ref))
                _PREVIEW.set({**(_PREVIEW.get() or {}), key: _values(native, after)})
        except LedgerError as exc:
            raise BusinessEditError(str(exc) if native.plan_actions else plain_refusal(exc)) from exc
        finally:
            await erp.close()

    return edit


def _owner_replay(native: NativeDocument):
    async def replay(db: Any, ref: Any, patch: dict[str, Any], *, reason: str, actor: str) -> bool:
        """同一份更正已经写进去了（现单就是要的样子）：认作已办，不再作废重开。"""
        erp = ErpClient.from_settings()
        try:
            found = await _document(erp, native, ref)
            if found is None or not patch:
                return False
            doc, submittable = found
            actions, _after = await _plan(erp, native, doc, submittable, db, patch, reason, actor)
            return not actions
        except (BusinessEditError, LedgerError):
            return False
        finally:
            await erp.close()

    return replay


def _resolve_refs(native: NativeDocument):
    async def resolve(db: Any, ref: Any, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        name = _own_name(native, ref)
        if not name:
            return name, values
        erp = ErpClient.from_settings()
        try:
            target = await prior_name_target(erp, native.prior_name_types or (native.doctype,), name)
            name = target[1] if target else name
            for table in native.tables:
                if table not in values:
                    continue
                doctype, parent, doc = native.doctype, name, None
                if native.load_document:
                    doc = await native.load_document(erp, name, doctype=target[0] if target else None)
                    if doc is None:
                        continue
                    doctype, parent = doc["doctype"], doc["name"]
                rows = normalize_native_rows(values[table])
                for index, row in enumerate(rows):
                    current = await prior_line_target(erp, doctype, parent, row[_ROW], doc=doc)
                    if current:
                        rows[index] = {**row, _ROW: current}
                values = {**values, table: rows}
            return name, values
        except LedgerError as exc:
            raise ValueError(str(exc)) from exc
        finally:
            await erp.close()

    amended = with_amendments(resolve, native.amendment_types or (native.doctype,),
                              {table: (_ROW, native.line_identity) for table in native.tables})
    if native.amendment_types:
        return amended

    async def resolve_any(db: Any, ref: Any, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        # 不能提交的单（便笺）没有作废＋修订链，原单号就是现单号，不走修订链翻号。
        erp = ErpClient.from_settings()
        try:
            submittable = await _submittable(erp, native.doctype)
        finally:
            await erp.close()
        return await amended(db, ref, values) if submittable else (_own_name(native, ref), values)

    return resolve_any


def native_document_dataset(native: NativeDocument) -> DatasetSpec:
    if not native.fields and not native.tables or set(native.fields) & set(native.tables) or any(
            kind not in _KINDS for kind in (*native.fields.values(), *(k for c in native.tables.values() for k in c.values()))):
        raise ValueError(f"native_document_invalid:{native.name}")
    if native.amend_row_key and (native.fields or set(native.tables) != {"items"}):
        raise ValueError(f"native_document_amend_items_only:{native.name}")
    if native.allow_void and not native.plan_actions:
        raise ValueError(f"native_document_void_plan_missing:{native.name}")
    key = native.dataset_key or f"native.{native.name}"
    prefix = native.row_prefix or key
    edit = _owner_edit(native)
    columns = "；".join(f"{_label(native, table)}（{'、'.join(_label(native, field) for field in fields)}）"
                       for table, fields in native.tables.items())
    return DatasetSpec(
        key=key, rows=NativeDocumentReader(native, prefix), row_prefix=prefix, ref_rows=True,
        allowed_fields=frozenset((*native.fields, *native.tables)),
        field_kinds=MappingProxyType({**native.fields, **dict.fromkeys(native.tables, "text")}),
        row_field_kinds=native.tables,
        patch_row_fields=MappingProxyType(dict.fromkeys(native.tables, _ROW)),
        field_labels_zh=MappingProxyType({field: _label(native, field) for field in (*native.fields, *native.tables)}),
        label_zh=native.label_zh, write_permissions=tuple(native.write_permissions),
        owner_edit=edit, owner_void=edit if native.allow_void else None, owner_replay=_owner_replay(native),
        resolve_refs=_resolve_refs(native),
        risk_label=native.risk_label or (f"在 ERPNext 原单上改：已提交的{native.label_zh}同一事务原生作废＋修订（新单指回原单，原单留作废痕迹），"
                    "不能提交的单原单保存；下游有效单据挂着等 ERPNext 不收的，照它的原因拦下，账不动。"),
        agent_hint=native.agent_hint if native.amendment_types else " ".join(filter(None, [
            f"行号写 ERPNext {native.doctype} 单号（也可写“{native.doctype}:单号”）。",
            f"明细按原单行号 row 只列要改的行：{columns}。" if columns else "",
            native.agent_hint])),
    )


def native_document_datasets(natives: tuple[NativeDocument, ...]):
    """一个模块登记的几种单据 → (数据集, 子表栏的通用归一)。"""
    specs = tuple(native_document_dataset(native) for native in natives)
    tables = sorted({table for native in natives for table in native.tables})
    return specs, tuple((table, normalize_native_rows) for table in tables)


__all__ = ["native_document_dataset", "native_document_datasets", "normalize_native_rows", "plain_refusal"]
