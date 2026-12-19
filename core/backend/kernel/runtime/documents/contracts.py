"""单据内核的签名级契约：命令、单据、移动、Owner 回调、台账端口与目录条目。

内核只认这里的形状；单据类型、物品类别、库位与数值都来自启用模块经
``document.catalog.<module_id>`` 提供的目录，这里不出现任何公司字面值。
"""

from __future__ import annotations

from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from types import MappingProxyType
from typing import Any, Awaitable, Callable, Iterable, Literal, Mapping, Protocol, Sequence

from .existing_document import ExistingDocumentRule

DOCSTATUS_SUBMITTED = 1
DOCSTATUS_CANCELLED = 2
CUTOVER_MODES = ("legacy", "kernel")
INVARIANT_MODES = ("block", "review", "report")
# 关联种类：supplement/same_source/human_confirmation 是证据；returns/pairs_with/
# derived_from 是业务关联；update_after_submit 是提交后改字段的审计。
LINK_KINDS = frozenset(
    {
        "supplement",
        "same_source",
        "human_confirmation",
        "returns",
        "pairs_with",
        "derived_from",
        "update_after_submit",
    }
)
# 在不变量里参与"回收 ≤ 发出"核算的关联种类（I5 退货、I7 配对回收）。
PAIRED_FLOW_KINDS = {"returns": "I5", "pairs_with": "I7"}
DECISIONS = ("new", "supplement", "same_source", "amend")
# 版本快照 ``rows`` 里的物化行引用 ``[[表名, 行号], ...]``（回填与 Owner 物化共用）：
# 这些行若同时是台账事件（如领料明细、废晶记录），更正时与本单旧移动一起排除。
ROW_REFS_KEY = "legacy_rows"

EMPTY_MAPPING: Mapping[str, Any] = MappingProxyType({})


class DocumentKernelError(RuntimeError):
    """单据内核拒绝执行（目录缺失、状态不对、闸门阻断等）；调用方回滚。"""

    def __init__(
        self, code: str, detail: str = "", *, refs: Sequence[Any] = (), risk_code: str | None = None
    ) -> None:
        super().__init__(f"{code}:{detail}" if detail else code)
        self.code = code
        self.detail = detail
        self.refs = tuple(refs)
        # 写入程序自报的审核原因，接住异常转成结果的地方原样带出（不再按错误字眼归类）。
        self.risk_code = risk_code


@dataclass(frozen=True)
class SourceKey:
    """单据来源：``kind`` 须在目录的 ``source_kinds`` 里，``ref`` 是来源内的稳定身份。"""

    kind: str
    ref: str

    def text(self) -> str:
        return f"{self.kind}:{self.ref}"


@dataclass(frozen=True)
class MoveLine:
    """Owner ``moves()`` 的纯输出：一件或一批物品从一个库位到另一个库位。"""

    item_kind: str
    item_key: str
    line_key: str
    from_location: str
    to_location: str
    quantity: Decimal
    weight_g: Decimal | None
    move_date: date
    party_id: int | None = None
    refs: Mapping[str, int] = EMPTY_MAPPING

    def signature(self) -> tuple[Any, ...]:
        return _signature(self)


@dataclass(frozen=True)
class PostedMove:
    """台账里一条有效移动（适配器读出的统一形状）。"""

    move_id: int
    item_kind: str
    item_key: str
    from_location: str
    to_location: str
    quantity: Decimal
    weight_g: Decimal | None
    move_date: date | None
    document_id: int | None = None
    party_id: int | None = None
    line_key: str = ""
    sort_key: int = 0
    refs: Mapping[str, int] = EMPTY_MAPPING
    # 盘点行：这天收盘时该库位的盘后数量（不是移动）；余额从它起算。
    qty_after: Decimal | None = None

    def signature(self) -> tuple[Any, ...]:
        return _signature(self)


def _signature(move: MoveLine | PostedMove) -> tuple[Any, ...]:
    """两条移动是否"同一条"：物品、方向、数量、重量、日期、对方都相同。"""

    return (
        move.item_kind,
        move.item_key,
        move.from_location,
        move.to_location,
        Decimal(str(move.quantity)),
        None if move.weight_g is None else Decimal(str(move.weight_g)),
        move.move_date,
        move.party_id,
    )


