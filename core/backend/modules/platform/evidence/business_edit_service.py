"""Generic audited edit service for visible business pages.

平台只管权限、预览、确认和审计展示；行的读取、更正和回读都交数据集登记的负责方：
行与字段投影由登记的 ``rows``（模型留在 Owner）读出，保存交 ``owner_edit``（作废 ``owner_void``、
补记 ``owner_create``）。没有负责方的行阻断，平台不直接改正式行；老库单据内核的行不再从这里改
（2026-11-26 起 ERPNext 是正式账，这类单在 ERPNext 原单上作废后修订）。
覆盖表只留审计（读侧不再叠加）。编辑人和原因必填（D6，不需二审）。
"""

from __future__ import annotations

import hashlib
from contextlib import asynccontextmanager
import json
import logging
import re
import sys
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, DecimalException, InvalidOperation
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Mapping

from sqlalchemy import false, func, or_, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.schemas.source_trace import (
    BusinessEditApplyOut,
    BusinessEditImpactOut,
    BusinessEditMetaOut,
    BusinessEditPreviewOut,
)
from backend.timeutils import utc_now
from backend.modules.platform.evidence.business_edit_linkage_adapters import (
    BusinessEditLinkageContext,
    get_business_edit_linkage_adapter,
)

from backend.kernel.runtime.public import DecimalSpec, NumericRangeError, canonical_decimal_text, finite_decimal, quantize_decimal

logger = logging.getLogger(__name__)

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


@dataclass(frozen=True)
class DerivedAmount:
    """一条"算出来的数跟着变"规则：``target = 各 factor 的乘积``（按 quantum 四舍五入）。

    补丁改了任一 factor、且用户没有直接给 target 时：旧 target 恰等于旧 factors 乘积
    （说明是算出来的）才把新 target 并进补丁；不等（单独定价）只提示不跟改。
    ``applies`` 按原行判断该规则是否适用（如按销售类型排除）。
    """

    target: str
    factors: tuple[str, ...]
    applies: Callable[[Mapping[str, Any]], bool] | None = None
    quantum: Decimal = Decimal("0.01")
    factor_normalizers: Mapping[str, Callable[[Any], Any]] = MappingProxyType({})
    numeric_spec: DecimalSpec | None = None


@dataclass(frozen=True)
class DatasetSpec:
    key: str
    # 这类行的只读投影（``EditRowReader``，模型留在登记它的 Owner）：平台只拿表名和字段值。
    rows: Any
    row_prefix: str
    allowed_fields: frozenset[str]
    risk_label: str
    required_fields: frozenset[str] = frozenset()
    allow_manual_create: bool = False
    requires_content_digest: bool = False
    # 数据集与补丁字段的展示名（最近人工修改用，由提供方模块登记）。
    label_zh: str = ""
    field_labels_zh: Mapping[str, str] = MappingProxyType({})
    # "算出来的数跟着变"规则：派生 target 只由这里并入补丁，页面补丁直接带仍按 allowed_fields 拦。
    derived_amounts: tuple[DerivedAmount, ...] = ()
    # 由业务提供方复用正式 Owner/record 字段声明；每个可编辑字段须明确声明（含 text），缺声明时阻断。
    field_kinds: Mapping[str, str] = MappingProxyType({})
    # 逐行补丁：值是“原单行号 → 新值”的映射，原值比较和回读只核对这次指定的行。
    patch_mapping_fields: frozenset[str] = frozenset()
    # 逐行补丁的另一种写法：值是“只列要改的那几行”的行清单，{栏: 每行里指行号的键}；回读只核对列了的行、列了的栏。
    patch_row_fields: Mapping[str, str] = MappingProxyType({})
    # 不是单据的正式数据（如主数据）：保存交给它的 Owner 更正，Owner 自己写改前改后留痕，
    # 不原地覆写正式行：``async (db, row_id, patch, *, reason, actor)``。
    owner_edit: Callable[..., Awaitable[BusinessEditImpactOut | None]] | None = None
    # 交给 Owner 更正的数据要作废时，同样交给它自己作废并留痕：``async (db, row_id, *, reason, actor)``；
    # None 表示这类数据的负责方还不支持作废，预览阶段就拦住。
    owner_void: Callable[..., Awaitable[None]] | None = None
    # 外部逐步保存的负责方可证明同一份请求已生效，供原值检查识别重交。
    owner_replay: Callable[..., Awaitable[bool]] | None = None
    # 负责方保留作废行但从可编辑行里隐藏时，用正式行状态区分作废和不存在。
    row_is_voided: Callable[..., Awaitable[bool]] | None = None
    # 所有者口述、没有来源消息的一笔新业务（如没在群里发的现金收款）：交 Owner 走页面录入的同一入口新建，
    # 按 ``allowed_fields`` / ``field_kinds`` / ``required_fields`` 核对，返回新行号：
    # ``async (db, values, *, reason, actor) -> int``。只登记它、不登记更正的数据集不能改已有行。
    owner_create: Callable[..., Awaitable[int]] | None = None
    # “换一张票”这类：原地改不了（比如票号、票面金额），由负责方作废旧的、按新值重录一张，一个事务里办完：
    # ``async (db, row_id, values, *, reason, actor, evidence_message_ids) -> 新行的行号（数据集的 row id）``；``replace_fields`` 是能换的字段和类型。
    owner_replace: Callable[..., Awaitable[str]] | None = None
    replace_fields: Mapping[str, str] = MappingProxyType({})
    # 页面编辑这个数据集要有的写权限（登记在数据集上，入口按它校验，不另抄一份）。
    write_permissions: tuple[str, ...] = ()
    # 不让改的列 → 人话原因（登记方声明的例外，如已开票金额要先冲销）。
    field_exceptions: Mapping[str, str] = MappingProxyType({})
    # 给总监 Agent 出改记录确认卡时附在数据集名后的一句用法（如合并怎么填），工具说明从这里生成。
    agent_hint: str = ""
    # 交 ``owner_create`` 新建时能填的列；空表示按 ``allowed_fields``。
    create_fields: frozenset[str] = frozenset()
    # 新建时必须给的（负责方为这种行声明的 ``create_required``），清单如实显示。
    create_required_fields: frozenset[str] = frozenset()
    # 行号是通用单据行引用（字符串，如记在外部账本里的单据行），不是表里的整数行号；这类数据集只走
    # ``owner_edit``／``owner_void``／``owner_create``。
    ref_rows: bool = False
    # 调用方只拿得到外部账本的号时（如页面上的 ERPNext 收款单号、客户名）：由登记它的负责方把行号和字段值
    # 按来源对回自己的号，``async (db, row_id, values) -> (row_id, values)``；自己的号原样返回。
    # 统一入口每条路（预览、执行、新建、转交、换票）最前面经 :func:`own_refs` 调一次，后面一律只见自己的号。
    resolve_refs: Callable[..., Awaitable[tuple[str, dict[str, Any]]]] | None = None
    # 多行原值按子栏类型比；按行号给单值的映射可用 "*" 声明值类型。未声明的子栏按文本比。
    row_field_kinds: Mapping[str, Mapping[str, str]] = MappingProxyType({})

    @property
    def comparison_kinds(self) -> dict[str, str | Mapping[str, str]]:
        return {**self.field_kinds, **self.row_field_kinds}


@dataclass(frozen=True)
class NativeDocument:
    """一种 ERPNext 单据交统一更正入口原生改（作废＋修订，不能提交的单原单保存）：负责方只给参数，读、改、回读一份通用写法
    （:mod:`native_document_datasets`）。数据集键 ``native.<name>``，行号是单号（也收“单据类型:单号”）。

    ``fields``：能改的表头栏 → 类型；``tables``：能改的子表 → {栏: 类型}，补丁按原单行号 ``row`` 只列要改的行；
    ``filters``：这一种只认哪些单（ERPNext 列表筛选，如不是退货）；``labels``：栏位中文名（表头、子表、子表栏）；
    ``line_identity``：修订后认回同一行用的栏（修订照抄、一行一个值）；``amend_row_key`` 非空时改用执行器自带的
    ``amend`` 动作（只改子表 ``items``，行按这个键指原单行）。"""

    name: str
    doctype: str
    label_zh: str
    write_permissions: tuple[str, ...]
    fields: Mapping[str, str] = MappingProxyType({})
    tables: Mapping[str, Mapping[str, str]] = MappingProxyType({})
    labels: Mapping[str, str] = MappingProxyType({})
    filters: tuple[tuple[str, str, Any], ...] = ()
    line_identity: tuple[str, ...] = ("bizhub_line_key",)
    amend_row_key: str = ""
    agent_hint: str = ""

    # 已公开的复合数据集保留原键和行号。负责方提供选单、字段投影和原生动作计划；
    # 预览、执行、重送共用同一计划，只有显式登记支持作废的数据集接收空补丁。
    dataset_key: str = ""
    row_prefix: str = ""
    risk_label: str = ""
    load_document: Callable[..., Awaitable[dict | None]] | None = None
    project_values: Callable[[Mapping[str, Any]], dict] | None = None
    plan_actions: Callable[..., Awaitable[tuple[list, dict]]] | None = None
    apply_actions: Callable[..., Awaitable[None]] | None = None
    prior_name_types: tuple[str, ...] = ()
    amendment_types: tuple[str, ...] = ()
    allow_void: bool = False


@dataclass(frozen=True)
class EditDatasetContribution:
    module_id: str
    specs: tuple[DatasetSpec, ...] = ()
    field_validators: tuple[tuple[str, Callable[[Any], Any]], ...] = ()
    # 交通用原生更正写法的 ERPNext 单据（每种一个数据集，见 :class:`NativeDocument`）。
    native_documents: tuple[NativeDocument, ...] = ()


@dataclass(frozen=True)
class RecentEditSource:
    """模块自带的"最近人工修改"来源：读自己的修改记录表，输出与内核留痕同一形状。

    ``provider(db, since, limit, identities=...)`` 只读，返回 ``recent_business_edit_records`` 同一
    形状的记录；``covers_patch_keys`` 声明它已覆盖（有改前值）的内核
    ``update_after_submit`` 补丁键，被覆盖的内核关联记录不再输出，避免同一修改出两份。
    """

    provider: Callable[..., Awaitable[list[dict[str, Any]]]]
    covers_patch_keys: frozenset[str] = frozenset()


@dataclass(frozen=True)
class RecentEditSourceContribution:
    module_id: str
    sources: tuple[RecentEditSource, ...] = ()


def assemble_recent_edit_sources(registry: Any) -> tuple[RecentEditSource, ...]:
    """Resolve recent-edit-source providers through this Registry, rejecting mismatches."""
    sources: list[RecentEditSource] = []
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"business.recent_edit_sources.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "recent_edit_sources")()
        if not isinstance(contribution, RecentEditSourceContribution) or contribution.module_id != module_id:
            raise ValueError(f"recent_edit_source_provider_mismatch:{module_id}")
        sources.extend(contribution.sources)
    return tuple(sources)


