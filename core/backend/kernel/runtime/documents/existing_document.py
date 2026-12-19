"""已有单据判定（纯函数）：补充证据挂原单 / 同源重放 / 更正 / 新单据。

用户口径（09-21、09-27）：补发的明细、重复发的单据是已有单据的补充，挂到原单上，
不新写、不推人；与原单事实不同才走更正。本模块只是机制：参与的单据类型、关键字段、
窗口与容差、文字提示词全部来自目录（``document.catalog.<module_id>``），数值由
各 Owner 从阈值表现取；这里不认任何公司名、消息号或审核号。

结果四态：

- ``supplement``：外部单号（如运单号）唯一命中一张正式单据且明细不冲突；或逐行
  关键字段与数值在窗口内唯一对上"这些物品的最新一张正式单据"（候选逐件都在原单里、
  重量在容差内即可，原单多出的余料等行不影响；或邻近日编号相同、总量在容差内）。
  候选比原单多出有编号的新物品才算新单或更正。
- ``amend``：运单号命中但明细或目录声明的事实字段（如价格）不同，或来源写明补发/更正
  而同一批物品最新单据的数值不同。
- ``same_source``：同一来源的候选业务行已记录（重处理/重跑），零写入、不推人；
  整体实物单据仅剩历史表头时沿用原同源保护，批量行必须证明逐行覆盖。
- ``new``：其余情况。
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal
import re
from typing import Any, Callable, Iterable, Mapping

from ..identifier_grammar import waybill_prefixes
from ..quantity_parser import finite_decimal

CONFLICT_RISK_CODE = "duplicate_identity_conflict"
ZERO_WRITE_OUTCOMES = frozenset({"supplement", "same_source"})
# "补发9.26" / "9月26日" 这类日期指代；排除 1.2丝、0.5g 这类规格读数。
_DATE_REFERENCE_RE = re.compile(
    r"(?<![\d.])(\d{1,2})\s*(?:[.．/-]|月)\s*(\d{1,2})(?:日|号)?"
    r"(?![\d.])(?!\s*(?:丝|g|G|克|mm|kg))"
)


@dataclass(frozen=True)
class ExistingDocumentRule:
    """一类单据的"同一张单据"判断口径（由单据目录条目提供）。

    ``line_key`` 把一行明细归一成物品身份（返回 None 表示该行不是库存物品，
    不参与比对）；``line_measure_fields`` 按顺序列出候选行上可见的数值列，
    正式单据行取 ``formal_measure_field``；两者都为空表示"只比关键字段"（数值已含在
    行身份里，如发票的对方+金额）。``line_key`` 为 None 时只按外部单号
    匹配；``line_matching`` 为 False 表示行身份不是唯一实物（如规格+数量），
    只有外部单号/同一原图才能认定同一张单据，行只用来判断是否需要更正。
    """

    record_type: str
    relation_type: str
    document_types: tuple[str, ...]
    line_key: Callable[[Mapping[str, Any]], str | None] | None = None
    line_collection: str = "items"
    line_measure_fields: tuple[str, ...] = ()
    measure_tolerance: Decimal = Decimal("0")
    window_days: int = 0
    near_days: int = 0
    near_total_tolerance: Decimal = Decimal("0")
    identifier_fields: tuple[str, ...] = ("tracking_no",)
    line_matching: bool = True
    # 同来源核对（同源重处理、负责方写后回读）认行用的键；缺省同 ``line_key``。域按台账身份认行时声明：
    # 写入方把候选行记成台账上的哪件，回读就按哪件认（按件数记的贵金属配件等没有编号，见声明处）。
    same_source_line_key: Callable[[Mapping[str, Any]], str | None] | None = None
    formal_measure_field: str = "weight_g"
    # 逐件数量字段（候选行与正式单据行同名）：双方都带数量时要求数量一致，
    # 只有重量命中不算同一件；任一方缺数量时保持只按数值列比对的旧行为。
    quantity_field: str = ""

    def formal_measures(self) -> tuple[str, ...]:
        return (self.formal_measure_field,) if self.formal_measure_field else ()
    # 行身份不是唯一实物（如客户+规格+数量）时：本单只有部分行与窗口内正式单据相同、
    # 或本单内同一行身份重复出现，都转人工（不静默拆成新单或丢掉重复行）。
    partial_overlap_review: bool = False
    # 逐行比对只用来给"没有外部单号的旧单据"补号：本单带外部单号时，才与窗口内没有外部单号的
    # 正式单据逐行比对（如补上银行流水号的收款）；本单没有外部单号、或双方单号不同都按新单据。
    enrich_identifier_only: bool = False
    # 域侧声明的正式单据加载器：把本域正式单据表读成 ``FormalDocument`` 供预览查重；
    # 内核判定不调用它（内核 ``_match_existing`` 仍读 ``business_documents``）。
    # 声明它的域拥有加载语义，平台预览只按目录取用（B12/B14：判定只有内核一份）。
    document_loader: Callable[..., Any] | None = None
    # 事实字段：外部单号唯一命中原单时，补充证据写了这些字段且与原单行不同才算更正；
    # 没写的一律以原单为准（如价格、开票条件）。行按 ``line_key`` 对齐，对不齐的行不比。
    fact_fields: tuple[str, ...] = ()
    # 域侧声明：外部单号还记在单据头以外的地方（如运单关联表、行备注）时，
    # ``(db, 外部单号集合) -> {单据编号: 该单据的外部单号}``，内核据此补全候选。
    formal_identifiers: Callable[..., Any] | None = None
    # 外部单号可由几张单据共用（一张运单装几笔销售）：唯一命中且来源明细被原单覆盖
    # （或来源没写明细）才算补充；来源带来原单没有的明细时单号不作数，照逐行规则判。
    identifier_shared: bool = False
    # 委外料账：``(db, payloads, business_date) -> 加工方当时账上的余料克重``（读不出为 None）。
    # 并入已开审核单时，一边写发出总重、一边写"发出 + 上次余料"，差额正好等于它就是同一笔投入。
    processor_carryover: Callable[..., Any] | None = None
    processor_outbound_types: tuple[str, ...] = ()
    processor_input_tolerance: Decimal = Decimal("0")
    # 按登记量纲读正式委外料账；整批/整类合计不按往来方拆分，未知归属不影响数量。
    processor_ledger_loader: Callable[..., Any] | None = None
    processor_quantity_unit: str = "克"
    processor_shortfall_tolerance: Decimal = Decimal("0")
    processor_balance_scope: str = "party"
    processor_event_types: tuple[tuple[str, str], ...] = ()
    source_document_types: tuple[tuple[str, str], ...] = ()
    source_measure_fields: tuple[str, ...] = ()
    source_fact_fields: tuple[tuple[str, str, str], ...] = ()
    source_quality_fields: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True)
class ExistingDocumentCatalog:
    rules: tuple[ExistingDocumentRule, ...]
    supplement_words: tuple[str, ...] = ()
    correction_words: tuple[str, ...] = ()
    # 来源消息 -> 原图身份（字节/媒体号）；同一原图就是同一张单据，作为外部单号使用。
    source_identity_tokens: Callable[[Any], Iterable[str]] | None = None

    def rule_for(self, record_type: str) -> ExistingDocumentRule | None:
        return next(
            (rule for rule in self.rules if rule.record_type == record_type),
            None,
        )


@dataclass(frozen=True)
class FormalDocument:
    relation_type: str
    document_type: str
    document_id: int | str
    business_date: date | None
    identifiers: frozenset[str] = frozenset()
    rows: tuple[Mapping[str, Any], ...] = ()
    label: str = ""
    same_source: bool = False
    party_id: int | None = None
    source_message_ids: frozenset[int] = frozenset()


@dataclass(frozen=True)
class ExistingDocumentMatch:
    outcome: str  # supplement | same_source | recorded (待原 Owner 验证) | amend | new
    basis: str = ""
    document: FormalDocument | None = None
    detail_zh: str = ""
    field: str = ""  # 与原单不同的事实字段（``集合[行号].字段``）
    related_documents: tuple[FormalDocument, ...] = ()

    def existing_document(self) -> dict[str, Any] | None:
        if self.document is None:
            return None
        return {
            "relation_type": self.document.relation_type,
            "document_type": self.document.document_type,
            "document_id": self.document.document_id,
            "business_date": (
                self.document.business_date.isoformat()
                if self.document.business_date
                else None
            ),
        }

    def duplicate_result(self) -> dict[str, Any]:
        """The one Owner duplicate shape: which formal document it attaches to."""

        return {
            "status": "duplicate",
            "created": 0,
            "outcome": self.outcome,
            "basis": self.basis,
            "existing_document": self.existing_document(),
            **({"existing_documents": [ExistingDocumentMatch(self.outcome, document=row).existing_document()
                for row in self.related_documents]} if self.related_documents else {}),
            "detail_zh": self.detail_zh,
        }

    def conflict_risk(self, source_refs: list[str]) -> dict[str, Any]:
        return {
            "code": CONFLICT_RISK_CODE,
            "field": "linked_formal_record",
            "source_refs": list(source_refs),
            "observed_value": self.existing_document(),
            "formal_context_summary": self.detail_zh,
            "message_zh": self.detail_zh,
        }


NEW_DOCUMENT = ExistingDocumentMatch(outcome="new")

# ----------------------------------------------------------------- pure core


def _decimal(value: Any) -> Decimal | None:
    parsed = finite_decimal(value)
    return parsed if parsed is not None and parsed > 0 else None


def normalized_identifier(value: Any) -> str:
    text = re.sub(r"[^0-9A-Z]", "", str(value or "").upper())
    return text.removeprefix(next((p for p in waybill_prefixes() if text.startswith(p)), ""))


def identifier_variants(identifiers: frozenset[str]) -> list[str]:
    """外部单号补上各运单前缀的变体（正式单据表按原样存单号，比对要两种写法都认）。"""

    return sorted(
        {f"{prefix}{value}" for value in identifiers for prefix in ("", *waybill_prefixes())}
    )


def formal_label(day: date | None, *parts: Any) -> str:
    """``FormalDocument.label`` 的统一拼法：日期 + 各非空部件。"""

    return " ".join(
        text
        for text in (day.isoformat() if day else "", *(str(part or "") for part in parts))
        if text
    )


def document_lines(
    rule: ExistingDocumentRule,
    rows: Iterable[Mapping[str, Any]],
    measure_fields: tuple[str, ...],
) -> dict[str, tuple[Decimal, ...]] | None:
    """``{物品身份: 可见数值}``；任一物品行缺数值或身份重复时无法比对。"""

    if rule.line_key is None:
        return None
    lines: dict[str, tuple[Decimal, ...]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            return None
        key = rule.line_key(row)
        if key is None:
            continue
        measures = tuple(
            value
            for value in (_decimal(row.get(name)) for name in measure_fields)
            if value is not None
        ) if measure_fields else (Decimal("1"),)
        if not key or not measures or key in lines:
            return None
        lines[key] = measures
    return lines or None


def hint_date_references(text: str, year: int) -> frozenset[date]:
    references: set[date] = set()
    for match in _DATE_REFERENCE_RE.finditer(str(text or "")):
        try:
            references.add(date(year, int(match.group(1)), int(match.group(2))))
        except ValueError:
            continue
    return frozenset(references)


def _line_quantities(
    rule: ExistingDocumentRule,
    rows: Iterable[Mapping[str, Any]],
) -> dict[str, Decimal]:
    """每条物品行的逐件数量（``quantity_field`` 未声明或行缺数量时不参与）。"""

    if not rule.quantity_field:
        return {}
    quantities: dict[str, Decimal] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        key = rule.line_key(row) if rule.line_key is not None else None
        if not key or key in quantities:
            continue
        value = _decimal(row.get(rule.quantity_field))
        if value is not None:
            quantities[key] = value
    return quantities


def _quantity_conflict(
    observed_quantities: Mapping[str, Decimal],
    formal_quantities: Mapping[str, Decimal],
    keys: Iterable[str],
) -> bool:
    """双方都带数量而行数量不一致：件数不同就不是同一批物品。"""

    return any(
        key in observed_quantities
        and key in formal_quantities
        and observed_quantities[key] != formal_quantities[key]
        for key in keys
    )


def _measures_match(
    observed: tuple[Decimal, ...],
    formal: tuple[Decimal, ...],
    tolerance: Decimal,
    *,
    observed_quantity: Decimal | None = None,
    formal_quantity: Decimal | None = None,
) -> bool:
    # 双方都带逐件数量时数量必须一致：2 件同重不能当作 1 件的补发。
    if (
        observed_quantity is not None
        and formal_quantity is not None
        and observed_quantity != formal_quantity
    ):
        return False
    return any(abs(a - b) <= tolerance for a in observed for b in formal)


def _fact_value(value: Any) -> Any:
    # 合同里的 "unknown" 就是“来源没说”，和没写一样以原单为准，不算矛盾。
    if value is None or str(value).strip() in {"", "unknown"}:
        return None
    number = finite_decimal(value)
    return number if number is not None else str(value).strip()


def _fact_conflicts(
    rule: ExistingDocumentRule,
    rows: Iterable[Mapping[str, Any]],
    formal_rows: Iterable[Mapping[str, Any]],
) -> list[str]:
    """补充证据明写的事实字段与原单对应行记下的值不同：``集合[行号].字段`` 列表。

    行身份两边都唯一、两边都有值才比。
    """

    if not rule.fact_fields or rule.line_key is None:
        return []

    def unique(items: Iterable[Mapping[str, Any]]) -> dict[str, tuple[int, Mapping[str, Any]]]:
        keyed = [(rule.line_key(row), index, row) for index, row in enumerate(items) if isinstance(row, Mapping)]
        counts = Counter(key for key, _index, _row in keyed)
        return {key: (index, row) for key, index, row in keyed if key and counts[key] == 1}

    formal = unique(formal_rows)
    return [
        f"{rule.line_collection}[{index}].{name}"
        for key, (index, row) in unique(rows).items()
        if key in formal
        for name in rule.fact_fields
        if (observed := _fact_value(row.get(name))) is not None
        and (recorded := _fact_value(formal[key][1].get(name))) is not None
        and observed != recorded
    ]


def _day_gap(left: date | None, right: date | None) -> int:
    if left is None or right is None:
        return 0
    return abs((left - right).days)


def _total(values: Iterable[tuple[Decimal, ...]]) -> Decimal:
    return sum((items[0] for items in values), Decimal("0"))


def _rows_covered(rule: ExistingDocumentRule, rows, formal_rows, *, line_key) -> bool:
    """候选每一行都在这些正式行里认到一行（按货品键，批量行再比数量），认到的行消费掉，不重复认。"""

    rule = replace(rule, line_key=line_key)
    remaining = list(formal_rows)
    for row in rows:
        key = rule.line_key(row)
        observed = document_lines(rule, [row], rule.line_measure_fields)
        matched = None
        for index, formal_row in enumerate(remaining):
            if not key or rule.line_key(formal_row) != key:
                continue
            # 唯一实物的同源重读沿用已确认数值；批量行则规格与数量共同辨认身份。
            formal = document_lines(rule, [formal_row], rule.formal_measures())
            if rule.line_matching or (observed and formal and _measures_match(
                observed[key], formal[key], rule.measure_tolerance,
                observed_quantity=_line_quantities(rule, [row]).get(key),
                formal_quantity=_line_quantities(rule, [formal_row]).get(key),
            )):
                matched = index
                break
        if matched is None:
            return False
        remaining.pop(matched)
    return True


def decide_existing_document(
    *,
    rule: ExistingDocumentRule,
    catalog: ExistingDocumentCatalog,
    rows: Iterable[Mapping[str, Any]],
    identifiers: Iterable[str],
    business_date: date | None,
    documents: Iterable[FormalDocument],
    hint_text: str = "",
    allow_amend: bool = True,
    allow_same_source: bool = True,
    fact_rows: Iterable[Mapping[str, Any]] | None = None,
    carryover_g: Decimal | None = None,
) -> ExistingDocumentMatch:
    """Pure decision over already loaded formal documents.

    ``fact_rows``：来源明写的行（未补默认值），比 ``fact_fields`` 用；缺省同 ``rows``。
    ``carryover_g``：来源写明带入的加工方上批余料克重（委外外发才有）。
    """

    rows = tuple(rows)
    match = _decide_existing_document(
        rule=rule, catalog=catalog, rows=rows, identifiers=identifiers, business_date=business_date,
        documents=documents, hint_text=hint_text, allow_amend=allow_amend,
        allow_same_source=allow_same_source, fact_rows=fact_rows,
    )
    if match.outcome in ZERO_WRITE_OUTCOMES and match.document is not None:
        return _carryover_unrecorded(rule, rows, match.document, carryover_g) or match
    return match


def _carryover_unrecorded(
    rule: ExistingDocumentRule,
    rows: tuple[Mapping[str, Any], ...],
    document: FormalDocument,
    carryover_g: Decimal | None,
) -> ExistingDocumentMatch | None:
    """已过账的委外外发单没记来源写明的上批余料结转：不能当"已记过/补充证据"零写入。

    为什么：12-14 贵金属外发分两拨发，先到的消息已按实发 1396.72 克过账，后到的台账写明
    "1396.72 + 上批留料 492.38"；同来源、同运单都命中原单且实发行全对得上，判成零写入，
    492.38 克结转被静默丢掉（#4179、#4438）。余料结转只能挂在外发单自己身上（报表按外发单
    自己的外协仓来料行算带入余料），所以原单少了这笔就要作废修订原单补行，转人工核。
    口径：原单各行合计减去来源实发各行，少于来源写明的余料（容差同委外投入闭合）即没记。
    """

    if (not carryover_g or carryover_g <= 0 or document.document_type not in rule.processor_outbound_types
            or not document.rows):
        return None

    def weight(row: Mapping[str, Any], fields: tuple[str, ...]) -> Decimal:
        return next((value for value in (_decimal(row.get(name)) for name in fields) if value is not None),
                    Decimal("0"))

    recorded = sum((weight(row, rule.formal_measures()) for row in document.rows), Decimal("0"))
    shipped = sum((weight(row, rule.line_measure_fields) for row in rows if isinstance(row, Mapping)),
                  Decimal("0"))
    if recorded - shipped + rule.processor_input_tolerance >= carryover_g:
        return None
    return ExistingDocumentMatch(
        "amend", "carryover_unrecorded", document,
        f"来源写明带入加工方上批余料 {carryover_g.normalize():f} 克，但已过账的外发单据 "
        f"#{document.document_id}（{document.label}）只记了 {recorded.normalize():f} 克，没有这笔余料结转；"
        "不能当已记过跳过，请作废修订这张外发单补入余料行。",
        field="carryover_residual_weight_g",
    )


def _decide_existing_document(
    *,
    rule: ExistingDocumentRule,
    catalog: ExistingDocumentCatalog,
    rows: Iterable[Mapping[str, Any]],
    identifiers: Iterable[str],
    business_date: date | None,
    documents: Iterable[FormalDocument],
    hint_text: str = "",
    allow_amend: bool = True,
    allow_same_source: bool = True,
    fact_rows: Iterable[Mapping[str, Any]] | None = None,
) -> ExistingDocumentMatch:
    documents = tuple(documents)
    rows = tuple(rows)
    fact_rows = rows if fact_rows is None else tuple(fact_rows)
    # 0) 来源定位单据，不能证明候选业务行已经写入。非唯一实物行
    # （规格/金额等）必须逐行核数，并消费匹配行，不能把兄弟行或两行当成一行。
    recorded = sorted(
        {
            document.document_id: document
            for document in documents
            if document.same_source
            and document.relation_type == rule.relation_type
            and document.document_type in rule.document_types
        }.values(),
        key=lambda document: document.document_id,
    )
    if recorded and allow_same_source:
        for document in recorded:
            # 整体实物单据的历史归档可能只保留表头，不能将缺失明细当成未记账；
            # 批量行则始终需要行事实证明覆盖，不以一个来源吞掉兄弟行。
            if rule.line_key is not None and (document.rows or not rule.line_matching):
                if not rows:
                    continue
                if _rows_covered(rule, rows, document.rows, line_key=rule.same_source_line_key or rule.line_key):
                    return ExistingDocumentMatch(
                        "same_source", "same_source", document,
                        f"本来源的业务行已写出正式单据 #{document.document_id}（{document.label}），"
                        "同源重处理只记录，不重复写入。",
                    )
                continue
            return ExistingDocumentMatch(
                "same_source", "same_source", document,
                f"本来源已写出正式单据 #{document.document_id}（{document.label}），"
                "同源重处理只记录，不重复写入。",
            )
        return ExistingDocumentMatch(
            "amend", "same_source_conflict", recorded[0],
            "本来源已有正式单据，但本次业务行与原单不一致；请核实，不能另建单据或改换关联。",
        )
    documents = tuple(document for document in documents if not document.same_source)
    observed = document_lines(rule, rows, rule.line_measure_fields)
    observed_quantities = _line_quantities(rule, rows)
    formal = {
        document.document_id: document_lines(
            rule, document.rows, rule.formal_measures()
        )
        for document in documents
    }
    formal_quantities = {
        document.document_id: _line_quantities(rule, document.rows)
        for document in documents
    }

    def covers(document: FormalDocument) -> bool:
        lines = formal[document.document_id] or {}
        quantities = formal_quantities.get(document.document_id) or {}
        return bool(observed) and all(
            key in lines
            and _measures_match(
                values,
                lines[key],
                rule.measure_tolerance,
                observed_quantity=observed_quantities.get(key),
                formal_quantity=quantities.get(key),
            )
            for key, values in observed.items()
        )

    # 1) 外部单号全局唯一：命中一张正式单据即同一业务。
    wanted = {normalized_identifier(value) for value in identifiers} - {""}
    hits = [document for document in documents if document.identifiers & wanted]
    if len(hits) == 1:
        document = hits[0]
        comparable = (
            observed is not None
            and document.relation_type == rule.relation_type
            and formal[document.document_id] is not None
        )
        same_lines = not comparable or covers(document)
        conflicts = _fact_conflicts(rule, fact_rows, document.rows) if same_lines or not rule.identifier_shared else []
        if conflicts and allow_amend:
            return ExistingDocumentMatch(
                "amend",
                "fact_conflict",
                document,
                f"运单号/原图唯一命中既有正式单据 #{document.document_id}（{document.label}），"
                f"但来源写明的 {'、'.join(conflicts)} 与原单不同；请确认以哪一份为准。",
                field=conflicts[0],
            )
        if same_lines and not conflicts:
            return ExistingDocumentMatch(
                "supplement",
                "identifier",
                document,
                f"运单号/原图唯一命中既有正式单据 #{document.document_id}"
                f"（{document.label}），本来源只作其补充证据。",
            )
        if not rule.identifier_shared:
            if allow_amend:
                return ExistingDocumentMatch(
                    "amend",
                    "identifier_conflict",
                    document,
                    f"运单号/原图与既有正式单据 #{document.document_id}（{document.label}）"
                    "相同，但明细编号或数值不一致；请确认以哪一份为准。",
                )
            return NEW_DOCUMENT
    if (hits and not rule.identifier_shared) or not observed or not rule.line_matching:
        return NEW_DOCUMENT
    if rule.enrich_identifier_only:
        if not wanted:
            return NEW_DOCUMENT
        documents = tuple(document for document in documents if not document.identifiers)

    # 2) 逐行关键字段：只挂到这些物品的最新一张正式单据上。
    family = sorted(
        (
            document
            for document in documents
            if document.relation_type == rule.relation_type
            and formal[document.document_id]
        ),
        key=lambda document: (
            document.business_date or date.min,
            document.document_id,
        ),
    )
    latest: dict[str, int] = {}
    for document in family:
        for key in formal[document.document_id] or {}:
            latest[key] = document.document_id
    keys = set(observed)
    supplement_hint = any(word in hint_text for word in catalog.supplement_words)
    correction_hint = any(word in hint_text for word in catalog.correction_words)
    references = (
        hint_date_references(hint_text, (business_date or date.today()).year)
        if supplement_hint or correction_hint
        else frozenset()
    )
    candidates = [
        document
        for document in family
        if document.document_type in rule.document_types
        and _day_gap(document.business_date, business_date) <= rule.window_days
        and keys & set(formal[document.document_id] or {})
        and all(
            latest.get(key) == document.document_id
            for key in keys & set(formal[document.document_id] or {})
        )
    ]

    def reference_ok(document: FormalDocument) -> bool:
        return not references or document.business_date in references

    supplements: dict[int, tuple[FormalDocument, str]] = {}
    for document in candidates:
        lines = formal[document.document_id] or {}
        if set(lines) == keys and covers(document):
            supplements[document.document_id] = (document, "exact_lines")
        elif (
            set(lines) == keys
            and not _quantity_conflict(
                observed_quantities,
                formal_quantities.get(document.document_id) or {},
                keys,
            )
            and _day_gap(document.business_date, business_date) <= rule.near_days
            and abs(_total(lines.values()) - _total(observed.values()))
            <= rule.near_total_tolerance
        ):
            supplements[document.document_id] = (document, "near_total")
        elif keys < set(lines) and covers(document) and reference_ok(document):
            supplements[document.document_id] = (document, "subset_lines")
    if len(supplements) == 1:
        document, basis = next(iter(supplements.values()))
        return ExistingDocumentMatch(
            "supplement",
            basis,
            document,
            f"逐件编号与数值唯一对上既有正式单据 #{document.document_id}"
            f"（{document.label}），本来源只作其补充证据。",
        )
    if supplements or not allow_amend or not (supplement_hint or correction_hint):
        return NEW_DOCUMENT
    conflicts = [
        document
        for document in candidates
        if keys <= set(formal[document.document_id] or {})
        and not covers(document)
        and reference_ok(document)
    ]
    if len(conflicts) == 1:
        document = conflicts[0]
        return ExistingDocumentMatch(
            "amend",
            "hint_conflict",
            document,
            f"来源写明补发/更正，同批物品的既有正式单据 #{document.document_id}"
            f"（{document.label}）数值不同；请确认以哪一份为准。",
        )
    return NEW_DOCUMENT


def partial_overlap(
    rule: ExistingDocumentRule,
    *,
    rows: Iterable[Mapping[str, Any]],
    business_date: date | None,
    documents: Iterable[FormalDocument],
    identifiers: Iterable[str] = (),
    matched_document_ids: list[int] | None = None,
) -> str:
    """``partial_overlap_review`` 的判定（在四态判定得出"新单据"之后调用）。

    返回转人工的说明；本单与窗口内正式单据没有相同行、且行身份不重复时返回空串。
    """

    if rule.line_key is None or not rule.partial_overlap_review:
        return ""
    identifiers = {normalized_identifier(value) for value in identifiers} - {""}
    rows = [row for row in rows if isinstance(row, Mapping)]
    keys = [key for row in rows if (key := rule.line_key(row))]
    repeated = sorted(key for key, count in Counter(keys).items() if count > 1)
    if repeated:
        return f"本来源内同一业务身份重复出现：{'、'.join(repeated)}"
    observed = document_lines(rule, rows, rule.line_measure_fields) or {}
    observed_quantities = _line_quantities(rule, rows)
    for document in sorted(documents, key=lambda item: item.document_id):
        if _day_gap(document.business_date, business_date) > rule.window_days:
            continue
        if rule.enrich_identifier_only and (not identifiers or document.identifiers):
            continue
        formal = document_lines(rule, document.rows, rule.formal_measures()) or {}
        quantities = _line_quantities(rule, document.rows)
        hits = sorted(
            key
            for key, values in observed.items()
            if key in formal
            and _measures_match(
                values,
                formal[key],
                rule.measure_tolerance,
                observed_quantity=observed_quantities.get(key),
                formal_quantity=quantities.get(key),
            )
        )
        if hits:
            if matched_document_ids is not None:
                matched_document_ids.append(document.document_id)
            return (
                f"部分明细与既有正式单据 #{document.document_id}（{document.label}）相同："
                f"{'、'.join(hits)}；请确认是补发、更正还是新业务。"
            )
    return ""


class ProcessorInputConflict(ValueError):
    """投入合计对不上。原因码（str）不变，指纹和统计照旧；另带中文明细（哪几个数、差多少）。

    为什么带明细：原来只有原因码，读单交单时退回模型也说不清哪里不对，模型改不了，整条候选只能丢掉
    （12-09 贵金属外发样例两遍都丢，#3668）。"""

    def __init__(self, detail_zh: str = "") -> None:
        super().__init__("processor_input_total_source_conflict")
        self.detail_zh = detail_zh


