"""银行转账类收付款满期未补银行流水或转账凭证的通用关注巡检。

为什么（所有者 2026-12-10 拍板，见 owner-decisions 第四节）：
- 群里报已收/已付款或内部会计群发对账表时，系统先暂记正式收付款（清账日期留空），
  避免卡住对账；但为了防记入银行户的暂记收付款长期没落地成真实银行流水或回单，
  对记入银行科目（不含纯现金与已有票号的承兑汇票）的收付款单，从单据日期起满可配置天数
  （默认 90 天；企业可配起算日过滤历史旧单）仍无清账日期、无已提交银行流水关联且无真实银行回单号的，
  自动转入 ERPNext 原生「关注」待办；后期补齐任意一项后，巡检自动关闭关注；若日后撤销对账导致
  单据重新缺证，巡检也会按单据更新时间重新打开提醒。
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from html import escape
import logging
import time
from typing import Any, Mapping
from zoneinfo import ZoneInfo

from backend.config import settings

logger = logging.getLogger(__name__)

BANK_PAYMENT_PROOF_OVERDUE = "bank_payment_proof_overdue"

_PAYMENT_TYPES = ("Receive", "Pay")
_SCOPE_ROLES: dict[str, list[str]] = {
    "sales": ["Sales Manager"],
    "procurement": ["Purchase Manager"],
}
_PAYMENT_FIELDS = [
    "name",
    "docstatus",
    "modified",
    "company",
    "posting_date",
    "payment_type",
    "party_type",
    "party",
    "party_name",
    "paid_amount",
    "received_amount",
    "paid_from_account_currency",
    "paid_to_account_currency",
    "mode_of_payment",
    "paid_from_account_type",
    "paid_to_account_type",
    "clearance_date",
    "reference_no",
]
_PLACEHOLDER_REFERENCE_PREFIXES = (
    "bos:",
    "bizhub:",
    "opening:",
    "msg:",
    "wechat:",
    "mail:",
    "acc-",
    "sales_payments:",
    "procurement_payments:",
    "bank_transactions:",
    "payment_entry:",
)
_BATCH_CHUNK_SIZE = 100
_PREVIEW_MAX_PAGES = 10
_OPTIONAL_DOCTYPE_ERROR_CODES = frozenset({"http_404", "http_403", "does_not_exist", "permission_denied"})
_OPTIONAL_DOCTYPE_EXC_TYPES = frozenset({"DoesNotExistError", "PermissionError"})


class _ThresholdPreviewQueryError(RuntimeError):
    """预演只读查账失败（显式向上汇报，严禁静默当成 0 笔）。"""

    def __init__(self, message: str, *, error_code: str = "erp_error", erp_exc_type: str = "") -> None:
        super().__init__(message)
        self.error_code = error_code
        self.erp_exc_type = erp_exc_type


class _ThresholdPreviewTruncatedError(RuntimeError):
    """预演单次扫描超出有界分页上限，不把部分页当完整候选数。"""


def _roles_for_scope(scope: str) -> list[str]:
    if scope in _SCOPE_ROLES:
        return list(_SCOPE_ROLES[scope])
    role = str(settings.erpnext_owner_role or "").strip()
    return [role] if role else ["System Manager"]


def _is_cash_payment_mode(mode_of_payment: Any) -> bool:
    mode = str(mode_of_payment or "").strip()
    if not mode:
        return False
    return mode.casefold() == "cash" or "现金" in mode


def _is_acceptance_payment_mode(mode_of_payment: Any) -> bool:
    mode = str(mode_of_payment or "").strip()
    if not mode:
        return False
    return "承兑" in mode


def has_real_bank_reference(
    reference_no: Any,
    *,
    invoice_numbers: set[str] | frozenset[str] = frozenset(),
) -> bool:
    """是否为真实银行回单号／转账凭证号（空值、系统占位前缀、或仅填了发票号均不算）。"""

    text = str(reference_no or "").strip()
    if not text:
        return False
    lowered = text.casefold()
    if any(lowered.startswith(prefix) for prefix in _PLACEHOLDER_REFERENCE_PREFIXES):
        return False
    if text in invoice_numbers:
        return False
    return True


def _parse_iso_date(value: Any) -> date | None:
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def is_bank_transfer_payment_candidate(
    row: Mapping[str, Any],
    *,
    today: date,
    threshold_days: int,
    start_date: date | None,
    invoice_numbers: set[str] | frozenset[str] = frozenset(),
) -> tuple[bool, int]:
    """判定单张收付款单是否满足“银行转账满期且未补清账日期/真实银行回单号”条件。"""

    if threshold_days <= 0:
        return False, 0
    if int(row.get("docstatus", 1) or 0) != 1:
        return False, 0
    if str(row.get("payment_type") or "").strip() not in _PAYMENT_TYPES:
        return False, 0
    if (
        str(row.get("paid_from_account_type") or "").strip() != "Bank"
        and str(row.get("paid_to_account_type") or "").strip() != "Bank"
    ):
        return False, 0
    if _is_cash_payment_mode(row.get("mode_of_payment")):
        return False, 0
    posting_date = _parse_iso_date(row.get("posting_date"))
    if posting_date is None:
        return False, 0
    if start_date is not None and posting_date < start_date:
        return False, 0
    age_days = (today - posting_date).days
    if age_days < threshold_days:
        return False, age_days
    if str(row.get("clearance_date") or "").strip():
        return False, age_days
    # 已有真实票号的承兑汇票与已有真实银行回单号的银行转账都已有凭证；
    # 承兑汇票若没填票号（或仅填内部占位/发票号），仍按缺凭证提醒（owner-decisions 第四节）。
    if has_real_bank_reference(row.get("reference_no"), invoice_numbers=invoice_numbers):
        return False, age_days
    if _is_acceptance_payment_mode(row.get("mode_of_payment")):
        # 无票号承兑汇票记入银行户时同样提醒补齐票号或流水。
        return True, age_days
    return True, age_days


def payment_attention_scope(row: Mapping[str, Any]) -> str:
    return "sales" if str(row.get("payment_type") or "").strip() == "Receive" else "procurement"


def payment_attention_key(row: Mapping[str, Any]) -> str:
    name = str(row.get("name") or "").strip()
    return f"{payment_attention_scope(row)}:{BANK_PAYMENT_PROOF_OVERDUE}:{name}"


def _format_amount(row: Mapping[str, Any], *, is_receive: bool) -> str:
    raw = row.get("received_amount") if is_receive else row.get("paid_amount")
    currency = (
        row.get("paid_to_account_currency") if is_receive else row.get("paid_from_account_currency")
    )
    if raw in (None, "", 0, 0.0):
        raw = row.get("paid_amount") if is_receive else row.get("received_amount")
        currency = (
            row.get("paid_from_account_currency")
            if is_receive
            else row.get("paid_to_account_currency")
        )
    try:
        value = Decimal(str(raw or "0"))
    except InvalidOperation:
        value = Decimal("0")
    unit = str(currency or "").strip().upper()
    suffix = "元" if not unit or unit == "CNY" else unit
    return f"{value:,.2f} {suffix}"


def format_payment_attention_item(
    row: Mapping[str, Any],
    *,
    age_days: int,
    threshold_days: int,
) -> dict[str, Any]:
    """拼装原生 ToDo 关注条目（全大白话中文，不露内部字段名）。"""

    is_receive = str(row.get("payment_type") or "").strip() == "Receive"
    direction = "收款" if is_receive else "付款"
    party = str(row.get("party_name") or row.get("party") or "往来方").strip()
    amount_text = _format_amount(row, is_receive=is_receive)
    posting_date = str(row.get("posting_date") or "").strip()[:10]
    name = str(row.get("name") or "").strip()
    subject = f"{party} {direction} {amount_text}"
    reason = (
        f"{posting_date} 记入银行户的{direction} {amount_text}，已满 {age_days} 天"
        f"（满 {threshold_days} 天转关注）仍未补银行流水、清账日期或有效转账凭证，"
        "请核对银行流水并补齐后自动关闭。"
    )
    lines = (
        ("对象", subject),
        ("原因", reason),
        ("业务时间", posting_date),
    )
    description = "<br>".join(
        f"{escape(label)}：{escape(value)}" for label, value in lines if value
    )
    return {
        "key": payment_attention_key(row),
        "description": description,
        "reference_doctype": "Payment Entry",
        "reference_name": name,
    }


async def _matching_invoice_numbers(erp: Any, refs: list[str]) -> set[str]:
    """把填成增值税发票号／采购发票号的参考号识别出来，不误判成真实银行回单号。"""

    unique_refs = sorted({ref for ref in refs if ref})
    if not unique_refs:
        return set()
    matched: set[str] = set()
    for start in range(0, len(unique_refs), _BATCH_CHUNK_SIZE):
        chunk = unique_refs[start : start + _BATCH_CHUNK_SIZE]
        for doctype, field in (("VAT Invoice", "invoice_no"), ("Purchase Invoice", "bill_no")):
            try:
                rows = await erp.list(
                    doctype,
                    fields=[field],
                    filters=[[field, "in", chunk]],
                    live=True,
                )
            except Exception as exc:  # noqa: BLE001 - 站点未装自定义税票单据时跳过
                logger.debug("invoice number lookup skipped for %s: %s", doctype, type(exc).__name__)
                continue
            for row in rows:
                value = str(row.get(field) or "").strip()
                if value:
                    matched.add(value)
    return matched


async def _linked_bank_transaction_payments(erp: Any, payment_names: list[str]) -> set[str]:
    linked: set[str] = set()
    for start in range(0, len(payment_names), _BATCH_CHUNK_SIZE):
        chunk = payment_names[start : start + _BATCH_CHUNK_SIZE]
        rows = await erp.list(
            "Bank Transaction",
            fields=["name", "`tabBank Transaction Payments`.payment_entry as payment_entry"],
            filters=[
                ["docstatus", "=", 1],
                ["Bank Transaction Payments", "payment_document", "=", "Payment Entry"],
                ["Bank Transaction Payments", "payment_entry", "in", chunk],
            ],
            live=True,
        )
        for row in rows:
            entry = str(row.get("payment_entry") or "").strip()
            if entry:
                linked.add(entry)
    return linked


async def _filter_open_todos_for_company(
    erp: Any,
    open_rows: list[Mapping[str, Any]],
    *,
    company: str,
) -> dict[str, set[str]]:
    """按公司隔离待办关闭范围：多公司站点下，巡检甲公司绝不误关乙公司的开着待办。"""

    open_keys_by_scope: dict[str, set[str]] = {"sales": set(), "procurement": set()}
    if not open_rows:
        return open_keys_by_scope

    company_by_payment: dict[str, str] = {}
    if company:
        pe_names = sorted(
            {
                str(row.get("reference_name") or "").strip()
                for row in open_rows
                if str(row.get("reference_name") or "").strip()
            }
        )
        for start in range(0, len(pe_names), _BATCH_CHUNK_SIZE):
            chunk = pe_names[start : start + _BATCH_CHUNK_SIZE]
            pe_rows = await erp.list(
                "Payment Entry",
                fields=["name", "company"],
                filters=[["name", "in", chunk]],
                live=True,
            )
            for pe in pe_rows:
                pe_name = str(pe.get("name") or "").strip()
                if pe_name:
                    company_by_payment[pe_name] = str(pe.get("company") or "").strip()

    for row in open_rows:
        todo_key = str(row.get("bizhub_todo_key") or "").strip()
        scope = todo_key.partition(":")[0]
        if scope not in open_keys_by_scope:
            continue
        if company:
            ref_name = str(row.get("reference_name") or "").strip() or todo_key.split(":", 2)[-1]
            pe_company = company_by_payment.get(ref_name)
            # 只有查到单据确实属于另一家公司时跳过；属于本公司或单据已不存在的照常纳入本轮同步。
            if pe_company and pe_company != company:
                continue
        open_keys_by_scope[scope].add(todo_key)
    return open_keys_by_scope


def OWNER_THRESHOLD_DEFAULTS() -> dict[str, dict[str, Any]]:
    """通用财务凭证巡检默认阈值（登记进平台 ``owner_thresholds`` 数据集，覆盖值存 ERPNext 私有便笺）。"""
    default_days = int(settings.bank_payment_proof_attention_days or 90)
    return {
        "bank_payment_proof_attention_days": {
            "value": default_days,
            "unit": "days",
            "note": "银行转账收付款满期未补回单转关注的宽限天数",
            "source": "finance_evidence/bank_payment_proof_attention.py",
        },
    }


def _resolved_bank_payment_proof_attention_days() -> int:
    """优先读取 ``owner_thresholds`` 覆盖值，无覆盖或冷启动时回退站点配置默认值。"""
    fallback = int(settings.bank_payment_proof_attention_days or 0)
    try:
        from backend.modules.platform.agent_runtime.public import owner_threshold

        value = owner_threshold("finance_evidence", "bank_payment_proof_attention_days")
        return max(0, int(value))
    except Exception:
        return fallback


async def sync_bank_payment_proof_attention_todos(
    db: Any,
    *,
    module: str | None = None,
    record_type: str | None = None,
    erp: Any = None,
    today: date | None = None,
) -> dict[str, int]:
    """巡检并同步银行转账满期未补凭证的「关注」待办：超期未补自动开，补齐后自动关。"""

    from backend.kernel.runtime.public import is_preview_only
    from backend.modules.platform.operations.public import ErpClient, LedgerError, LedgerUnavailable

    _ = (db, record_type)
    if module not in (None, "finance_evidence", "sales", "procurement") or is_preview_only():
        return {}
    if erp is None and not settings.erpnext_base_url:
        return {}

    threshold_days = _resolved_bank_payment_proof_attention_days()
    raw_start = str(settings.bank_payment_proof_attention_start_date or "").strip()
    start_date: date | None = None
    if raw_start:
        start_date = _parse_iso_date(raw_start)
        if start_date is None:
            logger.warning("invalid bank_payment_proof_attention_start_date: %r", raw_start)
            return {}
    current_day = today or datetime.now(ZoneInfo(settings.business_timezone)).date()
    company = str(settings.erpnext_company or "").strip()

    owned_client = erp is None
    client = erp if erp is not None else ErpClient.from_settings()
    try:
        open_rows = await client.list(
            "ToDo",
            fields=["name", "bizhub_todo_key", "reference_name"],
            filters=[["status", "=", "Open"]],
            or_filters=[
                ["bizhub_todo_key", "like", f"sales:{BANK_PAYMENT_PROOF_OVERDUE}:%"],
                ["bizhub_todo_key", "like", f"procurement:{BANK_PAYMENT_PROOF_OVERDUE}:%"],
            ],
            live=True,
        )
        open_keys_by_scope = await _filter_open_todos_for_company(
            client, open_rows, company=company
        )

        desired_by_scope: dict[str, dict[str, dict[str, Any]]] = {"sales": {}, "procurement": {}}
        reopen_after_by_scope: dict[str, dict[str, str]] = {"sales": {}, "procurement": {}}
        if threshold_days > 0:
            due_before = current_day - timedelta(days=threshold_days)
            if start_date is None or due_before >= start_date:
                filters: list[list[Any]] = [
                    ["docstatus", "=", 1],
                    ["payment_type", "in", list(_PAYMENT_TYPES)],
                    ["posting_date", "<=", due_before.isoformat()],
                    ["clearance_date", "is", "not set"],
                ]
                if start_date is not None:
                    filters.append(["posting_date", ">=", start_date.isoformat()])
                if company:
                    filters.append(["company", "=", company])
                payment_rows = await client.list(
                    "Payment Entry",
                    fields=list(_PAYMENT_FIELDS),
                    filters=filters,
                    or_filters=[
                        ["paid_from_account_type", "=", "Bank"],
                        ["paid_to_account_type", "=", "Bank"],
                    ],
                    order_by="posting_date asc, name asc",
                    live=True,
                )
                # 先核对非占位参考号是否实际上只是发票号（发票号不是银行转账回单号）。
                non_placeholder_refs = [
                    str(row.get("reference_no") or "").strip()
                    for row in payment_rows
                    if has_real_bank_reference(row.get("reference_no"))
                ]
                invoice_numbers = await _matching_invoice_numbers(client, non_placeholder_refs)

                candidates: list[tuple[Mapping[str, Any], int]] = []
                for row in payment_rows:
                    matched, age_days = is_bank_transfer_payment_candidate(
                        row,
                        today=current_day,
                        threshold_days=threshold_days,
                        start_date=start_date,
                        invoice_numbers=invoice_numbers,
                    )
                    if matched and str(row.get("name") or "").strip():
                        candidates.append((row, age_days))
                linked = (
                    await _linked_bank_transaction_payments(
                        client,
                        [str(row["name"]).strip() for row, _ in candidates],
                    )
                    if candidates
                    else set()
                )
                for row, age_days in candidates:
                    if str(row["name"]).strip() in linked:
                        continue
                    scope = payment_attention_scope(row)
                    item = format_payment_attention_item(
                        row,
                        age_days=age_days,
                        threshold_days=threshold_days,
                    )
                    desired_by_scope[scope][item["key"]] = item
                    modified_text = str(row.get("modified") or "").strip()
                    if modified_text and _parse_iso_date(modified_text) is not None:
                        reopen_after_by_scope[scope][item["key"]] = modified_text

        actions: list[dict[str, Any]] = []
        for scope in ("sales", "procurement"):
            sync_keys = sorted(open_keys_by_scope[scope] | set(desired_by_scope[scope]))
            if not sync_keys:
                continue
            actions.append(
                {
                    "op": "sync_todos",
                    "scope": scope,
                    "key_prefix": f"{scope}:{BANK_PAYMENT_PROOF_OVERDUE}:",
                    "roles": _roles_for_scope(scope),
                    "keys": sync_keys,
                    "items": [
                        desired_by_scope[scope][key]
                        for key in sync_keys
                        if key in desired_by_scope[scope]
                    ],
                    "reopen_closed": False,
                    "reopen_after": reopen_after_by_scope[scope],
                }
            )
        if actions:
            await client.apply(actions)
        return {scope: len(items) for scope, items in desired_by_scope.items()}
    except (LedgerError, LedgerUnavailable) as exc:
        logger.warning("bank payment proof attention sync failed: %s", type(exc).__name__)
        return {}
    finally:
        if owned_client:
            await client.close()


def _extract_read_list_rows(res: Any, *, label: str) -> tuple[list[dict[str, Any]], bool]:
    """统一读取官方只读工具 ``erp_list_documents`` 回包（优先 ``rows``，兼容 ``documents``），出错或结构异常直接抛错不吞 0。"""

    if not isinstance(res, Mapping):
        raise _ThresholdPreviewQueryError(f"{label} 查询返回非字典结构", error_code="invalid_response_shape")
    if res.get("status") == "error":
        raise _ThresholdPreviewQueryError(
            str(res.get("message") or f"{label} 查询失败"),
            error_code=str(res.get("error_code") or "erp_error"),
            erp_exc_type=str(res.get("erp_exc_type") or ""),
        )
    if "rows" in res and isinstance(res.get("rows"), list):
        raw_rows = res["rows"]
    elif "documents" in res and isinstance(res.get("documents"), list):
        raw_rows = res["documents"]
    else:
        raise _ThresholdPreviewQueryError(f"{label} 返回缺少列表字段 rows", error_code="invalid_response_shape")
    if not all(isinstance(row, Mapping) for row in raw_rows):
        raise _ThresholdPreviewQueryError(f"{label} 返回列表包含非记录元素", error_code="invalid_response_shape")
    summary = res.get("summary") if isinstance(res.get("summary"), Mapping) else {}
    has_more = bool(
        res.get("truncated")
        or res.get("has_next_page")
        or summary.get("truncated")
        or summary.get("has_next_page")
    )
    return [dict(row) for row in raw_rows], has_more


async def _list_all_pages_via_read_fn(
    read_fn: Any,
    *,
    doctype: str,
    fields: list[str],
    filters: list[list[Any]],
    order_by: str,
    label: str,
    max_pages: int = _PREVIEW_MAX_PAGES,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    start = 0
    for _ in range(max_pages):
        res = await read_fn(
            "erp_list_documents",
            {
                "doctype": doctype,
                "fields": fields,
                "filters": filters,
                "order_by": order_by,
                "start": start,
                "limit": _BATCH_CHUNK_SIZE,
            },
        )
        page_rows, has_more = _extract_read_list_rows(res, label=label)
        collected.extend(page_rows)
        if not has_more:
            return collected
        if not page_rows:
            raise _ThresholdPreviewQueryError(f"{label} 分页返回空页但仍标记未结束", error_code="invalid_pagination")
        start += len(page_rows)
    raise _ThresholdPreviewTruncatedError(f"{label} 超过单次预演有界扫描上限（已读 {len(collected)} 行仍有后续页）")


async def _matching_invoice_numbers_via_read_fn(read_fn: Any, refs: list[str]) -> set[str]:
    """与正式巡检 ``_matching_invoice_numbers`` 同源：排除仅填发票号的伪银行回单号。"""

    unique_refs = sorted({ref for ref in refs if ref})
    if not unique_refs:
        return set()
    matched: set[str] = set()
    for start in range(0, len(unique_refs), _BATCH_CHUNK_SIZE):
        chunk = unique_refs[start : start + _BATCH_CHUNK_SIZE]
        for doctype, field in (("VAT Invoice", "invoice_no"), ("Purchase Invoice", "bill_no")):
            try:
                rows = await _list_all_pages_via_read_fn(
                    read_fn,
                    doctype=doctype,
                    fields=[field],
                    filters=[[field, "in", chunk]],
                    order_by="name asc",
                    label=doctype,
                )
            except _ThresholdPreviewQueryError as exc:
                # 通用空站可能未安装自定义 VAT Invoice 单据，仅对明确缺表/无权跳过；超时/服务端报错照实向上抛出。
                if exc.error_code in _OPTIONAL_DOCTYPE_ERROR_CODES or exc.erp_exc_type in _OPTIONAL_DOCTYPE_EXC_TYPES:
                    logger.debug("threshold preview invoice lookup skipped for %s: %s", doctype, exc.error_code)
                    continue
                raise
            for row in rows:
                value = str(row.get(field) or "").strip()
                if value:
                    matched.add(value)
    return matched


async def _linked_bank_transaction_payments_via_read_fn(read_fn: Any, payment_names: list[str]) -> set[str]:
    """与正式巡检 ``_linked_bank_transaction_payments`` 同源：排除已挂已提交银行流水的收付款单。"""

    linked: set[str] = set()
    for start in range(0, len(payment_names), _BATCH_CHUNK_SIZE):
        chunk = payment_names[start : start + _BATCH_CHUNK_SIZE]
        rows = await _list_all_pages_via_read_fn(
            read_fn,
            doctype="Bank Transaction",
            fields=["name", "`tabBank Transaction Payments`.payment_entry as payment_entry"],
            filters=[
                ["docstatus", "=", 1],
                ["Bank Transaction Payments", "payment_document", "=", "Payment Entry"],
                ["Bank Transaction Payments", "payment_entry", "in", chunk],
            ],
            order_by="name asc",
            label="Bank Transaction",
        )
        for row in rows:
            entry = str(row.get("payment_entry") or "").strip()
            if entry:
                linked.add(entry)
    return linked


def _sample_amount_value(row: Mapping[str, Any]) -> Any:
    is_receive = str(row.get("payment_type") or "").strip() == "Receive"
    primary = row.get("received_amount") if is_receive else row.get("paid_amount")
    if primary not in (None, "", 0, 0.0):
        return primary
    return row.get("paid_amount") if is_receive else row.get("received_amount")


async def preview_bank_payment_proof_threshold_impact(
    *,
    current_value: Decimal,
    new_value: Decimal,
    base_result: Mapping[str, Any],
    read_fn: Any,
    today: Any = None,
    window_days: int = 120,
    sample_limit: int = 5,
    timeout_seconds: float = 8.0,
) -> dict[str, Any]:
    """银行回单关注天数阈值的有界只读历史预演（与 ``sync_bank_payment_proof_attention_todos`` 100% 同源口径）。

    为什么（#4190）：旧预演在平台层另写了一套粗筛查询，漏掉站点起算日裁剪、现金方式、有效回单号、
    发票号伪回单与已挂银行流水排除，还把查账失败吞成 0 笔。这里直接复用正式巡检的唯一筛选函数
    ``is_bank_transfer_payment_candidate`` 与银行流水排除规则，仅做只读有界查询，查账失败或超限
    明确降级汇报、绝不伪报 0 笔。
    """

    if new_value < 0 or new_value != new_value.to_integral_value():
        return {"status": "rejected", "reason": "invalid_value", "hint": "天数阈值必须为非负整数"}

    cur_days = max(0, int(current_value))
    new_days = max(0, int(new_value))
    current_day: date = today if isinstance(today, date) else datetime.now(ZoneInfo(settings.business_timezone)).date()
    window_floor = current_day - timedelta(days=window_days)

    # 90 -> 60（收紧）：原本不超期但新阈值下超期的区间是 (today - 90d, today - 60d]；
    # 60 -> 90（放宽）：原本超期但新阈值下不再超期的区间是 (today - 90d, today - 60d]；
    # 0 表示关闭巡检：0 -> N 影响 <= today - N；N -> 0 影响 <= today - N。
    if cur_days == 0:
        direction = "increase"
        unbounded_start: date | None = None
        range_end = current_day - timedelta(days=new_days)
        window_start_raw = window_floor
    elif new_days == 0:
        direction = "decrease"
        unbounded_start = None
        range_end = current_day - timedelta(days=cur_days)
        window_start_raw = window_floor
    elif new_days < cur_days:
        direction = "increase"
        unbounded_start = current_day - timedelta(days=cur_days) + timedelta(days=1)
        range_end = current_day - timedelta(days=new_days)
        window_start_raw = max(window_floor, unbounded_start)
    else:
        direction = "decrease"
        unbounded_start = current_day - timedelta(days=new_days) + timedelta(days=1)
        range_end = current_day - timedelta(days=cur_days)
        window_start_raw = max(window_floor, unbounded_start)

    raw_start = str(settings.bank_payment_proof_attention_start_date or "").strip()
    start_date: date | None = None
    if raw_start:
        start_date = _parse_iso_date(raw_start)
        if start_date is None:
            return {
                **base_result,
                "status": "degraded_error",
                "degraded": True,
                "error_code": "invalid_start_date",
                "error": f"站点配置的银行回单巡检起算日格式非法：{raw_start}",
                "elapsed_ms": 0,
                "delta_direction": direction,
                "affected_count": None,
                "samples": [],
                "window_start": window_start_raw.isoformat(),
                "window_end": range_end.isoformat(),
                "start_date_note": "",
                "impact_summary": (
                    f"预演查询失败，未算出银行回单阈值调整（{cur_days} 天 → {new_days} 天）的候选变化笔数"
                    f"（站点起算日配置「{raw_start}」格式非法）；请勿按 0 笔判断。"
                ),
            }

    effective_start = max(window_start_raw, start_date) if start_date is not None else window_start_raw
    clipped_by_window = (
        (unbounded_start is None or unbounded_start < window_floor)
        and (start_date is None or start_date < window_floor)
    )

    if start_date is not None and range_end < start_date:
        start_date_note = (
            f"本站当前配置了银行回单巡检起算日 {start_date.isoformat()}，"
            f"本次变动区间（{window_start_raw.isoformat()} 至 {range_end.isoformat()}）全部早于起算日，不会产生候选变化。"
        )
        verb = "预计新增关注候选" if direction == "increase" else "预计减少关注候选"
        return {
            **base_result,
            "status": "ok",
            "degraded": False,
            "elapsed_ms": 0,
            "delta_direction": direction,
            "affected_count": 0,
            "samples": [],
            "window_start": window_start_raw.isoformat(),
            "window_end": range_end.isoformat(),
            "start_date_note": start_date_note,
            "impact_summary": (
                f"银行转账未补回单转关注天数从 {cur_days} 天改为 {new_days} 天：{verb} 0 笔。{start_date_note}"
            ),
        }

    if window_start_raw > range_end:
        return {
            **base_result,
            "status": "degraded_out_of_window",
            "degraded": True,
            "elapsed_ms": 0,
            "delta_direction": direction,
            "affected_count": None,
            "samples": [],
            "window_start": window_start_raw.isoformat(),
            "window_end": range_end.isoformat(),
            "start_date_note": "",
            "impact_summary": (
                f"银行转账未补回单转关注天数从 {cur_days} 天改为 {new_days} 天："
                f"变动区间已全部超出近 {window_days} 天有界预演窗口，未算出完整候选变化笔数，请勿按 0 笔判断。"
            ),
        }

    start_date_note = (
        f"已按本站银行回单巡检起算日 {start_date.isoformat()} 排除起算日前的老单"
        f"（有效统计区间 {effective_start.isoformat()} 至 {range_end.isoformat()}）。"
        if start_date is not None and window_start_raw < start_date
        else ""
    )

    company = str(settings.erpnext_company or "").strip()

    async def _run_bounded_query() -> tuple[int, list[dict[str, Any]]]:
        common_filters: list[list[Any]] = [
            ["docstatus", "=", 1],
            ["payment_type", "in", list(_PAYMENT_TYPES)],
            ["posting_date", ">=", effective_start.isoformat()],
            ["posting_date", "<=", range_end.isoformat()],
            ["clearance_date", "is", "not set"],
        ]
        if company:
            common_filters.append(["company", "=", company])

        from_rows, to_rows = await asyncio.gather(
            _list_all_pages_via_read_fn(
                read_fn,
                doctype="Payment Entry",
                fields=list(_PAYMENT_FIELDS),
                filters=[*common_filters, ["paid_from_account_type", "=", "Bank"]],
                order_by="posting_date desc, name desc",
                label="Payment Entry(paid_from=Bank)",
            ),
            _list_all_pages_via_read_fn(
                read_fn,
                doctype="Payment Entry",
                fields=list(_PAYMENT_FIELDS),
                filters=[*common_filters, ["paid_to_account_type", "=", "Bank"]],
                order_by="posting_date desc, name desc",
                label="Payment Entry(paid_to=Bank)",
            ),
        )

        by_name: dict[str, dict[str, Any]] = {}
        for row in (*from_rows, *to_rows):
            name = str(row.get("name") or "").strip()
            if name and name not in by_name:
                by_name[name] = row
        payment_rows = list(by_name.values())
        if not payment_rows:
            return 0, []

        non_placeholder_refs = [
            str(row.get("reference_no") or "").strip()
            for row in payment_rows
            if has_real_bank_reference(row.get("reference_no"))
        ]
        invoice_numbers = await _matching_invoice_numbers_via_read_fn(read_fn, non_placeholder_refs)

        pre_bank_candidates: list[dict[str, Any]] = []
        for row in payment_rows:
            old_hit, _ = is_bank_transfer_payment_candidate(
                row,
                today=current_day,
                threshold_days=cur_days,
                start_date=start_date,
                invoice_numbers=invoice_numbers,
            )
            new_hit, _ = is_bank_transfer_payment_candidate(
                row,
                today=current_day,
                threshold_days=new_days,
                start_date=start_date,
                invoice_numbers=invoice_numbers,
            )
            changed = (not old_hit and new_hit) if direction == "increase" else (old_hit and not new_hit)
            if changed:
                pre_bank_candidates.append(row)

        if not pre_bank_candidates:
            return 0, []

        linked_names = await _linked_bank_transaction_payments_via_read_fn(
            read_fn,
            [str(row["name"]).strip() for row in pre_bank_candidates],
        )
        final_candidates = [
            row for row in pre_bank_candidates if str(row["name"]).strip() not in linked_names
        ]
        final_candidates.sort(
            key=lambda item: (str(item.get("posting_date") or ""), str(item.get("name") or "")),
            reverse=True,
        )
        formatted_samples = [
            {
                "单号": str(item.get("name") or ""),
                "过账日期": str(item.get("posting_date") or ""),
                "收付方向": "收款" if item.get("payment_type") == "Receive" else "付款",
                "往来方": str(item.get("party_name") or item.get("party") or ""),
                "金额": _sample_amount_value(item),
                "流水号": str(item.get("reference_no") or "未填"),
            }
            for item in final_candidates[:sample_limit]
        ]
        return len(final_candidates), formatted_samples

    started = time.monotonic()
    try:
        total, samples = await asyncio.wait_for(_run_bounded_query(), timeout=timeout_seconds)
    except asyncio.TimeoutError:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            **base_result,
            "status": "degraded_timeout",
            "degraded": True,
            "timed_out": True,
            "elapsed_ms": elapsed_ms,
            "delta_direction": direction,
            "affected_count": None,
            "samples": [],
            "window_start": effective_start.isoformat(),
            "window_end": range_end.isoformat(),
            "start_date_note": start_date_note,
            "impact_summary": (
                f"预演查询在 {int(timeout_seconds)} 秒硬超时内未完成，未算出银行回单阈值调整"
                f"（{cur_days} 天 → {new_days} 天）的候选变化笔数；请勿按 0 笔判断。"
            ),
        }
    except _ThresholdPreviewTruncatedError as exc:
        elapsed_ms = int((time.monotonic() - started) * 1000)
        return {
            **base_result,
            "status": "degraded_truncated",
            "degraded": True,
            "truncated": True,
            "elapsed_ms": elapsed_ms,
            "delta_direction": direction,
            "affected_count": None,
            "samples": [],
            "window_start": effective_start.isoformat(),
            "window_end": range_end.isoformat(),
            "start_date_note": start_date_note,
            "error": str(exc),
            "impact_summary": (
                f"预演扫描超过单次有界上限，未算出银行回单阈值调整（{cur_days} 天 → {new_days} 天）的完整候选变化笔数"
                f"（{exc}）；请勿按 0 笔判断。"
            ),
        }
    except Exception as exc:  # noqa: BLE001 - 查账错误严禁静默吞成 0 笔
        elapsed_ms = int((time.monotonic() - started) * 1000)
        err_code = exc.error_code if isinstance(exc, _ThresholdPreviewQueryError) else type(exc).__name__
        err_msg = str(exc) or type(exc).__name__
        return {
            **base_result,
            "status": "degraded_error",
            "degraded": True,
            "error_code": err_code,
            "error": err_msg,
            "elapsed_ms": elapsed_ms,
            "delta_direction": direction,
            "affected_count": None,
            "samples": [],
            "window_start": effective_start.isoformat(),
            "window_end": range_end.isoformat(),
            "start_date_note": start_date_note,
            "impact_summary": (
                f"预演查询失败，未算出银行回单阈值调整（{cur_days} 天 → {new_days} 天）的候选变化笔数"
                f"（原因：{err_msg}）；请勿按 0 笔判断，稍后重试或直接查账核对。"
            ),
        }

    elapsed_ms = int((time.monotonic() - started) * 1000)
    verb = "预计新增关注候选" if direction == "increase" else "预计减少关注候选"
    window_phrase = (
        f"近 {window_days} 天窗口内（{effective_start.isoformat()} 至 {range_end.isoformat()}，更早历史未计入）"
        if clipped_by_window
        else f"区间 {effective_start.isoformat()} 至 {range_end.isoformat()}"
    )
    summary = (
        f"银行转账未补回单转关注天数从 {cur_days} 天改为 {new_days} 天："
        f"按正式巡检口径统计{window_phrase}，{verb} {total} 笔"
        + (f"（已抽前 {len(samples)} 条真单样例）。" if samples else "。")
        + "已排除起算日前单据、现金方式、已有有效回单号及已关联银行流水；未扣减已开或人工关闭的待办。"
    )
    if start_date_note:
        summary += f" {start_date_note}"
    return {
        **base_result,
        "status": "ok",
        "degraded": False,
        "elapsed_ms": elapsed_ms,
        "delta_direction": direction,
        "affected_count": total,
        "samples": samples,
        "window_start": effective_start.isoformat(),
        "window_end": range_end.isoformat(),
        "start_date_note": start_date_note,
        "clipped_by_window": clipped_by_window,
        "impact_summary": summary,
    }


THRESHOLD_IMPACT_PREVIEWERS: dict[str, Any] = {
    "bank_payment_proof_attention_days": preview_bank_payment_proof_threshold_impact,
}


__all__ = [
    "BANK_PAYMENT_PROOF_OVERDUE",
    "OWNER_THRESHOLD_DEFAULTS",
    "THRESHOLD_IMPACT_PREVIEWERS",
    "format_payment_attention_item",
    "has_real_bank_reference",
    "is_bank_transfer_payment_candidate",
    "payment_attention_key",
    "payment_attention_scope",
    "preview_bank_payment_proof_threshold_impact",
    "sync_bank_payment_proof_attention_todos",
]