def assemble_edit_datasets(
    registry: Any,
) -> tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]]:
    """Resolve edit-dataset providers through this Registry, rejecting duplicates."""
    specs: dict[str, DatasetSpec] = {}
    validators: dict[str, Callable[[Any], Any]] = {}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"business.edit_datasets.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "edit_datasets")()
        if not isinstance(contribution, EditDatasetContribution) or contribution.module_id != module_id:
            raise ValueError(f"edit_dataset_provider_mismatch:{module_id}")
        native_specs, native_validators = (), ()
        if contribution.native_documents:
            native_document_datasets = registry.resolve_capability(
                "platform.operations.composition", "native_document_datasets")

            native_specs, native_validators = native_document_datasets(contribution.native_documents)
        for spec in (*contribution.specs, *native_specs):
            if spec.key in specs:
                raise ValueError(f"edit_dataset_duplicate:{spec.key}")
            specs[spec.key] = spec
        for field_name, validator in contribution.field_validators:
            if field_name in validators:
                raise ValueError(f"edit_field_validator_duplicate:{field_name}")
            validators[field_name] = validator
        for field_name, validator in native_validators:
            # 原生更正的子表栏（各模块的同一种行清单）共用一个通用归一，别人另登记了不同的照旧报重复。
            if validators.setdefault(field_name, validator) is not validator:
                raise ValueError(f"edit_field_validator_duplicate:{field_name}")
    return specs, validators


def create_only_dataset(spec: DatasetSpec) -> bool:
    """只登记了新建的数据集（如口述补记）：已有的行走它自己的更正入口。登记了作废的（如挂接，作废＝撤）不算。"""
    return spec.owner_create is not None and spec.owner_edit is None and spec.owner_void is None


_EDIT_DATASETS: tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]] | None = None


def _edit_datasets() -> tuple[dict[str, DatasetSpec], dict[str, Callable[[Any], Any]]]:
    global _EDIT_DATASETS
    if _EDIT_DATASETS is None:
        _EDIT_DATASETS = assemble_edit_datasets(get_runtime_registry())
    return _EDIT_DATASETS


def edit_dataset_specs() -> dict[str, DatasetSpec]:
    return _edit_datasets()[0]


def edit_field_validators() -> dict[str, Callable[[Any], Any]]:
    return _edit_datasets()[1]


# 退役的 16 个单单据薄包装数据集平滑转发映射：旧调用方/回调传旧 dataset_key 时自动转到通用安全壳 erpnext.document。
_RETIRED_DATASET_ALIASES: dict[str, tuple[str, tuple[str, ...], tuple[str, ...], Mapping[str, str]]] = {
    "native.master_item": ("Item", ("native.master_item",), (), MappingProxyType({})),
    "native.master_customer": ("Customer", ("native.master_customer",), (), MappingProxyType({})),
    "native.master_supplier": ("Supplier", ("native.master_supplier",), (), MappingProxyType({})),
    "native.setting_item_price": ("Item Price", ("native.setting_item_price",), (), MappingProxyType({})),
    "native.setting_price_list": ("Price List", ("native.setting_price_list",), (), MappingProxyType({})),
    "native.setting_notification": ("Notification", ("native.setting_notification",), (), MappingProxyType({})),
    "native.office_daily_note": ("Note", ("native.office_daily_note",), (), MappingProxyType({})),
    "inventory_batch": ("Batch", ("inventory_batch", "erp_batch"), (), MappingProxyType({})),
    "native.sales_delivery_note": ("Delivery Note", ("native.sales_delivery_note",), ("items",), MappingProxyType({})),
    "native.sales_return_delivery_note": ("Delivery Note", ("native.sales_return_delivery_note",), ("items",), MappingProxyType({})),
    "native.sales_output_vat_invoice": ("VAT Invoice", ("native.sales_output_vat_invoice",), (), MappingProxyType({})),
    "native.procurement_receipt": ("Purchase Receipt", ("native.procurement_receipt",), ("items",), MappingProxyType({})),
    "sales_money.order": ("Sales Order", ("sales_money.order", "erp_sales_order"), (), MappingProxyType({"order_line_quantities": "__order_qty__"})),
    "production_run.size": ("Production Run", ("production_run.size", "erp_production_run"), (), MappingProxyType({})),
    "processing_task": ("Processing Task", ("processing_task", "erp_processing_task"), (), MappingProxyType({})),
    "coating_subcontracting.send_waybill": ("Stock Entry", ("coating_subcontracting.send_waybill", "erp_coating_send"), (), MappingProxyType({"waybill_no": "bizhub_stock_waybill"})),
}
_GENERIC_DOC_DATASET = "erpnext.document"
_GENERIC_DOC_KEYS = frozenset({"fields", "rows", "status", "docstatus"})


def _translate_retired_payload(
    payload: Mapping[str, Any] | None,
    tables: tuple[str, ...],
    renames: Mapping[str, str],
) -> dict[str, Any] | None:
    if payload is None or not isinstance(payload, Mapping) or not payload:
        return dict(payload) if isinstance(payload, Mapping) else None
    if set(payload) <= _GENERIC_DOC_KEYS:
        return dict(payload)
    header: dict[str, Any] = {}
    rows: list[dict[str, Any]] = []
    for key, val in payload.items():
        if key in tables:
            raw = json.loads(val) if isinstance(val, str) and val.strip().startswith("[") else val
            if isinstance(raw, list):
                rows.extend(item for item in raw if isinstance(item, dict))
        elif renames.get(key) == "__order_qty__":
            raw = json.loads(val) if isinstance(val, str) and val.strip()[:1] in {"[", "{"} else val
            if isinstance(raw, Mapping):
                rows.extend({"row": str(rk), "qty": qv} for rk, qv in raw.items())
            elif isinstance(raw, list):
                rows.extend({"row": str(item["row"]), "qty": item["qty"]} for item in raw if isinstance(item, Mapping) and "row" in item)
        else:
            header[renames.get(key, key)] = val
    out: dict[str, Any] = {}
    if header:
        out["fields"] = header
    if rows:
        out["rows"] = rows
    return out


def translate_retired_edit(
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any] | None,
    expected_original: Mapping[str, Any] | None = None,
) -> tuple[str, str, dict[str, Any], Mapping[str, Any] | None]:
    """退役旧薄包装数据集平滑转发到 erpnext.document（自动补 DocType: 前缀并转换扁平栏位）。"""
    key = str(dataset_key or "").strip()
    alias = _RETIRED_DATASET_ALIASES.get(key)
    if alias is None:
        return key, row_key, dict(patch or {}), expected_original
    doctype, prefixes, tables, renames = alias
    text = str(row_key or "").strip()
    for prefix in prefixes:
        if text.startswith(f"{prefix}:"):
            text = text[len(prefix) + 1:].strip()
            break
    if text and not text.startswith(f"{_GENERIC_DOC_DATASET}:") and not text.startswith(f"{doctype}:"):
        text = f"{doctype}:{text}"
    new_patch = _translate_retired_payload(patch, tables, renames) or {}
    new_orig = _translate_retired_payload(expected_original, tables, renames) if expected_original is not None else None
    return _GENERIC_DOC_DATASET, text, new_patch, new_orig


def resolve_edit_dataset_key(dataset_key: str) -> str:
    """数据集键；也认已退役转发别名和表名：只有一个能改这张表的数据集时就是它（Agent 不用先背数据集清单）。"""

    specs = edit_dataset_specs()
    key = str(dataset_key or "").strip()
    if key in specs:
        return key
    if key in _RETIRED_DATASET_ALIASES and _GENERIC_DOC_DATASET in specs:
        return _GENERIC_DOC_DATASET
    matches = [spec.key for spec in specs.values() if spec.rows.table == key and not create_only_dataset(spec)]
    return matches[0] if len(matches) == 1 else key


async def edit_route_hint(db: AsyncSession, dataset_key: str, row_key: str) -> str:
    """不是数据集的数据往哪改：同表有几种改法时列出来；其余不在统一更正范围。"""

    specs = edit_dataset_specs()
    key = str(dataset_key or "").strip()
    same_table = sorted(spec.key for spec in specs.values() if spec.rows.table == key)
    if len(same_table) > 1:
        return f"{key} 有几种改法，按要改的内容选一个数据集：{'、'.join(same_table)}"
    return (f"{key} 不是登记的数据集：ERPNext 单据用通用更正 erpnext.document（行号“单据类型:单号”）；"
            "运行记录、缓存、认证数据不在这里改")


_RECENT_EDIT_SOURCES: tuple[RecentEditSource, ...] | None = None


def _recent_edit_sources() -> tuple[RecentEditSource, ...]:
    global _RECENT_EDIT_SOURCES
    if _RECENT_EDIT_SOURCES is None:
        _RECENT_EDIT_SOURCES = assemble_recent_edit_sources(get_runtime_registry())
    return _RECENT_EDIT_SOURCES


def reset_recent_edit_sources_cache() -> None:
    global _RECENT_EDIT_SOURCES
    _RECENT_EDIT_SOURCES = None


class BusinessEditError(ValueError):
    """A business-edit rejection; ``code`` names the blocking impact code."""

    def __init__(self, message: str, *, code: str = "invalid_value") -> None:
        super().__init__(message)
        self.code = code


class _ReadbackMismatch(BusinessEditError):
    """写后回读对不上；``row_id`` 是已经写成的那一行（新建、换票时有）；``committed``：负责方自己报已写进外部账本。"""

    def __init__(self, message: str, *, row_id: Any = None, committed: bool = False) -> None:
        super().__init__(message, code="owner_relay_readback_mismatch")
        self.row_id = row_id
        self.committed = committed


def _committed_mismatch(exc: BaseException) -> _ReadbackMismatch | None:
    """负责方抛出的异常链上有“已写进外部账本、是写后回读对不上”（``committed=True``）的：不是拒收，
    改走写后回读对不上的同一个出口；没有就是 None（照原样当拒收）。"""

    seen: BaseException | None = exc
    while seen is not None:
        if getattr(seen, "committed", False) is True:
            return _ReadbackMismatch(f"写后回读不一致（{getattr(seen, 'message', None) or seen}）", committed=True)
        seen = seen.__cause__
    return None


async def _owner_write(db: AsyncSession, spec: "DatasetSpec", run: Callable[[], Awaitable[Any]]) -> Any:
    """交负责方改、作废：负责方报已写进外部账本却回读对不上的，走下面同一个出口，不当拒收。"""

    try:
        return await run()
    except Exception as exc:
        mismatch = _committed_mismatch(exc)
        if mismatch is None:
            raise
        await _readback_mismatch_exit(db, spec, mismatch)


async def _readback_mismatch_exit(db: AsyncSession, spec: "DatasetSpec | None", exc: _ReadbackMismatch) -> None:
    """改一行、新建一行、换票写后回读对不上的同一个出口：本地负责方的整笔撤回；
    外部账本（ERPNext：``ref_rows``、行读法声明 ``external_ledger`` 的主档，或负责方自己报已写成）已写进去的撤不掉，
    照实说没撤回（原单的修改记录和评论可查）。"""

    if exc.committed or (spec is not None and (spec.ref_rows or getattr(spec.rows, "external_ledger", False) is True)):
        await db.commit()
        raise BusinessEditError(f"{exc}：已写进原单的没有撤回，请打开原单看修改记录和评论核对", code=exc.code) from exc
    await db.rollback()
    raise BusinessEditError(f"{exc}，已整笔撤回", code=exc.code) from exc


def is_refusal(exc: BaseException) -> bool:
    """负责方或外部账本“不收”这次写入（重试也一样）：值不对、单据内核拦下、外部账本拒收。
    外部账本的拒收按它自报的 ``retryable=False`` 认（连不上、暂缺这类会恢复的不算，照常往上抛）。"""

    from backend.kernel.runtime.public import DocumentKernelError

    return isinstance(exc, (ValueError, DocumentKernelError)) or getattr(exc, "retryable", None) is False