def _match_move_origins(prior: Sequence[PostedMove], planned: Sequence[MoveLine]) -> dict[int, PostedMove]:
    """One-to-one signature matching; retain exact source-line ownership first."""
    exact = defaultdict(deque)
    signatures = defaultdict(deque)
    for index, move in enumerate(prior):
        exact[(move.signature(), move.line_key)].append(index)
        signatures[move.signature()].append(index)
    used: set[int] = set()
    origins: dict[int, PostedMove] = {}
    for index, line in enumerate(planned):
        matches = exact[(line.signature(), line.line_key)]
        if matches:
            origin = matches.popleft()
            used.add(origin)
            origins[index] = prior[origin]
    for index, line in enumerate(planned):
        if index in origins:
            continue
        matches = signatures[line.signature()]
        while matches and matches[0] in used:
            matches.popleft()
        if matches:
            origin = matches.popleft()
            used.add(origin)
            origins[index] = prior[origin]
    return origins


@dataclass(frozen=True)
class DocumentRelation:
    """``returns``/``pairs_with``/``derived_from`` → 目标单据（可选指到行与数量）。"""

    kind: str
    document_id: int
    line_key: str | None = None
    quantity: Decimal | None = None
    weight_g: Decimal | None = None


@dataclass(frozen=True)
class NormalizedDocument:
    """Owner ``normalize()`` 的输出（解析、语法与词表都已在其中完成）。"""

    doc_type: str
    business_date: date | None
    party_id: int | None
    external_ids: frozenset[str]
    header: Mapping[str, Any]
    lines: tuple[Mapping[str, Any], ...]
    digest: str
    relations: tuple[DocumentRelation, ...] = ()


@dataclass(frozen=True)
class Violation:
    """一条不变量或单据级规则不满足；``mode`` 决定阻断、转人工还是只报告。"""

    invariant: str
    code: str
    item_kind: str = ""
    item_key: str = ""
    detail: str = ""
    mode: str = "block"
    risk_code: str | None = None  # 转人工时的审核原因（写入程序自报）


def review_risk_code(violations: Iterable[Violation]) -> str | None:
    """拦截/转人工的违规里第一条自报的审核原因。"""

    return next((item.risk_code for item in violations if item.risk_code and item.mode in {"block", "review"}), None)


@dataclass(frozen=True)
class DocumentRef:
    """被引用的下游有效单据（作废前的反向链接校验）。"""

    doc_type: str
    document_id: int
    label: str = ""


@dataclass(frozen=True)
class DocumentVersion:
    document_id: int
    version: int
    digest: str
    body: Mapping[str, Any]


# Owner 物化出的行集合：JSON 可序列化，随版本快照保存；``header_id`` 可选。
RowSet = Mapping[str, Any]


@dataclass(frozen=True)
class DocumentCommand:
    doc_type: str
    source: SourceKey
    payload: Mapping[str, Any]
    idempotency_key: str
    actor: str
    action_hint: Literal["new", "supplement", "amend", "cancel"] | None = None
    target_document_id: int | None = None
    reason: str = ""
    evidence_keys: tuple[str, ...] = ()
    # 人工确认的更正（页面编辑、人工复核回答、来源更正）：同来源内容不同直接更正，
    # 不受"人工值版本防覆盖"限制；产生的版本本身也算人工值版本。
    confirmed_correction: bool = False
    # 只供影子比对（cutover 后删除）：本来源旧路径已写出的台账来源行 ``(表名, 行号)``。
    # 影子期不建单据，同来源重放时内核要把它们当"本单旧版本"排除，判定与不变量才不自己挡自己。
    ledger_exclusions: frozenset[tuple[str, int]] = frozenset()
    # 页面行编辑改了哪些字段（只由 ``edit_row`` 填）：记进版本快照，之后别的更正入口据此
    # 识别页面更正过的值，不静默盖回。
    page_patch_fields: tuple[str, ...] = ()
    # Internal Owner planning data, separate from user-supplied document fields.
    owner_context: Mapping[str, Any] | None = None


