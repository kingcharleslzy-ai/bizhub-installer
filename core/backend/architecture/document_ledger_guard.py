"""单据内核的仓库守卫（随 ``module_dependencies --check`` 运行）。

四条规则（设计第 2 节末）：

1. 台账表（毛坯流水、通用库存账、通用应用的库存流水）的写入只允许出现在已登记的适配器里；
2. 目录登记了表头模型的单据类型，其表头表的 ``update``/``delete`` 只允许出现在
   Owner 的 ``materialize``/``dematerialize`` 里；
3. ``growth_crystal_inventory.stock_status`` 与 ``coating_orders.status`` 只允许
   台账端口的 ``refresh_derived`` 写；
4. Runtime Registry 里每个 ``record_type`` 要么在单据目录里，要么在下方豁免表里。

各单据类型迁入内核之前，现存写入点记在 ``LEGACY_*`` 基线里：基线只许缩小
（不再写入的文件须同步删出基线），新文件出现同类写入即报错。扫描是静态的（AST + 原生 SQL 文本），不导入运行时代码。
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path
from typing import Any, Iterable

LEDGER_TABLE_MODELS = {
    "crystal_inventory_movements": "CrystalInventoryMovement",
    "stock_moves": "StockMove",
    "material_inventory_events": "MaterialInventoryEvent",
}
REGISTERED_LEDGER_ADAPTERS = frozenset(
    {
        # 通用库存账的盘点行（盘后数量）由通用库存账写入（片盘点保存与历史补记共用）。
        "backend/modules/inventory/stock_ledger.py",
    }
)


def _registered_ledger_adapters(root: Path) -> frozenset[str]:
    adapters = set(REGISTERED_LEDGER_ADAPTERS)
    customer_root = root / "backend/modules/customer"
    if customer_root.is_dir():
        for path in sorted(customer_root.glob("*/inventory_extensions/document_ledger_adapters.py")):
            if path.is_file():
                adapters.add(path.relative_to(root).as_posix())
    return frozenset(adapters)
DERIVED_STATUS_WRITER = "refresh_derived"
HEADER_WRITERS = frozenset({"materialize", "dematerialize"})
SCAN_ROOTS = ("backend", "scripts")
SKIPPED_PREFIXES = ("backend/tests/", "backend/generated/")
SKIPPED_FILES: frozenset[str] = frozenset()

# 各单据类型迁入内核前的既有写入点（只许缩小；迁入内核的 PR 删除对应行）。
LEGACY_LEDGER_WRITERS: frozenset[str] = frozenset(
    {
    }
)
LEGACY_HEADER_WRITERS: frozenset[str] = frozenset()
LEGACY_DERIVED_STATUS_WRITERS: frozenset[str] = frozenset()

# record_type → 为什么还不在目录里。"pending:<PR>" 表示随该 PR 迁入目录，
# "exempt:" 表示不是交易单据（设计第 3 节豁免），"alias:<doc_type>" 表示该 record_type
# 写的是目录里另一类单据（如邮件各类证据都是 E1 ``mail_evidence``）。
RECORD_TYPE_EXEMPTIONS: dict[str, str] = {
    "attendance_import": "exempt:考勤导入",
    "electricity_snapshot_import": "exempt:电量导入",
    "office_external_archive_decision_pack": "exempt:办公外部档案",
    "material_location_catalog": "exempt:物料库位主数据",
    "received_tax_invoice_classification": (
        "exempt:既有取得发票非交易归类；由采购扩展模块唯一负责，"
        "procurement_settlement_service.set_received_tax_invoice_business_classification仅写"
        "procurement_invoice_resolutions，不新增采购/分配/库存/单据表头"
    ),
    "customer_order": "alias:sales_plan",
    "invoice": "alias:mail_evidence",
    "po_order": "alias:mail_evidence",
    "procurement_payment_evidence": "alias:procurement_payment",
    "quality_reject": "alias:mail_evidence",
    "return_case_correction": "alias:mail_evidence",
    "return_dispatch": "alias:mail_evidence",
    "sales_return_case_source_link": "pending:3c",
    "tax_invoice_date_correction": "pending:3c",
    "logistics_shipment": "pending:5",
}

_WRITE_SQL = r"(?:INSERT\s+(?:OR\s+\w+\s+)?INTO|REPLACE\s+INTO|UPDATE|DELETE\s+FROM)\s+[\"`]?{table}\b"
_HEADER_SQL = r"(?:UPDATE|DELETE\s+FROM)\s+[\"`]?{table}\b"


def _python_files(root: Path) -> Iterable[tuple[str, Path]]:
    for scan_root in SCAN_ROOTS:
        for path in sorted((root / scan_root).rglob("*.py")):
            relative = path.relative_to(root).as_posix()
            if relative in SKIPPED_FILES or relative.startswith(SKIPPED_PREFIXES):
                continue
            yield relative, path


def _call_name(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _first_arg_name(node: ast.Call) -> str:
    if node.args and isinstance(node.args[0], ast.Name):
        return node.args[0].id
    return ""


class _Scan(ast.NodeVisitor):
    """记录每个写入命中所在的最内层函数名。"""

    def __init__(self) -> None:
        self.stack: list[str] = []
        self.calls: list[tuple[str, ast.Call]] = []
        self.attribute_assignments: list[tuple[str, str, str]] = []
        self.strings: list[tuple[str, str]] = []

    def _function(self, node: ast.AST) -> None:
        self.stack.append(getattr(node, "name", ""))
        self.generic_visit(node)
        self.stack.pop()

    visit_FunctionDef = _function
    visit_AsyncFunctionDef = _function

    @property
    def where(self) -> str:
        return self.stack[-1] if self.stack else ""

    def visit_Call(self, node: ast.Call) -> None:
        self.calls.append((self.where, node))
        self.generic_visit(node)

    def _targets(self, targets: Iterable[ast.expr]) -> None:
        for target in targets:
            if isinstance(target, ast.Attribute):
                self.attribute_assignments.append((self.where, ast.unparse(target.value), target.attr))

    def visit_Assign(self, node: ast.Assign) -> None:
        self._targets(node.targets)
        self.generic_visit(node)

    def visit_AugAssign(self, node: ast.AugAssign) -> None:
        self._targets([node.target])
        self.generic_visit(node)

    def visit_Constant(self, node: ast.Constant) -> None:
        if isinstance(node.value, str):
            self.strings.append((self.where, node.value))


def _scan(path: Path) -> _Scan | None:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return None
    scan = _Scan()
    scan.visit(tree)
    return scan


def _catalog_specs(root: Path) -> tuple[set[str], dict[str, str]]:
    """静态读出目录里的单据类型与表头模型（``DocumentTypeSpec(...)`` 字面量）。"""

    doc_types: set[str] = set()
    header_models: dict[str, str] = {}
    for path in sorted((root / "backend/modules").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        if "DocumentTypeSpec(" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if not (isinstance(node, ast.Call) and _call_name(node) == "DocumentTypeSpec"):
                continue
            values = {
                keyword.arg: keyword.value.value
                for keyword in node.keywords
                if isinstance(keyword.value, ast.Constant) and isinstance(keyword.value.value, str)
            }
            if values.get("doc_type"):
                doc_types.add(values["doc_type"])
                if values.get("header_model"):
                    header_models[values["header_model"]] = values["doc_type"]
    return doc_types, header_models


def _model_tables(root: Path) -> dict[str, str]:
    tables: dict[str, str] = {}
    for path in sorted((root / "backend/modules").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.ClassDef):
                continue
            for statement in node.body:
                if (
                    isinstance(statement, ast.Assign)
                    and any(isinstance(t, ast.Name) and t.id == "__tablename__" for t in statement.targets)
                    and isinstance(statement.value, ast.Constant)
                ):
                    tables[node.name] = str(statement.value.value)
    return tables


def _writes_models(
    scan: _Scan, models: dict[str, str], sql_pattern: str, *, constructors: bool,
    separate_lineage_writers: dict[str, str] | None = None,
) -> list[str]:
    """命中写入的函数名列表（空串表示模块级）。"""

    hits: list[str] = []
    for where, call in scan.calls:
        name = _call_name(call)
        if name in {"insert", "update", "delete"} and _first_arg_name(call) in models:
            if name != "insert" or constructors:
                hits.append(where)
        elif constructors and isinstance(call.func, ast.Name) and name in models:
            hits.append(where)
    for table in set(models.values()):
        pattern = re.compile(sql_pattern.format(table=re.escape(table)), re.IGNORECASE)
        hits.extend(
            where for where, text in scan.strings
            if pattern.search(text) and where != (separate_lineage_writers or {}).get(table)
        )
    return hits


def _derived_status_hits(scan: _Scan, source: str) -> list[str]:
    hits = [where for where, _base, attr in scan.attribute_assignments if attr == "stock_status"]
    coating = "CoatingOrder" in source
    if coating:
        hits.extend(
            where
            for where, base, attr in scan.attribute_assignments
            if attr == "status" and ("coating" in base.lower() or "order" in base.lower())
        )
    for where, call in scan.calls:
        keywords = {keyword.arg for keyword in call.keywords}
        name = _call_name(call)
        if "stock_status" in keywords and name in {"values", "GrowthCrystalInventory"}:
            hits.append(where)
        if coating and "status" in keywords and (
            name == "CoatingOrder" or (name == "values" and "CoatingOrder" in ast.unparse(call.func))
        ):
            hits.append(where)
    status_sql = re.compile(r"UPDATE\s+[\"`]?(growth_crystal_inventory|coating_orders)\b[^;]*\bSET\b[^;]*\b(stock_status|status)\s*=", re.IGNORECASE | re.DOTALL)
    hits.extend(where for where, text in scan.strings if status_sql.search(text))
    return hits


def _record_types(root: Path) -> set[str]:
    found: set[str] = set()
    for path in sorted((root / "backend/architecture/formal_manifests").glob("*.json")):
        manifest = json.loads(path.read_text(encoding="utf-8"))
        for item in (manifest.get("ownership") or {}).get("record_types") or []:
            found.add(str(item.get("record_type") or ""))
    return found - {""}


def _effective_record_type_exemptions(root: Path) -> dict[str, str]:
    """合并通用豁免与各企业私有层声明的 record_type 豁免，避免通用底座硬编码客户词。"""
    exemptions = dict(RECORD_TYPE_EXEMPTIONS)
    for path in sorted((root / "backend/modules/customer").glob("*/agent_assembly/config/record_type_exemptions.json")):
        loaded = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(loaded, dict):
            continue
        for key, value in loaded.items():
            if not key.startswith("_") and isinstance(value, str) and value.strip():
                exemptions[key] = value.strip()
    return exemptions



def scan_document_ledger_writers(repo_root: str | Path) -> dict[str, set[str]]:
    """``{规则: 命中文件}``（未扣除基线与登记点），供基线维护与守卫共用。"""

    root = Path(repo_root).resolve()
    _doc_types, header_models = _catalog_specs(root)
    tables = _model_tables(root)
    ledger_models = {model: table for table, model in LEDGER_TABLE_MODELS.items()}
    headers = {model: tables[model] for model in header_models if model in tables}
    found: dict[str, set[str]] = {"ledger": set(), "header": set(), "derived_status": set()}
    for relative, path in _python_files(root):
        source = path.read_text(encoding="utf-8")
        scan = _scan(path)
        if scan is None:
            continue
        if _writes_models(scan, ledger_models, _WRITE_SQL, constructors=True):
            found["ledger"].add(relative)
        if any(
            where not in HEADER_WRITERS
            for where in _writes_models(scan, headers, _HEADER_SQL, constructors=False)
        ):
            found["header"].add(relative)
        if any(where != DERIVED_STATUS_WRITER for where in _derived_status_hits(scan, source)):
            found["derived_status"].add(relative)
    return found


def check_document_ledger_guards(repo_root: str | Path) -> list[dict[str, Any]]:
    root = Path(repo_root).resolve()
    found = scan_document_ledger_writers(root)
    violations: list[dict[str, Any]] = []
    for rule, legacy, allowed, code in (
        ("ledger", LEGACY_LEDGER_WRITERS, _registered_ledger_adapters(root), "ledger_write_outside_adapter"),
        ("header", LEGACY_HEADER_WRITERS, frozenset(), "document_header_write_outside_materialize"),
        ("derived_status", LEGACY_DERIVED_STATUS_WRITERS, frozenset(), "derived_status_write_outside_refresh"),
    ):
        violations.extend({"code": code, "path": path} for path in sorted(found[rule] - legacy - allowed))
        # 基线只许缩小：仍在但已不再写入的旧文件要从基线里删掉。
        violations.extend(
            {"code": "legacy_baseline_stale", "rule": rule, "path": path}
            for path in sorted(legacy - found[rule])
            if (root / path).is_file()
        )
    doc_types, _header_models = _catalog_specs(root)
    exemptions = _effective_record_type_exemptions(root)
    for record_type in sorted(_record_types(root)):
        if record_type in doc_types and record_type in exemptions:
            violations.append({"code": "record_type_exemption_stale", "record_type": record_type})
        elif record_type not in doc_types and record_type not in exemptions:
            violations.append({"code": "record_type_not_catalogued", "record_type": record_type})
    return violations