# 内部编码、单据身份（review_required、bizhub:sales_orders:1166、bos:sales_payment:src:page%3A…）：小写字母打头、带下划线或冒号。
_INTERNAL_TOKEN = re.compile(r"(?<![\w%./:-])[a-z][\w%./-]*[_:][\w%./:-]*", re.ASCII)


def refusal_reason(exc: BaseException) -> str:
    """拒绝原因给人看的那一句，统一更正入口返回原因只走这里：单据内核的拒绝取它的说明，内部编码、单据身份去掉；
    剩下没有一句中文的给一句通用话。完整原因只进日志。"""

    logger.info("business edit refused: %r (cause %r)", exc, exc.__cause__)
    text = ""
    seen: BaseException | None = exc
    while seen is not None:
        detail = getattr(seen, "detail", None)
        if isinstance(detail, str) and detail.strip() and getattr(seen, "code", None) is not None:
            text = detail
            break
        seen = seen.__cause__
    text = _INTERNAL_TOKEN.sub("", text or str(exc))
    text = re.sub(r"\s{2,}", " ", re.sub(r"(?<=[：:，,；;])\s*[：:，,；;]+", "", text)).strip(" ：:，,；;")
    return text if re.search(r"[一-鿿]", text) else "被负责方拦下了，没有写入"


# 覆盖表行状态：active = 已退役的平台原地覆写留下的历史行（读侧仍叠加，不再新写）；
# document = 已落为单据更正，只留审计、读侧不叠加。
OVERRIDE_ACTIVE = "active"
OVERRIDE_DOCUMENT = "document"
# 交给数据集 Owner 更正、已写进正式行（不做读侧叠加），仍在“最近人工修改”里列出。
OVERRIDE_OWNER = "owner"


def row_key_for(spec: DatasetSpec, row_id: int | str) -> str:
    return f"{spec.row_prefix}:{row_id}"


def _parse_row_id(spec: DatasetSpec, row_key: str) -> int | str | None:
    text = str(row_key or "").strip()
    prefix = f"{spec.row_prefix}:"
    if text.startswith(prefix):
        text = text[len(prefix):]
    if spec.ref_rows:
        return text or None
    try:
        return int(text)
    except ValueError:
        return None


async def own_refs(db: AsyncSession, spec: DatasetSpec | None, row_key: str,
                   values: Mapping[str, Any] | None, *, archived: bool = False) -> tuple[str, dict[str, Any]]:
    """把外部账本的号对回负责方自己的号（数据集登记了 ``resolve_refs`` 才做）；认不出就拦，不猜。

    一次更正只在入口翻这一次，后面预览、原值核对、执行、回读都用翻好的号。``archived``：号可能是换上前
    存下的原正式站单号（Agent 转交），按原单号认；否则是从新站选的现单号（页面、总监卡片），原样用。"""

    from backend.kernel.runtime.public import current_names

    values = dict(values or {})
    if spec is None or spec.resolve_refs is None:
        return row_key, values
    text = str(row_key or "").strip()
    prefix = f"{spec.row_prefix}:"
    row_id = text[len(prefix):] if text.startswith(prefix) else text
    try:
        if archived:
            resolved, values = await spec.resolve_refs(db, row_id, values)
        else:
            with current_names():
                resolved, values = await spec.resolve_refs(db, row_id, values)
    except ValueError as exc:
        raise BusinessEditError(f"认不出这个号：{exc}", code="external_ref_unresolved") from exc
    return (row_key_for(spec, resolved) if text and resolved != row_id else row_key), values


def _jsonable(value: Any) -> Any:
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


def _loads_json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


def _dump_json(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True)


async def _edit_row_values(
    db: AsyncSession, spec: DatasetSpec, row_id: int, *, fresh: bool = False
) -> dict[str, Any] | None:
    """经数据集登记的读取取这一行的字段值（JSON 形状）；没有这一行返回 None。"""

    values = await spec.rows(db, row_id if spec.ref_rows else int(row_id), fresh=fresh)
    return None if values is None else {key: _jsonable(value) for key, value in values.items()}


def _normalize_value(field: str, value: Any, kind: str = "text") -> Any:
    if value == "":
        return None
    if field in {"customer_party_id"}:
        if value is None:
            return None
        try:
            text = str(value).strip()
            if len(text) > 1024:
                raise ValueError("identifier input too long")
            identifier = int(text)
        except (TypeError, ValueError):
            raise BusinessEditError(f"{field} 不是有效正式编号") from None
        if identifier <= 0:
            raise BusinessEditError(f"{field} 必须是正整数")
        if identifier > 9223372036854775807:
            raise BusinessEditError(f"{field} 数字超出可存储范围")
        return identifier
    if kind == "bool":
        if isinstance(value, bool):
            return value
        text = str(value).strip().lower()
        if text in {"true", "1", "yes", "y"}:
            return True
        if text in {"false", "0", "no", "n"}:
            return False
        raise BusinessEditError(f"{field} 只能是 true/false")
    if kind in {"date", "datetime"}:
        if value is None:
            return None
        try:
            text = str(value).strip()
            if not DATE_RE.fullmatch(text if kind == "date" else text[:10]):
                raise ValueError("ISO calendar date required")
            parsed = datetime.fromisoformat(text) if kind == "datetime" else date.fromisoformat(text)
        except (TypeError, ValueError):
            raise BusinessEditError(f"{field} 不是有效日期") from None
        return parsed.isoformat()
    if kind in {"int", "number"}:
        if value is None:
            return None
        try:
            text = str(value).strip()
            if len(text) > 1024:
                raise ValueError("numeric input too long")
            numeric = Decimal(text)
        except (DecimalException, ValueError):
            raise BusinessEditError(f"{field} 不是有效数字") from None
        if not numeric.is_finite():
            raise BusinessEditError(f"{field} 必须是有限数字")
        # Limit fixed-point expansion; database Integer/Numeric storage is int64/float64.
        if numeric.adjusted() > 1024 or numeric.as_tuple().exponent < -1024:
            raise BusinessEditError(f"{field} 数字超出可存储范围")
        if numeric < 0:
            raise BusinessEditError(f"{field} 不能为负数")
        if kind == "int":
            if numeric > 9223372036854775807:
                raise BusinessEditError(f"{field} 数字超出可存储范围")
            if numeric != numeric.to_integral_value():
                raise BusinessEditError(f"{field} 必须是整数")
            return int(numeric)
        if numeric > Decimal(str(sys.float_info.max)):
            raise BusinessEditError(f"{field} 数字超出可存储范围")
        try:
            # Preserve the historical 28-digit float-storage probe without
            # rounding the exact value returned for the patch.
            storage_probe = canonical_decimal_text(numeric, significant_digits=28)
            if numeric and float(storage_probe) == 0.0:
                raise BusinessEditError(f"{field} 非零数字不能在存储时变为零")
            return canonical_decimal_text(numeric, signed_zero=True)
        except (DecimalException, OverflowError, ValueError):
            raise BusinessEditError(f"{field} 数字超出可存储范围") from None
    if kind != "text":
        raise BusinessEditError(f"{field} 未声明有效字段类型", code="field_type_missing")
    field_validator = edit_field_validators().get(field)
    if field_validator is not None and value is not None:
        return field_validator(value)
    if value is None:
        return None
    return str(value).strip()


def _impact(level: str, code: str, message: str) -> BusinessEditImpactOut:
    return BusinessEditImpactOut(level=level, code=code, message=message)


def _decimal_or_none(value: Any) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        numeric = Decimal(str(value).strip())
        return numeric if numeric.is_finite() else None
    except (InvalidOperation, TypeError, ValueError):
        return None


def _plain_number(value: Decimal) -> str:
    """数字文案去掉多余小数零（4200.00 → 4200）。"""

    return canonical_decimal_text(value, signed_zero=True)


def _field_label(spec: DatasetSpec, field: str) -> str:
    return spec.field_labels_zh.get(field, field)


def _derive_amount_targets(
    spec: DatasetSpec, original: Mapping[str, Any], patch: dict[str, Any]
) -> list[BusinessEditImpactOut]:
    """把"算出来的数"跟着 factor 改动的部分并进补丁（就地改 ``patch``）。

    旧 target 恰等于旧 factors 乘积（按 quantum 四舍五入比较）才重算并入；不等说明是
    单独定价，不动并提示核对；任一 factor 或旧 target 解析失败就都不做。用户补丁直接
    带 target 时不进这里（是否允许仍由 allowed_fields 判，以用户给的为准）。
    """

    impacts: list[BusinessEditImpactOut] = []
    for rule in spec.derived_amounts:
        if rule.target in patch or not set(rule.factors) & set(patch):
            continue
        if rule.applies is not None and not rule.applies(original):
            continue
        old_factors, new_factors = [], []
        for factor in rule.factors:
            normalize = rule.factor_normalizers.get(factor, lambda value: value)
            old_value = _decimal_or_none(normalize(original.get(factor)))
            new_value = _decimal_or_none(normalize(patch.get(factor) if factor in patch else original.get(factor)))
            if old_value is None or new_value is None:
                old_factors = None
                break
            old_factors.append(old_value)
            new_factors.append(new_value)
        target_old = _decimal_or_none(original.get(rule.target))
        if old_factors is None or target_old is None:
            continue
        product = Decimal(1)
        for value in old_factors:
            product *= value
        numeric_spec = rule.numeric_spec or DecimalSpec(
            rule.target, -rule.quantum.as_tuple().exponent, rounding=ROUND_HALF_UP, signed_zero=True
        )
        try:
            expected = quantize_decimal(product, numeric_spec)
            old_amount = quantize_decimal(target_old, numeric_spec)
        except NumericRangeError as exc:
            impacts.append(_impact("block", "numeric_range_exceeded", str(exc)))
            continue
        target_label = _field_label(spec, rule.target)
        factor_text = "、".join(
            f"{_field_label(spec, factor)} {_plain_number(value)}" for factor, value in zip(rule.factors, new_factors)
        )
        if old_amount != expected:
            impacts.append(
                _impact(
                    "warn",
                    "derived_amount_manually_priced",
                    f"这条{target_label}是单独定的（不等于{'×'.join(_field_label(spec, factor) for factor in rule.factors)}乘积），"
                    f"不会跟着改，改完请核对",
                )
            )
            continue
        new_target = Decimal(1)
        for value in new_factors:
            new_target *= value
        try:
            new_target = quantize_decimal(new_target, numeric_spec)
        except NumericRangeError as exc:
            impacts.append(_impact("block", "numeric_range_exceeded", str(exc)))
            continue
        patch[rule.target] = _plain_number(new_target)
        impacts.append(
            _impact(
                "info",
                "derived_amount_recomputed",
                f"{target_label}会按 {factor_text} 从 {_plain_number(target_old)} 变成 {_plain_number(new_target)}",
            )
        )
    return impacts