class DocumentOwner(Protocol):
    """各域 Owner 提供的最小回调。

    允许提交后改字段（``allow_on_submit``）的类型另提供
    ``async apply_allowed_patch(db, document_id, rows, patch, row=None, *, actor="", reason="")``，只改不影响台账
    的字段；``row`` 是页面行编辑的目标行（表名:行号），按单据整单处理的 Owner 忽略。
    支持"内容不变、按现规则重过账"（:func:`backend.kernel.runtime.documents.lifecycle.repost`）
    的类型另提供 ``async repost_payload(db, document_id, rows) -> payload``：从当前物化行
    重建本单完整的 normalize 入参。回填过历史单据的类型另提供
    ``async legacy_digest(db, body, doc) -> str``：把回填版本快照（行快照）按本 Owner 的
    normalize 口径重算 digest。

    共同声明事实的类型提供 ``async row_claims(db, row) -> document_ids``，只适配事实身份；
    ``async shared_row_projection(db, doc, prior_rows, row) -> rows`` 只读投影引用。
    内核统一在一个事务里物化事实一次、为全部声明追加引用更正的版本。声明投影
    不得产生移动或业务关联；涉及台账的多单据更正须走对应交易 Owner，不能复制过账。

    ``action_hint="new"`` requires the optional Owner callback
    ``authorize_explicit_new(command)``. It only skips cross-source matching;
    same-source retries/conflicts and every Owner/ledger invariant still apply.
    """

    async def normalize(
        self, db: Any, payload: Mapping[str, Any], ctx: DocumentCommand
    ) -> NormalizedDocument: ...

    async def validate(
        self, db: Any, doc: NormalizedDocument, prior: DocumentVersion | None
    ) -> list[Violation]: ...

    def moves(self, doc: NormalizedDocument) -> list[MoveLine]: ...

    async def materialize(
        self, db: Any, document_id: int, doc: NormalizedDocument, prior_rows: RowSet | None
    ) -> RowSet: ...

    async def dematerialize(self, db: Any, document_id: int, rows: RowSet) -> None: ...

    async def downstream_refs(self, db: Any, document_id: int) -> list[DocumentRef]: ...


class LedgerAdapter(Protocol):
    """一个物品类别的台账端口，由该表的 Owner 实现，只供内核调用。

    可选属性 ``invariant_equivalent_locations``：写前不变量里视为同一处的库位（如同属
    在手的几个桶）；可选属性 ``owner_checks_balance``：余额要用内核没有的数据（盘点底数、
    计量单位换算）才算得对的类别，由端口在记账与作废后自己复核，内核作废前不按流水加总拦。
    """

    item_kind: str
    unit_tracked: bool

    async def virtual_locations(self, db: Any) -> frozenset[str]: ...

    async def load(
        self,
        db: Any,
        item_keys: Iterable[str],
        *,
        exclude_document_ids: Iterable[int] = (),
        as_of: date | None = None,
        exclude_rows: Iterable[tuple[str, int]] = (),
    ) -> list[PostedMove]: ...

    async def document_moves(
        self, db: Any, document_id: int, *, include_cancelled: bool = False
    ) -> list[PostedMove]: ...

    async def insert(
        self, db: Any, document_id: int, version: int, lines: Sequence[MoveLine]
    ) -> list[int]: ...

    async def cancel(
        self, db: Any, move_ids: Sequence[int], *, version: int, reason: str
    ) -> int: ...

    async def refresh_derived(self, db: Any, item_keys: Iterable[str]) -> None: ...


@dataclass(frozen=True)
class RequiredLink:
    """单据的移动必须带的前序关联：目录声明一次，内核写入时查、巡检时查、重过账时补。

    ``key`` 是业务关联种类（``returns``/``pairs_with``/``derived_from``，整单有这种关联即算连上）
    或移动 ``refs`` 的键（逐条看，如退货流水的原销售单）。``from_locations`` 只查从这些库位出来的
    移动（以 ``:`` 结尾的按前缀），空表示本单全部移动；本来就没有前序的来源（如外部直接回库）
    不列进来，就是声明的例外。
    """

    key: str
    label_zh: str
    from_locations: frozenset[str] = frozenset()
    ref_key: str | None = None

    def applies(self, from_location: str) -> bool:
        return not self.from_locations or any(
            from_location.startswith(location) if location.endswith(":") else from_location == location
            for location in self.from_locations
        )


@dataclass(frozen=True)
class ErpnextMessageRetraction:
    """How the owning module identifies its submitted documents in ERPNext (doctype + exact field filters)."""

    doctype: str
    filters: Mapping[str, str] = EMPTY_MAPPING