_INPUT_FIELD_ZH = {"carryover_residual_weight_g": "加工方余料", "observed_input_total_weight_g": "观察到的投入合计",
                   "input_material_total_weight_g": "投入材料合计"}


def _grams(value: Decimal) -> str:
    return f"{value.normalize():f} 克"


def validate_processor_input_observation(
    payload: dict, *, shipment_weight_g: Decimal | None = None,
    unconfirmed_role_fields: Iterable[str] = (),
    tolerance_g: Decimal = Decimal("0"),
) -> Decimal | None:
    """核独立合计，不让派生和覆盖另一次实际观察（包括明确的零）。"""
    for field in ("carryover_residual_weight_g", "observed_input_total_weight_g", "input_material_total_weight_g"):
        if payload.get(field) not in (None, "") and finite_decimal(payload[field]) is None:
            raise ProcessorInputConflict(f"{_INPUT_FIELD_ZH[field]}写的不是数字：{payload[field]}")
    components = payload.get("input_components") or []
    roles: dict[str, list[Decimal]] = {}
    for position, component in enumerate(components, 1):
        if set(component) - {"role", "weight_g"}:
            raise ValueError("legacy_semantic_contract_incomplete:input_component_fields")
        value = finite_decimal(component.get("weight_g"))
        if value is None or not value.is_finite() or value <= 0:
            raise ProcessorInputConflict(f"投入算式第 {position} 段重量不是正数：{component.get('weight_g')}")
        roles.setdefault(str(component.get("role") or "unknown"), []).append(value)
    tolerance = tolerance_g
    if roles.get("shipment"):
        # 来源算式可把实发分几段写（某几行的小计 + 另列的几行），几段之和就是实发。
        shipped = sum(roles["shipment"], Decimal(0))
        if shipment_weight_g is not None and abs(shipped - shipment_weight_g) > tolerance:
            raise ProcessorInputConflict(
                f"投入算式里实发各段相加 {_grams(shipped)}，明细各行重量相加 {_grams(shipment_weight_g)}，"
                f"差 {_grams(shipped - shipment_weight_g)}")
        shipment_weight_g = shipped
    carry = finite_decimal(payload.get("carryover_residual_weight_g"))
    if roles.get("processor_carryover"):
        if len(roles["processor_carryover"]) != 1:
            raise ProcessorInputConflict(f"投入算式里加工方余料写了 {len(roles['processor_carryover'])} 段，只能有一段")
        if carry is not None and carry != roles["processor_carryover"][0]:
            raise ProcessorInputConflict(
                f"加工方余料栏写 {_grams(carry)}，投入算式里的余料是 {_grams(roles['processor_carryover'][0])}")
        carry = roles["processor_carryover"][0]
    unknown_fields = {f"input_components[{index}].role" for index, component in enumerate(components)
        if component.get("role") == "unknown"}
    if set(roles) - {"shipment", "processor_carryover", "independent_input", "unknown"}:
        raise ValueError("processor_input_components_unconfirmed_role")
    # 用途没认清的行只在“正问着用途”时放行（整单待核、不写账）；一句话问几行时只挂在其中一行上，
    # 不能因此整批隔离成读坏了（#3787，12-07 贵金属外发两批）。写账时没有待核疑问，照旧拦住。
    if unknown_fields and not unknown_fields & set(unconfirmed_role_fields):
        raise ValueError("processor_input_components_unconfirmed_role")
    observed = finite_decimal(payload.get("observed_input_total_weight_g"))
    basis = payload.get("input_total_basis")
    if observed is None:
        if basis in {"shipment_only", "combined_input"}:
            raise ValueError("legacy_semantic_contract_incomplete:observed_input_total_weight_g")
        return None
    if not observed.is_finite() or observed < 0:
        raise ProcessorInputConflict(f"观察到的投入合计不能是负数：{_grams(observed)}")
    if basis not in {"shipment_only", "combined_input"}:
        raise ValueError("legacy_semantic_contract_incomplete:input_total_basis")
    if unknown_fields:
        declared = finite_decimal(payload.get("input_material_total_weight_g"))
        if declared is not None and abs(declared - observed) > tolerance:
            raise ProcessorInputConflict(f"投入材料合计 {_grams(declared)}，观察到的投入合计 {_grams(observed)}，不一致")
        return None
    if basis == "shipment_only":
        expected = shipment_weight_g
    elif components and set(roles) <= {"shipment", "processor_carryover", "independent_input"}:
        expected = sum((number for numbers in roles.values() for number in numbers), Decimal(0))
        if carry is not None and not roles.get("processor_carryover"):
            expected += carry
    elif not components and shipment_weight_g is not None and carry is not None:
        expected = shipment_weight_g + carry
    else:
        expected = None
    if expected is None:
        raise ValueError("legacy_semantic_contract_incomplete:input_components")
    if abs(observed - expected) > tolerance:
        basis_zh = "只算实发（明细各行重量相加）" if basis == "shipment_only" else "实发加余料等各段相加"
        raise ProcessorInputConflict(
            f"观察到的投入合计 {_grams(observed)}，按{basis_zh}应为 {_grams(expected)}，差 {_grams(observed - expected)}")
    declared = finite_decimal(payload.get("input_material_total_weight_g"))
    allowed = {observed}
    if shipment_weight_g is not None:
        allowed.add(shipment_weight_g)
        if carry is not None:
            allowed.add(shipment_weight_g + carry)
    if declared is not None and not any(abs(declared - value) <= tolerance for value in allowed):
        raise ProcessorInputConflict(
            f"投入材料合计 {_grams(declared)}，和观察到的投入合计、实发合计"
            f"（{'、'.join(_grams(value) for value in sorted(allowed))}）都对不上")
    return observed


def normalize_processor_input_observation(payload: dict, *, shipment_weight_g: Decimal | None = None,
        unconfirmed_role_fields: Iterable[str] = (), tolerance_g: Decimal = Decimal("0")) -> Decimal | None:
    """Validate once, then project an explicit component into its root alias."""
    observed = validate_processor_input_observation(payload, shipment_weight_g=shipment_weight_g,
        unconfirmed_role_fields=unconfirmed_role_fields, tolerance_g=tolerance_g)
    if payload.get("carryover_residual_weight_g") is None:
        carried = [row["weight_g"] for row in payload.get("input_components") or []
            if row.get("role") == "processor_carryover"]
        if carried:
            payload["carryover_residual_weight_g"] = carried[0]
    return observed