def _validate_patch(spec: DatasetSpec, patch: dict[str, Any], original: dict[str, Any]) -> tuple[dict[str, Any], list[BusinessEditImpactOut]]:
    impacts: list[BusinessEditImpactOut] = []
    if not isinstance(patch, dict) or not patch:
        return {}, [_impact("block", "empty_patch", "没有可保存的修改内容")]

    normalized: dict[str, Any] = {}
    for field, value in patch.items():
        if field in spec.field_exceptions:
            label = spec.field_labels_zh.get(field) or field
            impacts.append(_impact("block", "field_exception", f"{label}不能在这里改：{spec.field_exceptions[field]}"))
            continue
        if field not in spec.allowed_fields:
            impacts.append(_impact("block", "field_not_allowed", f"{spec.field_labels_zh.get(field) or field} 不允许在当前业务页修改"))
            continue
        try:
            normalized[field] = _normalize_value(field, value, spec.field_kinds.get(field))
        except BusinessEditError as exc:
            impacts.append(_impact("block", exc.code, str(exc)))

    merged = {**original, **normalized}
    for field in spec.required_fields:
        # 清单类字段（如借贷行、货品行）的值是列表，不能拿去查集合；空清单同样算没填。
        if merged.get(field) is None or merged.get(field) == "" or merged.get(field) == []:
            impacts.append(_impact("block", "required_missing", f"{spec.field_labels_zh.get(field) or field} 保存后不能为空"))

    if normalized:
        impacts.append(_impact("warn", "linked_views", spec.risk_label))
    return normalized, impacts


def _seen_row_value(value: Any, kind: str | Mapping[str, str] | None) -> Any:
    if isinstance(value, list):
        return [_seen_row_value(item, kind) for item in value]
    if isinstance(value, Mapping):
        columns = kind if isinstance(kind, Mapping) else {}
        result = {}
        for key, item in value.items():
            column_kind = columns.get(key, columns.get("*"))
            if column_kind == "input":
                # 只在请求里用的栏（如按业务身份补建货品的 item_kind/item_key、首次入账单价）：
                # 负责方用完就落成别的栏，单据上读不回原样，回读核对不比它，否则写对了也报“写后回读不一致”。
                continue
            seen = _seen_row_value(item, column_kind)
            if seen is not None:
                result[str(key)] = seen
        return result
    if value in ("", None):
        return None
    if isinstance(value, bool):
        return value
    text = str(value).strip()
    if kind not in ("number", "int"):
        return text
    return canonical_decimal_text(text, notation="normalized") or text


def _seen_value(kind: str | Mapping[str, str] | None, value: Any) -> Any:
    """原值核对按字段声明的类型比：只有数字、日期做语义归一，时间与文本逐字比。

    多行栏（一列表的行，如票面货品行、收款分配）按栏名比每行内容，不管一行里各栏的先后：
    入口读库给的和回读交出去的栏序不同，同样的内容不能判成“被改过”。
    """

    value = _jsonable(value)
    if (kind == "text" or isinstance(kind, Mapping)) and isinstance(value, str) and value.strip()[:1] in {"[", "{"}:
        try:
            value = json.loads(value)
        except ValueError:
            pass
    if isinstance(value, (list, dict)):
        return json.dumps(_seen_row_value(value, kind), ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    if value in ("", None):
        return None
    text = str(value).strip()
    if kind in ("int", "number"):
        try:
            return Decimal(text).normalize()
        except (DecimalException, ValueError):
            return text
    if kind == "date":
        return text[:10]
    if kind == "datetime":
        try:
            return datetime.fromisoformat(text).isoformat()
        except ValueError:
            return text
    if kind == "bool":
        return text.lower() in {"true", "1", "yes", "y"}
    return text


def _seen_original_impacts(
    spec: DatasetSpec,
    patch: Mapping[str, Any],
    current: Mapping[str, Any],
    expected_original: Mapping[str, Any],
) -> list[BusinessEditImpactOut]:
    if not isinstance(expected_original, Mapping) or set(patch) - set(expected_original):
        return [_impact("block", "original_missing", "每个要改的字段都要带上修改前看到的原值")]
    if spec.requires_content_digest and (not current.get("content_digest")
                                         or current["content_digest"] != expected_original.get("content_digest")):
        return [_impact("block", "stale_config", "配置已变化，请重新预览")]
    kinds = spec.comparison_kinds
    # 删明细行（_delete: true）防误删：expected_original 必带该行至少一个业务原值栏，且与当前库里逐栏一致。
    for field, key in spec.patch_row_fields.items():
        if field not in patch:
            continue
        wanted_raw = patch.get(field)
        wanted = json.loads(wanted_raw) if isinstance(wanted_raw, str) and wanted_raw.strip()[:1] == "[" else wanted_raw
        if not isinstance(wanted, list):
            continue
        delete_ids = [str(row.get(key)) for row in wanted if isinstance(row, Mapping) and row.get("_delete") is True]
        if not delete_ids:
            continue
        cur_raw = current.get(field)
        exp_raw = expected_original.get(field)
        cur_rows = json.loads(cur_raw) if isinstance(cur_raw, str) and cur_raw.strip()[:1] == "[" else cur_raw
        exp_rows = json.loads(exp_raw) if isinstance(exp_raw, str) and exp_raw.strip()[:1] == "[" else exp_raw
        if not isinstance(cur_rows, list) or not isinstance(exp_rows, list):
            return [_impact("block", "original_missing", "删明细行要在 expected_original 里带上该行关键原值防误删")]
        cur_by_key = {str(row.get(key)): row for row in cur_rows if isinstance(row, Mapping)}
        exp_by_key = {str(row.get(key)): row for row in exp_rows if isinstance(row, Mapping)}
        row_kind = kinds.get(field)
        for line_id in delete_ids:
            seen_row = exp_by_key.get(line_id)
            cur_row = cur_by_key.get(line_id)
            if not isinstance(seen_row, Mapping):
                return [_impact("block", "original_missing", f"删明细行 {line_id} 要在 expected_original 中带上该行关键原值防误删")]
            data_cols = [col for col in seen_row if col not in {key, "_delete", "table", "idx"}]
            if not data_cols:
                return [_impact("block", "original_missing", f"删明细行 {line_id} 要在 expected_original 中至少带上该行一个业务原值栏防误删")]
            if not isinstance(cur_row, Mapping):
                return [_impact("block", "original_stale", f"要删的明细行 {line_id} 已不存在，请刷新看最新值后再改")]
            if _seen_value(row_kind, {col: cur_row.get(col) for col in data_cols}) != _seen_value(
                row_kind, {col: seen_row.get(col) for col in data_cols}
            ):
                return [_impact("block", "original_stale", f"要删的明细行 {line_id} 原值已变化，请刷新看最新值后再改")]
    stale = sorted(
        field for field in patch
        if _seen_value(kinds.get(field), _patch_field_value(spec, field, current, patch))
        != _seen_value(kinds.get(field), _patch_field_value(spec, field, expected_original, patch))
    )
    if stale:
        labels = "、".join(_field_label(spec, field) for field in stale)
        return [_impact("block", "original_stale", f"记录已经被改过（{labels}），请刷新看最新值后再改")]
    return []


def _patch_field_value(spec: DatasetSpec, field: str, values: Mapping[str, Any], patch: Mapping[str, Any]) -> Any:
    value = values.get(field)
    if field in spec.patch_mapping_fields and isinstance(value, Mapping) and isinstance(patch.get(field), Mapping):
        return {key: value.get(key) for key in sorted(patch[field])}
    if field in spec.patch_row_fields:
        key = spec.patch_row_fields[field]
        rows, wanted = (json.loads(item) if isinstance(item, str) and item.strip()[:1] == "[" else item
                        for item in (value, patch.get(field)))
        if isinstance(rows, list) and isinstance(wanted, list):
            # 只列要改的那几行：按行号挑出这几行、只留列了的栏，跟这次要写的同样形状再比。
            # 删行（_delete: true）：该行不在目标列表里记为 _delete=True（写后回读吻合），仍在列表里记为 _delete=False。
            by_key = {str(row.get(key)): row for row in rows if isinstance(row, Mapping)}
            out = []
            for row in wanted:
                if not isinstance(row, Mapping):
                    out.append(row)
                    continue
                if row.get("_delete") is True:
                    line_id = str(row.get(key))
                    out.append({key: row.get(key), "_delete": line_id not in by_key})
                else:
                    out.append({name: (by_key.get(str(row.get(key))) or {}).get(name) for name in row})
            return out
    return value


@asynccontextmanager
async def _rehearsal(db: AsyncSession):
    """预演的唯一入口：编辑、作废、新建、换票四种预览都走这里（页面和 MCP 两条路一样）。

    先开真正的写事务（``begin_write_transaction``：拿写锁，幂等），保存点才是真嵌套——
    否则保存点成了最外层，Owner 里的内核保存点一释放就当场落盘；线上别的进程在写时也不会“库被锁”。
    在保存点里按“只预览”跑一遍（外部账本只算不存），出来整段撤回。
    """

    from backend.database import begin_write_transaction
    from backend.kernel.runtime.public import preview_only

    await begin_write_transaction(db)
    savepoint = await db.begin_nested()
    try:
        with preview_only():
            yield
    finally:
        if savepoint.is_active:
            await savepoint.rollback()


async def _rehearse_owner(db: AsyncSession, spec: DatasetSpec, row_id: Any, impacts: list[BusinessEditImpactOut],
                          verb: str, run: Callable[[], Awaitable[Any]]) -> None:
    """交负责方的更正、作废：和新建同一个预演口（保存点里按“只预览”真走一遍，外部账本只试不存，出来整段撤回）。
    负责方或外部账本不收，预览就拦，原因给大白话。"""

    try:
        async with _rehearsal(db):
            impact = await run()
            if isinstance(impact, BusinessEditImpactOut):
                impacts.append(impact)
    except Exception as exc:
        if not is_refusal(exc):
            raise
        impacts.append(_impact("block", str(getattr(exc, "code", "") or "owner_refused")[:80],
                               f"{verb}被负责方拦下：{refusal_reason(exc)}"))
    finally:
        await spec.rows(db, row_id, fresh=True)


_NO_OWNER_MESSAGE = "这类数据没有负责方更正，通用编辑不能直接改正式行"


def _void_unsupported_message(spec: DatasetSpec) -> str:
    if spec.owner_edit is not None:
        return "这类数据的负责方还不支持作废，请走它自己的业务入口"
    return "这类数据没有负责方，通用入口不能作废（不做物理删除）"


async def _preview_business_void(
    db: AsyncSession,
    *,
    spec: DatasetSpec,
    row_id: int,
    row_key: str,
    patch: Mapping[str, Any],
    original: dict[str, Any],
    expected_original: Mapping[str, Any] | None,
    rehearse: bool,
) -> BusinessEditPreviewOut:
    impacts: list[BusinessEditImpactOut] = []
    if patch:
        impacts.append(_impact("block", "void_with_patch", "作废不能同时改字段"))
    if expected_original is not None:
        if not isinstance(expected_original, Mapping) or not expected_original:
            impacts.append(_impact("block", "original_missing", "作废要带上作废前看到的原值"))
        else:
            impacts.extend(_seen_original_impacts(spec, expected_original, original, expected_original))
    if spec.owner_void is not None:
        impacts.append(_impact("info", "owner_void", "作废交给这类数据的负责方处理，并留一条处理记录（作废前的值、编辑人、原因）"))
    else:
        impacts.append(_impact("block", "void_not_supported", _void_unsupported_message(spec)))
    if rehearse and spec.owner_void is not None and not any(item.level == "block" for item in impacts):
        await _rehearse_owner(db, spec, row_id, impacts, "作废",
                              lambda: spec.owner_void(db, row_id, reason="preview", actor="preview"))
    return BusinessEditPreviewOut(
        dataset_key=spec.key,
        row_key=row_key,
        can_apply=not any(item.level == "block" for item in impacts),
        impacts=impacts,
        normalized_patch={},
        original_row=original,
    )


async def preview_business_edit(
    db: AsyncSession,
    *,
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any],
    rehearse_document_edit: bool = True,
    expected_original: Mapping[str, Any] | None = None,
    void: bool = False,
    refs_owned: bool = False,
) -> BusinessEditPreviewOut:
    """``expected_original``：调用方看到的原值（页面取自预览，Agent 转交取自所有者看到的）。

    给了就逐个核对要改的字段；缺字段或库里已经变了都阻断，不静默覆盖别人刚改的值。
    ``void=True`` 预览作废这一行（补丁须为空）：交 Owner 作废，负责方不支持作废的数据类型在这里
    直接拦住；给了原值就逐个核对给出的字段。
    ``refs_owned``：调用方已经在入口翻过号（:func:`own_refs`），这里不再翻。
    """
    dataset_key, row_key, patch, expected_original = translate_retired_edit(
        dataset_key, row_key, patch, expected_original,
    )
    spec = edit_dataset_specs().get(dataset_key)
    if spec is None:
        return BusinessEditPreviewOut(
            dataset_key=dataset_key,
            row_key=row_key,
            can_apply=False,
            impacts=[_impact("block", "dataset_not_supported", await edit_route_hint(db, dataset_key, row_key))],
        )
    if not refs_owned:
        row_key, patch = await own_refs(db, spec, row_key, patch)
    row_id = _parse_row_id(spec, row_key)
    if row_id is None:
        return BusinessEditPreviewOut(
            dataset_key=dataset_key,
            row_key=row_key,
            can_apply=False,
            impacts=[_impact("block", "invalid_row_key", "行号格式不正确")],
        )
    original = await _edit_row_values(db, spec, row_id)
    if original is None:
        if spec.row_is_voided and await spec.row_is_voided(db, row_id):
            code, message = "row_voided", "这条已作废，不再写入"
        else:
            code, message = "row_missing", "找不到这条业务行"
        return BusinessEditPreviewOut(
            dataset_key=dataset_key,
            row_key=row_key,
            can_apply=False,
            impacts=[_impact("block", code, message)],
        )
    if create_only_dataset(spec):
        return BusinessEditPreviewOut(
            dataset_key=dataset_key,
            row_key=row_key,
            can_apply=False,
            impacts=[_impact("block", "create_only_dataset", f"{spec.label_zh or dataset_key}这里只能补记新的，已有的走它自己的更正入口")],
        )
    if void:
        return await _preview_business_void(
            db, spec=spec, row_id=row_id, row_key=row_key, patch=patch, original=original,
            expected_original=expected_original, rehearse=rehearse_document_edit,
        )
    normalized, impacts = _validate_patch(spec, patch, original)
    if expected_original is not None:
        impacts.extend(_seen_original_impacts(spec, {**patch, **normalized}, original, expected_original))
    # "算出来的数跟着变"：先并入补丁，联动适配器（如销售收款下限）读到的是派生后的值。
    impacts.extend(_derive_amount_targets(spec, original, normalized))
    if normalized and spec.owner_edit is not None:
        impacts.append(_impact("info", "owner_correction", "保存交给这类数据的负责方更正，并留一条处理记录（改前改后、编辑人、原因）"))
    if normalized:
        adapter = get_business_edit_linkage_adapter(dataset_key)
        context = BusinessEditLinkageContext(
            db=db,
            dataset_key=dataset_key,
            row_id=row_id,
            original=original,
            patch=normalized,
        )
        impacts.extend(await adapter.validate(context))
        impacts.extend(adapter.preview_impacts(context))
    if normalized and spec.owner_edit is None:
        # 没有负责方更正的行：阻断，平台不改正式行。
        impacts.append(_impact("block", "row_without_document", _NO_OWNER_MESSAGE))
    if (rehearse_document_edit and normalized and spec.owner_edit is not None
          and not any(item.level == "block" for item in impacts)):
        await _rehearse_owner(db, spec, row_id, impacts, "更正",
                              lambda: spec.owner_edit(db, row_id, dict(normalized), reason="preview", actor="preview"))
    can_apply = not any(item.level == "block" for item in impacts)
    return BusinessEditPreviewOut(
        dataset_key=dataset_key,
        row_key=row_key,
        can_apply=can_apply,
        impacts=impacts,
        normalized_patch=normalized,
        original_row=original,
    )