@dataclass(frozen=True)
class DocumentTypeSpec:
    """目录里的一类单据。``match`` 每次调用现取（数值来自 Owner 阈值表）。

    ``owner`` 为空时该类型只能是 ``legacy``（回调随各域迁入内核的 PR 补齐）。
    """

    doc_type: str
    owner_module: str
    header_model: str | None
    source_kinds: frozenset[str]
    item_kinds: frozenset[str] = frozenset()
    match: Callable[[], ExistingDocumentRule] | None = None
    allow_on_submit: frozenset[str] = frozenset()
    invariant_modes: Mapping[str, str] = EMPTY_MAPPING
    cutover: Literal["legacy", "kernel"] = "legacy"
    owner: DocumentOwner | None = None
    # 展示名与字段名（由提供方模块登记，内核只透传；空串/空映射表示未登记）。
    label_zh: str = ""
    field_labels_zh: Mapping[str, str] = EMPTY_MAPPING
    # 这类单据记的是什么：真实发生的业务（缺省）、计划、还是只留底的证据或说明。
    # 公司动态只按这一项决定显示：真实业务和计划进动态，留底的不进；不另设类型名单。
    activity_kind: Literal["actual", "plan", "evidence"] = "actual"
    # 公司动态每条前的小标签用的短名（如 发货、入库、付款）；空则用 ``label_zh``。只透传。
    activity_tag_zh: str = ""
    # 复核“人话原因”的行身份字段：集合名（如 items/entries）→ 行内身份字段
    # （按顺序取第一个有值的，把“第 N 条”说成“第 N 条 K20-237”）。只透传。
    review_row_identity_fields: Mapping[str, tuple[str, ...]] = EMPTY_MAPPING
    # Ordered business detail fields; labels share field_labels_zh with review.
    display_fields: tuple[str, ...] = ()
    # Presence declares a numeric field; value is its explicit display unit (empty allowed).
    display_numeric_units: Mapping[str, str] = EMPTY_MAPPING
    # 消息改判保留这类历史单据。
    preserve_on_message_reclassification: bool = False
    # 本单的移动必须连上的前序（见 :class:`RequiredLink`）；连不上的写入转人工，已写的进巡检。
    required_links: tuple[RequiredLink, ...] = ()
    # Current formal references for a source after a ledger cutover.
    native_source_reader: Callable[..., Awaitable[Sequence[Mapping[str, Any]]]] | None = None
    native_identifier_reader: Callable[..., Awaitable[Sequence[Mapping[str, Any]]]] | None = None
    erpnext_message_retraction: ErpnextMessageRetraction | None = None
    # 这类事实还以老 SQLite 表为账；搬到 ERPNext 那天删掉目录里的这项登记。
    legacy_ledger: bool = False
    source_business_dates: Callable[..., Awaitable[Sequence[date]]] | None = None


@dataclass(frozen=True)
class EditableRows:
    """单据的一种物化行能改哪些列（Owner ``page_payload`` 能表达的那些）。

    Owner 以 ``editable_rows: tuple[EditableRows, ...]`` 声明，页面改行时核对补丁只认这一份。
    """

    model: type
    fields: tuple[str, ...]
    # 业务编号等展示字段可由 Owner 从正式关系只读投影；写入仍只交 page_payload。
    field_kinds: Mapping[str, str] = field(default_factory=dict)
    read_values: Any = None

    @property
    def reader(self) -> "EditRowReader":
        return EditRowReader(self.model, self.read_values)


@dataclass(frozen=True)
class EditRowReader:
    """一类可编辑行的只读投影：模型留在声明它的 Owner，调用方只拿表名、列类型和一行的字段值。

    ``read_values(db, row)`` 是 Owner 从正式关系补的只读展示字段（如业务编号）。
    """

    model: type
    read_values: Any = None

    @property
    def table(self) -> str:
        return str(self.model.__tablename__)

    @property
    def header_model(self) -> str:
        return str(self.model.__name__)

    def field_kind(self, name: str) -> str:
        column = self.model.__table__.columns.get(name)
        if column is None:
            raise ValueError(f"editable_row_column_missing:{self.table}.{name}")
        try:
            python_type = column.type.python_type
        except NotImplementedError:
            return "text"
        if python_type is bool:
            return "bool"
        if python_type is int:
            return "int"
        if python_type in {float, Decimal}:
            return "number"
        if python_type is datetime:
            return "datetime"
        if python_type is date:
            return "date"
        return "text"

    async def __call__(self, db: Any, row_id: int, *, fresh: bool = False) -> dict[str, Any] | None:
        """这一行的全部列值加 Owner 的展示字段；不存在返回 None。``fresh`` 先从库里重读（写后回读用）。"""

        row = await db.get(self.model, int(row_id))
        if row is None:
            return None
        if fresh:
            await db.refresh(row)
        values = {column.name: getattr(row, column.name) for column in row.__table__.columns}
        if self.read_values is not None:
            values.update(await self.read_values(db, row))
        return values


@dataclass(frozen=True)
class LegacyRow:
    """回填时一条现存业务行（``values`` 是整行快照）；表头行带 ``header_model``。"""

    table: str
    row_id: int
    values: Mapping[str, Any]
    source: SourceKey | None = None
    business_date: date | None = None
    party_id: int | None = None
    external_ids: frozenset[str] = frozenset()
    header_model: str | None = None

    @property
    def ref(self) -> tuple[str, int]:
        return (self.table, int(self.row_id))


