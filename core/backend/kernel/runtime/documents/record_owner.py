"""明细落在一张域表的单据的通用 Owner（收款、发票、税票、付款、日报等不产生库存移动的单据）。

各域只声明形状（:class:`RecordShape`：域表、内容列与规范化方式、行键列、外部单号列、
作废写法、按条件取搬迁行），再实现 ``lines()``（按旧写入口同一口径把命令
解析成"列名 → 值"的行）。其余回调由本类完成：

- normalize：行按内容列规范化（数值、日期、文本同一写法），``digest`` 取内容列摘要；
  行字段名就是域表列名，回填快照（整行）与新单据用同一个行键/匹配口径。
- moves：默认无移动（子类可覆盖，如物料事件）。
- materialize / dematerialize：按行身份差量写域表行（未变行保留行号，内容归一不影响
  对齐，见 ``row_sync``）；作废时有状态列的写 ``void``，否则删行（快照已留在版本表）。
- page_payload：页面改一条物化行 = 当前各行（内容列）套上补丁，作为本单完整明细交 normalize
  （payload 的 ``page_lines``），更正版本与消息来的单据走同一个 normalize/digest。

这里不出现任何公司字面值；列名、口径都来自各域的形状声明。
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..quantity_parser import canonical_decimal_text
from .contracts import (
    ROW_REFS_KEY,
    DocumentCommand,
    DocumentKernelError,
    DocumentRef,
    DocumentVersion,
    EditableRows,
    LegacyRow,
    MoveLine,
    NormalizedDocument,
    Violation,
)
from .lifecycle import linked_document_refs, rows_of
from .row_sync import SOURCE_ROW_KEY, match_prior_rows

FIELD_KINDS = ("text", "int", "number", "date", "bool", "raw")
# 页面编辑的 payload：本单完整明细（列名 → 值），不再经 ``lines()`` 解析。
PAGE_LINES_KEY = "page_lines"


def _date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value or "").strip()[:10])
    except ValueError:
        return None


def canonical(kind: str, value: Any) -> Any:
    """一列的规范写法（JSON 可序列化）：新单据、回填快照与旧路径读回的行用同一写法比较。"""

    if kind == "text":
        text = str(value if value is not None else "").strip()
        return text or None
    if kind == "int":
        try:
            return int(value) if value not in (None, "") else None
        except (TypeError, ValueError):
            return None
    if kind == "number":
        # Context-independent; identical to the stored ``normalize()`` text for
        # every finite value of at most 28 significant digits.
        return canonical_decimal_text(value)
    if kind == "date":
        parsed = _date(value)
        return parsed.isoformat() if parsed else None
    if kind == "bool":
        return bool(value) if value is not None else None
    if kind == "raw":
        return value
    raise ValueError(f"record_field_kind_invalid:{kind}")


def column_value(kind: str, value: Any) -> Any:
    """规范写法 → 写回域表的 Python 值。"""

    if value is None:
        return None
    if kind == "number":
        return Decimal(str(value))
    if kind == "date":
        return _date(value)
    return value


def record_digest(doc_type: str, lines: Iterable[Mapping[str, Any]], fields: Iterable[str]) -> str:
    names = tuple(fields)
    content = sorted(
        json.dumps({name: line.get(name) for name in names}, ensure_ascii=False, sort_keys=True) for line in lines
    )
    return hashlib.sha256(json.dumps([doc_type, content], ensure_ascii=False).encode("utf-8")).hexdigest()


LegacyRowsLoader = Callable[[AsyncSession, Any], Awaitable[Sequence[LegacyRow]]]


@dataclass(frozen=True)
class RecordShape:
    """一类单据的域表形状。

    ``fields``：内容列 → 规范化方式（``FIELD_KINDS``）；行字段名即列名。
    ``line_key``：差量物化的行键列（默认全部内容列）；``one_row`` 表示一张单据只有一行
    （收款、日报等），更正时就地改这一行（域表上的唯一约束不因换行冲突）。
    ``void``：作废时写到行上的值；为空则删行。
    ``legacy_rows(db, where)``：按条件取搬迁行并拍成行快照（页面改搬迁行时按原行认单用）。
    """

    doc_type: str
    model: type | None = None
    fields: Mapping[str, str] = field(default_factory=dict)
    legacy_rows: LegacyRowsLoader | None = None
    line_key: tuple[str, ...] = ()
    identifier_fields: tuple[str, ...] = ()
    date_field: str | None = None
    party_field: str | None = None
    void: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))
    one_row: bool = False
    # Optional physical writer; identity/diff/void/ROW_REFS stay in this materializer.
    materialize_row: Callable[[AsyncSession, Any, Mapping[str, Any]], Awaitable[Any]] | None = None

    table_name: str | None = field(default=None, kw_only=True)

    def __post_init__(self) -> None:
        unknown = sorted(kind for kind in self.fields.values() if kind not in FIELD_KINDS)
        if unknown:
            raise ValueError(f"record_field_kind_invalid:{self.doc_type}:{','.join(unknown)}")
        missing = sorted(
            name
            for name in (*self.line_key, *self.identifier_fields, self.date_field, self.party_field)
            if name and name not in self.fields
        )
        if missing:
            raise ValueError(f"record_shape_field_missing:{self.doc_type}:{','.join(missing)}")

    @property
    def table(self) -> str:
        if self.table_name:
            return self.table_name
        if self.model is None:
            raise ValueError(f"record_shape_table_missing:{self.doc_type}")
        return str(self.model.__table__.name)

    def canonical_line(self, values: Mapping[str, Any]) -> dict[str, Any]:
        return {name: canonical(kind, values.get(name)) for name, kind in self.fields.items()}

    def key_of(self, line: Mapping[str, Any]) -> str:
        if self.one_row:
            return "row"
        names = self.line_key or tuple(self.fields)
        return json.dumps([line.get(name) for name in names], ensure_ascii=False)


class RecordDocumentOwner:
    """通用 Owner；子类给出 ``shape`` 并实现 :meth:`lines`。"""

    shape: RecordShape

    @property
    def editable_rows(self) -> tuple[EditableRows, ...]:
        """内容列默认都能改，与 :meth:`page_payload` 认的同一份。"""

        if self.shape.model is None:
            return ()
        return (EditableRows(self.shape.model, tuple(self.shape.fields)),)

    # ------------------------------------------------------------ 子类实现

    async def lines(
        self, db: AsyncSession, payload: Mapping[str, Any], ctx: DocumentCommand
    ) -> list[Mapping[str, Any]]:
        raise NotImplementedError

    def header(self, payload: Mapping[str, Any], ctx: DocumentCommand) -> Mapping[str, Any]:
        """不参与 digest 的表头信息（来源、经办人等，物化时可写到行上）。"""

        return {}

    def source_values(self, doc: NormalizedDocument) -> Mapping[str, Any]:
        """物化新行时附带的来源/状态列（不属于内容列）。"""

        return {}

    def identifiers(self, line: Mapping[str, Any]) -> list[str]:
        """一行的外部单号（跨来源同一单据的判据）；默认取形状声明的外部单号列。"""

        return [str(line[name]) for name in self.shape.identifier_fields if line.get(name)]

    # ------------------------------------------------------------ 最小回调

    async def normalize(
        self, db: AsyncSession, payload: Mapping[str, Any], ctx: DocumentCommand
    ) -> NormalizedDocument:
        shape = self.shape
        lines = []
        raw_lines = payload[PAGE_LINES_KEY] if PAGE_LINES_KEY in payload else await self.lines(db, payload, ctx)
        for raw in raw_lines:
            line = shape.canonical_line(raw)
            # ``source_row`` 是行身份（页面编辑按当前物化行重建明细时带上），不进内容。
            lines.append({"line_key": shape.key_of(line), **line, SOURCE_ROW_KEY: raw.get(SOURCE_ROW_KEY)})
        lines.sort(key=lambda line: line["line_key"])
        dates = sorted(line[shape.date_field] for line in lines if shape.date_field and line.get(shape.date_field))
        parties = {line[shape.party_field] for line in lines if shape.party_field and line.get(shape.party_field)}
        return NormalizedDocument(
            doc_type=shape.doc_type,
            business_date=_date(dates[0]) if dates else None,
            party_id=int(next(iter(parties))) if len(parties) == 1 else None,
            external_ids=frozenset(value for line in lines for value in self.identifiers(line)),
            header=dict(self.header(payload, ctx)),
            lines=tuple(lines),
            digest=record_digest(shape.doc_type, lines, shape.fields),
        )

    async def validate(
        self, db: AsyncSession, doc: NormalizedDocument, prior: DocumentVersion | None
    ) -> list[Violation]:
        if not doc.lines:
            return [Violation(invariant="validate", code=f"{self.shape.doc_type}_has_no_line", mode="review")]
        return []

    def moves(self, doc: NormalizedDocument) -> list[MoveLine]:
        return []

    async def _rows(self, db: AsyncSession, refs: Iterable[Any]) -> list[Any]:
        ids = sorted({int(row_id) for table, row_id in refs if table == self.shape.table})
        if not ids:
            return []
        model = self.shape.model
        if model is None:
            raise DocumentKernelError("physical_rows_unavailable", self.shape.doc_type)
        return list((await db.execute(select(model).where(model.id.in_(ids)).order_by(model.id))).scalars())

    def _row_line(self, row: Any) -> dict[str, Any]:
        return self.shape.canonical_line({name: getattr(row, name) for name in self.shape.fields})

    async def materialize(
        self, db: AsyncSession, document_id: int, doc: NormalizedDocument, prior_rows: Mapping[str, Any] | None
    ) -> Mapping[str, Any]:
        shape = self.shape
        if shape.model is None and shape.materialize_row is None:
            raise DocumentKernelError("physical_rows_unavailable", shape.doc_type)
        refs = (prior_rows or {}).get(ROW_REFS_KEY) or ()
        prior = await self._rows(db, refs)
        wanted = {line["line_key"]: line for line in doc.lines}
        # 行差量对齐：先稳定行身份（source_row），再行键；内容归一不影响对齐。
        matched = match_prior_rows(
            wanted.values(), prior, table=shape.table, key=self._sync_key_of
        )
        taken = {id(row) for row, _by_identity in matched if row is not None}
        for row in prior:
            if id(row) not in taken:
                await self._void(db, row)
        kept = []
        for line, (row, _by_identity) in zip(wanted.values(), matched):
            values = {name: column_value(kind, line.get(name)) for name, kind in shape.fields.items()}
            if shape.materialize_row is not None:
                # Source metadata belongs only to a new row, never an amendment.
                if row is None:
                    values = {**self.source_values(doc), **values}
                row = await shape.materialize_row(db, row, values)
            else:
                if row is None:
                    row = shape.model(**dict(self.source_values(doc)))
                for name, value in values.items():
                    setattr(row, name, value)
                db.add(row)
            kept.append(row)
        await db.flush()
        for line, row in zip(wanted.values(), kept):
            line[SOURCE_ROW_KEY] = [shape.table, int(row.id)]
        return {"header_id": None, ROW_REFS_KEY: sorted(rows_of(kept))}

    def _sync_key_of(self, item: Any) -> Any:
        """行键同时接受新行（``line_key`` 已算好）与物化行（按内容列重算）。"""

        if isinstance(item, Mapping) and "line_key" in item:
            return item["line_key"]
        return self.shape.key_of(self._row_line(item))

    async def _void(self, db: AsyncSession, row: Any) -> None:
        if self.shape.void:
            if self.shape.materialize_row is not None:
                await self.shape.materialize_row(db, row, self.shape.void)
            else:
                for name, value in self.shape.void.items():
                    setattr(row, name, value)
        else:
            await db.delete(row)

    async def dematerialize(self, db: AsyncSession, document_id: int, rows: Mapping[str, Any]) -> None:
        for row in await self._rows(db, rows.get(ROW_REFS_KEY) or ()):
            await self._void(db, row)
        await db.flush()

    async def downstream_refs(self, db: AsyncSession, document_id: int) -> list[DocumentRef]:
        return await linked_document_refs(db, document_id)

    async def page_payload(
        self, db: AsyncSession, document_id: int, rows: Mapping[str, Any], row: tuple[str, int], patch: Mapping[str, Any]
    ) -> Mapping[str, Any]:
        unknown = sorted(set(patch) - set(self.shape.fields))
        if unknown:
            raise DocumentKernelError("field_not_in_document", ",".join(unknown))
        current = await self._rows(db, (rows or {}).get(ROW_REFS_KEY) or ())
        if tuple(row) not in rows_of(current):
            raise DocumentKernelError("row_not_in_document", f"{row[0]}:{row[1]}")
        return {
            PAGE_LINES_KEY: [
                {
                    **self._row_line(item),
                    **(dict(patch) if (self.shape.table, int(item.id)) == tuple(row) else {}),
                    # 行身份：更正对齐按行号认领原行，内容归一不影响。
                    SOURCE_ROW_KEY: [self.shape.table, int(item.id)],
                }
                for item in current
            ]
        }

__all__ = [
    "FIELD_KINDS",
    "PAGE_LINES_KEY",
    "RecordDocumentOwner",
    "RecordShape",
    "canonical",
    "column_value",
    "record_digest",
]