OWNER_AGENT_EDITOR_PREFIX = "owner_via_agent"
_RELAY_AGENT_RE = re.compile(r"^[a-z][a-z0-9_-]{1,39}$")
OWNER_RELAY_MAX_QUOTE_LENGTH = 1000


def owner_relay_identity(*, relay_agent: str, owner_quote: str) -> tuple[str, str]:
    """转交所有者原话的统一核对：Agent 名要简短规范，原话不能为空且不超过 1000 字。"""

    agent = str(relay_agent or "").strip().lower()
    if not _RELAY_AGENT_RE.match(agent):
        raise BusinessEditError("relay_agent 需要是简短的 Agent 名（如 claude_code、codex、zcode）", code="owner_relay_agent_invalid")
    quote = str(owner_quote or "").strip()
    if not quote or len(quote) > OWNER_RELAY_MAX_QUOTE_LENGTH:
        raise BusinessEditError("转交更正必须附上所有者原话（不超过 1000 字）", code="owner_relay_quote_invalid")
    return agent, quote


EVIDENCE_AGENT_EDITOR_PREFIX = "agent_by_evidence"
REQUEST_AGENT_EDITOR_PREFIX = "agent_by_request"
OWNER_REQUESTER = "owner"
_REQUESTER_MAX_LENGTH = 40


def _evidence_ids(values: Any, field: str) -> list[int]:
    raw = values if isinstance(values, (list, tuple)) else ()
    try:
        return sorted({int(value) for value in raw if not isinstance(value, bool)})
    except (TypeError, ValueError):
        raise BusinessEditError(f"{field} 要是编号", code="evidence_message_invalid") from None


def _current_ref_note(spec: DatasetSpec | None, given: str, resolved: str) -> dict[str, Any]:
    """给的单号和入口认到的现单号不一样时，结果里带一句“原单号 X，现为 Y”（一样就不带）。"""

    if spec is None or not given or given == resolved:
        return {}
    prefix = f"{spec.row_prefix}:"
    old, new = (str(value)[len(prefix):] if str(value).startswith(prefix) else str(value) for value in (given, resolved))
    return {"current_ref": {"given": old, "current": new, "note": f"原单号 {old}，现为 {new}"}}


async def relay_attribution(
    db: AsyncSession, *, relay_agent: str, owner_quote: str, evidence_message_ids: Any, action: str,
    evidence_mail_ids: Any = None, requested_by: str | None = None,
) -> tuple[str, str]:
    """转交的依据与署名，按调用方明说的来源写，不默认算所有者的话。

    所有经外部会话的写入（更正、作废、补记、换票、给消息补记、待办转交）都在这里署名，各工具不自己拼。

    三种依据：值班自己重看的来源（群消息、邮件，``owner_quote`` 写一句核对结论）；
    ``requested_by="owner"``：所有者原话；其余 ``requested_by`` 写提单方（如“读方收口会话”“总管”），
    ``owner_quote`` 写那张单子的内容，署成“提单方的单子，由某会话执行”。没带来源也没说谁提的就拒收。

    返回 (编辑人, 原因)。来源消息、来源邮件都必须真实存在（邮件按邮件档案的编号认），凭据写进原因留痕。
    """

    agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
    ids = _evidence_ids(evidence_message_ids, "evidence_message_ids")
    mail_ids = _evidence_ids(evidence_mail_ids, "evidence_mail_ids")
    if not ids and not mail_ids:
        requester = str(requested_by or "").strip()
        if not requester or len(requester) > _REQUESTER_MAX_LENGTH:
            raise BusinessEditError(
                f"要写明这笔{action}是谁提的：所有者原话填 requested_by=owner，会话或值班的单子填提单方（不超过 40 字），"
                "凭来源核对的带来源消息号或邮件号", code="owner_relay_requester_missing")
        if requester.lower() == OWNER_REQUESTER:
            return f"{OWNER_AGENT_EDITOR_PREFIX}:{agent}", f"所有者经 {agent} 会话{action}，原话：{quote}"
        return f"{REQUEST_AGENT_EDITOR_PREFIX}:{agent}", f"{requester}的单子，由 {agent} 会话执行{action}：{quote}"
    basis = []
    if ids:
        # 消息口：来源模块依赖证据层，不能反过来直接引用，经来源模块登记的组合能力取（同 source_trace_service）。
        message_store = get_runtime_registry().resolve_capability("platform.source_ingress.composition", "message_store")
        found = set(await message_store.get_messages(ids))
        missing = [value for value in ids if value not in found]
        if missing:
            raise BusinessEditError(f"来源消息不存在：{missing}", code="evidence_message_missing")
        basis.append(f"来源消息 {','.join(map(str, ids))}")
    if mail_ids:
        mail_store = get_runtime_registry().resolve_capability("platform.source_ingress.composition", "mail_store")
        found = set(await mail_store.get_mails(mail_ids, with_body=False))
        missing = [value for value in mail_ids if value not in found]
        if missing:
            raise BusinessEditError(f"来源邮件不存在：{missing}", code="evidence_mail_missing")
        basis.append(f"来源邮件 {','.join(map(str, mail_ids))}")
    return (f"{EVIDENCE_AGENT_EDITOR_PREFIX}:{agent}", f"{agent} 凭{'、'.join(basis)} 核对后{action}：{quote}")


async def _owner_edit_replayed(
    db: AsyncSession, spec: DatasetSpec | None, row_id: int | str | None,
    preview: BusinessEditPreviewOut, expected_original: Mapping[str, Any],
    *, reason: str, editor: str, void: bool, patch: Mapping[str, Any],
) -> bool:
    if not (spec and spec.owner_replay and row_id is not None and editor and reason and expected_original):
        return False
    blocks = {item.code for item in preview.impacts if item.level == "block"}
    if blocks != {"original_stale"} and not (void and not patch and blocks == {"row_voided"}):
        return False
    normalized = None if void else preview.normalized_patch
    if not (void or normalized):
        return False
    return await spec.owner_replay(db, row_id, normalized, reason=reason, actor=editor)