@dataclass(frozen=True)
class LegacyRelation:
    """回填单据之间的业务关联（``pairs_with`` 等）：目标按 (单据类型, 来源) 找有效单据。"""

    kind: str
    doc_type: str
    source: SourceKey
    quantity: Decimal | None = None
    weight_g: Decimal | None = None


@dataclass(frozen=True)
class LegacyDocument:
    """同一来源写出的一组现存行 = 一张待回填单据。

    ``ledger_roles`` 限定本单认领哪些台账条目（同一行拆成两类单据时用，如外发与回收）；
    为空表示认领来源行全在本单内的全部条目。``relations`` 是回填时一并写的业务关联。
    """

    doc_type: str
    owner_module: str
    source: SourceKey
    rows: tuple[LegacyRow, ...]
    ledger_roles: frozenset[str] | None = None
    relations: tuple[LegacyRelation, ...] = ()


@dataclass(frozen=True)
class ItemDimension:
    """一种物品的一个维度：行里的字段、中文名、显示单位。

    ``unit_field`` 非空时单位优先取行里该字段的值（物料的“个/箱/米”、按克卖的毛坯），
    行里没写才用 ``unit``。
    """

    field: str
    label: str
    unit: str = ""
    unit_field: str = ""
    # 只改显示写法（如规格 6*6*3 → 6×6×3），不改存的值。
    format: Callable[[Any], str] | None = None


@dataclass(frozen=True)
class ItemKindDisplay:
    """一种物品有哪些维度（只说“适用哪些”，不说“必填”；有值才显示）。

    ``item_kind`` 与台账适配器的物品类型同名（rough/slice/platinum/material…）。
    ``derive`` 从行里已有的结构化字段补出派生维度（如由晶体号得出品种），只用于显示。
    维度字段名必须就是写库 Agent 输出用的字段名，口径只此一份。
    """

    item_kind: str
    label: str
    dimensions: tuple[ItemDimension, ...]
    derive: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None
    # 一句话里“多少件”用的单位（片 / 块 / 件）；空表示单位随行（物料）。
    count_unit: str = ""
    # 这种物品“没有”的维度（片没有重量、毛坯没有规格）：单据里即使有这些字段也不显示。
    excluded_fields: frozenset[str] = frozenset()


@dataclass(frozen=True)
class DocumentCatalogContribution:
    """一个启用模块经 ``document.catalog.<module_id>`` 提供的目录片段。"""

    module_id: str
    specs: tuple[DocumentTypeSpec, ...] = ()
    ledger_adapters: tuple[LedgerAdapter, ...] = ()
    supplement_words: tuple[str, ...] = ()
    correction_words: tuple[str, ...] = ()
    source_identity_tokens: Callable[[Any], Iterable[str]] | None = None
    item_kinds: tuple[ItemKindDisplay, ...] = ()
    # (doc_type, 行) → 物品类型；只看结构化字段（单位、晶体号、规格、销售类别），不猜品名文字。
    classify_item: Callable[[str, Mapping[str, Any]], str | None] | None = None
    migrated_document_resolver: Callable[..., Awaitable[MigratedDocumentEffect | None]] | None = None


@dataclass(frozen=True)
class MigratedDocumentEffect:
    """The exact native document and its registered write path."""

    identity: tuple[str, str]
    apply: Callable[..., Awaitable[Mapping[str, Any]]]


@dataclass(frozen=True)
class LifecyclePreview:
    command: DocumentCommand
    decision: str
    document: NormalizedDocument
    target_document_id: int | None = None
    violations: tuple[Violation, ...] = ()
    planned_moves: tuple[MoveLine, ...] = ()
    basis: str = ""


@dataclass(frozen=True)
class LifecycleResult:
    status: str  # applied | duplicate | review | cancelled | updated
    decision: str
    document_id: int | None = None
    version: int | None = None
    inserted_move_ids: tuple[int, ...] = ()
    cancelled_move_count: int = 0
    violations: tuple[Violation, ...] = ()


@dataclass(frozen=True)
class DocumentReadback:
    document: Mapping[str, Any]
    versions: tuple[Mapping[str, Any], ...]
    links: tuple[Mapping[str, Any], ...]
    active_moves: tuple[PostedMove, ...]
    cancelled_moves: tuple[PostedMove, ...]
    balances_before: Mapping[str, Decimal] = field(default_factory=dict)
    balances_after: Mapping[str, Decimal] = field(default_factory=dict)
