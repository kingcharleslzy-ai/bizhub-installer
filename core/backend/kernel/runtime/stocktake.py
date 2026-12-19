"""通用盘点单：盘点日期 · 范围 · 行（实盘 / 系统快照 / 差异）· 盘完怎么用。

本模块只放通用机制，范围、行、单位、模式和生效日期规则全部来自接入方配置
（``StocktakeScope``），不出现任何公司字面值。

- 存储：``inventory_stocktake_records``，一条记录 = 一个范围在一个盘点日的一张单；
  同一范围同一天再存更新同一条，历史原样保留。
- 行：固定行（配置列出全部行键）或开放行（行键由配置的校验函数归一，如规格）；
  每行一到多格数量（``StocktakeColumn``），每格可带系统数快照并计入差异。
- 每行“盘完怎么用”：``compare_only`` 只对比不改账；``adopt_actual`` 以实盘为准，
  实盘作新起点。
- 每本库存账以 ``StocktakeLedger`` 接入，只回答：这一范围各行系统现在有多少（按生效
  日期）、某行系统在库编号（可选）、以实盘为准时怎么改起点（可选）。改起点由该账自己的
  Owner 执行，本模块不直接写别人的账。
- 按编号核对的证据结构（系统在库编号、勾到的编号、手工补录编号）由
  ``StocktakeCodeEvidence`` 承载，范围开启 ``code_check`` 后随行保存；系统在库编号清单
  每项 ``{"code", "detail"}``（detail 是给人看的说明，如重量）。
- 合计格（``StocktakeColumn.sum_of``）：实盘 = 几格分项之和，由本模块算，只有合计和系统数比。
- 可省略行（``StocktakeLine.optional``）：系统里没有时页面可不列，保存时可省略。
- 接入方的系统数行可带 ``estimate``（如 ``{"per_unit": 均重, "unit": "克", "label": "推算克重"}``），
  页面据此标出“按实盘推算”的量；本模块原样透传。
"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Callable, Iterable, Mapping, Protocol, Sequence
from zoneinfo import ZoneInfo

from sqlalchemy.ext.asyncio import AsyncSession

from backend.timeutils import utc_now

from backend.kernel.runtime.quantity_parser import canonical_decimal_text

MODE_COMPARE_ONLY = "compare_only"
MODE_ADOPT_ACTUAL = "adopt_actual"
STOCKTAKE_MODES = (MODE_COMPARE_ONLY, MODE_ADOPT_ACTUAL)

EFFECTIVE_SAME_DAY = "same_day"
EFFECTIVE_PREVIOUS_DAY = "previous_day"
STOCKTAKE_EFFECTIVE_RULES = (EFFECTIVE_SAME_DAY, EFFECTIVE_PREVIOUS_DAY)

STOCKTAKE_SHEET_TABLE = "inventory_stocktake_records"

_INTEGER_TEXT_RE = re.compile(r"^(?:0|[1-9][0-9]*)$")
_DECIMAL_TEXT_RE = re.compile(r"^(?:0|[1-9][0-9]*)(?:\.[0-9]+)?$")


class StocktakeSystemUnavailable(RuntimeError):
    """The ledger cannot answer a complete system snapshot right now."""


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StocktakeColumn:
    """一行里的一格数量。``key`` 为空时字段名是 ``actual`` / ``system``。"""

    key: str = ""
    label: str = "实盘数"
    required: bool = True
    snapshot: bool = True  # 保存系统数快照并计入差异
    allow_decimal: bool = False
    keep_when_omitted: bool = False  # 非必填格省略时沿用同一张单里已存的值
    sum_of: tuple[str, ...] = ()  # 合计格：实盘 = 这几格之和（由本模块算，不收录入值）

    @property
    def actual_field(self) -> str:
        return f"{self.key}_actual" if self.key else "actual"

    @property
    def system_field(self) -> str:
        return f"{self.key}_system" if self.key else "system"

    def describe(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "actual_field": self.actual_field,
            "system_field": self.system_field,
            "required": self.required,
            "snapshot": self.snapshot,
            "allow_decimal": self.allow_decimal,
            "sum_of": list(self.sum_of),
        }


@dataclass(frozen=True)
class StocktakeLine:
    key: str
    label: str
    mode: str = MODE_COMPARE_ONLY  # 以实盘为准改起点须由接入方明确配置
    presentation: Mapping[str, Any] = field(default_factory=dict)
    optional: bool = False  # 系统里没有时可不列、保存时可省略
    columns: tuple[StocktakeColumn, ...] = ()  # 行级数量格，省略时沿用范围配置

    def describe(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "mode": self.mode,
            "optional": self.optional,
            "presentation": dict(self.presentation),
            **({"columns": [column.describe() for column in self.columns]} if self.columns else {}),
        }


@dataclass(frozen=True)
class StocktakeTiming:
    """一种盘点方式：``source_kind`` 与它的生效日期规则。"""

    source_kind: str
    effective: str
    label: str

    def effective_date(self, stocktake_date: date) -> date:
        if self.effective == EFFECTIVE_PREVIOUS_DAY:
            return stocktake_date - timedelta(days=1)
        return stocktake_date

    def describe(self) -> dict[str, Any]:
        return {"source_kind": self.source_kind, "effective": self.effective, "label": self.label}


@dataclass(frozen=True)
class StocktakeCodeEvidence:
    """按编号核对的证据：系统在库编号、勾到的编号、手工补录编号。"""

    system_codes: tuple[str, ...] = ()
    checked_codes: tuple[str, ...] = ()
    manual_codes: tuple[str, ...] = ()

    @staticmethod
    def _codes(value: Any, label: str) -> tuple[str, ...]:
        if value in (None, ""):
            return ()
        if not isinstance(value, (list, tuple)):
            raise ValueError(f"{label} 必须是编号列表")
        codes: list[str] = []
        for item in value:
            code = str(item or "").strip()
            if not code:
                raise ValueError(f"{label} 不能有空编号")
            if code in codes:
                raise ValueError(f"{label} 编号重复：{code}")
            codes.append(code)
        return tuple(codes)

    @classmethod
    def from_payload(cls, value: Any) -> "StocktakeCodeEvidence":
        if not isinstance(value, Mapping):
            raise ValueError("编号核对证据格式不对")
        evidence = cls(
            system_codes=cls._codes(value.get("system"), "系统在库编号"),
            checked_codes=cls._codes(value.get("checked"), "勾到的编号"),
            manual_codes=cls._codes(value.get("manual"), "手工补录编号"),
        )
        unknown = set(evidence.checked_codes) - set(evidence.system_codes)
        if unknown:
            raise ValueError(f"勾到的编号不在系统清单中：{'、'.join(sorted(unknown))}")
        overlap = set(evidence.checked_codes) & set(evidence.manual_codes)
        if overlap:
            raise ValueError(f"手工补录编号与勾到的编号重复：{'、'.join(sorted(overlap))}")
        return evidence

    @property
    def counted_codes(self) -> tuple[str, ...]:
        return self.checked_codes + self.manual_codes

    @property
    def missing_codes(self) -> tuple[str, ...]:
        counted = set(self.counted_codes)
        return tuple(code for code in self.system_codes if code not in counted)

    @property
    def extra_codes(self) -> tuple[str, ...]:
        system = set(self.system_codes)
        return tuple(code for code in self.counted_codes if code not in system)

    def to_payload(self) -> dict[str, list[str]]:
        return {
            "system": list(self.system_codes),
            "checked": list(self.checked_codes),
            "manual": list(self.manual_codes),
        }


@dataclass(frozen=True)
class StocktakeSheet:
    """交给接入方“以实盘为准”的一张已保存盘点单（只含以实盘为准的行）。"""

    record_id: int
    scope: "StocktakeScope"
    stocktake_date: date
    effective_date: date
    source_kind: str
    rows: tuple[dict[str, Any], ...]
    notes: str | None


class StocktakeLedger(Protocol):
    """一本库存账接入盘点单。

    必需：``ledger_tables`` 与 ``system_lines``。可选方法按需实现：
    ``system_codes(db, *, scope, line_key, effective_date) -> list[str]``、
    ``adopt_actual(db, sheet) -> dict``（由该账自己的 Owner 改起点，返回并入单据摘要的回读）、
    ``legacy_sheets(db, *, scope, start, end, saved_dates) -> list[dict]``（该账里早于盘点单的历史盘点）。
    """

    ledger_tables: tuple[str, ...]

    async def system_lines(
        self, db: Any, *, scope: "StocktakeScope", effective_date: date
    ) -> list[dict[str, Any]]:
        """每行 ``{"key": 行键, <system_field>: 数, "trace_ref": 可选}``。"""


@dataclass(frozen=True)
class StocktakeScope:
    """一个盘点范围的全部配置。``lines`` 为空或 ``open_lines`` 时行键开放。"""

    scope_id: str
    label: str
    unit: str
    timings: tuple[StocktakeTiming, ...]
    columns: tuple[StocktakeColumn, ...] = (StocktakeColumn(),)
    lines: tuple[StocktakeLine, ...] = ()
    open_lines: bool = False
    line_field: str = "key"
    line_noun: str = "盘点项"
    normalize_line_key: Callable[[Any], str] | None = None
    open_line_mode: str = MODE_COMPARE_ONLY
    code_check: bool = False
    ledger: Any = None
    presentation: Mapping[str, Any] = field(default_factory=dict)
    code_count_matches_system: bool = False
    prefill_source: Callable[..., Any] | None = None

    def __post_init__(self) -> None:
        if not self.scope_id or not self.timings or not self.columns:
            raise ValueError("stocktake scope needs an id, timings and columns")
        if not self.open_lines and not self.lines:
            raise ValueError(f"{self.scope_id}: fixed stocktake scope needs lines")
        if self.open_lines and self.normalize_line_key is None:
            raise ValueError(f"{self.scope_id}: open stocktake lines need a key normalizer")
        modes = {line.mode for line in self.lines} | ({self.open_line_mode} if self.open_lines else set())
        if not modes <= set(STOCKTAKE_MODES):
            raise ValueError(f"{self.scope_id}: unknown stocktake mode")
        if any(timing.effective not in STOCKTAKE_EFFECTIVE_RULES for timing in self.timings):
            raise ValueError(f"{self.scope_id}: unknown effective rule")
        if MODE_ADOPT_ACTUAL in modes and not callable(getattr(self.ledger, "adopt_actual", None)):
            raise ValueError(f"{self.scope_id}: adopt_actual lines need a ledger that can adopt")
        if len({column.key for column in self.columns}) != len(self.columns):
            raise ValueError(f"{self.scope_id}: duplicate stocktake columns")
        summed = {column.key for column in self.columns if not column.sum_of}
        for column in self.columns:
            if column.sum_of and not set(column.sum_of) <= summed:
                raise ValueError(f"{self.scope_id}: sum column {column.key or 'actual'} needs plain columns")

    # -- 日期 --------------------------------------------------------------

    def resolve_timing(
        self, stocktake_date: date, effective_date: date | None, source_kind: Any
    ) -> tuple[StocktakeTiming, date]:
        kind = str(source_kind or self.timings[0].source_kind).strip()
        timing = next((item for item in self.timings if item.source_kind == kind), None)
        if timing is None:
            raise ValueError(f"{self.label} 不支持 source_kind={kind}")
        derived = timing.effective_date(stocktake_date)
        if effective_date is not None and effective_date != derived:
            raise ValueError(f"{self.label} effective_date 必须为 {derived.isoformat()}")
        return timing, derived

    def effective_date_for(self, stocktake_date: date, source_kind: Any) -> date:
        return self.resolve_timing(stocktake_date, None, source_kind)[1]

    # -- 行 ----------------------------------------------------------------

    def line_mode(self, key: str) -> str:
        for line in self.lines:
            if line.key == key:
                return line.mode
        return self.open_line_mode

    def columns_for(self, key: str) -> tuple[StocktakeColumn, ...]:
        return next((line.columns for line in self.lines if line.key == key and line.columns), self.columns)

    def _line_label(self, key: str) -> str:
        return next((line.label for line in self.lines if line.key == key), key)

    def _row_key(self, row: Mapping[str, Any]) -> str:
        raw = row.get(self.line_field)
        if self.open_lines:
            key = str(self.normalize_line_key(raw) or "")  # type: ignore[misc]
            if not key:
                raise ValueError(f"{self.label}缺少{self.line_noun}")
            return key
        key = str(raw or "").strip()
        if key not in {line.key for line in self.lines}:
            raise ValueError(f"{self.label}包含未知{self.line_noun}：{key or '空'}")
        return key

    def normalize_rows(
        self,
        rows: Iterable[Mapping[str, Any]],
        *,
        kept_rows: Sequence[Mapping[str, Any]] = (),
    ) -> list[dict[str, Any]]:
        """Validate one sheet and return its canonical rows (the only write-side check)."""

        incoming = [dict(row) for row in rows]
        if not incoming:
            raise ValueError(f"{self.label} 至少需要一条盘点数据")
        kept_by_key = {str(row.get(self.line_field) or ""): row for row in kept_rows}
        seen: set[str] = set()
        canonical_rows: list[dict[str, Any]] = []
        for row in incoming:
            key = self._row_key(row)
            if key in seen:
                raise ValueError(f"{self.label}{self.line_noun}重复：{key}")
            seen.add(key)
            line_label = self._line_label(key)
            canonical: dict[str, Any] = {self.line_field: key}
            if not self.open_lines:
                canonical["label"] = line_label
                canonical["unit"] = self.unit
            columns = self.columns_for(key)
            for column in columns:
                prefix = f"{self.label} {line_label} {column.label}"
                if column.sum_of:
                    pass  # 合计格的实盘在下面按分项算
                elif column.required or column.actual_field in row:
                    canonical[column.actual_field] = _quantity(
                        row.get(column.actual_field), allow_decimal=column.allow_decimal, field_label=prefix
                    )
                elif column.keep_when_omitted:
                    kept = (kept_by_key.get(key) or {}).get(column.actual_field)
                    if kept not in (None, "") and _comparable(kept) > 0:
                        canonical[column.actual_field] = kept
                if column.snapshot and column.system_field in row:
                    canonical[column.system_field] = _quantity(
                        row.get(column.system_field),
                        allow_decimal=column.allow_decimal,
                        field_label=f"{self.label} {line_label} {column.label}系统数",
                    )
            for column in columns:
                if column.sum_of:
                    total = sum(
                        (_comparable(canonical.get(part.actual_field)) for part in columns if part.key in column.sum_of),
                        Decimal(0),
                    )
                    canonical[column.actual_field] = _quantity(
                        canonical_decimal_text(total, signed_zero=True),
                        allow_decimal=column.allow_decimal,
                        field_label=f"{self.label} {line_label} {column.label}",
                    )
            if self.code_check and row.get("codes") not in (None, ""):
                canonical["codes"] = StocktakeCodeEvidence.from_payload(row.get("codes")).to_payload()
                if self.code_count_matches_system:
                    column = next((column for column in columns if column.sum_of), columns[0])
                    system = canonical.get(column.system_field)
                    if system is None or _comparable(system) != len(canonical["codes"]["system"]):
                        raise ValueError("系统数与编号清单条数不一致，请重新读取系统数后核对")
            if row.get('code_confirmation') is not None:
                canonical['code_confirmation'] = row['code_confirmation']
            note = str(row.get("note") or "").strip()
            if note:
                canonical["note"] = note
            canonical_rows.append(canonical)
        if not self.open_lines:
            missing = sorted({line.key for line in self.lines if not line.optional} - seen)
            if missing:
                raise ValueError(f"{self.label}缺少{self.line_noun}：{', '.join(missing)}")
        return canonical_rows

    def diff_summary(self, rows: Iterable[Mapping[str, Any]]) -> dict[str, Any]:
        filled_items = 0
        changed_items = 0
        for row in rows:
            for column in self.columns_for(str(row.get(self.line_field) or "")):
                if not column.snapshot:
                    continue
                actual = row.get(column.actual_field)
                if actual in (None, ""):
                    continue
                filled_items += 1
                if _comparable(actual) != _comparable(row.get(column.system_field)):
                    changed_items += 1
        return {"filled_items": filled_items, "changed_items": changed_items}

    def describe(self) -> dict[str, Any]:
        return {
            "scope": self.scope_id,
            "label": self.label,
            "unit": self.unit,
            "open_lines": self.open_lines,
            "line_field": self.line_field,
            "line_noun": self.line_noun,
            "open_line_mode": self.open_line_mode if self.open_lines else None,
            "code_check": self.code_check,
            "code_count_matches_system": self.code_count_matches_system,
            "columns": [column.describe() for column in self.columns],
            "lines": [line.describe() for line in self.lines],
            "timings": [timing.describe() for timing in self.timings],
            "presentation": dict(self.presentation),
        }


# ---------------------------------------------------------------------------
# 盘点单簿
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _PreparedSheet:
    scope: StocktakeScope
    stocktake_date: date
    timing: StocktakeTiming
    effective_date: date
    existing: Any | None
    rows: list[dict[str, Any]]
    notes: str | None
    adopt_rows: tuple[dict[str, Any], ...]
    summary: dict[str, Any]


class StocktakeSheets:
    """一个 Host 的全部盘点范围：预览、保存、回读、历史、系统数和配置都经这里。"""

    def __init__(self, scopes: Iterable[StocktakeScope], *, business_timezone: str | None = None):
        ordered = tuple(scopes)
        by_id = {scope.scope_id: scope for scope in ordered}
        if len(by_id) != len(ordered):
            raise ValueError("duplicate stocktake scope")
        self._scopes = MappingProxyType(by_id)
        self._timezone = business_timezone

    @property
    def scopes(self) -> Mapping[str, StocktakeScope]:
        return self._scopes

    def scope(self, scope_id: Any) -> StocktakeScope:
        key = str(scope_id or "").strip()
        scope = self._scopes.get(key)
        if scope is None:
            raise ValueError(f"不支持的盘点范围：{key or '空'}")
        return scope

    def describe(self) -> dict[str, Any]:
        return {"scopes": [scope.describe() for scope in self._scopes.values()]}

    def _timezone_name(self) -> str:
        if self._timezone is not None:
            return self._timezone
        from backend.config import settings

        return settings.business_timezone

    def resolve_date(self, value: Any) -> date:
        if value in (None, ""):
            return utc_now().replace(tzinfo=timezone.utc).astimezone(ZoneInfo(self._timezone_name())).date()
        if isinstance(value, bool):
            raise ValueError("invalid_business_time")
        if isinstance(value, datetime):
            if value.tzinfo is None:
                return value.date()
            return value.astimezone(ZoneInfo(self._timezone_name())).date()
        if isinstance(value, date):
            return value
        text = str(value).strip()
        try:
            return date.fromisoformat(text)
        except ValueError:
            return self.resolve_date(datetime.fromisoformat(text))

    async def _record(self, db: AsyncSession, scope_id: str, stocktake_date: date) -> Any | None:
        _ = (db, scope_id, stocktake_date)
        return None

    async def _prepare(self, db: AsyncSession, payload: Mapping[str, Any]) -> "_PreparedSheet":
        """一张盘点单的全部写前校验（预览与保存共用这一份）。"""

        scope = self.scope(payload.get("section"))
        stocktake_date = self.resolve_date(payload.get("stocktake_date"))
        requested_effective = payload.get("effective_date")
        if requested_effective in (None, ""):
            requested_effective = None
        elif not isinstance(requested_effective, date):
            requested_effective = date.fromisoformat(str(requested_effective).strip())
        timing, effective_date = scope.resolve_timing(stocktake_date, requested_effective, payload.get("source_kind"))
        existing = await self._record(db, scope.scope_id, stocktake_date)
        rows = scope.normalize_rows(payload.get("rows") or [], kept_rows=_record_rows(existing))
        # 数量一样不等于还是那批实物；保存前重新读当前时点的正式编号集合。
        for row in rows:
            if not scope.code_check:
                continue
            if 'codes' not in row:
                if row.get('code_confirmation'):
                    raise ValueError('编号核对证据缺失，请重新核实')
                continue
            key = str(row[scope.line_field])
            actual_codes = [entry['code'] for entry in await self._line_codes(db, scope, key, effective_date)]
            expected = code_confirmation(scope.scope_id, key, stocktake_date, effective_date, timing.source_kind, actual_codes)
            if set(row['codes']['system']) != set(actual_codes):
                raise ValueError('系统编号清单已变，请重新核实')
            if row.get('code_confirmation') != expected:
                raise ValueError('日期、盘点方式或编号确认已失效，请重新核实')
        notes = str(payload.get("notes") or "").strip() or None
        adopt_rows = tuple(row for row in rows if scope.line_mode(str(row[scope.line_field])) == MODE_ADOPT_ACTUAL)

        summary = scope.diff_summary(rows)
        summary["source_tables"] = [STOCKTAKE_SHEET_TABLE]
        if adopt_rows:
            summary["source_tables"] = [STOCKTAKE_SHEET_TABLE, *scope.ledger.ledger_tables]
        else:
            summary["count_only_evidence"] = True
            summary["projection_synced"] = False
        return _PreparedSheet(scope, stocktake_date, timing, effective_date, existing, rows, notes, adopt_rows, summary)

    async def preview(self, db: AsyncSession, sheets: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """只读核对若干张盘点单：校验不过抛 ``ValueError``（与保存同一份校验），不写盘点单也不碰库存账。

        ``adopt_lines`` 是保存时会交给接入账 Owner 以实盘为准改起点的行；``compare_lines`` 只存对比。
        """

        previews: list[dict[str, Any]] = []
        for payload in sheets:
            sheet = await self._prepare(db, payload)
            line_field = sheet.scope.line_field
            adopt_keys = [str(row[line_field]) for row in sheet.adopt_rows]
            previews.append({
                "section": sheet.scope.scope_id,
                "section_label": sheet.scope.label,
                "stocktake_date": sheet.stocktake_date,
                "effective_date": sheet.effective_date,
                "source_kind": sheet.timing.source_kind,
                "record_id": sheet.existing.id if sheet.existing is not None else None,
                "rows": sheet.rows,
                "summary": sheet.summary,
                "adopt_lines": adopt_keys,
                "compare_lines": [str(row[line_field]) for row in sheet.rows if str(row[line_field]) not in adopt_keys],
            })
        return previews

    async def save(self, db: AsyncSession, sheets: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """旧 SQLite 盘点记录表已封存停用，不再支持旧盘点单写入。"""
        _ = (db, sheets)
        raise RuntimeError("旧 SQLite 库存盘点记录表已封存停用，请走 ERPNext 盘点单据")

    def _record_out(self, record: Any) -> dict[str, Any]:
        summary = _json_loads(record.summary_json, {})
        scope = self._scopes.get(record.section)
        return {
            "id": f"record:{record.id}",
            "record_id": record.id,
            "section": record.section,
            "section_label": scope.label if scope else record.section,
            "stocktake_date": record.stocktake_date,
            "effective_date": record.effective_date,
            "source_kind": record.source_kind,
            "rows": _json_loads(record.rows_json, []),
            "summary": summary,
            "source_tables": list(summary.get("source_tables") or [STOCKTAKE_SHEET_TABLE]),
            "notes": record.notes,
            "created_at": record.created_at,
            "updated_at": record.updated_at,
        }

    async def record(
        self, db: AsyncSession, *, scope_id: str, record_id: str, stocktake_date: date | None = None
    ) -> dict[str, Any] | None:
        """One stocktake as ``history`` returns it: a saved record by id, or a legacy sheet found by its date."""

        scope = self.scope(scope_id)
        if record_id.startswith("record:") or stocktake_date is None:
            return None
        records = await self.history(db, year=stocktake_date.year, scope_id=scope.scope_id)
        return next((item for item in records if str(item.get("id")) == record_id), None)

    async def history(self, db: AsyncSession, *, year: int, scope_id: str | None = None) -> list[dict[str, Any]]:
        start, end = date(year, 1, 1), date(year, 12, 31)
        records: list[dict[str, Any]] = []
        for scope in self._scopes.values():
            if scope_id and scope.scope_id != scope_id:
                continue
            legacy = getattr(scope.ledger, "legacy_sheets", None)
            if not callable(legacy):
                continue
            records.extend(await legacy(db, scope=scope, start=start, end=end, saved_dates=set()))
        records.sort(
            key=lambda record: (
                str(record.get("stocktake_date") or ""),
                str(record.get("updated_at") or record.get("created_at") or ""),
                str(record.get("id") or ""),
            ),
            reverse=True,
        )
        return records

    async def system(
        self, db: Any, *, scope_id: str, stocktake_date: Any, source_kind: Any = None
    ) -> dict[str, Any]:
        scope = self.scope(scope_id)
        day = self.resolve_date(stocktake_date)
        timing, effective_date = scope.resolve_timing(day, None, source_kind)
        if scope.ledger is None:
            raise StocktakeSystemUnavailable(f"{scope.label}没有接入库存账")
        lines = await scope.ledger.system_lines(db, scope=scope, effective_date=effective_date)
        if scope.code_check and callable(getattr(scope.ledger, "system_codes", None)):
            # 每行在库编号的指纹：数量不变但换了块（出一块、进一块）时，已勾的编号据此作废重核。
            lines = [
                {**line, "code_digest": code_set_digest(
                    item["code"] for item in await self._line_codes(db, scope, str(line["key"]), effective_date)
                )}
                for line in lines
            ]
        if scope.prefill_source is not None:
            prefills = await scope.prefill_source(db, effective_date=effective_date)
            lines = [{**line, **({"prefill": prefills[line["key"]]} if line["key"] in prefills else {})} for line in lines]
        return {
            "scope": scope.scope_id,
            "stocktake_date": day,
            "source_kind": timing.source_kind,
            "effective_date": effective_date,
            "lines": lines,
        }

    async def system_codes(
        self, db: Any, *, scope_id: str, line_key: str, stocktake_date: Any, source_kind: Any = None
    ) -> dict[str, Any]:
        """某行系统认为生效日在库的编号：``[{"code", "detail"}]``（编号去重、去空）。"""

        scope = self.scope(scope_id)
        if not scope.code_check or not callable(getattr(scope.ledger, "system_codes", None)):
            raise ValueError(f"{scope.label}不按编号核对")
        if not scope.open_lines and line_key not in {line.key for line in scope.lines}:
            raise ValueError(f"{scope.label}包含未知{scope.line_noun}：{line_key or '空'}")
        day = self.resolve_date(stocktake_date)
        timing, effective_date = scope.resolve_timing(day, None, source_kind)
        codes = await self._line_codes(db, scope, line_key, effective_date)
        return {
            "scope": scope.scope_id,
            "line": line_key,
            "stocktake_date": day,
            "source_kind": timing.source_kind,
            "effective_date": effective_date,
            "codes": codes,
            "code_confirmation": code_confirmation(scope.scope_id, line_key, day, effective_date, timing.source_kind,
                (entry['code'] for entry in codes)),
        }

    @staticmethod
    async def _line_codes(db: Any, scope: "StocktakeScope", line_key: str, effective_date: date) -> list[dict[str, Any]]:
        codes: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in await scope.ledger.system_codes(db, scope=scope, line_key=line_key, effective_date=effective_date):
            raw = item if isinstance(item, Mapping) else {"code": item}
            code = str(raw.get("code") or "").strip()
            if not code or code in seen:
                continue
            seen.add(code)
            detail = str(raw.get("detail") or "").strip()
            codes.append({"code": code, **({"detail": detail} if detail else {})})
        return codes


def code_confirmation(scope, line, stocktake_date, effective_date, source_kind, codes):
    """确认依据同时绑定表单日期、生效日、方式及完整编号集合。"""
    return hashlib.sha256(_json_dumps([scope, line, str(stocktake_date), str(effective_date), source_kind,
        sorted(set(codes))]).encode()).hexdigest()


def code_set_digest(codes: Iterable[str]) -> str:
    """一组在库编号的指纹（与顺序无关）；前端用同一算法比对已勾编号是否过期。"""

    return hashlib.sha256("\n".join(sorted({str(code) for code in codes})).encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _json_loads(value: str | None, fallback: Any) -> Any:
    try:
        return json.loads(value or "")
    except (TypeError, json.JSONDecodeError):
        return fallback


def _record_rows(record: Any | None) -> list[dict[str, Any]]:
    rows = _json_loads(record.rows_json, []) if record is not None else []
    return [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _comparable(value: Any) -> Decimal:
    if value in (None, ""):
        return Decimal(0)
    try:
        parsed = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return Decimal(0)
    if not parsed.is_finite():
        return Decimal(0)
    return max(Decimal(0), parsed)


def _quantity(value: Any, *, allow_decimal: bool, field_label: str) -> int | str:
    """Return a canonical stocktake count or reject lossy coercion.

    Counts become ledger baselines; an empty, negative, boolean or (for integer
    columns) fractional value would make the stored row and the ledger disagree.
    Decimal columns keep the exact decimal text.
    """

    if isinstance(value, bool) or value is None or value == "":
        raise ValueError(f"{field_label} 必须填写非负{'数' if allow_decimal else '整数'}")
    if not allow_decimal:
        if isinstance(value, int):
            parsed = value
        elif isinstance(value, str) and _INTEGER_TEXT_RE.fullmatch(value.strip()):
            parsed = int(value.strip())
        else:
            raise ValueError(f"{field_label} 必须是非负整数，不能是小数或其他格式")
        if parsed < 0:
            raise ValueError(f"{field_label} 不能小于 0")
        return parsed
    if isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
    elif isinstance(value, str) and _DECIMAL_TEXT_RE.fullmatch(value.strip()):
        number = Decimal(value.strip())
    else:
        raise ValueError(f"{field_label} 必须是非负数")
    if not number.is_finite():
        raise ValueError(f"{field_label} 必须是非负数")
    if number < 0:
        raise ValueError(f"{field_label} 不能小于 0")
    if number == number.to_integral_value():
        return int(number)
    return canonical_decimal_text(number, signed_zero=True)


__all__ = [
    "EFFECTIVE_PREVIOUS_DAY",
    "EFFECTIVE_SAME_DAY",
    "MODE_ADOPT_ACTUAL",
    "MODE_COMPARE_ONLY",
    "STOCKTAKE_SHEET_TABLE",
    "StocktakeCodeEvidence",
    "StocktakeColumn",
    "StocktakeLedger",
    "StocktakeLine",
    "StocktakeScope",
    "StocktakeSheet",
    "StocktakeSheets",
    "StocktakeSystemUnavailable",
    "StocktakeTiming",
]