async def relay_owner_business_edit(
    db: AsyncSession,
    *,
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any],
    expected_original: dict[str, Any],
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    apply: bool = False,
    acknowledge_warnings: bool = False,
    expected_preview_hash: str | None = None,
    void: bool = False,
    evidence_message_ids: list[int] | None = None,
    evidence_mail_ids: list[int] | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """所有者在外部 Agent 会话里明确说的已入账更正（``void=True``：作废这一行），原话转交页面更正的同一入口。

    只核对转交本身：Agent 名、所有者原话、所有者看到的原值与库里当前值一致；
    预览、联动、负责方更正与审计全部沿用 ``preview_business_edit`` / ``apply_business_edit``。
    编辑人记 ``owner_via_agent:<agent>``（``requested_by="owner"``），原因写入所有者原话；会话或值班按别人的单子办的
    记 ``agent_by_request:<agent>``，原因写提单方和单子内容；值班凭来源消息核对的（``evidence_message_ids``）
    编辑人记 ``agent_by_evidence:<agent>``，原因写来源消息号和核对结论。``apply=True`` 时调用方先开写事务
    （与页面路由相同，见 ``begin_write_transaction``）。执行必须带上预览返回的
    ``preview_hash``：当前预览（原值、规范化补丁、联动提示）变了就拒收。负责方确认已办过的更正只回读。
    写后在同一事务里
    回读目标行，所改字段与规范化补丁逐项一致才提交，否则整笔回滚。作废时补丁为空、原值必带，
    作废由 Owner 自己回读。
    """

    agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
    editor, basis = await relay_attribution(
        db, relay_agent=agent, owner_quote=quote, evidence_message_ids=evidence_message_ids,
        action="作废" if void else "更正", evidence_mail_ids=evidence_mail_ids, requested_by=requested_by)
    session_note = f"；会话 {str(relay_session_ref).strip()[:160]}" if str(relay_session_ref or "").strip() else ""
    reason = f"{basis}{session_note}"
    dataset_key, row_key, patch, expected_original = translate_retired_edit(
        dataset_key, row_key, patch, expected_original,
    )
    dataset_key = resolve_edit_dataset_key(dataset_key)
    spec = edit_dataset_specs().get(dataset_key)
    given_key = row_key
    row_key, patch = await own_refs(db, spec, row_key, patch, archived=True)
    # 给的是作废＋修订过的原单号（或换站前的原单号）时，入口认到的是现单：结果里写明“原单号 X，现为 Y”。
    current_ref = _current_ref_note(spec, given_key, row_key)
    if not isinstance(patch, dict) or (not patch and not void):
        raise BusinessEditError("更正内容不能为空", code="owner_relay_patch_empty")
    if void and patch:
        raise BusinessEditError("作废不能同时改字段", code="void_with_patch")
    if void and (not isinstance(expected_original, dict) or not expected_original):
        raise BusinessEditError("作废要带上所有者看到的原值", code="original_missing")
    checked_fields = sorted(expected_original) if void else sorted(patch)
    # 原值核对由编辑 Owner 统一做：所有者看到的原值和库里不一样就阻断。
    preview = await preview_business_edit(
        db, dataset_key=dataset_key, row_key=row_key, patch=patch, expected_original=expected_original, void=void,
        refs_owned=True,
    )
    block = next((item for item in preview.impacts if item.level == "block"), None)
    if apply and not void and block is not None and block.code == "original_stale" and spec is not None:
        row_id = _parse_row_id(spec, preview.row_key)
        if row_id is not None and await _owner_edit_replayed(
            db, spec, row_id, preview, expected_original, reason=reason, editor=editor, void=void, patch=patch,
        ):
            if not str(expected_preview_hash or "").strip():
                raise BusinessEditError("预览已经变化或没有先预览，请重新预览后再执行", code="owner_relay_preview_mismatch")
            persisted = await _edit_row_values(db, spec, row_id, fresh=True)
            if persisted is None or _seen_original_impacts(spec, preview.normalized_patch, persisted, preview.original_row):
                raise BusinessEditError(block.message, code=block.code)
            return {**current_ref,
                "mode": "apply",
                "replayed": True,
                "result": {"dataset_key": dataset_key, "row_key": row_key, "saved": True},
                "readback": {
                    field: _jsonable(_patch_field_value(spec, field, persisted, preview.normalized_patch))
                    for field in checked_fields
                },
                "readback_verified": True,
            }
    if block is not None and block.code in {"original_missing", "original_stale"}:
        raise BusinessEditError(block.message, code=block.code)
    current = preview.original_row or {}
    kinds = spec.comparison_kinds if spec is not None else {}
    preview_payload = preview.model_dump(mode="json")
    preview_hash = hashlib.sha256(
        json.dumps(
            {
                "dataset_key": dataset_key,
                "row_key": row_key,
                # 按字段类型归一：同一个数读成 100 或 100.0000000000 不算预览变了。
                "original": {
                    field: str(_seen_value(kinds.get(field), _patch_field_value(spec, field, current, preview.normalized_patch)
                                           if spec is not None else current.get(field)))
                    for field in checked_fields
                },
                "void": void,
                "normalized_patch": preview_payload.get("normalized_patch"),
                "impacts": [(item.get("level"), item.get("code")) for item in preview_payload.get("impacts") or []],
            },
            ensure_ascii=False, sort_keys=True, default=str,
        ).encode("utf-8")
    ).hexdigest()[:32]
    if not apply:
        return {**current_ref, "mode": "preview", "preview": preview_payload, "preview_hash": preview_hash}
    if str(expected_preview_hash or "").strip() != preview_hash:
        raise BusinessEditError("预览已经变化或没有先预览，请重新预览后再执行", code="owner_relay_preview_mismatch")
    spec = edit_dataset_specs()[dataset_key]
    row_id = _parse_row_id(spec, row_key)
    result = await apply_business_edit(
        db,
        dataset_key=dataset_key,
        row_key=row_key,
        patch=patch,
        expected_original=expected_original,
        reason=reason,
        editor=editor,
        acknowledge_warnings=acknowledge_warnings,
        commit=False,
        void=void,
        refs_owned=True,
    )
    if void:
        await db.commit()
        return {**current_ref,
            "mode": "apply",
            "result": result.model_dump(mode="json"),
            "readback": {"voided": True, "voided_by": "owner"},
            "readback_verified": True,
        }
    expected = preview.normalized_patch or {}
    read_id, read_key = row_id, row_key
    if spec.resolve_refs is not None:
        # 这次执行本身可能换了这一行的号（又作废＋修订了一次；写法改指另一家后行号跟着变）：回读前照入口同一个翻号
        # （数据集登记的 resolve_refs，按这一行的稳定身份认到它现在的号）重认一遍，按现在的号比，不拿旧号报“回读不一致”。
        read_key, expected = await own_refs(db, spec, row_key, dict(expected), archived=True)
        read_id = _parse_row_id(spec, read_key)
    persisted = await _edit_row_values(db, spec, read_id, fresh=True)
    kinds = spec.comparison_kinds
    # 按列类型比：库里的 836000.0000000000 与 836000 是同一个数。
    mismatched = sorted(
        field for field in patch
        if persisted is not None and field in expected and _seen_value(
            kinds.get(field), _patch_field_value(spec, field, persisted, expected))
        != _seen_value(kinds.get(field), expected.get(field))
    )
    if persisted is None or mismatched:
        await _readback_mismatch_exit(db, spec, _ReadbackMismatch(
            f"写后回读不一致（{', '.join(mismatched) or '目标行不存在'}）"))
    await db.commit()
    # 写完这一行换了号：结果里带“原单号 X，现为 Y”，以后按新号找、再改。
    return {**(_current_ref_note(spec, given_key, read_key) if read_key != row_key else current_ref),
        "mode": "apply",
        "result": result.model_dump(mode="json"),
        "readback": {field: _jsonable(_patch_field_value(spec, field, persisted, expected)) for field in sorted(patch)},
        "readback_verified": True,
    }


async def _owner_create(
    db: AsyncSession, *, dataset_key: str, values: dict[str, Any], reason: str, actor: str, rehearse: bool,
    request_ref: str | None = None,
) -> tuple[DatasetSpec, dict[str, Any], int, dict[str, Any]]:
    """交数据集登记的 ``owner_create`` 新建一行并回读所给字段；``rehearse`` 在保存点里建完即回滚（预览与执行同一口径）。"""

    spec = edit_dataset_specs().get(dataset_key)
    if spec is None:
        raise BusinessEditError(await edit_route_hint(db, dataset_key, ""), code="dataset_not_supported")
    if spec.owner_create is None:
        raise BusinessEditError(f"{dataset_key} 不支持补记新的", code="create_not_supported")
    _row, values = await own_refs(db, spec, "", values, archived=True)
    if spec.create_fields:
        # 负责方开新单写不进去的列：明确拒收，不静默丢（否则写后回读对不上整笔撤回，也说不清为什么）。
        later = sorted(set(values) & (spec.allowed_fields - spec.create_fields))
        if later:
            labels = "、".join(spec.field_labels_zh.get(field) or field for field in later)
            raise BusinessEditError(f"{labels}新建时写不进去，新建后再按“改”写", code="create_field_not_writable")
    checked = spec if not spec.create_fields else replace(
        spec, allowed_fields=spec.create_fields,
        required_fields=(spec.required_fields | spec.create_required_fields) & spec.create_fields,
        field_exceptions=MappingProxyType({}),
    )
    normalized, impacts = _validate_patch(checked, values, {})
    block = next((item for item in impacts if item.level == "block"), None)
    if block is not None:
        raise BusinessEditError(block.message, code=block.code)
    from contextlib import nullcontext

    # 预演走统一预演入口（先开写事务、保存点里只算不存、出来撤回）；执行时写事务由调用方先开。
    async with (_rehearsal(db) if rehearse else nullcontext()):
        from inspect import signature
        source_options = ({"request_ref": request_ref} if request_ref is not None
                          and "request_ref" in signature(spec.owner_create).parameters else {})
        try:
            created = await spec.owner_create(db, dict(normalized), reason=reason, actor=actor, **source_options)
        except Exception as exc:
            if (mismatch := _committed_mismatch(exc)) is not None:
                raise mismatch from exc
            if isinstance(exc, BusinessEditError):
                raise
            # 负责方或外部账本不收：页面、转交两条路一样回大白话（完整原因进日志）
            if not is_refusal(exc):
                raise
            raise BusinessEditError(refusal_reason(exc), code=str(getattr(exc, "code", "") or "owner_refused")[:80]) from exc
        row_id = created if spec.ref_rows else int(created)
        persisted = await _edit_row_values(db, spec, row_id) or {}
    kinds = spec.comparison_kinds
    mismatched = sorted(
        field for field in normalized
        if _seen_value(kinds.get(field), persisted.get(field))
        != _seen_value(kinds.get(field), normalized[field])
    )
    if not persisted or mismatched:
        raise _ReadbackMismatch(f"写后回读不一致（{', '.join(mismatched) or '新行不存在'}）",
                                row_id=row_id if persisted else None)
    return spec, normalized, row_id, {field: persisted.get(field) for field in sorted(normalized)}


async def relay_owner_business_create(
    db: AsyncSession,
    *,
    dataset_key: str,
    values: dict[str, Any],
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    apply: bool = False,
    expected_preview_hash: str | None = None,
    evidence_message_ids: list[int] | None = None,
    evidence_mail_ids: list[int] | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """所有者在外部 Agent 会话里明说、没有来源消息的一笔新业务，原话转交该数据 Owner 的录入入口新建。

    预览在保存点里真建一遍、回读后回滚，执行必须带预览的 ``preview_hash``（规范化内容或回读变了就拒收）；
    执行时写后回读所给字段逐项一致才提交，否则整笔回滚。编辑人和原因按依据署（见 ``relay_attribution``）。
    """

    agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
    editor, basis = await relay_attribution(
        db, relay_agent=agent, owner_quote=quote, evidence_message_ids=evidence_message_ids, action="补记",
        evidence_mail_ids=evidence_mail_ids, requested_by=requested_by)
    dataset_key = resolve_edit_dataset_key(dataset_key)
    if not isinstance(values, dict) or not values:
        raise BusinessEditError("补记内容不能为空", code="owner_relay_patch_empty")
    _spec, normalized, _row_id, readback = await _owner_create(
        db, dataset_key=dataset_key, values=values, reason=f"预览：{quote}", actor="preview", rehearse=True)
    preview_hash = hashlib.sha256(json.dumps(
        {"dataset_key": dataset_key, "create": normalized, "readback": readback},
        ensure_ascii=False, sort_keys=True, default=str,
    ).encode("utf-8")).hexdigest()[:32]
    session_note = f"；会话 {str(relay_session_ref).strip()[:160]}" if str(relay_session_ref or "").strip() else ""
    # 编辑人和原因交负责方写进新单（ERPNext 单据的评论），不另存处理记录。
    audit = {"editor": editor, "reason": f"{basis}{session_note}"}
    if not apply:
        return {"mode": "preview", "create": True, "normalized_values": normalized, "readback": readback,
                "preview_hash": preview_hash, "audit": audit}
    if str(expected_preview_hash or "").strip() != preview_hash:
        raise BusinessEditError("预览已经变化或没有先预览，请重新预览后再执行", code="owner_relay_preview_mismatch")
    try:
        spec, normalized, row_id, readback = await _owner_create(
            db, dataset_key=dataset_key, values=values, reason=f"{basis}{session_note}",
            actor=editor, rehearse=False)
    except _ReadbackMismatch as exc:
        await _readback_mismatch_exit(db, _spec, exc)
    except BusinessEditError:
        await db.rollback()
        raise
    row_key = row_key_for(spec, row_id)
    await db.commit()
    return {"mode": "apply", "create": True, "row_key": row_key, "readback": readback, "readback_verified": True}


async def apply_business_edit(
    db: AsyncSession,
    *,
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any],
    expected_original: Mapping[str, Any],
    reason: str | None,
    editor: str | None,
    acknowledge_warnings: bool,
    commit: bool = True,
    void: bool = False,
    refs_owned: bool = False,
) -> BusinessEditApplyOut:
    """页面、Agent 转交与各业务 Owner 共用的已入账更正入口（``void=True`` 为作废这一行）。

    ``expected_original`` 是修改前看到的原值（页面回传预览给的原值，转交带所有者看到的）；
    原值变了就拒收。``commit=True`` 时提交后按行号加新旧值身份重查关注；``commit=False``
    由调用方提交（转交通道写后回读后经同一个提交出口）。
    """
    if not isinstance(expected_original, Mapping):
        raise BusinessEditError("每个要改的字段都要带上修改前看到的原值", code="original_missing")
    dataset_key, row_key, patch, expected_original = translate_retired_edit(
        dataset_key, row_key, patch, expected_original,
    )
    if not refs_owned:
        row_key, patch = await own_refs(db, edit_dataset_specs().get(dataset_key), row_key, patch)
    # 保存时由下面的负责方调用本身把关（拦截原因原样带出），预览不再预演一遍。
    preview = await preview_business_edit(
        db, dataset_key=dataset_key, row_key=row_key, patch=patch, rehearse_document_edit=False,
        expected_original=expected_original, void=void, refs_owned=True,
    )
    editor = str(editor or "").strip()
    reason = str(reason or "").strip()
    spec = edit_dataset_specs().get(dataset_key)
    row_id = _parse_row_id(spec, row_key) if spec is not None else None

    if spec and spec.requires_content_digest and not preview.can_apply:
        raise BusinessEditError("配置已变化或已处理，请刷新后重新预览", code="stale_config")
    replayed = False
    if not preview.can_apply:
        blocks = [item for item in preview.impacts if item.level == "block"]
        replayed = await _owner_edit_replayed(
            db, spec, row_id, preview, expected_original, reason=reason, editor=editor, void=void, patch=patch,
        )
        if replayed:
            preview = preview.model_copy(update={
                "can_apply": True, "impacts": [item for item in preview.impacts if item.level != "block"],
                "original_row": dict(expected_original),
            })
        else:
            if not blocks:
                raise BusinessEditError("保存被规则拦截")
            raise BusinessEditError(blocks[0].message, code=blocks[0].code)
    if any(item.level == "warn" for item in preview.impacts) and not acknowledge_warnings:
        raise BusinessEditError("存在联动影响，需要确认后再保存")
    if not editor:
        raise BusinessEditError("保存必须写明编辑人", code="editor_required")
    if not reason:
        raise BusinessEditError("保存必须写明修改原因", code="reason_required")
    if row_id is None:
        raise BusinessEditError("行号格式不正确")

    now = utc_now()
    if replayed:
        pass  # The Owner already saved the exact target.
    elif void:
        if spec.owner_void is None:  # 预览已拦；这里防御直接调用。
            raise BusinessEditError(_void_unsupported_message(spec), code="void_not_supported")
        await _owner_write(db, spec, lambda: spec.owner_void(db, row_id, reason=reason, actor=editor))
    else:
        if spec.owner_edit is None:  # 预览已拦；这里防御直接调用。
            raise BusinessEditError(_NO_OWNER_MESSAGE, code="row_without_document")
        await _owner_write(db, spec, lambda: spec.owner_edit(
            db, row_id, dict(preview.normalized_patch), reason=reason, actor=editor,
            **({"expected_digest": expected_original["content_digest"]} if spec.requires_content_digest else {})))
    # 不再另存一份更正记录：改前改后由 ERPNext 保存时自己记修改记录，谁、为什么改由负责方写进那张单的评论。
    # 重交同一份更正时负责方认出已办过，这里不再写任何东西。
    saved_at, saved_editor, saved_reason, saved_impacts = (
        now, editor, reason, [item.model_dump() for item in preview.impacts])
    if commit:
        await db.commit()
    return BusinessEditApplyOut(
        dataset_key=dataset_key,
        row_key=row_key,
        saved=True,
        live_saved_at=saved_at,
        preview=preview,
        edit_meta=BusinessEditMetaOut(
            dataset_key=dataset_key,
            row_key=row_key,
            has_override=True,
            editor=saved_editor,
            reason=saved_reason,
            updated_at=saved_at,
            impacts=saved_impacts,
        ),
    )


async def apply_business_overrides(
    db: AsyncSession,
    *,
    dataset_key: str,
    rows: list[dict[str, Any]],
    row_key_getter: Any,
) -> list[dict[str, Any]]:
    if not rows:
        return rows
    keys = [row_key_getter(row) for row in rows]
    keys = [key for key in keys if key]
    if not keys:
        return rows
    _ = db
    for row in rows:
        key = row_key_getter(row)
        row["edit_meta"] = BusinessEditMetaOut(
            dataset_key=dataset_key,
            row_key=key,
            has_override=False,
        ).model_dump(mode="python")
    return rows


# 最近人工修改记录（只读公开面）：事实来自单据内核留痕（更正版本 + 提交后改字段关联），
# 中文名与字段名由各模块在 DatasetSpec / DocumentTypeSpec 登记；没有中文名的字段不输出。
RECENT_EDIT_DAYS = 30
RECENT_EDIT_LIMIT = 500


def _recent_edit_text(value: Any) -> str:
    """修改记录展示值：数字去掉多余小数零，其余原样字符串。"""

    text = str(value if value is not None else "").strip()
    if not text:
        return ""
    try:
        return canonical_decimal_text(Decimal(text), signed_zero=True)
    except (InvalidOperation, ValueError):
        return text


def _recent_edit_changes(
    spec: DatasetSpec | None, original: Mapping[str, Any], patch: Mapping[str, Any]
) -> list[dict[str, Any]]:
    """补丁里属于该数据集可编辑字段、且与原值不同的字段（中文标签，数值去零）。"""

    labels = spec.field_labels_zh if spec is not None else {}
    changes: list[dict[str, Any]] = []
    for field, after in sorted(patch.items()):
        if field not in labels or (spec is not None and field not in spec.allowed_fields):
            continue
        before = original.get(field)
        if _comparable(before) == _comparable(after):
            continue
        changes.append(
            {
                "field": field,
                "label": labels[field],
                "before": _recent_edit_text(before) if before is not None else None,
                "after": _recent_edit_text(after),
            }
        )
    return changes


def _recent_edit_identity(row_key: str | None, original: Mapping[str, Any], patch: Mapping[str, Any]) -> list[str]:
    """一条修改记录的主体身份键：row_key + 原行/补丁里的晶体号与客户 PO 号。"""

    keys = {f"row_key:{row_key}"} if row_key else set()
    for source in (original, patch):
        for identity_field, identity_key in (("crystal_id", "crystal_id"), ("customer_po_number", "po_number")):
            value = str(source.get(identity_field) or "").strip()
            if value:
                keys.add(f"{identity_key}:{value}")
    return sorted(keys)


async def recent_business_edit_records(
    db: AsyncSession, *, days: int = RECENT_EDIT_DAYS, limit: int = RECENT_EDIT_LIMIT,
    identities: set[str] | None = None,
) -> list[dict[str, Any]]:
    """最近 ``days`` 天的人工修改记录（只读，最新在前，每个来源上限 ``limit`` 次修改）。

    事实来自单据内核留痕（更正版本、提交后改字段），加上切内核前保留下来的老页面
    覆盖层（status 非 document；document 状态的已被内核版本覆盖，跳过避免重复），
    再合并各模块登记的修改记录表来源（如销售定价修订表，自带改前值；它们覆盖的
    update_after_submit 补丁键的内核关联不再输出）。
    给异常视图这类消费方一次批量取用：每条带主体身份键（row_key / crystal_id /
    po_number），消费方按条目主体身份交集匹配后挂到自己的返回行上。
    """

    from backend.kernel.runtime.public import document_catalog, document_edit_history

    if identities is not None and not identities:
        return []
    selected = {"row_key": set(), "batch_id": set(), "crystal_id": set(), "po_number": set()}
    for identity in identities or ():
        kind, _, value = identity.partition(":")
        if kind in selected and value:
            selected[kind].add(value)
    specs = edit_dataset_specs()
    tables = {spec.rows.table: (key, spec) for key, spec in specs.items()}
    catalog = document_catalog()
    # 模块登记的修改记录表来源：被它们覆盖（带改前值）的 update_after_submit 关联不再输出。
    sources = _recent_edit_sources()
    covered_patch_keys: frozenset[str] = frozenset().union(
        *(source.covers_patch_keys for source in sources)
    ) if sources else frozenset()
    records: list[dict[str, Any]] = []
    document_filters = {}
    if identities is not None:
        row_refs = {
            (table, int(row_id)) for table, (_, spec) in tables.items()
            for key in selected["row_key"] if key.startswith(f"{spec.row_prefix}:")
            if (row_id := _parse_row_id(spec, key)) is not None and str(row_id).isdigit()
        }
        document_filters = {"row_refs": row_refs, "batch_ids": selected["batch_id"] | selected["crystal_id"],
                            "po_numbers": selected["po_number"]}
    for item in await document_edit_history(db, days=days, limit=limit, **document_filters):
        if item.kind == "after_submit" and covered_patch_keys.intersection(item.patch_keys):
            continue
        doc_spec = catalog.spec_for(item.doc_type)
        labels = doc_spec.field_labels_zh if doc_spec is not None else {}
        changes = [
            {
                "field": change.field,
                "label": labels[change.field],
                "before": _recent_edit_text(change.before) if change.before is not None else None,
                "after": _recent_edit_text(change.after),
            }
            for change in item.changes
            if change.field in labels
        ]
        if not item.changes:
            # 内容没变（重过账等）：不是修改，不返回。
            continue
        if not changes:
            # 有内容改动但没有一个字段有中文名：仍返回，改动给一条兜底文案。
            changes = [{"field": "__other__", "label": "其他内容", "before": None, "after": "有改动"}]
        identity: set[str] = set()
        row_key: str | None = None
        for table, row_id in item.row_refs:
            matched = tables.get(table)
            if matched is None:
                continue
            row_key = row_key or row_key_for(matched[1], row_id)
            identity.add(f"row_key:{row_key_for(matched[1], row_id)}")
        identity.update(f"batch_id:{value}" for value in item.batch_ids)
        identity.update(f"crystal_id:{value}" for value in item.batch_ids)
        identity.update(f"po_number:{value}" for value in item.po_numbers)
        records.append(
            {
                "edited_at": _jsonable(item.at),
                "editor": item.actor,
                "reason": item.reason,
                "dataset_key": item.doc_type,
                "dataset_label": (doc_spec.label_zh if doc_spec is not None else "") or item.doc_type,
                "row_key": row_key,
                "identity": sorted(identity),
                "changes": changes,
            }
        )
    cutoff = utc_now() - timedelta(days=int(days))
    for source in sources:
        provided = await source.provider(db, cutoff, int(limit), identities=identities)
        records.extend(provided if isinstance(provided, list) else [])
    # 各来源已各自按修改次数取最近 ``limit`` 次；这里只排序不再按条截断，
    # 免得一次逐块补登拆出的几百条挤掉更早的其他修改。
    records.sort(key=lambda record: str(record["edited_at"] or ""), reverse=True)
    if identities is not None:
        return [record for record in records if identities.intersection(record["identity"])]
    return records


def _comparable(value: Any) -> Any:
    """比较覆盖值与正式行现值：数字按数值、日期按 YYYY-MM-DD、空串等同空。"""

    value = _jsonable(value)
    if value in ("", None):
        return None
    text = str(value).strip()
    if DATE_RE.match(text[:10]) and (len(text) == 10 or "T" in text or " " in text):
        return text[:10]
    try:
        return finite_decimal(canonical_decimal_text(Decimal(text), notation="normalized", signed_zero=True))
    except (InvalidOperation, ValueError):
        return text


async def relay_owner_business_replace(
    db: AsyncSession,
    *,
    dataset_key: str,
    row_key: str,
    patch: dict[str, Any],
    expected_original: dict[str, Any],
    owner_quote: str,
    relay_agent: str,
    relay_session_ref: str | None = None,
    apply: bool = False,
    expected_preview_hash: str | None = None,
    evidence_message_ids: list[int] | None = None,
    evidence_mail_ids: list[int] | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """“换一张票”：原地改不了的（票号、票面金额），作废旧的、按新值重录一张，一次预览、执行、回读办完。

    销售、采购等各类共用这一处：原值核对、预览（保存点里真换一遍再回滚）、预览指纹、写后回读、处理记录都在这里；
    怎么作废、怎么重录交给数据集登记的负责方（``owner_replace``），挂着别的单据的由负责方拦住（先撤挂）。
    """

    agent, quote = owner_relay_identity(relay_agent=relay_agent, owner_quote=owner_quote)
    editor, basis = await relay_attribution(
        db, relay_agent=agent, owner_quote=quote, evidence_message_ids=evidence_message_ids, action="换票",
        evidence_mail_ids=evidence_mail_ids, requested_by=requested_by)
    dataset_key = resolve_edit_dataset_key(dataset_key)
    spec = edit_dataset_specs().get(dataset_key)
    if spec is None or spec.owner_replace is None:
        raise BusinessEditError("这类数据不能换票，请走它自己的更正入口", code="replace_not_supported")
    if not isinstance(patch, dict) or not patch:
        raise BusinessEditError("换票要写明新票的哪些值不一样", code="owner_relay_patch_empty")
    unknown = sorted(set(patch) - set(spec.replace_fields))
    if unknown:
        raise BusinessEditError(f"这些字段不能换：{', '.join(unknown)}", code="replace_field_not_allowed")
    row_key, _values = await own_refs(db, spec, row_key, {}, archived=True)
    normalized = {field: _normalize_value(field, value, spec.replace_fields[field]) for field, value in patch.items()}
    row_id = _parse_row_id(spec, row_key)
    if row_id is None:
        raise BusinessEditError("行号格式不正确", code="invalid_row_key")
    original = await _edit_row_values(db, spec, row_id)
    if original is None:
        raise BusinessEditError("live 库里找不到这条业务行", code="row_missing")
    if not isinstance(expected_original, dict) or set(expected_original) < set(patch):
        raise BusinessEditError("换掉的每个字段都要带上看到的原值", code="original_missing")
    kinds = {**spec.field_kinds, **spec.replace_fields, **spec.row_field_kinds}
    stale = sorted(field for field, seen in expected_original.items()
                   if _seen_value(kinds.get(field), original.get(field)) != _seen_value(kinds.get(field), seen))
    if stale:
        raise BusinessEditError(f"原值已经变了（{', '.join(stale)}），请重新看过再换", code="original_stale")
    session_note = f"；会话 {str(relay_session_ref).strip()[:160]}" if str(relay_session_ref or "").strip() else ""
    reason = f"{basis}{session_note}"
    evidence = list(evidence_message_ids or [])

    async def replace_once(actor: str, why: str) -> tuple[str, dict[str, Any]]:
        new_id = await spec.owner_replace(db, row_id, dict(normalized), reason=why, actor=actor,
                                          evidence_message_ids=evidence)
        new_key = row_key_for(spec, new_id)
        readback = await _edit_row_values(db, spec, new_id, fresh=True) if new_id is not None else None
        if readback is None or any(_seen_value(kinds.get(field), readback.get(field))
                                   != _seen_value(kinds.get(field), value) for field, value in normalized.items()):
            raise _ReadbackMismatch("换票后回读不一致", row_id=new_id)
        try:
            old_left = await _edit_row_values(db, spec, row_id, fresh=True)
        except (LookupError, ValueError, DocumentKernelError):
            old_left = None                  # 旧票已作废：按有效单据找不到它了
        if old_left is not None and old_left.get("status") not in (None, "reversed"):
            raise _ReadbackMismatch("换票后旧票仍有效", row_id=new_id)
        return new_key, {field: _jsonable(readback.get(field)) for field in normalized}

    from backend.kernel.runtime.public import DocumentKernelError

    try:
        async with _rehearsal(db):
            _new_key, readback = await replace_once("preview", f"预览：{quote}")
    except DocumentKernelError as exc:
        raise BusinessEditError(f"换票被拦截：{refusal_reason(exc)}", code=exc.code) from exc
    finally:
        await spec.rows(db, row_id, fresh=True)
    preview_hash = hashlib.sha256(json.dumps(
        {"dataset_key": dataset_key, "row_key": row_key, "replace": normalized,
         "original": {field: str(_seen_value(kinds.get(field), original.get(field))) for field in sorted(expected_original)},
         "readback": readback},
        ensure_ascii=False, sort_keys=True, default=str,
    ).encode("utf-8")).hexdigest()[:32]
    if not apply:
        return {"mode": "preview", "replace": True, "original_row": _jsonable(original), "normalized_values": normalized,
                "readback": readback, "preview_hash": preview_hash}
    if str(expected_preview_hash or "").strip() != preview_hash:
        raise BusinessEditError("预览已经变化或没有先预览，请重新预览后再执行", code="owner_relay_preview_mismatch")
    try:
        new_key, readback = await replace_once(editor, reason)
    except _ReadbackMismatch as exc:
        await _readback_mismatch_exit(db, spec, exc)
    except (BusinessEditError, DocumentKernelError):
        await db.rollback()
        raise
    await db.commit()
    return {"mode": "apply", "replace": True, "old_row_key": row_key, "row_key": new_key, "readback": readback,
            "readback_verified": True}


async def run_owner_correction_relay(
    session_factory: Any,
    *,
    dataset_key: str,
    row_key: str = "",
    patch: dict[str, Any] | None = None,
    expected_original: dict[str, Any] | None = None,
    owner_quote: str,
    relay_agent: str = "",
    relay_session_ref: str | None = None,
    mode: str = "preview",
    expected_preview_hash: str | None = None,
    acknowledge_warnings: bool = False,
    void: bool = False,
    create: bool = False,
    replace: bool = False,
    use_current_names: bool = False,
    evidence_message_ids: list[int] | None = None,
    evidence_mail_ids: list[int] | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    """统一更正/补建/作废/换票的事务编排入口（MCP 与云端值班台进程内直调共用）。"""

    from contextlib import nullcontext

    from backend.database import begin_write_transaction
    from backend.kernel.runtime.public import current_names

    if mode not in {"preview", "apply"}:
        raise BusinessEditError("mode must be preview or apply", code="mode_invalid")
    if not str(owner_quote or "").strip():
        raise BusinessEditError(
            "owner_quote must carry the owner's own words, or with evidence_message_ids / evidence_mail_ids your finding",
            code="quote_missing",
        )
    if mode == "apply" and not str(expected_preview_hash or "").strip():
        raise BusinessEditError(
            "run mode=preview first and pass its preview_hash as expected_preview_hash",
            code="preview_required",
        )
    # current_names=true：给的单号是从新站现读的（查账工具、页面），原样用，不按换站前的“原正式站单号”再翻；
    # 不给就照旧按原单号认（值班续办老单）。两种都有的号（现单号恰是别的单的原单号）只有这样才认得到现单。
    with current_names() if use_current_names else nullcontext():
        async with session_factory() as session:
            if mode == "apply":
                await begin_write_transaction(session)
            try:
                if replace:
                    result = await relay_owner_business_replace(
                        session,
                        dataset_key=str(dataset_key or ""),
                        row_key=str(row_key or ""),
                        patch=dict(patch or {}),
                        expected_original=dict(expected_original or {}),
                        owner_quote=str(owner_quote or ""),
                        relay_agent=str(relay_agent or ""),
                        relay_session_ref=str(relay_session_ref or "") or None,
                        apply=mode == "apply",
                        expected_preview_hash=str(expected_preview_hash or "") or None,
                        evidence_message_ids=list(evidence_message_ids or []),
                        evidence_mail_ids=list(evidence_mail_ids or []),
                        requested_by=str(requested_by or "") or None,
                    )
                elif create:
                    result = await relay_owner_business_create(
                        session,
                        dataset_key=str(dataset_key or ""),
                        values=dict(patch or {}),
                        owner_quote=str(owner_quote or ""),
                        relay_agent=str(relay_agent or ""),
                        relay_session_ref=str(relay_session_ref or "") or None,
                        apply=mode == "apply",
                        expected_preview_hash=str(expected_preview_hash or "") or None,
                        evidence_message_ids=list(evidence_message_ids or []),
                        evidence_mail_ids=list(evidence_mail_ids or []),
                        requested_by=str(requested_by or "") or None,
                    )
                else:
                    result = await relay_owner_business_edit(
                        session,
                        dataset_key=str(dataset_key or ""),
                        row_key=str(row_key or ""),
                        patch=dict(patch or {}),
                        expected_original=dict(expected_original or {}),
                        owner_quote=str(owner_quote or ""),
                        relay_agent=str(relay_agent or ""),
                        relay_session_ref=str(relay_session_ref or "") or None,
                        apply=mode == "apply",
                        acknowledge_warnings=bool(acknowledge_warnings),
                        expected_preview_hash=str(expected_preview_hash or "") or None,
                        void=bool(void),
                        evidence_message_ids=list(evidence_message_ids or []),
                        evidence_mail_ids=list(evidence_mail_ids or []),
                        requested_by=str(requested_by or "") or None,
                    )
            except BusinessEditError:
                await session.rollback()
                raise
            if mode == "preview":
                await session.rollback()
    return result
